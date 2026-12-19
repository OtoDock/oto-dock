"""Agent configuration store — DB operations for agent metadata and auto-context.

All functions are synchronous (called via asyncio.to_thread from async code).
Uses an in-memory cache for hot-path reads (agent lookups on every request).
"""

import itertools
import json
import logging
import re
import threading
from collections.abc import Callable
from datetime import datetime, timezone

import config
from auth import roles
from core import layout
from storage.agents import db_departments, db_personas
from storage.agents.schema import DEFAULT_EXECUTION_PATH
from storage.pg import get_conn

# ``agents.default_for_new_users_role``: off (""), or the per-agent role a new user is attached with.
_DEFAULT_ROLE_CHOICES = (roles.NO_ACCESS, *roles.AGENT_ROLES)

logger = logging.getLogger(__name__)

# In-memory cache: slug -> agent dict, with the generation it was read at.
# Every write moves the generation on after its commit, and a read serves the
# map only while its generation is the current one: a load whose read began
# before a write's commit may store its map after that write, never serve it.
_generations = itertools.count(1)
_cache_generation = next(_generations)
_cache: tuple[int, dict[str, dict]] | None = None
_cache_lock = threading.Lock()
# The agents paused on a hosted install's plan (``agents.paused_at``), held in
# memory so a start never reads the database for it. Written only under
# ``_paused_lock`` by the writers of the column (``storage/identity/db_seats``:
# each holds the lock across its transaction and the store) and by an
# agent's delete, so the set is always the last commit's. A row's dict never
# carries the column, so no answer that returns an agent's row changes on any
# install.
_paused: frozenset[str] = frozenset()
_paused_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# The steps above storage an agent takes after its row is written or deleted
# (its config repo and shared quota scope; the quota released):
# ``services/agents/agent_provisioning.py`` installs them at startup and they
# run where those steps always ran, bare (what a step lets through
# propagates).
_created_hooks: list[Callable[[str], None]] = []
_deleted_hooks: list[Callable[[str], None]] = []


def on_agent_created(hook: Callable[[str], None]) -> None:
    """Install ``hook(slug)``, run after ``create_agent`` wrote the row and
    the folders; idempotent."""
    if hook not in _created_hooks:
        _created_hooks.append(hook)


def on_agent_deleted(hook: Callable[[str], None]) -> None:
    """Install ``hook(slug)``, run after ``delete_agent`` removed a row;
    idempotent."""
    if hook not in _deleted_hooks:
        _deleted_hooks.append(hook)


def _run_hooks(hooks: list[Callable[[str], None]], event: str, slug: str) -> None:
    if not hooks:
        logger.error("Agent %s %s with no provisioning hook installed", slug, event)
    for hook in hooks:
        hook(slug)


def _invalidate_cache():
    global _cache_generation
    _cache_generation = next(_generations)


def _get_cached() -> dict[str, dict]:
    """Return cached agents dict, populating from DB if needed."""
    global _cache
    held = _cache
    if held is not None and held[0] == _cache_generation:
        return held[1]
    with _cache_lock:
        held = _cache
        if held is not None and held[0] == _cache_generation:
            return held[1]
        generation = _cache_generation
        agents = {a["slug"]: a for a in get_all_agents()}
        _cache = (generation, agents)
        return agents


def paused_slugs() -> frozenset[str]:
    """The agents paused on a hosted install's plan, from memory."""
    return _paused


def store_paused(slugs) -> None:
    """The paused set, as the caller's committed transaction left it. The
    caller holds ``_paused_lock`` across that transaction and this store."""
    global _paused
    _paused = frozenset(slugs)


def _row_to_dict(row: dict) -> dict:
    d = dict(row)
    d.pop("paused_at", None)
    d["admin_only"] = bool(d["admin_only"])
    # ``collaborative`` ships with the visibility-modes column; coerce defensively
    # (older rows / partial selects default to True = collaborative).
    d["collaborative"] = bool(d.get("collaborative", True))
    return d


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def get_agent(slug: str) -> dict | None:
    """Get a single agent by slug (cached)."""
    return _get_cached().get(slug)


def get_all_agents() -> list[dict]:
    """Get all agents from DB, sorted by slug."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM agents ORDER BY slug"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]


def get_agent_slugs() -> list[str]:
    """Return all agent slugs (cached)."""
    return list(_get_cached().keys())


def agent_exists(slug: str) -> bool:
    """Check if agent exists (cached)."""
    return slug in _get_cached()


def is_admin_only(slug: str) -> bool:
    """Check if agent is admin-only (cached)."""
    agent = _get_cached().get(slug)
    return agent["admin_only"] if agent else False


def get_admin_only_slugs() -> set[str]:
    """Return set of admin-only agent slugs (cached)."""
    return {slug for slug, a in _get_cached().items() if a["admin_only"]}


# ---------------------------------------------------------------------------
# Delegation targets
# ---------------------------------------------------------------------------

def get_delegation_targets(agent_name: str) -> list[str]:
    """Return list of agent slugs this agent can delegate to (all sources).

    This is the EFFECTIVE delegation set — manual checkbox edges plus
    department-compiled ones — and is what spawn authz, the session config
    builders, and no-user read reach (core.session.visibility.
    nouser_read_targets — a wired edge IS the read grant) consume.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT target_agent FROM agent_delegation_targets WHERE agent_name = %s ORDER BY target_agent",
            (agent_name,),
        ).fetchall()
        return [r["target_agent"] for r in rows]


def get_delegation_targets_detailed(agent_name: str) -> list[dict]:
    """Return [{target, source}] so the config UI can lock compiled edges."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT target_agent, source FROM agent_delegation_targets "
            "WHERE agent_name = %s ORDER BY target_agent",
            (agent_name,),
        ).fetchall()
        return [
            {"target": r["target_agent"], "source": r["source"]}
            for r in rows
        ]


# The one insert of a connection (``manual`` or ``department``), between two
# agents that are there as it is written: the table has no foreign key, and a
# row left for a name is held by the next agent of that name.
_INSERT_TARGET = """
    INSERT INTO agent_delegation_targets (agent_name, target_agent, source)
    SELECT source.slug, target.slug, %s FROM agents source, agents target
    WHERE source.slug = %s AND target.slug = %s
    ON CONFLICT (agent_name, target_agent) DO NOTHING
"""


def set_delegation_targets(agent_name: str, targets: list[str],
                           may_add: Callable[[str], bool] | None = None) -> str:
    """Replace the MANUAL delegation targets for an agent.

    Source-scoped: department-compiled rows are owned by the edge compiler
    and must survive a checkbox save untouched (the config UI autosaves the
    full manual set on every toggle — before source-scoping, one toggle wiped
    every compiled edge for the agent). A target that already exists as a
    compiled row stays compiled (ON CONFLICT DO NOTHING) — the UI excludes
    locked compiled edges from the manual set, so this is defensive only.

    ``may_add`` (pure: no store read inside the transaction) says whether the
    saver may make a connection to a target. A wanted one that is neither
    there now nor theirs to make changes nothing and is returned ("" when the
    set was written). Only what they may make is inserted: a kept connection
    stays by not being deleted, so one that another save or a recompile
    removes meanwhile is not made again by this one.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT target_agent FROM agent_delegation_targets WHERE agent_name = %s",
            (agent_name,),
        ).fetchall()
        there = {r["target_agent"] for r in rows}
        wanted = list(dict.fromkeys(targets))
        added = [t for t in wanted if may_add is None or may_add(t)]
        for target in wanted:
            if target not in there and target not in added:
                return target
        conn.execute(
            "DELETE FROM agent_delegation_targets "
            "WHERE agent_name = %s AND source = 'manual' AND target_agent <> ALL(%s::text[])",
            (agent_name, wanted),
        )
        for target in added:
            conn.execute(_INSERT_TARGET, ("manual", agent_name, target))
        conn.commit()
    return ""


def add_manual_delegation_target(agent_name: str, target: str) -> bool:
    """One manual edge, added without reading the set back (a card's tick
    beside the config page's whole-set save). True when the row is new."""
    with get_conn() as conn:
        cur = conn.execute(_INSERT_TARGET, ("manual", agent_name, target))
        conn.commit()
        return cur.rowcount > 0


def replace_department_edges(desired: set[tuple[str, str]]) -> None:
    """Atomically swap ALL department-compiled edges for the desired set.

    Owned by services/departments/edge_compiler.py (global recompile — no
    per-department bookkeeping). Manual rows are never touched; a desired
    edge that already exists as a manual row stays manual, so it survives
    the department later retracting it (the user explicitly asked for it).
    An edge of an agent that is gone is not made, and refuses nothing.
    """
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM agent_delegation_targets WHERE source = 'department'"
        )
        for agent_name, target in sorted(desired):
            conn.execute(_INSERT_TARGET, ("department", agent_name, target))
        conn.commit()


def get_all_delegation_targets() -> dict[str, list[str]]:
    """Return {agent: [targets]} for all agents with delegation targets."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent_name, target_agent FROM agent_delegation_targets ORDER BY agent_name, target_agent"
        ).fetchall()
        result: dict[str, list[str]] = {}
        for r in rows:
            result.setdefault(r["agent_name"], []).append(r["target_agent"])
        return result


def get_all_delegation_edges() -> list[dict]:
    """Every delegation edge with its source — the agents-map edge feed
    (visibility scoping is the API layer's job)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT agent_name, target_agent, source "
            "FROM agent_delegation_targets ORDER BY agent_name, target_agent"
        ).fetchall()
        return [
            {"from": r["agent_name"], "to": r["target_agent"],
             "source": r["source"]}
            for r in rows
        ]


# ---------------------------------------------------------------------------
# Browser-control allowed origins
# ---------------------------------------------------------------------------

def get_browser_allowed_origins(agent_name: str) -> list[str]:
    """Return the web origins this agent's browser-control MCP may visit.

    Empty = no allow-list (any origin not hit by the manifest's blocked-origins
    default is reachable). Injected as PLAYWRIGHT_MCP_ALLOWED_ORIGINS.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT origin FROM agent_browser_origins WHERE agent_name = %s ORDER BY origin",
            (agent_name,),
        ).fetchall()
        return [r["origin"] for r in rows]


def set_browser_allowed_origins(agent_name: str, origins: list[str]) -> None:
    """Replace the browser allowed-origins list for an agent."""
    with get_conn() as conn:
        conn.execute("DELETE FROM agent_browser_origins WHERE agent_name = %s", (agent_name,))
        for origin in origins:
            conn.execute(
                "INSERT INTO agent_browser_origins (agent_name, origin) VALUES (%s, %s)",
                (agent_name, origin),
            )
        conn.commit()


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

def create_agent(
    slug: str,
    display_name: str,
    *,
    admin_only: bool = False,
    execution_path: str = DEFAULT_EXECUTION_PATH,
    default_model: str = "",
    default_effort: str = "",
    created_by: str = "",
    color: str = "",
    description: str = "",
    community_template: str | None = None,
    community_template_version: str | None = None,
    default_scope: str = "user",
    collaborative: bool = True,
    execution_paths: list[str] | None = None,
    team_account: bool = False,
    team_account_floor: str = "editor",
    community_persona: str | None = None,
) -> dict:
    """Insert a new agent and return its record.

    ``execution_paths`` is the list of engines the agent may run on besides
    ``execution_path`` (the API's create passes every registered engine:
    the switches are an allowlist); None stores none.

    ``community_template`` + ``community_template_version`` are set when the
    agent was installed from a community-agents template. NULL for
    agents created via the dashboard "Create New Agent" flow.

    ``default_scope`` drives the default scope arg for every scope-aware MCP
    (memory, tasks, notifications, triggers, meetings) when this agent runs
    a user-scope session. Operational agents (``system-admin``, ``caller``)
    seed to ``"agent"``; everything else seeds to ``"user"``.

    ``collaborative`` is the second visibility axis. With ``default_scope`` it
    selects the agent's mode: collaborative agents mount both the per-user and
    the shared agent spaces; non-collaborative agents are single-space
    (Personal only when scope=user, Shared only when scope=agent). See
    ``core/session/visibility.py``.

    ``community_persona`` is the community's part of a catalog install's
    persona (``storage/agents/db_personas.py``): written with the agent's
    row in one transaction, so the agent is born with it. None: none.
    """
    if default_scope not in ("user", "agent"):
        raise ValueError(f"default_scope must be 'user' or 'agent', got {default_scope!r}")
    now = _now()
    extras = [p for p in (execution_paths or []) if p and p != execution_path]
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO agents
               (slug, display_name, admin_only, execution_path,
                default_model, default_effort, created_by,
                color, description, created_at, updated_at,
                community_template, community_template_version, default_scope,
                collaborative, execution_paths, team_account, team_account_floor)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (slug, display_name, admin_only,
             execution_path, default_model, default_effort,
             created_by, color, description, now, now,
             community_template, community_template_version, default_scope,
             collaborative, json.dumps(extras) if extras else "",
             bool(team_account), team_account_floor or "editor"),
        )
        if community_persona is not None:
            db_personas.put(conn, slug, version=community_template_version or "",
                            text=community_persona, why="install", by_sub=created_by)
        conn.commit()
        row = conn.execute("SELECT * FROM agents WHERE slug = %s", (slug,)).fetchone()
        result = _row_to_dict(row)
    _invalidate_cache()
    # Create the knowledge/ dir up front: bwrap mounts fail if the source
    # path doesn't exist, and the SandboxBuilder defensively mkdirs it too,
    # but creating here at agent-creation time keeps a clean filesystem
    # audit (knowledge/ visible immediately in the workspace tree, even
    # before any session has run). Best-effort: failures don't block agent
    # creation.
    try:
        agent_dir = config.AGENTS_DIR / slug
        (agent_dir / layout.CONFIG / layout.CONTEXT).mkdir(parents=True, exist_ok=True)
        (agent_dir / layout.KNOWLEDGE).mkdir(parents=True, exist_ok=True)
        # Create workspace/ up front too. It otherwise materializes lazily at
        # first session (core/sandbox/sandbox.py), which is too late to stamp the XFS
        # project-inherit flag BEFORE the agent's first write — see ensure_scope.
        (agent_dir / layout.WORKSPACE).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    # The config repo and the shared quota scope
    # (services/agents/agent_provisioning.py).
    _run_hooks(_created_hooks, "created", slug)
    return result


def set_weekly_persona_update(slug: str, on: bool) -> bool:
    """A manager's switch: whether the weekly update takes the community's
    new text for this agent by itself. False when no such agent."""
    with get_conn() as conn:
        cur = conn.execute("UPDATE agents SET weekly_persona_update = %s WHERE slug = %s", (on, slug))
        conn.commit()
    _invalidate_cache()
    return cur.rowcount == 1


def set_community_template_data(slug: str, data: dict) -> None:
    """Persist the parsed community-agent template as JSONB.

    The template is fetched from the catalog at install time but
    never written to disk. Persisting the parsed shape here lets
    ``on_user_added_to_agent`` re-load the template later (e.g. when a new
    user is attached to the agent post-install) and seed their per-user
    items without going back to the catalog.
    """
    with get_conn() as conn:
        _write_template_data(conn, slug, data)
        conn.commit()
    _invalidate_cache()


def _write_template_data(conn, slug: str, data: dict) -> None:
    conn.execute(
        "UPDATE agents SET community_template_data = %s::jsonb, updated_at = %s WHERE slug = %s",
        (json.dumps(data), _now(), slug),
    )


#: The marks on a template record that a step writes alone.
RECORD_MARKS = ("seen", "update_notified", "stopped", "held_checks")


def mark_community_template(slug: str, version: str, field: str, value) -> bool:
    """One of the record's marks (``RECORD_MARKS``: the daily notice's two,
    what a stopped weekly update had changed, and the checks whose version
    the weekly update held) on the record, in
    one statement, only while the record still names ``version``: an update
    or a weekly take that landed since keeps its own record. False when it
    did not."""
    if field not in RECORD_MARKS:
        raise ValueError(f"not a mark of the record: {field!r}")
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE agents SET community_template_data = jsonb_set(community_template_data, %s::text[], %s::jsonb)"
            " WHERE slug = %s AND community_template_data->>'version' = %s",
            ([field], json.dumps(value), slug, version),
        )
        conn.commit()
    _invalidate_cache()
    return cur.rowcount == 1


def set_community_template_version(slug: str, version: str) -> None:
    """The template version an agent now carries (a template update moves
    it last, after every piece it replaced)."""
    with get_conn() as conn:
        _write_template_version(conn, slug, version)
        conn.commit()
    _invalidate_cache()


def _write_template_version(conn, slug: str, version: str) -> None:
    conn.execute(
        "UPDATE agents SET community_template_version = %s, updated_at = %s WHERE slug = %s",
        (version, _now(), slug),
    )


def move_template_version(slug: str, data: dict, version: str,
                          persona_rows: list[tuple[str, str, str, str | None]], by_sub: str = "") -> None:
    """An update's last write, in ONE transaction: the new record, the
    persona's community rows ``(version, text, why, expected_sha)``, oldest
    first, each the act of ``by_sub`` (empty for the weekly update), and the
    version. So at rest the agent's community's part is the text of the
    version its record names."""
    with get_conn() as conn:
        _write_template_data(conn, slug, data)
        for row_version, text, why, expected in persona_rows:
            db_personas.put(conn, slug, version=row_version, text=text, why=why, by_sub=by_sub,
                            expected_sha=expected)
        _write_template_version(conn, slug, version)
        conn.commit()
    _invalidate_cache()


def get_community_template_data(slug: str) -> dict | None:
    """Return the persisted template JSON for an agent, or None if absent.

    Returns ``None`` for non-existent agents and for the default empty
    object so callers can treat the empty-template case as "no data".
    """
    with get_conn() as conn:
        row = conn.execute(
            "SELECT community_template_data FROM agents WHERE slug = %s",
            (slug,),
        ).fetchone()
    if not row:
        return None
    data = row["community_template_data"]
    return data if data else None


def set_default_for_new_users_role(slug: str, role: str) -> None:
    """Set agents.default_for_new_users_role.

    Empty string disables the auto-attach. Non-empty must be one of
    ``viewer`` / ``editor`` / ``manager`` — the agents table CHECK
    constraint enforces this; the Python guard here gives a friendlier
    error message.
    """
    if role not in _DEFAULT_ROLE_CHOICES:
        raise ValueError(
            f"role must be one of {', '.join(repr(r) for r in _DEFAULT_ROLE_CHOICES)}; got {role!r}"
        )
    with get_conn() as conn:
        conn.execute(
            "UPDATE agents SET default_for_new_users_role = %s, updated_at = %s WHERE slug = %s",
            (role, _now(), slug),
        )
        conn.commit()
    _invalidate_cache()


def list_default_for_new_users_agents() -> list[dict]:
    """Return every agent with a non-empty default_for_new_users_role.

    ``services/community/default_agent_assigner.py`` calls this to find the
    set of agents new users should be auto-attached to.
    """
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM agents "
            "WHERE default_for_new_users_role IS NOT NULL "
            "AND default_for_new_users_role <> '' "
            "ORDER BY slug"
        ).fetchall()
        return [_row_to_dict(r) for r in rows]


def mark_setup_completed(slug: str) -> dict | None:
    """Set agents.setup_completed_at = NOW(). Idempotent."""
    now = _now()
    with get_conn() as conn:
        conn.execute(
            "UPDATE agents SET setup_completed_at = %s, updated_at = %s WHERE slug = %s",
            (now, now, slug),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM agents WHERE slug = %s", (slug,)).fetchone()
        result = _row_to_dict(row) if row else None
    _invalidate_cache()
    return result


def update_agent(slug: str, **fields) -> dict | None:
    """Partial update of agent fields. Returns updated record or None."""
    allowed = {
        "display_name", "admin_only", "execution_path",
        "execution_paths", "default_model", "default_effort",
        "local_only_engines",
        "color", "description", "execution_target", "default_scope",
        "default_for_new_users_role", "collaborative",
        "default_execution_mode", "department_id", "department_level_id",
        "history_retention_days", "team_account", "team_account_floor",
    }
    updates = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if "default_scope" in updates and updates["default_scope"] not in ("user", "agent"):
        raise ValueError(
            f"default_scope must be 'user' or 'agent', got {updates['default_scope']!r}"
        )
    if "default_for_new_users_role" in updates and \
            updates["default_for_new_users_role"] not in _DEFAULT_ROLE_CHOICES:
        raise ValueError(
            f"default_for_new_users_role must be one of "
            f"{', '.join(repr(r) for r in _DEFAULT_ROLE_CHOICES)}; "
            f"got {updates['default_for_new_users_role']!r}"
        )
    if "default_execution_mode" in updates and \
            updates["default_execution_mode"] not in ("", "interactive", "-p"):
        raise ValueError(
            f"default_execution_mode must be one of '', 'interactive', '-p'; "
            f"got {updates['default_execution_mode']!r}"
        )
    if not updates:
        return get_agent(slug)

    updates["updated_at"] = _now()
    set_clause = ", ".join(f"{k} = %s" for k in updates)
    values = list(updates.values()) + [slug]

    placing = str(updates.get("department_id") or "")
    with get_conn() as conn:
        # A placement into a department (validated by the caller, the
        # placement rule's: services/departments/assignment) fills the
        # department's empty place for the agent's template in the same
        # transaction, the place locked first.
        template = db_departments.lock_place(conn, slug, placing) if placing else ""
        written = conn.execute(f"UPDATE agents SET {set_clause} WHERE slug = %s", values).rowcount
        if template and written:
            db_departments.fill_place(conn, slug, placing, template)
        conn.commit()
        row = conn.execute("SELECT * FROM agents WHERE slug = %s", (slug,)).fetchone()
        result = _row_to_dict(row) if row else None
    _invalidate_cache()
    return result


def delete_agent(slug: str) -> bool:
    """Delete an agent and ALL data tied to it. Returns True if deleted.

    Deleting an agent is a full, clean teardown — after it (and the folder +
    recover-bin removal the API endpoint does), no row, file, session, chat, or
    machine attachment for this slug survives, so reinstalling the same slug
    starts from a blank slate (no stale remote-machine binding, no resurrectable
    chat URL). The whole thing runs in ONE transaction.

    Removed here:
      - MCP + RBAC: agent_mcps, agent_skills, user_agents,
        agent_delegation_targets, agent_browser_origins, agent_account_bindings
        (per-user MCP creds), service_agent_bindings, mcp_assignment_requests.
      - department_set_members: the places the agent filled are emptied
        (``agent=''``), the department's record of its set stays.
      - Scheduled items: dynamic_tasks, triggers, notifications +
        notification_deliveries; task_runs (execution history).
      - Chats: chat_search (no FK) + chats — the latter cascades to
        chat_messages / chat_plans / media_tokens via their chat_id FK. Covers
        both dashboard chats AND task-run rows (id ``task-…``), so a deleted
        agent's chat URLs (``/chat/<slug>/<id>``) 404 instead of replaying.
        Chatless media_tokens rows stamped with the agent (workspace mints,
        task-session artifacts) are deleted directly. pinned_apps rows
        (app registry) and pinned_files rows (Dock file pins) likewise.
      - Remote-machine attachments: user_remote_targets (personal overrides);
        agent_remote_targets (admin defaults) cascade via their agents-FK.
      - File-sync state: sync_state, file_tombstones, file_author.
      - recover_bin metadata rows (the captured bytes under
        ``RECOVER_BIN_DIR/<slug>/`` are unlinked at the FS layer by the caller).
      - agent_api_keys (programmatic keys) + usage_records (per-agent cost
        ledger).
      - webhook_subscriptions: any remaining rows (the endpoint already ran the
        vendor-side DELETE for service-scope rows via cleanup_agent_subscriptions
        before this).
      - agent_memory_settings cascades via its agents-FK. Memory/workspace file
        content lives under the agent folder and is removed when it's unlinked.

    DETACHED (not deleted): phone_routes — telephony routes are admin-provisioned
    resources (DID + PBX binding), so the row survives with ``agent=''`` and
    ``enabled=FALSE`` for an admin to reassign, rather than tearing down the PBX.
    """
    with get_conn() as conn:
        # About 35 DELETEs in one transaction: a large agent's teardown must
        # not be cut by the pool's 300 s statement timeout halfway (the
        # transaction rolls back whole and the API answers 500 with the agent
        # still there), and one blocked behind a stuck lock must fail rather
        # than hold a pooled connection for ever (the lanes set no lock
        # timeout of their own). Both LOCAL: the connection returns to the
        # pool with its defaults.
        conn.execute("SET LOCAL statement_timeout = '30min'")
        conn.execute("SET LOCAL lock_timeout = '60s'")
        # MCP + RBAC
        conn.execute("DELETE FROM agent_mcps WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM agent_skills WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM chat_cards WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM user_agents WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM agent_delegation_targets WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM agent_delegation_targets WHERE target_agent = %s", (slug,))
        # Its tool jobs hold its people's words; a running one stops at its next beat.
        conn.execute("DELETE FROM tool_jobs WHERE agent = %s", (slug,))
        # A department's place the agent filled is emptied, never left naming
        # a slug a later agent may take.
        conn.execute("UPDATE department_set_members SET agent = '' WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM knowledge_libraries WHERE source_agent = %s", (slug,))
        conn.execute("DELETE FROM knowledge_library_attachments WHERE source_agent = %s", (slug,))
        conn.execute("DELETE FROM knowledge_library_attachments WHERE consumer_agent = %s", (slug,))
        conn.execute("DELETE FROM agent_browser_origins WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM agent_outside WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM agent_outside_tools WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM agent_outside_apps WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM external_identities WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM conversation_records WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM outside_notes WHERE agent = %s", (slug,))
        # A chat's choice among the agent's accounts goes with the accounts
        # (its foreign key cascades too: named here for the delete's own list).
        conn.execute("DELETE FROM chat_account_choices WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM chat_service_account_choices WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM agent_account_bindings WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM service_agent_bindings WHERE agent_name = %s", (slug,))
        conn.execute("DELETE FROM mcp_assignment_requests WHERE agent_slug = %s", (slug,))
        # Scheduled items + their delivery rows.
        conn.execute("DELETE FROM dynamic_tasks WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM triggers WHERE agent = %s", (slug,))
        conn.execute(
            "DELETE FROM notification_deliveries "
            "WHERE notification_id IN (SELECT id FROM notifications WHERE agent_slug = %s)",
            (slug,),
        )
        conn.execute("DELETE FROM notifications WHERE agent_slug = %s", (slug,))
        # A notice delivered with no scheduled notification behind it (a run's,
        # a kept copy's) stays in its person's inbox.
        # The merge bases of the libraries it read and served, in this
        # transaction: a new agent of the same name merges from none, also
        # when the server stops before the mirror's teardown runs.
        conn.execute("DELETE FROM library_mirror_state WHERE consumer_agent = %s OR source_agent = %s",
                     (slug, slug))
        # Chats + their search index. chat_messages / chat_plans / media_tokens
        # cascade off the chats delete via their chat_id FK; chat_search has no FK.
        conn.execute("DELETE FROM chat_search WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM chats WHERE agent = %s", (slug,))
        # The moves of the agent's chats (their files went with the chats),
        # and the sessions an engine switch left.
        conn.execute("DELETE FROM chat_moves WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM engine_switch_leftovers WHERE agent = %s", (slug,))
        # Chatless capability tokens stamped with this agent (workspace mints,
        # task-session artifacts) — their files live under the agent folder
        # being removed, so the rows would only ever serve 404s.
        conn.execute("DELETE FROM media_tokens WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM wopi_document_bases WHERE agent = %s", (slug,))
        # Pinned apps registry (shared + every user's personal rows —
        # their HTML files live under the agent folder being removed).
        conn.execute("DELETE FROM pinned_apps WHERE agent = %s", (slug,))
        # Shares that place apps of OTHER agents here: the
        # agent's own shares cascaded with its rows above; a person's app
        # accepted into this agent returns to their section unplaced.
        from storage.sharing import share_store
        conn.execute("DELETE FROM shares WHERE grantee_agent = %s", (slug,))
        conn.execute(
            "UPDATE shares SET placed_agent = NULL, decision = %s "
            "WHERE placed_agent = %s AND revoked_at IS NULL",
            (share_store.PENDING, slug),
        )
        conn.execute("DELETE FROM share_placement_hides WHERE agent = %s", (slug,))
        # Dock file pins — references into the agent folder being removed
        # (scope rows for this agent's chats already died with the chats
        # delete above; this covers pins this agent placed on OTHER agents'
        # project docks too, since the files they point at are gone).
        conn.execute("DELETE FROM pinned_files WHERE agent = %s", (slug,))
        # Remote-machine attachments (personal; admin defaults cascade via FK).
        conn.execute("DELETE FROM user_remote_targets WHERE agent_slug = %s", (slug,))
        # File-sync bookkeeping.
        conn.execute("DELETE FROM sync_state WHERE agent_slug = %s", (slug,))
        conn.execute("DELETE FROM file_tombstones WHERE agent_slug = %s", (slug,))
        conn.execute("DELETE FROM file_author WHERE agent_slug = %s", (slug,))
        # Recover-bin metadata (captured bytes unlinked separately by the caller).
        conn.execute("DELETE FROM recover_bin WHERE agent_slug = %s", (slug,))
        # Programmatic agent API keys (dead once the agent is gone).
        conn.execute("DELETE FROM agent_api_keys WHERE agent = %s", (slug,))
        # Task-run history + per-agent usage/cost ledger.
        conn.execute("DELETE FROM task_runs WHERE agent = %s", (slug,))
        conn.execute("DELETE FROM usage_records WHERE agent = %s", (slug,))
        # Checks: the index and the settings cascade off the
        # agents FK; the verdict store has none.
        conn.execute("DELETE FROM check_verdicts WHERE agent = %s", (slug,))
        # Webhook trigger subscriptions. The endpoint's cleanup_agent_subscriptions
        # already ran the vendor-side DELETE for service-scope rows before we got
        # here; this drops any remaining rows so none reference the dead slug.
        conn.execute("DELETE FROM webhook_subscriptions WHERE agent = %s", (slug,))
        # Telephony routes are admin-provisioned resources (a DID + PBX binding),
        # so they are NOT deleted — just DETACH the agent and park the route
        # (disabled) for an admin to reassign. No PBX de-provisioning is needed:
        # the route and its provisioning survive, only the agent binding is cleared.
        conn.execute(
            "UPDATE phone_routes SET agent = '', enabled = FALSE, updated_at = %s "
            "WHERE agent = %s",
            (_now(), slug),
        )
        cursor = conn.execute("DELETE FROM agents WHERE slug = %s", (slug,))
        conn.commit()
        deleted = cursor.rowcount > 0
    _invalidate_cache()
    with _paused_lock:
        store_paused(_paused - {slug})
    # The quota release (services/agents/agent_provisioning.py).
    if deleted:
        _run_hooks(_deleted_hooks, "deleted", slug)
    return deleted


# ---------------------------------------------------------------------------
# Slug Utilities
# ---------------------------------------------------------------------------

def sanitize_slug(name: str) -> str:
    """Convert a display name to a valid slug."""
    slug = name.lower().strip()
    slug = re.sub(r"[^a-z0-9\-]", "-", slug)
    slug = re.sub(r"-+", "-", slug).strip("-")
    return slug[:40]


# Slugs an agent may not take: the words the platform's paths and names use
# for itself, and the two a meeting transcript gives the people's entries and
# the platform's own lines (an agent named so would be read as one of them).
# A new agent only, created or installed from a template: an agent that holds
# one from an earlier release keeps it.
RESERVED_AGENT_SLUGS = frozenset(
    {"admin", "internal", "api", "auth", "me", "system", "proxy", "setup", "user"})


def reserved_slug_refusal(slug: str) -> str | None:
    """The sentence refusing ``slug`` to a new agent, or None when it may
    take it."""
    if slug in RESERVED_AGENT_SLUGS:
        return f"'{slug}' is reserved by OtoDock. Pick another ID."
    return None


def _get_execution_paths(agent_data: dict | None) -> list[str]:
    """The engines an agent may run on: the primary first, then the stored
    extras (the allowlist; a person's session takes its own engine among
    them, ``services/engines/engine_resolution.py``)."""
    primary = ((agent_data or {}).get("execution_path")
               or DEFAULT_EXECUTION_PATH)
    extra_json = (agent_data or {}).get("execution_paths", "")
    extra = []
    if extra_json:
        try:
            extra = json.loads(extra_json)
        except (json.JSONDecodeError, TypeError):
            extra = []
    # Primary first, then extras (deduped)
    paths = [primary]
    for p in extra:
        if p not in paths:
            paths.append(p)
    return paths



def _get_local_only_engines(agent_data: dict | None) -> list[str]:
    """The engines of the allowlist on which the agent runs local models
    only (``agents.local_only_engines``, a JSON list; a bad value reads as
    none)."""
    raw = (agent_data or {}).get("local_only_engines", "")
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(value, list):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out

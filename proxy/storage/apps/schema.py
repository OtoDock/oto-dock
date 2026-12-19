"""Schema for the apps domain: the pinned apps registry, the per-person hides,
the state document, handler deliveries, secrets and the record of an agent's
community catalog apps; their forward migrations in ``migrate_apps``.

Called by ``storage.schema`` (``init_schema`` in foreign-key order, ``migrate_apps``
from ``run_migrations``); every statement is idempotent.
"""

import json
import logging
from datetime import datetime, timezone

from auth import roles
from storage.schema_base import _column_exists

logger = logging.getLogger("otodock.storage")


def init_pinned_apps(conn) -> None:
    """Pinned apps registry (standing agent-authored dashboards)."""
    # One row per pinned app (``storage/apps/db_apps.py``). The HTML content is a
    # workspace file at ``rel_path`` (agent-dir-relative) — the row is the
    # registry: identity, tab order, and the user-approved declared-actions
    # manifest. ``owner_sub`` is NULL for shared rows — a deliberate deviation
    # from the ``''`` convention (media_tokens): the users-FK CASCADE that
    # cleans personal rows on user delete needs NULL, not ''. ``username`` is
    # the filesystem slug ('' = shared) used for path anchoring and the
    # per-scope UNIQUE. ``actions_approved_sig`` holds sha256(canonical
    # manifest JSON) at approval time — any manifest change breaks it, so
    # actions stay dead until re-approved. ``hidden`` is the dashboard-side
    # SOFT unpin: the row (manifest + approval) survives so an agent re-pin
    # of the same slug restores the app without re-approval; the agent-side
    # unpin_app hook is the hard delete. ``scope_chat_id`` /
    # ``scope_project_id`` (at most one set — the Dock feature): a scoped row
    # is a per-chat / per-project pinned dashboard shown on the chat's Dock
    # overlay instead of the standing apps strip; exactly one per scope
    # (partial unique indexes — created in ``run_migrations`` because a
    # pre-existing install runs this CREATE-IF-NOT-EXISTS before the columns
    # exist). Inline constraints only (NEVER ``ALTER ADD CONSTRAINT`` —
    # conftest pool deadlock), so pre-existing installs get the scope XOR
    # from the store layer, not the CHECK.
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pinned_apps (
            id            TEXT PRIMARY KEY,
            agent         TEXT NOT NULL,
            owner_sub     TEXT REFERENCES users(sub) ON DELETE CASCADE,
            username      TEXT NOT NULL DEFAULT '',
            slug          TEXT NOT NULL,
            title         TEXT NOT NULL DEFAULT '',
            rel_path      TEXT NOT NULL,
            actions       TEXT NOT NULL DEFAULT '[]',
            actions_approved_sig TEXT NOT NULL DEFAULT '',
            approved_by   TEXT NOT NULL DEFAULT '',
            -- The approving person's role on the agent when they approved
            -- ('' for a template's consent and an approval from before 2.1).
            approved_role TEXT NOT NULL DEFAULT '',
            position      INTEGER NOT NULL DEFAULT 0,
            hidden        BOOLEAN NOT NULL DEFAULT FALSE,
            scope_chat_id    TEXT,
            scope_project_id TEXT,
            -- The release copy viewers are served (agent-dir-relative path
            -- under app-releases/ and its sha256); empty = not deployed
            -- yet, the working file serves (the upgrade path).
            release_path  TEXT NOT NULL DEFAULT '',
            release_sha256 TEXT NOT NULL DEFAULT '',
            -- Folder apps: 'file' (one html) or 'folder' (a
            -- release directory, a server); the deploy state is idle or
            -- pending ("deploying" is the in-process lock, never stored);
            -- the per-app approval switch and the release waiting for it;
            -- the two manifest blocks the runtime signs with the actions.
            kind          TEXT NOT NULL DEFAULT 'file',
            deploy_state  TEXT NOT NULL DEFAULT 'idle',
            deploy_requires_approval BOOLEAN NOT NULL DEFAULT FALSE,
            pending_release INTEGER NOT NULL DEFAULT 0,
            files         TEXT NOT NULL DEFAULT '',
            egress        TEXT NOT NULL DEFAULT '',
            -- Handlers / Bindings: three more signed blocks,
            -- and `requires` (what the app needs to work), which grants
            -- nothing and is therefore not part of the signature.
            handlers      TEXT NOT NULL DEFAULT '',
            exports       TEXT NOT NULL DEFAULT '',
            bindings      TEXT NOT NULL DEFAULT '',
            requires      TEXT NOT NULL DEFAULT '',
            -- Steps: the scripts handlers run instead of the
            -- server route, with their content hashes; signed.
            steps         TEXT NOT NULL DEFAULT '',
            -- Secrets: the declared secret names, whether each
            -- is required and where the platform sends it; signed. The
            -- values live in app_secrets, never here.
            secrets       TEXT NOT NULL DEFAULT '',
            -- Inbound hooks: the public routes a vendor may call,
            -- the scheme and the secret each is verified with, the handler
            -- each wakes; signed.
            inbound       TEXT NOT NULL DEFAULT '',
            -- What the app is for, in one line from its app.json; never
            -- signed (the approval card and describe_app show it).
            description   TEXT NOT NULL DEFAULT '',
            -- When the manifest's approval was given ('' before 2.1 and
            -- while none stands): a copy's follow card shows it.
            actions_approved_at TEXT NOT NULL DEFAULT '',
            -- External links: what a link may do — the hosts the
            -- host page may open, the paths that need a challenge, the
            -- session cookie's lifetime; signed.
            external      TEXT NOT NULL DEFAULT '',
            -- Per-user template apps: the
            -- template and app slug a seeded row came from ('' = the
            -- member's own app, never touched by a seed or an update), and
            -- why a seeded row is hidden ('opted_out' = the owner purged or
            -- unpinned it, never re-seeded; 'removed' = a membership
            -- removal, restored on re-attach).
            template_ref  TEXT NOT NULL DEFAULT '',
            template_state TEXT NOT NULL DEFAULT '',
            from_template TEXT NOT NULL DEFAULT '',
            from_version  TEXT NOT NULL DEFAULT '',
            follows       TEXT NOT NULL DEFAULT '',
            created_at    TEXT NOT NULL,
            updated_at    TEXT NOT NULL,
            UNIQUE (agent, username, slug),
            CHECK (scope_chat_id IS NULL OR scope_project_id IS NULL)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pinned_apps_agent ON pinned_apps (agent)"
    )


def init_pinned_app_user_hides(conn) -> None:
    """Per-user hides of SHARED pinned apps (S2 of the shared-dashboards
    unit): a viewer removing a team dashboard from THEIR OWN strip must not
    hide it for the team — ``pinned_apps.hidden`` is the global soft-unpin
    (editor+ only), this table is the personal one (any role). One row =
    "this user hid this shared app for themselves"; restore = delete the
    row. Personal pins never get rows here (they already belong to one
    user). Both FKs CASCADE so app hard-deletes and user deletes reap
    hides for free. Whole-table CREATE in init (new-table pattern —
    converges existing installs on startup, no migration needed)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS pinned_app_user_hides (
            app_id     TEXT NOT NULL REFERENCES pinned_apps(id) ON DELETE CASCADE,
            user_sub   TEXT NOT NULL REFERENCES users(sub) ON DELETE CASCADE,
            created_at TEXT NOT NULL,
            PRIMARY KEY (app_id, user_sub)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_app_user_hides_user "
        "ON pinned_app_user_hides (user_sub)"
    )


def init_app_state(conn) -> None:
    """The per-app state document: one JSON
    object per pinned app that the agent writes and every viewer's page
    reads, so an app's data changes without a re-pin of its HTML. ``doc``
    is the canonical JSON text (TEXT like ``pinned_apps.actions``; nothing
    queries inside it), ``rev`` grows by one per write so a page can drop
    a stale delivery. The FK CASCADE ties it to the row: a hard unpin, an
    agent delete or a user delete reaps it; a soft unpin keeps the row and
    therefore the state. Whole-table CREATE in init (new-table pattern)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_state (
            app_id     TEXT PRIMARY KEY REFERENCES pinned_apps(id) ON DELETE CASCADE,
            doc        TEXT NOT NULL DEFAULT '{}',
            rev        INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            updated_by TEXT NOT NULL DEFAULT ''
        )
    """)


def init_app_handler_deliveries(conn) -> None:
    """A handler fire that must not be lost: one row
    per wake of an app's server, written before anything wakes, claimed by
    the drain with a lease (`inflight`, `next_at` = the lease end), retried
    on 5xx and timeouts, `dead` on 4xx or after the last attempt. The FK
    CASCADE ties it to the app row like `app_state`. `event_id` carries a
    caller's idempotency key (`X-OtoDock-Event-Id`, or the emitter's
    sequence for a cross-app event); the partial unique index makes a
    replay a no-op. Whole-table CREATE in init (new-table pattern)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_handler_deliveries (
            id          TEXT PRIMARY KEY,
            app_id      TEXT NOT NULL REFERENCES pinned_apps(id) ON DELETE CASCADE,
            handler     TEXT NOT NULL,
            event       TEXT NOT NULL,
            payload     JSONB NOT NULL DEFAULT '{}',
            event_id    TEXT NOT NULL DEFAULT '',
            trigger_id  TEXT,
            task_run_id TEXT,
            attempts    INTEGER NOT NULL DEFAULT 0,
            status      TEXT NOT NULL DEFAULT 'pending',
            next_at     TEXT NOT NULL,
            claimed_at  TEXT,
            done_at     TEXT,
            last_error  TEXT NOT NULL DEFAULT '',
            created_at  TEXT NOT NULL,
            -- Steps: a step's verdict — the exit
            -- code, the first 32 KB of its output, where it ran (`local`
            -- or a machine id) and when it started.
            exit_code   INTEGER,
            output      TEXT NOT NULL DEFAULT '',
            ran_on      TEXT NOT NULL DEFAULT '',
            started_at  TEXT
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_app_deliveries_due "
        "ON app_handler_deliveries (status, next_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_app_deliveries_app "
        "ON app_handler_deliveries (app_id, status)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_app_deliveries_event "
        "ON app_handler_deliveries (app_id, handler, event_id) WHERE event_id <> ''"
    )


def init_app_secrets(conn) -> None:
    """The values behind an app's declared secrets: one
    row per (app, name), the value Fernet-encrypted with the credential
    store's key, who set it and when — never the value in clear, never in a
    manifest, a release or a synced tree. The FK CASCADE ties it to the app
    row: a hard unpin or a purge drops the values with the row, a soft unpin
    keeps them. Whole-table CREATE in init (new-table pattern)."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_secrets (
            app_id      TEXT NOT NULL REFERENCES pinned_apps(id) ON DELETE CASCADE,
            name        TEXT NOT NULL,
            value_enc   TEXT NOT NULL,
            set_by      TEXT NOT NULL DEFAULT '',
            updated_at  TEXT NOT NULL,
            PRIMARY KEY (app_id, name)
        )
    """)


def migrate_apps(conn) -> None:
    """The apps domain's forward migrations on an existing install: the columns
    each app feature added to ``pinned_apps`` and ``app_handler_deliveries``,
    and the one-per-scope indexes on two of them."""
    # Dashboard soft-unpin for pinned apps (ADD COLUMN
    # IF NOT EXISTS is idempotent — no information_schema probe needed).
    conn.execute(
        "ALTER TABLE pinned_apps "
        "ADD COLUMN IF NOT EXISTS hidden BOOLEAN NOT NULL DEFAULT FALSE"
    )
    # App releases. Empty on every pre-existing row = the
    # working file keeps serving until the app is pinned again.
    conn.execute(
        "ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS release_path TEXT NOT NULL DEFAULT ''"
    )
    conn.execute(
        "ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS release_sha256 TEXT NOT NULL DEFAULT ''"
    )
    # Folder apps. Every pre-existing row is a
    # single-file app with nothing pending and no extra manifest blocks.
    for ddl in (
        "kind TEXT NOT NULL DEFAULT 'file'",
        "deploy_state TEXT NOT NULL DEFAULT 'idle'",
        "deploy_requires_approval BOOLEAN NOT NULL DEFAULT FALSE",
        "pending_release INTEGER NOT NULL DEFAULT 0",
        "files TEXT NOT NULL DEFAULT ''",
        "egress TEXT NOT NULL DEFAULT ''",
    ):
        conn.execute(f"ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS {ddl}")
    # Handlers, exports, bindings and requires.
    # Empty on every pre-existing row, so no
    # approval changes: the signature covers a block only once it holds
    # something.
    for ddl in (
        "handlers TEXT NOT NULL DEFAULT ''",
        "exports TEXT NOT NULL DEFAULT ''",
        "bindings TEXT NOT NULL DEFAULT ''",
        "requires TEXT NOT NULL DEFAULT ''",
    ):
        conn.execute(f"ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS {ddl}")
    # App steps, one more signed block; empty
    # on every pre-existing row, so no approval changes. The delivery table
    # gains the step's verdict columns the same day.
    conn.execute("ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS steps TEXT NOT NULL DEFAULT ''")
    # 2.1: an app's one-line description, unsigned; '' until its next deploy.
    conn.execute("ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS description TEXT NOT NULL DEFAULT ''")
    # 2.1: when the manifest's approval was given; '' on an approval from before.
    conn.execute("ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS actions_approved_at TEXT NOT NULL DEFAULT ''")
    for ddl in (
        "exit_code INTEGER",
        "output TEXT NOT NULL DEFAULT ''",
        "ran_on TEXT NOT NULL DEFAULT ''",
        "started_at TEXT",
    ):
        conn.execute(f"ALTER TABLE app_handler_deliveries ADD COLUMN IF NOT EXISTS {ddl}")
    # App secrets, one more signed block;
    # empty on every pre-existing row, so no approval changes. The values
    # table is created by init_app_secrets.
    conn.execute("ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS secrets TEXT NOT NULL DEFAULT ''")
    # Inbound hooks, one more signed
    # block; empty on every pre-existing row.
    conn.execute("ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS inbound TEXT NOT NULL DEFAULT ''")
    # What a link may do, one more
    # signed block; empty on every pre-existing row.
    conn.execute("ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS external TEXT NOT NULL DEFAULT ''")
    # Template-seeded apps, a bundle's origin and (1.9.1) the source a copy follows; empty on old rows.
    for column in ("template_ref", "template_state", "from_template", "from_version", "follows"):
        conn.execute(f"ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS {column} TEXT NOT NULL DEFAULT ''")
    # Chat/project-scoped pins (the Dock). The one-per-scope
    # partial unique indexes live HERE, not in init_pinned_apps: on a
    # pre-existing install the CREATE-IF-NOT-EXISTS no-ops before these
    # columns exist, so an index in init would reference a missing column.
    # The scope XOR CHECK stays in-CREATE only (never ALTER ADD CONSTRAINT).
    conn.execute(
        "ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS scope_chat_id TEXT"
    )
    conn.execute(
        "ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS scope_project_id TEXT"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_pinned_apps_scope_chat "
        "ON pinned_apps (scope_chat_id) WHERE scope_chat_id IS NOT NULL"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_pinned_apps_scope_project "
        "ON pinned_apps (scope_project_id) WHERE scope_project_id IS NOT NULL"
    )
    # 2.1: an item's chat (services/apps/item_chats.py).
    init_app_item_chats(conn)
    init_catalog_apps(conn)
    migrate_catalog_apps(conn)
    migrate_approved_role(conn)


def init_app_item_chats(conn) -> None:
    """One chat per item of an app: the chat a session linked to the item's
    key, which a prompt button naming ``chat_of`` sends to
    (``services/apps/item_chats.py``). The newest link of an item wins. The
    foreign keys reap a row with its app (a purge, an agent delete) and with
    its chat. Whole-table CREATE, run on every start by ``migrate_apps``, so
    an install from before it gets the table."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS app_item_chats (
            app_id    TEXT NOT NULL REFERENCES pinned_apps(id) ON DELETE CASCADE,
            item      TEXT NOT NULL,
            chat_id   TEXT NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
            linked_at TEXT NOT NULL,
            PRIMARY KEY (app_id, item)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_app_item_chats_chat ON app_item_chats (chat_id)")


def init_catalog_apps(conn) -> None:
    """The record of each app an agent holds from the community catalog
    (``storage/apps/db_catalog_apps.py``): one row per agent and app slug,
    removed with its agent. Whole-table CREATE, run on every start by
    ``migrate_apps``, so an install from before it gets the table."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS catalog_apps (
            agent        TEXT NOT NULL REFERENCES agents(slug) ON DELETE CASCADE,
            slug         TEXT NOT NULL,
            template     TEXT NOT NULL DEFAULT '',
            entry        TEXT NOT NULL DEFAULT '',
            kind         TEXT NOT NULL,
            version      TEXT NOT NULL DEFAULT '',
            item         JSONB NOT NULL DEFAULT '{}'::jsonb,
            consent      JSONB NOT NULL DEFAULT '{}'::jsonb,
            lineage_done BOOLEAN NOT NULL DEFAULT FALSE,
            installed_by TEXT NOT NULL DEFAULT '',
            installed_at TEXT NOT NULL,
            updated_at   TEXT NOT NULL,
            PRIMARY KEY (agent, slug)
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_apps_entry ON catalog_apps (entry) WHERE entry <> ''")
    # The entry's version its managers were last told of (the daily sweep).
    conn.execute("ALTER TABLE catalog_apps ADD COLUMN IF NOT EXISTS notified_version TEXT NOT NULL DEFAULT ''")
    # When the daily notice first saw that version: the weekly update waits a day after it.
    conn.execute("ALTER TABLE catalog_apps ADD COLUMN IF NOT EXISTS notified_at TEXT NOT NULL DEFAULT ''")


# The template record's lists and the kind each one holds.
_TEMPLATE_APP_LISTS = (("apps", "agent"), ("user_apps", "user"))


def migrate_catalog_apps(conn) -> None:
    """One-shot: the apps a template brought, which an agent's template
    record kept in ``community_template_data`` (``apps``, ``user_apps``,
    ``consent.apps``), become rows of ``catalog_apps``. One savepoint for each
    agent, so an agent's rows and its record move together. Only what moved
    leaves the record: an item that is not an object or has no slug stays
    where it was, and a list that is not a list is left whole. No file is
    read and no app row changes. Flag-guarded: a restored backup from before
    it moves at its first start. The flag waits for a move with no failed
    agent, so a start after a failure tries that agent again; the agents that
    moved hold no app list any more and are not selected."""
    flag = "catalog_apps_moved"
    if conn.execute("SELECT 1 FROM platform_settings WHERE key = %s", (flag,)).fetchone():
        return
    now = datetime.now(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT slug, community_template_data FROM agents "
        "WHERE community_template_data ? 'apps' OR community_template_data ? 'user_apps'"
    ).fetchall()
    failed = False
    for r in rows:
        data = r["community_template_data"]
        if isinstance(data, str):
            data = json.loads(data or "{}")
        if not isinstance(data, dict):
            continue
        conn.execute("SAVEPOINT catalog_apps_agent")
        try:
            _move_template_apps(conn, r["slug"], data, now)
            conn.execute("RELEASE SAVEPOINT catalog_apps_agent")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT catalog_apps_agent")
            logger.exception("Agent %s: its template apps were not moved to their records", r["slug"])
            failed = True
    if failed:
        return
    conn.execute(
        "INSERT INTO platform_settings (key, value) VALUES (%s, 'done') ON CONFLICT (key) DO NOTHING", (flag,))


def _move_template_apps(conn, agent: str, data: dict, now: str) -> None:
    held = data.get("consent")
    consent: dict = held if isinstance(held, dict) else {}
    held_apps = consent.get("apps")
    consents: dict = held_apps if isinstance(held_apps, dict) else {}
    moved: set[str] = set()
    for key, kind in _TEMPLATE_APP_LISTS:
        items = data.get(key)
        if not isinstance(items, list):
            continue
        left = []
        for item in items:
            slug = item.get("slug") if isinstance(item, dict) else None
            if not isinstance(slug, str) or not slug:
                left.append(item)
                logger.warning("Agent %s: a template app without a slug stays in its record", agent)
                continue
            entry = consents.get(slug)
            inserted = conn.execute(
                """INSERT INTO catalog_apps (agent, slug, template, entry, kind, version, item, consent,
                                             installed_by, installed_at, updated_at)
                   VALUES (%s, %s, %s, '', %s, %s, %s::jsonb, %s::jsonb, '', %s, %s)
                   ON CONFLICT (agent, slug) DO NOTHING RETURNING slug""",
                (agent, slug, str(data.get("slug") or ""), kind, str(data.get("version") or ""),
                 json.dumps(item), json.dumps(entry if isinstance(entry, dict) else {}), now, now)).fetchone()
            if inserted is None:
                # Another app holds the name (a lone app added after a failed
                # move): the item and its consent stay where they were.
                left.append(item)
                logger.warning("Agent %s: app %s stays in its template's record, another app holds its name",
                               agent, slug)
                continue
            moved.add(slug)
        if left:
            data[key] = left
        else:
            data.pop(key)
    if isinstance(consent.get("apps"), dict):
        for slug in moved:
            consents.pop(slug, None)
        if not consents:
            consent.pop("apps")
    conn.execute("UPDATE agents SET community_template_data = %s::jsonb WHERE slug = %s",
                 (json.dumps(data), agent))


def migrate_approved_role(conn) -> None:
    """The role an approval was given with (``db_apps.approve_app_actions``).
    Empty on every row approved before it: no role is guessed for an
    approval whose approver's role on the day is not known, so a team app's
    script waits for a manager's approval (``app_steps.approver_grants``).

    Added once, in the transaction that adds the column: a Dock app (pinned
    to one chat or project) whose approver holds no right on it becomes
    unapproved and asks for approval as any unapproved app does. Such a row
    may carry an approval its earlier owner or agent gave, which a press
    judged on its approver before the column and no press judges now; the
    data cannot tell it from a Dock app whose approver lost the right since.
    The right: a platform admin, the owner of a personal row, an editor or
    a manager of a team row's agent. A standing app is not touched."""
    if _column_exists(conn, "pinned_apps", "approved_role"):
        return
    conn.execute("ALTER TABLE pinned_apps ADD COLUMN IF NOT EXISTS approved_role TEXT NOT NULL DEFAULT ''")
    conn.execute(
        "UPDATE pinned_apps p SET actions_approved_sig='', approved_by='', actions_approved_at='' "
        "WHERE (p.scope_chat_id IS NOT NULL OR p.scope_project_id IS NOT NULL) "
        "AND p.actions_approved_sig <> '' "
        "AND NOT EXISTS (SELECT 1 FROM users u WHERE u.sub = p.approved_by AND u.role = %s) "
        "AND (p.owner_sub IS NULL OR p.owner_sub <> p.approved_by) "
        "AND NOT (p.owner_sub IS NULL AND EXISTS (SELECT 1 FROM user_agents ua WHERE ua.sub = p.approved_by "
        "AND ua.agent = p.agent AND ua.agent_role IN (%s, %s)))",
        (roles.ADMIN, roles.MANAGER, roles.EDITOR),
    )

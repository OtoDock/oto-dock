"""The listing job: one MCP server started for one agent the way an app
button starts it (``services/apps/headless_exec.open_manager``), so its tool
list is read and the labels the tools carry land in ``mcp_tool_labels``
(``core/layers/direct/mcp.py`` records them at every start), then closed.
The Outside people picks read those labels: a Read only pick gives the
functions the maker labelled read-only, so a server is listed when a
manager enables it on an agent, when a pick lands on a server never listed,
and again when the server is updated or reinstalled (a maker's relabel then
reaches the picks and the managers' notice). The first start of a new
platform version lists again the tools that ship with it
(``relist_bundled_after_upgrade``). The manager's build admits its
server whatever kind of session the manifest keeps it out of and whatever
limit the agent has: it reads a list and calls no function. Best effort
and bounded: a failure logs one
line and the page shows the server as unlisted. The server runs where an
app button's does: on the compute machine that serves the platform's place.
With none connected, the listing runs at the next sign-in of one
(``retry_owed``). A server its manifest places on a person's or an admin's
machine is not listed here.

A server with no labels is owed a listing, a fact of the database that a
restart keeps. A usable key or account that arrives for it lists it again
(``credential_arrived``, the one door every save and connect calls): in the
agent's scope for an admin's instance or key and an account a manager adds to
the agent, in a person's own scope for that person's key or account. In the
agent's scope it lists with the default account of the agent's own set, which
answers only while its owner manages the agent. The labels are per server and
serve every person: every tool runs from a package installed here or from its
vendor's server at its manifest's own address, so a member's read keeps them
too.

It also keeps what a tool's program answered when a session started it (its
handshake and its lists, ``mcp_tool_listings``), so the next session of the
same agent and person answers the engine from it and starts the program only
at the agent's first call (the stand-in, ``core/stdio_path_interceptor.py``,
and Direct LLM's own client). A saved answer is keyed by a fingerprint of the
tool's version, account, command line and environment, served only to the
agent and person it was saved for, and never a source of labels: the four
hints of each tool come from the labels above, which only the platform's own
reads write.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Iterable, Iterator

import config
from core.session.visibility import SCOPE_AGENT, SCOPE_USER
from core.stdio_path_interceptor import STANDIN_ENV
from services.mcp import mcp_permissions, mcp_registry, outside_picks
from services.mcp.mcp_manifest_types import ToolArgPathDeclaration, is_stdio_transport

__all__ = ["STANDIN_ENV"]

logger = logging.getLogger("otodock.mcp")

LIST_TIMEOUT_S = 30.0
#: The listing's own session ids start with this: its handshake at the
#: gateway is no arrival (``session_served``).
LISTING_PREFIX = "list"
#: After a listing that got no tool, the same scope's next arrival for that
#: server waits this long, so a person who saves again and again starts one
#: listing, not one per save.
COOL_DOWN_S = 60.0
#: The owner of every listing's background job (``core.background``).
OWNER = "tool-listing"
#: The listings refused because no compute machine was connected, each with
#: the person whose scope it was asked in ("" for the agent's): they run at
#: the next sign-in (``retry_owed``). In memory, as the jobs are.
_owed: set[tuple[str, str, str]] = set()
#: Per server key: the arrival listing it now, the one arrival waiting
#: behind it ``(mcp, agents, person)``, and until when a scope whose listing
#: got no tool waits ``(server, agent, person)``.
_running: set[str] = set()
_pending: dict[str, tuple[str, tuple[str, ...], str, bool, bool]] = {}
_quiet: dict[tuple[str, str, str], float] = {}
#: The walker's queue (``_walk``): the listings of a start and those a
#: sign-in owes, each ``(mcp, agents, person, or_agent)``, run one after
#: another; ``_walking`` while one walker runs them.
_walk_queue: list[tuple[str, tuple[str, ...], str, bool]] = []
_walking = False
#: Seam for tests (patch this, not the global clock).
_monotonic = time.monotonic


def server_key_of(mcp_name: str) -> str:
    manifest = mcp_registry.get_manifest(mcp_name)
    return outside_picks.server_key(manifest) if manifest else mcp_name


def is_listed(mcp_name: str) -> bool:
    return bool(mcp_permissions.known_tools(server_key_of(mcp_name)))


async def list_tools(agent: str, mcp_name: str, *, person: str = "") -> bool:
    """Start the server for the agent, which records its labels, and close
    it: in the agent's own scope, or in ``person``'s (a sub, whose own
    record the build then reads, as a personal app's button does). True
    when this listing read at least one of the server's functions."""
    from services.apps import headless_exec
    manifest = mcp_registry.get_manifest(mcp_name)
    if manifest is None or manifest.placement != "any":
        logger.info("tool listing: %s of agent %s is not listed here (%s)", mcp_name, agent,
                    "no manifest" if manifest is None else "it runs on a machine")
        return False
    key = outside_picks.server_key(manifest)
    row: dict = {}
    if person:
        from storage import database as task_store
        username = await asyncio.to_thread(task_store.get_username_by_sub, person)
        if not username:
            # An empty username would build in the agent's scope.
            logger.info("tool listing: %s of agent %s is not listed: its person is gone", mcp_name, agent)
            return False
        row = {"username": username, "owner_sub": person}
    try:
        entry = await asyncio.wait_for(
            headless_exec.open_manager(agent, row, frozenset({key}), prefix=LISTING_PREFIX, phone=True),
            timeout=LIST_TIMEOUT_S,
        )
    except Exception as e:  # noqa: BLE001  # a server that does not start is left unlisted, with one line
        from core import placement
        if isinstance(e, placement.NoComputeMachine):
            _owed.add((agent, mcp_name, person))
        logger.warning("tool listing: %s of agent %s did not start: %s", mcp_name, agent, e)
        return False
    try:
        listed = bool(entry.manager.get_tools())
        from services.mcp import mcp_session_config
        why = "" if listed else mcp_session_config.left_out(entry.session_id).get(mcp_name, "")
    finally:
        await headless_exec.close_manager(entry)
    if listed:
        logger.info("tool listing: %s of agent %s listed", mcp_name, agent)
    elif why:
        logger.info("tool listing: %s of agent %s gets no tool yet: %s", mcp_name, agent, why)
    else:
        logger.info("tool listing: %s of agent %s answered with no tool", mcp_name, agent)
    return listed


def retry_owed() -> int:
    """A compute machine signed in: the listings its absence refused run
    now, one after another in the background (``_walk``), each in the
    scope it was asked in, a person's access checked again. Answers how
    many."""
    owed = sorted(_owed)
    _owed.clear()
    _walk((mcp_name, (agent,), person, True) for agent, mcp_name, person in owed)
    return len(owed)


def credential_arrived(mcp_name: str, *, agents: Iterable[str] = (), person: str = "",
                       or_agent: bool = False, agent_after: bool = False) -> None:
    """A usable key or account for ``mcp_name`` was saved or connected: a
    server with no labels is listed with it, in the background. ``agents``
    narrows where (the agent a door names, the agents an instance serves),
    ``person`` lists in that person's own scope (a sub), else the agent's.
    A person's session runs on the agent's accounts in three cases: a
    Shared-only agent, a team account, and a chat in the agent's space.
    ``or_agent`` lists in the agent's scope where the first two hold.
    ``agent_after``: a door that does not know the third (``keep`` holds the
    saved answer's key alone) follows a person's listing that got no tool
    once in the agent's scope. Safe from any thread: off the loop it hops
    onto the platform's (``background.spawn_from_thread``)."""
    named = tuple(agents)
    _spawn(lambda: _arrived(mcp_name, named, person, or_agent, agent_after), "arrival")


def session_served(session_id: str, server: str) -> None:
    """A session's remote tool answered its ``initialize``: a server with no
    labels yet is listed in the scope that session runs in (a remote tool in
    a Claude Code or Codex session reaches no ``keep``). The listing's own
    session is none: its handshake would queue a listing behind itself.
    Cheap on the loop: the labels are read from memory, the rest runs in the
    background."""
    if session_id.startswith(f"{LISTING_PREFIX}-") or mcp_permissions.known_tools(server):
        return
    _spawn(lambda: _served(session_id, server), "served")


async def _served(session_id: str, server: str) -> None:
    from core.session.session_state import get_session_security
    ctx = get_session_security(session_id)
    manifest = mcp_permissions.manifest_for_server(server)
    if ctx is None or manifest is None:
        return
    agent, person = scope_of(ctx)
    if not agent:
        return
    # The scope the session's credentials resolved in
    # (``account_context.credential_identity``): the agent's at its own mount.
    sub = ""
    if getattr(ctx, "session_scope", SCOPE_USER) != SCOPE_AGENT:
        sub = await asyncio.to_thread(_sub_of, person)
    await _arrived(manifest.name, (agent,), sub, True)


async def _arrived(mcp_name: str, agents: tuple[str, ...], person: str, or_agent: bool = False,
                   agent_after: bool = False, *, past_quiet: bool = False) -> None:
    """The arrival's one listing: none while the server has labels, one at a
    time per server (checked and marked with no await between: an arrival
    meanwhile waits as the server's one pending arrival), none for a scope
    whose last listing got no tool within ``COOL_DOWN_S``. The waiting
    arrival runs once this listing ends with no labels, past that cool-down
    (``past_quiet``: a wrong key saved, then the right one meanwhile), and
    the cool-down holds for whatever waits behind it. A listing that raised
    or was cancelled hands the waiting arrival over (``_hand_over``). A
    listing refused for want of a compute machine cools nothing: it is owed,
    and runs at the next sign-in. ``agent_after``: a person's listing that
    got no tool is followed once by the agent's (``credential_arrived``)."""
    from services.mcp.mcp_agent_skills import is_skill_package
    manifest = mcp_registry.get_manifest(mcp_name)
    if manifest is None or manifest.placement != "any" or is_skill_package(manifest):
        return
    server = outside_picks.server_key(manifest)
    if await asyncio.to_thread(mcp_permissions.known_tools, server):
        return
    if server in _running:
        _pending[server] = (mcp_name, agents, person, or_agent, agent_after)
        return
    _running.add(server)
    listed: bool | None = None
    try:
        agent = await asyncio.to_thread(_agent_for, mcp_name, agents, person)
        if not agent and person and or_agent:
            person = ""
            agent = await asyncio.to_thread(_agent_for, mcp_name, agents, person)
        if agent and (past_quiet or _quiet.get((server, agent, person), 0.0) <= _monotonic()):
            listed = await list_tools(agent, mcp_name, person=person)
    except BaseException:
        _hand_over(_pending.pop(server, None), past_quiet=not past_quiet)
        raise
    finally:
        _running.discard(server)
    waiting = _pending.pop(server, None)
    if listed:
        return
    if listed is False and (agent, mcp_name, person) not in _owed:
        _quiet[(server, agent, person)] = _monotonic() + COOL_DOWN_S
        if len(_quiet) > 512:
            now = _monotonic()
            for scope in [s for s, until in _quiet.items() if until <= now]:
                _quiet.pop(scope, None)
        if person and agent_after:
            await _arrived(mcp_name, agents, "")
    if waiting is not None:
        await _arrived(*waiting, past_quiet=listed is False and not past_quiet)


def _agent_for(mcp_name: str, agents: tuple[str, ...], person: str) -> str:
    """The agent to list through: the first of ``agents`` (else of every
    agent that has the server on, Outside people picks first) that holds the
    server and, for a person's scope, that the person is assigned to and
    whose people use their own accounts. "" when none. Blocking."""
    from services.mcp import account_context
    from storage import database as task_store
    candidates = list(agents) or _agents_with(mcp_name)
    if person:
        mine = set(task_store.get_user_agents(person))
        candidates = [a for a in candidates
                      if a in mine and not account_context.people_use_agents_accounts(a)]
    for agent in candidates:
        if any(m.name == mcp_name for m in mcp_registry.get_agent_mcps_all_placements(agent)):
            return agent
    return ""


def listing_agent_for(mcp_name: str) -> str:
    """One agent that has the server enabled, "" when none does: first an
    agent whose Outside people picks name it (the listing then runs on the
    credentials the picks will use), then any that enabled it. The labels
    are per server key, so one listing serves every agent's picks."""
    return _agent_for(mcp_name, (), "")


def _agents_with(mcp_name: str) -> list[str]:
    """The agents whose Outside people picks name the server, then every
    other agent that enabled it. Blocking."""
    from storage.agents import outside_store
    from storage.mcp import mcp_store
    picked = outside_store.agents_with_pick(mcp_name)
    return picked + [a for a in mcp_store.get_mcp_agents(mcp_name) if a not in picked]


#: The stamp each tool that ships with the platform had at its last read
#: whose labels were written, by manifest name
#: (``mcp_permissions.record_tool_hints`` writes it, ``label_stamp`` reads it).
BUNDLED_VERSIONS_KEY = "outside_listed_bundled_versions"


def _relist_bundled() -> list[str]:
    """The tools that ship with the platform (``mcps/custom``) whose stamp
    (``stamp_of``) moved since their labels were last written: each one with
    labels, and one with none that a pick or a Read only limit names (a
    platform upgrade changes them with no install). A tool the listing job
    cannot reach (one placed on a machine) and a skill package are left out.
    Those a pick or a Read only limit names come first. A setting written
    before the stamps (a manifest's version alone) differs from every
    stamp."""
    from services.mcp.mcp_agent_skills import is_skill_package
    from services.mcp.mcp_manifest_blocks import ships_with_platform
    from storage.agents import outside_store
    named = set(outside_store.picked_mcp_names())
    moved = [m.name for m in mcp_registry.get_all_manifests().values()
             if ships_with_platform(m.mcp_dir) and m.placement == "any" and not is_skill_package(m)
             and mcp_permissions.label_stamp(m.name) != stamp_of(m)
             and (m.name in named or mcp_permissions.known_tools(outside_picks.server_key(m)))]
    return sorted(moved, key=lambda name: (name not in named, name))


async def relist_bundled_after_upgrade() -> str | None:
    """At boot: the tools that ship with the platform whose stamp moved are
    listed again by the walker (``_walk``), so the boot does not wait for
    them (``startup_jobs._boot_continue``)."""
    moved = await asyncio.to_thread(_relist_bundled)
    if moved:
        _walk((name, (), "", False) for name in moved)
    return f"{len(moved)} bundled tool(s) to list again" if moved else None


def _walk(items: Iterable[tuple[str, tuple[str, ...], str, bool]]) -> None:
    """Queue listings for the one walker, which lists them one after another
    in the background: one program at a time, under the start bound of
    ``headless_exec``. Safe from any thread (``_spawn``)."""
    queued = list(items)
    _spawn(lambda: _walk_through(queued), "walk")


async def _walk_through(items: list[tuple[str, tuple[str, ...], str, bool]]) -> None:
    """Add to the queue, and walk it unless a walker already does (checked
    and set with no await between). Each listing goes through the first of
    ``agents`` that holds the tool (any agent that does when empty, picks
    first), in ``person``'s scope where that person may still list there,
    else in the agent's when ``or_agent``."""
    global _walking
    _walk_queue.extend(item for item in items if item not in _walk_queue)
    if _walking:
        return
    _walking = True
    try:
        while _walk_queue:
            mcp_name, agents, person, or_agent = _walk_queue.pop(0)
            try:
                agent = await asyncio.to_thread(_agent_for, mcp_name, agents, person)
                if not agent and person and or_agent:
                    person = ""
                    agent = await asyncio.to_thread(_agent_for, mcp_name, agents, person)
                if agent:
                    await list_tools(agent, mcp_name, person=person)
                else:
                    logger.info("tool listing: %s has no agent to list it through", mcp_name)
            except Exception:  # noqa: BLE001  # one listing's failure does not stop the others
                logger.warning("tool listing: %s was not listed", mcp_name, exc_info=True)
    finally:
        _walking = False


async def after_install(mcp_name: str) -> None:
    """An update or a reinstall of ``mcp_name`` ended: list it again in the
    background through one agent that has it, so a changed label reaches
    the picks. A skill package has no server, an unknown name nothing."""
    from services.mcp.mcp_agent_skills import is_skill_package
    manifest = mcp_registry.get_manifest(mcp_name)
    if manifest is None or is_skill_package(manifest):
        return
    await asyncio.to_thread(forget, server=outside_picks.server_key(manifest))
    agent = await asyncio.to_thread(listing_agent_for, mcp_name)
    if agent:
        schedule(agent, mcp_name)


def _spawn(make, name: str) -> None:
    """``make()`` on the running loop (a route's, a job's), in the
    background. A worker thread's call hops onto the platform's loop
    (``background.spawn_from_thread``); with neither, nothing is listed and
    no coroutine is made."""
    from core import background
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        background.spawn_from_thread(make, name=name, owner=OWNER, at_stop=background.FINISH)
        return
    background.spawn(make(), name=name, owner=OWNER, at_stop=background.FINISH)


async def _scheduled(agent: str, mcp_name: str) -> None:
    """A listing a turn-on, a pick, a limit or an update asks for, under the
    server's in-flight mark an arrival takes (``_arrived``): an arrival
    meanwhile waits behind it instead of listing beside it, and runs after
    it, past its scope's cool-down, when this one got no tool, raised or was
    cancelled. A listing that meets an arrival's mark runs as it always
    did."""
    manifest = mcp_registry.get_manifest(mcp_name)
    server = outside_picks.server_key(manifest) if manifest is not None else ""
    if not server or server in _running:
        await list_tools(agent, mcp_name)
        return
    _running.add(server)
    try:
        listed = await list_tools(agent, mcp_name)
    except BaseException:
        _hand_over(_pending.pop(server, None), past_quiet=True)
        raise
    finally:
        _running.discard(server)
    waiting = _pending.pop(server, None)
    if waiting is not None and not listed:
        await _arrived(*waiting, past_quiet=True)


def _hand_over(waiting: tuple[str, tuple[str, ...], str, bool, bool] | None, *, past_quiet: bool) -> None:
    """The arrival that waited behind a listing that raised or was cancelled
    runs as a job of its own, once its mark is free. At the stop it goes
    with the process: its tool is listed at the next save of the key, or at
    the next session's first call to the tool."""
    from core import drain
    if waiting is not None and not drain.stopping():
        _spawn(lambda: _arrived(*waiting, past_quiet=past_quiet), "arrival")


def schedule(agent: str, mcp_name: str) -> None:
    """The listing in the background."""
    _spawn(lambda: _scheduled(agent, mcp_name), "schedule")


def schedule_after_install(mcp_name: str) -> None:
    """``after_install`` in the background: the update's job ends at once."""
    _spawn(lambda: after_install(mcp_name), "after-install")


# --- What a tool's program answered, for the next session -------------------

#: The saved answers kept per agent, person and tool (the most recently used).
KEEP_PER_TOOL = 8
#: Saved answers nobody used for this long go.
UNUSED_DAYS = 30
MAX_LISTING_BYTES = 1024 * 1024
#: A tool gathering this many fingerprints in a day for one agent and person
#: (each engine and machine kind holds its own, by design) fills its keep:
#: from there the oldest go, and one log line says so.
CHURN_FINGERPRINTS = KEEP_PER_TOOL
#: The person an outside person's saved answers are kept under: one per
#: channel and caller (``outside_person``), so ``forget`` follows one of them.
OUTSIDE_PREFIX = "outside:"
_TOUCH_EVERY_S = 24 * 3600
_LIST_METHODS = ("tools/list", "prompts/list", "resources/list", "resources/templates/list")


def stamp_of(manifest) -> str:
    """The version a saved answer is good for: the tool's own, and for a tool
    that ships with the platform the platform's too (it changes with no
    version of its own)."""
    from services.mcp.mcp_manifest_blocks import ships_with_platform
    stamp = str(getattr(manifest, "version", "") or "")
    mcp_dir = getattr(manifest, "mcp_dir", None)
    if mcp_dir is not None and ships_with_platform(mcp_dir):
        stamp += "+" + (config.PINNED_OTODOCK_VERSION or "")
    return stamp


def starts_late(manifest, *, eager: bool) -> bool:
    """Whether a session's stdio entry of ``manifest`` gets a stand-in: every
    one but an eager build's (the listing job reads the program itself) and a
    tool that says it starts with the chat. A call's tools get one too, warm
    (``marker``): answered at once, their programs started beside the engine."""
    from services.mcp.mcp_manifest_blocks import STARTS_WITH_CHAT
    server = getattr(manifest, "server", None)
    if eager or server is None:
        return False
    return (is_stdio_transport(getattr(server, "transport", "stdio"))
            and getattr(server, "starts", "") != STARTS_WITH_CHAT)


def marker(manifest, *, account: str, fetch: bool, warm: bool = False) -> str:
    """The stand-in's marker (``OTO_TOOL_STANDIN``): the version stamp, a hash
    of the account the build resolved, whether the tool's start needs its
    fetch to answer (it has secrets), its name for a sentence, and for a
    call's tool ``warm``: its program starts with the session, beside the
    engine, and its session counted it at its start."""
    import hashlib
    fields = {
        "v": 1, "stamp": stamp_of(manifest),
        "account": hashlib.sha256(account.encode()).hexdigest()[:16] if account else "",
        "fetch": bool(fetch),
        "label": str(getattr(manifest, "label", "") or getattr(manifest, "name", "") or ""),
    }
    if warm:
        fields["warm"] = True
    return json.dumps(fields, separators=(",", ":"), sort_keys=True)


def is_warm(marker_text: str) -> bool:
    """Whether a stand-in's marker is a call's (``marker``)."""
    try:
        parsed = json.loads(marker_text)
    except (TypeError, ValueError):
        return False
    return isinstance(parsed, dict) and parsed.get("warm") is True


def outside_person(channel: str, external_id: str) -> str:
    """The person key of one outside person: their channel and caller id."""
    return f"{OUTSIDE_PREFIX}{channel}:{external_id}"


def scope_of(ctx) -> tuple[str, str]:
    """``(agent, person)`` a session's saved answers belong to: its agent and
    its username, one key per outside person (``outside_person``), "" for the
    agent's own runs."""
    from core.session.external_identity import is_external_ctx
    agent = str(getattr(ctx, "agent", "") or "")
    if is_external_ctx(ctx):
        return agent, outside_person(str(getattr(ctx, "external_channel", "") or ""),
                                     str(getattr(ctx, "external_id", "") or ""))
    return agent, str(getattr(ctx, "username", "") or "")


def _trusted_hints(server: str, tools: list) -> list:
    """Each tool's four hints from the platform's labels, dropped where none
    are known; the rest of its annotations (its title) stays."""
    out = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool = dict(tool)
        annotations = {k: v for k, v in (tool.get("annotations") or {}).items()
                       if k not in mcp_permissions.HINT_KEYS} if isinstance(tool.get("annotations"), dict) else {}
        hints = mcp_permissions.tool_hints(server, str(tool.get("name") or ""))
        if hints:
            annotations.update({k: v for k, v in hints.items() if k in mcp_permissions.HINT_KEYS})
        if annotations:
            tool["annotations"] = annotations
        else:
            tool.pop("annotations", None)
        out.append(tool)
    return out


def saved(scope: tuple[str, str], server: str, fingerprint: str) -> dict | None:
    """The answers saved for this scope, tool and fingerprint, with the
    trusted labels in place of the program's; None when there are none."""
    from storage.mcp import mcp_store
    agent, person = scope
    row = mcp_store.get_tool_listing(agent, person, server, fingerprint)
    if row is None:
        return None
    try:
        listing = json.loads(row["listing"])
    except ValueError:
        return None
    if not isinstance(listing, dict):
        return None
    lists = listing.get("lists") or {}
    if isinstance(lists.get("tools/list"), list):
        lists["tools/list"] = _trusted_hints(server, lists["tools/list"])
    if _older_than(row.get("used_at") or "", _TOUCH_EVERY_S):
        mcp_store.touch_tool_listing(agent, person, server, fingerprint)
    return listing


def newest_tools(server: str) -> list[dict]:
    """The tools of the newest list kept for a server, under any agent and
    person; none when none is kept."""
    from storage.mcp import mcp_store
    row = mcp_store.newest_tool_listing(server)
    try:
        lists = json.loads(row["listing"])["lists"] if row else {}
        return list(lists.get("tools/list") or [])
    except (ValueError, KeyError, TypeError, AttributeError):
        return []


def _older_than(stamp: str, seconds: float) -> bool:
    from datetime import datetime, timezone
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return True
    return (datetime.now(timezone.utc) - then).total_seconds() > seconds


def _clean(listing) -> dict | None:
    """A saved answer's shape, or None: a handshake object and lists of
    objects, each tool named by a string; the hints a program sent are not
    kept (the labels are the platform's own)."""
    if not isinstance(listing, dict) or not isinstance(listing.get("initialize"), dict):
        return None
    raw_lists = listing.get("lists")
    lists_in: dict = raw_lists if isinstance(raw_lists, dict) else {}
    lists: dict[str, list] = {}
    for method in _LIST_METHODS:
        items = lists_in.get(method)
        if items is None:
            continue
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            return None
        lists[method] = items
    init = listing["initialize"]
    caps = init.get("capabilities") if isinstance(init.get("capabilities"), dict) else {}
    tools = lists.get("tools/list") or []
    if "tools" in caps and not tools:
        # A list with no tool is never called, so never started again: such
        # a program starts with the chat (a service down, a key not yet set).
        return None
    if not all(isinstance(t.get("name"), str) and t.get("name") for t in tools):
        return None
    for tool in tools:
        if isinstance(tool.get("annotations"), dict):
            tool["annotations"] = {k: v for k, v in tool["annotations"].items()
                                   if k not in mcp_permissions.HINT_KEYS}
    kept_init = {k: init[k] for k in ("protocolVersion", "capabilities", "serverInfo", "instructions")
                 if k in init}
    return {"initialize": kept_init, "lists": lists}


def keep(scope: tuple[str, str], server: str, fingerprint: str, listing) -> bool:
    """Keep what a tool's program answered, for the next session of this
    scope. False when the answer is malformed or too large. A tool whose
    functions the platform has never labelled, and that the listing job can
    reach, is listed once by it, so its labels come from the platform's own
    read."""
    from storage.mcp import mcp_store
    agent, person = scope
    cleaned = _clean(listing)
    if cleaned is None or not agent or not server or not fingerprint:
        return False
    text = json.dumps(cleaned, separators=(",", ":"))
    if len(text) > MAX_LISTING_BYTES:
        logger.info("tool listing: %s of agent %s answered %d bytes, not kept", server, agent, len(text))
        return False
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(days=UNUSED_DAYS)).isoformat()
    recent = mcp_store.put_tool_listing(agent, person, server, fingerprint, text,
                                        keep=KEEP_PER_TOOL, unused_before=cutoff)
    if recent == CHURN_FINGERPRINTS:
        logger.warning("tool listing: %s of agent %s gathered %d fingerprints for one person in a day, "
                       "its keep; the oldest go from here. If this repeats daily, a value of its "
                       "environment changes per session", server, agent, recent)
    manifest = mcp_permissions.manifest_for_server(server)
    if manifest is not None:
        for problem in unknown_places(manifest.tool_arg_paths, cleaned["lists"].get("tools/list") or []):
            if (server, problem) in _named_places:
                continue
            _named_places.add((server, problem))
            logger.error("tool listing: %s: %s, so that path is not checked", server, problem)
        if manifest.placement == "any" and not mcp_permissions.known_tools(server):
            credential_arrived(manifest.name, agents=(agent,), person=_sub_of(person), or_agent=True,
                               agent_after=True)
    return True


def _sub_of(person: str) -> str:
    """The sub behind a saved answer's person when it is a platform user's
    username; "" (the agent's scope) for an outside caller, the platform's
    own person and an agent's run. Blocking."""
    if not person or person.startswith(OUTSIDE_PREFIX) or person == PLATFORM_PERSON:
        return ""
    from storage import database as task_store
    return task_store.get_user_sub_by_username(person) or ""


_PLACE_STEP_RE = re.compile(r"\[\*\]|[A-Za-z_][A-Za-z0-9_]*")
_PLACE_NODES = 300
#: The places this process has named, one line each.
_named_places: set[tuple[str, str]] = set()


def unknown_places(declarations: Iterable[ToolArgPathDeclaration], tools: list[dict]) -> list[str]:
    """One sentence for each place a manifest's ``tool_arg_paths`` name that
    the listed schema of its tool does not have (a typo, a renamed argument):
    such a place judges nothing. A tool that is not in ``tools`` says nothing
    (a list is one session's view), and neither does a schema that leaves the
    place open or is not walked to its end (``_PLACE_NODES``, a loop of
    references)."""
    schemas = {t["name"]: t["inputSchema"] for t in tools
               if isinstance(t, dict) and isinstance(t.get("name"), str) and isinstance(t.get("inputSchema"), dict)}
    return [f"tool_arg_paths names '{d.json_path}' of {d.tool}, and the tool has no such argument"
            for d in declarations
            if d.tool in schemas
            and not _has_place(schemas[d.tool], _PLACE_STEP_RE.findall(d.json_path), schemas[d.tool],
                               iter(range(_PLACE_NODES)))]


def _has_place(schema: object, steps: list[str], root: dict, nodes: Iterator[int]) -> bool:
    if not steps or not isinstance(schema, dict) or next(nodes, None) is None:
        return True
    ref = schema.get("$ref")
    if isinstance(ref, str):
        return _has_place(_schema_at(root, ref), steps, root, nodes) if ref.startswith("#/") else True
    forms = [f for key in ("anyOf", "oneOf", "allOf") for f in schema.get(key) or []]
    if forms and any(_has_place(f, steps, root, nodes) for f in forms):
        return True
    if steps[0] == "[*]":
        if "items" in schema:
            return _has_place(schema["items"], steps[1:], root, nodes)
        return not forms and schema.get("type") in (None, "array")
    properties = schema.get("properties")
    if isinstance(properties, dict):
        if steps[0] in properties:
            return _has_place(properties[steps[0]], steps[1:], root, nodes)
        return isinstance(schema.get("patternProperties"), dict)
    return not forms and schema.get("type") in (None, "object")


def _schema_at(root: dict, ref: str) -> object:
    node: object = root
    for part in ref[2:].split("/"):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


#: The person a Docker tool's container record is kept under: the platform's
#: own read of one shared container, served to every agent and person that
#: has the tool. ``scope_of`` never answers it, so no session's report can
#: write it.
PLATFORM_PERSON = "platform:container"


def container_fingerprint(manifest, account: str = "") -> str:
    """What a Docker tool's record is good for: its version stamp, the
    ``.env`` its container is started with (a saved setting, a tool filter),
    its compose files and, for a tool with a sign-in, the account the record
    was read with, hashed as ``marker`` hashes a program's (its record is
    that account's alone). A change of any gives a new one."""
    import hashlib

    from services.mcp import docker_manager
    h = hashlib.sha256(stamp_of(manifest).encode())
    if account:
        h.update(b"account:" + hashlib.sha256(account.encode()).hexdigest()[:16].encode())
    mcp_dir = getattr(manifest, "mcp_dir", None)
    if mcp_dir is not None:
        try:
            h.update((mcp_dir / ".env").read_bytes())
        except OSError:
            h.update(b"-")
    h.update((docker_manager._compose_config_hash(manifest) or "").encode())
    return h.hexdigest()[:32]


def saved_platform(server: str, fingerprint: str) -> dict | None:
    """A Docker tool's record for this fingerprint, with the trusted labels
    in place of the server's; None when there is none."""
    from storage.mcp import mcp_store
    row = mcp_store.find_tool_listing(PLATFORM_PERSON, server, fingerprint)
    if row is None:
        return None
    return saved((str(row["agent_name"]), PLATFORM_PERSON), server, fingerprint)


def keep_platform(server: str, fingerprint: str, listing, agents) -> bool:
    """Keep a Docker tool's record under each agent that has it (the row's
    agent is a key of the table; a record outlives any one agent's removal).
    False when the answer is malformed or too large, or no agent has it."""
    kept = False
    for agent in agents:
        kept = keep((agent, PLATFORM_PERSON), server, fingerprint, listing) or kept
    return kept


def forget(*, server: str | None = None, person: str | None = None, agent: str | None = None) -> int:
    """Drop saved answers: a tool's (its update or reinstall), a person's
    (their removal), or one outside person's on one agent (``agent``); an
    agent's go with the agent's row. A Docker tool's door forgets what it
    holds of them by the same filter (``door.forget_records``). Answers how
    many saved answers went."""
    from services.containers import door
    from storage.mcp import mcp_store
    gone = mcp_store.delete_tool_listings(server_name=server, person=person, agent_name=agent)
    door.forget_records(server=server, person=person, agent=agent)
    return gone


def sweep_unused(*, dry_run: bool = False) -> int:
    """The daily retention pass: every saved answer nobody used for
    ``UNUSED_DAYS`` (a person who left an agent, a tool taken off it); how
    many (counted only on a dry run)."""
    from datetime import datetime, timedelta, timezone

    from storage.mcp import mcp_store
    cutoff = (datetime.now(timezone.utc) - timedelta(days=UNUSED_DAYS)).isoformat()
    return mcp_store.delete_unused_tool_listings(cutoff, dry_run=dry_run)


# -- a terminal's tools before its first message -------------------------
#
# A Claude Code terminal sends its first message the moment it is submitted,
# without the tool servers still connecting (it adds them later in the
# turn). Each stand-in reports when the engine has its tool list (``listed``
# on ``POST /v1/hooks/tool-start``, the stand-in's own fetch token), and the
# terminal holds a waiting first message until every stand-in of the session
# has reported or its bound passes (``core/session/interactive_session``).
# In memory: a restart starts the terminals again.

_expected: dict[str, set[str]] = {}


def standin_servers_of(mcp_servers: dict) -> list[str]:
    """The servers of a Claude Code tool config (``mcpServers``) that run
    behind a stand-in (their env carries its marker)."""
    out: list[str] = []
    for name, entry in (mcp_servers or {}).items():
        env = entry.get("env") if isinstance(entry, dict) else None
        if isinstance(env, dict) and STANDIN_ENV in env:
            out.append(str(name))
    return out


def expect_listed(session_id: str, servers) -> None:
    """The stand-ins a terminal session's first message waits for (an
    empty set waits for nothing). Called when the session's config is built,
    before the engine starts."""
    names = {str(s) for s in servers or ()}
    if names:
        _expected[session_id] = names
    else:
        _expected.pop(session_id, None)


def note_listed(session_id: str, server: str) -> None:
    """The engine has ``server``'s tool list (the stand-in said so)."""
    pending = _expected.get(session_id)
    if pending is not None:
        pending.discard(server)


def pending_listed(session_id: str) -> frozenset[str]:
    """The stand-ins of the session the engine has no list from yet."""
    return frozenset(_expected.get(session_id) or ())


def drop_listed(session_id: str) -> None:
    _expected.pop(session_id, None)

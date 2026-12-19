"""The platform catalog, v1: what an app
may take from the platform without waking an MCP.

Three delivery kinds are named; two ship here. FEEDS are pushed state a
page subscribes to with ``otodock.feed``: the host page answers the
snapshot as the viewer over REST (``GET /v1/apps/{id}/catalog/{feed}``)
and the platform pushes deltas as ``catalog`` frames on the per-connection
live queue, each with a ``seq`` per (user, agent, feed) so a dropped delta
is a visible gap and the host re-requests the snapshot. METHODS are
request and response (``otodock.platform``), answered as the viewer over
``POST /v1/apps/{id}/catalog/{method}``. EVENTS (a server handler woken)
arrive with the app runtime. Every entry is declared in the signed
manifest and approved on the card; every read is the viewer's own slice;
external links never get the catalog.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from core import layout, placement
from core.session import session_kind
from core.session.visibility import is_phone_chat_owner, is_shared_chat_owner
from services.apps import media_links
from storage import database as task_store
from storage.automation import notification_severity
from ws import wire_events as wire

logger = logging.getLogger("otodock.apps")

# Feeds answered by the host page from its own state (they existed before
# the catalog); the rest are answered by the platform.
CLIENT_FEEDS = frozenset({"active_chats", "project_lanes"})

FEEDS: dict[str, dict] = {
    "active_chats": {
        "description": "the chats generating right now across the agents you may see",
        "min_role": "viewer",
    },
    "project_lanes": {
        "description": "the lanes of this project (a project dashboard only)",
        "min_role": "viewer",
    },
    "sessions": {
        "description": "this agent's chats and delegation lanes you may open, with their live status",
        "min_role": "viewer",
    },
    "tasks": {
        "description": "this agent's scheduled and trigger tasks you may see, with their schedule in words, next run and last run",
        "min_role": "viewer",
    },
    "notifications": {
        "description": "your own notification inbox",
        "min_role": "viewer",
    },
    "trigger_fires": {
        "description": "this agent's triggers you may see and when they last fired",
        "min_role": "viewer",
    },
    "file_changes": {
        "description": "workspace files that changed while the app is open (native sandbox writes emit nothing until the next sync)",
        "min_role": "viewer",
    },
    "check_verdicts": {
        "description": "the verdicts of this agent's checks you may see: your own sessions' and the agent-scope ones",
        "min_role": "viewer",
    },
    "checks": {
        "description": "this agent's checks you may see, each with its last verdict",
        "min_role": "viewer",
    },
}

METHODS: dict[str, dict] = {
    "viewer.me": {
        "description": "who is viewing: your name, username and role on this agent",
        "min_role": "viewer",
        "args": {},
    },
    "integrations.status": {
        "description": "which of the connected-account providers this agent uses you have connected",
        "min_role": "viewer",
        "args": {},
    },
    "tasks.run_result": {
        "description": "the result of one task run you may see",
        "min_role": "viewer",
        "args": {"run_id": "string"},
    },
    "notifications.create": {
        "description": "a notification to yourself",
        "min_role": "viewer",
        "args": {"title": "string", "body": "string", "severity": "string"},
    },
    # Files by declared prefixes: the app's `files` block
    # names what these may reach; the path policy applies after the match.
    "files.list": {
        "description": "the entries of a folder under one of the app's declared read prefixes",
        "min_role": "viewer",
        "args": {"path": "string"},
    },
    "files.read": {
        "description": "a text file under one of the app's declared read prefixes",
        "min_role": "viewer",
        "args": {"path": "string"},
    },
    "files.write": {
        "description": "write a text file under one of the app's declared write prefixes",
        "min_role": "contributor",
        "args": {"path": "string", "content": "string"},
    },
    # A short-lived address an <img>, a <video> or an <audio> in the page
    # loads: made on a person's own page alone.
    "files.media": {
        "description": "show a video, an audio file or a picture under one of the app's declared "
                       "read prefixes; the page can read what it shows",
        "min_role": "viewer",
        "args": {"path": "string", "paths": "array"},
    },
    # An app as the setup page:
    # the viewer's own onboarding state and its completion — the same
    # service the complete_setup tool's route runs. A person's own page
    # only: never a bearer, never the app identity, never a render.
    "setup.status": {
        "description": "whether your setup of this agent, and the agent's own, is still pending, "
                       "and which of the tools the page names are ready for you",
        "min_role": "viewer",
        "args": {},
    },
    "setup.complete": {
        "description": "mark your setup of this agent complete (scope user), or the agent's own as a manager (scope agent)",
        "min_role": "viewer",
        "args": {"scope": "string"},
    },
    # Who uses the app: read by the app itself, and by an
    # editor or manager of its own agent, a personal app's owner or an
    # admin (audience_reader_ok; the floor is clamped to editor at validation).
    "app.audience": {
        "description": "who uses this app: its members, the agents it is placed in with their "
                       "members, and the people it is shared with, each with their role",
        "min_role": "editor",
        "args": {},
    },
    # The older copies of the database a release and a rollback keep, for
    # an app that deleted rows it must not keep. The app's own server only
    # (the route's rule; run_method refuses every other caller too).
    "app.forget_copies": {
        "description": "remove the older copies of this app's database that the platform keeps "
                       "for a rollback, so what the app deleted is gone from those too",
        "min_role": "manager",
        "args": {},
    },
    # A single-file app's document per viewer, each viewer's page its own
    # (a folder app keeps per-viewer data in its database).
    "viewer.data.read": {
        "description": "your own saved data in this app",
        "min_role": "viewer",
        "args": {},
    },
    "viewer.data.write": {
        "description": "save your own data in this app: doc replaces it, patch merges into it",
        "min_role": "viewer",
        "args": {"doc": "object", "patch": "object"},
    },
    # The app's own media (``app_media_store``): copies a person put there,
    # through the host's own dialog (``PAGE_METHODS``; the floor is clamped
    # to editor at validation).
    "media.put": {
        "description": "copy a file you choose into the app's own media; its program, and the sites "
                       "it reaches, can read the copy",
        "min_role": "editor",
        "args": {"path": "string", "dry": "boolean", "version": "string"},
    },
    "media.remove": {
        "description": "remove one file from the app's own media",
        "min_role": "editor",
        "args": {"name": "string", "dry": "boolean"},
    },
    # The app's live server alone asks these (``SERVER_METHODS``).
    "media.link": {
        "description": "an address that shows one of the app's own media files to the person "
                       "the app's server asks it for",
        "min_role": "viewer",
        "args": {"name": "string"},
    },
    "media.list": {
        "description": "the app's own media files: the name, kind, size and title of each",
        "min_role": "viewer",
        "args": {},
    },
}
FILE_METHODS = frozenset({"files.list", "files.read", "files.write"})
SETUP_METHODS = frozenset({"setup.status", "setup.complete"})
AUDIENCE_METHOD = "app.audience"
FORGET_METHOD = "app.forget_copies"
VIEWER_DATA_METHODS = frozenset({"viewer.data.read", "viewer.data.write"})
# A person's own page only: the page's claim, direct or forwarded by the
# server; never a bearer, the app identity, a wake, an inbound event or
# the render.
PERSON_METHODS = SETUP_METHODS | VIEWER_DATA_METHODS
# The page's own call with the dashboard's cookie, and nothing else: never a
# claim a server forwards (a media link needs no credential, and a server
# has egress), never a bearer, the app identity, a wake or the render.
MEDIA_METHOD = "files.media"
# A copy into the app's own media and its removal: the host's own dialog
# asks the person first, so never from a frame, a server or a session.
MEDIA_PUT_METHODS = frozenset({"media.put", "media.remove"})
PAGE_METHODS = frozenset({MEDIA_METHOD}) | MEDIA_PUT_METHODS
# The address of a copy in the app's own media, asked by the app's live
# server for a viewer whose claim it forwards: a member is judged at this
# entry's floor at every request of the address.
MEDIA_LINK_METHOD = "media.link"
# The app's live server alone, through its own branch of the platform
# route (``api/apps/app_media.server_media_call``), which never comes here:
# so never the page's cookie call, an agent's session, a placed agent or a
# forwarded agent's claim.
SERVER_METHODS = frozenset({MEDIA_LINK_METHOD, "media.list"})
# What the platform route sends to the server's branch: the server's names,
# and ``media.remove``, the one name on both roads (a person's own page here,
# with its own gates; the app's live server there).
SERVER_ROAD = SERVER_METHODS | {"media.remove"}
FILE_MAX_BYTES = 2 * 1024 * 1024
#: ``files.list`` reads at most this many names of one folder.
FILE_LIST_SCAN_MAX = 100_000
FILE_LIST_MAX = 500

# Sequence numbers per (user, agent, feed), in-process: a gap tells the
# host a delta was dropped; a restart starts over and the host's resync on
# reconnect covers it.
_seq: dict[tuple[str, str, str], int] = {}
_seq_lock = threading.Lock()
_loop: asyncio.AbstractEventLoop | None = None


def install(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Startup: remember the loop (deltas from worker threads hop onto it)
    and register the run-finished hook."""
    global _loop
    _loop = loop or asyncio.get_running_loop()
    from storage.automation import db_tasks
    db_tasks.on_run_finished(_on_run_finished)


def _next_seq(user_sub: str, agent: str, feed: str) -> int:
    key = (user_sub, agent, feed)
    with _seq_lock:
        _seq[key] = _seq.get(key, 0) + 1
        return _seq[key]


def current_seq(user_sub: str, agent: str, feed: str) -> int:
    return _seq.get((user_sub, agent, feed), 0)


def _emit_now(users: Iterable[str], agent: str, feed: str, delta: dict | None,
              snapshot: list | None = None, shared: bool | None = None) -> int:
    """A frame reaches only the connections that subscribed to the feed
    (``catalog_subscribe``); a user with none takes no frame and no
    sequence step, so a tab without such an app costs nothing."""
    from services.notifications import notification_manager
    n = 0
    for sub in set(users):
        if not sub or not notification_manager.catalog_subscribed(sub, agent, feed):
            continue
        frame = {"type": wire.CATALOG, "agent": agent, "feed": feed,
                 "seq": _next_seq(sub, agent, feed)}
        if snapshot is not None:
            frame["snapshot"] = snapshot
        else:
            frame["delta"] = delta or {}
        n += notification_manager.push_catalog(sub, agent, feed, frame)
    if delta is not None and snapshot is None:
        # A handler that wakes on this event: a
        # durable delivery, never a frame.
        from services.apps import app_handlers
        app_handlers.on_feed_delta(users, agent, feed, delta, shared)
    return n


def in_agent_slice(feed: str, delta: dict, shared: bool | None) -> bool:
    """Whether a delta belongs to the agent-scope slice an app identity may
    see. The emit sites say so when they know (``shared``); a session
    delta that does not carry it is looked up (rare: only with a handler
    that wakes on it)."""
    if feed in ("notifications",):
        return False
    if shared is not None:
        return shared
    if feed == "sessions":
        chat = task_store.get_chat(str(delta.get("id") or ""))
        owner = (chat or {}).get("user_sub") or ""
        return is_shared_chat_owner(owner) or is_phone_chat_owner(owner)
    if feed == "file_changes":
        return not layout.is_personal(str(delta.get("rel_path") or ""))
    return False


def app_principal(row: dict):
    """The app identity as a principal: a session-shaped caller that acts
    on its own agent and owns nothing of any user."""
    from auth.providers import SESSION_SUB_PREFIX, UserContext
    return UserContext(
        sub=f"{SESSION_SUB_PREFIX}app:{row['id']}", email="app@internal",
        name=row.get("title") or row.get("slug") or "app", role="agent", agents=[],
        is_api_key=True, session_id=f"app:{row['id']}", agent=row.get("agent") or "",
    )


_SERVER_FEEDS = frozenset(FEEDS) - CLIENT_FEEDS
_AGENT_MAX = 64


def handle_subscription(user_sub: str, connection_id: str, msg: dict) -> bool:
    """The dashboard's ``catalog_subscribe`` / ``catalog_unsubscribe`` frame:
    one (agent, feed) pair on the sending connection. Only platform-answered
    feeds are subscribable; the pair is not checked against any app here —
    the frames carry the viewer's own rows, and the host page forwards a
    feed only into a document whose approved manifest declares it."""
    from services.notifications import notification_manager
    feed = str(msg.get("feed") or "")
    agent = str(msg.get("agent") or "")
    if feed not in _SERVER_FEEDS or len(agent) > _AGENT_MAX:
        return False
    on = msg.get("type") == wire.IN_CATALOG_SUBSCRIBE
    return notification_manager.set_catalog_subscription(user_sub, connection_id, agent, feed, on)


def emit(users: Iterable[str], agent: str, feed: str, delta: dict,
         *, shared: bool | None = None) -> None:
    """Push one delta to every listed user's connections, and wake the
    handlers of the agent's apps that listen for it (``shared`` says the
    delta is agent-scope data; None lets the slice rule look). Safe from
    any thread: off the loop it hops onto it (the live queue wakes a
    future)."""
    users = list(users)
    if not users:
        from services.apps import app_handlers
        if not app_handlers.has_subscribers(agent):
            return
    loop = _loop
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if loop is not None and running is not loop:
        loop.call_soon_threadsafe(_emit_now, users, agent, feed, delta, None, shared)
    else:
        _emit_now(users, agent, feed, delta, None, shared)


# ── Emit sites ──────────────────────────────────────────────────────────────


def _members_and_admins(agent: str) -> list[str]:
    """The agent's members and every admin, from the notification manager's
    audience cache (no store read per emit)."""
    from services.notifications.notification_manager import agent_audience
    return sorted(set(agent_audience(agent, fan_out=True)))


def _editors_and_admins(agent: str) -> list[str]:
    """Who sees what the agent does on its own behalf (its runs, trigger
    fires, verdicts): ``visibility.agent_work_audience``. A socket
    subscribes to any (agent, feed) pair without an app
    (``handle_subscription``), so the floor is on the delta's targets."""
    from core.session.visibility import agent_work_audience
    return agent_work_audience(agent, fan_out=True)


def _chat_targets(chat: dict) -> list[str]:
    """Who sees a chat's rows: its owner, or (synthetic owners) the agent's
    users; phone chats belong to the agent's members."""
    from services.notifications.notification_manager import chat_status_targets
    owner = chat.get("user_sub") or ""
    agent = chat.get("agent") or ""
    if is_phone_chat_owner(owner):
        return _members_and_admins(agent)
    return chat_status_targets(owner, agent)


def session_row(chat: dict, status: str = "") -> dict:
    if not status:
        try:
            from services.delegation import lane_status
            status = lane_status.chat_status(chat.get("id") or "")
        except ImportError:
            status = "idle"
    return {
        "id": chat.get("id") or "",
        "title": chat.get("title") or "",
        "status": status,
        "project_id": chat.get("project_id") or "",
        "delegate_role": chat.get("delegate_role") or "",
        "source_type": session_kind.of_chat(chat).source_type,
        "updated_at": chat.get("updated_at") or "",
    }


def announce_new_chat(chat: dict | None) -> None:
    """A chat row was created (every ``create_chat`` caller): the ``sessions``
    feed of the agent gains it."""
    if not chat or not chat.get("id"):
        return
    emit(_chat_targets(chat), chat.get("agent") or "", "sessions",
         {**session_row(chat, "idle"), "created": True}, shared=_chat_shared(chat))


def _chat_shared(chat: dict) -> bool:
    owner = chat.get("user_sub") or ""
    return is_shared_chat_owner(owner) or is_phone_chat_owner(owner)


def chat_status_changed(targets: Iterable[str], chat_id: str, status: str, agent: str) -> None:
    """The ``sessions`` twin of ``broadcast_chat_status`` (same targets)."""
    emit(targets, agent, "sessions", {"id": chat_id, "status": status})


def chat_meta_changed(chat_id: str, meta: dict, *, owner: str | None = None,
                      agent: str | None = None) -> None:
    """Project or role stamps on a chat (the orchestrator stamp) and its
    title. A caller that holds the chat's owner and agent passes them and no
    row is read."""
    if owner is None or agent is None:
        chat = task_store.get_chat(chat_id)
        if not chat:
            return
        owner, agent = chat.get("user_sub") or "", chat.get("agent") or ""
    row = {"id": chat_id, "user_sub": owner, "agent": agent}
    emit(_chat_targets(row), agent, "sessions", {"id": chat_id, **meta}, shared=_chat_shared(row))


def notification_delivered(user_sub: str, delivery: dict) -> None:
    emit([user_sub], "", "notifications", {
        "id": delivery.get("id") or "", "title": delivery.get("title") or "",
        "body": delivery.get("body") or "", "severity": delivery.get("severity") or "info",
        "source": delivery.get("source") or "", "delivered_at": delivery.get("delivered_at") or "",
        "read": False, "agent_slug": delivery.get("agent_slug") or "",
        "chat_id": delivery.get("chat_id") or "", "href": delivery.get("href") or "",
    }, shared=False)


def file_changed(user_subs: Iterable[str], agent: str, rel_path: str, *, file_id: str = "",
                 source: str = "") -> None:
    """A workspace file changed; ``file_id`` is set for Collabora saves and
    absent for disk writes (the entry's description says so)."""
    emit(user_subs, agent, "file_changes", {
        "id": rel_path, "rel_path": rel_path, "file_id": file_id or "", "source": source or "",
        "at": datetime.now(timezone.utc).isoformat(),
    }, shared=not layout.is_personal(rel_path))


def trigger_fired(trigger: dict | None, error: str | None) -> None:
    if not trigger:
        return
    agent = trigger.get("agent") or ""
    if (trigger.get("scope") or "agent") == "user":
        users = [trigger.get("created_by") or ""]
    else:
        users = _editors_and_admins(agent)
    emit(users, agent, "trigger_fires", {
        "id": trigger.get("id") or "", "name": trigger.get("name") or "",
        "last_fired_at": datetime.now(timezone.utc).isoformat(),
        "fired_count": int(trigger.get("fired_count") or 0) + 1,
        "last_error": error or "",
    }, shared=(trigger.get("scope") or "agent") != "user")


def _on_run_finished(run_id: str, status: str) -> None:
    """``tasks`` delta after a run's terminal write (from the writer's
    thread; the emit hops onto the loop)."""
    try:
        run = task_store.get_run(run_id)
    except psycopg.Error:
        return
    if not run:
        return
    agent = run.get("agent") or ""
    if (run.get("scope") or "agent") == "user":
        users = [run.get("created_by") or ""]
    else:
        users = _editors_and_admins(agent)
    delta = {
        "id": run.get("task_id") or "",
        # The handlers' dispatch skips an app handler's own run;
        # absent on a legacy row with no type.
        **({"task_type": run["task_type"]} if run.get("task_type") else {}),
        "last_run": {"id": run_id, "status": status,
                     "completed_at": run.get("completed_at") or "",
                     "error_message": run.get("error_message") or ""},
    }
    # The cron just moved a day: the next run rides along. Read from the
    # scheduler's own job table (no DB — this hook also fires on the event
    # loop for a resumed run); a failed lookup leaves the key out rather
    # than claiming "no next run", and never costs the last_run delta.
    try:
        from services.scheduler import scheduler
        delta["next_run_time"] = scheduler.next_run_time(run.get("task_id") or "")
    except (ImportError, psycopg.Error, ValueError):
        logger.debug("tasks feed: next run of %s unknown", run.get("task_id"), exc_info=True)
    emit(users, agent, "tasks", delta, shared=(run.get("scope") or "agent") != "user")


# ── Snapshots (sync, the viewer's slice) ───────────────────────────────────


def _task_visible(task: dict, user) -> bool:
    """A task or trigger row in the viewer's slice: their own, or the
    agent's own at the editor tier (an app's own identity included)."""
    if (task.get("scope") or "user") == "user":
        return (task.get("created_by") or "") == user.sub or user.is_admin
    return user.sees_agent_automations(task.get("agent") or "")


def snapshot(feed: str, agent: str, user) -> list[dict]:
    """The viewer's rows of a platform feed for ``agent``. The agent's feeds
    are the members' slice: a viewer a share alone admitted to the app
    holds no row on the agent and reads none of its chats,
    tasks, triggers or checks; the inbox is the viewer's own either way."""
    if feed != "notifications" and not user.can_access_agent(agent):
        return []
    if feed == "sessions":
        from core.session.visibility import chat_history_owner
        owner = chat_history_owner(agent, user.sub)
        # A shared pool's delegated workers are the agent's own work.
        hide = owner != user.sub and not user.sees_agent_automations(agent)
        rows = [session_row(c) for c in task_store.list_chats(owner, agent=agent, limit=100,
                                                              hide_agent_runs=hide)]
        return rows
    if feed == "tasks":
        # Imported here: the runner and the trigger manager import this
        # module lazily, and the scheduler package imports the runner.
        import config
        from services.scheduler import schedule_text, scheduler
        jobs = {j["task_id"]: j for j in scheduler.get_scheduled_jobs()}
        platform_tz = config.get_platform_timezone()
        out = []
        for t in task_store.list_dynamic_tasks(agent)[:100]:
            if not _task_visible(t, user):
                continue
            runs = task_store.list_runs(limit=1, task_id=t.get("id"))
            last = runs[0] if runs else None
            # The schedule in words, in the task's zone (named when the
            # words carry a clock time), so a page prints text and never
            # humanizes a cron itself — the widget kit prints exactly this.
            effective_tz = t.get("user_tz") or platform_tz
            out.append({
                "id": t.get("id") or "", "name": t.get("name") or "",
                "task_type": t.get("task_type") or "", "schedule": t.get("schedule") or "",
                "interval_seconds": t.get("interval_seconds"), "run_at": t.get("run_at") or "",
                "user_tz": t.get("user_tz") or "", "effective_tz": effective_tz,
                "schedule_text": schedule_text.describe({**t, "effective_tz": effective_tz}),
                "next_run_time": (jobs.get(t.get("id")) or {}).get("next_run_time"),
                "enabled": bool(t.get("enabled", True)), "scope": t.get("scope") or "user",
                "last_run": ({"id": last.get("id"), "status": last.get("status") or "",
                              "completed_at": last.get("completed_at") or "",
                              "error_message": last.get("error_message") or ""}
                             if last else None),
            })
        return out
    if feed == "notifications":
        from storage.automation import notification_store
        rows = notification_store.list_deliveries(user.sub, limit=50)
        if getattr(user, "render_app", ""):
            # A render's inbox is the app's agent's alone: the one feed not
            # bound to the app's agent, and a picture is of the app.
            rows = [d for d in rows if (d.get("agent_slug") or "") == agent]
        return [{
            "id": d.get("id") or "", "title": d.get("title") or "", "body": d.get("body") or "",
            "severity": d.get("severity") or "info", "source": d.get("source") or "",
            "delivered_at": d.get("delivered_at") or "", "read": bool(d.get("read")),
            "agent_slug": d.get("agent_slug") or "", "chat_id": d.get("chat_id") or "",
            "href": d.get("href") or "",
        } for d in rows]
    if feed == "trigger_fires":
        from storage.automation import trigger_store
        out = []
        for t in trigger_store.list_triggers(agent=agent):
            if not _task_visible(t, user):
                continue
            out.append({
                "id": t.get("id") or "", "name": t.get("name") or "",
                "last_fired_at": t.get("last_fired_at") or "",
                "fired_count": int(t.get("fired_count") or 0),
                "last_error": t.get("last_error") or "",
            })
        return out
    if feed == "file_changes":
        return []
    if feed == "check_verdicts":
        from storage.checks import db_checks
        scope_sub = None if user.can_manage_agent(agent) else user.sub
        return [verdict_row(v) for v in db_checks.list_verdicts(
            agent, user_sub=scope_sub, limit=100, agent_scope=user.sees_agent_automations(agent))]
    if feed == "checks":
        return checks_snapshot(agent, user)
    raise KeyError(feed)


def _viewer_username(agent: str, user) -> str:
    """The viewer's username on an agent with personal sessions; "" on a
    shared-only agent and for an app identity (no private tree)."""
    from core.session.visibility import is_shared_only
    if is_shared_only(agent):
        return ""
    return task_store.get_username_by_sub(getattr(user, "sub", "") or "") or ""


def checks_snapshot(agent: str, user) -> list[dict]:
    """The ``checks`` feed: the agent's checks the viewer may
    see — a manager every one, a member those without problems — plus the
    viewer's own private ones, each with the last verdict in the viewer's
    slice (a manager's is the agent's, a member's their own plus the
    agent-scope rows, as ``check_verdicts``)."""
    from services.checks import documents
    from storage.checks import db_checks
    manages = user.can_manage_agent(agent)
    items = [it for it in documents.load_checks(agent, "") if manages or not it.problems]
    username = _viewer_username(agent, user)
    if username:
        items.extend(documents.load_checks(agent, username))
    scope_sub = None if manages else user.sub
    out = []
    for it in items:
        # The listing is by name; a private check may share a name with
        # the agent's, so the owner decides which rows count.
        recent = db_checks.list_verdicts(agent, user_sub=scope_sub, check_name=it.name, limit=10,
                                         agent_scope=user.sees_agent_automations(agent))
        last = next((v for v in recent if (v.get("owner") or "") == it.owner), None)
        out.append(check_row(it, last))
    return out


def check_row(it, last: dict | None) -> dict:
    """A check as the ``checks`` feed carries it: the listing's words, no
    document and no script, and the last verdict trimmed."""
    return {
        "id": it.ref, "name": it.name, "owner": it.owner,
        "description": it.doc.get("description") or "",
        "mandatory": it.mandatory, "applies": it.applies,
        "condition": it.doc.get("condition") or {}, "rounds": it.rounds,
        "sections": it.sections, "broken": bool(it.problems),
        "updated_at": it.updated_at or "",
        "last_verdict": last_verdict_row(last) if last else None,
    }


def last_verdict_row(v: dict) -> dict:
    return {
        "id": v.get("id") or "", "status": v.get("status") or "", "pass": bool(v.get("pass")),
        "score": v.get("score"), "summary": v.get("summary") or "", "round": int(v.get("round") or 0),
        "chat_id": v.get("chat_id") or "", "run_id": v.get("run_id") or "",
        "ran_on": v.get("ran_on") or "", "created_at": v.get("created_at") or "",
    }


def check_changed(agent: str, owner: str, name: str, it, user_sub: str = "") -> None:
    """A check was written (``it``) or removed (None) — the ``checks`` feed
    of the agent's members, or of the owner of a private one. A write
    carries the row without its verdict (the page keeps what it has)."""
    ref = f"user:{name}" if owner else f"agent:{name}"
    users = [user_sub] if owner else _members_and_admins(agent)
    if it is None:
        delta: dict = {"id": ref, "removed": True}
    else:
        delta = {k: v for k, v in check_row(it, None).items() if k != "last_verdict"}
    emit(users, agent, "checks", delta, shared=not owner)


def verdict_row(v: dict) -> dict:
    """A verdict as the feed carries it."""
    return {
        "id": v.get("id") or "", "check": v.get("check_name") or "", "owner": v.get("owner") or "",
        "section": v.get("section") or "", "status": v.get("status") or "",
        "pass": bool(v.get("pass")), "score": v.get("score"), "summary": v.get("summary") or "",
        "findings": (v.get("findings") or [])[:6], "round": int(v.get("round") or 0),
        "chat_id": v.get("chat_id") or "", "run_id": v.get("run_id") or "",
        "ran_on": v.get("ran_on") or "", "cost_usd": float(v.get("cost_usd") or 0),
        "created_at": v.get("created_at") or "",
    }


def verdict_landed(v: dict, agent: str, user_sub: str) -> None:
    """A check's verdict: the ``check_verdicts`` feed of the
    person judged, or of the agent's editor tier for an agent-scope session."""
    users = [user_sub] if user_sub else _editors_and_admins(agent)
    emit(users, agent, "check_verdicts", verdict_row(v), shared=not user_sub)
    # The ``checks`` feed's row of that check gains the verdict as its last.
    owner = v.get("owner") or ""
    name = v.get("check_name") or ""
    if name:
        emit(users, agent, "checks", {"id": f"user:{name}" if owner else f"agent:{name}",
                                      "last_verdict": last_verdict_row(v)}, shared=not user_sub)


def chat_turn_finished(chat: dict, turn: dict) -> None:
    """A chat's turn ended: a ``sessions`` delta carrying
    ``turn`` — the handlers' event ``turn_finished``."""
    if not chat or not chat.get("id"):
        return
    emit(_chat_targets(chat), chat.get("agent") or "", "sessions",
         {"id": chat.get("id") or "", "turn": turn}, shared=_chat_shared(chat))


# ── Methods (sync, as the viewer) ───────────────────────────────────────────


def provider_status(agent: str, row: dict, user) -> list[dict]:
    """``integrations.status``: for each of the agent's connected-account
    MCPs, whether the identity the app's calls RUN WITH has an account —
    the agent's service account for a shared app, the owner's for a
    personal one — the account's email or
    label, and whose it is: ``you`` (the viewer is that owner), ``the
    owner`` or ``the agent``. The `connect` widget and the approval card
    read it, so nobody is told to connect an account a button never uses
    (the card said "not connected for you" to the agent's own buttons)."""
    from services.apps import headless_exec
    from services.mcp import mcp_registry
    sub, word = headless_exec.runs_as(row)
    if word == "the owner" and sub == (getattr(user, "sub", "") or ""):
        word = "you"
    # A share admits to the app, not to the agent: a viewer who holds no
    # place on it learns whether an account is connected, never whose.
    member = user is not None and user.can_access_agent(agent)
    out = []
    for m in (mcp_registry.get_agent_mcps(agent, placement=placement.LOCAL_PLACEMENT) or []):
        manifest = getattr(m, "manifest", None) or m
        creds = getattr(manifest, "credentials", None)
        oauth = (getattr(creds, "oauth", None) or {}) if creds else {}
        if not oauth:
            continue
        account = headless_exec.connected_account(m.name, agent, sub)
        out.append({"mcp": m.name, "provider": oauth.get("provider_id") or "",
                    "connected": bool(account), "account": account if member else "",
                    "identity": word})
    return out


def run_method(method: str, agent: str, row: dict, user, args, *,
               role: str | None = None, path_gate=None) -> dict:
    """Answer one platform method; raises ValueError with a user-facing
    reason for a bad request, PermissionError when the viewer may not.
    ``role`` is the role the caller's floors were judged at (a
    person a share admits holds the share's role), so ``viewer.me`` never
    disagrees with the floors; without it the per-agent acting role.
    ``path_gate`` is the files API's path resolver
    (``api.agents.files.safe_agent_path``), passed by the route that
    answers the method; a file method without it is refused. An outside
    person reaches no platform method: their session passes the member
    checks of its own agent, so it is refused here first. The names of
    ``SERVER_METHODS`` are refused on every road that comes here."""
    args = args if isinstance(args, dict) else {}
    if method in SERVER_METHODS:
        raise PermissionError("only the app's own server may ask this")
    if getattr(user, "is_external", False):
        raise PermissionError("not available to outside people")
    if method == "viewer.me":
        u = task_store.get_user(user.sub) or {}
        return {
            "sub": user.sub,
            "name": u.get("display_name") or u.get("name") or user.name,
            "username": u.get("username") or "",
            "role": role or user.acting_role(agent),
            "external": False,
        }
    if method == "integrations.status":
        return {"providers": provider_status(agent, row, user)}
    if method == "tasks.run_result":
        run_id = str(args.get("run_id") or "")
        run = task_store.get_run(run_id) if run_id else None
        if not run or (run.get("agent") or "") != agent:
            raise ValueError("run not found")
        personal = (run.get("scope") or "agent") == "user"
        if personal and run.get("created_by") != user.sub and not user.is_admin:
            raise PermissionError("not your run")
        if not user.can_access_agent(agent):
            raise PermissionError("not your agent")
        if not personal and not user.sees_agent_automations(agent):
            raise PermissionError("not your run")
        return {"id": run_id, "status": run.get("status") or "",
                "output_text": (run.get("output_text") or "")[:32_000],
                "error_message": run.get("error_message") or "",
                "started_at": run.get("started_at") or "", "completed_at": run.get("completed_at") or ""}
    if method == "notifications.create":
        title = str(args.get("title") or "").strip()[:200]
        body = str(args.get("body") or "").strip()[:2000]
        severity = notification_severity.normalize(args.get("severity"))
        if not title:
            raise ValueError("title is required")
        from storage.automation import notification_store
        if user.is_api_key:
            raise PermissionError("a viewer claim is required to notify someone")
        delivery = notification_store.create_delivery(
            user_sub=user.sub, title=title, body=body, severity=severity, scope="user",
            source="app", agent_slug=agent,
        )
        return {"id": delivery["id"], "delivered": True, "_delivery": delivery}
    if method in FILE_METHODS:
        return _run_file_method(method, agent, row, user, args, path_gate)
    if method == MEDIA_METHOD:
        return _run_media(agent, row, user, args, path_gate)
    if method in MEDIA_PUT_METHODS:
        return _run_media_copy(method, agent, row, user, args, path_gate)
    if method in SETUP_METHODS:
        return _run_setup_method(method, agent, row, user, args)
    if method == AUDIENCE_METHOD:
        return _run_audience(row, user, role)
    if method == FORGET_METHOD:
        if not is_app_identity(row, user):
            raise PermissionError("only the app's own server may do this")
        return {"_forget": row}
    if method in VIEWER_DATA_METHODS:
        return _run_viewer_data(method, row, user, args)
    raise KeyError(method)


def is_app_identity(row: dict, user) -> bool:
    """Whether ``user`` is ``app_principal(row)``: the app's own server (its
    launch token alone), a handler's wake or a step."""
    from auth.providers import SESSION_SUB_PREFIX
    return (getattr(user, "sub", "") or "") == f"{SESSION_SUB_PREFIX}app:{row['id']}"


def audience_reader_ok(row: dict, user) -> bool:
    """Whether a PERSON may read the app's audience page-side:
    a platform admin, the owner of a personal
    app, or an editor or manager of the app's OWN agent; a person a share
    admits, a placed editor included, reads it through the app's server
    alone. The app identity is judged before this."""
    from auth import roles
    if user.is_admin:
        return True
    if row.get("username"):
        return (row.get("owner_sub") or "") == user.sub
    return roles.can_edit(user.effective_role(row.get("agent") or ""))


def _run_audience(row: dict, user, role: str | None) -> dict:
    """``app.audience``: the app itself reads it; a person reads it when
    ``audience_reader_ok`` admits them. Names and usernames are blank for
    every reader but a platform admin while the directory is closed to
    members, so a page matches viewers by
    ``sub``; ``role`` is the one the floors judged, so an admin's agent
    session, judged at its row, reads blank names like any session."""
    from auth import roles
    from services.apps import audience as _audience
    from storage.sharing.share_store import SETTING_DIRECTORY
    if is_app_identity(row, user):
        is_admin = False
    elif getattr(user, "is_api_key", False) or getattr(user, "render_app", ""):
        raise PermissionError("the audience is read by the app itself or on a person's own page")
    elif not audience_reader_ok(row, user):
        raise PermissionError("the audience is for the app's own editors and managers")
    else:
        is_admin = roles.is_admin(role) if role else bool(user.is_admin)
    names = is_admin or task_store.get_platform_setting(SETTING_DIRECTORY) != "0"
    return _audience.describe_audience(row, names=names)


def _run_viewer_data(method: str, row: dict, user, args: dict) -> dict:
    """``viewer.data.read`` / ``viewer.data.write``: the viewer's own
    document in a single-file app, on a person's own page (never a bearer
    or the render; the platform route requires the page's claim)."""
    from services.apps import viewer_data
    if getattr(user, "is_api_key", False) or getattr(user, "render_app", ""):
        raise PermissionError("your saved data is read on your own page")
    from storage.apps import db_apps
    if db_apps.app_kind_of(row).serves_tree:
        raise PermissionError("a folder app keeps per-viewer data in its own database")
    if method == "viewer.data.read":
        return viewer_data.read(row, user.sub)
    return viewer_data.write(row, user.sub, doc=args.get("doc"), patch=args.get("patch"))


def mcp_status(agent: str, row: dict, user) -> dict[str, dict]:
    """``setup.status``'s ``mcps``: one entry per MCP the page's manifest
    names (``manifest.graded_mcps``) — ``requires.mcps``, the ``mcp`` of
    every ``mcp_tool`` button (stored as the server key; answered under the
    manifest name too) and the ``mcps`` of a ``setup.status`` action —
    ``{enabled, connected, fix, reason}``. ``enabled``: the agent has it on
    ANY placement (``get_agent_mcps_all_placements`` — the page describes
    the agent's configuration, not the headless placement buttons run on: a
    browser MCP on a satellite is the agent's). ``connected``: this viewer
    has an account when the MCP's credentials are ``per_user`` (any account,
    the Integrations page's own predicate); ``True`` when nothing is to
    connect. ``fix``: ``none`` / ``connect`` (the viewer, under User
    Settings → Integrations) / ``admin`` (not installed, requested and
    waiting, disabled on the platform, explicit mode with no instance
    authorizing the agent, or not enabled for the agent), with a ``reason``
    a page prints as it is — so a setup page greys a card whose MCP is
    missing and says what would fix it."""
    from services.apps import manifest as _mf
    from services.mcp import mcp_registry
    from storage.identity import credential_store
    from storage.mcp import mcp_request_store, mcp_store
    names = _mf.graded_mcps(row)
    if not names:
        return {}
    have: dict[str, object] = {}
    for m in mcp_registry.get_agent_mcps_all_placements(agent) or []:
        have[m.name] = m
        if getattr(m, "server_name", ""):
            have[m.server_name] = m
    try:
        open_pairs = mcp_request_store.open_requests_by_pair()
    except Exception:
        logger.exception("setup.status: open MCP requests lookup failed for %s", agent)
        open_pairs = {}
    try:
        states = mcp_store.get_all_mcp_states()
    except psycopg.Error:
        states = {}
    viewer_sub = getattr(user, "sub", "") or ""
    out: dict[str, dict] = {}
    for name in names:
        manifest = have.get(name) or mcp_registry.get_manifest(name) \
            or mcp_registry.get_manifest_by_config_key(name)
        canonical = getattr(manifest, "name", "") or name
        label = getattr(manifest, "label", "") or name
        creds = getattr(manifest, "credentials", None)
        per_user = bool(creds) and getattr(creds, "type", "") == "per_user"
        connected = True
        if per_user:
            try:
                connected = bool(credential_store.list_user_accounts(viewer_sub, canonical))
            except Exception:
                logger.exception("setup.status: account lookup failed for %s", canonical)
                connected = False
        enabled = name in have
        if enabled:
            if connected:
                fix, reason = "none", ""
            else:
                fix, reason = "connect", f"connect your {label} account under User Settings → Integrations"
        elif manifest is None:
            fix, reason = "admin", f"{label} is not installed on this OtoDock; ask an admin"
        elif (canonical, agent) in open_pairs:
            fix, reason = "admin", f"{label} is requested for this agent and waits for an admin"
        elif states.get(canonical) is False:
            fix, reason = "admin", f"{label} is disabled on this OtoDock; ask an admin"
        elif getattr(manifest, "assignment_mode", "auto") == "explicit" \
                and not mcp_store.is_agent_authorized_for_mcp(canonical, agent):
            fix, reason = "admin", f"an admin has to attach an instance of {label} to this agent"
        else:
            fix, reason = "admin", f"{label} is not enabled for this agent (Agent Settings → MCPs)"
        entry = {"enabled": enabled, "connected": connected, "fix": fix, "reason": reason}
        out[name] = entry
        if canonical != name:
            out.setdefault(canonical, entry)
    return out


def graded_labels(actions: list[dict]) -> None:
    """The name a person reads for each tool a ``setup.status`` action
    grades, on the action as ``mcp_labels`` for the approval card: the
    installed manifest's label, else the name itself. A raw catalog
    document reaches this unvalidated: anything but a list is passed by."""
    from services.apps import manifest as _mf
    from services.mcp import mcp_registry
    for a in actions:
        if not (isinstance(a, dict) and a.get("type") == _mf.PLATFORM_ACTION and isinstance(a.get("mcps"), list)):
            continue
        labels: dict[str, str] = {}
        for name in a["mcps"]:
            if not isinstance(name, str):
                continue
            manifest = mcp_registry.get_manifest(name) or mcp_registry.get_manifest_by_config_key(name)
            labels[name] = str(getattr(manifest, "label", "") or name)
        a["mcp_labels"] = labels


def _run_setup_method(method: str, agent: str, row: dict, user, args: dict) -> dict:
    """The viewer's own setup state — with the agent's name and description,
    the template it was made from (``template_origin``) and the standing of
    the MCPs the page names (``mcp_status``) — or the intent to complete
    it: the completion itself is async (the delete fans out and commits) and
    runs in ``finish_platform_result`` off the ``_setup`` marker. A bearer,
    the app identity and a render never reach a person's setup."""
    from services.agents import setup_state
    from services.community.community_persona import template_origin
    from storage.agents import agent_store
    if getattr(user, "is_api_key", False) or getattr(user, "render_app", ""):
        raise PermissionError("a person's own page is required")
    username = task_store.get_username_by_sub(user.sub) or ""
    agent_row = agent_store.get_agent(agent) or {}
    can_manage = bool(user.is_admin or user.can_manage_agent(agent))
    if method == "setup.status":
        return {**setup_state.status(agent, username, agent_row), "can_complete_agent": can_manage,
                "display_name": str(agent_row.get("display_name") or agent),
                "description": str(agent_row.get("description") or ""),
                "template": template_origin(agent_row),
                "mcps": mcp_status(agent, row, user)}
    scope = str(args.get("scope") or "user")
    if scope not in ("user", "agent"):
        raise ValueError("scope is user or agent")
    if scope == "agent" and not can_manage:
        raise PermissionError("completing the agent's own setup needs a manager")
    if scope == "user" and not username:
        raise ValueError("this account has no username")
    return {"scope": scope, "status": "completing",
            "_setup": {"agent": agent, "username": username, "sub": user.sub, "scope": scope}}


# ── Files by declared prefixes ──────────────────────────


def _declared_prefixes(row: dict, mode: str) -> list[str]:
    """The prefixes the app may reach for ``mode`` (``read`` covers write
    prefixes too); a personal app's ``{owner}`` resolves from the owner's
    row at call time, never from a stored name."""
    from services.apps import manifest as _mf
    block = _mf.parse_files(row)
    prefixes = list(block.get(mode) or [])
    if mode == "read":
        prefixes += [p for p in block.get("write") or [] if p not in prefixes]
    owner = task_store.get_user(row.get("owner_sub") or "") if row.get("username") else None
    owner_name = (owner or {}).get("username") or ""
    out = []
    for p in prefixes:
        if "{owner}" in p:
            if not owner_name:
                continue
            p = p.replace("{owner}", owner_name)
        out.append(p.strip("/"))
    return out


def _matches(rel: str, prefixes: list[str]) -> bool:
    return any(rel == p or rel.startswith(p + "/") for p in prefixes)


def _list_app_folder(agent: str, row: dict, rel: str) -> dict:
    """``files.list`` of the authorized folder ``rel``: opened beneath the
    agent's real folder with no link followed and listed from that handle
    (a folder swapped for a link after the check lists nothing of its
    target), at most ``FILE_LIST_SCAN_MAX`` names read."""
    import os
    import stat

    from core import agent_folder
    from services.apps import app_folders
    from services.infra import safe_fs
    root = agent_folder.agent_root(agent)
    kind = safe_fs.kind_beneath(root, rel)
    if kind.kind != "dir":
        # A folder the manifest declares and nobody has made again since
        # it went (a person removed it, or the last file of a paired
        # machine's copy): empty until the next approved release.
        if kind.kind == "missing" and rel in app_folders.declared_folders(row):
            return {"path": rel, "entries": []}
        raise ValueError("not a folder")
    try:
        fd = safe_fs.open_dir_beneath(root, rel)
    except OSError as exc:
        raise PermissionError("that folder cannot be listed") from exc
    try:
        names: list[str] = []
        with os.scandir(fd) as it:
            for entry in it:
                if len(names) >= FILE_LIST_SCAN_MAX:
                    raise ValueError("the folder holds too many entries to list")
                if not entry.name.startswith("."):
                    names.append(entry.name)
        out = []
        for name in sorted(names)[:FILE_LIST_MAX]:
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                continue
            folder = stat.S_ISDIR(st.st_mode)
            out.append({"name": name, "type": "folder" if folder else "file",
                        "size": 0 if folder else st.st_size})
    finally:
        os.close(fd)
    return {"path": rel, "entries": out}


def resolve_app_file(method: str, agent: str, row: dict, user, args: dict,
                     path_gate) -> tuple[str, str, Path]:
    """Every gate the files methods run before they read, list or write:
    the caller a member of the agent, the declared prefix on the path as
    written, the files API's own gate (``path_gate``) at the caller's role,
    the declared prefix again on the RESOLVED path, the never-declarable
    names. ``(raw, rel, resolved)``; a refusal raises ``PermissionError`` or
    ``ValueError`` with its sentence. A button's declared file field is
    judged here too (``api/apps/app_actions.py``)."""
    from fastapi import HTTPException

    import config as _config
    from services import path_roles
    from services.apps.app_deploy import NEVER_SEGMENTS
    # A share admits to the app, not to the agent: a viewer
    # with no place on the agent reads none of its files, whatever the app
    # declares. The app identity and a render pass as the agent's own.
    if not user.can_access_agent(agent):
        raise PermissionError("not available: the agent's files are for its members, "
                              "and this app was shared with you")
    raw = str(args.get("path") or "").strip().strip("/")
    if not raw or "\x00" in raw:
        raise ValueError("path is required")
    # A personal app names a path as it declares it (``workspace/…``); it
    # lands in its owner's tree. The full ``users/<owner>/…`` form works too.
    if row.get("username") and raw.split("/")[0] == layout.WORKSPACE:
        owner = task_store.get_user(row.get("owner_sub") or "") or {}
        if owner.get("username"):
            raw = f"{layout.USERS}/{owner['username']}/{raw}"
    mode = "write" if method == "files.write" else "read"
    prefixes = _declared_prefixes(row, mode)
    if not _matches(raw, prefixes):
        raise PermissionError(f"{raw} is outside the app's declared {mode} prefixes")
    agent_dir = _config.get_agent_dir(agent)
    if path_gate is None:
        raise PermissionError("the files API's path gate is required")
    try:
        resolved, _u = path_gate(agent_dir, agent, raw, user, writing=(mode == "write"),
                                 app_identity=is_app_identity(row, user))
    except HTTPException as e:
        raise PermissionError(str(e.detail)) from e
    rel = resolved.relative_to(agent_dir.resolve()).as_posix()
    if not _matches(rel, prefixes):
        raise PermissionError(f"{raw} resolves outside the app's declared prefixes")
    parts = rel.split("/")
    if any(seg in NEVER_SEGMENTS for seg in parts) or path_roles.is_protected_credentials_path(rel):
        raise PermissionError("that path is never reachable from an app")
    return raw, rel, resolved


def _run_file_method(method: str, agent: str, row: dict, user, args: dict, path_gate) -> dict:
    """Resolve the path first (the files API's own gate), match the
    declared prefixes against the RESOLVED path, refuse the never-
    declarable segments again (``resolve_app_file``), then read, list or
    write."""
    from core import agent_folder
    from services.infra import safe_fs
    _raw, rel, resolved = resolve_app_file(method, agent, row, user, args, path_gate)
    if method == "files.list":
        return _list_app_folder(agent, row, rel)
    # The one root every file method opens beneath: the agent's real folder,
    # the folder the gates counted ``rel`` from.
    root = agent_folder.agent_root(agent)
    if method == "files.read":
        # The resolved (and so authorized) path is opened strictly: a link
        # swapped in after the check is refused, never followed.
        try:
            data = safe_fs.read_bytes_beneath(root, rel, max_size=FILE_MAX_BYTES)
        except safe_fs.FileTooLarge as exc:
            raise ValueError("the file is larger than 2 MB") from exc
        except FileNotFoundError as exc:
            raise ValueError("not a file") from exc
        except safe_fs.NotRegularFile as exc:
            raise ValueError("not a file") from exc
        except OSError as exc:
            raise PermissionError("that path is not a regular file the app may read") from exc
        return {"path": rel, "content": data.decode("utf-8", "replace"), "size": len(data)}
    content = args.get("content")
    if not isinstance(content, str):
        raise ValueError("content (a string) is required")
    if len(content.encode("utf-8")) > FILE_MAX_BYTES:
        raise ValueError("content is larger than 2 MB")
    if resolved.is_dir():
        raise ValueError("a folder is at that path")
    # Beneath the agent's real folder at the checked rel: the write lands
    # there or nowhere.
    try:
        safe_fs.atomic_write_beneath(root, rel, content.encode("utf-8"), mkdirs=True)
    except OSError as exc:
        raise PermissionError("that path cannot be written (a link, or not a regular file)") from exc
    return {"path": rel, "size": len(content.encode("utf-8")),
            "_written": (agent, rel, str(resolved))}


# ── Media links ────────────────────────────────────────────────────────────


def open_media(agent: str, row: dict, user, path, path_gate, *, copy: bool = False) -> media_links.MediaFile:
    """The file a media link names, opened for reading after every gate of
    a file method (``resolve_app_file``): an inert kind by its RESOLVED
    name, the resolved place opened beneath the agent's own folder with no
    link followed below it, a regular file, and the same kind by the bytes
    read from that descriptor. The root is the one the gate's place is
    counted from (``agent_folder.agent_root``): an agent folder that an
    operator moved behind a link is followed once, there. The mint and
    every request on the link call this one function. ``copy``: the file a
    copy into the app's own media takes, which may also be a document
    (``media_links.copy_kind_of``, and an Office file's zip by
    ``office_ok``); a workspace address never names one."""
    from core import agent_folder
    from services.infra import safe_fs
    _raw, rel, _resolved = resolve_app_file(MEDIA_METHOD, agent, row, user, {"path": path}, path_gate)
    kind = media_links.copy_kind_of(rel) if copy else media_links.kind_of(rel)
    if kind is None:
        raise ValueError(media_links.copy_refusal(rel, b"") if copy
                         else "not a video, an audio file or a picture an app can show")
    try:
        fd, st = safe_fs.open_regular_for_read(agent_folder.agent_root(agent), rel)
    except (FileNotFoundError, safe_fs.NotRegularFile) as exc:
        raise ValueError("not a file") from exc
    except OSError as exc:
        raise PermissionError("that path is not a regular file the app may read") from exc
    try:
        head = os.pread(fd, media_links.HEAD_BYTES, 0)
        why = media_links.copy_refusal(rel, head) if copy else ("" if kind.check(head) else media_links.NOT_ITS_NAME)
        if not why and copy and kind.kind == media_links.DOCUMENT:
            why = media_links.office_ok(fd, rel)
        if why:
            raise ValueError(why)
    except BaseException:
        os.close(fd)
        raise
    return media_links.MediaFile(fd, st, rel, kind.kind, kind.mime)


def call_cost(method: str, args) -> float:
    """What a platform call takes from its caller's reserve
    (``call_rate``): one, and one for every four files of a batch of media
    links."""
    paths = args.get("paths") if method == MEDIA_METHOD and isinstance(args, dict) else None
    return float(max(1, -(-len(paths) // 4))) if isinstance(paths, list) else 1.0


def _page_only(row: dict, user) -> None:
    if getattr(user, "is_external", False):
        raise PermissionError("not available to outside people")
    if (getattr(user, "is_api_key", False) or getattr(user, "render_app", "")
            or is_app_identity(row, user)):
        raise PermissionError("a media link is made on a person's own page")


def page_media(agent: str, row: dict, user, path, path_gate) -> media_links.MediaFile:
    """Everything ``files.media`` asks of the caller and of the file, for
    the mint and for every request on the link: a person (never an outside
    one, a bearer, the app identity or the render), then ``open_media``."""
    _page_only(row, user)
    return open_media(agent, row, user, path, path_gate)


def _media_link(agent: str, row: dict, user, path, path_gate) -> dict:
    media = page_media(agent, row, user, path, path_gate)
    os.close(media.fd)
    try:
        link, lease = media_links.issue(row["id"], user.sub, str(path), media.rel, media.kind)
    except media_links.TableFull as exc:
        raise ValueError("too many files are open at once, try again in a moment") from exc
    logger.debug("media link: app=%s viewer=%s file=%s", row.get("slug"), user.sub,
                 media.rel.rsplit("/", 1)[-1])
    return {"path": media.rel, "url": link.address(media.stat), "expires_in": lease, "kind": media.kind,
            "mime": media.mime, "size": media.stat.st_size}


def _run_media_copy(method: str, agent: str, row: dict, user, args: dict, path_gate) -> dict:
    """``media.put`` and ``media.remove``, a person's own page alone (the
    host's dialog asks first). A put's dry run answers what the dialog shows
    (the path as resolved, its size and kind, and the version the copy must
    still find) with every gate run and nothing copied; the put copies the
    file that version names, from a folder the app declares to read, and
    records that folder. A remove's dry run names the copy as the record
    does, for the host's question."""
    import config as _config
    from services.apps import app_media_store
    _page_only(row, user)
    if not task_store.app_kind_of(row).serves_tree:
        raise ValueError("only an app with its own folder holds media")
    if not user.can_access_agent(agent):
        raise PermissionError("not available: the agent's files are for its members, "
                              "and this app was shared with you")
    if method == "media.remove":
        name = str(args.get("name") or "")
        if args.get("dry") is True:
            return app_media_store.describe(row, name)
        return app_media_store.remove(row, name, by=user.sub)
    if args.get("wait") is True:
        # The host's ask after a copy that answered "copying": at once, from
        # the record first, holding no place while the copy runs.
        return app_media_store.copy_state(row, str(args.get("name") or ""))
    media = open_media(agent, row, user, args.get("path"), path_gate, copy=True)
    try:
        limit = _config.MAX_UPLOAD_SIZE_BYTES
        if media.stat.st_size > limit:
            raise ValueError(f"the file is larger than {limit // (1024 * 1024)} MB, the most a file may be here")
        version = app_media_store.version_of(media.stat)
        name = media.rel.rsplit("/", 1)[-1]
        if args.get("dry") is True:
            return {"path": media.rel, "name": name, "size": media.stat.st_size, "kind": media.kind,
                    "version": version}
        if args.get("version") != version:
            raise ValueError(app_media_store.CHANGED)
        folder = next(p for p in _declared_prefixes(row, "read") if _matches(media.rel, [p]))
        from core import file_commit
        copy = app_media_store.begin(row, media.fd, media.stat, title=name, folder=folder, by=user.sub)
        try:
            job = file_commit.submit_in(app_media_store.COPY_LANE, app_media_store.finish_queued, copy,
                                        name="app media copy")
        except BaseException as exc:
            raise ValueError(app_media_store.abandon(copy)) from exc
        return app_media_store.first_answer(copy, job)
    finally:
        os.close(media.fd)


def _run_media(agent: str, row: dict, user, args: dict, path_gate) -> dict:
    """``files.media``: one link for ``path``, or one per entry of
    ``paths`` (each a link or ``{path, error}``). A person's own page
    only: the address it answers needs no credential."""
    _page_only(row, user)
    paths = args.get("paths")
    if paths is None:
        return _media_link(agent, row, user, args.get("path"), path_gate)
    if (not isinstance(paths, list) or not 1 <= len(paths) <= media_links.BATCH_MAX
            or any(not isinstance(p, str) for p in paths)):
        raise ValueError(f"paths is a list of 1 to {media_links.BATCH_MAX} paths")
    links: list[dict] = []
    for p in paths:
        try:
            links.append(_media_link(agent, row, user, p, path_gate))
        except (ValueError, PermissionError) as e:
            links.append({"path": p, "error": str(e)})
    return {"links": links}

"""Characterization of the notification manager (``services/notifications/notification_manager.py``):
who each notice, chat frame and file frame is for, and what every dashboard connection's two
queues hold after it. A module split moves these bodies into other modules and the answers stay
the same, so each test records them against a golden file. The connections are registered as a
dashboard registers them, the audiences come from the agents' member rows, and the catalog and
the push senders are recorded at their own modules. A later change of an answer records the
golden again, with its reason in the commit.
"""

import asyncio
import re

import pytest

from core import background
from core.session import session_kind
from core.session.visibility import shared_chat_owner, task_chat_owner
from services.apps import catalog
from services.notifications import notification_manager as nm, push_sender
from storage import database as task_store
from storage.agents import agent_store
from storage.automation import notification_store
from storage.identity import db_users
from storage.pg import get_conn
from tests.fixtures.characterization.golden_master import check_golden

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX32 = re.compile(r"\b[0-9a-f]{32}\b")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:\d{2}|Z)?")

USERNAMES = {"user-admin": "admin", "user-manager": "manager",
             "user-viewer": "viewer", "user-viewer2": "viewer2"}
# alpha works in both spaces; pool is Shared-only (its rows hold the editor tier).
MEMBERS = (("user-manager", "alpha", "editor"), ("user-viewer", "alpha", "viewer"),
           ("user-viewer2", "alpha", "contributor"),
           ("user-manager", "pool", "manager"), ("user-viewer2", "pool", "editor"))
# The dashboard's connections: (user, connection, platform, state, queue kind).
# A "plain" connection is a bare asyncio.Queue with no live queue.
EVERYONE = (("user-admin", "admin-web", "web", "active", "dashboard"),
            ("user-manager", "manager-web", "web", "active", "dashboard"),
            ("user-manager", "manager-app", "android", "idle", "dashboard"),
            ("user-manager", "manager-plain", "web", "active", "plain"),
            ("user-viewer", "viewer-web", "web", "away", "dashboard"),
            ("user-viewer2", "viewer2-web", "web", "idle", "dashboard"))


class _Mask:
    """Ids by their order of appearance, clock values and the install id."""

    def __init__(self):
        self.ids: dict[str, str] = {}

    def _id(self, match) -> str:
        return self.ids.setdefault(match.group(0), f"<id{len(self.ids) + 1}>")

    def __call__(self, value):
        if isinstance(value, dict):
            return {k: self(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self(v) for v in value]
        if isinstance(value, str):
            value = _UUID.sub(self._id, value)
            value = _TIME.sub("<time>", value)
            return _HEX32.sub("<install-id>", value)
        return value


def _drain(queue) -> list:
    out = []
    while True:
        try:
            out.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return out


def _drain_live(live) -> list:
    out = []
    while (frame := live.get_nowait()) is not None:
        out.append(frame)
    return out


class _World:
    """The connections a test registered (read after each case), and what
    the catalog and the push senders were handed."""

    def __init__(self, monkeypatch):
        self.conns: list[tuple[str, str, object, object]] = []
        self.calls: list = []
        self.pushes: list = []

        async def _send_to_user(user_sub, payload):
            self.pushes.append(["send_to_user", user_sub, payload])

        async def _send_fcm(data, payload, platform):
            self.pushes.append(["send_fcm", platform, data, payload])
            return True

        monkeypatch.setattr(push_sender, "send_to_user", _send_to_user)
        monkeypatch.setattr(push_sender, "send_fcm", _send_fcm)
        monkeypatch.setattr(catalog, "chat_status_changed", lambda targets, chat_id, status, agent:
                            self.calls.append(["sessions", sorted(targets), chat_id, status, agent]))
        monkeypatch.setattr(catalog, "chat_meta_changed", lambda chat_id, meta, owner=None, agent=None:
                            self.calls.append(["sessions meta", chat_id, meta, owner, agent]))
        monkeypatch.setattr(catalog, "notification_delivered", lambda user_sub, delivery:
                            self.calls.append(["notifications", user_sub, delivery.get("title")]))
        monkeypatch.setattr(catalog, "file_changed", lambda users, agent, rel_path, file_id="", source="":
                            self.calls.append(["file_changes", sorted(users), agent, rel_path,
                                               file_id, source]))

    def connect(self, sub, conn_id, platform="web", state="active", kind="dashboard"):
        queue = asyncio.Queue() if kind == "plain" else nm.NotifyQueue()
        live = None if kind == "plain" else nm.LiveQueue()
        # The audience as recorded decides, not the person's place: every agent.
        nm.register_user_connection(sub, conn_id, queue, live_queue=live, every_agent=True)
        if platform != "web":
            nm.set_connection_platform(sub, conn_id, platform)
        nm.set_connection_active(sub, conn_id, state == "active", away=state == "away")
        self.conns.append((sub, conn_id, queue, live))

    def connect_all(self, specs=EVERYONE):
        for spec in specs:
            self.connect(*spec)

    def drop(self, sub, conn_id):
        nm.unregister_user_connection(sub, conn_id)

    def disconnect_all(self):
        for sub, conn_id, _, _ in self.conns:
            nm.unregister_user_connection(sub, conn_id)
        self.conns.clear()

    def frames(self) -> dict:
        """What each connection's queues hold, in the order queued (a
        connection that holds nothing is left out)."""
        out = {}
        for _, conn_id, queue, live in self.conns:
            got = {"notify": _drain(queue), "live": _drain_live(live) if live is not None else []}
            got = {k: v for k, v in got.items() if v}
            if got:
                out[conn_id] = got
        return out

    def take(self, *, any_order: bool = False) -> dict:
        """The catalog's calls in their order (sorted when the recipients
        come in the store's order), and the pushes by recipient."""
        calls = sorted(self.calls, key=repr) if any_order else self.calls[:]
        out = {"catalog": calls, "pushes": sorted(self.pushes, key=lambda p: repr(p[:3]))}
        self.calls.clear()
        self.pushes.clear()
        return {k: v for k, v in out.items() if v}


def _set_username(sub: str, username: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET username = %s WHERE sub = %s", (username, sub))
        conn.commit()


@pytest.fixture
def world(temp_db, monkeypatch):
    for sub, username in USERNAMES.items():
        _set_username(sub, username)
    agent_store.create_agent("alpha", "Alpha")
    agent_store.create_agent("pool", "Pool", default_scope="agent", collaborative=False)
    for sub, agent, role in MEMBERS:
        db_users.add_user_agent(sub, agent, role, "user-admin")
    nm.reset_audience_cache()
    w = _World(monkeypatch)
    yield w
    w.disconnect_all()
    nm.reset_audience_cache()



def _case(world, name: str, call) -> dict:
    """One call (off the loop: the audience is read from the store), and
    what it left on every connection."""
    try:
        call()
        error = None
    except ValueError as e:
        error = str(e)
    return {"case": name, **({"raised": error} if error else {}), "frames": world.frames(), **world.take()}


# ---------------------------------------------------------------------------
# Who is told.
# ---------------------------------------------------------------------------

def test_who_each_scope_and_chat_owner_reaches(world):
    """The store's reads carry no order (no ORDER BY): their lists are
    recorded sorted; a list the module builds itself keeps its order."""
    resolve = {
        "user": nm.resolve_targets("user", "user-viewer"),
        "user, no target": nm.resolve_targets("user", None),
        "agent": sorted(nm.resolve_targets("agent", "alpha")),
        "agent, editor floor": sorted(nm.resolve_targets("agent", "alpha", "editor")),
        "agent, contributor floor": sorted(nm.resolve_targets("agent", "alpha", "contributor")),
        "agent, viewer floor": sorted(nm.resolve_targets("agent", "alpha", "viewer")),
        "agent, no target": nm.resolve_targets("agent", None),
        "global": sorted(nm.resolve_targets("global", None)),
        "admin": sorted(nm.resolve_targets("admin", None)),
        "a scope nobody knows": nm.resolve_targets("team", "alpha"),
    }
    status = {
        "a person's chat": nm.chat_status_targets("user-viewer", "alpha"),
        "no owner": nm.chat_status_targets("", "alpha"),
        "a Shared-only agent's chat": sorted(nm.chat_status_targets(shared_chat_owner("pool"), "pool")),
        "the agent's own chat, collaborative agent": sorted(
            nm.chat_status_targets(shared_chat_owner("alpha"), "alpha")),
        "a task run's chat, collaborative agent": sorted(
            nm.chat_status_targets(task_chat_owner("alpha"), "alpha")),
        "a task run's chat, Shared-only agent": sorted(
            nm.chat_status_targets(task_chat_owner("pool"), "pool")),
        "a synthetic owner with no agent": nm.chat_status_targets(shared_chat_owner("pool"), ""),
    }
    audience = {
        "alpha": sorted(nm.agent_audience("alpha")),
        "alpha, editor floor": sorted(nm.agent_audience("alpha", floor="editor")),
        "pool": sorted(nm.agent_audience("pool")),
        "no agent": nm.agent_audience(""),
    }
    check_golden("notification-manager/targets",
                 {"resolve_targets": resolve, "chat_status_targets": status, "agent_audience": audience})


# ---------------------------------------------------------------------------
# Notifications and the end-of-turn alert.
# ---------------------------------------------------------------------------

def test_a_notification_to_a_person(world):
    """Active connections toast, idle ones take the silent copy; a person
    with no active connection gets the native push and the silent copy; a
    person with no connection the push alone; no target, nothing."""
    world.connect_all(EVERYONE[:5])          # user-viewer2 has no connection
    task_store.create_chat("chat-n1", "user-manager", "alpha")
    mask = _Mask()
    cases = []

    async def drive():
        calls = (
            ("toasted on the active devices", dict(
                title="Report ready", body="The weekly report is in.", scope="user",
                target="user-manager", agent_slug="alpha", chat_id="chat-n1")),
            ("no active device: pushed, an idle copy", dict(
                title="Disk almost full", body="Free some space.", severity="warning",
                scope="user", target="user-viewer", agent_slug="alpha", href="/settings/storage")),
            ("no connection at all: pushed", dict(
                title="Your file changed", body="Recover the old copy.", scope="user",
                target="user-viewer2", source="file_conflict", agent_slug="alpha")),
            ("a task run's chat: pushed with its link", dict(
                title="Run done", body="It went well.", scope="user", target="user-viewer2",
                agent_slug="alpha", chat_id=session_kind.task_chat_id("run-n1"))),
            ("no target", dict(title="Nobody", body="No one is told.", scope="user")),
        )
        for name, kw in calls:
            deliveries = await nm.fire_notification(**kw)
            cases.append({"case": name, "returned": deliveries, "frames": world.frames(),
                          **world.take(any_order=True)})

    asyncio.run(drive())
    check_golden("notification-manager/notify-a-person", mask(cases))


def test_a_notification_to_an_agents_audience(world):
    """Every member and admin of the agent, or those at a role and above;
    the row opens the chat only for the editor tier."""
    world.connect_all(EVERYONE[:5])
    task_store.create_chat("chat-n2", "user-manager", "alpha")
    mask = _Mask()
    cases = []

    async def drive():
        for name, kw in (
            ("the whole audience", dict(title="Deploy done", body="v2 is live.", scope="agent",
                                        target="alpha", agent_slug="alpha", chat_id="chat-n2")),
            ("the editors and up", dict(title="Review the plan", body="It waits for you.",
                                        scope="agent", target="alpha", agent_slug="alpha",
                                        chat_id="chat-n2", audience="editor")),
            ("a Shared-only agent", dict(title="Shift report", body="All quiet.", scope="agent",
                                         target="pool", agent_slug="pool", source="task")),
        ):
            deliveries = await nm.fire_notification(**kw)
            cases.append({"case": name,
                          "returned": sorted(deliveries, key=lambda d: d["user_sub"]),
                          "frames": world.frames(), **world.take(any_order=True)})

    asyncio.run(drive())
    check_golden("notification-manager/notify-an-agent", mask(cases))


def _ephemeral_table(world, prefix: str, scenarios) -> list:
    """Each scenario on a chat of its own: a chat's origin is the
    manager's for the whole process, so no two scenarios share one."""
    notification_store.save_push_subscription("user-manager", "android", "fcm-token-manager")
    notification_store.save_push_subscription("user-manager", "web", "web-push-manager")
    mask = _Mask()
    out = []

    async def drive():
        for n, (name, conns, origin, kw) in enumerate(scenarios, 1):
            chat_id = kw.pop("chat_id", f"chat-{prefix}-{n}")
            if not session_kind.is_task_chat_id(chat_id):
                task_store.create_chat(chat_id, "user-manager", "alpha")
            for conn_id, platform, state in conns:
                world.connect("user-manager", conn_id, platform, state)
            gone = kw.pop("gone", False)
            if origin:
                nm.set_chat_turn_origin("user-manager", chat_id, origin)
                if gone:
                    world.drop("user-manager", origin)
            await nm.fire_ephemeral("user-manager", "Alpha finished", "Response ready", chat_id, **kw)
            out.append({"scenario": name, "frames": world.frames(), **world.take()})
            world.disconnect_all()

    asyncio.run(drive())
    return mask(out)


def test_the_end_of_turn_alert_follows_the_device_that_sent_the_turn(world):
    web, tab = ("m-web", "web", "active"), ("m-tab", "web", "active")
    rows = _ephemeral_table(world, "nmc-origin", (
        ("origin browser, active", [web, tab], "m-web", {}),
        ("origin browser, hidden", [("m-web", "web", "idle"), tab], "m-web", {}),
        ("origin browser away, nobody else active", [("m-web", "web", "away"), ("m-tab", "web", "idle")],
         "m-web", {}),
        ("origin browser away, another tab active", [("m-web", "web", "away"), tab], "m-web", {}),
        ("origin browser gone", [web, tab], "m-web", {"gone": True}),
        ("origin app in the foreground", [("m-app", "android", "active"), ("m-tab", "web", "idle")],
         "m-app", {}),
        ("origin app in the background", [("m-app", "android", "idle"), ("m-tab", "web", "idle")],
         "m-app", {}),
        ("a mid-turn prompt, origin browser", [web, tab], "m-web", {"mid_turn": True}),
    ))
    check_golden("notification-manager/ephemeral-origin", rows)


def test_the_end_of_turn_alert_without_an_origin(world):
    idle_web, idle_app = ("m-web", "web", "idle"), ("m-app", "android", "idle")
    rows = _ephemeral_table(world, "nmc-presence", (
        ("no origin, a tab active", [("m-web", "web", "active"), idle_app], None, {}),
        ("no origin, nobody active", [idle_web, idle_app], None, {}),
        ("no origin, no connection, a task run's chat", [], None,
         {"chat_id": session_kind.task_chat_id("run-nmc-presence")}),
        ("a terminal turn, a tab active", [("m-web", "web", "active"), ("m-tab", "web", "idle"),
                                           idle_app], None, {"interactive": True}),
        ("a terminal turn, nobody active", [idle_web, ("m-tab", "web", "away"), idle_app], None,
         {"interactive": True}),
        ("an attached CLI, a stale origin, nobody active", [idle_web, idle_app], "m-web",
         {"cli_attached": True}),
        ("an attached CLI, a tab active", [("m-web", "web", "active"), idle_app], None,
         {"cli_attached": True}),
    ))
    check_golden("notification-manager/ephemeral-presence", rows)


# ---------------------------------------------------------------------------
# The sidebar's chat frames.
# ---------------------------------------------------------------------------

def test_chat_status(world):
    world.connect_all()
    holder = {"sub": "user-manager", "name": "Manager User"}
    cases = [
        _case(world, "a person's chat streams",
              lambda: nm.broadcast_chat_status("user-manager", "chat-s1", "streaming", "alpha")),
        _case(world, "a person's chat is ready, no turn holds it",
              lambda: nm.broadcast_chat_status("user-manager", "chat-s1", "ready", "alpha", turn_over=True)),
        _case(world, "a Shared-only agent's chat, a turn held",
              lambda: nm.broadcast_chat_status(shared_chat_owner("pool"), "chat-s2", "streaming", "pool",
                                               turn_for=holder)),
        _case(world, "the agent's own chat, collaborative agent",
              lambda: nm.broadcast_chat_status(shared_chat_owner("alpha"), "chat-s3", "streaming", "alpha")),
        _case(world, "a task run's chat",
              lambda: nm.broadcast_chat_status(task_chat_owner("alpha"), "chat-s4", "ready", "alpha")),
        _case(world, "twice for one chat before a drain",
              lambda: [nm.broadcast_chat_status("user-manager", "chat-s5", s, "alpha")
                       for s in ("streaming", "ready")]),
        _case(world, "no chat id", lambda: nm.broadcast_chat_status("user-manager", "", "ready", "alpha")),
        _case(world, "a word that is no phase",
              lambda: nm.broadcast_chat_status("user-manager", "chat-s6", "idle", "alpha")),
    ]
    check_golden("notification-manager/chat-status", cases)


def test_chat_status_on_the_loop_with_a_cold_audience(world):
    """On the loop, an agent with no audience entry yet is answered with
    nobody while one job reads it; the next frame reaches the audience."""
    world.connect_all()
    nm.reset_audience_cache()
    cases = []

    async def drive():
        cases.append(_case(world, "the first frame", lambda: nm.broadcast_chat_status(
            shared_chat_owner("pool"), "chat-s7", "streaming", "pool")))
        for _ in range(500):
            if not background.running("audience"):
                break
            await asyncio.sleep(0.01)
        cases.append(_case(world, "once the audience is read", lambda: nm.broadcast_chat_status(
            shared_chat_owner("pool"), "chat-s7", "ready", "pool")))

    asyncio.run(drive())
    check_golden("notification-manager/chat-status-cold", cases)


def test_chat_title_read_and_goal(world):
    world.connect_all()
    cases = [
        _case(world, "a person's chat titled",
              lambda: nm.broadcast_chat_title("user-manager", "chat-t1", "Launch plan", "alpha")),
        _case(world, "a Shared-only agent's chat titled",
              lambda: nm.broadcast_chat_title(shared_chat_owner("pool"), "chat-t2", "Shift log", "pool")),
        _case(world, "a title with no agent",
              lambda: nm.broadcast_chat_title("user-viewer", "chat-t3", "Notes")),
        _case(world, "no chat id", lambda: nm.broadcast_chat_title("user-manager", "", "x", "alpha")),
        _case(world, "a person's chat read, twice",
              lambda: [nm.broadcast_chat_read("user-manager", "chat-r1", "alpha") for _ in range(2)]),
        _case(world, "a Shared-only agent's chat read",
              lambda: nm.broadcast_chat_read(shared_chat_owner("pool"), "chat-r2", "pool")),
        _case(world, "a read with no chat id", lambda: nm.broadcast_chat_read("user-manager", "", "alpha")),
        _case(world, "a goal set",
              lambda: nm.broadcast_goal_update("user-manager", "chat-g1",
                                               {"objective": "Ship v2", "status": "active"}, agent="alpha")),
        _case(world, "a goal cleared",
              lambda: nm.broadcast_goal_update("user-viewer", "chat-g1", None, agent="alpha")),
        _case(world, "a goal with no person", lambda: nm.broadcast_goal_update("", "chat-g1", None, agent="alpha")),
    ]
    check_golden("notification-manager/chat-title-read-goal", cases)


def test_a_chat_move_and_its_progress(world):
    """The chat's audience, the person who moved it, and a tab focused on
    the chat of a person the caller lets read it."""
    world.connect_all()
    nm.set_connection_focus("user-viewer", "viewer-web", {"surface": "chat", "chat_id": "chat-m1"})
    nm.set_connection_focus("user-viewer2", "viewer2-web", {"surface": "chat", "chat_id": "chat-m1"})
    moved = {"chat_id": "chat-m1", "agent": "alpha", "target": "machine-1", "ok": True}
    cases = [
        {"case": "the tabs that show the chat", "focused": sorted(nm.chat_focused_subs("chat-m1"))},
        _case(world, "progress, twice before a drain", lambda: [
            nm.broadcast_chat_move_progress("user-manager", "alpha", "user-admin",
                                            {"chat_id": "chat-m1", "step": step, "done": done},
                                            readers={"user-viewer"})
            for step, done in (("copying", 1), ("copying", 2))]),
        _case(world, "moved", lambda: nm.broadcast_chat_moved(
            "user-manager", "alpha", "user-admin", moved, readers=frozenset({"user-viewer"}))),
        _case(world, "a Shared-only agent's chat moved by nobody", lambda: nm.broadcast_chat_moved(
            shared_chat_owner("pool"), "pool", "", {**moved, "chat_id": "chat-m2", "agent": "pool"})),
        _case(world, "a move frame with no chat", lambda: nm.broadcast_chat_moved(
            "user-manager", "alpha", "user-admin", {"agent": "alpha"})),
    ]
    check_golden("notification-manager/chat-move", cases)


# ---------------------------------------------------------------------------
# file_updated windows.
# ---------------------------------------------------------------------------

def test_a_batch_of_file_updates(world):
    """One window per agent, flushed: the calls of a path merged (a disk
    write wins, the pin flags OR'd, the excluded writers intersected), the
    pins and the Collabora saves first, each person told only of a path
    they may see, on the live queue (the notify queue for a connection
    without one)."""
    world.connect_all()
    cases = []

    async def drive():
        for name, calls in (
            ("alpha's window", (
                ("alpha", "notes/plan.md", dict(exclude_user_sub="user-manager")),
                ("alpha", "docs/report.docx", dict(source="collabora", exclude_user_sub="user-manager")),
                ("alpha", "notes/plan.md", dict(source="collabora", exclude_user_sub="user-viewer")),
                ("alpha", "users/viewer/draft.md", {}),
                ("alpha", "config/CLAUDE.md", {}),
                ("alpha", "apps/board.html", dict(pin=True)),
                ("alpha", "apps/board.html", dict(exclude_user_sub="user-admin")),
                ("alpha", "", {}),
                ("", "orphan.txt", {}),
            )),
            ("pool's window", (
                ("pool", "shared/list.md", dict(source="collabora", exclude_user_sub="user-viewer2")),
                ("pool", "shared/list.md", dict(source="collabora", exclude_user_sub="user-viewer2")),
            )),
        ):
            for agent, rel_path, kw in calls:
                await nm.broadcast_file_updated(agent, rel_path, **kw)
            await nm.flush_file_updates()
            cases.append({"case": name, "frames": world.frames(), **world.take()})

    asyncio.run(drive())
    check_golden("notification-manager/file-updates", cases)


def test_a_file_update_batch_past_its_cap(world):
    """Past the per-flush cap each person gets the first frames and one
    agent-level frame; the catalog still hears of every path."""
    world.connect_all(EVERYONE[:4])
    paths = [f"logs/run-{n:02d}.txt" for n in range(66)]

    async def drive():
        for rel_path in paths:
            await nm.broadcast_file_updated("alpha", rel_path)
        await nm.broadcast_file_updated("alpha", "apps/board.html", pin=True)
        await nm.flush_file_updates()

    asyncio.run(drive())
    frames = world.frames()
    told = world.take()["catalog"]
    got = {
        conn_id: {kind: [f["rel_path"] or f for f in got[kind]] for kind in got}
        for conn_id, got in frames.items()
    }
    check_golden("notification-manager/file-updates-cap", {
        "frames": got,
        "catalog": {"paths": [c[3] for c in told], "told": sorted({tuple(c[1]) for c in told})},
    })

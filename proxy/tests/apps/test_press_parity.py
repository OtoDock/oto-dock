"""A press's reader and the press doors give the same answer.

``artifact_interactions.press_refusal`` is the reader the press's route asks,
and both press doors ask it too (``_press_refused``): the door at work in
``ws/dashboard_dispatch.py`` (``_on_app_action`` with a stream) and the door
at rest (``_handle_app_action``). Load-bearing: for every case the reader
refuses, each door refuses with the same status and sentence, and the other
way round, on stubbed rules and on real rows of every kind of chat for five
roles; a refusal by place or by rule lasts, the others pass, and the lasting
ones are asked first. What only a socket knows stays the doors' own and is
named here: the viewed chat, a chat being deleted, the session that serves
the person, the turn's queue, the pump's meeting and the rate window.
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

import pytest

from auth.providers import UserContext
from core.work_gate import DISK_FULL
from storage import database as task_store
from tests.fixtures.ws_dashboard_harness import make_test_agent
from ws import artifact_interactions as _ai

PRESSER = "user-admin"
LOCK = "This chat runs on Maria's computer. Open it there, or move it here first."
RULE = "Only its owner can continue this chat."
TURN = "Eddie's turn runs now. Wait for it to end, then try again."
ACTIONS = [{"id": "ask", "label": "Ask", "type": "send_prompt", "prompt": "Analyze {{month}} for me"}]
RUN_CHAT = "task-run-parity-run"
GONE_CHAT = "task-run-parity-gone"


@pytest.fixture(autouse=True)
def _fresh_windows():
    from ws import dashboard_chat_move
    _ai._rate.clear()
    dashboard_chat_move._lock_cache.clear()
    yield
    _ai._rate.clear()
    dashboard_chat_move._lock_cache.clear()


@pytest.fixture
def world(temp_db):
    slug = make_test_agent()
    canonical = task_store.canonical_actions_json(ACTIONS)
    row = task_store.upsert_app(slug, "", None, "brief", title="Brief", rel_path="workspace/apps/brief.html",
                                actions_json=canonical)
    assert task_store.approve_app_actions(row["id"], task_store.actions_sig(canonical), PRESSER)
    task_store.upsert_user("user-other", "other@test.com", "Other", "member")
    task_store.create_chat("chat-own", PRESSER, slug)
    task_store.create_chat("chat-theirs", "user-other", slug)
    # A run of the presser's own, on real rows, and a run's chat whose run is gone.
    from core.session import session_kind
    from tests.tasks._run_rows import set_status
    task_store.create_chat(RUN_CHAT, PRESSER, slug, "auto", source_type="task")
    task_store.create_run(session_kind.run_id_of_chat(RUN_CHAT), "dyn-parity", slug, "delegate", None, "go",
                          "delegate", "user", PRESSER)
    set_status(session_kind.run_id_of_chat(RUN_CHAT), status="completed", chat_id=RUN_CHAT)
    task_store.create_chat(GONE_CHAT, PRESSER, slug, "auto", source_type="task")
    return SimpleNamespace(slug=slug, app=row["id"])


def _conn_class():
    from ws.dashboard_chat_send import ChatSendMixin
    from ws.dashboard_chat_support import ChatSupportMixin
    from ws.dashboard_dispatch import ClientMessageDispatcher

    class _Conn(ClientMessageDispatcher, ChatSupportMixin, ChatSendMixin):
        """A dashboard connection's person and chat, its frames recorded; the
        drive gate is the real one."""

        def __init__(self, cid: str, slug: str, *, streaming: bool, sub: str = PRESSER):
            person = task_store.get_user(sub) or {}
            self.user_sub, self.user_role = sub, person.get("role") or "member"
            self.agent_roles = task_store.get_user_agent_roles(sub)
            self.user_agents = list(self.agent_roles)
            self.user = {"sub": sub, "username": sub, "role": self.user_role}
            self.chat_id, self.agent_name, self.session_id = cid, slug, "sess-parity"
            self.layer, self.streaming = None, streaming
            self.notify_connection_id = ""
            self.artifact_queue: list = []
            self.errors: list[str] = []
            self.frames: list[dict] = []

        def _viewer_context(self) -> UserContext:
            return UserContext(sub=self.user_sub, email="", name="", role=self.user_role,
                               agents=list(self.user_agents), agent_roles=dict(self.agent_roles))

        async def _serves_me(self, pump) -> bool:
            return True

        def _queue_interaction(self, pump, interaction, chat_id) -> bool:
            return True

        async def _send_error(self, text):
            self.errors.append(text)

        async def _send(self, frame):
            self.frames.append(frame)
    return _Conn


def _ack(conn) -> tuple[str, str]:
    acks = [f for f in conn.frames if f.get("type") == "app_action_ack"]
    assert len(acks) == 1, conn.frames
    return acks[0]["status"], acks[0].get("reason", "")


def _door_at_work(slug: str, app: str, cid: str, action: str, sub: str = PRESSER):
    from ws.dashboard_dispatch import StreamCtx
    conn = _conn_class()(cid, slug, streaming=True, sub=sub)
    # A turn that takes no steer: a press the doors let through waits for its
    # end (``test_press_steer.py`` holds the steer itself).
    pump = SimpleNamespace(chat_id=cid, _meeting_agent="", is_done=True, press_steers=0, artifact_queue=[],
                           artifact_leftover=[])
    msg = {"type": "app_action", "chat_id": cid, "app_id": app, "action_id": action, "args": {"month": "May"}}
    asyncio.run(conn._on_app_action(msg, stream=StreamCtx(pump, asyncio.Queue(), cid)))
    _ai._rate.clear()
    return conn


def _door_at_rest(slug: str, app: str, cid: str, action: str, sub: str = PRESSER):
    conn = _conn_class()(cid, slug, streaming=True, sub=sub)
    msg = {"type": "app_action", "chat_id": cid, "app_id": app, "action_id": action, "args": {"month": "May"}}
    asyncio.run(conn._on_app_action(msg))
    _ai._rate.clear()
    return conn


def _at_work(w, cid: str, action: str) -> tuple[str, str]:
    return _ack(_door_at_work(w.slug, w.app, cid, action))


def _at_rest(w, cid: str, action: str) -> tuple[str, str]:
    return _ack(_door_at_rest(w.slug, w.app, cid, action))


def _read(slug: str, app: str, cid: str, action: str, sub: str = PRESSER):
    viewer = _conn_class()(cid, slug, streaming=False, sub=sub)._viewer_context()
    chat = task_store.get_chat(cid) or {"id": cid, "agent": slug}
    return asyncio.run(_ai.press_refusal(viewer, chat, app, action, {"month": "May"}))


def _reader(w, cid: str, action: str):
    return _read(w.slug, w.app, cid, action)


def _meeting(monkeypatch):
    monkeypatch.setattr(task_store, "get_active_meeting_for_chat", lambda chat_id: {"id": "m-1"})


def _updating(monkeypatch):
    from core import drain
    monkeypatch.setattr(drain, "holding", lambda: True)


def _disk_full(monkeypatch):
    from storage.files import disk_floor
    monkeypatch.setattr(disk_floor, "full", lambda now=None: True)


def _placed_elsewhere(monkeypatch):
    from services.remote import chat_move
    monkeypatch.setattr(chat_move, "lock_sentence", lambda chat, sub: LOCK)


def _rule(monkeypatch):
    from core.session import visibility
    monkeypatch.setattr(visibility, "drive_refusal", lambda *a, **k: RULE)


def _turn(monkeypatch):
    from core.session import turn_holder
    monkeypatch.setattr(turn_holder, "drive_refusal", lambda h, sub: TURN)


# (case, the chat, the action, what sets it up, the answer, whether it lasts)
CASES = [
    ("it goes", "chat-own", "ask", None, None, None),
    ("the press itself", "chat-own", "nope", None, ("denied", "unknown action"), False),
    ("a meeting", "chat-own", "ask", _meeting, ("unavailable", "meeting in progress"), False),
    ("an update", "chat-own", "ask", _updating, ("unavailable", "updating"), False),
    ("a full disk", "chat-own", "ask", _disk_full, ("unavailable", DISK_FULL), False),
    ("the chat's place", "chat-own", "ask", _placed_elsewhere, ("denied", LOCK), True),
    ("the drive rule", "chat-theirs", "ask", _rule, ("denied", RULE), True),
    ("another person's turn", "chat-own", "ask", _turn, ("unavailable", TURN), False),
    ("a run's chat is never placed", RUN_CHAT, "ask", _placed_elsewhere, None, None),
    ("a run's chat whose run is gone", GONE_CHAT, "ask", None, ("denied", _ai.TASK_RUN_GONE), True),
]


@pytest.mark.parametrize("case, cid, action, arrange, answer, lasts", CASES, ids=[c[0] for c in CASES])
def test_the_reader_and_both_doors_answer_alike(world, monkeypatch, case, cid, action, arrange, answer, lasts):
    if arrange is not None:
        arrange(monkeypatch)
    interaction, refused = _reader(world, cid, action)
    if answer is None:
        assert refused is None and interaction["action_id"] == "ask", refused
        assert _at_work(world, cid, action) == ("queued", "")
        assert _at_rest(world, cid, action) == ("queued", "")
        return
    assert interaction is None and refused is not None
    assert (refused.status, refused.reason) == answer
    assert refused.lasts is lasts
    assert _at_work(world, cid, action) == answer
    assert _at_rest(world, cid, action) == answer


def test_the_reader_never_takes_a_slot_of_the_press_window(world):
    for _ in range(3):
        assert _reader(world, "chat-own", "ask")[1] is None
    assert _ai.check_app_press("chat-own", PRESSER, world.app)


def test_two_refusals_at_once_each_door_answers_the_one_that_lasts(world, monkeypatch):
    """A meeting and a rule that refuses at once: the reader and both doors
    answer the rule, which lasts, and never the meeting, which passes."""
    _meeting(monkeypatch)
    _rule(monkeypatch)
    _interaction, refused = _reader(world, "chat-theirs", "ask")
    assert (refused.status, refused.reason, refused.lasts) == ("denied", RULE, True)
    assert _at_work(world, "chat-theirs", "ask") == ("denied", RULE)
    assert _at_rest(world, "chat-theirs", "ask") == ("denied", RULE)


def test_a_lasting_refusal_is_also_sent_as_an_error_and_a_passing_one_is_not(world, monkeypatch):
    _rule(monkeypatch)
    for door in (_door_at_work, _door_at_rest):
        conn = door(world.slug, world.app, "chat-theirs", "ask")
        assert _ack(conn) == ("denied", RULE) and conn.errors == [RULE]
    monkeypatch.undo()
    _meeting(monkeypatch)
    for door in (_door_at_work, _door_at_rest):
        conn = door(world.slug, world.app, "chat-own", "ask")
        assert _ack(conn) == ("unavailable", "meeting in progress") and conn.errors == []


def test_a_chat_being_deleted_takes_no_press_at_either_door(world, monkeypatch):
    """A door's own check, before the reader: the reader, which a route asks
    of a chat it read, still passes."""
    from core.events import input_queue
    monkeypatch.setattr(input_queue, "deleting", lambda chat_id: chat_id == "chat-own")
    assert _reader(world, "chat-own", "ask")[1] is None
    assert _at_work(world, "chat-own", "ask") == ("denied", _ai.CHAT_DELETED)
    assert _at_rest(world, "chat-own", "ask") == ("denied", _ai.CHAT_DELETED)


def test_the_pump_s_own_meeting_holds_the_door_at_work(world):
    """A socket-only fact: the running turn is a meeting's, which the store
    may not hold yet. The reader passes, the door at work waits."""
    from ws.dashboard_dispatch import StreamCtx
    conn = _conn_class()("chat-own", world.slug, streaming=True)
    pump = SimpleNamespace(chat_id="chat-own", _meeting_agent="moderator")
    msg = {"type": "app_action", "chat_id": "chat-own", "app_id": world.app, "action_id": "ask",
           "args": {"month": "May"}}
    asyncio.run(conn._on_app_action(msg, stream=StreamCtx(pump, asyncio.Queue(), "chat-own")))
    assert _reader(world, "chat-own", "ask")[1] is None
    assert _ack(conn) == ("unavailable", "meeting in progress")


# -- real rows: every kind of chat, five roles --------------------------------

ROLES = {
    "admin": PRESSER,
    "manager": "parity-manager",
    "editor": "parity-editor",
    "contributor": "parity-contributor",
    "viewer": "parity-viewer",
}


@pytest.fixture
def rows(temp_db):
    """Eleven kinds of chat on real rows, on a collaborative agent and a
    Shared-only one, each with the same approved app, and a person of each
    role on both. A kind of the presser's own has one chat per person."""
    from core.session import session_kind, visibility
    from services.scheduler import task_kinds
    from storage.identity import db_users
    from tests.tasks._run_rows import set_status

    slug = make_test_agent()
    shared = make_test_agent(default_scope="agent", collaborative=False)
    canonical = task_store.canonical_actions_json(ACTIONS)
    apps = {}
    for agent in (slug, shared):
        row = task_store.upsert_app(agent, "", None, "brief", title="Brief",
                                    rel_path="workspace/apps/brief.html", actions_json=canonical)
        assert task_store.approve_app_actions(row["id"], task_store.actions_sig(canonical), PRESSER)
        apps[agent] = row["id"]
    task_store.upsert_user("user-other", "other@test.com", "Other", "member")
    for role, sub in ROLES.items():
        if role != "admin":
            task_store.upsert_user(sub, f"{sub}@test.com", sub, "member")
            for agent in (slug, shared):
                db_users.add_user_agent(sub, agent, role, PRESSER)

    def run_chat(cid: str, owner: str, scope: str, created_by: str, *, task_type: str = "delegate",
                 gone: bool = False) -> None:
        task_store.create_chat(cid, owner, slug, "auto", source_type="task")
        if gone:
            return
        rid = session_kind.run_id_of_chat(cid)
        task_store.create_run(rid, "dyn-parity", slug, "delegate", None, "go", task_type, scope, created_by)
        set_status(rid, status="completed", chat_id=cid)

    task_store.create_chat("rows-theirs", "user-other", slug)
    task_store.create_chat("rows-shared-only", visibility.shared_chat_owner(shared), shared)
    task_store.create_chat("rows-phone", visibility.PHONE_CHAT_OWNER, slug)
    run_chat("task-run-rows-their-run", "user-other", "user", "user-other")
    run_chat("task-run-rows-agent-run", visibility.task_chat_owner(slug), "agent", "user-other")
    run_chat("task-run-rows-agent-gone", visibility.task_chat_owner(slug), "agent", "user-other", gone=True)
    run_chat("task-run-rows-wrapup", visibility.task_chat_owner(slug), "agent", "user-other",
             task_type=task_kinds.RUN_WRAPUP)
    for sub in ROLES.values():
        task_store.create_chat(f"rows-own-{sub}", sub, slug)
        task_store.create_chat(f"rows-delegated-{sub}", sub, slug, origin="delegated")
        run_chat(f"task-run-rows-own-run-{sub}", sub, "user", sub)
        run_chat(f"task-run-rows-own-gone-{sub}", sub, "user", sub, gone=True)
    return SimpleNamespace(slug=slug, shared=shared, apps=apps)


# (kind, the chat for a person, whether it is on the Shared-only agent)
KINDS = [
    ("the person's own chat", lambda sub: f"rows-own-{sub}", False),
    ("another person's own chat", lambda sub: "rows-theirs", False),
    ("a worker the person delegated", lambda sub: f"rows-delegated-{sub}", False),
    ("the shared chat of a Shared-only agent", lambda sub: "rows-shared-only", True),
    ("a phone call's chat", lambda sub: "rows-phone", False),
    ("the person's own run", lambda sub: f"task-run-rows-own-run-{sub}", False),
    ("another person's run", lambda sub: "task-run-rows-their-run", False),
    ("a run of the agent", lambda sub: "task-run-rows-agent-run", False),
    ("the person's own run whose row is gone", lambda sub: f"task-run-rows-own-gone-{sub}", False),
    ("a run of the agent whose row is gone", lambda sub: "task-run-rows-agent-gone", False),
    ("a wrap-up's run", lambda sub: "task-run-rows-wrapup", False),
]


@pytest.mark.parametrize("kind, chat_of, on_shared", KINDS, ids=[k[0] for k in KINDS])
def test_both_doors_answer_as_the_reader_on_real_rows(rows, kind, chat_of, on_shared):
    answers = {}
    for role, sub in ROLES.items():
        agent = rows.shared if on_shared else rows.slug
        app, cid = rows.apps[agent], chat_of(sub)
        interaction, refused = _read(agent, app, cid, "ask", sub)
        read = ("queued", "") if refused is None else (refused.status, refused.reason)
        assert (interaction is None) is (refused is not None)
        assert _ack(_door_at_work(agent, app, cid, "ask", sub)) == read, (role, "at work")
        assert _ack(_door_at_rest(agent, app, cid, "ask", sub)) == read, (role, "at rest")
        answers[role] = read
    # The rows are what they say: a person's own chat takes every role's
    # press, a call's chat and a gone run take none.
    if kind == "the person's own chat":
        assert set(answers.values()) == {("queued", "")}
    if kind in ("a phone call's chat", "the person's own run whose row is gone",
                "a run of the agent whose row is gone", "a wrap-up's run"):
        assert all(a[0] == "denied" for a in answers.values()), answers
    if kind == "the person's own run whose row is gone":
        assert set(answers.values()) == {("denied", _ai.TASK_RUN_GONE)}
    if kind == "the shared chat of a Shared-only agent":
        assert answers["editor"] == ("queued", "") and answers["contributor"][0] == "denied"


def test_the_doors_read_the_person_s_role_now_and_not_the_socket_s(rows, monkeypatch):
    """A role lowered after the socket read it: the door answers the role
    the store holds now, as the drive gate always read it."""
    sub, agent = ROLES["editor"], rows.shared
    app, cid = rows.apps[agent], "rows-shared-only"
    cls = _conn_class()
    snapshot = task_store.get_user_agent_roles(sub)
    task_store.set_user_agent_role(sub, agent, "viewer")
    assert task_store.get_user_agent_roles(sub)[agent] == "viewer"
    real_init = cls.__init__

    def stale_init(self, *a, **k):
        real_init(self, *a, **k)
        self.agent_roles = dict(snapshot)

    monkeypatch.setattr(cls, "__init__", stale_init)
    monkeypatch.setattr(sys.modules[__name__], "_conn_class", lambda: cls)
    for door in (_door_at_work, _door_at_rest):
        status, _reason = _ack(door(agent, app, cid, "ask", sub))
        assert status == "denied"

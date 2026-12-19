"""Characterization of the session hub's per-session state
(``core/session/session_state.py``): the liveness marks and their windows, the
waits on a person's answer, the pump callbacks and the badges of background
work, the sub-agent registry and the security context kept in the security
index, each answer compared with a golden file.

A module split moves these bodies into modules of their own and the old path
keeps re-exporting what its callers read, so every answer here stays the same.
The suite drives the module's functions, patches no name of the module nor
one it imports into itself, and puts its state back through the module's own
resets; the clock is never touched, so a window is read as open (far wider
than the run) or as already past. A later change of an answer
records its golden again, with its reason in the commit.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from auth.path_policy import SecurityContext
from core import placement
from core.events import bg_command_state, input_queue
from core.placement import PlacementCapabilities
from core.session import session_state as ss
from tests.fixtures.characterization.golden_master import check_golden

LARGE_TTL = 3600.0
PAST_TTL = -1.0
FLOOR = 1_700_000_000
SID = "char-sess"
CHAT = "char-chat"
STAMPED = "00000000-0000-4000-8000-0000000000aa"


class _Viewer:
    """A dashboard socket as the hub's broadcast finds it: its notify queue."""

    def __init__(self) -> None:
        self.notify_queue: asyncio.Queue = asyncio.Queue()

    def frames(self) -> list:
        out = []
        while not self.notify_queue.empty():
            out.append(self.notify_queue.get_nowait())
        return out


class _Pump:
    """The three pump callbacks startup registers, recorded; ``live`` is what
    the push and the inject answer (a turn running on the chat or not)."""

    def __init__(self, live: bool = True) -> None:
        self.live = live
        self.calls: list = []

    def push(self, chat_id, event):
        self.calls.append(["push", chat_id, event])
        return self.live

    def queue(self, chat_id, text, system):
        self.calls.append(["queue", chat_id, text, system])
        return self.live

    def inject(self, chat_id, event):
        self.calls.append(["inject", chat_id, event])
        return self.live

    def install(self) -> None:
        ss.set_pump_callbacks(self.push, self.queue, self.inject)

    def taken(self) -> list:
        calls, self.calls = self.calls, []
        return calls


@pytest.fixture
def hub(monkeypatch):
    """One viewer socket, the liveness tables empty, and every id this suite
    uses forgotten before and after through the module's own resets."""
    viewer = _Viewer()
    monkeypatch.setitem(input_queue._connections_by_user, "char-viewer", {viewer})
    ids = (SID, "char-sess-2", "sec-local", STAMPED, "sec-phone", "char-perm", "char-perm-2")

    def _forget() -> None:
        ss.set_pump_callbacks(None, None, None)
        ss.reset_liveness_for_tests()
        for sid in ids:
            ss.cleanup_session_permission_state(sid)
        viewer.frames()

    _forget()
    yield viewer
    _forget()


def _live(sid) -> dict:
    return {
        "starting": ss.is_starting(sid),
        "held": ss.session_is_held(sid),
        "live": ss.session_is_live(sid),
        "refusal": ss.session_token_refusal({"sid": sid}),
    }


# ---------------------------------------------------------------------------
# Liveness
# ---------------------------------------------------------------------------

def test_liveness_marks_and_their_windows(hub):
    steps: list = []

    def step(name, sid, *calls):
        for fn, *args in calls:
            fn(*args)
        steps.append({"step": name, "sid": sid, **_live(sid)})

    step("an id nothing marks", "live-unknown")
    step("the empty id, marked every way", "",
         (ss.mark_starting, "", LARGE_TTL), (ss.mark_closing, ""), (ss.mark_headless_live, ""))
    step("starting, a large ttl", "live-a", (ss.mark_starting, "live-a", LARGE_TTL))
    step("its start cleared", "live-a", (ss.clear_starting, "live-a"))
    step("starting, a ttl below zero", "live-b", (ss.mark_starting, "live-b", PAST_TTL))
    step("marked again with a large ttl", "live-b", (ss.mark_starting, "live-b", LARGE_TTL))
    step("marked again below zero: the later mark wins", "live-b", (ss.mark_starting, "live-b", PAST_TTL))
    step("closing, the default window", "live-c", (ss.mark_closing, "live-c"))
    step("closing, a ttl below zero", "live-d", (ss.mark_closing, "live-d", PAST_TTL))
    step("closing, a large ttl", "live-e", (ss.mark_closing, "live-e", LARGE_TTL))
    step("closing after a past start", "live-f",
         (ss.mark_starting, "live-f", PAST_TTL), (ss.mark_closing, "live-f", LARGE_TTL))
    step("held by the headless pool", "live-g", (ss.mark_headless_live, "live-g"))
    step("held, with a start already past", "live-g", (ss.mark_starting, "live-g", PAST_TTL))
    step("the headless entry cleared", "live-g", (ss.clear_headless_live, "live-g"))
    steps.append({"step": "a token whose sid is no string",
                  "refusal": [ss.session_token_refusal({"sid": 5}), ss.session_token_refusal({})]})
    check_golden("session-state/liveness", {
        "windows": {name: getattr(ss, name) for name in (
            "CLOSING_WINDOW_S", "READOPT_MARK_TTL_S")},
        "steps": steps,
    })


def test_liveness_reset_forgets_every_mark(hub):
    ss.mark_starting("reset-a", LARGE_TTL)
    ss.mark_closing("reset-b", LARGE_TTL)
    ss.mark_headless_live("reset-c")
    before = {sid: _live(sid) for sid in ("reset-a", "reset-b", "reset-c")}
    ss.reset_liveness_for_tests()
    after = {sid: _live(sid) for sid in ("reset-a", "reset-b", "reset-c")}
    check_golden("session-state/liveness-reset", {"before": before, "after": after})


# ---------------------------------------------------------------------------
# The waits on a person's answer
# ---------------------------------------------------------------------------

def _wait_state(sid, *rids) -> dict:
    return {
        "has_pending_prompt": ss.has_pending_prompt(sid),
        "waits": {rid: ss.prompt_waits(rid) for rid in rids},
        "answered": {rid: ss.prompt_answered(rid) for rid in rids},
        "session_of": {rid: ss.get_permission_request_session(rid) for rid in rids},
    }


@pytest.mark.asyncio
async def test_permission_waits_answered_and_released(hub):
    sid = "char-perm"
    steps: list = []
    steps.append({"step": "nothing open", **_wait_state(sid, "rq-1", "rq-2", "rq-3")})
    ss.open_permission_wait("rq-1", sid)
    ss.open_permission_wait("rq-2", sid)
    ss.open_permission_wait("rq-3")
    steps.append({"step": "three opened, two on the session", **_wait_state(sid, "rq-1", "rq-2", "rq-3")})
    steps.append({"step": "rq-1 answered yes, then again no",
                  "answers": [ss.resolve_permission("rq-1", True), ss.resolve_permission("rq-1", False)],
                  **_wait_state(sid, "rq-1", "rq-2")})
    steps.append({"step": "rq-1's waiter comes: it adopts the answer",
                  "approved": await ss.wait_for_permission("rq-1", sid, timeout=1.0),
                  **_wait_state(sid, "rq-1", "rq-2")})
    ss.watch_prompt("rq-2")
    steps.append({"step": "the session's waits released",
                  "released": ss.resolve_session_permissions(sid),
                  "released_again": ss.resolve_session_permissions(sid),
                  **_wait_state(sid, "rq-2")})
    steps.append({"step": "rq-2's waiter comes",
                  "approved": await ss.wait_for_permission("rq-2", sid, timeout=1.0),
                  "took_no_answer": [ss.took_no_answer("rq-2"), ss.took_no_answer("rq-2")],
                  **_wait_state(sid, "rq-2")})
    steps.append({"step": "rq-3, on no session, answered no",
                  "answer": ss.resolve_permission("rq-3", False),
                  "approved": await ss.wait_for_permission("rq-3", timeout=1.0),
                  **_wait_state(sid, "rq-3")})
    steps.append({"step": "an unknown request",
                  "answer": ss.resolve_permission("rq-unknown", True),
                  **_wait_state(sid, "rq-unknown")})
    queue = ss.get_permission_queue(sid)
    steps.append({"step": "the session's permission queue",
                  "same_queue": ss.get_permission_queue(sid) is queue, "size": queue.qsize()})
    check_golden("session-state/permission-waits", steps)


@pytest.mark.asyncio
async def test_permission_wait_that_runs_out(hub):
    sid = "char-perm-2"
    ss.watch_prompt("rq-late")
    unwatched = await ss.wait_for_permission("rq-quiet", sid, timeout=0.01)
    approved = await ss.wait_for_permission("rq-late", sid, timeout=0.01)
    check_golden("session-state/permission-timeout", {
        "approved": approved,
        "unwatched_approved": unwatched,
        "took_no_answer": [ss.took_no_answer("rq-late"), ss.took_no_answer("rq-quiet")],
        "late_answer": ss.resolve_permission("rq-late", True),
        **_wait_state(sid, "rq-late", "rq-quiet"),
    })


# ---------------------------------------------------------------------------
# The pump callbacks and the background badges
# ---------------------------------------------------------------------------

def test_pump_callbacks_answer_through_the_registered_ones(hub):
    unset = [ss.push_pump_event(CHAT, {"type": "x"}), ss.queue_pump_prompt(CHAT, "hello"),
             ss.inject_pump_event(CHAT, {"type": "y"})]
    answers: dict = {"unset": unset}
    for live in (True, False):
        pump = _Pump(live)
        pump.install()
        answers[f"pump answers {live}"] = {
            "answers": [ss.push_pump_event(CHAT, {"type": "x"}),
                        ss.queue_pump_prompt(CHAT, "hello"),
                        ss.queue_pump_prompt(CHAT, "note", system=True),
                        ss.inject_pump_event(CHAT, {"type": "y"})],
            "calls": pump.taken(),
        }
    ss.set_pump_callbacks(_Pump().push, _Pump().queue)
    answers["no inject callback"] = ss.inject_pump_event(CHAT, {"type": "y"})
    check_golden("session-state/pump-callbacks", answers)


class _Translator:
    """A layer's translator: the sub-agents it was told ended."""

    def __init__(self) -> None:
        self.ended: list = []

    def subagent_end_event(self, task_id) -> None:
        self.ended.append(task_id)


def _live_state(sid: str) -> dict:
    return {
        "session_id": sid,
        "active_agents": [{"tool_use_id": "tu-a1", "active": True}, {"tool_use_id": "tu-a2", "active": True},
                          {"tool_use_id": "cx-1", "active": True}],
        "active_delegates": [
            {"task_id": "dt-1", "task_name": "first", "active": True, "status": "running"},
            {"task_id": "", "task_name": "second", "active": True, "status": "running"},
            {"task_id": "dt-3", "task_name": "second", "active": True, "status": "running"},
        ],
        "active_commands": [{"tool_use_id": "tu-c1", "active": True}, {"tool_use_id": "tu-c2", "active": True}],
    }


def _bars(chat_id) -> dict | None:
    live = ss._chat_streaming_state.get(chat_id)
    if live is None:
        return None
    return {k: live[k] for k in ("active_agents", "active_delegates", "active_commands")}


def test_background_badges_marked_on_the_live_state(hub):
    ss._chat_streaming_state[CHAT] = _live_state(SID)
    steps: list = []

    def step(name, fn, *args, **kw):
        fn(*args, **kw)
        steps.append({"step": name, "bars": _bars(CHAT)})

    step("a delegate by task id, failed", ss.mark_delegate_completed, CHAT, "first", "dt-1", status="failed")
    step("a delegate by name (the first of that name)", ss.mark_delegate_completed, CHAT, "second")
    step("a delegate of an unknown id", ss.mark_delegate_completed, CHAT, "second", "dt-x")
    step("one sub-agent by its tool use", ss.mark_subagent_done, CHAT, "tu-a2")
    step("a sub-agent with no tool use", ss.mark_subagent_done, CHAT, "")
    step("one command by its tool use", ss.mark_command_done, CHAT, "tu-c1")
    step("every agent settled", ss.mark_bg_agents_completed, CHAT)
    step("a chat with no live state", ss.mark_bg_agents_completed, "char-chat-none")
    check_golden("session-state/badges-marked", steps)


@pytest.mark.parametrize(("spawned_by", "badge"), [("tu-a2", "tu-a2"), ("", "cx-9")])
def test_a_sub_agents_badge_goes_by_the_tool_use_that_spawned_it(hub, spawned_by, badge):
    ss._chat_streaming_state[CHAT] = _live_state(SID)
    reg = ss.get_subagent_registry(SID)
    reg.chat_id = CHAT
    reg.register_spawn("cx-9", spawned_by, label="reader", background=True)
    translator = _Translator()
    hub.frames()
    assert ss.resolve_bg_subagent(SID, "cx-9", translator) is True
    agents = {a["tool_use_id"]: a["active"] for a in ss._chat_streaming_state[CHAT]["active_agents"]}
    assert agents["tu-a2"] is (badge != "tu-a2") and translator.ended == ["cx-9"]
    assert badge in str(hub.frames())
    ss.clear_session_liveness(SID, reason="char")


def test_background_completions_reach_the_pump_or_the_viewers(hub):
    out: dict = {}
    for live in (True, False):
        pump = _Pump(live)
        pump.install()
        ss._chat_streaming_state[CHAT] = _live_state(SID)
        reg = ss.get_subagent_registry(SID)
        reg.chat_id = CHAT
        # A Codex sub-agent: its thread id is its task id and its tool use.
        reg.register_spawn("cx-1", "cx-1", label="reader", background=True)
        commands = bg_command_state.get_bg_command_registry(SID)
        commands.chat_id = CHAT
        commands.register_spawn("sh-1", "tu-c1", label="sh-1 sleep 30")
        translator = _Translator()
        answers = [
            ["resolve_bg_subagent", ss.resolve_bg_subagent(SID, "cx-1", translator)],
            ["resolve_bg_subagent again", ss.resolve_bg_subagent(SID, "cx-1", translator)],
            ["resolve_bg_subagent unknown", ss.resolve_bg_subagent(SID, "ag-x")],
            ["resolve_bg_command", ss.resolve_bg_command(SID, "sh-1", "killed")],
            ["resolve_bg_command again", ss.resolve_bg_command(SID, "sh-1")],
        ]
        ss.clear_bg_command(CHAT, "tu-c2", "failed")
        out[f"pump answers {live}"] = {
            "answers": answers,
            "translator_ended": translator.ended,
            "pump": pump.taken(),
            "viewer": hub.frames(),
            "bars": _bars(CHAT),
            "unsurfaced": sorted(commands.unsurfaced),
        }
        ss.clear_session_liveness(SID, reason="char")
        hub.frames()
    check_golden("session-state/badges-resolved", out)


def test_background_snapshot_reconciled(hub):
    pump = _Pump(True)
    pump.install()
    reg = ss.get_subagent_registry(SID)
    reg.chat_id = CHAT
    for task_id, tuid in (("ag-1", "tu-a1"), ("ag-2", "tu-a2"), ("ag-3", "")):
        reg.register_spawn(task_id, tuid)
    reg.register_spawn("ag-done", "tu-d")
    reg.mark_done("ag-done")
    commands = bg_command_state.get_bg_command_registry(SID)
    commands.chat_id = CHAT
    commands.register_spawn("sh-1", "tu-c1")
    commands.register_spawn("sh-2", "tu-c2")
    frames = [
        ("not a system frame", {"type": "assistant", "subtype": "background_tasks_changed"}),
        ("another system frame", {"type": "system", "subtype": "task_started"}),
        ("a snapshot", {"type": "system", "subtype": "background_tasks_changed", "tasks": [
            {"task_id": "ag-1"}, {"task_id": "sh-2"}, {"task_id": "sh-own", "parent_task_id": "ag-1"},
            {"task_id": "ag-done"}, "not a row"]}),
        ("an empty snapshot", {"type": "system", "subtype": "background_tasks_changed", "tasks": None}),
    ]
    steps = []
    for name, frame in frames:
        steps.append({
            "step": name,
            "is_snapshot": ss.reconcile_background_snapshot(SID, frame),
            "pump": pump.taken(),
            "agents": {"pending": sorted(reg.spawned - reg.completed), "owned_alive": sorted(reg.owned_alive)},
            "commands": {"pending": sorted(commands.spawned - commands.completed),
                         "unsurfaced": sorted(commands.unsurfaced)},
        })
    steps.append({"step": "a session with no registries",
                  "is_snapshot": ss.reconcile_background_snapshot("char-sess-2", frames[2][1]),
                  "pump": pump.taken()})
    check_golden("session-state/badges-snapshot", steps)


def test_session_liveness_cleared_for_a_dead_session(hub):
    ss._chat_streaming_state[CHAT] = _live_state(SID)
    ss._chat_streaming_state["char-chat-other"] = _live_state("char-sess-2")
    reg = ss.get_subagent_registry(SID)
    reg.chat_id = "char-chat-reg"
    bg_command_state.get_bg_command_registry(SID).chat_id = "char-chat-cmd"
    ss.clear_session_liveness(SID, reason="session_closed")
    first = {
        # One frame per chat, in the order of a set: kept by chat.
        "viewer": sorted(hub.frames(), key=lambda frame: frame["chat_id"]),
        "live_chats": sorted(c for c in ss._chat_streaming_state if c.startswith("char-")),
        "registry": ss.peek_subagent_registry(SID) is not None,
        "commands": bg_command_state.peek_bg_command_registry(SID) is not None,
    }
    ss.clear_session_liveness(SID, reason="again")
    second = {"viewer": hub.frames()}
    ss.clear_session_liveness("char-sess-2")
    third = {"viewer": hub.frames(), "live_chats": sorted(c for c in ss._chat_streaming_state if c.startswith("char-"))}
    ss.broadcast_chat_frame(CHAT, {"type": "delegate_result", "task_id": "dt-1"})
    ss.broadcast_chat_frame("", {"type": "ignored"})
    ss.broadcast_chat_frame(CHAT, {"type": "skipped"}, skip=hub.notify_queue)
    check_golden("session-state/liveness-clear", {
        "first": first, "again": second, "other session": third, "broadcast": hub.frames()})


# ---------------------------------------------------------------------------
# The sub-agent registry
# ---------------------------------------------------------------------------

async def _all_done(reg) -> bool:
    try:
        await asyncio.wait_for(reg.wait_all_done(), 0.01)
    except asyncio.TimeoutError:
        return False
    return True


async def _registry(reg) -> dict:
    return {
        "spawned": sorted(reg.spawned), "completed": sorted(reg.completed), "reviewed": sorted(reg.reviewed),
        "pending_stops": sorted(reg.pending_stops), "background": sorted(reg.background),
        "owed": sorted(reg.owed), "has_pending": reg.has_pending, "pending_count": reg.pending_count,
        "task_to_tuid": dict(sorted(reg.task_to_tuid.items())), "labels": dict(sorted(reg.labels.items())),
        "descriptions": dict(sorted(reg.descriptions.items())), "seen": sorted(reg.last_seen),
        "chat_id": reg.chat_id, "all_done": await _all_done(reg),
    }


@pytest.mark.asyncio
async def test_subagent_registry_answers(hub):
    steps: list = []
    steps.append({"step": "peeked before any", "peek": ss.peek_subagent_registry(SID) is not None})
    reg = ss.get_subagent_registry(SID)
    steps.append({"step": "made", "same": ss.get_subagent_registry(SID) is reg,
                  "peek": ss.peek_subagent_registry(SID) is reg, **await _registry(reg)})

    async def step(name, answer):
        steps.append({"step": name, "answer": answer, **await _registry(reg)})

    reg.chat_id = CHAT
    await step("no task id", reg.register_spawn("", "tu-0"))
    await step("a background spawn", reg.register_spawn("ag-1", "tu-1", label='"one" [ag-1]',
                                                         description="one", background=True))
    await step("a spawn with a label alone", reg.register_spawn("ag-2", "tu-2", label="two"))
    await step("a bare spawn", reg.register_spawn("ag-3", ""))
    await step("an unknown end, not buffered", reg.mark_done("ag-x"))
    await step("an unknown end, buffered", reg.mark_done("ag-4", buffer=True))
    await step("its spawn lands after", reg.register_spawn("ag-4", "tu-4"))
    await step("ag-1 done", reg.mark_done("ag-1"))
    await step("ag-1 done again", reg.mark_done("ag-1"))
    await step("reviewed: one done, one running", reg.mark_reviewed(["ag-1", "ag-2"]))
    await step("ag-2 alive", reg.note_alive("ag-2"))
    steps.append({"step": "lookups",
                  "task_for_tuid": [reg.task_for_tuid("tu-2"), reg.task_for_tuid("tu-x"), reg.task_for_tuid("")],
                  "tuid_for": [reg.tuid_for("ag-1"), reg.tuid_for("ag-3")],
                  "label_for": [reg.label_for("ag-1"), reg.label_for("ag-3")],
                  "description_for": [reg.description_for("ag-1"), reg.description_for("ag-2"),
                                      reg.description_for("ag-3")],
                  "silent_since": [reg.silent_since("ag-x", 5.0)]})
    await step("ag-3 abandoned with one done and one unknown", reg.abandon(["ag-3", "ag-1", "ag-y"]))
    await step("a turn's reset keeps the running one", ss.reset_subagent_registry(SID))
    await step("ag-2 done", reg.mark_done("ag-2"))
    await step("reset with nothing running", reg.reset())
    steps.append({"step": "a reset of a session with none", "answer": ss.reset_subagent_registry("char-none"),
                  "peek": ss.peek_subagent_registry("char-none") is not None})
    check_golden("session-state/subagent-registry", steps)


# ---------------------------------------------------------------------------
# The security context kept in the security index
# ---------------------------------------------------------------------------

def _contexts() -> list:
    local = SecurityContext(
        role="manager", username="alice", agent="char-agent", is_admin_agent=False,
        display_name="Alice", email="alice@example.test", session_allowed_roots=("/srv/a", "/srv/b"),
        knowledge_libraries=(("lib", "", True), ("docs", "guides", False)), available_scopes=("user",),
        work_cwd="/srv/a/work")
    compute = SecurityContext(
        role="editor", username="bob", agent="char-agent", is_admin_agent=True,
        placement=PlacementCapabilities(
            kind=placement.KIND_COMPUTE, machine_id="compute-char", label="Box", os="linux",
            home_dir="/home/box", agents_dir="/srv/agents", os_user="box", allow_full_fs=True,
            user_dirs={"desktop": "/home/box/Desktop"}, device_grants={"computer", "browser"},
            exit_port=7000, exit_ok=True, has_display=True, session_homes=frozenset({".claude"})),
        outside_grants=(("srv", ("read", "write")), ("srv2", None)), tool_limits=(("srv", ("read",)),),
        agent_accounts=(("tool", "sub-1", "Work"),), no_shell=True, ssh_hosts=(("host", "user"),))
    phone = SecurityContext(
        role="viewer", username="", agent="char-agent", is_admin_agent=False,
        placement=PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="laptop-char",
                                        os="windows", user_dirs={}),
        principal="external", external_channel="phone", external_id="+100", external_verified=True,
        outside_knowledge=("kb",), outside_apps=("app",), session_scope="agent", config_visible=False)
    return [("sec-local", "ask", local), (STAMPED, "plan", compute), ("sec-phone", "auto", phone)]


def _fields_apart(a, b) -> list:
    apart = [f.name for f in dataclasses.fields(a) if f.compare and getattr(a, f.name) != getattr(b, f.name)]
    if a.placement != b.placement:
        apart += [f"placement.{f.name}" for f in dataclasses.fields(a.placement)
                  if getattr(a.placement, f.name) != getattr(b.placement, f.name)]
    return apart


def test_security_context_encoded_and_decoded(hub):
    for sid, mode, ctx in _contexts():
        ss.register_session_state(sid, mode, ctx, token_minted_at=FLOOR)
    ss.set_start_args(STAMPED, {"text": "begin", "files": ["a.txt"]})
    ss.note_built_for(STAMPED, "user-bob")
    index = json.loads(ss._encode_session_security())
    out = []
    for sid, _mode, ctx in _contexts():
        entry = dict(index[sid])
        saved_at = entry.pop("_saved_at")
        stored = ss.get_session_security(sid)
        decoded = ss._deserialize_security_ctx(index[sid])
        out.append({
            "sid": sid,
            "saved_at_is_a_number": isinstance(saved_at, (int, float)),
            "entry": entry,
            "stored_equals_built": stored == ctx,
            "stored_cli_session_id": stored.cli_session_id,
            "decoded_equals_stored": decoded == stored,
            "fields_apart": _fields_apart(stored, decoded),
            "decoded": dataclasses.asdict(decoded),
            "mode": [ss.get_session_mode(sid), ss.recorded_session_mode(sid)],
            "live_state": list(ss.live_state(sid)),
            "built_for": ss.built_for(sid),
            "start_args": ss.get_start_args(sid),
        })
    gone = {sid: ss.cleanup_session_permission_state(sid) for sid, _mode, _ctx in _contexts()}
    left = json.loads(ss._encode_session_security())
    check_golden("session-state/security-round-trip", {
        "keys": [sid for sid in index if sid in {s for s, _m, _c in _contexts()}],
        "contexts": out,
        "cleanup_named_a_machine": gone,
        "left_in_index": sorted(sid for sid in left if sid in gone),
        "after_cleanup": {sid: ss.get_session_security(sid) is not None for sid in gone},
    })


def test_security_context_decoded_from_kept_entries():
    entries = {
        "an entry of an older index": {
            "role": "manager", "username": "carol", "agent": "char-agent", "is_admin_agent": False,
            "knowledge_libraries": [["lib", True], ["docs", "guides", False]],
            "session_allowed_roots": ["/srv/a"], "available_scopes": ["user"],
            "target_kind": "user_remote", "target_machine_id": "laptop-old", "target_home_dir": None,
            "target_os_user": None, "target_user_dirs": None, "target_device_grants": None,
            "a_key_no_field_has": 1, "placement": {"kind": "compute"},
        },
        "no placement keys": {"role": "viewer", "username": "", "agent": "char-agent", "is_admin_agent": False,
                              "outside_grants": [["srv", None], ["srv2", ["read"]]],
                              "tool_limits": [["srv", None]], "agent_accounts": [["tool", "sub", "L"]]},
    }
    out = {}
    for name, entry in entries.items():
        ctx = ss._deserialize_security_ctx(entry)
        out[name] = {"decoded": dataclasses.asdict(ctx),
                     "encoded_again": ss._serialize_security_ctx(ctx)}
    try:
        ss._deserialize_security_ctx({"username": "nobody"})
        out["required fields missing"] = "no error"
    except TypeError as e:
        out["required fields missing"] = type(e).__name__
    check_golden("session-state/security-decode", out)

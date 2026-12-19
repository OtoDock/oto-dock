"""One note of a Stop (``chat_rebuild.note_stopped``).

A Stop is noted on the session the turn runs on before anything awaits, so no
check judges the cut turn and no fix round follows it. A person's Stop also
sets the chat's two flags, through the one store writer that sets them
(``db_chats.mark_turn_aborted``). A stop the platform makes (an offboarding,
an account that leaves) sets no flag: the run's end is the platform's, never
a person's interruption.
"""

from __future__ import annotations

import ast
import asyncio
import time

import pytest

from core.session import chat_rebuild, session_delivery, session_events
from services.agents import offboarding_sessions
from storage import database as task_store
from storage.automation import run_status
from tests._paths import PROXY_DIR

pytestmark = pytest.mark.usefixtures("temp_db")


def _chat(chat_id: str = "c-stop") -> str:
    task_store.create_chat(chat_id, "user-x", "agent-x", title="t")
    return chat_id


@pytest.mark.asyncio
async def test_a_persons_stop_notes_the_turns_session_then_the_flags():
    cid = _chat()
    before = time.monotonic()
    job = chat_rebuild.note_stopped(cid, "s-turn", by=chat_rebuild.STOP_BY_PERSON)
    # Noted before the caller awaits anything.
    assert session_events.stopped_since("s-turn", before)
    assert job is not None
    await job
    chat = task_store.get_chat(cid)
    assert (chat["last_turn_aborted"], chat["last_abort_graceful"]) == (True, False)


@pytest.mark.asyncio
async def test_a_graceful_stop_says_the_engine_kept_its_partial_turn():
    cid = _chat()
    await chat_rebuild.note_stopped(cid, "s-grace", by=chat_rebuild.STOP_BY_PERSON, graceful=True)
    chat = task_store.get_chat(cid)
    assert (chat["last_turn_aborted"], chat["last_abort_graceful"]) == (True, True)


def test_a_stop_with_no_chat_notes_the_session_alone():
    before = time.monotonic()
    assert chat_rebuild.note_stopped("", "s-term", by=chat_rebuild.STOP_BY_PERSON) is None
    assert session_events.stopped_since("s-term", before)


def test_a_stop_the_platform_makes_sets_no_flag():
    cid = _chat()
    before = time.monotonic()
    assert chat_rebuild.note_stopped(cid, "s-plat", by=chat_rebuild.STOP_BY_PLATFORM) is None
    assert session_events.stopped_since("s-plat", before)
    assert not task_store.get_chat(cid)["last_turn_aborted"]


def test_the_platforms_hard_stop_notes_a_stop_and_no_flag():
    cid = _chat()

    class _Pump:
        chat_id = cid
        session_id = "s-off"
        aborted = False

        def cancel_all_queued(self, reason):
            self.reason = reason

        def abort(self):
            self.aborted = True

    pump = _Pump()
    before = time.monotonic()
    offboarding_sessions.stop_turn(pump, queue_reason="revoked")
    assert pump.aborted and pump.reason == "revoked"
    assert pump.stop_by == chat_rebuild.STOP_BY_PLATFORM       # no person pressed Stop on it
    assert session_events.stopped_since("s-off", before)
    assert not task_store.get_chat(cid)["last_turn_aborted"]


def _live_reply(cid: str, session_id: str):
    """A real pump over a reply that runs until it is cut."""
    from core.events.common_events import PRODUCER_DONE, CommonEvent
    from core.events.stream_pump import ChatStreamPump
    events: asyncio.Queue = asyncio.Queue()

    async def _reply():
        try:
            await asyncio.Event().wait()
        finally:
            events.put_nowait(CommonEvent(type=PRODUCER_DONE, data={}))
    pump = ChatStreamPump(chat_id=cid, session_id=session_id,
                          producer=asyncio.get_running_loop().create_task(_reply()),
                          event_queue=events, perm_queue=None)
    pump.queue_closed = False  # the reply drains them until it closes them
    pump.start()
    return pump


async def _stop_on_the_page(monkeypatch, pump, *, socket_session: str, graceful: bool,
                            attached: bool = True, queued: list | None = None) -> None:
    """The dashboard's Stop of the reply ``pump`` streams to a page whose
    socket is on ``socket_session``; the engine's abort answers ``graceful``.
    ``attached`` False: the page holds no stream of it (the detached pump)."""
    import ws.dashboard  # noqa: F401  (assembles the connection's mixins)
    from tests import _session_doors as doors
    from ws import dashboard_turn_lock
    from ws.dashboard_dispatch import StreamCtx

    class _Layer:
        async def abort(self, sid):
            return graceful

    async def _may_drive(*a, **k):
        return ""

    async def _may_stop(conn, chat_id):
        return dashboard_turn_lock.StopDecision("", None, False, {}, None)
    conn = doors.socket(chat_id=pump.chat_id, session_id=socket_session, layer=_Layer())
    conn.pending_control_requests = list(queued or [])
    monkeypatch.setattr(conn, "_deny_task_continue", _may_drive, raising=False)
    monkeypatch.setattr(dashboard_turn_lock, "stop_decision", _may_stop)
    if not attached:
        from core.events.stream_pump import _active_pumps
        _active_pumps[pump.chat_id] = pump
        try:
            await conn._on_abort({}, stream=None)
        finally:
            _active_pumps.pop(pump.chat_id, None)
        return
    await conn._on_abort({}, stream=StreamCtx(pump, pump.attach(), pump.chat_id))


def _cards(cid: str) -> list[str]:
    import json
    out = []
    for row in task_store.get_chat_messages(cid):
        block = json.loads(row.get("event_data") or "{}") if row.get("event_type") == "system" else {}
        if block.get("subtype") == "undelivered_input":
            out.append(block["message"])
    return out


@pytest.mark.asyncio
async def test_a_hard_stop_on_the_page_leaves_a_queued_implement_message_its_card(monkeypatch):
    """The dashboard's hard Stop ends its own pump's turn: the plan's
    implement message queued behind it is no message the person typed, and
    it stays in the chat as its undelivered card."""
    from core.events import chat_writer
    from core.events.common_events import TurnInput
    cid = _chat("c-utter")
    pump = _live_reply(cid, "s-utter")
    assert pump.queue_message(TurnInput("and one more thing")) == 0
    try:
        await _stop_on_the_page(monkeypatch, pump, socket_session="s-utter", graceful=False)
        assert session_delivery.stopped_by_person(pump)          # a person's Stop of that turn
        await asyncio.wait_for(pump._task, timeout=5)
    finally:
        pump.producer.cancel()
    await chat_writer.drain(cid, timeout=5)
    assert _cards(cid) == ["and one more thing"]


@pytest.mark.asyncio
async def test_a_stop_keeps_a_model_picked_while_the_agent_worked(monkeypatch):
    """The model the page queued for the end of the reply is owed to the
    session, whose next send gives it to the engine."""
    from ws import dashboard_bind
    cid = _chat("c-model-stop")
    pump = _live_reply(cid, "s-model-stop")
    picked = dashboard_bind.ControlRequest(cid, "s-model-stop", "set_model", {"model": "model-picked"})
    try:
        await _stop_on_the_page(monkeypatch, pump, socket_session="s-model-stop", graceful=True,
                                queued=[picked])
    finally:
        pump.abort()
        await asyncio.wait_for(pump._task, timeout=5)
    assert dashboard_bind.take_owed_engine_model("s-model-stop") == "model-picked"


@pytest.mark.asyncio
async def test_a_stop_of_a_reply_the_page_does_not_stream_is_a_persons_stop(monkeypatch):
    """The Stop of a page that holds no stream of the reply (the pump runs
    detached): it is that person's Stop of the turn, as on the streaming
    page."""
    cid = _chat("c-detached")
    pump = _live_reply(cid, "s-detached")
    try:
        await _stop_on_the_page(monkeypatch, pump, socket_session="s-detached", graceful=True, attached=False)
        assert session_delivery.stopped_by_person(pump)
    finally:
        pump.abort()
        await asyncio.wait_for(pump._task, timeout=5)


@pytest.mark.asyncio
async def test_a_stop_on_the_page_notes_the_session_its_pump_streams(monkeypatch):
    """A page whose socket is on another session than the reply it streams
    (a task chat viewed through a sibling run's pump): the Stop is noted on
    the pump's session, the one the turn runs on."""
    cid = _chat("c-sibling")
    pump = _live_reply(cid, "s-pump")
    before = time.monotonic()
    try:
        await _stop_on_the_page(monkeypatch, pump, socket_session="s-socket", graceful=True)
        assert session_delivery.stopped_by_person(pump)
        assert session_events.stopped_since("s-pump", before)
        assert not session_events.stopped_since("s-socket", before)
    finally:
        pump.abort()
        await asyncio.wait_for(pump._task, timeout=5)


@pytest.mark.asyncio
@pytest.mark.parametrize(("how", "said"), [
    ("timeout", "It ran out of time, and the platform ended it."),
    ("new message", "Its person stopped or sent a new message, and the platform ended it."),
    ("cut", "Its answer was no longer needed, and the platform ended it."),
])
async def test_a_run_the_platform_stops_waiting_on_says_why_in_a_sentence(monkeypatch, how, said):
    """The platform's stop of a run it waited on (a check's judge, a call's
    wrap-up) hands the run one sentence a person reads: the row shows it,
    and a delegator and a page read it."""
    from services.scheduler import run_wait, scheduler
    task_store.create_run("run-wait", "task-wait", "agent-x", "check", None, "judge it")
    stopped: list[tuple[str, str]] = []
    monkeypatch.setattr(scheduler, "platform_cancel_run",
                        lambda rid, reason: stopped.append((rid, reason)) or True)
    monkeypatch.setattr(run_wait, "RUN_POLL_S", 0.01)
    wait = run_wait.wait_run("run-wait", timeout=0 if how == "timeout" else 60,
                             cancelled=lambda: how == "new message", what="the check's judge")
    if how == "cut":
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(wait, 0.1)
    else:
        await wait
    assert stopped == [("run-wait", said)]


@pytest.mark.asyncio
async def test_a_persons_stop_of_a_round_marks_its_pump_before_the_close(monkeypatch):
    """The round's pump reads its end as a person's Stop, never as a lost
    machine: it is marked stopped before its session closes."""
    from services.scheduler import shared, task_run

    task_store.create_run("run-stop", "task-stop", "agent-x", "manual", None, "go")
    task = shared.TaskDefinition(id="task-stop", name="Go", agent="agent-x", prompt="go",
                                 scope="agent", notification_mode="none")
    run = task_run.TaskRun("run-stop", "s-round", task, "go", "manual", None, 1, None, None, "")
    seen: list[tuple[str, bool]] = []

    class _Pump:
        stopped = False
        stop_by = ""

    class _Layer:
        async def abort(self, sid):
            seen.append(("abort", run.pump.stopped))

        async def close_session(self, sid):
            seen.append(("close", run.pump.stopped))

    run.pump, run.layer = _Pump(), _Layer()
    shared._user_cancelled_runs.add("run-stop")
    try:
        run.leave_for_recovery()
        before = time.monotonic()
        await run.cancelled()
    finally:
        shared._user_cancelled_runs.discard("run-stop")
    assert seen == [("abort", True), ("close", True)]
    assert run.pump.stop_by == chat_rebuild.STOP_BY_PERSON
    assert session_events.stopped_since("s-round", before)
    assert task_store.get_run("run-stop")["status"] == "cancelled"


def _true_keyword_writes(path) -> list[int]:
    lines = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Call):
            for k in node.keywords:
                if (k.arg in ("last_turn_aborted", "last_abort_graceful")
                        and isinstance(k.value, ast.Constant) and k.value.value is True):
                    lines.append(node.lineno)
    return lines


def test_only_the_store_writer_sets_the_flags():
    """A write of a true value to either flag, in a keyword or in a
    statement, is the store writer's alone, but for the boot's closing row of
    a cut turn (``open_turns``, the platform's record). A write that clears
    them is outside the rule."""
    found = []
    for path in PROXY_DIR.rglob("*.py"):
        if "tests" in path.parts or "venv" in path.parts:
            continue
        rel = str(path.relative_to(PROXY_DIR))
        if rel != "storage/chat/db_chats.py":
            found += [f"{rel}:{n}" for n in _true_keyword_writes(path)]
        text = path.read_text(encoding="utf-8")
        if "last_turn_aborted=TRUE" in text.replace(" ", "") and rel != "storage/chat/open_turns.py":
            found.append(f"{rel}: a statement")
    assert found == []


#: A task run's chat whose run's round is open, one whose run ended, one whose
#: run ended while a later round only waits to start, a worker's side chat
#: whose run's round is open, and a plain chat with no run.
_TALK_OVERS = [("task-run-live", "running"), ("task-run-ended", "completed"),
               ("task-run-waits", "waits"), ("c-worker-side", "running"), ("c-plain-call", "none")]
#: The roads a talk-over arrives on: the dashboard's spoken conversation on
#: a headless engine and on a terminal, a call of its own, a call in a chat.
_ROADS = ["duplex", "duplex-terminal", "call", "call-in-chat"]


def _call_chat(chat_id: str, run: str) -> None:
    from storage.automation import db_tasks
    rid = f"run-{chat_id}"
    task_store.create_chat(chat_id, "user-x", "agent-x", title="t")
    if run == "none":
        return
    task_store.create_run(rid, "task-voice", "agent-x", "manual", None, "go")
    task_store.update_run(rid, chat_id=chat_id)
    if run == "running":
        assert db_tasks.open_round(rid, started_at="2026-11-27T10:00:00+00:00", chat_id=chat_id,
                                   session_id=f"s-{chat_id}")
    else:
        task_store.end_run(rid, run_status.COMPLETED, completed_at="x")
    if run == "waits":
        task_store.create_run(f"{rid}-next", "task-voice", "agent-x", "manual", None, "go on")
        task_store.update_run(f"{rid}-next", chat_id=chat_id)


async def _talk_over(road: str, chat_id: str, monkeypatch) -> tuple[list[str], list[dict], bool]:
    """The road's talk-over of its open turn 1 while the agent works: what
    reached the agent (an engine abort, a pump's abort, a cancel, an
    Escape), the frames the phone service got, and whether the words after
    it carry the note."""
    from types import SimpleNamespace

    from core.session import interactive_session
    from ws import duplex_attach, phone as ws_phone, phone_attach
    reached: list[str] = []
    frames: list[dict] = []

    class _Layer:
        async def abort(self, sid):
            reached.append("abort")
            return False

    class _Pump:
        def abort(self):
            reached.append("pump")

    class _Terminal:
        def interrupt_turn(self):
            reached.append("escape")
            return True

    monkeypatch.setattr(interactive_session, "find_live_for_chat", lambda cid: _Terminal())
    work = asyncio.create_task(asyncio.sleep(30))
    try:
        if road.startswith("duplex"):
            async def _send(bridge, frame):
                frames.append(frame)
            monkeypatch.setattr(duplex_attach, "_engine_send", _send)
            st = SimpleNamespace(layer=_Layer(), session_id="s-voice", pump=_Pump(), interrupted_last_turn=False,
                                 active_turn=1, interactive=road == "duplex-terminal", chat_id=chat_id)
            bridge = SimpleNamespace(duplex_id=f"d-{chat_id}", chat_id=chat_id, sub="user-x",
                                     open_turn=1, cut_turns=set())
            monkeypatch.setitem(duplex_attach._states, bridge.duplex_id, st)
            await duplex_attach.abort_turn(bridge, {"turn": 1})
            noted = st.interrupted_last_turn
        elif road == "call":
            class _Socket:
                async def send_json(self, frame):
                    frames.append(frame)
            call = ws_phone._PhoneCall(_Socket())
            call.layer, call.session_id, call.chat_id = _Layer(), "s-voice", chat_id
            call.open_turn, call.turn_producers = 1, {1: work}
            await call.on_abort({"type": "abort", "turn": 1})
            noted = call.interrupted_last_turn
        else:
            async def _send(frame):
                frames.append(frame)
            attach = SimpleNamespace(turn_task=work, turns=[1], chat_id=chat_id, session_id="s-voice",
                                     layer=_Layer(), interrupted_last_turn=False, open_turn=1, cut_turns=set(),
                                     ended=False, send=_send)
            await phone_attach.abort(attach, {"type": "abort", "turn": 1})
            noted = attach.interrupted_last_turn
        await asyncio.sleep(0)
        if work.cancelled():
            reached.append("cancel")
    finally:
        work.cancel()
    return reached, frames, noted


@pytest.mark.asyncio
@pytest.mark.parametrize("road", _ROADS)
@pytest.mark.parametrize(("chat_id", "run"), _TALK_OVERS)
async def test_a_talk_over_never_stops_the_agent(chat_id, run, road, monkeypatch):
    """Talking over the agent cuts only its voice, on every road and in
    every chat: a plain chat, a task run's chat whose round is open or
    ended, a worker's side chat, a terminal chat. The cut turn gets its
    ``done``, the words after it carry the note, and nothing reaches the
    agent: no engine abort, no cancel, no Escape, no Stop noted, no flag,
    and the run's verdict reads the chat as it stands."""
    from services.scheduler import lanes
    from ws import wire_events as wire
    _call_chat(chat_id, run)
    before = time.monotonic()
    reached, frames, noted = await _talk_over(road, chat_id, monkeypatch)
    assert reached == []
    assert frames == [{"type": wire.DONE, "turn": 1, "data": {}}] and noted
    chat = task_store.get_chat(chat_id)
    assert (bool(chat["last_turn_aborted"]), bool(chat["last_abort_graceful"])) == (False, False)
    assert not session_events.stopped_since("s-voice", before)
    assert lanes._post_run_session_action(chat) == (run_status.COMPLETED, False)


@pytest.mark.asyncio
async def test_the_switch_and_the_close_route_say_who_stops_the_turn(monkeypatch):
    """Who stops a running turn by its session: a person who switches the
    engine while the turn waits on a card stops that turn by the Stop's own
    rule, so it is their Stop. The close route (the master key, a service)
    is the platform's."""
    from types import SimpleNamespace

    from api.sessions import sessions
    from core.events.stream_pump import _active_pumps
    from core.session import prewarm_session_registry, session_manager
    from ws import dashboard_turn_lock
    said: list[str] = []

    async def _stop(session_id, *, by):
        said.append(by)
        return True

    async def _yes(*a, **k):
        return True

    async def _may_stop(conn, chat_id):
        return dashboard_turn_lock.StopDecision("", None, False, {}, None)
    monkeypatch.setattr(chat_rebuild, "stop_running_turn", _stop)
    monkeypatch.setattr(dashboard_turn_lock, "stop_decision", _may_stop)
    monkeypatch.setattr(dashboard_turn_lock, "card_of", lambda pump: "card-1")
    _active_pumps["c-switch"] = SimpleNamespace(session_id="s-switch")
    try:
        assert await dashboard_turn_lock.stop_under_card(None, "c-switch", "card-1") == ""
    finally:
        _active_pumps.pop("c-switch", None)
    monkeypatch.setattr(session_manager, "live_session", lambda sid: object())
    monkeypatch.setattr(prewarm_session_registry, "claim", _yes)
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _yes)
    assert await sessions._end("s-close")
    assert said == [chat_rebuild.STOP_BY_PERSON, chat_rebuild.STOP_BY_PLATFORM]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["aborted", "graceful"])
async def test_a_stop_ends_the_open_step_on_every_page_viewing_the_chat(how):
    """The page that pressed Stop closes its own steps (its ``aborted``
    frame). Every other page hears from the turn that the step ended, and the
    turn saves the step as no longer running."""
    from core.events.stream_pump import ChatStreamPump
    from core.session.session_state import _chat_streaming_state
    from ws import wire_events as wire
    producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
    pump = ChatStreamPump(chat_id="c-steps", session_id="sid-steps", producer=producer,
                          event_queue=asyncio.Queue(), perm_queue=None, source_type="chat")
    try:
        pages = [pump.attach(), pump.attach()]
        step = {"type": wire.PERSISTED_TOOL, "name": "mcp__tool-job-stub__make", "tool_id": "t1", "active": True}
        pump._active_tools["t1"] = step
        if how == "aborted":
            pump.abort()
        else:
            # A graceful Stop (Codex's interrupt) never aborts the pump: the
            # turn's own DONE flushes the step it left open.
            _chat("c-steps")
            chat_rebuild.mark_stopped(pump, by=chat_rebuild.STOP_BY_PERSON)
            await pump._on_done({}, None)
        assert step["active"] is False
        for page in pages:
            frames = [page.get_nowait() for _ in range(page.qsize())]
            assert {"type": wire.TOOL_END, "name": "mcp__tool-job-stub__make", "tool_id": "t1"} in [
                f.get("event") for f in frames]
    finally:
        producer.cancel()
        _chat_streaming_state.pop("c-steps", None)


async def _end_at(pump, door: str) -> None:
    """The turn's open steps flushed at one of the pump's three doors."""
    if door == "turn end":
        await pump._on_done({}, None)
    elif door == "producer end":
        await pump._on_producer_done()
    else:
        await pump._persist_tail()          # the error recovery


async def _ended_step(chat_id: str, door: str, *, stopped: bool) -> tuple[dict, list[dict]]:
    """An open step at one door of a turn, stopped by a person or not: the
    step as the turn leaves it, and the end frames two pages heard."""
    from core.events import chat_writer
    from core.events.stream_pump import ChatStreamPump
    from core.session.session_state import _chat_streaming_state
    from ws import wire_events as wire
    _chat(chat_id)
    producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
    pump = ChatStreamPump(chat_id=chat_id, session_id=f"sid-{chat_id}", producer=producer,
                          event_queue=asyncio.Queue(), perm_queue=None, source_type="chat")
    try:
        pages = [pump.attach(), pump.attach()]
        step = {"type": wire.PERSISTED_TOOL, "name": "mcp__tool-job-stub__make", "tool_id": "t1", "active": True}
        pump._active_tools["t1"] = step
        if stopped:
            chat_rebuild.mark_stopped(pump, by=chat_rebuild.STOP_BY_PERSON)
        await _end_at(pump, door)
        assert await chat_writer.drain(chat_id, timeout=5)     # the turn's save lands before the test ends
        ends = [f.get("event") for page in pages for f in [page.get_nowait() for _ in range(page.qsize())]
                if (f.get("event") or {}).get("type") == wire.TOOL_END]
        return step, ends
    finally:
        producer.cancel()
        _chat_streaming_state.pop(chat_id, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["turn end", "producer end"])
async def test_a_turn_nobody_stopped_keeps_its_open_step_open(door):
    """No Stop: the turn's end closes no step, and no page hears an end."""
    step, ends = await _ended_step(f"c-open-{door.split()[0]}", door, stopped=False)
    assert step["active"] is True and ends == []


@pytest.mark.asyncio
@pytest.mark.parametrize("door", ["producer end", "recovery"])
async def test_a_stopped_turns_step_closes_at_the_producers_end_and_in_the_recovery(door):
    """The turn's DONE is not the only door: a stopped turn that ends at its
    producer, or in the error recovery, closes its open step on both pages."""
    step, ends = await _ended_step(f"c-closed-{door.split()[0]}", door, stopped=True)
    assert step["active"] is False and len(ends) == 2

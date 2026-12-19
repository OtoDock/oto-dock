"""Self-wake turn capture (Claude Code ≥2.1.243) — core/events/wake_capture.py.

Fixtures under ``tests/fixtures/cli_wake/`` are the RAW stream-json a real
2.1.243 ``-p`` session emitted (probe rig 2026-08-27, private paths scrubbed):

  * ``probe-bash.jsonl``  — run_in_background Bash → turn ends → idle
    completion (task_updated + task_notification + the NEW
    background_tasks_changed snapshot) → the CLI's SELF-WAKE turn
    (its own system/init … result reporting the output).
  * ``probe-agent.jsonl`` — background Task/Agent spawn; the subagent's
    inner activity streams between turns (owned_by_subagent), then the wake.
  * ``probe-race.jsonl``  — a user message sent just before completion runs
    FIRST; the wake turn queues after it (its own init…result bracket).

These pin the 1.5 contract: between-turns readers CAPTURE a wake bracket as
a real chat turn (persist + WS + usage) instead of discarding it, the
snapshot subtype is suppressed + reconciles the registries, and a captured
wake stands the platform's own bg nudges down (they are the fallback now).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from core.events import wake_capture
from core.events.bg_command_state import get_bg_command_registry
from core.events.pump_bg_monitors import _wake_grace_covers
from core.layers.cli.translator import ClaudeCLIEventTranslator
from core.session.session_state import (
    get_subagent_registry,
    reconcile_background_snapshot,
)

FIXTURES = Path(__file__).parent.parent / "fixtures" / "cli_wake"


def _frames(name: str) -> list[dict]:
    return [json.loads(line)
            for line in (FIXTURES / f"probe-{name}.jsonl").read_text().splitlines()
            if line.strip()]


def _wake_bracket(frames: list[dict]) -> list[dict]:
    """The LAST init-bracket in a capture — the self-wake turn."""
    init_idxs = [i for i, f in enumerate(frames)
                 if f.get("type") == "system" and f.get("subtype") == "init"]
    assert len(init_idxs) >= 2, "fixture must contain a wake bracket"
    start = init_idxs[-1]
    end = max(i for i, f in enumerate(frames) if f.get("type") == "result")
    assert end > start
    return frames[start:end + 1]


# ── Fixture shape pins (drift alarms for future CLI bumps) ──────────────────

def test_bash_fixture_shapes_hold():
    frames = _frames("bash")
    started = [f for f in frames if f.get("subtype") == "task_started"]
    assert started and started[0]["task_type"] == "local_bash"
    assert started[0]["is_backgrounded"] is True
    assert started[0]["tool_use_id"].startswith("toolu_")
    updated = [f for f in frames if f.get("subtype") == "task_updated"]
    assert updated and updated[0]["patch"]["status"] == "completed"
    snaps = [f for f in frames if f.get("subtype") == "background_tasks_changed"]
    assert snaps and isinstance(snaps[0].get("tasks"), list)
    # The wake bracket exists and reports the marker output.
    bracket = _wake_bracket(frames)
    assert bracket[-1]["type"] == "result"
    assert "BG_MARKER_DONE" in str(bracket[-1].get("result", ""))


def test_agent_fixture_has_inner_activity_between_turns():
    frames = _frames("agent")
    started = [f for f in frames if f.get("subtype") == "task_started"]
    assert any(f.get("task_type") == "local_agent" and f.get("is_backgrounded")
               for f in started)
    # Inner (subagent-owned) frames stream between turns on 2.1.243.
    assert any(f.get("owned_by_subagent") for f in started)


def test_race_fixture_user_turn_wins_wake_queues_after():
    frames = _frames("race")
    results = [i for i, f in enumerate(frames) if f.get("type") == "result"]
    assert len(results) == 3  # STARTED, the user's "4", the wake report
    assert "4" in str(frames[results[1]].get("result", ""))
    assert "BG_MARKER_DONE" in str(frames[results[2]].get("result", ""))


# ── background_tasks_changed: suppression + reconciliation ──────────────────

def test_snapshot_suppressed_and_reconciles_lost_completion():
    sid = "s-wake-snap"
    t = ClaudeCLIEventTranslator(sid)
    assert t.feed({"type": "system", "subtype": "task_started",
                   "task_id": "b1", "tool_use_id": "tu1",
                   "description": "x", "is_backgrounded": True,
                   "task_type": "local_bash"}) is not None
    bgreg = get_bg_command_registry(sid)
    assert bgreg.has_pending
    # The empty snapshot yields NO chunks (no junk system row) and resolves
    # the pending command whose completion frame was lost.
    chunks = t.feed({"type": "system", "subtype": "background_tasks_changed",
                     "tasks": []})
    assert chunks == []
    assert not bgreg.has_pending


def test_reconcile_snapshot_resolves_subagents_too():
    sid = "s-wake-snap2"
    reg = get_subagent_registry(sid)
    reg.register_spawn("a1", "tu-a1")
    assert reg.has_pending
    handled = reconcile_background_snapshot(
        sid, {"type": "system", "subtype": "background_tasks_changed",
              "tasks": [{"task_id": "other", "task_type": "local_bash"}]})
    assert handled is True
    assert not reg.has_pending
    # Non-snapshot frames are not claimed.
    assert reconcile_background_snapshot(sid, {"type": "result"}) is False


# ── Wake-bracket capture → recorded chat turn ───────────────────────────────

def _scripted_reader(frames: list[dict]):
    it = iter(frames)

    async def _read(timeout: float) -> dict | None:
        try:
            return next(it)
        except StopIteration:
            return None
    return _read


@pytest.mark.asyncio
async def test_capture_records_wake_turn_to_chat(temp_db):
    from storage import database as task_store
    sid = "s-wake-cap-1"
    cid = "chat-wake-cap-1"
    task_store.create_chat(cid, "user-admin", "test-agent", "default",
                           model="claude-sonnet-5",
                           execution_path="claude-code-cli")
    task_store.update_chat(cid, session_id=sid)

    bracket = _wake_bracket(_frames("bash"))
    ok = await wake_capture.capture_wake_turn(
        sid, bracket[0], _scripted_reader(bracket[1:]), source="test")
    assert ok is True
    assert wake_capture.recently_captured(sid)

    msgs = task_store.get_chat_messages(cid)
    joined = json.dumps(msgs)
    assert "bg_wake" in joined                      # provenance marker row
    assert "BG_MARKER_DONE" in joined               # the wake turn's report


@pytest.mark.asyncio
async def test_capture_never_displaces_an_active_pump(temp_db):
    from core.events.stream_pump import _active_pumps, _chat_streaming_state
    from storage import database as task_store
    sid = "s-wake-cap-2"
    cid = "chat-wake-cap-2"
    task_store.create_chat(cid, "user-admin", "test-agent", "default",
                           model="claude-sonnet-5",
                           execution_path="claude-code-cli")
    task_store.update_chat(cid, session_id=sid)

    sentinel = object()
    _active_pumps[cid] = sentinel  # the NEXT user turn's pump (stale-drain race)
    try:
        bracket = _wake_bracket(_frames("bash"))
        ok = await wake_capture.capture_wake_turn(
            sid, bracket[0], _scripted_reader(bracket[1:]), source="test")
        assert ok is True
        assert _active_pumps.get(cid) is sentinel   # never displaced
        # …and the wake content still persisted for reload.
        assert "BG_MARKER_DONE" in json.dumps(task_store.get_chat_messages(cid))
    finally:
        _active_pumps.pop(cid, None)
        # A pump that is not the chat's active one leaves its streaming state behind.
        _chat_streaming_state.pop(cid, None)


@pytest.mark.asyncio
async def test_capture_bills_the_drivers_kind(temp_db, monkeypatch):
    """The wake pump's ``source_type`` is the SESSION's kind, never the
    row's: the scheduler's own session on a task row says ``task``; a
    dashboard session on the same row says ``chat`` (and flips the finished
    run around the turn as before); a session nobody classified says ``chat``
    unless the row is externally driven."""
    from core.events import stream_pump
    from core.session import session_state
    from storage import database as task_store
    seen: list[str] = []
    real = stream_pump.ChatStreamPump

    class Spy(real):
        def __init__(self, *a, **kw):
            seen.append(kw.get("source_type"))
            super().__init__(*a, **kw)
    monkeypatch.setattr(stream_pump, "ChatStreamPump", Spy)
    cases = (("s-wake-t", "task-run-w1", "task", "task"),
             ("s-wake-d", "task-run-w2", "dashboard", "chat"),
             ("s-wake-u", "task-run-w3", "", "chat"),
             ("s-wake-p", "phone-w4", "", "phone"),
             ("s-wake-h", "phone-mine-w5", "", "phone"),
             ("s-wake-a", "phone-mine-w6", "", "chat"))
    # A conversation, a person's chat while a call holds it, and the same
    # chat after its call, which is theirs.
    from services.phone import call_chats
    monkeypatch.setitem(call_chats._held, "phone-mine-w5", "sid-call")
    owners = {"phone-w4": "phone", "phone-mine-w5": "user-1", "phone-mine-w6": "user-1"}
    for sid, cid, client_type, _expected in cases:
        task_store.create_chat(cid, owners.get(cid, "task::test-agent"), "test-agent", "auto",
                               model="claude-sonnet-5", execution_path="claude-code-cli",
                               source_type="phone" if cid.startswith("phone-") else "task")
        task_store.update_chat(cid, session_id=sid)
        session_state._sessions[sid] = {"created": True, "message_count": 0, "client_type": client_type}
        try:
            bracket = _wake_bracket(_frames("bash"))
            assert await wake_capture.capture_wake_turn(
                sid, bracket[0], _scripted_reader(bracket[1:]), source="test")
        finally:
            session_state._sessions.pop(sid, None)
    assert seen == [expected for _sid, _cid, _ct, expected in cases]


@pytest.mark.asyncio
async def test_capture_without_chat_row_consumes_frames_only(temp_db):
    sid = "s-wake-cap-3"
    bracket = _wake_bracket(_frames("bash"))
    ok = await wake_capture.capture_wake_turn(
        sid, bracket[0], _scripted_reader(bracket[1:]), source="test")
    assert ok is False                 # nothing recorded…
    assert wake_capture.recently_captured(sid)  # …but the bracket closed


@pytest.mark.asyncio
async def test_unclosed_bracket_flushes_partial(temp_db):
    from storage import database as task_store
    sid = "s-wake-cap-4"
    cid = "chat-wake-cap-4"
    task_store.create_chat(cid, "user-admin", "test-agent", "default",
                           model="claude-sonnet-5",
                           execution_path="claude-code-cli")
    task_store.update_chat(cid, session_id=sid)

    bracket = _wake_bracket(_frames("bash"))
    truncated = bracket[:-1]  # no result — satellite drain ceiling etc.
    ok = await wake_capture.capture_wake_turn(
        sid, truncated[0], _scripted_reader(truncated[1:]), source="test")
    assert ok is False
    assert not wake_capture.recently_captured(sid)


# ── Nudge stand-down (the monitors' wake grace) ─────────────────────────────

class _FakeClaudeLayer:
    def __init__(self, sid: str, captures_on_drain: bool):
        self._sid = sid
        self._captures = captures_on_drain
        self.drains = 0

    async def session_self_wakes(self, session_id: str) -> bool:
        return True

    async def drain_bg_commands(self, session_id: str, *, budget: float = 2.0):
        self.drains += 1
        if self._captures:
            wake_capture.note_captured(session_id)
            return True
        return False


class _FakeCodexLayer:
    """No session_self_wakes → the grace must not run at all."""

    async def drain_bg_commands(self, session_id: str, *, budget: float = 2.0):
        raise AssertionError("codex layers must skip the wake grace")


@pytest.mark.asyncio
async def test_wake_grace_covers_when_drain_captures():
    sid = "s-wake-grace-1"
    wake_capture.forget_session(sid)
    layer = _FakeClaudeLayer(sid, captures_on_drain=True)
    assert await _wake_grace_covers(layer, sid) is True
    assert layer.drains >= 1


@pytest.mark.asyncio
async def test_wake_grace_skipped_for_non_waking_layers():
    assert await _wake_grace_covers(_FakeCodexLayer(), "s-wake-grace-2") is False


@pytest.mark.asyncio
async def test_wake_grace_instant_when_already_captured():
    sid = "s-wake-grace-3"
    wake_capture.note_captured(sid)
    layer = _FakeClaudeLayer(sid, captures_on_drain=False)
    assert await _wake_grace_covers(layer, sid) is True
    assert layer.drains == 0  # no drain needed — capture already noted


# ── A review the engine may start right after a turn ────────────────────────

class _Engine:
    """A layer that says whether its sessions wake by themselves."""

    def __init__(self, wakes: bool) -> None:
        self.wakes = wakes

    async def session_self_wakes(self, session_id: str) -> bool:
        return self.wakes


@pytest.mark.parametrize("wakes", [True, False], ids=["claude", "codex"])
def test_work_that_ended_during_the_turn_arms_no_monitor(monkeypatch, wakes):
    """Nothing still runs, though a command ended inside the turn: no monitor
    starts. The engine's own review of that end is read by the session's one
    reader between turns (``remote_bg_commands.wake_reader``)."""
    from core.events import pump_bg_monitors
    from core.events.bg_command_state import reset_bg_command_registry
    spawned: list[str] = []

    def _spawn(coro, *, name, owner):
        spawned.append(name)
        coro.close()
    monkeypatch.setattr(pump_bg_monitors, "spawn", _spawn)
    sid = f"s-ended-{wakes}"
    reset_bg_command_registry(sid)
    reg = get_bg_command_registry(sid)
    reg.register_spawn("b-1", "toolu_1")
    reg.mark_done("b-1")
    try:
        pump_bg_monitors.arm_bg_monitors(_Engine(wakes), sid, "chat-ended")
        assert spawned == []
        reg.register_spawn("b-2", "toolu_2")  # still running: its monitor
        pump_bg_monitors.arm_bg_monitors(_Engine(wakes), sid, "chat-ended")
        assert spawned == ["bg_command_monitor"]
    finally:
        reset_bg_command_registry(sid)


def test_a_background_agent_that_ended_during_the_turn_counts_a_foreground_one_not():
    from core.session.background_frames import ended_during_turn
    sid = "s-ended-agent"
    reg = get_subagent_registry(sid)
    reg.register_spawn("a-fg", "toolu_fg", label="fg", background=False)
    reg.mark_done("a-fg")
    assert not ended_during_turn(sid)
    reg.register_spawn("a-bg", "toolu_bg", label="bg", background=True)
    assert not ended_during_turn(sid)
    reg.mark_done("a-bg")
    assert ended_during_turn(sid)
    reg.reset()
    assert not ended_during_turn(sid)


@pytest.mark.asyncio
async def test_a_review_that_starts_more_work_keeps_the_monitor_reading(temp_db, caplog):
    """The monitor armed for a command that ended inside the turn reads the
    engine's review in its grace; that review starts another command, so the
    monitor waits for it and reads its review too, instead of leaving it for
    the next message."""
    import logging

    from core.events import pump_bg_monitors
    from core.events.bg_command_state import reset_bg_command_registry
    sid = "s-chain"
    reset_bg_command_registry(sid)
    wake_capture.forget_session(sid)
    reg = get_bg_command_registry(sid)
    reg.register_spawn("b-1", "toolu_1")
    reg.mark_done("b-1")

    class _Chain:
        drains = 0

        async def session_self_wakes(self, session_id: str) -> bool:
            return True

        async def is_session_alive(self, session_id: str) -> bool:
            return True

        async def drain_bg_commands(self, session_id: str, *, budget: float = 2.0) -> bool:
            self.drains += 1
            if self.drains == 1:      # the review of b-1, which starts b-2
                reg.register_spawn("b-2", "toolu_2")
                wake_capture.note_captured(session_id)
                return True
            if self.drains == 2:      # b-2 ends, and its review is read
                reg.mark_done("b-2")
                wake_capture.note_captured(session_id)
                return True
            return False

    layer = _Chain()
    try:
        with caplog.at_level(logging.INFO, logger="otodock"):
            review = await pump_bg_monitors._bg_command_monitor_impl(layer, sid, "chat-chain", 0)
        assert review is None and layer.drains == 2
        assert "the self-wake turn started 1 command(s)" in caplog.text
    finally:
        reset_bg_command_registry(sid)
        wake_capture.forget_session(sid)


@pytest.mark.asyncio
async def test_a_review_being_recorded_covers_the_work(monkeypatch):
    """The reader between turns records the engine's own review while a
    monitor waits in its grace: that review covers the work, so the monitor
    stands down instead of sending the platform's own review after it."""
    sid = "s-wake-grace-live"
    wake_capture.forget_session(sid)
    layer = _FakeClaudeLayer(sid, captures_on_drain=False)
    monkeypatch.setitem(wake_capture._capturing, sid, object())
    assert await _wake_grace_covers(layer, sid) is True
    assert layer.drains == 0


def test_a_send_and_a_stop_meet_a_wake_whose_owner_is_still_read(temp_db, monkeypatch):
    """Nothing is awaited between the chat's lookup and the turn's guard: from
    its first step the wake is the chat's running turn, and whose usage it is
    is read inside it, before a frame that costs."""
    import asyncio
    import contextlib
    import threading

    import ws.dashboard  # noqa: F401  (resolves the dashboard↔dashboard_chat cycle)
    from core.events import pump_rows, stream_pump
    from core.session import session_state
    from storage import database as task_store
    from storage.pg import get_conn
    from tests.fixtures.ws_dashboard_harness import (
        FakeExecutionLayer,
        dashboard_connection,
        drain_startup,
        make_test_agent,
        run_ws_scenario,
        session_cookie,
        set_username,
        stub_dashboard_seams,
        warm_new_chat,
    )
    reading, go_on = threading.Event(), threading.Event()

    def held(*_a):
        reading.set()
        assert go_on.wait(10)
        return "user"
    monkeypatch.setattr(pump_rows, "usage_scope", held)
    guarded: list[str] = []

    @contextlib.contextmanager
    def guard():
        guarded.append("in")
        yield
        guarded.append("out")

    layer = FakeExecutionLayer()
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    set_username("user-admin", "admin")

    async def frame_of(ws, kind: str) -> dict:
        while True:
            frame = await ws.next_frame(5)
            if frame.get("type") == kind:
                return frame

    async def scenario():
        async with dashboard_connection(session_cookie()) as ws:
            await drain_startup(ws)
            chat_id, sid = await warm_new_chat(ws, layer, slug)
            await asyncio.to_thread(task_store.update_chat, chat_id, session_id=sid)
            session_state._sessions.setdefault(sid, {})["client_type"] = "dashboard"
            bracket = _wake_bracket(_frames("bash"))
            wake = asyncio.create_task(wake_capture.capture_wake_turn(
                sid, bracket[0], _scripted_reader(bracket[1:]), source="test", turn_guard=guard))
            await asyncio.sleep(0)   # one step of it, and no more
            pump = stream_pump._active_pumps[chat_id]
            assert pump.session_id == sid and pump.records_engine_turn
            assert guarded == ["in"] and wake_capture.recently_captured(sid)
            try:
                assert await asyncio.to_thread(reading.wait, 5)
                ws.client_send({"type": "chat", "text": "meanwhile", "chat_id": chat_id, "queue_id": "q-1"})
                assert (await frame_of(ws, "queued"))["queue_id"] == "q-1"
                assert stream_pump._active_pumps[chat_id] is pump and layer.messages == []
                ws.client_send({"type": "abort"})
                await frame_of(ws, "aborted")
            finally:
                go_on.set()
            await asyncio.wait_for(wake, timeout=10)
            assert guarded == ["in", "out"] and layer.messages == []
            with get_conn() as conn:
                assert conn.execute("SELECT count(*) AS n FROM usage_records WHERE source_id=%s",
                                    (chat_id,)).fetchone()["n"] == 0
    run_ws_scenario(scenario)

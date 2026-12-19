"""Delegate result delivery robustness.

- The delegate_result event (source of truth) is persisted EXACTLY ONCE, even
  when the LLM-echo delivery fails (dead session) — the result is never lost and
  the badge always completes.
- A failed delivery must NOT save an assistant message (the old "No conversation
  found" bug).
- task_id rides on the event for stable spawn↔result correlation.

Run individually (conftest DB-pool gotcha):
    venv/bin/python -m pytest tests/tasks/test_delegate_delivery.py -q
"""

from __future__ import annotations

import asyncio
import json

# The ws rung has a LIVENESS GATE: queue presence alone does not route, the
# target session must be alive. Tests that exercise the ws route plant a live
# session the platform holds alongside their notify queue.
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core import placement
from core.execution_layer import ResumeVerdict
from services.notifications import audience
from services.scheduler import delivery, lanes, scheduler
from services.scheduler.scheduler import TaskDefinition
from storage import database as task_store
from tests._compute import COMPUTE, serve
from tests._timing import bound
from tests.fixtures.wake_defaults import WAKE
from tests.tasks._run_rows import owed_deliver, owed_result, set_status


@contextmanager
def _alive_session(sid):
    """A live session in the pool the platform holds itself (Direct LLM's):
    on no machine, so it is on its chat's place whatever the chat's pin."""
    from core.layers.direct import session as _direct
    _direct._direct_sessions[sid] = SimpleNamespace(mcp_manager=None)
    try:
        yield
    finally:
        _direct._direct_sessions.pop(sid, None)


def _task() -> TaskDefinition:
    return TaskDefinition(id="task-1", name="sub", agent="pa", prompt="p", scope="agent")


@pytest.fixture(autouse=True)
def ledger(monkeypatch):
    """The admission ledger a one-shot wake reserves in: room for ten
    1000 MB sessions, a fresh condition (it binds to this test's loop)."""
    import config
    import core.concurrency as C
    from core import concurrency_scan
    monkeypatch.setattr(config, "SESSION_EST_HEAVY_MB", 1000)
    monkeypatch.setattr(config, "OTODOCK_MAX_LOCAL_SESSIONS", 0)
    monkeypatch.setattr(config, "MAX_SESSIONS_PER_USER", 0)
    monkeypatch.setattr(config, "ADMISSION_WAKE_WAIT_S", 0.3)
    for name, value in (("_sessions", {}), ("_session_est", {}), ("_session_added_at", {}),
                        ("_session_owner", {}), ("_line", []), ("_reserved_mb", 0),
                        ("_parked_tasks", 0), ("_budget_mb", 10_000), ("_floor_mb", 100)):
        monkeypatch.setattr(C, name, value)
        if hasattr(concurrency_scan, name):  # the ledger's readers there hold the same object
            monkeypatch.setattr(concurrency_scan, name, value)
    monkeypatch.setattr(C, "_cond", asyncio.Condition())
    monkeypatch.setattr(C, "_live_available_mb", lambda: 100_000)
    return C


def _prompt_item(q: asyncio.Queue) -> dict:
    """The ``task_result_prompt`` on a notify queue, past the card's frame
    the send's transaction broadcast ahead of it."""
    while True:
        item = q.get_nowait()
        if item.get("type") == "task_result_prompt":
            return item


def _delegate_events(chat_id):
    return [m for m in task_store.get_chat_messages(chat_id)
            if m.get("event_type") == "delegate_result"]


def _assistant_msgs(chat_id):
    return [m for m in task_store.get_chat_messages(chat_id)
            if m.get("role") == "assistant"]


class TestDelegateOutputPreview:
    """The delegate_result bubble payload: bounded, tail-keeping, marked.

    The old silent [:2000] head cut always amputated the worker's final
    summary (the deliverable lives at the END of a lane narration) — the
    2026-09-02 "cut mid-word at 'Linke'" bug."""

    def test_under_cap_unchanged(self):
        assert scheduler._delegate_output_preview("short result") == "short result"

    def test_over_cap_keeps_tail_with_marker(self):
        text = "HEAD-NARRATION " + ("x" * lanes._DELEGATE_PREVIEW_CAP) + " FINAL-SUMMARY"
        preview = scheduler._delegate_output_preview(text)
        assert preview.startswith("… [output truncated")
        assert preview.endswith(" FINAL-SUMMARY")
        assert "HEAD-NARRATION" not in preview
        # bounded: cap + the marker line
        assert len(preview) <= lanes._DELEGATE_PREVIEW_CAP + 120


class TestDelegateDelivery:
    def test_failed_delivery_persists_result_once_no_echo(self, temp_db, monkeypatch):
        _owner()
        task_store.create_chat("chat-x", "user-1", "pa")

        async def _fail(*a, **k):
            return None
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _fail)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _fail)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _fail)

        asyncio.run(owed_deliver(
            "sess-1", "pa", "echo prompt", _task(),
            chat_id="chat-x", output_text="THE RESULT",
        ))

        evts = _delegate_events("chat-x")
        assert len(evts) == 1                       # persisted exactly once
        data = json.loads(evts[0]["event_data"])
        assert data["output_text"] == "THE RESULT"
        assert data["task_id"] == "task-1"          # stable correlation key
        assert _assistant_msgs("chat-x") == []      # no error echo saved

    def test_notify_queue_payload_carries_origin(self, temp_db, monkeypatch):
        """Path 1 (WS connected): the task_result_prompt payload MUST carry the
        delegating session_id + chat_id so the dashboard handler runs the
        synthesis turn on the ORIGINATING chat (chat-scoped server turns) — not
        whatever chat the socket happens to be viewing. Regression guard for the
        contamination fix."""
        from core.session.session_state import _dashboard_notify_queues
        _owner()
        task_store.create_chat("chat-z", "user-1", "pa")
        # push_pump_event (live-only UI nudge) is a safe no-op here — its hook
        # (_push_pump_event_fn) is unset in tests, so it just returns False.
        q: asyncio.Queue = asyncio.Queue()
        _dashboard_notify_queues["sess-z"] = q
        try:
            with _alive_session("sess-z"):
                asyncio.run(owed_deliver(
                    "sess-z", "pa", "echo prompt", _task(),
                    chat_id="chat-z", output_text="THE RESULT",
                ))
            assert not q.empty(), "expected a task_result_prompt on the notify queue"
            payload = _prompt_item(q)
            assert payload["type"] == "task_result_prompt"
            assert payload["session_id"] == "sess-z"   # routes to the right session
            assert payload["chat_id"] == "chat-z"        # routes to the right chat
            assert payload["result_prompt"] == "echo prompt"
            assert "reason" not in payload
        finally:
            _dashboard_notify_queues.pop("sess-z", None)

    def test_notify_queue_payload_carries_the_typed_ending(self, temp_db, monkeypatch):
        from core.events import turn_ending
        from core.session.session_state import _dashboard_notify_queues
        _owner()
        task_store.create_chat("chat-te", "user-1", "pa")
        q: asyncio.Queue = asyncio.Queue()
        _dashboard_notify_queues["sess-te"] = q
        try:
            with _alive_session("sess-te"):
                asyncio.run(owed_deliver(
                    "sess-te", "pa", "echo prompt", _task(),
                    chat_id="chat-te", output_text="half", status="failed",
                    ending=turn_ending.TurnEnding(turn_ending.DECLINED, detail="cyber"),
                ))
            payload = _prompt_item(q)
            assert (payload["reason"], payload["resets_at"]) == ("declined", "")
        finally:
            _dashboard_notify_queues.pop("sess-te", None)

    def test_successful_delivery_persists_result_and_echo(self, temp_db, monkeypatch):
        _owner()
        task_store.create_chat("chat-y", "user-1", "pa")

        async def _ok(*a, **k):
            return "ECHO RESPONSE"

        async def _none(*a, **k):
            return None
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _ok)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _ok)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _none)

        asyncio.run(owed_deliver(
            "sess-2", "pa", "echo prompt", _task(),
            chat_id="chat-y", output_text="THE RESULT",
        ))

        assert len(_delegate_events("chat-y")) == 1   # result persisted once
        echoes = _assistant_msgs("chat-y")
        assert len(echoes) == 1                        # echo saved on real response
        assert echoes[0]["content"] == "ECHO RESPONSE"

    def test_notify_payload_carries_status(self, temp_db, monkeypatch):
        from core.session.session_state import _dashboard_notify_queues
        _owner()
        task_store.create_chat("chat-s", "user-1", "pa")
        q: asyncio.Queue = asyncio.Queue()
        _dashboard_notify_queues["sess-s"] = q
        try:
            with _alive_session("sess-s"):
                asyncio.run(owed_deliver(
                    "sess-s", "pa", "echo prompt", _task(),
                    chat_id="chat-s", output_text="PARTIAL",
                    status="user_interrupted",
                ))
            payload = _prompt_item(q)
            assert payload["status"] == "user_interrupted"
        finally:
            _dashboard_notify_queues.pop("sess-s", None)


    def test_a_wake_never_drives_a_chat_locked_on_a_colleagues_computer(self, temp_db,
                                                                         monkeypatch):
        """The placement lock on the wake door: a delegate result for a person
        whose chat's live session sits on another person's computer does not
        run its echo turn there (no layer is even asked); the next rung meets
        the guard and the wake is kept."""
        from services.remote import chat_move
        _owner()
        task_store.create_chat("chat-lk", "user-1", "pa")
        monkeypatch.setattr(chat_move, "lock_sentence",
                            lambda chat, sub: "This chat is running on Ann's computer.")

        def _no_layer(*a, **k):
            raise AssertionError("a locked chat must not reach a layer")

        import core.session.session_manager as sm
        monkeypatch.setattr(sm, "get_execution_layer", _no_layer)
        out = asyncio.run(delivery._deliver_via_persistent(
            "sess-lk", "pa", "echo prompt", user_sub="user-1", role="editor",
            chat_id="chat-lk"))
        assert out is None


class TestPersistentRungAsksTheChatsEngine:
    """A chat on another engine than its agent's default has its live session
    on that engine: asked of the default, the rung finds nothing alive, the
    next rung gives way to the tracked id, and a wake waits for the chat's
    next turn though the session sat idle."""

    def _layers(self, monkeypatch, *, engine_with_the_session: str):
        from core.session import session_manager
        asked: list[str] = []
        ran: list[tuple] = []

        class _Layer:
            def __init__(self, path):
                self.path = path

            async def is_session_alive(self, sid):
                return self.path == engine_with_the_session

        def _get(agent, execution_path="", **kw):
            path = execution_path or "the-agents-default"
            asked.append(path)
            return _Layer(path)

        async def _pumped(layer, sid, chat_id, agent, prompt, *, person="", source=""):
            ran.append((layer.path, chat_id, person))
            return ""

        monkeypatch.setattr(session_manager, "get_execution_layer", _get)
        monkeypatch.setattr(delivery, "_run_echo_turn_pumped", _pumped)
        monkeypatch.setattr("services.scheduler.wake_session._run_echo_turn_pumped", _pumped)
        return asked, ran

    def test_a_persons_wake_finds_the_session_on_the_chats_engine(self, temp_db, monkeypatch):
        asked, ran = self._layers(monkeypatch, engine_with_the_session="direct-llm")
        task_store.create_chat("chat-eng", "user-1", "pa", execution_path="direct-llm")
        out = asyncio.run(delivery._deliver_via_persistent(
            "sess-eng", "pa", "wake!", user_sub="user-1", role="editor", chat_id="chat-eng"))
        assert out == ""
        assert asked == ["direct-llm"] and ran == [("direct-llm", "chat-eng", "user-1")]

    def test_a_wake_with_no_person_finds_it_too(self, temp_db, monkeypatch):
        asked, ran = self._layers(monkeypatch, engine_with_the_session="direct-llm")
        task_store.create_chat("chat-eng-2", "agent::pa", "pa", execution_path="direct-llm")
        out = asyncio.run(delivery._deliver_via_persistent(
            "sess-eng-2", "pa", "wake!", user_sub=None, role="manager", chat_id="chat-eng-2"))
        assert out == ""
        assert asked == ["direct-llm"] and ran == [("direct-llm", "chat-eng-2", "")]

    def test_a_chat_with_no_engine_of_its_own_asks_the_agents(self, temp_db, monkeypatch):
        asked, ran = self._layers(monkeypatch, engine_with_the_session="direct-llm")
        task_store.create_chat("chat-eng-3", "user-1", "pa")
        out = asyncio.run(delivery._deliver_via_persistent(
            "sess-eng-3", "pa", "wake!", user_sub="user-1", role="editor", chat_id="chat-eng-3"))
        assert out is None and asked == ["the-agents-default"] and ran == []


class TestEchoOffTheLoop:
    def test_echo_row_rides_the_chat_writer(self, temp_db, monkeypatch):
        # The assistant echo is written on the chat's lane,
        # on the DB executor, never with a store call on the event loop.
        import threading

        from core.events import chat_writer
        _owner()
        task_store.create_chat("chat-w1", "user-1", "pa")
        labels: list[str] = []
        real_submit = chat_writer.submit

        def _submit(chat_id, job, *, label=""):
            labels.append(label)
            return real_submit(chat_id, job, label=label)
        monkeypatch.setattr(chat_writer, "submit", _submit)
        threads: list[bool] = []
        real_add = task_store.add_chat_message

        def _add(chat_id, role, content, **kw):
            threads.append(threading.current_thread() is threading.main_thread())
            return real_add(chat_id, role, content, **kw)
        monkeypatch.setattr(task_store, "add_chat_message", _add)

        async def _text(*a, **k):
            return "ECHO RESPONSE"

        async def _none(*a, **k):
            return None
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _text)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _text)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _none)
        asyncio.run(owed_deliver("sess-w1", "pa", "echo prompt", _task(),
                                          chat_id="chat-w1", output_text="R"))
        # The event row too: on the lane, ahead of the echo, off the loop.
        # (the event row is the send's transaction, a job of the lane's own)
        assert labels == ["delegate_result", "delegate_echo"] and threads == [False]
        assert len(_delegate_events("chat-w1")) == 1
        assert [m["content"] for m in _assistant_msgs("chat-w1")] == ["ECHO RESPONSE"]

    def test_a_continuation_wake_row_rides_the_chat_writer(self, temp_db, monkeypatch):
        import threading

        from core.events import chat_writer
        from core.session import session_delivery
        from services.scheduler import firing
        _owner()
        task_store.create_chat("chat-w2", "user-1", "pa")
        labels: list[str] = []
        real_submit = chat_writer.submit

        def _submit(chat_id, job, *, label=""):
            labels.append(label)
            return real_submit(chat_id, job, label=label)
        monkeypatch.setattr(chat_writer, "submit", _submit)
        threads: list[bool] = []
        real_add = task_store.add_chat_message

        def _add(chat_id, role, content, **kw):
            threads.append(threading.current_thread() is threading.main_thread())
            return real_add(chat_id, role, content, **kw)
        monkeypatch.setattr(task_store, "add_chat_message", _add)

        async def _ladder(chat_id, text, **kw):
            kw["persist_event"](chat_id)
            return session_delivery.DeliveryOutcome("pty", chat_id=chat_id)
        monkeypatch.setattr(session_delivery, "deliver_prompt", _ladder)
        cont = TaskDefinition(id="cont-w2", name="later", agent="pa", prompt="CHECK BACK",
                              scope="user", created_by="user-1", target_chat_id="chat-w2")
        asyncio.run(firing._fire_continuation(cont))
        assert labels[0] == "schedule_wake" and threads == [False]
        assert [m["event_type"] for m in task_store.get_chat_messages("chat-w2")] == ["schedule_wake"]
        # The coalescing cursor already counts the wake's own row.
        last = task_store.get_last_chat_message_id("chat-w2")
        assert firing._continuation_cursors["chat-w2"] == last
        firing._continuation_cursors.pop("chat-w2", None)


def _grant(sub: str, agent: str, role: str) -> None:
    from storage.agents import agent_store
    from storage.identity import db_users
    if not agent_store.get_agent(agent):
        agent_store.create_agent(agent, agent.upper(), collaborative=True, default_scope="user")
    db_users.add_user_agent(sub, agent, role, "user-admin")


def _revoke(sub: str, agent: str) -> None:
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("DELETE FROM user_agents WHERE sub=%s AND agent=%s", (sub, agent))
        conn.commit()


def _owner(sub: str = "user-1", agent: str = "pa") -> None:
    """The chat's owner as a person holding the agent: a person's own chat
    is woken as them, and only while they hold it."""
    from datetime import datetime, timezone

    from storage.pg import get_conn
    now = datetime.now(timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO users (sub, email, name, role, created_at, last_login) "
            "VALUES (%s, %s, %s, 'member', %s, %s) ON CONFLICT DO NOTHING",
            (sub, f"{sub}@test.com", sub, now, now))
        conn.commit()
    _grant(sub, agent, "editor")


def _user_task(created_by: str) -> TaskDefinition:
    return TaskDefinition(id="task-u1", name="sub", agent="worker", prompt="p",
                          scope="user", created_by=created_by)


class TestStandingGate:
    """A user-scope delegate result warms the delegating
    chat only for a person who still holds the agent."""

    def _spy_rungs(self, monkeypatch, *, answer=None, during=None):
        calls: list[dict] = []

        async def _rung(sid, agent, text, **kw):
            calls.append(kw)
            if during is not None:
                during()
            return answer
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _rung)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _rung)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _rung)
        return calls

    def test_user_scope_result_for_a_person_without_the_agent_persists_event_only(
            self, temp_db, monkeypatch):
        from core.session.session_state import _dashboard_notify_queues
        _grant("user-viewer", "pa", "contributor")
        _revoke("user-viewer", "pa")
        task_store.create_chat("chat-g1", "user-viewer", "pa")
        calls = self._spy_rungs(monkeypatch)
        q: asyncio.Queue = asyncio.Queue()
        _dashboard_notify_queues["sess-bystander-g1"] = q
        try:
            asyncio.run(owed_deliver("sess-g1", "pa", "RESULT", _user_task("user-viewer"),
                                              chat_id="chat-g1", output_text="OUT"))
        finally:
            _dashboard_notify_queues.pop("sess-bystander-g1", None)
        assert calls == []                                        # nothing warmed
        assert len(_delegate_events("chat-g1")) == 1              # the result is kept
        frames = [f for f in (q.get_nowait() for _ in range(q.qsize()))
                  if f.get("type") == "chat_ui_frame"]
        assert frames and frames[0]["frame"]["type"] == "delegate_result"
        assert task_store.claim_pending_delegate_wake("chat-g1") == []

    def test_user_scope_result_for_a_person_with_the_agent_delivers_at_the_row_role(
            self, temp_db, monkeypatch):
        _grant("user-viewer", "pa", "contributor")
        task_store.create_chat("chat-g2", "user-viewer", "pa")
        calls = self._spy_rungs(monkeypatch, answer="")
        asyncio.run(owed_deliver("sess-g2", "pa", "RESULT", _user_task("user-viewer"),
                                          chat_id="chat-g2", output_text="OUT"))
        assert calls and calls[0]["user_sub"] == "user-viewer"
        assert calls[0]["role"] == "contributor"

    def test_agent_scope_result_wakes_a_persons_chat_as_its_owner(self, temp_db, monkeypatch):
        # The chat decides, not the worker's scope: a person's own chat runs
        # as them, in their tree, at their row, and only while they hold the
        # agent.
        task_store.create_chat("chat-g3", "user-viewer", "pa")
        task = TaskDefinition(id="task-a1", name="sub", agent="worker", prompt="p",
                              scope="agent", created_by="user-viewer")
        calls = self._spy_rungs(monkeypatch, answer="")
        asyncio.run(owed_deliver("sess-g3", "pa", "RESULT", task,
                                          chat_id="chat-g3", output_text="OUT"))
        assert calls == []                                        # holds no agent yet
        _grant("user-viewer", "pa", "contributor")
        asyncio.run(owed_deliver("sess-g3", "pa", "RESULT", task,
                                          chat_id="chat-g3", output_text="OUT"))
        assert calls and calls[0]["user_sub"] == "user-viewer"
        assert calls[0]["role"] == "contributor"

    def test_agent_scope_result_into_a_task_chat_is_not_gated(self, temp_db, monkeypatch):
        # The agent's own chats keep the agent identity, at the role its
        # maker has now.
        _grant("user-viewer", "pa", "editor")
        task_store.create_chat("chat-g6", "task::pa", "pa")
        calls = self._spy_rungs(monkeypatch, answer="")
        task = TaskDefinition(id="task-a2", name="sub", agent="worker", prompt="p",
                              scope="agent", created_by="user-viewer")
        asyncio.run(owed_deliver("sess-g6", "pa", "RESULT", task,
                                          chat_id="chat-g6", output_text="OUT"))
        assert calls and calls[0]["user_sub"] is None and calls[0]["role"] == "editor"

    def test_admin_without_a_row_is_delivered(self, temp_db, monkeypatch):
        task_store.create_chat("chat-g4", "user-admin", "pa")
        calls = self._spy_rungs(monkeypatch, answer="")
        asyncio.run(owed_deliver("sess-g4", "pa", "RESULT", _user_task("user-admin"),
                                          chat_id="chat-g4", output_text="OUT"))
        assert calls and calls[0]["user_sub"] == "user-admin"
        assert calls[0]["role"] == "admin"                        # the role the dashboard reads

    def test_no_durable_wake_for_a_person_who_lost_the_agent_meanwhile(
            self, temp_db, monkeypatch):
        _grant("user-viewer", "pa", "contributor")
        task_store.create_chat("chat-g5", "user-viewer", "pa")
        calls = self._spy_rungs(monkeypatch, during=lambda: _revoke("user-viewer", "pa"))
        asyncio.run(owed_deliver("sess-g5", "pa", "RESULT", _user_task("user-viewer"),
                                          chat_id="chat-g5", output_text="OUT"))
        assert calls                                              # delivery was tried
        assert task_store.claim_pending_delegate_wake("chat-g5") == []


class TestLaneCollection:
    """Cursor-based lane collection: assistant turns verbatim, user rows as
    [User interjected], the run's own driven prompt excluded."""

    def test_collects_after_cursor_with_interjections(self, temp_db):
        task_store.create_chat("lane-1", "user-1", "pa")
        task_store.add_chat_message("lane-1", "assistant", "OLD ROUND")
        cursor = task_store.get_last_chat_message_id("lane-1")
        own = task_store.add_chat_message("lane-1", "user", "do the work")
        task_store.add_chat_message("lane-1", "assistant", "part one")
        task_store.add_chat_message("lane-1", "user", "actually focus on X")
        task_store.add_chat_message("lane-1", "assistant", "part two")

        out = scheduler._collect_lane_output_since("lane-1", cursor, own, "do the work").text
        assert "OLD ROUND" not in out
        assert "do the work" not in out
        assert out == "part one\n\n[User interjected]: actually focus on X\n\npart two"

    def test_own_prompt_excluded_by_content_match(self, temp_db):
        # Interactive runs: the tailer backfills the driven prompt as a user
        # row — no row id to skip, so the first content match is consumed.
        task_store.create_chat("lane-2", "user-1", "pa")
        task_store.add_chat_message("lane-2", "user", "do the work")
        task_store.add_chat_message("lane-2", "assistant", "answer")
        task_store.add_chat_message("lane-2", "user", "do the work")  # user echoing

        out = scheduler._collect_lane_output_since("lane-2", 0, 0, "do the work").text
        assert out == "answer\n\n[User interjected]: do the work"

    def test_own_prompt_matched_through_the_terminals_paste_wrapper(self, temp_db):
        # The Claude TUI journals a multi-line injected prompt wrapped as
        # pasted content, with its whitespace re-flowed: still the run's own
        # prompt, never an interjection.
        task_store.create_chat("lane-3", "user-1", "pa")
        task_store.add_chat_message(
            "lane-3", "user",
            '  <pasted_content id="adda"> [DELEGATED_WORK] do the\n  work\n'
            'please </pasted_content id="adda">',
        )
        task_store.add_chat_message("lane-3", "assistant", "borrowed")

        out = scheduler._collect_lane_output_since(
            "lane-3", 0, 0, "[DELEGATED_WORK] do the work\nplease").text
        assert out == "borrowed"


    def test_own_prompt_matched_through_the_runs_preludes(self, temp_db):
        # An interactive run's first prompt carries the time and
        # parallel-activity lines; the transcript keeps them, the caller
        # holds the raw prompt. A satellite single-lines a Codex launch
        # prompt, so the lines may end in spaces.
        parallel = ("[Parallel activity — for awareness only, no action needed: "
                    "background tasks running: 'Inbox' (dyn-1). Check one only if your "
                    "work depends on it (peek_session / get_task_result).]")
        stamp = "[Current time: Friday, October 09, 2026 06:00 (6:00 AM) UTC (UTC+00:00)]"
        task_store.create_chat("lane-4", "user-1", "pa")
        task_store.add_chat_message("lane-4", "user", f"{stamp}\n\n{parallel}\n\ndo the work")
        task_store.add_chat_message("lane-4", "assistant", "answer")
        task_store.create_chat("lane-5", "user-1", "pa")
        task_store.add_chat_message("lane-5", "user", f"{stamp} {parallel} do the work")
        task_store.add_chat_message("lane-5", "assistant", "answer")

        # A multi-line prompt reaches the Claude TUI as a paste, journaled
        # wrapped (with whitespace before the preludes).
        task_store.create_chat("lane-6", "user-1", "pa")
        task_store.add_chat_message(
            "lane-6", "user",
            f'  <pasted_content id="b1"> {stamp} {parallel} do the\n  work\nplease '
            '</pasted_content id="b1">')
        task_store.add_chat_message("lane-6", "assistant", "answer")

        for chat in ("lane-4", "lane-5"):
            assert scheduler._collect_lane_output_since(chat, 0, 0, "do the work").text == "answer"
        assert scheduler._collect_lane_output_since(
            "lane-6", 0, 0, "do the work\nplease").text == "answer"

    def test_the_platforms_rows_are_not_a_persons(self, temp_db):
        # A delegated task's or steer's row carries the agent it came from:
        # never "[User interjected]", never "a person wrote after the turn".
        # A person's row keeps counting, attachment meta or not.
        task_store.create_chat("lane-7", "user-1", "pa")
        task_store.add_chat_message("lane-7", "assistant", "OLD ROUND")
        cursor = task_store.get_last_chat_message_id("lane-7")
        meta = json.dumps(lanes.prompt_row_meta("boss", "pa"))
        own = task_store.add_chat_message("lane-7", "user", "do the work", event_data=meta)
        task_store.add_chat_message("lane-7", "assistant", "part one")
        task_store.add_chat_message("lane-7", "user", "also the docs", event_data=meta)
        task_store.add_chat_message("lane-7", "user", "and hurry",
                                    event_data=json.dumps({"images": [{"name": "p.png"}]}))
        task_store.add_chat_message("lane-7", "assistant", "part two")
        out = scheduler._collect_lane_output_since("lane-7", cursor, own, "do the work").text
        assert out == "part one\n\n[User interjected]: and hurry\n\npart two"
        assert lanes.user_rows_after("lane-7", cursor) is True

        task_store.create_chat("lane-8", "user-1", "pa")
        task_store.add_chat_message("lane-8", "assistant", "OLD ROUND")
        c8 = task_store.get_last_chat_message_id("lane-8")
        task_store.add_chat_message("lane-8", "user", "also the docs", event_data=meta)
        assert lanes.user_rows_after("lane-8", c8) is False

    def test_a_persons_identical_row_is_kept_once_the_run_wrote_its_own(self, temp_db):
        task_store.create_chat("lane-9", "user-1", "pa")
        own = task_store.add_chat_message(
            "lane-9", "user", "do the work",
            event_data=json.dumps(lanes.prompt_row_meta("boss", "pa")))
        task_store.add_chat_message("lane-9", "assistant", "answer")
        task_store.add_chat_message("lane-9", "user", "do the work")     # a person echoing
        assert scheduler._collect_lane_output_since("lane-9", 0, own, "do the work").text == (
            "answer\n\n[User interjected]: do the work")

    def test_prompt_row_meta_names_the_agent_and_the_badge(self, temp_db):
        assert lanes.prompt_row_meta("boss", "pa") == {
            "agent_slug": "boss", "agent_display_name": "boss", "agent_color": "",
            "badge": "delegated by"}
        assert lanes.prompt_row_meta("", "pa") == {
            "agent_slug": "pa", "agent_display_name": "pa", "agent_color": "",
            "badge": "task prompt"}
        _owner()
        assert lanes.prompt_row_meta(None, "pa")["agent_display_name"] == "PA"


class TestLaneQuiescence:
    def test_quiet_lane_returns_immediately(self, temp_db):
        import time as _time
        t0 = _time.monotonic()
        asyncio.run(scheduler._await_lane_quiescence("no-such-chat"))
        assert _time.monotonic() - t0 < bound(0.5)

    def test_waits_for_active_pump_then_settles(self, temp_db):
        from core.events.stream_pump import _active_pumps

        class _FakePump:
            is_done = False

        pump = _FakePump()
        _active_pumps["lane-q"] = pump

        async def _run():
            async def _finish_soon():
                await asyncio.sleep(1.2)
                pump.is_done = True
                del _active_pumps["lane-q"]
            asyncio.get_running_loop().create_task(_finish_soon())
            await scheduler._await_lane_quiescence("lane-q", settle_seconds=0.5,
                                                   ceiling_seconds=10.0)

        import time as _time
        t0 = _time.monotonic()
        try:
            asyncio.run(_run())
        finally:
            _active_pumps.pop("lane-q", None)
        elapsed = _time.monotonic() - t0
        assert 1.2 <= elapsed < 8.0  # waited for the pump, then settled

    def test_a_message_waiting_in_the_chats_queue_keeps_the_lane_busy(self, temp_db):
        """A turn that ended with a message still waiting in the chat's
        queue, whose author a delivery can run it as: it goes out as the
        lane's next turn, so the lane waits."""
        from types import SimpleNamespace

        from core.events import input_queue
        from core.events.common_events import TurnInput

        q = input_queue.get("lane-l")
        q.items.append(input_queue.QueuedInput(
            queue_id="q-1", chat_id="lane-l", author_sub="user-admin",
            item=TurnInput("typed as the turn ended"),
            conn=SimpleNamespace(_closed_by_revalidation=False)))

        async def _run():
            async def _delivered():
                await asyncio.sleep(1.2)
                q.items.clear()
            asyncio.get_running_loop().create_task(_delivered())
            await scheduler._await_lane_quiescence("lane-l", settle_seconds=0.5,
                                                   ceiling_seconds=10.0)

        import time as _time
        t0 = _time.monotonic()
        try:
            asyncio.run(_run())
        finally:
            input_queue._registry.pop("lane-l", None)
        assert _time.monotonic() - t0 >= 1.2

    def test_ceiling_bounds_a_stuck_lane(self, temp_db):
        from core.events.stream_pump import _active_pumps

        class _StuckPump:
            is_done = False

        _active_pumps["lane-c"] = _StuckPump()
        try:
            asyncio.run(scheduler._await_lane_quiescence(
                "lane-c", ceiling_seconds=2.0))
        finally:
            _active_pumps.pop("lane-c", None)


class TestLaneFinalization:
    """_deliver_task_result with worker_chat_id: quiescence → abort re-check →
    cursor re-collection, then the template substitution incl. {{chat_id}}."""

    def _lane_task(self, chat_id: str) -> TaskDefinition:
        return TaskDefinition(
            id="dyn-lane1", name="lane", agent="pa", prompt="do the work",
            scope="agent", target_chat_id=chat_id or None,
            on_complete_agent="pa",
            on_complete_prompt="s={{status}} chat={{chat_id}} out={{output}}",
            on_complete_session_id="sess-lane",
        )

    def _deliver(self, monkeypatch, task, status, output, **lane_kw):
        captured: dict = {}
        done = asyncio.Event()

        async def _fake_do_deliver(session_id, agent, result_prompt, t, **kw):
            captured.update(kw, result_prompt=result_prompt)
            done.set()

        monkeypatch.setattr(delivery, "_do_deliver", _fake_do_deliver)

        async def _run():
            await owed_result(task, status, output, **lane_kw)
            await asyncio.wait_for(done.wait(), timeout=5)

        asyncio.run(_run())
        return captured

    def test_recollects_and_substitutes_chat_id(self, temp_db, monkeypatch):
        task_store.create_chat("lane-f1", "user-1", "pa")
        cursor = task_store.get_last_chat_message_id("lane-f1")
        own = task_store.add_chat_message("lane-f1", "user", "do the work")
        task_store.add_chat_message("lane-f1", "assistant", "the answer")
        task_store.add_chat_message("lane-f1", "user", "also check Y")

        got = self._deliver(
            monkeypatch, self._lane_task("lane-f1"), "completed", "stale",
            worker_chat_id="lane-f1", output_cursor=cursor,
            prompt_row_id=own, prompt_text="do the work",
        )
        assert got["status"] == "completed"
        assert got["output_text"] == "the answer\n\n[User interjected]: also check Y"
        assert "chat=lane-f1" in got["result_prompt"]
        assert "s=completed" in got["result_prompt"]

    def test_abort_flag_flips_status_to_user_interrupted(self, temp_db, monkeypatch):
        task_store.create_chat("lane-f2", "user-1", "pa")
        task_store.update_chat("lane-f2", last_turn_aborted=True)
        task_store.add_chat_message("lane-f2", "assistant", "partial")

        got = self._deliver(
            monkeypatch, self._lane_task("lane-f2"), "completed", "",
            worker_chat_id="lane-f2",
        )
        assert got["status"] == "user_interrupted"
        assert got["output_text"] == "partial"
        assert "s=user_interrupted" in got["result_prompt"]

    def test_a_run_the_engine_ended_stays_failed(self, temp_db, monkeypatch):
        # A typed ending (exited, silent, lost) stamps the abort flag for the
        # next turn's context; the run it failed is delivered failed, not
        # as stopped by a person.
        task_store.create_chat("lane-f3", "user-1", "pa")
        task_store.update_chat("lane-f3", last_turn_aborted=True)
        task_store.add_chat_message("lane-f3", "assistant", "partial")

        got = self._deliver(
            monkeypatch, self._lane_task("lane-f3"), "failed", "",
            worker_chat_id="lane-f3",
        )
        assert got["status"] == "failed"
        assert "s=failed" in got["result_prompt"]

    def test_a_failed_run_carries_only_its_own_check_verdict(self, temp_db, monkeypatch):
        # A reused worker chat: an earlier run's failing verdict must not
        # ride a later run that failed for another reason.
        from storage.checks import db_checks
        task_store.create_chat("lane-f3", "user-1", "pa")
        db_checks.insert_verdict(
            agent="pa", owner="", check_name="answer", section="schema", status="fail",
            passed=False, score=None, findings=[], summary="no json", reason="",
            session_id="s", chat_id="lane-f3", run_id="", judge_run_id="",
            user_sub="user-1", round_no=1, ran_on="local", engine="", model="",
            cost_usd=0.0, duration_ms=1, script_sha256="")
        later = self._deliver(
            monkeypatch, self._lane_task("lane-f3"), "failed", "boom",
            worker_chat_id="lane-f3", run_started_at="2999-01-01T00:00:00+00:00",
        )
        assert later["verdict"] is None
        assert "did not pass" not in later["result_prompt"]
        same = self._deliver(
            monkeypatch, self._lane_task("lane-f3"), "failed", "boom",
            worker_chat_id="lane-f3", run_started_at="2000-01-01T00:00:00+00:00",
        )
        assert same["verdict"]["check"] == "answer"

    def test_no_lane_kwargs_delivers_unchanged(self, temp_db, monkeypatch):
        got = self._deliver(
            monkeypatch, self._lane_task(""), "failed", "boom",
        )
        assert got["status"] == "failed"
        assert got["output_text"] == "boom"
        assert "chat= " in got["result_prompt"]  # substitutes to empty


class TestUserCancelStamping:
    def test_cancel_run_stamps_user_cancelled(self, temp_db):
        async def _run():
            async def _sleeper():
                await asyncio.sleep(30)
            t = asyncio.get_running_loop().create_task(_sleeper())
            scheduler._running_tasks["run-uc1"] = t
            try:
                assert await scheduler.cancel_run("run-uc1") is True
                assert "run-uc1" in scheduler._user_cancelled_runs
            finally:
                scheduler._running_tasks.pop("run-uc1", None)
                scheduler._user_cancelled_runs.discard("run-uc1")
                t.cancel()

        asyncio.run(_run())

    def test_interactive_death_carries_had_viewer(self):
        exc = scheduler._InteractiveSessionDied("dead", had_viewer=True)
        assert exc.had_viewer is True
        assert isinstance(exc, RuntimeError)


class TestPlatformCancelStamping:
    """Platform-initiated interrupts must be distinguishable from user
    cancels on the runs page: failed + reason vs cancelled."""

    def test_platform_cancel_run_notes_reason_not_user(self, temp_db):
        async def _run():
            async def _sleeper():
                await asyncio.sleep(30)
            t = asyncio.get_running_loop().create_task(_sleeper())
            scheduler._running_tasks["run-pc1"] = t
            try:
                assert scheduler.platform_cancel_run(
                    "run-pc1", "reaped by platform: stalled") is True
                assert scheduler._platform_interrupts["run-pc1"] == (
                    "reaped by platform: stalled")
                assert "run-pc1" not in scheduler._user_cancelled_runs
            finally:
                scheduler._running_tasks.pop("run-pc1", None)
                scheduler._platform_interrupts.pop("run-pc1", None)
                t.cancel()
        asyncio.run(_run())

    def test_platform_cancel_run_without_task_returns_false(self, temp_db):
        assert scheduler.platform_cancel_run("run-none", "why") is False
        assert "run-none" not in scheduler._platform_interrupts


class TestOneshotSecurityContext:
    """A one-shot resume rebuilds the session's SecurityContext — close/reap
    dropped the persisted one, and without a rebuilt context every hook of the
    callback turn fail-closes with "Session is no longer active"."""

    def test_oneshot_config_carries_security_context(self, temp_db, monkeypatch):
        import config
        from storage.agents import agent_store
        agent_store.create_agent("pa", "PA", collaborative=True,
                                 default_scope="user")

        captured: dict = {}

        class _FakeLayer:
            async def prepare_resume(self, _sid):
                return None

            async def can_resume_session(self, sid, agent_name="", username="", external_home=""):
                return ResumeVerdict.RESUMABLE

            async def start_session(self, sid, cfg):
                captured["cfg"] = cfg

            def session_lock(self, sid):
                class _Lock:
                    async def __aenter__(self):
                        return None

                    async def __aexit__(self, *a):
                        return False
                return _Lock()

            async def send_message(self, sid, prompt):
                from core.events.common_events import TEXT, CommonEvent
                yield CommonEvent(type=TEXT, data={"content": "ok"})

        from core.session import session_manager
        monkeypatch.setattr(session_manager, "get_execution_layer",
                            lambda *a, **k: _FakeLayer())
        from services.mcp import mcp_registry
        monkeypatch.setattr(mcp_registry, "build_session_mcp_config",
                            lambda *a, **k: (None, {}, [], {}, []))
        # The model the agent's engine runs: the session never starts without one.
        monkeypatch.setattr(config, "get_cli_model", lambda agent, layer=None: "claude-test-1")
        # The platform's place is served by a compute machine: the one-shot
        # is built on it.
        serve(monkeypatch)

        out = asyncio.run(scheduler._deliver_via_oneshot(
            "11111111-2222-3333-4444-555555555555", "pa", "result!",
            user_sub=None, role="manager", **WAKE,
        ))
        assert out == "ok"
        cfg = captured["cfg"]
        assert cfg.resume is True
        ctx = cfg.security_context
        assert ctx is not None
        assert ctx.agent == "pa"
        assert ctx.role == "manager"
        # The chat's place stays the platform's; the session runs on the machine.
        assert cfg.execution_target == placement.LOCAL
        assert (ctx.placement.kind, ctx.placement.machine_id) == (placement.KIND_COMPUTE, COMPUTE["id"])


class TestTaskStallWatchdog:
    """_watch_task_pump — the headless-turn backstop. A wedged turn used to
    hold the run "generating" forever (recovery only fired when a user
    re-opened the chat)."""

    class _FakePump:
        def __init__(self, task, producer):
            self._task = task
            self.producer = producer
            self.aborted = False
            self.has_viewers = False
            self.event_queue = asyncio.Queue()

        def lost_ending(self):
            """The ``lost`` ending the reap put ahead of its abort, or None."""
            from core.events import turn_ending
            if self.event_queue.empty():
                return None
            return turn_ending.from_dict(self.event_queue.get_nowait().data.get("ending"))

        def abort(self):
            self.aborted = True
            self._task.cancel()

    class _FakeLayer:
        def __init__(self, idle=None, severed=False, dead=False):
            self.idle = idle
            self.severed = severed
            self.dead = dead
            self.prepared = False

        def remote_stream_severed(self, sid):
            return self.severed

        def session_idle_seconds(self, sid):
            return self.idle

        async def probe_session_process_dead(self, sid):
            return self.dead

        async def prepare_resume(self, sid):
            self.prepared = True

    def _run(self, coro):
        return asyncio.run(coro)

    def test_a_prompt_parked_with_nobody_viewing_is_told_once(self, monkeypatch):
        """A woken turn whose next step waits on a person while nobody views
        the chat calls ``on_parked`` once; a viewer on the pump spares it."""
        from core.session import session_state
        monkeypatch.setattr(lanes, "_WATCHDOG_SLICE_S", 0.02)
        monkeypatch.setattr(session_state, "has_pending_prompt", lambda sid: True)

        async def _go(viewers):
            hang = asyncio.get_event_loop().create_future()
            producer = asyncio.get_event_loop().create_future()
            pump = self._FakePump(asyncio.ensure_future(hang), producer)
            pump.has_viewers = viewers
            told: list[str] = []

            async def _parked():
                told.append("told")

            async def _finish():
                await asyncio.sleep(0.12)
                hang.set_result(None)
            finisher = asyncio.ensure_future(_finish())
            await scheduler._watch_task_pump(
                self._FakeLayer(idle=1.0), pump, "run-p", "chat-p", "s" * 8,
                on_parked=_parked)
            await finisher
            return told

        assert self._run(_go(False)) == ["told"]
        assert self._run(_go(True)) == []

    def test_healthy_completion_passes_through(self, monkeypatch):
        monkeypatch.setattr(lanes, "_WATCHDOG_SLICE_S", 0.05)

        async def _go():
            turn = asyncio.create_task(asyncio.sleep(0.01))
            producer = asyncio.create_task(asyncio.sleep(0.01))
            pump = self._FakePump(turn, producer)
            await scheduler._watch_task_pump(
                self._FakeLayer(), pump, "run-w1", "task-run-w1", "s" * 8)
            assert not pump.aborted

        self._run(_go())

    def test_alive_process_below_ceiling_keeps_leash(self, monkeypatch):
        monkeypatch.setattr(lanes, "_WATCHDOG_SLICE_S", 0.02)
        monkeypatch.setattr(lanes, "_STALL_PROBE_SECS", 0.0)

        async def _go():
            hang = asyncio.get_event_loop().create_future()
            producer = asyncio.get_event_loop().create_future()
            pump = self._FakePump(asyncio.ensure_future(hang), producer)
            # Idle past the probe threshold but process alive → no reap; let
            # the turn finish on the third slice.
            layer = self._FakeLayer(idle=10.0, dead=False)

            async def _finish():
                await asyncio.sleep(0.07)
                hang.set_result(None)

            fin = asyncio.create_task(_finish())
            await scheduler._watch_task_pump(
                layer, pump, "run-w2", "task-run-w2", "s" * 8)
            await fin
            assert not pump.aborted

        self._run(_go())

    def test_hard_stale_turn_is_reaped(self, monkeypatch):
        monkeypatch.setattr(lanes, "_WATCHDOG_SLICE_S", 0.02)
        import config as _config
        monkeypatch.setattr(_config, "CLAUDE_TIMEOUT", 5)

        async def _go():
            hang = asyncio.get_event_loop().create_future()
            producer = asyncio.get_event_loop().create_future()
            pump = self._FakePump(asyncio.ensure_future(hang), producer)
            layer = self._FakeLayer(idle=99.0, dead=False)
            try:
                await scheduler._watch_task_pump(
                    layer, pump, "run-w3", "task-run-w3", "s" * 8)
            except scheduler._TaskTurnStalled as e:
                assert str(e) == lanes.RUN_STALLED
            else:
                raise AssertionError("expected _TaskTurnStalled")
            assert pump.aborted
            ending = pump.lost_ending()
            assert ending.reason == "lost" and "hard ceiling" in ending.detail
            assert layer.prepared

        self._run(_go())

    def test_a_turn_waiting_on_a_person_outlives_the_ceiling(self, monkeypatch):
        """A permission card or a question parked on the run: silence by
        design, bounded by the prompt's own wait, never the turn ceiling."""
        monkeypatch.setattr(lanes, "_WATCHDOG_SLICE_S", 0.02)
        import config as _config
        from core.session import session_state
        monkeypatch.setattr(_config, "CLAUDE_TIMEOUT", 5)
        monkeypatch.setattr(session_state, "has_pending_prompt", lambda sid: True)

        async def _go():
            hang = asyncio.get_event_loop().create_future()
            producer = asyncio.get_event_loop().create_future()
            pump = self._FakePump(asyncio.ensure_future(hang), producer)
            layer = self._FakeLayer(idle=99.0, dead=False)

            async def _finish():
                await asyncio.sleep(0.07)
                hang.set_result(None)

            fin = asyncio.create_task(_finish())
            await scheduler._watch_task_pump(
                layer, pump, "run-w5", "task-run-w5", "s" * 8)
            await fin
            assert not pump.aborted

        self._run(_go())

    def test_dead_process_past_probe_is_reaped(self, monkeypatch):
        monkeypatch.setattr(lanes, "_WATCHDOG_SLICE_S", 0.02)
        monkeypatch.setattr(lanes, "_STALL_PROBE_SECS", 0.0)

        async def _go():
            hang = asyncio.get_event_loop().create_future()
            producer = asyncio.get_event_loop().create_future()
            pump = self._FakePump(asyncio.ensure_future(hang), producer)
            layer = self._FakeLayer(idle=10.0, dead=True)
            try:
                await scheduler._watch_task_pump(
                    layer, pump, "run-w4", "task-run-w4", "s" * 8)
            except scheduler._TaskTurnStalled as e:
                assert str(e) == lanes.RUN_STALLED
            else:
                raise AssertionError("expected _TaskTurnStalled")
            assert pump.aborted
            ending = pump.lost_ending()
            assert ending.reason == "lost" and "process dead" in ending.detail

        self._run(_go())


class TestInterruptDeferral:
    """A user interrupt defers the callback: no first-probe fast path, a long
    settle window, delivery only once the lane is genuinely quiet."""

    def test_interrupt_skips_fast_path_waits_settle(self, temp_db):
        import time as _time
        t0 = _time.monotonic()
        asyncio.run(scheduler._await_lane_quiescence(
            "no-such-chat", settle_seconds=0.4, ceiling_seconds=5.0,
            immediate_quiet_ok=False,
        ))
        assert _time.monotonic() - t0 >= 0.4

    def test_interrupt_defers_until_lane_quiet(self, temp_db):
        from core.events.stream_pump import _active_pumps

        class _FakePump:
            is_done = False

        pump = _FakePump()
        _active_pumps["lane-i"] = pump

        async def _run():
            async def _user_round_ends():
                await asyncio.sleep(1.2)
                pump.is_done = True
                del _active_pumps["lane-i"]
            asyncio.get_running_loop().create_task(_user_round_ends())
            await scheduler._await_lane_quiescence(
                "lane-i", settle_seconds=0.3, ceiling_seconds=10.0,
                immediate_quiet_ok=False,
            )

        import time as _time
        t0 = _time.monotonic()
        try:
            asyncio.run(_run())
        finally:
            _active_pumps.pop("lane-i", None)
        assert _time.monotonic() - t0 >= 1.5  # waited out the user round + settle

    def test_finalization_uses_deferral_params_for_interrupts(self, temp_db, monkeypatch):
        task_store.create_chat("lane-i2", "user-1", "pa")
        task_store.add_chat_message("lane-i2", "assistant", "partial work")
        task_store.add_chat_message("lane-i2", "user", "actually do X instead")
        task_store.add_chat_message("lane-i2", "assistant", "did X")

        waited: dict = {}

        async def _fake_quiescence(chat_id, **kw):
            waited.update(kw, chat_id=chat_id)

        monkeypatch.setattr(lanes, "_await_lane_quiescence", _fake_quiescence)

        captured: dict = {}
        done = asyncio.Event()

        async def _fake_do_deliver(session_id, agent, result_prompt, t, **kw):
            captured.update(kw, result_prompt=result_prompt)
            done.set()

        monkeypatch.setattr(delivery, "_do_deliver", _fake_do_deliver)

        task = TaskDefinition(
            id="dyn-i2", name="lane", agent="pa", prompt="p", scope="agent",
            target_chat_id="lane-i2", on_complete_agent="pa",
            on_complete_prompt="s={{status}} out={{output}}",
            on_complete_session_id="sess-i2",
        )

        async def _run():
            await owed_result(
                task, "user_interrupted", "", worker_chat_id="lane-i2",
            )
            await asyncio.wait_for(done.wait(), timeout=5)

        asyncio.run(_run())
        assert waited["immediate_quiet_ok"] is False
        assert waited["settle_seconds"] == 120.0
        # The deferred callback carries the interjection AND the reply to it.
        assert "[User interjected]: actually do X instead" in captured["output_text"]
        assert "did X" in captured["output_text"]
        assert "s=user_interrupted" in captured["result_prompt"]

    @pytest.mark.parametrize("quiescence_raises", [False, True])
    def test_the_worker_chat_owes_its_report_until_the_collection(
            self, temp_db, monkeypatch, quiescence_raises):
        """From the delivery's start until the lane's output is collected, a
        turn the platform drives into the worker chat keeps the task producer
        (its background work's review must land in the report); the hold is
        gone before the callback is delivered, a failed finalization too."""
        task_store.create_chat("lane-h", "user-1", "pa")
        seen: dict = {}

        async def _fake_quiescence(chat_id, **kw):
            seen["during"] = lanes.report_pending(chat_id, "")
            if quiescence_raises:
                raise RuntimeError("quiescence failed")

        monkeypatch.setattr(lanes, "_await_lane_quiescence", _fake_quiescence)
        done = asyncio.Event()

        async def _fake_do_deliver(session_id, agent, result_prompt, t, **kw):
            seen["at_delivery"] = lanes.report_pending("lane-h", "")
            done.set()

        monkeypatch.setattr(delivery, "_do_deliver", _fake_do_deliver)
        task = TaskDefinition(
            id="dyn-h", name="lane", agent="pa", prompt="p", scope="agent",
            target_chat_id="lane-h", on_complete_agent="pa",
            on_complete_prompt="s={{status}} out={{output}}",
            on_complete_session_id="sess-h",
        )

        async def _run():
            await owed_result(
                task, "completed", "the report", worker_chat_id="lane-h")
            seen["after_schedule"] = lanes.report_pending("lane-h", "")
            await asyncio.wait_for(done.wait(), timeout=5)

        asyncio.run(_run())
        assert seen == {"after_schedule": True, "during": True, "at_delivery": False}
        assert "lane-h" not in lanes._report_holds


def test_touch_chat_bumps_sidebar_recency(temp_db):
    task_store.create_chat("touch-1", "user-1", "pa")
    before = task_store.get_chat("touch-1")["updated_at"]
    import time as _time
    _time.sleep(0.01)
    task_store.touch_chat("touch-1")
    after = task_store.get_chat("touch-1")["updated_at"]
    assert after > before


class _FakeEchoLayer:
    """Minimal layer for a pump-driven echo turn: one TEXT+DONE turn, quiet
    watchdog probes."""

    def __init__(self, text_parts=("PUMPED ", "ECHO")):
        self._text_parts = text_parts
        self._locks: dict = {}

    def session_lock(self, sid):
        return self._locks.setdefault(sid, asyncio.Lock())

    async def send_message(self, sid, prompt, settle_after_result=None):
        from core.events.common_events import DONE, TEXT, CommonEvent
        for part in self._text_parts:
            yield CommonEvent(type=TEXT, data={"content": part})
        yield CommonEvent(type=DONE, data={})

    def remote_stream_severed(self, sid):
        return False

    def session_idle_seconds(self, sid):
        return 0.0

    async def probe_session_process_dead(self, sid):
        return False

    async def wait_for_bg_subagents(self, sid, timeout=120.0):
        return

    async def drain_bg_commands(self, sid, *, budget=2.0):
        return False

    async def is_session_alive(self, sid):
        return True

    async def prepare_resume(self, sid):
        return


class TestPumpedEchoTurn:
    """The dead/idle-session echo turn runs through a headless ChatStreamPump.

    Regression: the pre-pump direct collection persisted the echo SILENTLY —
    no chat_status broadcast, no live pump for a viewer to attach to, no
    last_response_at stamp — so a delivered result produced zero signal on
    any connected client."""

    def test_echo_turn_persists_broadcasts_and_stamps(self, temp_db, monkeypatch):
        from core.events import stream_pump as sp
        from core.events.stream_pump import _active_pumps

        task_store.create_chat("chat-pump", "user-1", "pa")
        statuses: list[tuple[str, str]] = []
        monkeypatch.setattr(
            sp.notification_manager, "broadcast_chat_status",
            lambda owner, cid, status, agent="": statuses.append((cid, status)),
        )

        async def _quiet_ephemeral(*a, **k):
            return None
        monkeypatch.setattr(sp.notification_manager, "fire_ephemeral", _quiet_ephemeral)

        out = asyncio.run(scheduler._run_echo_turn_pumped(
            _FakeEchoLayer(), "sess-pump", "chat-pump", "pa", "review the result",
        ))

        assert out == ""  # pump persisted the turn — caller must not re-save
        # Feed truth: the echo landed as the pump's assistant row.
        echoes = _assistant_msgs("chat-pump")
        assert len(echoes) == 1
        assert echoes[0]["content"] == "PUMPED ECHO"
        # Unread truth: the turn end stamped the sidebar/Active-now signal.
        assert (task_store.get_chat("chat-pump") or {}).get("last_response_at")
        # Broadcast truth: connected clients were told the turn ran.
        assert ("chat-pump", "streaming") in statuses
        assert ("chat-pump", "ready") in statuses
        # The pump deregistered itself.
        assert _active_pumps.get("chat-pump") is None

    def test_a_parked_echo_turn_tells_its_person(self, temp_db, monkeypatch):
        """The echo turn on a live process runs in the chat's own mode: when
        its next step parks a prompt nobody sees, the delivery's person (else
        the chat's owner) is notified once, linked to the chat; the pump's own
        "needs your input" ping stands down for it."""
        from services.notifications import notification_manager
        task_store.create_chat("chat-park", "user-1", "pa")
        fired: list[dict] = []
        tells: list[bool] = []

        async def _fire(title, body, **kw):
            fired.append({"title": title, **kw})
            return []
        monkeypatch.setattr(notification_manager, "fire_notification", _fire)

        async def _watch(layer, pump, run_id, chat_id, session_id, *, on_parked=None):
            tells.append(pump.driver_tells_parked)
            await on_parked()
            await pump._task
        monkeypatch.setattr(lanes, "_watch_task_pump", _watch)
        asyncio.run(scheduler._run_echo_turn_pumped(
            _FakeEchoLayer(), "sess-park", "chat-park", "pa", "review", person="user-2"))
        asyncio.run(scheduler._run_echo_turn_pumped(
            _FakeEchoLayer(), "sess-park", "chat-park", "pa", "review"))
        assert [(f["target"], f["chat_id"], f["scope"]) for f in fired] == [
            ("user-2", "chat-park", "user"), ("user-1", "chat-park", "user")]
        assert tells == [True, True]

    def test_refuses_when_chat_already_pumping(self, temp_db):
        from core.events.stream_pump import _active_pumps

        task_store.create_chat("chat-busy", "user-1", "pa")
        _active_pumps["chat-busy"] = object()
        try:
            out = asyncio.run(scheduler._run_echo_turn_pumped(
                _FakeEchoLayer(), "sess-b", "chat-busy", "pa", "prompt",
            ))
        finally:
            _active_pumps.pop("chat-busy", None)
        assert out is None  # never dual-pump a chat

    def test_ladder_passes_chat_id_to_rungs(self, temp_db, monkeypatch):
        _owner()
        task_store.create_chat("chat-k", "user-1", "pa")
        seen: dict = {}

        async def _capture(sid, agent, text, **k):
            seen.update(k)
            return ""
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _capture)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _capture)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _capture)

        asyncio.run(owed_deliver(
            "sess-k", "pa", "echo prompt", _task(),
            chat_id="chat-k", output_text="R",
        ))
        assert seen.get("chat_id") == "chat-k"

    def test_pump_delivered_echo_not_double_saved(self, temp_db, monkeypatch):
        _owner()
        task_store.create_chat("chat-e", "user-1", "pa")

        async def _pumped(*a, **k):
            return ""  # pump persisted the turn itself

        async def _none(*a, **k):
            return None
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _pumped)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _pumped)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _none)

        asyncio.run(owed_deliver(
            "sess-e", "pa", "echo prompt", _task(),
            chat_id="chat-e", output_text="THE RESULT",
        ))
        assert len(_delegate_events("chat-e")) == 1
        assert _assistant_msgs("chat-e") == []  # no duplicate echo row


class _RecordingEchoLayer(_FakeEchoLayer):
    """An echo layer that records each send's keyword arguments, and can
    register a background subagent as the turn's generator closes (where the
    Codex session hands a still-running sub-agent to its supervisor)."""

    def __init__(self, *, subagent_at_close: str = ""):
        super().__init__()
        self.sends: list[dict] = []
        self._subagent_at_close = subagent_at_close

    async def send_message(self, sid, prompt, **kwargs):
        from core.events.common_events import DONE, TEXT, CommonEvent
        from core.session.session_state import get_subagent_registry
        self.sends.append(kwargs)
        try:
            yield CommonEvent(type=TEXT, data={"content": "woken answer"})
            yield CommonEvent(type=DONE, data={})
        finally:
            if self._subagent_at_close:
                get_subagent_registry(sid).register_spawn(self._subagent_at_close, "tu-sub")


def _bound_chat(chat_id: str, sid: str, *, owner: str = "user-1", **kw) -> None:
    task_store.create_chat(chat_id, owner, "pa", **kw)
    task_store.update_chat(chat_id, session_id=sid)


class TestWokenTurnContract:
    """A turn the platform drives into a chat (a scheduled wake, a delegate
    result, a stored-wake replay) ends at the engine's result, as the chat's
    own turns do: background work an earlier turn left running stays with the
    chat's monitors. Inside a run's report window (a worker reports only after
    its background work) and in phone chats it keeps the task producer."""

    @pytest.fixture
    def recorded(self, monkeypatch):
        """Record the monitors the turn arms and any hold of the task
        producer's monitor guard, and clean the per-session state up."""
        from core.events import pump_bg_monitors, task_producer
        armed: list[tuple[str, str, str]] = []
        holds: list[str] = []

        async def _cmd(layer, sid, cid, count):
            armed.append(("commands", sid, cid))

        async def _agents(layer, sid, cid, count):
            armed.append(("agents", sid, cid))

        real_hold = task_producer.hold_bg_monitors

        def _hold(sid):
            holds.append(sid)
            return real_hold(sid)

        monkeypatch.setattr(pump_bg_monitors, "_bg_command_monitor", _cmd)
        monkeypatch.setattr(pump_bg_monitors, "_bg_agent_monitor", _agents)
        monkeypatch.setattr(task_producer, "hold_bg_monitors", _hold)
        sids: list[str] = []
        yield SimpleNamespace(armed=armed, holds=holds, sids=sids)
        from core.events.bg_command_state import _bg_command_registries
        from core.session.session_state import _subagent_registries
        for sid in sids:
            _bg_command_registries.pop(sid, None)
            _subagent_registries.pop(sid, None)
            pump_bg_monitors._bg_command_monitors_running.discard(sid)
            pump_bg_monitors._bg_monitors_running.discard(sid)

    @staticmethod
    def _wake(layer, sid, chat_id):
        async def _run():
            out = await asyncio.wait_for(scheduler._run_echo_turn_pumped(
                layer, sid, chat_id, "pa", "check back"), timeout=5)
            await asyncio.sleep(0)  # let the post-turn arming run
            return out
        return asyncio.run(_run())

    def test_a_woken_turn_ends_at_its_answer_beside_an_earlier_turns_job(
            self, temp_db, recorded):
        from core.events import pump_bg_monitors
        from core.events.bg_command_state import get_bg_command_registry
        from core.events.stream_pump import _active_pumps
        sid = "sess-wk1"
        recorded.sids.append(sid)
        _bound_chat("chat-wk1", sid)
        # An earlier turn left a never-ending command, and its monitor runs.
        get_bg_command_registry(sid).register_spawn("bWK1", "tuWK1", label="bWK1: watch")
        pump_bg_monitors._bg_command_monitors_running.add(sid)
        layer = _RecordingEchoLayer()

        assert self._wake(layer, sid, "chat-wk1") == ""

        assert [s.get("settle_after_result", 0) for s in layer.sends] == [0]
        assert recorded.holds == []
        assert sid in pump_bg_monitors._bg_command_monitors_running
        assert recorded.armed == []          # the running monitor keeps the job
        assert _active_pumps.get("chat-wk1") is None
        assert [m["content"] for m in _assistant_msgs("chat-wk1")] == ["woken answer"]

    def test_the_chats_monitor_is_armed_after_the_turn(self, temp_db, recorded):
        from core.events.bg_command_state import get_bg_command_registry
        sid = "sess-wk2"
        recorded.sids.append(sid)
        _bound_chat("chat-wk2", sid)
        get_bg_command_registry(sid).register_spawn("bWK2", "tuWK2", label="bWK2: build")

        self._wake(_RecordingEchoLayer(), sid, "chat-wk2")

        assert recorded.armed == [("commands", sid, "chat-wk2")]

    def test_a_subagent_handed_off_at_the_turns_close_is_watched(self, temp_db, recorded):
        sid = "sess-wk3"
        recorded.sids.append(sid)
        _bound_chat("chat-wk3", sid)

        self._wake(_RecordingEchoLayer(subagent_at_close="sub-wk3"), sid, "chat-wk3")

        assert recorded.armed == [("agents", sid, "chat-wk3")]

    @pytest.mark.parametrize("chat_id, kw", [
        ("chat-wk-worker", {"delegate_role": "worker"}),
        ("chat-wk-task", {"source_type": "task"}),
        ("task-wk-legacy", {}),
    ])
    def test_worker_and_task_chats_end_at_the_answer_outside_a_report(
            self, temp_db, recorded, chat_id, kw):
        from core.events.bg_command_state import get_bg_command_registry
        sid = "sess-" + chat_id
        recorded.sids.append(sid)
        _bound_chat(chat_id, sid, **kw)
        get_bg_command_registry(sid).register_spawn("bOut", "tuOut", label="bOut: watch")
        layer = _RecordingEchoLayer()

        self._wake(layer, sid, chat_id)

        assert [s.get("settle_after_result", 0) for s in layer.sends] == [0]
        assert recorded.holds == []
        assert recorded.armed == [("commands", sid, chat_id)]

    @pytest.mark.parametrize("hold_key", ["chat", "session"])
    def test_a_woken_turn_inside_a_report_window_waits_for_its_jobs(
            self, temp_db, recorded, hold_key):
        sid = "sess-wk-window"
        recorded.sids.append(sid)
        _bound_chat("chat-wk-window", sid, delegate_role="worker")
        layer = _RecordingEchoLayer()
        key = "chat-wk-window" if hold_key == "chat" else sid
        lanes.hold_report(key)
        try:
            self._wake(layer, sid, "chat-wk-window")
        finally:
            lanes.release_report(key)

        assert [s.get("settle_after_result") for s in layer.sends] == [30.0]
        assert recorded.armed == []

    @pytest.mark.parametrize("chat_id, kw, sid_on_row", [
        ("chat-wk-phone", {"source_type": "phone", "owner": "phone"}, True),
        ("chat-wk-moved", {}, False),
    ])
    def test_phone_chats_and_a_moved_session_keep_the_task_producer(
            self, temp_db, recorded, chat_id, kw, sid_on_row):
        sid = "sess-" + chat_id
        recorded.sids.append(sid)
        owner = kw.pop("owner", "user-1")
        _bound_chat(chat_id, sid if sid_on_row else "sess-another", owner=owner, **kw)
        layer = _RecordingEchoLayer()

        self._wake(layer, sid, chat_id)

        assert [s.get("settle_after_result") for s in layer.sends] == [30.0]
        assert recorded.armed == []

    def test_the_parked_notice_names_a_finished_background_job(self, temp_db, monkeypatch):
        from services.notifications import notification_manager
        task_store.create_chat("chat-wk-park", "user-1", "pa")
        bodies: list[str] = []

        async def _fire(title, body, **kw):
            bodies.append(body)
            return []
        monkeypatch.setattr(notification_manager, "fire_notification", _fire)

        async def _watch(layer, pump, run_id, chat_id, session_id, *, on_parked=None):
            await on_parked()
            await pump._task
        monkeypatch.setattr(lanes, "_watch_task_pump", _watch)
        asyncio.run(scheduler._run_echo_turn_pumped(
            _FakeEchoLayer(), "sess-wk-park", "chat-wk-park", "pa", "review"))
        assert "finished background work" in bodies[0]


class TestTakesChatContract:
    @pytest.mark.parametrize("row, sid, expected", [
        ({"id": "c1", "source_type": "chat", "user_sub": "u", "session_id": "s"}, "s", True),
        ({"id": "c1", "source_type": "chat", "user_sub": "agent::pa", "session_id": "s"}, "s", True),
        ({"id": "c1", "source_type": "chat", "user_sub": "u", "session_id": "s"}, "t", False),
        ({"id": "c1", "source_type": "chat", "user_sub": "u", "session_id": "s",
          "delegate_role": "worker"}, "s", True),
        ({"id": "c1", "source_type": "chat", "user_sub": "u", "session_id": "s",
          "delegate_role": "orchestrator"}, "s", True),
        ({"id": "c1", "source_type": "task", "user_sub": "u", "session_id": "s"}, "s", True),
        ({"id": "task-c1", "source_type": "chat", "user_sub": "u", "session_id": "s"}, "s", True),
        ({"id": "c1", "source_type": "chat", "user_sub": "task::pa", "session_id": "s"}, "s", True),
        ({"id": "c1", "source_type": "phone", "user_sub": "phone", "session_id": "s"}, "s", False),
        ({"id": "c1", "source_type": "chat", "user_sub": "phone", "session_id": "s"}, "s", False),
        (None, "s", False),
    ])
    def test_a_chat_driving_its_own_session_outside_a_report(self, row, sid, expected):
        assert lanes.takes_chat_contract(row, sid) is expected

    @pytest.mark.parametrize("key", ["c1", "s"])
    def test_a_report_window_on_the_chat_or_its_session(self, key):
        row = {"id": "c1", "source_type": "chat", "user_sub": "u", "session_id": "s",
               "delegate_role": "worker"}
        lanes.hold_report(key)
        try:
            assert lanes.takes_chat_contract(row, "s") is False
            assert lanes.report_pending("c1", "s") is True
        finally:
            lanes.release_report(key)
        assert lanes.takes_chat_contract(row, "s") is True

    def test_holds_count_and_never_go_negative(self):
        lanes.hold_report("c2", "s2")
        lanes.hold_report("c2")
        lanes.release_report("c2", "s2")
        assert lanes.report_pending("c2", "") is True
        assert lanes.report_pending("", "s2") is False
        lanes.release_report("c2")
        lanes.release_report("c2")
        assert lanes.report_pending("c2", "s2") is False
        lanes.hold_report("c2")
        assert lanes.report_pending("c2", "") is True
        lanes.release_report("c2")
        assert "c2" not in lanes._report_holds


class TestTypedEnding:
    def test_the_callback_names_the_ending_and_the_next_step(self, monkeypatch):
        """A worker whose turn the engine stopped: the callback appends the
        reason and how to continue (also for task rows stored with an older
        template), and the delegate_result event carries the typed fields."""
        from core.events import turn_ending
        captured: dict = {}

        async def fake_do_deliver(session_id, agent, result_prompt, task, **kw):
            captured.update(prompt=result_prompt, **kw)

        monkeypatch.setattr(delivery, "_do_deliver", fake_do_deliver)
        monkeypatch.setattr(delivery.task_store, "get_dynamic_task", lambda tid: {
            "on_complete_agent": "pa", "on_complete_session_id": "sess-1",
            "on_complete_chat_id": None,
            "on_complete_prompt": "Worker finished with status={{status}}. Output:\n{{output}}"})
        ending = turn_ending.TurnEnding(reason=turn_ending.LIMIT,
                                        resets_at="2026-10-01T15:00:00+00:00")

        async def run():
            await owed_result(_task(), "failed", "half the report",
                                                ending=ending)
            for _ in range(100):
                if captured:
                    return
                await asyncio.sleep(0.01)

        asyncio.run(run())
        # No file and no "Blocked on:" line: it ended without a report, which
        # its first line says before the template.
        first, _, rest = captured["prompt"].partition("\n\n")
        assert first.startswith("[The worker ended without a report: the usage limit was reached.")
        assert rest.startswith("Worker finished with status=failed. Output:\nhalf the report")
        assert captured["prompt"].endswith(f"[{ending.callback_note('')}]")
        assert "resets 2026-10-01 15:00 UTC" in captured["prompt"]
        assert captured["ending"] == ending
        assert delivery._ending_fields(ending) == {
            "reason": "limit", "resets_at": "2026-10-01T15:00:00+00:00"}
        assert delivery._ending_fields(None) == {}


class TestResultFiles:
    """The files a worker attached ride the result: the callback's bracketed
    note (after the template, like the ending note), the delegate_result
    event, the notify payload; a store error names none and strands nothing."""

    def _rows(self, run_id: str) -> None:
        from storage.automation import db_result_files, db_tasks, run_status as _rs
        task_store.create_run(run_id, "task-1", "pa", "manual", "pa", "p",
                              task_type="delegate", scope="user", created_by="user-1")
        db_tasks.end_run(run_id, _rs.COMPLETED, owes_report=True,
                         completed_at="2026-11-26T10:00:00+00:00")
        db_result_files.record(run_id, "pa", [
            {"path": "report.md", "landed_path": "users/u/workspace/inbox/w/report.md",
             "ws_path": "inbox/w/report.md", "bytes": 12600, "status": "landed"},
            {"path": "notes/x.md", "status": "skipped", "reason": "symlink"},
        ])

    def _deliver(self, monkeypatch, run_id: str) -> dict:
        captured: dict = {}

        async def fake_do_deliver(session_id, agent, result_prompt, task, **kw):
            captured.update(prompt=result_prompt, **kw)

        monkeypatch.setattr(delivery, "_do_deliver", fake_do_deliver)
        monkeypatch.setattr(delivery.task_store, "get_dynamic_task", lambda tid: {
            "on_complete_agent": "pa", "on_complete_session_id": "sess-1",
            "on_complete_chat_id": None, "on_complete_prompt": "s={{status}} out={{output}}"})

        async def run():
            await owed_result(_task(), "completed", "done", run_id=run_id)
            for _ in range(200):
                if captured:
                    return
                await asyncio.sleep(0.01)

        asyncio.run(run())
        return captured

    def test_the_callback_names_the_files_after_the_template(self, temp_db, monkeypatch):
        self._rows("run-rf-d1")
        got = self._deliver(monkeypatch, "run-rf-d1")
        assert got["prompt"] == (
            "s=completed out=done\n\n"
            "[Files the worker attached, relative to your workspace: inbox/w/report.md (12.3 KB). "
            "Not attached: notes/x.md (symlink).]")
        assert got["files"] == [{"path": "users/u/workspace/inbox/w/report.md", "bytes": 12600}]
        assert got["files_skipped"] == [{"path": "notes/x.md", "reason": "symlink"}]

    def test_no_rows_or_no_run_id_names_nothing(self, temp_db, monkeypatch):
        got = self._deliver(monkeypatch, "")
        assert got["prompt"] == "s=completed out=done"
        assert got["files"] == [] and got["files_skipped"] == []

    def test_a_store_error_strands_nothing(self, temp_db, monkeypatch):
        from services.delegation import result_files

        def boom(run_id):
            raise RuntimeError("db down")
        monkeypatch.setattr(result_files, "delivery_lists", boom)
        self._rows("run-rf-d3")
        got = self._deliver(monkeypatch, "run-rf-d3")
        assert got["prompt"] == "s=completed out=done"
        assert got["files"] == []

    def test_the_event_row_and_the_notify_payload_carry_the_files(self, temp_db, monkeypatch):
        from core.session.session_state import _dashboard_notify_queues
        _owner()
        task_store.create_chat("chat-rf", "user-1", "pa")
        files = [{"path": "users/u/workspace/inbox/w/report.md", "bytes": 3}]
        skipped = [{"path": "x", "reason": "symlink"}]
        verdict = {"check": "answer", "round": 1, "summary": "no"}
        q: asyncio.Queue = asyncio.Queue()
        _dashboard_notify_queues["sess-rf"] = q
        try:
            with _alive_session("sess-rf"):
                asyncio.run(owed_deliver(
                    "sess-rf", "pa", "echo prompt", _task(),
                    chat_id="chat-rf", output_text="OUT", status="failed",
                    verdict=verdict, files=files, files_skipped=skipped,
                ))
            payload = _prompt_item(q)
            assert payload["files"] == files and payload["files_skipped"] == skipped
            assert payload["verdict"] == verdict
        finally:
            _dashboard_notify_queues.pop("sess-rf", None)

    def test_a_result_without_files_keeps_its_shape(self, temp_db, monkeypatch):
        _owner()
        task_store.create_chat("chat-rf2", "user-1", "pa")

        async def _fail(*a, **k):
            return None
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _fail)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _fail)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _fail)
        asyncio.run(owed_deliver(
            "sess-rf2", "pa", "echo prompt", _task(), chat_id="chat-rf2", output_text="R"))
        data = json.loads(_delegate_events("chat-rf2")[0]["event_data"])
        assert "files" not in data and "files_skipped" not in data and "verdict" not in data
        asyncio.run(owed_deliver(
            "sess-rf2", "pa", "echo prompt", _task(), chat_id="chat-rf2", output_text="R2",
            files_skipped=[{"path": "a", "reason": "symlink"}]))
        data = json.loads(_delegate_events("chat-rf2")[1]["event_data"])
        assert data["files"] == [] and data["files_skipped"] == [{"path": "a", "reason": "symlink"}]

    def test_a_refused_person_keeps_the_files_on_the_event_row(self, temp_db):
        """The standing gate refuses the person (they hold no agent row): the
        result is written as an event only, with the files on it."""
        from storage.agents import agent_store
        agent_store.create_agent("pa", "PA", collaborative=True, default_scope="user")
        task_store.create_chat("chat-rf3", "user-gone", "pa")
        files = [{"path": "users/g/workspace/inbox/w/r.md", "bytes": 2}]
        asyncio.run(owed_deliver(
            "sess-rf3", "pa", "echo prompt", _task(), chat_id="chat-rf3", output_text="R",
            files=files, files_skipped=[]))
        data = json.loads(_delegate_events("chat-rf3")[0]["event_data"])
        assert data["files"] == files and data["files_skipped"] == []
        assert task_store.claim_pending_delegate_wake("chat-rf3") == []

    def test_a_second_delivery_names_the_same_rows(self, temp_db, monkeypatch):
        self._rows("run-rf-d5")
        first = self._deliver(monkeypatch, "run-rf-d5")
        second = self._deliver(monkeypatch, "run-rf-d5")
        assert first["files"] == second["files"] and first["prompt"] == second["prompt"]
        from storage.automation import db_result_files
        assert len(db_result_files.list_for_run("run-rf-d5")) == 2


class TestWorkLeftRunning:
    def test_a_report_that_leaves_work_running_says_so(self, monkeypatch):
        """A run that ended with background work still running: the callback
        says its results are not in the report and how to collect them, and
        the delegate_result event carries the count."""
        captured: dict = {}

        async def fake_do_deliver(session_id, agent, result_prompt, task, **kw):
            captured.update(prompt=result_prompt, **kw)

        monkeypatch.setattr(delivery, "_do_deliver", fake_do_deliver)
        monkeypatch.setattr(delivery.task_store, "get_dynamic_task", lambda tid: {
            "on_complete_agent": "pa", "on_complete_session_id": "sess-1",
            "on_complete_chat_id": None, "on_complete_prompt": "Output:\n{{output}}"})

        async def run():
            await owed_result(_task(), "completed", "the reviewers run",
                                                background_pending=2)
            for _ in range(100):
                if captured:
                    return
                await asyncio.sleep(0.01)

        asyncio.run(run())
        assert "2 background job(s) still running" in captured["prompt"]
        assert "their results are not in this report" in captured["prompt"]
        assert captured["background_pending"] == 2

    def test_a_parked_run_tells_the_people_who_may_answer(self, monkeypatch):
        """A run's turn waits on a person while nobody views it: a user-scope
        task's creator is told; an agent-scope run tells who hears the
        agent's own work (``visibility.agent_work_audience``): its editors,
        its managers and every admin, never a viewer."""
        from services.notifications import notification_manager
        told: list[tuple[str, str]] = []

        async def fake_fire(title, body, **kw):
            told.append((kw["target"], title))

        monkeypatch.setattr(notification_manager, "fire_notification", fake_fire)
        members = (("ed", "editor"), ("view", "viewer"), ("mgr", "manager"), ("root", "admin"))
        monkeypatch.setattr(audience, "_audience_of", lambda agent, fan_out: members)

        user_task = _task()
        user_task.scope, user_task.created_by = "user", "creator-1"
        asyncio.run(lanes.tell_run_parked(user_task, "chat-1"))
        assert told == [("creator-1", "A delegated worker waits on your answer")
                        if user_task.on_complete_agent else ("creator-1", "A task run waits on your answer")]

        told.clear()
        agent_task = _task()
        agent_task.scope, agent_task.created_by = "agent", ""
        asyncio.run(lanes.tell_run_parked(agent_task, "chat-1"))
        assert sorted(sub for sub, _ in told) == ["ed", "mgr", "root"]


class TestWakeReplayAtAPumpsEnd:
    """A wake stored while another turn had the chat (a phone, voice or
    meeting turn, a queued delivery) is replayed when that chat's next pump
    ends, not left for the chat's next warmup."""

    @pytest.mark.asyncio
    async def test_a_wake_stored_during_a_turn_replays_at_its_end(self, temp_db, monkeypatch):
        from core.events import stream_pump
        from core.events.common_events import PRODUCER_DONE, CommonEvent
        task_store.create_chat("wk-1", "user-admin", "agent-a")
        replayed: list[str] = []

        async def _fake_redeliver(chat):
            replayed.append(chat["id"])
            return True
        monkeypatch.setattr(delivery, "_redeliver_chat", _fake_redeliver)
        gate = asyncio.Event()
        eq: asyncio.Queue = asyncio.Queue()

        async def _produce():
            await gate.wait()
            await eq.put(CommonEvent(type=PRODUCER_DONE, data={}))
        pump = stream_pump.ChatStreamPump(
            chat_id="wk-1", session_id="s-wk-1", producer=asyncio.create_task(_produce()),
            event_queue=eq, perm_queue=None)
        stream_pump._active_pumps["wk-1"] = pump
        pump.start()
        assert stream_pump.store_chat_wake("wk-1", "the worker's result", "user-admin")
        assert "wk-1" in stream_pump._stored_wake_chats
        gate.set()
        await asyncio.wait_for(pump._task, timeout=5)
        for _ in range(100):
            if replayed:
                break
            await asyncio.sleep(0.02)
        assert replayed == ["wk-1"]
        assert "wk-1" not in stream_pump._stored_wake_chats

    @pytest.mark.asyncio
    async def test_a_wake_every_rung_refused_is_marked_for_the_replay(self, temp_db, monkeypatch):
        from core.events import stream_pump
        task_store.create_chat("wk-2", "user-admin", "agent-a")
        stream_pump._stored_wake_chats.discard("wk-2")
        assert await delivery._store_undelivered_wakes("wk-2", ["r1"], person="user-admin")
        assert "wk-2" in stream_pump._stored_wake_chats
        stream_pump._stored_wake_chats.discard("wk-2")

    def test_a_wake_waits_while_another_starter_holds_the_chat(self):
        from core.events import input_queue
        q = input_queue.get("wk-3")
        claim = q.try_claim()
        try:
            assert delivery._wake_superseded("", "wk-3")
        finally:
            q.release(claim)
        assert not delivery._wake_superseded("", "wk-3")
        input_queue._registry.pop("wk-3", None)


class TestReportMissing:
    """A worker whose own run cut its turn short and that left no report
    (no file, no ``Blocked on:`` line): the result says so first and is
    flagged on every delivery path."""

    def test_the_rule_reads_the_runs_end_never_the_answer(self):
        from core.events import turn_ending as te
        rule = lanes.report_missing
        for cut in (te.DECLINED, te.LIMIT, te.ERROR, te.EXITED, te.SILENT, te.LOST):
            assert rule(cut, "failed", "Now I will run the gates.", [], []) is True
        # No end of its own: a short answer, an empty one, a long one.
        for output in ("ok", "", "x" * 5000):
            assert rule("", "completed", output, [], []) is False
        # A person's Stop is its own badge; so is a cancellation.
        assert rule(te.STOPPED, "user_interrupted", "half", [], []) is False
        assert rule(te.LIMIT, "user_interrupted", "half", [], []) is False
        assert rule(te.LIMIT, "cancelled", "half", [], []) is False
        # A file or a skipped file is a deliverable: a report.
        assert rule(te.LIMIT, "failed", "half", [{"path": "a.md", "bytes": 3}], []) is False
        assert rule(te.LIMIT, "failed", "half", [], [{"path": "b", "reason": "too big"}]) is False
        # The report's own line, plain, bulleted or bold.
        for line in ("Blocked on: nothing", "- Blocked on: the key", "**Blocked on:** CI",
                     "**Blocked on**: CI", "  blocked on : x", "## Blocked on: CI",
                     "5. **Blocked on:** CI", "2) Blocked on: CI", "> Blocked on: CI"):
            assert rule(te.LIMIT, "failed", f"Did the work.\n\n{line}", [], []) is False
        for line in ("I am not blocked on anything yet", "I am Blocked on: CI", "Blocked on (you): CI",
                     "`Blocked on:` is the line I end on", "#Blocked on: CI", "Blocked on CI"):
            assert rule(te.LIMIT, "failed", line, [], []) is True
        # A steer during the turn is part of the cut turn: still flagged; a
        # person's own "Blocked on:" line is not the worker's report.
        assert rule(te.LIMIT, "failed", "half\n\n[User interjected]: go on\n\nmore", [], []) is True
        assert rule(te.LIMIT, "failed", "half\n\n[User interjected]: Blocked on: me", [], []) is True
        # A person continued the lane after the turn ended.
        assert rule(te.LIMIT, "failed", "half", [], [], continued=True) is False

    @staticmethod
    def _deliver(monkeypatch, output, **kw):
        captured: dict = {}

        async def fake_do_deliver(session_id, agent, result_prompt, task, **dkw):
            captured.update(prompt=result_prompt, **dkw)

        monkeypatch.setattr(delivery, "_do_deliver", fake_do_deliver)
        monkeypatch.setattr(delivery.task_store, "get_dynamic_task", lambda tid: {
            "on_complete_agent": "pa", "on_complete_session_id": "sess-1",
            "on_complete_chat_id": None,
            "on_complete_prompt": "[BACKGROUND_TASK_RESULT]\nstatus={{status}}\n{{output}}"})

        async def run():
            await owed_result(_task(), kw.pop("status", "failed"), output, **kw)
            for _ in range(100):
                if captured:
                    return
                await asyncio.sleep(0.01)

        asyncio.run(run())
        return captured

    def test_a_cut_short_run_opens_the_callback_and_flags_the_event(self, monkeypatch):
        got = self._deliver(monkeypatch, "Next I will read the tests.", cut_short="limit")
        first, _, rest = got["prompt"].partition("\n\n")
        assert first.startswith("[The worker ended without a report: the usage limit was reached.")
        assert "Continue the lane with delegate(continue_id=" in first
        assert rest.startswith("[BACKGROUND_TASK_RESULT]")
        assert got["report_missing"] is True

    def test_a_typed_ending_counts_and_a_stop_does_not(self, monkeypatch):
        from core.events import turn_ending as te
        got = self._deliver(monkeypatch, "half",
                            ending=te.TurnEnding(te.DECLINED, detail="cyber"))
        assert got["prompt"].startswith("[The worker ended without a report: the model declined")
        assert got["report_missing"] is True
        got = self._deliver(monkeypatch, "half", status="user_interrupted",
                            ending=te.TurnEnding(te.STOPPED))
        assert got["report_missing"] is False
        assert got["prompt"].startswith("[BACKGROUND_TASK_RESULT]")

    def test_a_report_is_never_flagged(self, monkeypatch):
        got = self._deliver(monkeypatch, "Done.\n\nBlocked on: nothing", cut_short="limit")
        assert got["report_missing"] is False
        got = self._deliver(monkeypatch, "Done.", status="completed")
        assert got["report_missing"] is False

    def test_a_steer_during_the_turn_keeps_the_flag_a_message_after_it_does_not(
            self, temp_db, monkeypatch):
        """The order decides: a continue steered into the running lane before
        its limit end is part of the cut turn; a person's message written
        after the turn ended continued the lane."""
        task_store.create_chat("w-1", "user-1", "pa")
        task_store.add_chat_message("w-1", "assistant", "Starting the review.")
        task_store.add_chat_message("w-1", "user", "also check the docs")
        task_store.add_chat_message("w-1", "assistant", "Reading the docs next.")
        cursor = task_store.get_last_chat_message_id("w-1")
        got = self._deliver(monkeypatch, "", cut_short="limit",
                            worker_chat_id="w-1", turn_end_cursor=cursor)
        assert got["report_missing"] is True
        assert got["prompt"].startswith("[The worker ended without a report:")

        task_store.add_chat_message("w-1", "user", "go on")
        got = self._deliver(monkeypatch, "", cut_short="limit",
                            worker_chat_id="w-1", turn_end_cursor=cursor)
        assert got["report_missing"] is False

    def test_the_flag_rides_every_path(self, temp_db, monkeypatch):
        """The persisted row (a failed ladder), the notify payload the
        dashboard socket's rung rebuilds the event from, and that rebuild."""
        from core.session.session_state import _dashboard_notify_queues
        from ws.dashboard_server_events import result_event_from_notify
        _owner()
        task_store.create_chat("chat-rm", "user-1", "pa")

        async def _fail(*a, **k):
            return None
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _fail)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _fail)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _fail)
        asyncio.run(owed_deliver(
            "sess-rm", "pa", "echo", _task(), chat_id="chat-rm", output_text="half",
            status="failed", report_missing=True, background_pending=2,
        ))
        data = json.loads(_delegate_events("chat-rm")[0]["event_data"])
        assert data["report_missing"] is True and data["background_pending"] == 2

        task_store.create_chat("chat-rm2", "user-1", "pa")
        q: asyncio.Queue = asyncio.Queue()
        _dashboard_notify_queues["sess-rm2"] = q
        try:
            with _alive_session("sess-rm2"):
                asyncio.run(owed_deliver(
                    "sess-rm2", "pa", "echo", _task(), chat_id="chat-rm2", output_text="half",
                    status="failed", report_missing=True, background_pending=2,
                ))
            payload = _prompt_item(q)
        finally:
            _dashboard_notify_queues.pop("sess-rm2", None)
        assert payload["report_missing"] is True and payload["background_pending"] == 2
        event = result_event_from_notify(payload)
        assert event["report_missing"] is True and event["background_pending"] == 2
        # A result without the flag keeps its old shape.
        assert "report_missing" not in result_event_from_notify({"task_id": "t", "status": "completed"})


class TestWorkerChatOnTheResult:
    """The worker's own chat rides the result for the card's link to the
    lane: the persisted row, the notify payload the socket's rung rebuilds
    the event from, and that rebuild; a run with no chat keeps the old shape
    (``chat_id`` on the frame stays the delegating chat's)."""

    def test_the_worker_chat_rides_every_path(self, temp_db, monkeypatch):
        from core.session.session_state import _dashboard_notify_queues
        from ws.dashboard_server_events import result_event_from_notify
        _owner()
        task_store.create_chat("chat-wc", "user-1", "pa")

        async def _fail(*a, **k):
            return None
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _fail)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _fail)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _fail)
        asyncio.run(owed_deliver(
            "sess-wc", "pa", "echo", _task(), chat_id="chat-wc", output_text="done",
            worker_chat_id="task-run-w1",
        ))
        data = json.loads(_delegate_events("chat-wc")[0]["event_data"])
        assert data["worker_chat_id"] == "task-run-w1"
        assert "chat_id" not in data

        task_store.create_chat("chat-wc2", "user-1", "pa")
        q: asyncio.Queue = asyncio.Queue()
        _dashboard_notify_queues["sess-wc2"] = q
        try:
            with _alive_session("sess-wc2"):
                asyncio.run(owed_deliver(
                    "sess-wc2", "pa", "echo", _task(), chat_id="chat-wc2", output_text="done",
                    worker_chat_id="task-run-w1",
                ))
            payload = _prompt_item(q)
        finally:
            _dashboard_notify_queues.pop("sess-wc2", None)
        assert payload["worker_chat_id"] == "task-run-w1"
        assert payload["chat_id"] == "chat-wc2"
        assert result_event_from_notify(payload)["worker_chat_id"] == "task-run-w1"
        assert "worker_chat_id" not in result_event_from_notify({"task_id": "t", "status": "completed"})

    def test_a_run_with_no_chat_keeps_the_old_shape(self, temp_db, monkeypatch):
        _owner()
        task_store.create_chat("chat-wc3", "user-1", "pa")

        async def _fail(*a, **k):
            return None
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _fail)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _fail)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _fail)
        asyncio.run(owed_deliver(
            "sess-wc3", "pa", "echo", _task(), chat_id="chat-wc3", output_text="done",
        ))
        assert "worker_chat_id" not in json.loads(_delegate_events("chat-wc3")[0]["event_data"])


class TestAWakeBuildsTheChat:
    """A wake of a person's own chat starts the chat's own session (the
    warm-up's builder, the chat's mode read when it is built, the dashboard
    kind). A task run's chat, a worker's chat and a chat no person owns keep
    the unattended build a session nobody drives takes."""

    def _spy_oneshot(self, monkeypatch) -> list[dict]:
        calls: list[dict] = []

        async def _dead(*a, **k):
            return None

        async def _oneshot(sid, agent, text, **kw):
            calls.append(kw)
            return ""
        monkeypatch.setattr(delivery, "_deliver_via_persistent", _dead)
        monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _dead)
        monkeypatch.setattr(delivery, "_deliver_via_oneshot", _oneshot)
        return calls

    def _words(self, kw: dict) -> tuple:
        return kw["build"], kw["permission_mode"], kw["client_type"]

    def test_a_result_wakes_a_persons_chat_as_the_chat(self, temp_db, monkeypatch):
        _owner("user-1", "pa")
        task_store.create_chat("chat-b1", "user-1", "pa", permission_mode="ask")
        calls = self._spy_oneshot(monkeypatch)
        asyncio.run(owed_deliver("sess-b1", "pa", "RESULT", _user_task("user-1"),
                                          chat_id="chat-b1", output_text="OUT"))
        (kw,) = calls
        assert kw["user_sub"] == "user-1"
        assert self._words(kw) == ("chat", "chat-own", "dashboard")

    def test_a_stored_wake_replays_into_a_persons_chat_as_the_chat(self, temp_db, monkeypatch):
        _owner("user-1", "pa")
        chat = task_store.create_chat("chat-b2", "user-1", "pa")
        calls = self._spy_oneshot(monkeypatch)
        asyncio.run(delivery._redeliver_group(chat, [{"prompt": "a wake"}], person="user-1", role="editor",
                                              by="user-1"))
        (kw,) = calls
        assert self._words(kw) == ("chat", "chat-own", "dashboard")

    @pytest.mark.parametrize("chat_id,owner,origin", [
        ("task-b3", "user-1", "dashboard"),     # a task run's chat
        ("chat-b4", "user-1", "delegated"),     # a delegated worker's chat
        ("chat-b5", "user-1", "otodock"),       # a machine's own CLI terminal
    ])
    def test_a_run_a_worker_or_a_terminal_chat_keeps_the_unattended_build(
            self, temp_db, monkeypatch, chat_id, owner, origin):
        _owner("user-1", "pa")
        source = "task" if chat_id.startswith("task-") else "chat"
        task_store.create_chat(chat_id, owner, "pa", origin=origin, source_type=source)
        calls = self._spy_oneshot(monkeypatch)
        asyncio.run(owed_deliver("sess-" + chat_id, "pa", "RESULT", _user_task("user-1"),
                                          chat_id=chat_id, output_text="OUT"))
        assert [self._words(kw) for kw in calls] == [("wake", "auto", "")]


class TestAWakeOfNobodyOnASharedChat:
    """On the agent's shared chat a wake that names nobody carries the person
    who created it: it is stored as theirs and stays for their turn."""

    @staticmethod
    def _keep_none(monkeypatch, seen: list[dict]):
        from core.session import chat_rebuild
        from core.session.session_delivery import DeliveryOutcome

        async def _rebuild(chat_id, text, **kw):
            seen.append(kw)
            out = DeliveryOutcome("none", chat_id=chat_id)
            await kw["on_outcome"](out)
            return out
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)

    def test_an_agent_scope_workers_result_carries_its_delegator(self, temp_db, monkeypatch):
        task_store.upsert_user("user-p", "p@x.test", "P", "member")
        _grant("user-p", "pa", "editor")
        task_store.create_chat("chat-pool", "agent::pa", "pa")
        seen: list[dict] = []
        self._keep_none(monkeypatch, seen)
        task = _task().model_copy(update={"created_by": "user-p"})
        asyncio.run(owed_deliver("sess-p", "pa", "the result", task,
                                          chat_id="chat-pool", output_text="done"))
        assert [kw["by"] for kw in seen] == ["user-p"]
        assert [(r["person"], r["by"]) for r in
                task_store.claim_pending_wake_records("chat-pool")] == [("", "user-p")]

    def test_a_creators_wake_is_kept_for_them_not_dropped(self, temp_db, monkeypatch):
        """An admin with no row on the agent created it: it runs at admin,
        the role the dashboard reads for them, and undelivered it stays for
        their turn."""
        task_store.create_chat("chat-pool2", "agent::pa", "pa")
        seen: list[dict] = []
        self._keep_none(monkeypatch, seen)
        chat = task_store.get_chat("chat-pool2")
        asyncio.run(delivery._redeliver_group(chat, [{"prompt": "a continuation", "by": "user-admin"}], person="", role="",
                                              by="user-admin"))
        assert [(r["prompt"], r["by"]) for r in
                task_store.claim_pending_wake_records("chat-pool2")] == [
            ("a continuation", "user-admin")]


class TestADeadWorkersResultArrives:
    """A worker that died before its first words: its run ends through the
    owner with the engine's error and its report is owed in the store. The
    result arrives, opening "ended without a report", through both holes a
    report used to fall into: a restart inside the lane's settle, and a
    delivery that raises before its event row."""

    PROMPT = "Worker {{status}}: {{output}}"

    def _died(self, report=None) -> TaskDefinition:
        from core.events import turn_ending
        from services.scheduler import run_end, task_kinds
        _owner()
        task_store.create_chat("chat-dw", "user-1", "pa")
        task_store.update_chat("chat-dw", session_id="sess-dw")
        task_store.create_chat("task-run-dw", "user-1", "worker")
        # The row as ``delegate()`` makes it, its callback anchored on the chat.
        task_store.create_dynamic_task(
            "dyn-dw", "worker", "the lane", "do it", "cli", task_kinds.DELEGATE, None, None, None,
            600, "user-1", scope="user", notification_mode="none", use_persistent=True,
            target_chat_id="task-run-dw")
        task_store.update_dynamic_task_on_complete("dyn-dw", "pa", self.PROMPT, "sess-dw", "chat-dw")
        task_store.create_run("run-dw", "dyn-dw", "worker", "delegate", None, "do it",
                              task_type="delegate", scope="user", created_by="user-1")
        set_status("run-dw", status="running", chat_id="task-run-dw", session_id="sess-worker",
                   started_at="2026-11-26T09:59:00+00:00")
        cursor = task_store.add_chat_message("task-run-dw", "user", "do it")
        task = TaskDefinition(id="dyn-dw", name="the lane", agent="worker", prompt="do it",
                              scope="user", created_by="user-1", task_type=task_kinds.DELEGATE,
                              on_complete_agent="pa", on_complete_prompt=self.PROMPT)
        ending = turn_ending.TurnEnding(reason=turn_ending.ERROR, detail="Not logged in")
        asyncio.run(run_end.end(
            "run-dw", run_end.failed(ending.summary(), completed_at="2026-11-26T10:00:00+00:00"),
            task=task, report=report, shape=run_end.shape_of(
                "failed", ending.line(), worker_chat_id="task-run-dw", output_cursor=cursor - 1,
                prompt_row_id=cursor, ending=ending)))
        assert task_store.get_run("run-dw")["report_state"] == "owed"
        return task

    @pytest.fixture
    def woken(self, monkeypatch) -> list[str]:
        from core.session import chat_rebuild
        from core.session.session_delivery import DeliveryOutcome
        from services.scheduler import lanes
        texts: list[str] = []

        async def _rebuild(chat_id, text, **kw):
            texts.append(text)
            return DeliveryOutcome("pump", chat_id=chat_id)

        async def _quiet(*a, **k):
            return None
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        monkeypatch.setattr(lanes, "_await_lane_quiescence", _quiet)
        return texts

    @staticmethod
    async def _settled():
        from core import background
        for _ in range(3):
            await asyncio.gather(*background.running("run_end"), *background.running("delivery"))

    def _arrived(self, woken: list[str]) -> None:
        assert len(_delegate_events("chat-dw")) == 1
        assert task_store.get_run("run-dw")["report_state"] == "sent"
        (text,) = woken
        assert text.startswith("[The worker ended without a report")

    def test_a_restart_inside_the_settle_and_the_boot_sends_it(self, temp_db, monkeypatch, woken):
        from datetime import datetime, timezone

        from services.infra import platform_marks
        from services.scheduler import run_end, run_recovery
        monkeypatch.setattr(run_recovery, "_REPORT_SPACING_S", 0.0)
        monkeypatch.setattr(platform_marks, "_boot", platform_marks.Boot(
            stamped=True, down_since=datetime.now(timezone.utc)))
        self._died()            # its sender went with the process

        async def _boot():
            run_end.hold_owed()
            await run_end.send_owed()
            await self._settled()
        try:
            asyncio.run(_boot())
        finally:
            run_end._boot_read.clear()
        self._arrived(woken)

    def test_a_delivery_that_raises_before_its_row_is_sent_by_the_tick(self, temp_db, monkeypatch,
                                                                         woken):
        from services.scheduler import run_end
        real = delivery.resolve_delivery_person
        down = [True]

        async def _raises_once(*a, **k):
            if down and down.pop():
                raise RuntimeError("the store went away")
            return await real(*a, **k)
        monkeypatch.setattr(delivery, "resolve_delivery_person", _raises_once)

        async def _send():
            await run_end.send("run-dw")
            await self._settled()
        self._died(report=_send)
        assert _delegate_events("chat-dw") == [] and woken == []

        async def _tick():
            await run_end.tick()
            await self._settled()
        try:
            asyncio.run(_tick())
        finally:
            run_end._tick_sends.clear()
        self._arrived(woken)


class TestAFireTheLimitRefused:
    """A delegated fire the usage limit refused never runs: its row reads
    ``limit_exceeded``, its delegator reads that it was not run and why, on
    one card, and nobody is paged."""

    def test_its_delegator_reads_it_was_not_run_and_nobody_is_paged(self, temp_db, monkeypatch):
        from core import background
        from core.session import chat_rebuild
        from core.session.session_delivery import DeliveryOutcome
        from services.billing import usage_service
        from services.notifications import notification_manager
        from services.scheduler import runner, task_kinds
        pages: list[str] = []
        woken: list[str] = []

        async def _page(**kw):
            pages.append(kw.get("title", ""))

        async def _rebuild(chat_id, text, **kw):
            woken.append(text)
            return DeliveryOutcome("pump", chat_id=chat_id)
        monkeypatch.setattr(notification_manager, "fire_notification", _page)
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        monkeypatch.setattr(usage_service, "check_agent_limit", lambda agent: {"allowed": False})
        _owner()
        task_store.create_chat("chat-lim", "user-1", "pa")
        task_store.update_chat("chat-lim", session_id="sess-lim")
        # The row as ``delegate()`` makes it, its callback anchored on the chat.
        task_store.create_dynamic_task(
            "dyn-lim", "worker", "the lane", "do it", "cli", task_kinds.DELEGATE, None, None, None,
            600, "user-1", scope="agent", notification_mode="auto")
        task_store.update_dynamic_task_on_complete("dyn-lim", "pa", "Worker {{status}}: {{output}}",
                                                   "sess-lim", "chat-lim")
        task = scheduler._row_to_task(task_store.get_dynamic_task("dyn-lim"))

        async def _fire():
            run_id = await runner._execute_task(task, trigger_type="delegate")
            for _ in range(3):
                await asyncio.gather(*background.running("run_end"), *background.running("delivery"))
            return run_id
        run_id = asyncio.run(_fire())

        row = task_store.get_run(run_id)
        assert (row["status"], row["error_message"]) == ("limit_exceeded", "Agent usage limit exceeded")
        assert row["report_state"] == "sent"
        (event,) = _delegate_events("chat-lim")
        data = json.loads(event["event_data"])
        assert data["run_id"] == run_id
        assert data["output_text"] == '⚠ Delegated task "the lane" was not run: Agent usage limit exceeded'
        assert len(woken) == 1 and pages == []

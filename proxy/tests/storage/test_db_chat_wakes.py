"""A chat's stored wake is one record (``storage/chat/db_chat_wakes.py``).

A record keeps its run, ``since`` and its tries through every read, and
every site that puts a claimed record back puts it back through the one
``put_back``, as it was: the terminal that cannot take it, the sweep whose
delivery raised, the sweep's undelivered group, the terminal's hand-back at
its close, and a rebuild that keeps the wake for a later turn. A record of
2.0.0 and a plain string of 1.7.0 read with no run, ``since`` this process's
start and no tries.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from core.session import chat_rebuild, interactive_session, session_delivery
from core.session.session_delivery import DeliveryOutcome
from services.scheduler import delivery
from storage import database as task_store
from storage.chat import db_chat_wakes
from storage.pg import get_conn

OWNER, AGENT = "user-admin", "pa"
SINCE = "2026-11-20T08:00:00+00:00"


def _stored(chat_id: str) -> list[dict]:
    with get_conn() as conn:
        row = conn.execute("SELECT pending_delegate_wake FROM chats WHERE id = %s",
                           (chat_id,)).fetchone()
    return json.loads(row["pending_delegate_wake"] or "[]")


def _plant(chat_id: str, *records) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE chats SET pending_delegate_wake = %s WHERE id = %s",
                     (json.dumps(list(records)), chat_id))
        conn.commit()


def _record(run_id: str = "run-a", **extra) -> dict:
    return {"prompt": f"the report of {run_id}", "person": OWNER, "role": "admin", "by": "",
            "run_id": run_id, "since": SINCE, "tries": 2, **extra}


def _keys(record: dict) -> tuple:
    return record.get("run_id"), record.get("since"), record.get("tries")


@pytest.fixture
def chat():
    task_store.create_chat("c-wk", OWNER, AGENT)
    return "c-wk"


class TestTheRecord:
    def test_the_old_shapes_read_with_no_run_the_boots_time_and_no_tries(self):
        raw = json.dumps(["the 1.7.0 string",
                          {"prompt": "a 2.0.0 record", "person": OWNER, "role": "admin", "by": ""}])
        old, plain = db_chat_wakes.wake_records(raw)[::-1]
        for rec in (old, plain):
            assert "run_id" not in rec and "tries" not in rec
            assert rec["since"] == db_chat_wakes._BOOT_AT

    def test_a_record_keeps_its_three_keys_through_a_read_and_a_claim(self, chat):
        _plant(chat, _record())
        assert _keys(db_chat_wakes.wake_records(json.dumps([_record()]))[0]) == ("run-a", SINCE, 2)
        (claimed,) = task_store.claim_pending_wake_records(chat)
        assert _keys(claimed) == ("run-a", SINCE, 2)

    def test_the_first_store_is_now_with_no_tries_and_refuses_a_second_record_of_a_run(self, chat):
        assert task_store.append_pending_delegate_wake(chat, "a report", person=OWNER, run_id="run-b")
        assert not task_store.append_pending_delegate_wake(chat, "again", person=OWNER, run_id="run-b")
        (rec,) = _stored(chat)
        assert rec["run_id"] == "run-b" and "tries" not in rec and rec["since"] > SINCE

    def test_put_back_keeps_the_order_and_never_doubles_a_run(self, chat):
        task_store.append_pending_delegate_wake(chat, "newer", person=OWNER)
        assert task_store.put_back(chat, [_record()])
        assert not task_store.put_back(chat, [_record()])
        assert [r["prompt"] for r in _stored(chat)] == ["the report of run-a", "newer"]


class TestTheClaimOfAResult:
    def test_a_results_send_takes_its_own_record_and_leaves_the_others(self, chat, monkeypatch):
        """The send stores its run's record, then claims that record alone:
        the records of other runs stay as they were, in order."""
        from services.scheduler import shared
        from storage.automation import db_tasks, run_status
        handed: list[list[dict]] = []

        async def _rebuild(chat_id, text, **kw):
            handed.append(kw.get("records") or [])
            return DeliveryOutcome("pump", chat_id=chat_id)
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        _plant(chat, _record("run-a"), _record("run-b"))
        task_store.create_run("run-c", "dyn-c", AGENT, "delegate", None, "do it", task_type="delegate")
        db_tasks.end_run("run-c", run_status.COMPLETED, owes_report=True, completed_at=SINCE)
        task = shared.TaskDefinition(id="dyn-c", name="lane", agent=AGENT, prompt="do it")
        asyncio.run(delivery._do_deliver("", AGENT, "the report of run-c", task, chat_id=chat,
                                         output_text="done", run_id="run-c"))
        assert [[r["run_id"] for r in records] for records in handed] == [["run-c"]]
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2), ("run-b", SINCE, 2)]


async def _none(chat_id, text, **kw):
    hook = kw.get("on_outcome")
    outcome = DeliveryOutcome("none", chat_id=chat_id)
    if hook is not None:
        done = hook(outcome)
        if asyncio.iscoroutine(done):
            await done
    return outcome


class TestEveryPutBackKeepsTheKeys:
    def test_a_terminal_that_cannot_take_it(self, chat, monkeypatch):
        from core.config import spender
        monkeypatch.setattr(spender, "serves_lane", lambda *a, **k: True)
        monkeypatch.setattr(chat_rebuild, "wake_taker", lambda *a, **k: None)
        _plant(chat, _record())

        class _Terminal:
            chat_id, session_id, payer = chat, "s-term", ""

            def queue_prompt(self, text, source, **context):
                return None
        assert asyncio.run(delivery.hand_stored_wakes_to(_Terminal())) == 0
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2)]

    def test_a_terminal_takes_no_result_the_engine_refused_lately(self, chat, monkeypatch):
        """A result refused a minute ago stays stored through a terminal's
        start, and one refused six minutes ago with a try left goes into it."""
        from datetime import datetime, timedelta, timezone

        from core.config import spender
        monkeypatch.setattr(spender, "serves_lane", lambda *a, **k: True)
        monkeypatch.setattr(chat_rebuild, "wake_taker", lambda *a, **k: None)

        def _ago(minutes: int) -> str:
            return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()
        _plant(chat, _record("run-a", **{db_chat_wakes.REFUSED: _ago(1)}),
               _record("run-b", **{db_chat_wakes.REFUSED: _ago(6)}))
        queued: list[str] = []

        class _Terminal:
            chat_id, session_id, payer = chat, "s-term", ""

            def queue_prompt(self, text, source, **context):
                queued.append(context["record"]["run_id"])
                return 1
        assert asyncio.run(delivery.hand_stored_wakes_to(_Terminal())) == 1
        assert queued == ["run-b"]
        assert [r["run_id"] for r in _stored(chat)] == ["run-a"]

    def test_a_sweep_whose_delivery_raised(self, chat, monkeypatch):
        async def _raise(*a, **k):
            raise RuntimeError("a broken spawn")
        monkeypatch.setattr(delivery, "_redeliver_group", _raise)
        _plant(chat, _record(), _record("run-b"))
        asyncio.run(delivery._redeliver_chat(task_store.get_chat(chat)))
        assert sorted(_keys(r) for r in _stored(chat)) == [("run-a", SINCE, 2), ("run-b", SINCE, 2)]

    def test_a_sweeps_undelivered_group(self, chat, monkeypatch):
        monkeypatch.setattr(session_delivery, "deliver_prompt", _none)
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)
        asyncio.run(delivery._redeliver_group(task_store.get_chat(chat), records, person=OWNER,
                                              role="admin", by=""))
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2)]

    def test_a_terminals_hand_back_at_its_close(self, chat, monkeypatch):
        from core.events import stream_pump
        monkeypatch.setattr(session_delivery, "deliver_prompt", _none)
        monkeypatch.setattr(chat_rebuild, "judged_chat", lambda cid: False)
        monkeypatch.setattr(stream_pump, "replay_noted_wakes", lambda cid: None)
        (record,) = db_chat_wakes.wake_records(json.dumps([_record()]))
        sess = type("S", (), {"session_id": "s-term", "chat_id": chat})()
        asyncio.run(interactive_session._redeliver_pending(sess, [
            {"chat_id": chat, "text": record["prompt"], "source": "delegate_result_replay",
             "record": record}]))
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2)]

    @pytest.mark.parametrize("with_records", [True, False])
    def test_a_rebuild_that_keeps_the_wake(self, chat, monkeypatch, with_records):
        """With the records it was claimed from it puts them back; with none
        (a continuation's wake) its kept wake is a first store."""
        async def _keep(*a, **k):
            return chat_rebuild.KEEP
        monkeypatch.setattr(chat_rebuild, "_wake_place", _keep)
        monkeypatch.setattr(session_delivery, "deliver_prompt", _none)
        records = db_chat_wakes.wake_records(json.dumps([_record()])) if with_records else None
        out = asyncio.run(chat_rebuild.rebuild_and_resume(
            chat, "the report of run-a", source="delegate_result_replay", person=OWNER,
            role="admin", mode=chat_rebuild.CHAT_OWN_MODE, kind="dashboard",
            build=chat_rebuild.AS_CHAT, cap="admin", records=records))
        assert out.path == chat_rebuild.KEPT
        (kept,) = _stored(chat)
        if with_records:
            assert _keys(kept) == ("run-a", SINCE, 2)
        else:
            assert "run_id" not in kept and "tries" not in kept and kept["since"] > SINCE


class _EchoLayer:
    """The echo turn's layer: its send waits for ``go``, then asks the mark
    right before its frame, as a real layer does (``prompt_handed``)."""

    def __init__(self) -> None:
        self.go = asyncio.Event()
        self.sent: list[str] = []
        self._lock = asyncio.Lock()

    def session_lock(self, session_id):
        return self._lock

    async def send_message(self, session_id, prompt):
        from core.events.common_events import DONE, TEXT, CommonEvent
        from core.execution_layer import prompt_handed
        await self.go.wait()
        if not prompt_handed():
            return
        self.sent.append(prompt)
        yield CommonEvent(type=TEXT, data={"content": "taken up"})
        yield CommonEvent(type=DONE, data={})


def _quiet_notes(monkeypatch) -> None:
    from core.events.stream_pump import notification_manager as pump_notes
    from services.notifications import notification_manager

    async def _quiet(*a, **k):
        return None
    monkeypatch.setattr(pump_notes, "fire_ephemeral", _quiet)
    monkeypatch.setattr(notification_manager, "fire_notification", _quiet)


class TestAHolderCancelledBeforeItsSend:
    """A delivery cancelled before a rung took its records puts them back,
    once and as they were; from the moment its echo pump registers they
    are that pump's, which puts them back only when its prompt never went
    out. A sweep cancelled in a group puts back only the groups it never
    offered."""

    @staticmethod
    def _parked_start(monkeypatch, held: dict) -> None:
        """The ladder starts a session: its slot is reserved, then it waits
        for the person's role read again (``_role_after_wait``) until
        cancelled; ``held["waiting"]`` is set once it waits."""
        from types import SimpleNamespace

        from core import concurrency

        async def _reserve(*a, **k):
            return "reserved"

        async def _role_after_wait(*a, **k):
            held["waiting"].set()
            await asyncio.Event().wait()

        async def _rebuild(chat_id, text, **kw):
            return await delivery._reserve_and_spawn(
                None, None, "s-wk", AGENT, text, user_sub=OWNER, role="admin", chat_id=chat_id,
                chat_row=None, exec_path="claude-code-cli", target="m-1", built=None, compute_row=None,
                pin="", vis=SimpleNamespace(available_scopes=()), username="", dead=None, fresh=False,
                live_ids=(), permission_mode="default", client_type="", build=chat_rebuild.AS_WAKE,
                driven_by="", cap=kw.get("cap") or "")
        monkeypatch.setattr(concurrency, "reserve_background", _reserve)
        monkeypatch.setattr("services.scheduler.wake_session._role_after_wait", _role_after_wait)
        monkeypatch.setattr("services.scheduler.wake_session._release_wake_slot", lambda *a: None)
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)

    def test_a_wake_typed_into_a_started_terminal_is_its_take(self, chat, monkeypatch):
        """The one-shot rung's terminal road types the wake into the terminal
        it started and waits for that turn in the delivering task: from the
        typing on the terminal holds the result, so a cancel in the wait (the
        platform's stop) puts nothing back beside it."""
        from types import SimpleNamespace

        from core.session import warmup_registry
        from services.scheduler import wake_session

        class _Term:
            alive, has_viewer, on_turn_complete, chat_terminal_rewarmed = True, False, None, False

            def __init__(self) -> None:
                self.typed: list[str] = []

            def submit_prompt(self, text, *, settle=False):
                self.typed.append(text)
                return True
        term = _Term()

        class _Layer:
            async def start_session(self, sid, cfg):
                return None

        async def _noop(*a, **k):
            return None

        async def _opened(isess, seconds):
            return True
        monkeypatch.setattr(interactive_session, "get", lambda sid: term)
        monkeypatch.setattr(warmup_registry, "register", _noop)
        monkeypatch.setattr(warmup_registry, "unregister", _noop)
        monkeypatch.setattr(wake_session, "_arm_chat_queue", lambda cid: None)
        monkeypatch.setattr(wake_session, "_wait_turn_open", _opened)
        monkeypatch.setattr(wake_session.session_closing, "end", lambda opened: None)

        async def _rebuild(chat_id, text, **kw):
            cfg = SimpleNamespace(user_sub=OWNER, interactive=False, chat_id="", interactive_theme="")
            await wake_session._rewarm_interactive_and_wake(
                _Layer(), "s-wk", AGENT, text, chat_id=chat_id, base_cfg=cfg, chat_row={"id": chat_id})
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)

        async def scenario() -> None:
            sweep = asyncio.create_task(delivery._redeliver_group(
                task_store.get_chat(chat), records, person=OWNER, role="admin", by=""))
            for _ in range(500):
                if term.typed:
                    break
                await asyncio.sleep(0.01)
            assert term.typed == ["the report of run-a"]
            await asyncio.sleep(0.05)               # the wake's turn runs in the terminal
            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep
        asyncio.run(scenario())
        assert _stored(chat) == []

    @pytest.mark.parametrize("rung", ["pty", "pump", "steer"])
    def test_a_group_a_rung_took_is_not_put_back_at_a_later_cancel(self, chat, monkeypatch, rung):
        """A rung that took the group (a terminal's queue, a running turn's
        system queue, a steer) answers the hook at once: the take is marked
        there, so a cancel in what the ladder does after it puts nothing back
        beside the holder."""
        held: dict = {}

        async def _rebuild(chat_id, text, **kw):
            done = kw["on_outcome"](DeliveryOutcome(rung, chat_id=chat_id))
            if asyncio.iscoroutine(done):
                await done
            held["taken"].set()
            await asyncio.Event().wait()            # the ladder's later reads
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)

        async def scenario() -> None:
            held["taken"] = asyncio.Event()
            sweep = asyncio.create_task(delivery._redeliver_group(
                task_store.get_chat(chat), records, person=OWNER, role="admin", by=""))
            await asyncio.wait_for(held["taken"].wait(), 5)
            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep
        asyncio.run(scenario())
        assert _stored(chat) == []

    @pytest.mark.parametrize("holder", ["a sweep's group", "a result's wake"])
    def test_a_cancel_in_the_first_reads_puts_the_wake_back_once(self, chat, monkeypatch, holder):
        """Cancelled from its hand-over on, before any rung: in the group's
        or the result's first reads (whose person, its build), the claimed
        record goes back, once."""
        import threading
        import time
        from types import SimpleNamespace
        started = threading.Event()
        real = chat_rebuild.wake_build

        def _slow_build(*a, **k):
            started.set()
            time.sleep(0.5)
            return real(*a, **k)
        monkeypatch.setattr(chat_rebuild, "wake_build", _slow_build)
        _plant(chat, _record())
        (record,) = task_store.claim_pending_wake_records(chat)
        task = SimpleNamespace(id="t-1", name="the lane", agent=AGENT, role_cap="")

        async def scenario() -> None:
            if holder == "a sweep's group":
                offer = delivery._redeliver_group(task_store.get_chat(chat), [record], person=OWNER,
                                                  role="admin", by="")
            else:
                offer = delivery._wake_with(record, "s-wk", AGENT, record["prompt"], task, chat_id=chat,
                                            person=OWNER, role="admin", by="",
                                            target_chat=task_store.get_chat(chat), delegate_event={},
                                            run_id="run-a")
            running = asyncio.create_task(offer)
            for _ in range(300):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
            await asyncio.sleep(0.6)                # the read's thread ends
        asyncio.run(scenario())
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2)]

    @pytest.mark.parametrize("holder", ["a sweep's group", "a result's wake"])
    def test_a_cancel_while_the_hook_stores_the_group_stores_it_once(self, chat, monkeypatch, holder):
        """No rung took the wake and the hook is storing it again when the
        delivery is cancelled: the hook's work goes on to its end, once."""
        import threading
        import time
        from types import SimpleNamespace
        started = threading.Event()
        real = delivery.wake_role
        calls: list[int] = []

        def _slow_role(*a, **k):
            calls.append(1)
            if len(calls) == (2 if holder == "a sweep's group" else 1):   # the hook's own read
                started.set()
                time.sleep(0.4)
            return real(*a, **k)

        async def _rebuild(chat_id, text, **kw):
            await kw["on_outcome"](DeliveryOutcome("none", chat_id=chat_id, tried=True))
            return DeliveryOutcome("none", chat_id=chat_id)
        monkeypatch.setattr(delivery, "wake_role", _slow_role)
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)

        task = SimpleNamespace(id="t-1", name="the lane", agent=AGENT, role_cap="")

        async def scenario() -> None:
            if holder == "a sweep's group":
                offer = delivery._redeliver_group(task_store.get_chat(chat), records, person=OWNER,
                                                  role="admin", by="")
            else:
                offer = delivery._wake_with(records[0], "s-wk", AGENT, records[0]["prompt"], task,
                                            chat_id=chat, person=OWNER, role="admin", by="",
                                            target_chat=task_store.get_chat(chat), delegate_event={},
                                            run_id="run-a")
            sweep = asyncio.create_task(offer)
            for _ in range(300):
                if started.is_set():
                    break
                await asyncio.sleep(0.01)
            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep
            await asyncio.sleep(0.8)                # the hook's own work ends
        asyncio.run(scenario())
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2)]

    def test_a_kept_result_with_no_run_cancelled_after_its_store_is_stored_once(self, chat, monkeypatch):
        """Another turn holds the chat, so the ladder keeps the job's result:
        its store marks the take, and a cancel in the reads after it stores
        nothing a second time (``put_back`` knows a record by its run)."""
        held: dict = {"calls": 0}

        async def _wake_place(*a, **k):
            held["calls"] += 1
            if held["calls"] == 1:
                return chat_rebuild.KEEP              # another person's turn holds the chat
            held["waiting"].set()                     # the re-check after the store
            await asyncio.Event().wait()
        monkeypatch.setattr(chat_rebuild, "_wake_place", _wake_place)
        assert task_store.append_pending_delegate_wake(chat, "the job's answer", person=OWNER, role="",
                                                       by="", cap="manager")

        async def scenario() -> None:
            held["waiting"] = asyncio.Event()
            offer = asyncio.create_task(delivery._redeliver_chat(task_store.get_chat(chat)))
            await asyncio.wait_for(held["waiting"].wait(), 10)
            assert [r["prompt"] for r in _stored(chat)] == ["the job's answer"]   # the keep stored it
            offer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await offer
        asyncio.run(scenario())
        assert [r["prompt"] for r in _stored(chat)] == ["the job's answer"]

    def test_a_job_result_with_no_run_goes_back_once_when_its_offer_is_cancelled(self, chat, monkeypatch):
        """A tool job's result is stored with no run and offered at once by
        its chat's sweep in a task of its own (``_redeliver_chat``): cancelled
        while its start waits (the platform's stop cancels that task), the
        record goes back once, never twice, with its cap and its person."""
        held: dict = {}
        self._parked_start(monkeypatch, held)
        assert task_store.append_pending_delegate_wake(chat, "the job's answer", person=OWNER, role="",
                                                       by="", cap="manager")

        async def scenario() -> None:
            held["waiting"] = asyncio.Event()
            offer = asyncio.create_task(delivery._redeliver_chat(task_store.get_chat(chat)))
            await asyncio.wait_for(held["waiting"].wait(), 5)
            assert _stored(chat) == []
            offer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await offer
        asyncio.run(scenario())
        (back,) = _stored(chat)
        assert back["prompt"] == "the job's answer" and "run_id" not in back
        assert (back["person"], back.get("cap")) == (OWNER, "manager")

    def test_a_start_cancelled_between_its_slot_and_its_send_puts_its_result_back(self, chat, monkeypatch):
        from types import SimpleNamespace

        from core import concurrency
        held: dict = {}

        async def _reserve(*a, **k):
            return "reserved"

        async def _role_after_wait(*a, **k):
            held["waiting"].set()           # the slot is taken, the role is read again
            await asyncio.Event().wait()

        async def _rebuild(chat_id, text, **kw):
            return await delivery._reserve_and_spawn(
                None, None, "s-wk", AGENT, text, user_sub=OWNER, role="admin", chat_id=chat_id,
                chat_row=None, exec_path="claude-code-cli", target="m-1", built=None, compute_row=None,
                pin="", vis=SimpleNamespace(available_scopes=()), username="", dead=None, fresh=False,
                live_ids=(), permission_mode="default", client_type="", build=chat_rebuild.AS_WAKE,
                driven_by="", cap="")
        monkeypatch.setattr(concurrency, "reserve_background", _reserve)
        monkeypatch.setattr("services.scheduler.wake_session._role_after_wait", _role_after_wait)
        monkeypatch.setattr("services.scheduler.wake_session._release_wake_slot", lambda *a: None)
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)

        async def scenario() -> None:
            held["waiting"] = asyncio.Event()
            sweep = asyncio.create_task(delivery._redeliver_group(
                task_store.get_chat(chat), records, person=OWNER, role="admin", by=""))
            await asyncio.wait_for(held["waiting"].wait(), 5)
            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep
        asyncio.run(scenario())
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2)]

    def test_a_start_cancelled_after_its_echo_pump_registered_puts_nothing_back(self, chat, monkeypatch):
        from core.events import stream_pump
        from services.scheduler import lanes
        _quiet_notes(monkeypatch)
        with get_conn() as conn:
            conn.execute("UPDATE chats SET session_id = 's-wk' WHERE id = %s", (chat,))
            conn.commit()
        held: dict = {}

        async def _rebuild(chat_id, text, **kw):
            return await lanes._run_echo_turn_pumped(held["layer"], "s-wk", chat_id, AGENT, text,
                                                     person=OWNER, source="delegate_result_replay")
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)

        async def scenario() -> None:
            layer = held["layer"] = _EchoLayer()
            sweep = asyncio.create_task(delivery._redeliver_group(
                task_store.get_chat(chat), records, person=OWNER, role="admin", by=""))
            try:
                for _ in range(500):
                    if stream_pump._active_pumps.get(chat) is not None:
                        break
                    await asyncio.sleep(0.01)
                pump = stream_pump._active_pumps[chat]
                assert [r["run_id"] for r in pump.carried] == ["run-a"]
                sweep.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await sweep
                assert _stored(chat) == []          # the pump's, not the sweep's
                layer.go.set()
                await asyncio.wait_for(asyncio.shield(pump._task), 10)
                assert layer.sent == ["the report of run-a"]
            finally:
                stream_pump._active_pumps.pop(chat, None)
                stream_pump._chat_streaming_state.pop(chat, None)
        asyncio.run(scenario())
        assert _stored(chat) == []

    def test_a_sweep_cancelled_in_its_second_group_puts_back_only_the_groups_not_offered(self, monkeypatch):
        """A first group the rule dropped (a wake of nobody below the editor
        role that nothing keeps), a second in flight, a third never offered:
        the first stays dropped and the others are back once each."""
        from core.session.session_kind import TASK_CHAT_OWNER_PREFIX
        task_store.create_chat("c-sw", f"{TASK_CHAT_OWNER_PREFIX}{AGENT}", AGENT)
        offered: list[str] = []
        held: dict = {}

        async def _rebuild(chat_id, text, **kw):
            offered.append(text)
            if text == "dropped":
                await kw["on_outcome"](DeliveryOutcome("none", chat_id=chat_id))
                return DeliveryOutcome("none", chat_id=chat_id)
            held["waiting"].set()
            await asyncio.Event().wait()
        monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _rebuild)
        _plant("c-sw",
               {"prompt": "dropped", "person": "", "role": "member", "by": "", "since": SINCE},
               {"prompt": "in flight", "person": OWNER, "role": "admin", "by": "", "since": SINCE},
               _record("run-c"))

        async def scenario() -> None:
            held["waiting"] = asyncio.Event()
            sweep = asyncio.create_task(delivery._redeliver_chat(task_store.get_chat("c-sw")))
            await asyncio.wait_for(held["waiting"].wait(), 5)
            sweep.cancel()
            with pytest.raises(asyncio.CancelledError):
                await sweep
        asyncio.run(scenario())
        assert offered == ["dropped", "in flight"]
        assert sorted(r["prompt"] for r in _stored("c-sw")) == ["in flight", "the report of run-c"]


class TestASystemPromptOnARunningTurn:
    """The pump queue's rung (``queue_pump_prompt``) carries the records a
    prompt was claimed from: a pump that closes with it still queued puts
    them back as they were, a frame that never went out keeps it queued for
    that close, and a text that came with none is stored as a first wake."""

    @staticmethod
    def _pump(chat_id: str):
        from core.events import stream_pump
        producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
        pump = stream_pump.ChatStreamPump(chat_id=chat_id, session_id="s-wk", producer=producer,
                                          event_queue=asyncio.Queue(), perm_queue=None)
        pump.system_queue_consumer = True
        pump.queue_closed = False           # its producer drains the queue until it closes it
        stream_pump._active_pumps[chat_id] = pump
        return pump, producer

    @staticmethod
    def _gone(chat_id: str, producer) -> None:
        from core.events import stream_pump
        stream_pump._active_pumps.pop(chat_id, None)
        producer.cancel()

    def test_a_system_prompt_left_in_a_closed_pump_keeps_its_records(self, chat, monkeypatch):
        import startup
        from core.events import chat_writer
        from core.session import session_state
        from core.session.state import pump_bridge
        monkeypatch.setattr(pump_bridge, "_queue_pump_message_fn", startup._queue_on_pump)
        _plant(chat, _record(), _record("run-b"))
        records = task_store.claim_pending_wake_records(chat)

        async def scenario() -> None:
            pump, producer = self._pump(chat)
            try:
                outcome = await session_delivery.deliver_prompt(
                    chat, "the reports", source="delegate_result_replay", session_id="s-wk",
                    agent=AGENT, role="admin", allow_pty=False, allow_ws=False, records=records)
                assert outcome.path == "pump" and _stored(chat) == []
                assert session_state.queue_pump_prompt(chat, "a check back", system=True)
                pump.close_queue()
                await chat_writer.drain(chat, timeout=5)
            finally:
                self._gone(chat, producer)
        asyncio.run(scenario())
        stored = _stored(chat)
        assert [_keys(r) for r in stored[:2]] == [("run-a", SINCE, 2), ("run-b", SINCE, 2)]
        assert stored[2]["prompt"] == "a check back" and "run_id" not in stored[2]

    @pytest.mark.parametrize("said", ["refused", "nothing"])
    def test_a_system_prompt_whose_frame_never_went_out_goes_back_with_its_records(self, chat, said):
        from core import execution_layer
        from core.events import chat_writer
        from core.session.session_state import SystemPrompt
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)

        async def scenario() -> None:
            pump, producer = self._pump(chat)
            try:
                with execution_layer.watching_prompt(pump):
                    assert execution_layer.prompt_handed()      # the turn before it was taken

                    async def _refused(text):
                        if said == "nothing":                   # the layer wrote no frame, said no error
                            return False
                        assert execution_layer.prompt_handed()
                        execution_layer.prompt_refused()        # the link closed meanwhile
                        return True
                    pump.system_queue.append(SystemPrompt("the report", records))
                    assert await pump.send_system_prompt(_refused)          # failed: nothing more goes
                assert pump.sent and [str(p) for p in pump.system_queue] == ["the report"]
                pump.close_queue()
                await chat_writer.drain(chat, timeout=5)
            finally:
                self._gone(chat, producer)
        asyncio.run(scenario())
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2)]

    @pytest.mark.parametrize("closed_first", [False, True], ids=["a person's stop", "the queue closed first"])
    def test_a_system_prompt_cancelled_before_its_frame_keeps_its_records(self, chat, closed_first):
        """A cancel of the producer while the send still waits before the
        layer's mark (its upload barrier, a person's Stop, the stop's abort):
        the prompt was never sent, so its records go back, to the queue's head
        while the queue is open and to the store once it is closed."""
        from core import execution_layer
        from core.events import chat_writer
        from core.session.session_state import SystemPrompt
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)

        async def scenario() -> None:
            pump, producer = self._pump(chat)
            waiting = asyncio.Event()
            try:
                async def _send(text):          # the layer's waits before its mark
                    waiting.set()
                    await asyncio.sleep(3600)
                    return False

                async def _produce():
                    with execution_layer.watching_prompt(pump):
                        assert execution_layer.prompt_handed()      # the turn before it went out
                        pump.system_queue.append(SystemPrompt("the report", records))
                        await pump.send_system_prompt(_send)
                task = asyncio.create_task(_produce())
                await asyncio.wait_for(waiting.wait(), 5)
                if closed_first:
                    pump.close_queue()                              # the pump's end, then its cancel
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                if not closed_first:
                    pump.close_queue()                              # the pump's end after a Stop
                await chat_writer.drain(chat, timeout=5)
            finally:
                self._gone(chat, producer)
        asyncio.run(scenario())
        assert [_keys(r) for r in _stored(chat)] == [("run-a", SINCE, 2)]

    @pytest.mark.parametrize("ends", ["a person's stop", "the queue closed first", "refused"])
    def test_a_system_prompt_with_no_record_whose_frame_never_went_out_is_stored_as_a_first_wake(
            self, chat, ends):
        """A text queued with no record (a scheduled continuation behind a
        running turn), cancelled before the layer's mark or refused: it was
        never sent, so it waits at the queue's head and, once the queue is
        closed, is stored as a first wake, as ``close_queue`` stores one
        still queued."""
        from core import execution_layer
        from core.events import chat_writer

        async def scenario() -> None:
            pump, producer = self._pump(chat)
            waiting = asyncio.Event()
            try:
                async def _send(text):          # the layer's waits before its mark
                    if ends == "refused":
                        assert execution_layer.prompt_handed()
                        execution_layer.prompt_refused()        # the link closed meanwhile
                        return True
                    waiting.set()
                    await asyncio.sleep(3600)
                    return False

                async def _produce():
                    with execution_layer.watching_prompt(pump):
                        assert execution_layer.prompt_handed()      # the turn before it went out
                        pump.system_queue.append("a check back")
                        return await pump.send_system_prompt(_send)
                task = asyncio.create_task(_produce())
                if ends == "refused":
                    assert await task                               # failed: nothing more goes
                    assert pump.system_queue == ["a check back"]
                else:
                    await asyncio.wait_for(waiting.wait(), 5)
                    if ends == "the queue closed first":
                        pump.close_queue()                          # the pump's end, then its cancel
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                pump.close_queue()
                await chat_writer.drain(chat, timeout=5)
            finally:
                self._gone(chat, producer)
        asyncio.run(scenario())
        (stored,) = _stored(chat)
        assert stored["prompt"] == "a check back" and "run_id" not in stored and not stored.get("tries")

    def test_a_system_prompt_whose_frame_was_taken_stays_taken_when_a_later_frame_is_refused(self, chat):
        """The prompt's own frame went out, and the same send's next frame
        (its turn-end loop) was refused: the prompt's turn ran, so its records
        are not put back."""
        from core import execution_layer
        from core.events import chat_writer
        from core.session.session_state import SystemPrompt
        _plant(chat, _record())
        records = task_store.claim_pending_wake_records(chat)

        async def scenario() -> None:
            pump, producer = self._pump(chat)
            try:
                with execution_layer.watching_prompt(pump):
                    assert execution_layer.prompt_handed()      # the turn before it went out

                    async def _send(text):
                        assert execution_layer.prompt_handed()  # the prompt's own frame
                        assert execution_layer.prompt_handed()  # the same send's next frame
                        execution_layer.prompt_refused()        # refused
                        return True
                    pump.system_queue.append(SystemPrompt("the report", records))
                    await pump.send_system_prompt(_send)
                assert pump.system_queue == []
                pump.close_queue()
                await chat_writer.drain(chat, timeout=5)
            finally:
                self._gone(chat, producer)
        asyncio.run(scenario())
        assert _stored(chat) == []

    @staticmethod
    def _prompt_turns(chat: str, monkeypatch, prompts: list[tuple]) -> list:
        """A pump whose first turn answered, then each ``(SystemPrompt,
        turn)`` of ``prompts`` sent from its queue (``send_system_prompt``),
        its own frame written, its engine turn as ``turn`` says: "lost",
        "said nothing", "refused at its limit", "answered", "never went out"
        or "stopped" (its person pressed Stop). Returns the people told."""
        from core import execution_layer
        from core.events import chat_writer, stream_pump, turn_ending
        from core.events.common_events import (
            DONE,
            ERROR,
            PRODUCER_DONE,
            TEXT,
            CommonEvent,
        )
        from services.notifications import notification_manager
        told: list = []

        async def _quiet(*a, **k):
            return None

        async def _told(title, body, **kw):
            told.append(kw.get("target"))
        monkeypatch.setattr(stream_pump.notification_manager, "fire_ephemeral", _quiet)
        monkeypatch.setattr(notification_manager, "fire_notification", _told)

        async def scenario() -> None:
            eq: asyncio.Queue = asyncio.Queue()
            pump: stream_pump.ChatStreamPump

            def _send_as(turn: str):
                async def _send(text):
                    assert execution_layer.prompt_handed()      # the prompt's own frame
                    if turn == "never went out":
                        execution_layer.prompt_refused()        # the link closed meanwhile
                        return True
                    if turn == "answered":
                        await eq.put(CommonEvent(type=TEXT, data={"content": "taken up"}))
                    if turn == "stopped":
                        pump.stopped, pump.stop_by = True, chat_rebuild.STOP_BY_PERSON   # the Stop's handler
                        stop = turn_ending.TurnEnding(reason=turn_ending.STOPPED)
                        await eq.put(CommonEvent(type=ERROR, data={"message": "", "ending": stop.as_dict()}))
                        return True
                    if turn in ("lost", "refused at its limit"):
                        ended = (turn_ending.TurnEnding(reason=turn_ending.LOST, detail="the link dropped")
                                 if turn == "lost" else
                                 turn_ending.TurnEnding(reason=turn_ending.LIMIT, detail="You've hit your limit"))
                        await eq.put(CommonEvent(type=ERROR, data={"message": ended.detail,
                                                                   "ending": ended.as_dict()}))
                        return True
                    await eq.put(CommonEvent(type=DONE, data={}))
                    return False
                return _send

            async def _produce():
                await eq.put(CommonEvent(type=TEXT, data={"content": "the turn before"}))
                await eq.put(CommonEvent(type=DONE, data={}))
                with execution_layer.watching_prompt(pump):
                    assert execution_layer.prompt_handed()      # the turn before went out
                    for prompt, _ in prompts:
                        pump.system_queue.append(prompt)
                    for _, turn in prompts:
                        if await pump.send_system_prompt(_send_as(turn)):
                            break
                await eq.put(CommonEvent(type=PRODUCER_DONE, data={}))

            producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
            pump = stream_pump.ChatStreamPump(chat_id=chat, session_id="s-wk", producer=producer,
                                              event_queue=eq, perm_queue=None, chat_owner=OWNER,
                                              chat_agent=AGENT)
            pump.system_queue_consumer = True
            pump.queue_closed = False
            stream_pump._active_pumps[chat] = pump
            producing = asyncio.create_task(_produce())
            try:
                await pump.start()
                await producing
                await chat_writer.drain(chat, timeout=5)
            finally:
                stream_pump._active_pumps.pop(chat, None)
                stream_pump._chat_streaming_state.pop(chat, None)
                producer.cancel()
        asyncio.run(scenario())
        return told

    @pytest.mark.parametrize("turn", ["lost", "said nothing", "refused at its limit", "answered",
                                      "never went out", "stopped"])
    def test_a_system_prompt_whose_turn_ended_before_it_answered_goes_back_as_a_second_copy(
            self, chat, monkeypatch, turn):
        """The reader's probe C: a result queued behind a running turn, its
        frame written, and its own engine turn ended before it answered
        anything (lost, a frame the computer did not answer, a turn that
        said nothing): its records go back with the second copy's line and
        one try, as on the page, and one the engine refused goes back as a
        refused wake, its person told. The turn before it answered, which
        says nothing of this one. A prompt whose turn answered took them up,
        and one whose frame never went out goes back as it was, once. After
        its person's Stop only a message in the chat offers it."""
        from core.session.session_state import SystemPrompt
        _plant(chat, _record(tries=1))
        records = task_store.claim_pending_wake_records(chat)
        told = self._prompt_turns(chat, monkeypatch, [(SystemPrompt("the report", records), turn)])
        if turn == "answered":
            assert _stored(chat) == []
            return
        if turn == "never went out":
            assert [(_keys(r), r["prompt"]) for r in _stored(chat)] == [(("run-a", SINCE, 1),
                                                                          "the report of run-a")]
            return
        (back,) = _stored(chat)
        assert back["prompt"] == delivery.SECOND_COPY + "\n\nthe report of run-a"
        refused = turn == "refused at its limit"
        assert _keys(back) == ("run-a", SINCE, delivery.WAKE_RETRY_TRIES if turn == "stopped" else 2)
        assert bool(back.get(db_chat_wakes.REFUSED)) is refused and bool(back.get(db_chat_wakes.UNANSWERED)) is not refused
        assert told == ([OWNER] if refused else [])

    def test_a_prompt_whose_turn_said_nothing_goes_back_when_the_next_prompts_turn_begins(
            self, chat, monkeypatch):
        """Two results queued one behind the other: the first one's turn said
        nothing and the second one's answered. The first goes back as a
        second copy, the second was taken up."""
        from core.session.session_state import SystemPrompt
        _plant(chat, _record("run-a"), _record("run-b"))
        first, second = ([r] for r in task_store.claim_pending_wake_records(chat))
        self._prompt_turns(chat, monkeypatch, [(SystemPrompt("report a", first), "said nothing"),
                                               (SystemPrompt("report b", second), "answered")])
        assert [(r["run_id"], r["prompt"].startswith(delivery.SECOND_COPY)) for r in _stored(chat)] == [
            ("run-a", True)]

    def test_a_later_send_the_computer_refused_leaves_the_first_turns_records_sent(self, chat):
        """A pump's first prompt went out with the records it carries; a
        later send of the same pump (a nudge, a queued prompt) refused by
        the computer leaves them that turn's: nothing goes back twice."""
        from core import execution_layer
        _plant(chat, _record())

        async def scenario() -> None:
            pump, producer = self._pump(chat)
            try:
                pump.carried = task_store.claim_pending_wake_records(chat)
                with execution_layer.watching_prompt(pump):
                    assert execution_layer.prompt_handed()      # the first turn's frame
                    assert execution_layer.prompt_handed()      # a later send
                    execution_layer.prompt_refused()
                assert pump.sent
                await pump.give_back_unsent()
            finally:
                self._gone(chat, producer)
        asyncio.run(scenario())
        assert _stored(chat) == []

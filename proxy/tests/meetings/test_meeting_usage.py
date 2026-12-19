"""A meeting's turns count on the account and the payer that served each
speaker when that turn ended (``_MeetingRun._record_turn`` stamps them on the
cost event, the pump writes one usage row per account,
``pump_rows.meeting_rows``)."""

import asyncio
import json

import pytest

from core.events.common_events import CommonEvent
from core.events.stream_pump import ChatStreamPump
from services.engines import subscription_pool as sp
from services.meetings import meeting_orchestrator as MO
from services.meetings.meeting_turns import TurnResult
from storage import database as task_store

MEETING = {"max_turns": 10, "moderator": "ana", "active_participants": json.dumps(["ana", "bob"])}
SESSIONS = {"ana": "s-ana", "bob": "s-bob"}


@pytest.fixture
def bound(monkeypatch):
    """Two speakers' sessions bound in the pool's memory: Ana's on her own
    account she pays for, Bob's on the shared subscriptions."""
    monkeypatch.setattr(MO.task_store, "add_meeting_turn", lambda *a, **k: None)
    with sp._session_maps_lock:
        sp._session_subscriptions.update({"s-ana": "sub-ana", "s-bob": "sub-shared"})
        sp._session_binding_ctx.update({"s-ana": ("claude-code-cli", "user-ana"),
                                        "s-bob": ("codex-cli", "")})
    yield
    release()


def release(*sids: str) -> None:
    with sp._session_maps_lock:
        for sid in sids or tuple(SESSIONS.values()):
            sp._session_subscriptions.pop(sid, None)
            sp._session_binding_ctx.pop(sid, None)


async def _meeting(chat_id: str, owner: str, scope: str) -> tuple[MO._MeetingRun, ChatStreamPump]:
    task_store.create_chat(chat_id, owner, "a1", "auto", source_type="meeting")
    producer = asyncio.get_event_loop().create_task(asyncio.sleep(3600))
    pump = ChatStreamPump(chat_id=chat_id, session_id=f"meeting-{chat_id}", producer=producer,
                          event_queue=asyncio.Queue(), perm_queue=None, scope=scope, source_type="meeting")
    return MO._MeetingRun(f"m-{chat_id}", dict(SESSIONS), asyncio.Queue(), pump, dict(MEETING)), pump


async def _rows(run: MO._MeetingRun, pump: ChatStreamPump, monkeypatch) -> list[dict]:
    """The pump reads every cost event the meeting queued, then writes its
    usage as its end does."""
    from core.events import pump_rows
    from services.billing import usage_service
    written: list[dict] = []
    monkeypatch.setattr(usage_service, "record_turn_usage", written.extend)
    while not run.event_queue.empty():
        event = run.event_queue.get_nowait()
        if isinstance(event, CommonEvent):
            await pump._process_event(event)
    snap = pump._usage_snapshot()
    pump_rows._record_usage(task_store.get_chat(pump.chat_id), snap)
    pump.producer.cancel()
    return [row for row in written if row.get("message_count") is not None]


def _by_account(rows: list[dict]) -> dict[str, dict]:
    return {row["source_key"]: row for row in rows if row["cost_usd"]}


@pytest.mark.asyncio
async def test_a_meeting_turn_counts_on_the_account_that_answered(temp_db, bound, monkeypatch):
    run, pump = await _meeting("mt-1", "user-admin", "agent")
    await run._record_turn(TurnResult(agent="ana", events=[], content="a", cost=0.02, cost_is_delta=True))
    await run._record_turn(TurnResult(agent="bob", events=[], content="b", cost=0.03, cost_is_delta=True))
    rows = _by_account(await _rows(run, pump, monkeypatch))
    assert set(rows) == {"sub-ana", "sub-shared"}
    assert rows["sub-ana"]["cost_usd"] == pytest.approx(0.02)
    assert rows["sub-shared"]["cost_usd"] == pytest.approx(0.03)
    # Ana pays for her own account; the shared subscriptions are the agent's.
    assert rows["sub-ana"]["user_sub"] == "user-ana" and rows["sub-ana"]["scope"] == "user"
    assert rows["sub-shared"]["scope"] == "agent"
    assert sum(row["cost_usd"] for row in rows.values()) == pytest.approx(0.05)


@pytest.mark.asyncio
async def test_a_speaker_closed_before_the_pump_reads_still_counts_on_its_account(temp_db, bound, monkeypatch):
    """A failed or closing participant's binding goes before the pump reads
    the turn's event: the turn still counts on the account that served it."""
    run, pump = await _meeting("mt-2", "user-admin", "agent")
    await run._record_turn(TurnResult(agent="ana", events=[], content="a", cost=0.04, cost_is_delta=True))
    release("s-ana")
    rows = _by_account(await _rows(run, pump, monkeypatch))
    assert set(rows) == {"sub-ana"} and rows["sub-ana"]["cost_usd"] == pytest.approx(0.04)


@pytest.mark.asyncio
async def test_a_failed_turn_still_counts_the_calls_it_made(temp_db, bound, monkeypatch):
    """A participant lost in the middle of its turn leaves the meeting, and the
    calls its turn made count on the account that served it."""
    monkeypatch.setattr(MO.task_store, "remove_active_participant", lambda *a, **k: None)
    run, pump = await _meeting("mt-fail", "user-admin", "agent")
    await run._apply_result(TurnResult(agent="bob", events=[], cost=0.04, cost_is_delta=True,
                                       tools_called={"_failed"}), {"bob"})
    assert "bob" not in run.active_participants
    rows = _by_account(await _rows(run, pump, monkeypatch))
    assert set(rows) == {"sub-shared"} and rows["sub-shared"]["cost_usd"] == pytest.approx(0.04)


@pytest.mark.asyncio
async def test_a_persons_meeting_in_a_chat_not_theirs_counts_on_its_convener(temp_db, bound, monkeypatch):
    """A person's meeting held in a chat another owns counts on the person
    whose seat paid; the shared subscriptions never move a row to a person."""
    run, pump = await _meeting("mt-3", "user-admin", "user")
    await run._record_turn(TurnResult(agent="ana", events=[], content="a", cost=0.02, cost_is_delta=True))
    await run._record_turn(TurnResult(agent="bob", events=[], content="b", cost=0.01, cost_is_delta=True))
    rows = _by_account(await _rows(run, pump, monkeypatch))
    assert rows["sub-ana"]["user_sub"] == "user-ana"
    assert rows["sub-shared"]["user_sub"] == "user-admin"

"""Pre-pump meeting failures must surface into the requesting chat.

``start_meeting()``'s early-exit paths (usage pre-check, participant config
build, admission denial, participant spawn) used to fail the meeting with
only a proxy log line: the moderator's ack turn had already said the meeting
was set up, and the chat kept a live-looking meeting pill forever (a
3-participant meeting vetoed by the live-RAM gate).
``_notify_meeting_failed`` persists a ``meeting_failed`` system event through
a minimal meeting pump and flips the row to failed with the reason as the
summary (shown on the Meetings tabs).
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import pytest

from core.concurrency import Admission
from core.events.stream_pump import _active_pumps
from services.meetings import meeting_failure, meeting_orchestrator as MO
from storage import database as task_store
from tests._session_state import set_state


def _make_meeting(chat_id: str = "chat-mf-1", scope: str = "user",
                  created_by: str | None = None) -> str:
    task_store.create_chat(chat_id, "u-1", "a1")
    m = task_store.create_meeting(
        "mtg-mf-1", "topic", json.dumps(["a1", "a2"]), "a1",
        "directed", 30, chat_id, None, None, scope, created_by,
    )
    return m["id"]


@pytest.mark.asyncio
async def test_a_refusal_carries_its_reason_to_the_card(monkeypatch):
    """The card offers to connect an engine only for a person-fixable
    refusal: the word rides the persisted event."""
    _fail_pump_linger_s = 0.05
    monkeypatch.setattr(meeting_failure, "_FAIL_PUMP_LINGER_S", _fail_pump_linger_s)
    mid = _make_meeting()
    await MO._notify_meeting_failed(mid, "The meeting could not start: connect one.", refusal="auth_off")
    rows = [r for r in task_store.get_chat_messages("chat-mf-1") if r.get("event_type") == "system"]
    assert json.loads(rows[-1]["event_data"])["reason"] == "auth_off"


@pytest.mark.asyncio
async def test_notify_persists_event_and_fails_row(monkeypatch):
    _fail_pump_linger_s = 0.2
    monkeypatch.setattr(meeting_failure, "_FAIL_PUMP_LINGER_S", _fail_pump_linger_s)
    mid = _make_meeting()

    notify = asyncio.create_task(
        MO._notify_meeting_failed(mid, "The platform host is low on memory."))
    # During the linger the failure pump is registered on the chat — that is
    # what the dashboard's idle 3s poll finds to attach and re-send history.
    for _ in range(50):
        if _active_pumps.get("chat-mf-1") is not None:
            break
        await asyncio.sleep(0.01)
    assert _active_pumps.get("chat-mf-1") is not None
    await notify
    # The pump unregisters itself at completion — nothing leaked.
    assert _active_pumps.get("chat-mf-1") is None

    meeting = task_store.get_meeting(mid)
    assert meeting["status"] == "failed"
    assert meeting["summary"] == "The platform host is low on memory."

    rows = task_store.get_chat_messages("chat-mf-1")
    sys_rows = [r for r in rows if r.get("event_type") == "system"]
    assert sys_rows, f"no system event persisted; rows={rows}"
    ed = json.loads(sys_rows[-1]["event_data"])
    assert ed["subtype"] == "meeting_failed"
    assert ed["message"] == "The platform host is low on memory."


@pytest.mark.asyncio
async def test_notify_waits_for_existing_pump(monkeypatch):
    """The usage pre-check fires while the moderator's ack turn may still be
    streaming — the helper must not stomp the live pump's registration."""
    _fail_pump_linger_s = 0.0
    monkeypatch.setattr(meeting_failure, "_FAIL_PUMP_LINGER_S", _fail_pump_linger_s)
    mid = _make_meeting(chat_id="chat-mf-2")

    done = asyncio.Event()
    fake_pump = SimpleNamespace(
        is_done=False, _task=asyncio.create_task(done.wait()),
    )
    _active_pumps["chat-mf-2"] = fake_pump

    notify = asyncio.create_task(
        MO._notify_meeting_failed(mid, "reason"))
    await asyncio.sleep(0.05)
    # Still waiting on the ack pump — no failure pump registered yet.
    assert _active_pumps["chat-mf-2"] is fake_pump
    fake_pump.is_done = True
    done.set()
    await notify

    # The failure pump ran after the ack pump finished and unregistered itself.
    leftover = _active_pumps.pop("chat-mf-2", None)
    assert leftover is not fake_pump
    rows = task_store.get_chat_messages("chat-mf-2")
    assert any(r.get("event_type") == "system" for r in rows)


def _pending_meeting_row(**over):
    row = {
        "id": "m1", "status": "pending", "parent_chat_id": "chat-x",
        "parent_session_id": "", "scope": "agent", "moderator": "a1",
        "participants": json.dumps(["a1", "a2"]),
        "created_by": None, "topic": "t",
    }
    row.update(over)
    return row


def _cfg(slug):
    return SimpleNamespace(
        execution_target="local", execution_path="claude-code-cli",
        user_sub="", security_context=SimpleNamespace(role="manager"),
        mcp_config_path=f"/tmp/{slug}-mcp.json",
    )


@pytest.mark.asyncio
async def test_admission_denial_notifies_with_reason():
    denial = Admission(False, "host_memory",
                       "The platform host is low on memory (123 MB free).")
    notify = AsyncMock()
    acquire = AsyncMock(return_value=denial)
    with patch.object(MO.task_store, "get_meeting",
                      return_value=_pending_meeting_row()), \
         patch.object(MO.task_store, "get_chat", return_value={}), \
         patch.object(MO.task_store, "update_meeting"), \
         patch.object(MO.task_store, "update_meeting_if", return_value=True), \
         patch.object(MO, "build_meeting_agent_config",
                      new=AsyncMock(side_effect=lambda slug, m, sid: _cfg(slug))), \
         patch("core.concurrency.acquire_meeting_slots", new=acquire), \
         patch.object(MO, "_notify_meeting_failed", new=notify):
        await MO.start_meeting("m1")

    notify.assert_awaited_once_with(
        "m1", "The platform host is low on memory (123 MB free).", claim=ANY)
    # The meeting's claim on the chat goes to the failure's pump.
    assert notify.await_args.kwargs["claim"] is not None
    # Every participant names its MCP config, so a Direct-LLM
    # participant reserves for its stdio MCPs.
    kw = acquire.await_args.kwargs
    assert set(kw["mcp_paths"]) == set(kw["exec_paths"])
    assert all(p.endswith("-mcp.json") for p in kw["mcp_paths"].values())


@pytest.mark.asyncio
async def test_config_build_failure_notifies():
    notify = AsyncMock()
    with patch.object(MO.task_store, "get_meeting",
                      return_value=_pending_meeting_row()), \
         patch.object(MO.task_store, "get_chat", return_value={}), \
         patch.object(MO.task_store, "update_meeting"), \
         patch.object(MO.task_store, "update_meeting_if", return_value=True), \
         patch.object(MO, "build_meeting_agent_config",
                      new=AsyncMock(side_effect=RuntimeError("boom"))), \
         patch.object(MO, "_notify_meeting_failed", new=notify):
        await MO.start_meeting("m1")

    notify.assert_awaited_once()
    assert "sessions could not be prepared" in notify.await_args.args[1]


@pytest.mark.asyncio
async def test_a_participant_below_the_editor_tier_ends_the_meeting_cleanly(caplog):
    from core.sandbox.session_config_dir import AgentStateRefused
    notify = AsyncMock()
    refusal = AgentStateRefused("This agent is set to Shared only, so its chats and tasks "
                                "run as the agent itself (this one would run as viewer).")
    with patch.object(MO.task_store, "get_meeting",
                      return_value=_pending_meeting_row()), \
         patch.object(MO.task_store, "get_chat", return_value={}), \
         patch.object(MO.task_store, "update_meeting"), \
         patch.object(MO.task_store, "update_meeting_if", return_value=True), \
         patch.object(MO, "build_meeting_agent_config",
                      new=AsyncMock(side_effect=refusal)), \
         patch.object(MO, "_notify_meeting_failed", new=notify), \
         caplog.at_level("INFO"):
        await MO.start_meeting("m1")
    notify.assert_awaited_once()
    msg = notify.await_args.args[1]
    assert msg.startswith("The meeting could not start: ") and "set to Shared only" in msg
    assert "failed to prepare" not in msg
    assert not any(r.levelname == "ERROR" for r in caplog.records)


@pytest.mark.asyncio
async def test_usage_limit_block_notifies():
    from services.billing import usage_service
    notify = AsyncMock()
    row = _pending_meeting_row(scope="user", created_by="u-1")
    with patch.object(MO.task_store, "get_meeting", return_value=row), \
         patch.object(MO.task_store, "get_user",
                      return_value={"role": "member"}), \
         patch.object(usage_service, "check_user_limit",
                      return_value={"allowed": False}), \
         patch.object(MO, "_notify_meeting_failed", new=notify):
        await MO.start_meeting("m1")

    notify.assert_awaited_once_with("m1", "User usage limit exceeded")


@pytest.mark.asyncio
async def test_pool_cap_block_notifies_with_the_cap_reason():
    from services.billing import pool_caps, usage_service
    from storage.agents import agent_store
    notify = AsyncMock()
    status = pool_caps.CapStatus(scope="platform", target="", layer="codex-cli",
                                 configured=True, accounts=1, allowed=False,
                                 hits=["day_usd"])
    status.caps["day_usd"], status.readings["day_usd"] = 5.0, 6.1
    with patch.object(MO.task_store, "get_meeting",
                      return_value=_pending_meeting_row()), \
         patch.object(MO.task_store, "get_chat", return_value={"agent": "host"}), \
         patch.object(agent_store, "get_agent",
                      return_value={"execution_path": "codex-cli"}), \
         patch.object(usage_service, "check_agent_limit",
                      return_value={"allowed": True}), \
         patch.object(pool_caps, "evaluate", return_value=status) as ev, \
         patch.object(MO, "_notify_meeting_failed", new=notify):
        await MO.start_meeting("m1")

    ev.assert_called_once_with("platform", "", "codex-cli")
    notify.assert_awaited_once_with(
        "m1", "Subscription pool cap reached (today is at $6.10 of the $5 cap)")


@pytest.mark.asyncio
async def test_pool_cap_continue_with_a_key_lets_the_meeting_start():
    from services.billing import pool_caps, usage_service
    from services.engines import subscription_pool
    from storage.agents import agent_store
    notify = AsyncMock()
    status = pool_caps.CapStatus(scope="user", target="u-1", layer="claude-code-cli",
                                 configured=True, accounts=1, allowed=False,
                                 on_reached="continue", hits=["week_pct"])
    status.caps["week_pct"], status.readings["week_pct"] = 50.0, 60.0
    row = _pending_meeting_row(scope="user", created_by="u-1")
    with patch.object(MO.task_store, "get_meeting", return_value=row), \
         patch.object(MO.task_store, "get_chat", return_value={"agent": "host"}), \
         patch.object(MO.task_store, "get_user", return_value={"role": "member"}), \
         patch.object(MO.task_store, "update_meeting"), \
         patch.object(MO.task_store, "update_meeting_if", return_value=True), \
         patch.object(agent_store, "get_agent",
                      return_value={"execution_path": "claude-code-cli"}), \
         patch.object(usage_service, "check_user_limit",
                      return_value={"allowed": True}), \
         patch.object(pool_caps, "evaluate", return_value=status), \
         patch.object(subscription_pool, "cap_continue_available",
                      return_value=True) as avail, \
         patch.object(MO, "build_meeting_agent_config",
                      new=AsyncMock(side_effect=RuntimeError("stop here"))), \
         patch.object(MO, "_notify_meeting_failed", new=notify):
        await MO.start_meeting("m1")

    avail.assert_called_once_with("claude-code-cli", "u-1")
    # Past the pre-check: the (stubbed) build is what failed, not the cap.
    assert "sessions could not be prepared" in notify.await_args.args[1]


@pytest.mark.asyncio
async def test_participant_pool_refusal_is_the_meeting_reason():
    from services.engines.subscription_pool import NoSubscriptionError
    notify = AsyncMock()
    err = NoSubscriptionError("pool_cap", "The agent pool's Claude subscription cap is reached: x.")
    with patch.object(MO.task_store, "get_meeting",
                      return_value=_pending_meeting_row()), \
         patch.object(MO.task_store, "get_chat", return_value={}), \
         patch.object(MO.task_store, "update_meeting"), \
         patch.object(MO.task_store, "update_meeting_if", return_value=True), \
         patch.object(MO, "build_meeting_agent_config",
                      new=AsyncMock(side_effect=err)), \
         patch.object(MO, "_notify_meeting_failed", new=notify):
        await MO.start_meeting("m1")

    notify.assert_awaited_once_with(
        "m1", "The meeting could not start: The agent pool's Claude subscription cap is reached: x.",
        claim=ANY, refusal="pool_cap")


@pytest.mark.asyncio
async def test_a_meeting_with_no_compute_machine_is_refused_with_the_sentence(caplog):
    """No compute machine can take a participant: the meeting does not
    start, the chat reads the one sentence as the reason, and nothing is
    logged as an error (a refusal is no crash)."""
    import logging

    from core import placement
    notify = AsyncMock()
    with patch.object(MO.task_store, "get_meeting",
                      return_value=_pending_meeting_row()), \
         patch.object(MO.task_store, "get_chat", return_value={}), \
         patch.object(MO.task_store, "update_meeting"), \
         patch.object(MO.task_store, "update_meeting_if", return_value=True), \
         patch.object(MO, "build_meeting_agent_config",
                      new=AsyncMock(side_effect=placement.NoComputeMachine())), \
         patch.object(MO, "_notify_meeting_failed", new=notify), \
         caplog.at_level(logging.INFO):
        await MO.start_meeting("m1")

    notify.assert_awaited_once_with(
        "m1", "The meeting could not start: " + placement.NO_COMPUTE_SENTENCE, claim=ANY)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("has no place to run" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_chat_that_stays_busy_gets_the_line_without_a_pump(monkeypatch):
    """The failure's pump takes the chat's claim; another starter holding
    it past the wait leaves the line on the chat's lane and its viewers."""
    from core.events import chat_writer, input_queue
    _fail_claim_wait_s = 0.1
    monkeypatch.setattr(meeting_failure, "_FAIL_CLAIM_WAIT_S", _fail_claim_wait_s)
    frames: list = []
    set_state(monkeypatch, "broadcast_chat_frame", lambda cid, f: frames.append((cid, f)))
    mid = _make_meeting(chat_id="chat-mf-3")
    q = input_queue.get("chat-mf-3")
    held = q.try_claim()
    try:
        await MO._notify_meeting_failed(mid, "no room")
        assert _active_pumps.get("chat-mf-3") is None
        # Another starter's claim is never released by the failure.
        assert q.claimed
        await chat_writer.drain("chat-mf-3", timeout=5)
        rows = [json.loads(r["event_data"]) for r in task_store.get_chat_messages("chat-mf-3")
                if r.get("event_type") == "system"]
        assert rows and rows[-1]["subtype"] == "meeting_failed"
        assert rows[-1]["message"] == "no room"
        assert frames and frames[-1][1]["subtype"] == "meeting_failed"
        assert frames[-1][1]["chat_id"] == "chat-mf-3"
    finally:
        q.release(held)
        input_queue._registry.pop("chat-mf-3", None)


@pytest.mark.asyncio
async def test_a_handed_claim_is_released_once_the_failure_pump_registers(monkeypatch):
    from core.events import input_queue
    _fail_pump_linger_s = 0.2
    monkeypatch.setattr(meeting_failure, "_FAIL_PUMP_LINGER_S", _fail_pump_linger_s)
    mid = _make_meeting(chat_id="chat-mf-4")
    q = input_queue.get("chat-mf-4")
    claim = q.try_claim()
    notify = asyncio.create_task(MO._notify_meeting_failed(mid, "r", claim=claim))
    for _ in range(50):
        if _active_pumps.get("chat-mf-4") is not None:
            break
        await asyncio.sleep(0.01)
    assert _active_pumps.get("chat-mf-4") is not None
    assert not q.claimed
    await notify
    input_queue._registry.pop("chat-mf-4", None)


@pytest.mark.asyncio
async def test_a_meeting_whose_chat_stays_busy_fails_with_the_reason(monkeypatch):
    from core.events import input_queue
    monkeypatch.setattr(MO, "_START_CLAIM_WAIT_S", 0.1)
    notify = AsyncMock()
    q = input_queue.get("chat-x")
    held = q.try_claim()
    try:
        with patch.object(MO.task_store, "get_meeting",
                          return_value=_pending_meeting_row()), \
             patch.object(MO.task_store, "get_chat", return_value={}), \
             patch.object(MO.task_store, "update_meeting"), \
             patch.object(MO.task_store, "update_meeting_if", return_value=True), \
             patch.object(MO, "build_meeting_agent_config", new=AsyncMock()) as build, \
             patch.object(MO, "_notify_meeting_failed", new=notify):
            await MO.start_meeting("m1")
        notify.assert_awaited_once_with(
            "m1", "The meeting could not start: the chat stayed busy with another turn.",
            wait=False)
        build.assert_not_awaited()
        assert q.claimed
    finally:
        q.release(held)
        input_queue._registry.pop("chat-x", None)


@pytest.mark.asyncio
@pytest.mark.parametrize("wait", [True, False])
async def test_a_meeting_with_no_parent_chat_fails_on_its_row_alone(monkeypatch, wait):
    """A meeting made through the API has no requesting chat: its failure is
    the row's status and summary, and nothing is written to a chat."""
    from core.events import chat_writer, input_queue
    _fail_pump_linger_s = 0.05
    monkeypatch.setattr(meeting_failure, "_FAIL_PUMP_LINGER_S", _fail_pump_linger_s)
    _fail_claim_wait_s = 0.1
    monkeypatch.setattr(meeting_failure, "_FAIL_CLAIM_WAIT_S", _fail_claim_wait_s)
    written: list = []
    monkeypatch.setattr(chat_writer, "submit", lambda cid, *a, **k: written.append(cid))
    set_state(monkeypatch, "broadcast_chat_frame", lambda cid, f: written.append(cid))
    m = task_store.create_meeting(
        "mtg-mf-none", "topic", json.dumps(["a1", "a2"]), "a1",
        "directed", 30, "", None, None, "user", None,
    )
    try:
        await MO._notify_meeting_failed(m["id"], "The meeting could not start.", wait=wait)
        meeting = task_store.get_meeting(m["id"])
        assert meeting["status"] == "failed"
        assert meeting["summary"] == "The meeting could not start."
        assert written == []
        assert "" not in _active_pumps
        assert "" not in input_queue._registry
    finally:
        input_queue._registry.pop("", None)

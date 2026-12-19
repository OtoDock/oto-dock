"""Tests for the platform-paid vs self-paid usage split.

User/role spending limits are a PLATFORM-AUTH budget: they gate only usage paid
by borrowed platform credentials (api_key / relay / local_endpoint owned by
someone other than the user), never a user's OWN subscription. Classification is
done at query time by joining usage_records.source_key -> the serving
subscription's id (no migration). See storage/database.py `basis=` +
`_PLATFORM_PAID_PRED` / `_SELF_PAID_PRED`.

Run: cd proxy && python -m pytest tests/billing/test_usage_payment_split.py -v
"""

import asyncio
import sys
from types import SimpleNamespace

import pytest

from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)

_WIDE_START = "2000-01-01T00:00:00+00:00"
_WIDE_END = "2999-01-01T00:00:00+00:00"


def _usage(db, user_sub, source_key, cost, scope="user", agent="a1"):
    db.insert_usage_record(
        user_sub, agent, scope, "chat", "c", cost,
        provider="p", source_key=source_key, model="m",
    )


class TestPaymentClassification:
    def test_own_vs_borrowed_split(self, temp_db):
        """A user mixing their OWN claude sub with the admin's borrowed codex API
        + hosted relay: self=own only, platform=borrowed only, 'default'=neither."""
        from storage import database as db
        from storage.billing import subscription_store

        own = subscription_store.add_subscription(
            "claude-code-cli", "anthropic", "oauth", owner_sub="user-1")
        admin_api = subscription_store.add_subscription(
            "codex-cli", "openai", "api_key", owner_sub="admin", contribute_platform=True)
        relay = subscription_store.add_subscription(
            "direct-llm", "openai", "relay", owner_sub="")  # owner-less platform infra

        _usage(db, "user-1", own["id"], 1.00)        # self
        _usage(db, "user-1", admin_api["id"], 2.00)  # platform (borrowed api_key)
        _usage(db, "user-1", relay["id"], 0.50)      # platform (hosted relay)
        _usage(db, "user-1", "default", 0.10)        # unattributed

        total = db.get_usage_aggregated(user_sub="user-1", scope="user")["total_cost"]
        platform = db.get_usage_aggregated(user_sub="user-1", scope="user", basis="platform")["total_cost"]
        own_paid = db.get_usage_aggregated(user_sub="user-1", scope="user", basis="self")["total_cost"]

        assert round(total, 2) == 3.60
        assert round(platform, 2) == 2.50   # admin api + relay
        assert round(own_paid, 2) == 1.00   # own oauth
        assert round(total - platform - own_paid, 2) == 0.10  # 'default' = unattributed

    def test_own_api_key_is_self_paid(self, temp_db):
        """A user's OWN api_key (owner_sub == user) is self-paid, not platform."""
        from storage import database as db
        from storage.billing import subscription_store

        own_key = subscription_store.add_subscription(
            "codex-cli", "openai", "api_key", owner_sub="user-1")
        _usage(db, "user-1", own_key["id"], 4.00)

        platform = db.get_usage_aggregated(user_sub="user-1", scope="user", basis="platform")["total_cost"]
        own_paid = db.get_usage_aggregated(user_sub="user-1", scope="user", basis="self")["total_cost"]
        assert round(platform, 2) == 0.0
        assert round(own_paid, 2) == 4.0

    def test_deleted_sub_becomes_unattributed(self, temp_db):
        """A source_key pointing at no subscription (deleted / legacy) → neither."""
        from storage import database as db
        _usage(db, "user-1", "no-such-sub-id", 9.00)
        platform = db.get_usage_aggregated(user_sub="user-1", scope="user", basis="platform")["total_cost"]
        own_paid = db.get_usage_aggregated(user_sub="user-1", scope="user", basis="self")["total_cost"]
        total = db.get_usage_aggregated(user_sub="user-1", scope="user")["total_cost"]
        assert round(total, 2) == 9.0
        assert round(platform, 2) == 0.0 and round(own_paid, 2) == 0.0


class TestUserLimitGating:
    def test_own_sub_user_never_blocked(self, temp_db):
        """Heavy own-subscription usage never trips the platform-auth budget."""
        from services.billing import usage_service
        from storage import database as db
        from storage.billing import subscription_store

        own = subscription_store.add_subscription(
            "claude-code-cli", "anthropic", "oauth", owner_sub="user-1")
        _usage(db, "user-1", own["id"], 100.0)
        db.upsert_usage_limit("role_default", "member", "monthly", 5.0, "admin")

        res = usage_service.check_user_limit("user-1", "member")
        assert res["allowed"] is True

    def test_borrowed_usage_blocks(self, temp_db):
        """Borrowed platform-credential usage over the limit blocks."""
        from services.billing import usage_service
        from storage import database as db
        from storage.billing import subscription_store

        admin_api = subscription_store.add_subscription(
            "codex-cli", "openai", "api_key", owner_sub="admin", contribute_platform=True)
        _usage(db, "user-2", admin_api["id"], 10.0)
        db.upsert_usage_limit("role_default", "member", "monthly", 5.0, "admin")

        res = usage_service.check_user_limit("user-2", "member")
        assert res["allowed"] is False
        assert res["periods"]["monthly"]["percent"] >= 100


class TestAdminUsersSplit:
    def test_split_columns(self, temp_db):
        """get_all_users_usage returns total + platform + self per user."""
        from storage import database as db
        from storage.billing import subscription_store

        db.upsert_user("user-1", "u1@x.test", "U1", "member")
        own = subscription_store.add_subscription(
            "claude-code-cli", "anthropic", "oauth", owner_sub="user-1")
        admin_api = subscription_store.add_subscription(
            "codex-cli", "openai", "api_key", owner_sub="admin", contribute_platform=True)
        _usage(db, "user-1", own["id"], 3.0)
        _usage(db, "user-1", admin_api["id"], 7.0)

        rows = db.get_all_users_usage(_WIDE_START, _WIDE_END)
        u1 = next(r for r in rows if r["sub"] == "user-1")
        assert round(u1["total_cost"], 2) == 10.0
        assert round(u1["platform_cost"], 2) == 7.0
        assert round(u1["self_cost"], 2) == 3.0


class TestNullSafety:
    def test_agent_scope_null_user_sub(self, temp_db):
        """A scope='agent' row with NULL user_sub must not crash the basis join."""
        from storage import database as db
        from storage.billing import subscription_store

        admin_api = subscription_store.add_subscription(
            "codex-cli", "openai", "api_key", owner_sub="admin", contribute_platform=True)
        db.insert_usage_record(None, "a1", "agent", "task", "t1", 5.0,
                               provider="p", source_key=admin_api["id"], model="m")

        # NULL user_sub with IS DISTINCT FROM → borrowed → platform; no crash.
        plat = db.get_usage_aggregated(scope="agent", basis="platform")["total_cost"]
        own = db.get_usage_aggregated(scope="agent", basis="self")["total_cost"]
        assert round(plat, 2) == 5.0
        assert round(own, 2) == 0.0

    def test_user_with_no_usage_zeroes(self, temp_db):
        """A user with no usage rows yields zeroed split columns (LEFT JOIN NULLs)."""
        from storage import database as db
        db.upsert_user("user-x", "x@x.test", "X", "member")
        rows = db.get_all_users_usage(_WIDE_START, _WIDE_END)
        ux = next(r for r in rows if r["sub"] == "user-x")
        assert ux["total_cost"] == 0 and ux["platform_cost"] == 0 and ux["self_cost"] == 0


# ---------------------------------------------------------------------------
# A tool's fee: counted in the limit of the person it was made for, unless
# their own account paid (``pump_rows.fee_owner``)
# ---------------------------------------------------------------------------

_TOOL = "mcp__fee-tool__make"


@pytest.fixture
def priced(monkeypatch):
    """A tool whose every call costs 2 dollars, a 1 dollar monthly limit for
    members, and no account held by any session afterwards."""
    from core.credentials import mcp_broker
    from core.events import tool_fees
    from services.mcp import mcp_cost_engine
    from services.mcp.mcp_registry import _parse_costs_block
    from storage import database as db
    block = _parse_costs_block({"currency": "USD", "provider": "feeco", "rules": [
        {"tool": "make", "amount": 2.0}]}, "fee-tool")
    tool_fees._books.clear()
    monkeypatch.setattr(mcp_cost_engine, "find_costs_block_for_tool", lambda name: (
        ("fee-tool", name.split("__", 2)[2], block) if name.startswith("mcp__fee-tool__") else None))
    db.upsert_usage_limit("role_default", "member", "monthly", 1.0, "admin")
    held: list[str] = []
    yield held
    for sid in held:
        mcp_broker.provision(sid, {})


def _holds(held: list[str], session_id: str, account: str) -> None:
    """The session's tool runs on ``account`` ("<owner's sub>|<label>")."""
    from core.credentials import mcp_broker
    mcp_broker.provision(session_id, {"fee-tool": mcp_broker.SecretBundle(account=account)})
    held.append(session_id)


def _pump(chat_id: str, *, owner: str, scope: str = "user", session_id: str = ""):
    from core.events.stream_pump import ChatStreamPump
    from storage import database as db
    if db.get_chat(chat_id) is None:
        db.create_chat(chat_id, owner, "a1")
    producer = asyncio.get_running_loop().create_task(asyncio.sleep(3600))
    return ChatStreamPump(chat_id=chat_id, session_id=session_id or f"s-{chat_id}", producer=producer,
                          event_queue=asyncio.Queue(), perm_queue=None, scope=scope)


async def _call(pump, call_id: str = "t1", **tagged) -> None:
    from core.events.common_events import TOOL_ANSWER, CommonEvent
    await pump._process_event(CommonEvent(TOOL_ANSWER, {
        "tool_id": call_id, "name": _TOOL, "tool_input": {}, "answer": "Made.", "is_error": False,
        "once": True, **tagged}))


async def _ended(pump) -> None:
    from core.events import chat_writer
    pump._save_turn_blocks()
    pump._submit_cost_job()
    assert await chat_writer.drain(pump.chat_id, timeout=5)
    pump.producer.cancel()


def _fee_rows(chat_id: str) -> list[tuple]:
    from storage.pg import get_conn
    with get_conn() as conn:
        return [(r["user_sub"], r["scope"], r["source_key"], r["cost_usd"]) for r in conn.execute(
            "SELECT user_sub, scope, source_key, cost_usd FROM usage_records"
            " WHERE source_id=%s AND provider='feeco' ORDER BY id", (chat_id,)).fetchall()]


def _allowed(sub: str) -> bool:
    from services.billing import usage_service
    return usage_service.check_user_limit(sub, "member")["allowed"]


@pytest.mark.asyncio
async def test_a_tool_fee_on_a_lent_key_counts_in_the_persons_limit(temp_db, priced):
    """A tool on the platform's key (no account) and one on an account
    another person lent: both count in the chat's person's limit."""
    pump = _pump("c-lent", owner="eleni")
    await _call(pump, "t1")
    _holds(priced, pump.session_id, "admin|company")
    await _call(pump, "t2")
    await _ended(pump)
    assert _fee_rows("c-lent") == [("eleni", "user", "tool:lent", 2.0)] * 2
    assert not _allowed("eleni")


@pytest.mark.asyncio
async def test_a_tool_fee_on_the_persons_own_key_does_not(temp_db, priced):
    """Her own account paid the vendor: no limit counts it, her own cap on
    her own keys neither."""
    from storage import database as db
    db.upsert_usage_limit("user_self", "eleni", "monthly", 1.0, "eleni")
    pump = _pump("c-own", owner="eleni")
    _holds(priced, pump.session_id, "eleni|personal")
    await _call(pump)
    await _ended(pump)
    assert _fee_rows("c-own") == [("eleni", "user", "tool:own", 2.0)]
    assert _allowed("eleni")


def test_one_persons_lent_fees_never_count_in_anothers_limit(temp_db, priced):
    """Eleni's tool fees on the company's key are hers alone: Nikos, with
    none, stays under the same limit, this month and every other."""
    from storage import database as db
    db.insert_usage_record("eleni", "a1", "user", "chat", "c-e", 5.0, provider="feeco",
                           source_key="tool:lent", model="")
    db.insert_usage_record(None, "a1", "agent", "task", "t-a", 5.0, provider="feeco",
                           source_key="tool:lent", model="")
    assert not _allowed("eleni")
    assert _allowed("nikos")
    assert db.get_usage_aggregated(user_sub="nikos", scope="user", basis="platform")["total_cost"] == 0


def test_a_fee_row_written_before_counts_in_no_limit(temp_db, priced):
    from storage import database as db
    db.insert_usage_record("eleni", "a1", "user", "chat", "c-old", 5.0, provider="feeco", model="")
    assert db.get_usage_aggregated(user_sub="eleni", scope="user", basis="platform")["total_cost"] == 0
    assert db.get_usage_aggregated(user_sub="eleni", scope="user", basis="self")["total_cost"] == 0
    assert _allowed("eleni")


@pytest.mark.asyncio
async def test_in_a_shared_chat_the_fee_counts_for_the_sender(temp_db, priced):
    """A chat the agent holds, on the shared subscriptions: each fee is the
    person's who sent the message the call answers; a turn nobody typed
    stays the agent's."""
    pump = _pump("c-shared", owner="agent::a1", scope="agent")
    _holds(priced, pump.session_id, "bob|team")
    pump.typed_by = "eleni"
    await _call(pump, "t1")
    pump.typed_by = "nikos"
    await _call(pump, "t2")
    pump.typed_by = ""
    await _call(pump, "t3")
    await _ended(pump)
    assert sorted(_fee_rows("c-shared"), key=str) == sorted([
        ("eleni", "user", "tool:lent", 2.0), ("nikos", "user", "tool:lent", 2.0),
        ("agent::a1", "agent", "tool:lent", 2.0)], key=str)
    assert not _allowed("eleni") and not _allowed("nikos")


async def _run_turn(chat_id: str, monkeypatch, **task):
    """``TaskRun._drive_turn`` of an agent-paid run of ``task``, up to its
    pump, which is answered."""
    from core.events import stream_pump, task_producer
    from services.scheduler import lanes
    from services.scheduler.task_run import TaskRun
    from storage import database as db
    db.create_chat(chat_id, "agent::a1", "a1")
    seen = {}

    async def produce(*_a, **_k):
        await asyncio.sleep(3600)

    async def watch(_layer, pump, *_a, **_k):
        seen["pump"] = pump
    monkeypatch.setattr(task_producer, "task_produce", produce)
    monkeypatch.setattr(lanes, "_watch_task_pump", watch)
    monkeypatch.setattr(stream_pump.ChatStreamPump, "start", lambda self: None)
    run = TaskRun.__new__(TaskRun)
    run.agent_cfg = SimpleNamespace(interactive=False, subscription_user_sub="")
    run.task = SimpleNamespace(timeout_seconds=600, scope="agent", **task)
    run.layer, run.session_id, run.chat_id, run.run_id = object(), f"s-{chat_id}", chat_id, f"run-{chat_id}"
    run.prompt, run.stamp_first_prompt, run.limit_rounds = "go", False, 0
    await run._drive_turn()
    pump = stream_pump._active_pumps.pop(chat_id)
    assert pump is seen["pump"]
    return pump


@pytest.mark.asyncio
async def test_in_a_lane_the_fee_counts_for_its_typist(temp_db, priced, monkeypatch):
    """A lane her typed turn delegated, paid by the shared subscriptions:
    its run's tools' fees count in her limit."""
    pump = await _run_turn("c-lane", monkeypatch, task_type="delegate", typist="eleni")
    assert pump.fee_person == "eleni"
    await _call(pump)
    await _ended(pump)
    assert _fee_rows("c-lane") == [("eleni", "user", "tool:lent", 2.0)]
    assert not _allowed("eleni")


@pytest.mark.asyncio
async def test_a_persons_run_now_of_the_agents_task_stays_the_agents(temp_db, priced, monkeypatch):
    """She presses Run now on the agent's own task: its tools' fees are the
    agent's rows, as its scheduled runs' are, and count in no person's
    limit."""
    pump = await _run_turn("c-runnow", monkeypatch, task_type="scheduled", typist="eleni")
    assert pump.fee_person == ""
    await _call(pump)
    await _ended(pump)
    assert _fee_rows("c-runnow") == [("agent::a1", "agent", "tool:lent", 2.0)]
    assert _allowed("eleni")


@pytest.mark.asyncio
async def test_a_fee_booked_after_the_reply_counts_for_the_jobs_person(temp_db, priced, monkeypatch):
    """A tool's job opened in a shared chat while her typed turn runs ends
    after the reply and its session: its fee is hers, judged on the account
    its tool ran on at the open."""
    from core.events import fees_between_turns, stream_pump, tool_fees
    from services.tool_jobs import jobs
    from storage import database as db
    pump = _pump("c-job", owner="agent::a1", scope="agent", session_id="s-job")
    pump.typed_by = "eleni"
    monkeypatch.setitem(stream_pump._active_pumps, "c-job", pump)
    _holds(priced, "s-job", "bob|team")
    owner = jobs._owner_at_open(db.get_chat("c-job"), "s-job", "", mcp="fee-tool")
    pump.producer.cancel()
    _holds(priced, "s-job", "eleni|personal")   # what the session holds later does not matter
    await fees_between_turns.count("c-job", tool_fees.fee_of(_TOOL, {}, "Made."), owner)
    assert _fee_rows("c-job") == [("eleni", "user", "tool:lent", 2.0)]
    assert not _allowed("eleni")


@pytest.mark.asyncio
@pytest.mark.parametrize("road", ["typed", "lane", "own account"])
async def test_a_call_that_goes_on_as_a_job_is_booked_as_in_the_turn(temp_db, priced, monkeypatch, road):
    """One call, one person: the job's fee goes to whom the same call
    answered inside the turn goes (the sender, else the lane's typist), never
    to the person the session runs as, and on her own account it is hers
    and counts in no limit."""
    from core.config import spender
    from core.events import stream_pump
    from services.tool_jobs import jobs
    from storage import database as db
    monkeypatch.setattr(spender, "session_person", lambda session_id: "nikos")
    pump = _pump(f"c-{road[:4]}", owner="agent::a1", scope="agent", session_id="s-call")
    if road == "lane":
        pump.fee_person = "eleni"
    else:
        pump.typed_by = "eleni"
    _holds(priced, "s-call", "eleni|personal" if road == "own account" else "bob|team")
    monkeypatch.setitem(stream_pump._active_pumps, pump.chat_id, pump)
    await _call(pump, "t1")
    job = jobs._owner_at_open(db.get_chat(pump.chat_id), "s-call", "", mcp="fee-tool")
    await _ended(pump)
    [(who, scope, key, _cost)] = _fee_rows(pump.chat_id)
    assert (job["user_sub"], job["scope"], job["source_key"]) == (who, scope, key)
    assert (who, key) == ("eleni", "tool:own" if road == "own account" else "tool:lent")


@pytest.mark.asyncio
async def test_in_a_meeting_the_fee_reads_the_speakers_account(temp_db, priced):
    """A meeting her chat started: a participant's tool ran on her own
    account in the participant's session, never the meeting's."""
    from core.session.session_state import (
        cleanup_meeting_session_info,
        set_meeting_session_info,
    )
    pump = _pump("c-meet", owner="eleni", session_id="s-meeting-pump")
    set_meeting_session_info("s-speaker", "s-parent", "s-meeting-pump", "a2", "c-meet")
    _holds(priced, "s-speaker", "eleni|personal")
    try:
        await _call(pump, "t1", _meeting_agent="a2")
        await _call(pump, "t2", _meeting_agent="a3")   # a speaker with no session known: the meeting's
        await _ended(pump)
    finally:
        cleanup_meeting_session_info("s-speaker")
    assert sorted(_fee_rows("c-meet"), key=str) == sorted([
        ("eleni", "user", "tool:own", 2.0), ("eleni", "user", "tool:lent", 2.0)], key=str)

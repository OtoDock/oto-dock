"""A hosted install's seats and running agents follow its licence: the one
seat rule, the pass after a push, at the boot and after a removal, and a
self-hosted install that locks nobody."""

from __future__ import annotations

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

import auth.license as L
import config
from api.auth import seat_lock
from services.billing import relay_client
from storage import database as db
from storage.identity import db_seats
from storage.pg import get_conn

INSTALL = "seat-install"


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


def _person(sub, role="member", owner=False, active=None, used=None, made=10, locked=None):
    return {"sub": sub, "role": role, "is_owner": owner, "seat_locked_at": locked,
            "created_at": _iso(made), "last_login": _iso(active) if active is not None else "",
            "last_used": _iso(used) if used is not None else None}


def _agent(slug, made, paused=None):
    return {"slug": slug, "created_at": _iso(made), "paused_at": paused}


# ── the rule ────────────────────────────────────────────────────────────────


def test_the_owner_then_the_admins_then_the_people_active_last():
    people = [_person("m-old", active=9), _person("m-new", active=1), _person("never"),
              _person("a", role="admin", active=30), _person("o", owner=True, active=100),
              _person("m-sign-in", active=20, used=0.5)]
    assert [p["sub"] for p in seat_lock.rank_people(people)] == [
        "o", "a", "m-sign-in", "m-new", "m-old", "never"]


def test_with_the_same_last_activity_the_older_account_ranks_first():
    people = [_person("m-newer", made=2), _person("m-older", made=40), _person("m-b", made=40)]
    same = _iso(3)
    for person in people:
        person["last_login"] = same
    people[2]["created_at"] = people[1]["created_at"]
    assert [p["sub"] for p in seat_lock.rank_people(people)] == ["m-b", "m-older", "m-newer"]


def test_over_the_cap_the_lowest_ranked_lose_their_seat_never_an_owner():
    people = [_person("o", owner=True), _person("a", role="admin", active=1),
              _person("m1", active=2), _person("m2", active=3), _person("m3")]
    changes = seat_lock.decide(people, [], 2, L.UNLIMITED)
    assert sorted(changes.lock) == ["m1", "m2", "m3"] and changes.unlock == []
    two_owners = [_person("o1", owner=True), _person("o2", owner=True), _person("m", active=1)]
    assert sorted(seat_lock.decide(two_owners, [], 1, 1).lock) == ["m"]


def test_with_no_owner_row_the_rules_first_person_keeps_a_seat():
    people = [_person("m", active=1), _person("a", role="admin", active=50)]
    assert seat_lock.decide(people, [], 1, 1).lock == ["m"]


def test_nobody_swaps_and_the_highest_ranked_come_back_first():
    people = [_person("o", owner=True), _person("a", role="admin", active=1, locked=_iso(1)),
              _person("m", active=5)]
    assert not seat_lock.decide(people, [], 2, 1)
    changes = seat_lock.decide(people + [_person("m2", active=2, locked=_iso(1))], [], 4, 1)
    assert changes.unlock == ["a", "m2"] and changes.lock == []
    grown = seat_lock.decide(people + [_person("m2", active=2, locked=_iso(1))], [], 3, 1)
    assert grown.unlock == ["a"]


def test_an_owner_row_found_locked_is_unlocked_and_counted():
    people = [_person("o", owner=True, locked=_iso(1)), _person("m", active=1)]
    changes = seat_lock.decide(people, [], 1, 1)
    assert changes.unlock == ["o"] and changes.lock == ["m"]


def test_the_agents_made_first_keep_running():
    agents = [_agent("sales", 5), _agent("assistant", 30), _agent("support", 1)]
    assert seat_lock.decide([], agents, 1, 1).pause == ["sales", "support"]
    paused = [_agent("assistant", 30), _agent("sales", 5, paused=_iso(1)), _agent("support", 1, paused=_iso(1))]
    assert seat_lock.decide([], paused, 1, 2).wake == ["sales"]
    assert seat_lock.decide([], paused, 1, L.UNLIMITED).wake == ["sales", "support"]


# ── the pass ────────────────────────────────────────────────────────────────


@pytest.fixture
def signer(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    sk = Ed25519PrivateKey.generate()
    raw = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(L, "_LICENSE_PUBLIC_KEY_B64", base64.urlsafe_b64encode(raw).rstrip(b"=").decode())

    def sign(**over) -> str:
        payload = {"deployment": "cloud", "tier": "cloud", "plan": "starter", "install_id": INSTALL,
                   "sequence": 1, "user_limit": 3, "agent_limit": 2,
                   "expiry_date": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()}
        payload.update(over)
        body = json.dumps(payload).encode()
        enc = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
        return enc(body) + "." + enc(sk.sign(body))
    return sign


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: INSTALL)
    ended = []

    async def end(changes):
        ended.append(changes)

    from api.auth import seat_lock_live
    monkeypatch.setattr(seat_lock_live, "end", end)
    L.set_license_key("")
    yield ended
    L.set_license_key("")


def _people(n: int) -> list[str]:
    """``n`` members beside the seeded ones, each active a day apart."""
    subs = []
    for i in range(n):
        sub = f"seat-member-{i}"
        db.upsert_user(sub, f"{sub}@t.com", sub, "member")
        with get_conn() as conn:
            conn.execute("UPDATE users SET last_login=%s WHERE sub=%s", (_iso(i + 1), sub))
            conn.commit()
        subs.append(sub)
    return subs


def _locked() -> set[str]:
    with get_conn() as conn:
        return {r["sub"] for r in conn.execute("SELECT sub FROM users WHERE seat_locked_at IS NOT NULL")}


def _paused() -> set[str]:
    with get_conn() as conn:
        return {r["slug"] for r in conn.execute("SELECT slug FROM agents WHERE paused_at IS NOT NULL")}


def _owner(sub: str = "user-admin") -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET is_owner = (sub = %s)", (sub,))
        conn.commit()


def _pass():
    async def go():
        async with seat_lock.LOCK:
            return await seat_lock.reconcile()
    return asyncio.run(go())


def test_with_no_licence_it_can_read_the_pass_changes_nothing(hosted):
    _owner()
    _people(6)
    assert _pass() is None and _locked() == set()
    L.set_license_key("not-a-licence")
    assert _pass() is None and _locked() == set() and hosted == []


def test_a_licence_for_another_install_changes_nothing(hosted, signer):
    _owner()
    _people(6)
    L.set_license_key(signer(install_id="another", user_limit=1))
    assert _pass() is None and _locked() == set()


def test_an_expired_licence_still_counts_as_pushed(hosted, signer):
    _owner()
    members = _people(3)
    L.set_license_key(signer(user_limit=4, expiry_date=_iso(5)))
    _pass()
    seated = db.count_users() - len(_locked())
    assert seated == 4 and members[-1] in _locked()


def test_the_trials_end_and_the_plan_growing_again(hosted, signer):
    """A three-person trial with two agents: Free is pushed, the owner and the
    first agent stay; the trial's plan pushed again gives everything back."""
    from storage.agents import agent_store
    with get_conn() as conn:
        conn.execute("SET LOCAL session_replication_role = 'replica'")
        conn.execute("DELETE FROM users WHERE sub <> 'user-admin'")
        conn.execute("DELETE FROM agents")
        conn.commit()
    _owner()
    _people(2)
    agent_store.create_agent("trial-first", "First")
    agent_store.create_agent("trial-second", "Second")
    with get_conn() as conn:
        conn.execute("UPDATE agents SET created_at=%s WHERE slug='trial-first'", (_iso(3),))
        conn.commit()
    L.set_license_key(signer(plan="free", sequence=2, user_limit=1, agent_limit=1))
    changes = _pass()
    assert sorted(changes.lock) == ["seat-member-0", "seat-member-1"] and changes.pause == ["trial-second"]
    assert L.agent_paused("trial-second") and not L.agent_paused("trial-first")
    assert db.get_user("user-admin")["seat_locked_at"] is None and hosted == [changes]
    L.set_license_key(signer(plan="team", sequence=3, user_limit=10, agent_limit=-1))
    back = _pass()
    assert sorted(back.unlock) == ["seat-member-0", "seat-member-1"] and back.wake == ["trial-second"]
    assert _locked() == set() and _paused() == set()


def test_a_self_hosted_boot_clears_every_lock_and_pause(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    _people(1)
    with get_conn() as conn:
        conn.execute("UPDATE users SET seat_locked_at=%s WHERE sub='seat-member-0'", (_iso(1),))
        conn.commit()
    assert asyncio.run(seat_lock.run("removal")) is None and _locked() == {"seat-member-0"}
    asyncio.run(seat_lock.run("boot"))
    assert _locked() == set()


def test_the_pass_writes_under_one_lock_on_both_tables(hosted, signer, monkeypatch):
    """A person added while the pass decides waits for its commit."""
    seen = []
    real = db_seats.apply

    def apply(decide):
        def watching(people, agents):
            with get_conn() as other:
                other.execute("SET LOCAL lock_timeout = '200ms'")
                try:
                    other.execute("INSERT INTO users (sub, email, name, role, created_at, last_login) "
                                  "VALUES ('racer', 'racer@t.com', 'R', 'member', '', '')")
                    seen.append("inserted")
                except psycopg.errors.LockNotAvailable:
                    seen.append("waited")
                other.rollback()
            return decide(people, agents)
        return real(watching)

    monkeypatch.setattr(db_seats, "apply", apply)
    _owner()
    L.set_license_key(signer(user_limit=50))
    _pass()
    assert seen == ["waited"]


# ── every session's start (``spend_env``) ───────────────────────────────────


def _spend(monkeypatch, payer_sub: str, agent: str):
    from core.config import spender
    from services.engines import pool_acquire
    monkeypatch.setattr(spender.subscription_pool, "resolve_subscription_env",
                        lambda *a, **k: ("sub-1", {}))
    payer = spender.Spender(payer_sub, "chat") if payer_sub else spender.POOL
    try:
        return spender.spend_env(payer, "claude-code-cli", agent=agent)
    except pool_acquire.NoSubscriptionError as exc:
        return exc


def _mark(sub: str = "", slug: str = "") -> None:
    with get_conn() as conn:
        if sub:
            conn.execute("UPDATE users SET seat_locked_at=%s WHERE sub=%s", (_iso(1), sub))
        if slug:
            conn.execute("UPDATE agents SET paused_at=%s WHERE slug=%s", (_iso(1), slug))
        conn.commit()
    db_seats.load_paused()


def test_a_paused_agent_and_a_payer_with_no_seat_start_nothing(hosted, monkeypatch):
    from storage.agents import agent_store
    agent_store.create_agent("seat-paused", "Paused")
    _people(1)
    _mark(slug="seat-paused")
    refused = _spend(monkeypatch, "", "seat-paused")
    assert refused.reason == "agent_paused" and str(refused) == L.AGENT_PAUSED
    agent_store.create_agent("seat-running", "Running")
    assert _spend(monkeypatch, "", "seat-running").subscription_id == "sub-1"
    _mark(sub="seat-member-0")
    refused = _spend(monkeypatch, "seat-member-0", "seat-running")
    assert refused.reason == "no_seat" and str(refused) == L.NO_SEAT_WORK
    assert _spend(monkeypatch, "user-viewer", "seat-running").subscription_id == "sub-1"


def test_a_self_hosted_install_starts_whatever_a_row_carries(monkeypatch):
    from storage.agents import agent_store
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    agent_store.create_agent("seat-carried", "Carried")
    _people(1)
    _mark(sub="seat-member-0", slug="seat-carried")
    assert _spend(monkeypatch, "seat-member-0", "seat-carried").subscription_id == "sub-1"


# ── every door a person with no seat could still use ───────────────────────


def _locked_member(sub: str = "seat-locked") -> dict:
    db.upsert_user(sub, f"{sub}@t.com", sub, "member")
    _mark(sub=sub)
    return db.get_user(sub)


def test_a_locked_persons_tokens_are_not_current_and_their_access_reads_as_gone(hosted):
    from auth.providers import (
        create_session_jwt,
        session_token_is_current,
        user_context_for_sub,
    )
    row = _locked_member()
    assert session_token_is_current(row, {}) is False
    assert user_context_for_sub("seat-locked") is None
    from fastapi.testclient import TestClient

    from app import app
    cookie = create_session_jwt("seat-locked", "seat-locked@t.com", "S", "member")
    me = TestClient(app, base_url="https://testserver", cookies={"__Host-session": cookie}).get("/auth/me")
    assert me.status_code == 401


def test_a_locked_person_does_not_sign_in_and_their_keys_and_list_wait(hosted):
    from fastapi import HTTPException

    from api.auth import identity, sign_ins
    from services.infra import api_key_manager
    row = _locked_member()
    with pytest.raises(HTTPException) as refused:
        asyncio.run(identity._login_response(row, "local"))
    assert refused.value.status_code == 403 and refused.value.detail == L.NO_SEAT
    assert api_key_manager.key_row_refusal({"created_at": _iso(1)}, user=row) == L.NO_SEAT_KEY
    from storage.identity import db_sign_ins
    db_sign_ins.touch("seat-locked", "sign-in-1", 1, 2**31, "A browser")
    assert sign_ins.live_rows("seat-locked") == [] and len(db_sign_ins.rows_of("seat-locked")) == 1


def test_a_locked_persons_single_sign_on_is_refused_before_any_write(hosted, monkeypatch):
    from fastapi import HTTPException

    from api.auth import hosted_sign_in
    from auth.providers.base import AuthResult
    row = _locked_member()
    claims = {"otodock_membership": {"install_id": INSTALL, "role": "member", "owner": False}}
    result = AuthResult(success=True, sub="seat-locked", email="seat-locked@t.com", name="S",
                        auth_provider="oidc:otodock", id_claims=claims)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(hosted_sign_in.admit(result, row))
    assert refused.value.detail == L.NO_SEAT
    assert db.get_user("seat-locked")["last_login"] == row["last_login"]


def test_a_locked_persons_own_work_does_not_run(hosted, monkeypatch):
    from core.config import task_config_builder
    from services.scheduler import runner, shared
    _locked_member()
    task = shared.TaskDefinition(id="t1", name="Mine", agent="seat-agent", prompt="p", scope="user",
                                 created_by="seat-locked")
    with pytest.raises(task_config_builder.CreatorNoSeat):
        task_config_builder._task_session_reads("seat-agent", task)
    from core.config import spender
    monkeypatch.setattr(spender, "run_spender", lambda t: spender.POOL)
    assert asyncio.run(runner._limit_refusal(task)) == L.NO_SEAT_WORK


def test_a_paused_agents_task_run_is_refused_before_it_starts(hosted, monkeypatch):
    from core.config import spender
    from services.scheduler import runner, shared
    from storage.agents import agent_store
    agent_store.create_agent("seat-paused-task", "P")
    _mark(slug="seat-paused-task")
    task = shared.TaskDefinition(id="t2", name="Its", agent="seat-paused-task", prompt="p", scope="agent")
    monkeypatch.setattr(spender, "run_spender", lambda t: spender.POOL)
    assert asyncio.run(runner._limit_refusal(task)) == L.AGENT_PAUSED


def test_the_last_step_of_work_under_way_passes_a_pause(hosted, monkeypatch):
    """A check's judge of a run and a call's wrap-up, the last step of work
    that was under way at the pause, run; nothing else of a paused agent
    starts (a call, so a wrap-up, cannot start after the pause)."""
    from core.config import phone_config_builder, spender
    from services.scheduler import runner, shared, task_kinds
    from storage.agents import agent_store
    agent_store.create_agent("seat-last-step", "Last")
    _mark(slug="seat-last-step")
    monkeypatch.setattr(spender, "run_spender", lambda t: spender.POOL)
    monkeypatch.setattr(runner, "_task_layer", lambda t: "")
    for kind in (task_kinds.CHECK, task_kinds.WRAPUP):
        judge = shared.TaskDefinition(id=f"t-{kind}", name="J", agent="seat-last-step", prompt="p",
                                      scope="agent", task_type=kind)
        assert asyncio.run(runner._limit_refusal(judge)) == ""
    run = shared.TaskDefinition(id="t-run", name="R", agent="seat-last-step", prompt="p", scope="agent")
    assert asyncio.run(runner._limit_refusal(run)) == L.AGENT_PAUSED
    monkeypatch.setattr(spender.subscription_pool, "resolve_subscription_env",
                        lambda *a, **k: ("sub-1", {}))
    env: dict = {}
    assert asyncio.run(phone_config_builder._pool_env(
        env, "claude-code-cli", "", None, agent="seat-last-step", last_step=True)) == "sub-1"
    with pytest.raises(spender.subscription_pool.NoSubscriptionError) as refused:
        asyncio.run(phone_config_builder._pool_env(env, "claude-code-cli", "", None, agent="seat-last-step"))
    assert str(refused.value) == L.AGENT_PAUSED
    assert L.pause_refusal("seat-last-step") == L.AGENT_PAUSED
    assert L.pause_refusal("seat-last-step", last_step=True) is None


def test_the_paused_set_is_read_from_memory_and_written_by_its_writers_alone(hosted, monkeypatch):
    """A start reads the pause with no database read, and a writer stores the
    set its own commit left, under the lock every writer holds across its
    transaction: no read that crosses a commit can store an older set."""
    import threading

    from storage.agents import agent_store
    agent_store.create_agent("seat-mem", "Mem")
    _mark(slug="seat-mem")
    agent_store._invalidate_cache()                        # any agent's write

    def no_db(*a, **k):
        raise AssertionError("a start read the database")
    with monkeypatch.context() as m:
        m.setattr(agent_store, "get_conn", no_db)
        assert L.agent_paused("seat-mem") and agent_store.paused_slugs() == {"seat-mem"}
    done = threading.Event()

    def wake_all():
        db_seats.apply(lambda people, agents: db_seats.SeatChanges(wake=["seat-mem"]))
        done.set()
    with agent_store._paused_lock:
        writer = threading.Thread(target=wake_all)
        writer.start()
        assert not done.wait(0.3)                          # it waits for the lock it stores under
        assert L.agent_paused("seat-mem")
    writer.join(5)
    assert done.is_set() and not L.agent_paused("seat-mem")
    _mark(slug="seat-mem")
    assert agent_store.delete_agent("seat-mem")
    agent_store.create_agent("seat-mem", "Mem again")
    assert not L.agent_paused("seat-mem")


def test_a_press_and_a_warm_up_ask_the_one_dormant_rule(hosted, monkeypatch):
    from services.apps import headless_exec as hx
    from storage.agents import agent_store
    from storage.apps import db_apps
    agent_store.create_agent("seat-press", "Press")
    action = {"id": "go", "type": "mcp_tool", "mcp": "m", "tool": "t"}
    monkeypatch.setattr(hx, "manifest_mcps", lambda row: frozenset({"m"}))
    shared_row = {"id": "a-shared", "agent": "seat-press", "username": "", "owner_sub": "user-admin"}
    _mark(slug="seat-press")
    answer = asyncio.run(hx.execute_app_tool(shared_row, action, {}, reach=hx.FULL))
    assert answer == {"status": "error", "reason": db_apps.APP_PAUSED}
    assert asyncio.run(hx.warm(shared_row)) is False
    with get_conn() as conn:
        conn.execute("UPDATE agents SET paused_at = NULL")
        conn.commit()
    db_seats.load_paused()
    db.upsert_user("seat-presser", "seat-presser@t.com", "seat-presser", "member")
    db.add_user_agent("seat-presser", "seat-press", "editor", "test")
    _mark(sub="seat-presser")
    own_row = {"id": "a-own", "agent": "seat-press", "username": "seat-presser", "owner_sub": "seat-presser"}
    answer = asyncio.run(hx.execute_app_tool(own_row, action, {}, reach=hx.FULL))
    assert answer == {"status": "denied", "reason": "the app's owner may not run this tool"}
    assert asyncio.run(hx.warm(own_row)) is False


def test_a_paused_agents_stored_wakes_stay_stored(hosted, monkeypatch):
    from services.scheduler import delivery
    from storage.agents import agent_store
    agent_store.create_agent("seat-wakes", "Wakes")
    _mark(slug="seat-wakes")
    looked: list[str] = []
    monkeypatch.setattr("services.remote.away_day.chat_away", lambda chat: looked.append(chat["id"]))
    assert asyncio.run(delivery._redeliver_chat({"id": "c-w", "agent": "seat-wakes", "user_sub": ""})) is False
    assert looked == []                                       # never offered, nothing claimed


async def _none(*a, **k):
    return None


def test_a_result_for_a_paused_agents_live_chat_stays_stored(hosted, monkeypatch):
    """A delegation's result that comes while the paused agent's chat still
    has its session (the seconds after its turn): no live session is offered
    it, and its record stays stored for a turn once the agent runs again.
    Self-hosted, the same result rides the chat's running session."""
    from core.session import session_state
    from services.scheduler import delivery, shared
    from storage.agents import agent_store
    from tests.tasks._run_rows import owed_run
    agent_store.create_agent("seat-result", "Result")
    _mark(slug="seat-result")
    rode: list[str] = []
    monkeypatch.setattr(session_state, "queue_pump_prompt", lambda cid, text, **k: rode.append(cid) or True)
    monkeypatch.setattr(delivery, "_deliver_via_persistent", _none)
    monkeypatch.setattr("services.scheduler.wake_session._deliver_via_persistent", _none)
    monkeypatch.setattr(delivery, "_deliver_via_oneshot", _none)
    runs = {}
    for cloud, chat_id in ((False, "c-res-self"), (True, "c-res-hosted")):
        monkeypatch.setattr(config, "OTODOCK_CLOUD", cloud)
        db.create_chat(chat_id, "user-admin", "seat-result")
        db.update_chat(chat_id, session_id=f"s-{chat_id}")
        task = shared.TaskDefinition(id=f"dyn-{chat_id}", name="lane", agent="worker", prompt="p")
        runs[chat_id] = owed_run(task)
        asyncio.run(delivery._do_deliver(f"s-{chat_id}", "seat-result", "report: done", task,
                                         chat_id=chat_id, output_text="done", run_id=runs[chat_id]))
    assert rode == ["c-res-self"]
    assert db.claim_pending_wake_records("c-res-self") == []
    assert [r["run_id"] for r in db.claim_pending_wake_records("c-res-hosted")] == [runs["c-res-hosted"]]


def test_a_continuation_for_a_paused_agents_chat_is_kept_and_tries_no_rung(hosted, monkeypatch):
    """A check-back whose time comes during the pause: no rung is tried, its
    row and its wake are kept for a turn once the agent runs again, and the
    series' next fire joins it. Self-hosted, it goes down the ladder."""
    import uuid

    from core.session import session_delivery
    from core.session.session_delivery import DeliveryOutcome
    from services.scheduler import firing, scheduler
    from storage.agents import agent_store
    from ws import wire_events as wire
    agent_store.create_agent("seat-cont", "Cont", collaborative=True, default_scope="user")
    db.add_user_agent("user-viewer2", "seat-cont", "editor", "test")
    _mark(slug="seat-cont")
    tried: list[str] = []

    async def deliver(chat_id, text, **kw):
        tried.append(chat_id)
        return DeliveryOutcome("pump", chat_id=chat_id)
    monkeypatch.setattr(session_delivery, "deliver_prompt", deliver)
    monkeypatch.setattr(firing, "_continuation_cursors", {})
    monkeypatch.setattr(firing, "_continuation_skip_counts", {})
    for cloud, chat_id in ((False, "c-cont-self"), (True, "c-cont-hosted")):
        monkeypatch.setattr(config, "OTODOCK_CLOUD", cloud)
        db.create_chat(chat_id, "user-admin", "seat-cont")
        task = scheduler.TaskDefinition(
            id=f"dyn-{uuid.uuid4().hex[:8]}", name="wake", agent="seat-cont", prompt="check the build",
            task_type="continuation", target_chat_id=chat_id, created_by="user-viewer2", scope="user",
            notification_mode="none", schedule="*/10 * * * *", max_runs=5)
        asyncio.run(scheduler.add_dynamic_task(task))
        asyncio.run(scheduler._fire_continuation(task))
        if not cloud:
            assert tried == [chat_id]
            continue
        asyncio.run(scheduler._fire_continuation(task))
        assert tried == ["c-cont-self"]
        assert sum(1 for r in db.get_chat_messages(chat_id)
                   if r.get("event_type") == wire.PERSISTED_SCHEDULE_WAKE) == 1
        assert [r["prompt"] for r in db.claim_pending_wake_records(chat_id)] == ["check the build"]
        assert firing.wake_skips(task.id) == 1


def test_a_hosted_boot_reads_the_paused_agents_whatever_the_pass_can_read(hosted):
    from storage.agents import agent_store
    agent_store.create_agent("seat-boot", "Boot")
    with get_conn() as conn:
        conn.execute("UPDATE agents SET paused_at=%s WHERE slug='seat-boot'", (_iso(1),))
        conn.commit()
    assert not L.agent_paused("seat-boot")                    # nothing read it yet
    assert asyncio.run(seat_lock.run("boot")) is None         # no licence: the pass changes nothing
    assert L.agent_paused("seat-boot")


def test_a_paused_agents_link_tells_its_visitor_the_page_waits(hosted, monkeypatch):
    from fastapi.testclient import TestClient

    from api.sharing import external
    from app import app
    from storage.agents import agent_store
    from storage.apps import db_apps
    agent_store.create_agent("seat-link", "Link")
    row = {"id": "a-link", "agent": "seat-link", "username": "", "owner_sub": "user-admin",
           "kind": db_apps.APP_KIND_FOLDER, "hidden": False}
    share = {"id": "sh1", "target_kind": "app", "app_id": "a-link", "created_by": "user-admin",
             "password_hash": "x"}
    monkeypatch.setattr(external, "_share_of", lambda token: share if token == "tok" else None)
    monkeypatch.setattr(external.share_store, "is_live", lambda sh: True)
    monkeypatch.setattr(external.task_store, "get_app", lambda i: row if i == "a-link" else None)
    assert external.link_paused("tok") is False
    _mark(slug="seat-link")
    assert external.link_paused("tok") is True
    page = TestClient(app).get("/s/tok")
    assert page.status_code == 404 and db_apps.APP_PAUSED_VISITOR in page.text
    assert external.link_pause_reason(share) == db_apps.APP_PAUSED


def test_a_paused_agents_handler_wake_says_its_app_is_paused(hosted, monkeypatch):
    from services.apps import app_handlers
    from storage.agents import agent_store
    from storage.apps import db_apps
    agent_store.create_agent("seat-wake", "Wake")
    _mark(slug="seat-wake")
    row = {"id": "a-wake", "agent": "seat-wake", "username": "", "owner_sub": "user-admin",
           "kind": db_apps.APP_KIND_FOLDER, "hidden": False}
    monkeypatch.setattr(app_handlers.task_store, "app_actions_approved", lambda r: True)
    assert app_handlers._precheck(row, {"handler": "h"}) == db_apps.APP_PAUSED


def test_a_seat_back_is_forgotten_by_the_holder_cache(monkeypatch):
    from api.auth import seat_lock_live
    from auth import token_holder
    forgot: list[str] = []
    monkeypatch.setattr(token_holder, "forget", forgot.append)
    asyncio.run(seat_lock_live.end(db_seats.SeatChanges(unlock=["back-1", "back-2"])))
    assert forgot == ["back-1", "back-2"]


def test_the_create_button_asks_the_plan_as_the_installing_doors_do(hosted, monkeypatch, tmp_path):
    from fastapi.testclient import TestClient

    from app import app
    from auth.providers import UserContext, get_current_user
    from storage.agents import agent_store
    with get_conn() as conn:
        conn.execute("DELETE FROM agents")
        conn.commit()
    agent_store._invalidate_cache()
    agent_store.create_agent("seat-one", "One")
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)

    async def admin():
        return UserContext(sub="user-admin", email="admin@test.com", name="A", role="admin")
    app.dependency_overrides[get_current_user] = admin
    try:
        r = TestClient(app, base_url="https://testserver").post(
            "/v1/agents", json={"display_name": "Second", "execution_path": "claude-code-cli"})
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert (r.status_code, r.json()["detail"]) == (402, L.agent_limit_refusal(1))
    assert L.agent_limit_refusal(1) == (
        "This plan allows 1 agent, and it is in use. The owner changes the plan on the OtoDock website.")


def test_a_locked_persons_pushes_line_links_and_lent_accounts_wait(hosted):
    from api.agents.chats import sub_can_share_chat
    from services.phone.phone_identity import tied_user_problem
    from storage.automation import notification_store
    from storage.identity import credential_store
    _locked_member()
    with get_conn() as conn:
        conn.execute("UPDATE users SET username='seat-locked', role='admin' WHERE sub='seat-locked'")
        conn.execute("INSERT INTO push_subscriptions (id, user_sub, platform, subscription_data, "
                     "created_at, updated_at) VALUES ('ps1', 'seat-locked', 'web', '{}', %s, %s)",
                     (_iso(1), _iso(1)))
        conn.commit()
    assert notification_store.get_push_subscriptions("seat-locked") == []
    with get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM push_subscriptions WHERE user_sub='seat-locked'"
                            ).fetchone()["n"] == 1
    assert tied_user_problem("seat-locked", "seat-agent") == "the tied user has no seat on the current plan"
    assert sub_can_share_chat("seat-locked", {"user_sub": "seat-locked", "agent": "seat-agent",
                                              "id": "c1"}) is False
    assert credential_store._owner_manages("seat-locked", "seat-agent") is False


@pytest.mark.asyncio
async def test_a_locked_persons_own_computer_exchanges_nothing(hosted):
    from unittest.mock import AsyncMock, MagicMock, patch

    from core.remote.remote_execution import RemoteExecutionLayer
    cm = MagicMock()
    cm.clock_known = AsyncMock(return_value=True)
    layer = RemoteExecutionLayer(cm)
    machine = {"registered_by": "sub-own", "pairing_scope": "user"}
    with patch("storage.remote_store.get_remote_machine", return_value=machine), \
         patch("storage.database.get_username_by_sub", return_value="own"), \
         patch("storage.database.get_user_agent_roles", return_value={"agent-1": "editor"}), \
         patch("auth.license.sub_seat_locked", return_value=True):
        assert await layer.resolve_machine_sync_identity("m1", "agent-1") is None
    with patch("storage.remote_store.get_remote_machine", return_value=machine), \
         patch("storage.database.get_username_by_sub", return_value="own"), \
         patch("storage.database.get_user_agent_roles", return_value={"agent-1": "editor"}), \
         patch("auth.license.sub_seat_locked", return_value=False):
        assert await layer.resolve_machine_sync_identity("m1", "agent-1") == ("own", "editor")
    shared = {"registered_by": "sub-admin", "pairing_scope": "admin"}
    with patch("storage.remote_store.get_remote_machine", return_value=shared), \
         patch("storage.database.get_user", return_value={"role": "admin"}), \
         patch("auth.license.sub_seat_locked", return_value=True):
        assert await layer.resolve_machine_sync_identity("m1", "agent-1") == (None, "admin")


# ── a paused agent's apps wait with it ─────────────────────────────────────


def test_a_paused_agents_apps_wait_for_everyone(hosted):
    from auth.providers import UserContext
    from services.apps import audience, manifest
    from storage.agents import agent_store
    from storage.apps import db_apps
    agent_store.create_agent("seat-apps", "Apps")
    shared_row = {"agent": "seat-apps", "username": "", "owner_sub": "user-admin", "id": "a1"}
    assert not db_apps.app_row_dormant(shared_row)
    _mark(slug="seat-apps")
    assert db_apps.app_row_dormant(shared_row) and db_apps.dormant_reason(shared_row) == db_apps.APP_PAUSED
    admin = UserContext(sub="user-admin", email="a@t.com", name="A", role="admin")
    assert audience.app_access(shared_row, admin) is False
    assert manifest.sub_can_approve_surface("user-admin", shared_row) is False


def test_a_paused_agents_app_page_says_why(hosted, monkeypatch):
    from fastapi import HTTPException

    from api.apps import app_proxy
    from storage.agents import agent_store
    from storage.apps import db_apps
    agent_store.create_agent("seat-page", "Page")
    app_id = "0" * 8 + "-0000-0000-0000-" + "0" * 12
    row = {"id": app_id, "agent": "seat-page", "username": "", "owner_sub": "user-admin",
           "kind": db_apps.APP_KIND_FOLDER, "hidden": False}
    monkeypatch.setattr(app_proxy.task_store, "get_app", lambda i: row if i == app_id else None)
    assert app_proxy._row_or_404(app_id) is row
    _mark(slug="seat-page")
    with pytest.raises(HTTPException) as refused:
        app_proxy._row_or_404(app_id)
    assert (refused.value.status_code, refused.value.detail) == (403, db_apps.APP_PAUSED)


def test_a_locked_owners_personal_app_waits(hosted):
    from storage.agents import agent_store
    from storage.apps import db_apps
    agent_store.create_agent("seat-own-app", "Own")
    db.upsert_user("seat-owner", "seat-owner@t.com", "seat-owner", "member")
    db.add_user_agent("seat-owner", "seat-own-app", "editor", "test")
    assert db_apps.owner_holds_agent("seat-own-app", "seat-owner") is True
    _mark(sub="seat-owner")
    assert db_apps.owner_holds_agent("seat-own-app", "seat-owner") is False


# ── the agent cap at the doors that install agents ─────────────────────────


def test_the_installing_doors_ask_the_plan_on_a_hosted_install(hosted, signer):
    from storage.agents import agent_store
    with get_conn() as conn:
        conn.execute("DELETE FROM agents")
        conn.commit()
    agent_store._invalidate_cache()
    agent_store.create_agent("seat-only", "Only")
    L.set_license_key(signer(agent_limit=2))
    assert L.refuse_new_agents(1) == ""
    assert L.refuse_new_agents(2) == L.agent_limit_refusal(2)
    L.set_license_key(signer(sequence=2, agent_limit=-1))
    assert L.refuse_new_agents(50) == ""


@pytest.mark.asyncio
async def test_the_template_installer_refuses_a_full_plan_before_it_makes_anything(hosted, monkeypatch, tmp_path):
    from fastapi import HTTPException

    from services.community import community_agent_installer as installer
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    monkeypatch.setattr(L, "refuse_new_agents", lambda count=1: "full")
    from unittest.mock import MagicMock
    template = MagicMock(slug="t", display_name="T", mcps=[], apps=[], checks=[])
    with pytest.raises(HTTPException) as refused:
        await installer.install_from_extracted_template(
            template=template, target_slug="seat-new", installer_user_sub="user-admin",
            installer_role="admin", source_label="t")
    assert refused.value.status_code == 402 and refused.value.detail == "full"
    assert not (tmp_path / "seat-new").exists()


def test_a_department_set_asks_once_for_every_agent_it_makes(hosted, monkeypatch):
    from services.community import department_set_installer as sets
    asked = []
    monkeypatch.setattr(L, "refuse_new_agents", lambda count=1: asked.append(count) or "full")
    monkeypatch.setattr(sets, "department_name_problem", lambda name: "")
    monkeypatch.setattr(sets, "require_platform_compat", lambda dset: None)
    monkeypatch.setattr(sets.assignment, "require_assigner", lambda u: None)
    monkeypatch.setattr(sets, "running_job", lambda slug: None)
    monkeypatch.setattr(sets, "plan_members", lambda *a: [
        {"action": sets.ACTION_NEW}, {"action": sets.ACTION_ADOPT}, {"action": sets.ACTION_NEW}])
    dset = type("S", (), {"slug": "seat-set", "version": "1"})()
    with pytest.raises(sets.SetInstallRefused) as refused:
        asyncio.run(sets.start(dset, {}, "Sales", object(), consent=True))
    assert refused.value.status == 402 and asked == [2]


# ── what the admin sees, and the plan's sentences ──────────────────────────


def test_the_admin_sees_who_holds_no_seat_and_which_agents_are_paused(hosted):
    from fastapi.testclient import TestClient

    from app import app
    from auth.providers import UserContext, get_current_user
    from storage.agents import agent_store
    _locked_member()
    agent_store.create_agent("seat-listed", "Listed")
    _mark(slug="seat-listed")

    async def admin():
        return UserContext(sub="user-admin", email="admin@test.com", name="A", role="admin")
    app.dependency_overrides[get_current_user] = admin
    try:
        client = TestClient(app, base_url="https://testserver")
        users = {u["sub"]: u for u in client.get("/v1/admin/users").json()["users"]}
        assert users["seat-locked"]["seat_locked"] is True and users["user-admin"]["seat_locked"] is False
        assert "seat_locked_at" not in users["seat-locked"]
        agents = {a["name"]: a for a in client.get("/v1/agents?all=true").json()["agents"]}
        assert agents["seat-listed"]["paused"] is True
    finally:
        app.dependency_overrides.pop(get_current_user, None)


def test_a_full_plan_says_the_owner_changes_it_on_the_website(hosted):
    owner = "The owner changes the plan on the OtoDock website."
    assert L.seat_limit_refusal(5, 5) == f"This plan has 5 seats, and all are taken. {owner}"
    assert L.seat_limit_refusal(1, 1) == f"This plan has 1 seat, and it is taken. {owner}"
    assert L.agent_limit_refusal(3) == f"This plan allows 3 agents, and all are in use. {owner}"
    assert L.agent_limit_refusal(1) == f"This plan allows 1 agent, and it is in use. {owner}"
    assert L.AGENT_PAUSED.endswith(owner)
    from storage.apps import db_apps
    assert db_apps.APP_PAUSED == f"This app is paused with its agent. {owner}"


def test_a_removal_runs_the_pass_after_its_last_write(hosted, signer, monkeypatch):
    from fastapi.testclient import TestClient

    from app import app
    from auth.providers import UserContext, get_current_user
    _owner()
    subs = _people(3)
    L.set_license_key(signer(user_limit=db.count_users() - 1))
    _pass()
    assert _locked() == {subs[-1]}

    async def admin():
        return UserContext(sub="user-admin", email="admin@test.com", name="A", role="admin")
    app.dependency_overrides[get_current_user] = admin
    try:
        r = TestClient(app, base_url="https://testserver").delete(f"/v1/admin/users/{subs[0]}")
        assert r.status_code == 200, r.text
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert _locked() == set()


def test_an_agents_removal_wakes_the_next_paused_agent(hosted, signer):
    from fastapi.testclient import TestClient

    from app import app
    from auth.providers import UserContext, get_current_user
    from storage.agents import agent_store
    with get_conn() as conn:
        conn.execute("DELETE FROM agents")
        conn.commit()
    agent_store._invalidate_cache()
    for slug, made in (("seat-first", 3), ("seat-second", 2), ("seat-third", 1)):
        agent_store.create_agent(slug, slug)
        with get_conn() as conn:
            conn.execute("UPDATE agents SET created_at=%s WHERE slug=%s", (_iso(made), slug))
            conn.commit()
    L.set_license_key(signer(agent_limit=2))
    _pass()
    assert _paused() == {"seat-third"} and L.agent_paused("seat-third")

    async def admin():
        return UserContext(sub="user-admin", email="admin@test.com", name="A", role="admin")
    app.dependency_overrides[get_current_user] = admin
    try:
        r = TestClient(app, base_url="https://testserver").request(
            "DELETE", "/v1/agents/seat-first", json={"confirm_slug": "seat-first"})
        assert r.status_code == 200, r.text
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert _paused() == set() and not L.agent_paused("seat-third")


def test_the_hosted_caps_count_the_seats_held_and_the_agents_that_run(hosted, signer):
    from storage.agents import agent_store
    with get_conn() as conn:
        conn.execute("DELETE FROM agents")
        conn.commit()
    agent_store._invalidate_cache()
    agent_store.create_agent("seat-runs", "Runs")
    agent_store.create_agent("seat-rests", "Rests")
    _mark(slug="seat-rests")
    seated = db.count_users()
    _locked_member()
    L.set_license_key(signer(user_limit=seated + 1, agent_limit=2))
    assert L.check_seat_limit() == (True, seated, seated + 1)
    assert L.check_agent_count_limit() == (True, 1, 2)


def test_a_self_hosted_install_counts_no_agent_at_an_installing_door(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)

    def counted(*a, **k):
        raise AssertionError("a self-hosted installing door counted the agents")
    monkeypatch.setattr(L, "check_agent_count_limit", counted)
    monkeypatch.setattr(L, "_advance_seen_clock", counted)
    assert L.refuse_new_agents(1000) == ""


# ── sessions taken back after a restart, and what a pass ends at once ──────


def test_a_restart_takes_back_no_session_of_a_person_with_no_seat_or_a_paused_agent(hosted, monkeypatch):
    from types import SimpleNamespace

    from services.agents import offboarding_sessions as offboard
    from services.oauth import github_apps
    from services.scheduler import run_readopt
    from storage.agents import agent_store
    agent_store.create_agent("seat-back", "Back")
    _locked_member()
    contexts = {
        "s-locked": SimpleNamespace(username="seat-locked", agent="seat-back", role="member", is_external=False),
        "s-agent": SimpleNamespace(username="", agent="seat-back", role="", is_external=False),
    }
    monkeypatch.setattr("core.session.session_state.get_session_security", contexts.get)
    monkeypatch.setattr(run_readopt, "_placed_here", lambda ctx, mid: True)
    monkeypatch.setattr(run_readopt, "_kept_state", lambda sid: (None, 0))
    monkeypatch.setattr(offboard, "account_left", lambda ctx: False)
    monkeypatch.setattr(github_apps, "reach_moved", lambda sid: False)
    monkeypatch.setattr(offboard, "_people", lambda subs, names: (
        {"seat-locked": (db.get_user("seat-locked"), {"seat-back": "editor"})}, {"seat-locked": "seat-locked"}))
    lost = run_readopt._lost_standing("m1", {"s-locked": {}, "s-agent": {}}, stops=False, starts=False)
    assert lost == {"s-locked": run_readopt.LOST_NO_SEAT}
    _mark(slug="seat-back")
    lost = run_readopt._lost_standing("m1", {"s-locked": {}, "s-agent": {}}, stops=False, starts=False)
    assert lost == {"s-locked": run_readopt.LOST_PAUSED, "s-agent": run_readopt.LOST_PAUSED}
    # Work under way is never cut by a pause; a person with no seat loses it all.
    lost = run_readopt._lost_standing("m1", {"s-locked": {}, "s-agent": {}}, stops=False, starts=False,
                                      working={"s-locked", "s-agent"})
    assert lost == {"s-locked": run_readopt.LOST_NO_SEAT}


def test_a_pass_ends_a_locked_persons_sessions_at_once(monkeypatch):
    from api.auth import seat_lock_live, sign_ins
    from services.agents import offboarding_sessions as off
    from services.remote import account_closing
    calls = []

    async def end_live(sub, username, reason):
        calls.append(("end_live", sub))

    async def stop_person_runs(sub, reason):
        calls.append(("runs", sub, reason))

    async def lender_left(sub):
        calls.append(("lent", sub))

    monkeypatch.setattr(sign_ins, "end_live", end_live)
    monkeypatch.setattr(off, "stop_person_runs", stop_person_runs)
    monkeypatch.setattr(account_closing, "lender_left", lender_left)
    asyncio.run(seat_lock_live._sweep(db_seats.SeatChanges(lock=["p1"])))
    assert calls == [("end_live", "p1"), ("runs", "p1", L.NO_SEAT_WORK), ("lent", "p1")]


@pytest.fixture
def lent_set(hosted, monkeypatch):
    """Agent ``seat-lends``, whose own set of Mail X holds the account each
    of its two managers lends it; the pass's sign-out and the stop of the
    person's own runs left out."""
    from api.auth import sign_ins
    from core.session import session_state
    from services.agents import offboarding_sessions as off
    from storage.agents import agent_store
    from storage.identity import credential_store, service_account_set

    async def nothing(*a, **kw):
        return 0
    monkeypatch.setattr(sign_ins, "end_live", nothing)
    monkeypatch.setattr(off, "stop_person_runs", nothing)
    agent_store.create_agent("seat-lends", "Lends")
    for sub in ("seat-lender", "seat-other"):
        db.upsert_user(sub, f"{sub}@t.com", sub, "member")
        db.add_user_agent(sub, "seat-lends", "manager", "test")
        credential_store.set_user_credentials(sub, "mail-x", {"k": sub}, account_label=sub)
        assert service_account_set.add_service_account_to_agent(
            "mail-x", "seat-lends", account_label=sub, owner_sub=sub) == ""
    monkeypatch.setattr(session_state, "_lenders_left", {})
    yield "seat-lends"
    credential_store.delete_all_mcp_credentials("mail-x")


def _lock_lender() -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET seat_locked_at=%s WHERE sub='seat-lender'", (_iso(0),))
        conn.commit()


def _two_tools(sid: str, lender: str) -> None:
    from core.credentials import mcp_broker
    mcp_broker.provision(sid, {"mail-x": mcp_broker.SecretBundle(env={"K": lender}),
                               "drive-x": mcp_broker.SecretBundle(env={"K": "drive"})})


def test_an_account_a_locked_person_lends_stops_for_the_agents_running_work(lent_set):
    """The pass takes the account a newly locked manager lends the agent out
    of the agent's running work: its next call through it is refused, its
    other tools stay. Work on another lender's account keeps it."""
    from api.auth import seat_lock_live
    from auth.path_policy import SecurityContext
    from core.credentials import mcp_broker
    from core.session import session_state
    sessions = {"s-lent": "seat-lender", "s-other": "seat-other"}
    for sid, lender in sessions.items():
        session_state.set_session_security(sid, SecurityContext(
            role="manager", username="", agent=lent_set, is_admin_agent=False,
            agent_accounts=(("mail-x", lender, lender),)))
        _two_tools(sid, lender)
    try:
        _lock_lender()
        asyncio.run(seat_lock_live._end_person("seat-lender"))
        assert mcp_broker.get("s-lent", "mail-x") is None and mcp_broker.withdrawn("s-lent", "mail-x")
        assert mcp_broker.get("s-lent", "drive-x") is not None
        assert mcp_broker.get("s-other", "mail-x").env == {"K": "seat-other"}
    finally:
        for sid in sessions:
            mcp_broker.purge_session(sid)
            session_state.cleanup_session_permission_state(sid)


def test_a_build_that_took_a_locked_persons_account_before_the_pass_loses_it_as_it_registers(
        lent_set, monkeypatch):
    """A task's build took the account a manager lends the agent, and its
    session registers after the pass that locked them: the tool is taken out
    of it as it registers, its other tools stay, and the session runs on."""
    import time

    from api.auth import seat_lock_live
    from auth.path_policy import SecurityContext
    from core import background
    from core.credentials import mcp_broker
    from core.session import session_state
    from services.oauth import github_apps
    from services.remote import account_closing
    monkeypatch.setattr(session_state, "_stale_build_hooks", [])

    async def go():
        background.bind_loop()
        github_apps.register()
        account_closing.register()
        session_state.note_built_agent_accounts(
            "s-flight", lent_set, (("mail-x", "seat-lender", "seat-lender"),), read_at=time.monotonic(),
            reads=((lent_set, "mail-x", "seat-lender", "seat-lender", False),))
        _two_tools("s-flight", "seat-lender")
        _lock_lender()
        await seat_lock_live._end_person("seat-lender")
        session_state.set_session_security("s-flight", SecurityContext(
            role="manager", username="", agent=lent_set, is_admin_agent=False))
        await asyncio.sleep(0)
        await asyncio.gather(*background.running("account-closing"), *background.running("github-reach"))

    try:
        asyncio.run(go())
        assert mcp_broker.get("s-flight", "mail-x") is None and mcp_broker.withdrawn("s-flight", "mail-x")
        assert mcp_broker.get("s-flight", "drive-x").env == {"K": "drive"}
        assert session_state.get_session_security("s-flight") is not None
    finally:
        mcp_broker.purge_session("s-flight")
        session_state.cleanup_session_permission_state("s-flight")


def test_a_lenders_hand_off_leaves_the_hand_off_of_a_changed_row_to_come(monkeypatch):
    """A build handed for its lender's lost seat as it registers is handed
    again, with its rows, when a row it read changes before its start: the
    lender's hand-off marks nothing."""
    import time

    from auth.path_policy import SecurityContext
    from core.session import session_state
    handed: list = []
    monkeypatch.setattr(session_state, "_stale_build_hooks", [lambda _sid, _agent, rows: handed.append(rows)])
    monkeypatch.setattr(session_state, "_lenders_left", {})
    row = ("seat-lends", "mail-x", "seat-lender", "seat-lender", False)
    try:
        session_state.note_built_agent_accounts("s-twice", row[0], (row[1:4],), read_at=time.monotonic(),
                                                reads=(row,))
        session_state.note_lender_left("seat-lender")
        session_state.set_session_security("s-twice", SecurityContext(
            role="manager", username="", agent=row[0], is_admin_agent=False))
        session_state.note_reach_changed(*row[:4], personal=False)
        with pytest.raises(session_state.StaleBuild):
            session_state.refuse_stale("s-twice", "dashboard")
        assert handed == [(), (row,)]
    finally:
        session_state.cleanup_session_permission_state("s-twice")
        session_state._reach_changes.pop(row, None)


def test_after_the_pass_an_apps_next_press_builds_its_tools_again(lent_set):
    """The agent's app managers when a manager who lends it an account is
    locked: none built before the lock stays in its pool, an idle one is
    closed now and a busy one once its press ends."""
    from types import SimpleNamespace

    from api.auth import seat_lock_live
    from core import background
    from services.apps import headless_exec as hx
    closed: list[str] = []
    keys = [(lent_set, "", "mail-x", hx.FULL), (lent_set, "", "drive-x,mail-x", hx.FULL)]

    async def go():
        manager = SimpleNamespace(tool_timeout=5)
        idle, busy = (hx._Entry(manager, sid, "", frozenset({"mail-x"})) for sid in ("s-idle", "s-busy"))
        hx._pool.update(zip(keys, (idle, busy), strict=True))
        busy.busy = 1
        _lock_lender()
        await seat_lock_live._end_person("seat-lender")
        assert [k for k in hx._pool if k[0] == lent_set] == []
        assert closed == ["s-idle"]
        busy.busy = 0
        await asyncio.gather(*background.running("headless_exec"))
        assert closed == ["s-idle", "s-busy"]

    async def close_manager(entry):
        closed.append(entry.session_id)
    real = hx.close_manager
    hx.close_manager = close_manager
    try:
        asyncio.run(go())
    finally:
        hx.close_manager = real
        for key in keys:
            hx._pool.pop(key, None)


def test_a_paused_agents_open_turn_runs_to_its_end_and_nothing_waits_behind_it(monkeypatch):
    """A pause cuts nothing under way. The terminal whose turn is open stays
    until that turn ends (``chat_rebuild.open_turn``, the one owner), then
    closes; an idle chat closes at once; what waits in each queue goes back
    to its authors; the apps' servers stop and keep their rows."""
    from types import SimpleNamespace

    from api.auth import seat_lock_live
    from core.events import input_queue
    from core.session import chat_rebuild, interactive_registry, interactive_session
    from services.agents import offboarding_sessions as off
    from services.apps import app_lifecycle
    from services.remote import chat_move
    from storage.agents import agent_store
    agent_store.create_agent("seat-quiet", "Quiet")
    for cid, sid in (("c-term", "s-term"), ("c-idle", "s-idle")):
        db.create_chat(cid, "user-admin", "seat-quiet", "default")
        db.update_chat(cid, session_id=sid)
    term = SimpleNamespace(session_id="s-term", chat_id="c-term", agent_name="seat-quiet", turn_open=True,
                           question_parked=False, submit_settling=False, alive=True)
    closed, returned, stopped = [], [], []

    async def close_chat_session(chat, *, reason, require_idle, lock, **kw):
        if require_idle and chat_rebuild.turn_open_while_held(chat):
            raise chat_rebuild.ChatBusy(chat["id"])
        closed.append((chat["id"], reason))
        if chat["id"] == "c-term":
            term.alive = False
        return True

    async def return_all(cid, reason, **kw):
        returned.append((cid, reason))
        return []

    async def stop_rows(rows):
        stopped.extend(r["id"] for r in rows)
        return len(rows)

    async def forget_rows(rows):
        raise AssertionError("a pause keeps the apps' schedules and triggers")

    monkeypatch.setattr(off, "agent_chat_sessions", lambda agent: [
        off.Live("s-term", agent, off.INTERACTIVE, "", "", ""), off.Live("s-idle", agent, off.POOL, "", "", "")])
    monkeypatch.setattr(interactive_session, "get", lambda sid: term if sid == "s-term" else None)
    monkeypatch.setattr(interactive_session, "find_live_for_chat",
                        lambda cid: term if cid == "c-term" and term.alive else None)
    monkeypatch.setattr(interactive_registry, "background_reported", lambda s: False)
    monkeypatch.setattr(chat_rebuild, "close_chat_session", close_chat_session)
    monkeypatch.setattr(chat_rebuild, "still_live", lambda chat, sid, terminals: term.alive)
    monkeypatch.setattr(chat_move, "open_turn", lambda chat, **kw: chat_rebuild.turn_open_while_held(chat))
    monkeypatch.setattr(chat_move, "TURN_POLL_S", 0.01)
    monkeypatch.setattr(input_queue, "return_all", return_all)
    monkeypatch.setattr(app_lifecycle, "stop_rows", stop_rows)
    monkeypatch.setattr(app_lifecycle, "forget_rows", forget_rows)
    monkeypatch.setattr(app_lifecycle, "_personal_rows_of_agent", lambda agent: [{"id": "own-app"}])
    monkeypatch.setattr(seat_lock_live.task_store, "list_live_meetings_of_agent", lambda agent: [])

    async def main():
        await seat_lock_live._end_agent("seat-quiet")
        await asyncio.sleep(0.05)
        assert closed == [("c-idle", L.PAUSE_CLOSE)]          # the terminal's turn is open
        assert sorted(returned) == [("c-idle", "drive_refused"), ("c-term", "drive_refused")]
        term.turn_open = False
        for _ in range(100):
            await asyncio.sleep(0.01)
            if len(closed) == 2:
                break
    asyncio.run(main())
    assert closed == [("c-idle", L.PAUSE_CLOSE), ("c-term", L.PAUSE_CLOSE)]
    assert stopped == ["own-app"]

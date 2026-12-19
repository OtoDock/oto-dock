"""The one verdict on whether a turn may spend (``services/billing/budget``):
whose ceilings are read, in which order, what stops a turn, when a reached
cap lets it go on, and that a reading which fails never holds one. Every
door names who typed its turn (``typist``): the contract the send, a key's
turn and a meeting call it by.

Run: cd proxy && venv/bin/python -m pytest tests/billing/test_budget.py -v
"""

from __future__ import annotations

import dataclasses

import pytest

from services.billing import budget, pool_caps, usage_service
from services.engines import subscription_pool
from storage import database as task_store
from storage.agents import agent_store
from storage.billing import subscription_store

PERSON = "user-viewer"
AG = "budget-agent"
ENGINE = "claude-code-cli"

FREE = {"allowed": True, "warning": False, "periods": {"monthly": None, "weekly": None}}
FREE_PERSON = {"allowed": True, "warning": False,
               "periods": {"monthly": None, "weekly": None, "self": {"monthly": None, "weekly": None}}}
NEAR = {"allowed": True, "warning": True, "periods": {"monthly": {"percent": 85.0}, "weekly": None}}
OVER = {"allowed": False, "warning": True, "periods": {"monthly": {"percent": 100.0}, "weekly": None}}


def _cap(*, hit: bool = False, warning: bool = False, on_reached: str = pool_caps.STOP) -> pool_caps.CapStatus:
    s = pool_caps.CapStatus(scope="user", target=PERSON, layer=ENGINE, configured=True, accounts=1,
                            allowed=not hit, warning=warning or hit, on_reached=on_reached,
                            hits=["week_pct"] if hit else [])
    return s


@pytest.fixture
def reads(monkeypatch):
    """Every reading, recorded; each answers what its key holds."""
    said: dict = {"user": FREE_PERSON, "agent": FREE, "cap": _cap(), "key": True, "role": "creator"}
    asked: list = []

    def _answer(key, *args):
        asked.append((key, *args))
        value = said[key]
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(task_store, "get_user", lambda sub: {"sub": sub, "role": said["role"]} if said["role"] else None)
    monkeypatch.setattr(usage_service, "check_user_limit", lambda sub, role: _answer("user", sub, role))
    monkeypatch.setattr(usage_service, "check_agent_limit", lambda agent: _answer("agent", agent))
    monkeypatch.setattr(pool_caps, "evaluate", lambda scope, target, layer: _answer("cap", scope, target, layer))
    monkeypatch.setattr(subscription_pool, "cap_continue_available", lambda layer, sub: _answer("key", layer, sub))
    return said, asked


def _person() -> budget.Verdict:
    return budget.verdict(PERSON, agent=AG, engine=ENGINE, typist=None)


def _shared() -> budget.Verdict:
    return budget.verdict(None, agent=AG, engine=ENGINE, typist=None)


# ---------------------------------------------------------------------------
# Whose ceilings
# ---------------------------------------------------------------------------

def test_a_persons_turn_reads_their_limit_and_their_pool(reads):
    _said, asked = reads
    v = _person()
    assert asked == [("user", PERSON, "creator"), ("cap", "user", PERSON, ENGINE)]
    assert v.allowed and v.payer == PERSON and v.agent == AG and v.engine == ENGINE
    assert v.limit == FREE_PERSON and v.cap is not None and not (v.limit_warning or v.cap_warning or v.continues)


def test_the_shared_subscriptions_read_the_agents_limit_and_the_platforms_pool(reads):
    _said, asked = reads
    v = _shared()
    assert asked == [("agent", AG), ("cap", "platform", "", ENGINE)] and v.allowed and v.payer is None


def test_the_limits_role_is_the_one_the_persons_row_holds_now(reads):
    said, asked = reads
    said["role"] = "member"
    _person()
    # A person whose row is gone answers to a member's limit.
    said["role"] = None
    _person()
    assert [a[2] for a in asked if a[0] == "user"] == ["member", "member"]


def test_no_agent_and_no_engine_read_nothing(reads):
    _said, asked = reads
    v = budget.verdict(None, agent="", engine="", typist=None)
    assert asked == [] and v.allowed and v.limit == FREE and v.cap is None
    # A person is read with no agent named, and an engine with no payer.
    budget.verdict(PERSON, agent="", engine="", typist=None)
    budget.verdict(None, agent="", engine=ENGINE, typist=None)
    assert [a[0] for a in asked] == ["user", "cap"]


# ---------------------------------------------------------------------------
# Who typed the turn
# ---------------------------------------------------------------------------

def test_every_door_names_who_typed_its_turn():
    with pytest.raises(TypeError):
        budget.verdict(PERSON, agent=AG, engine=ENGINE)  # type: ignore[call-arg]


def test_a_payer_who_typed_is_read_once(reads):
    _said, asked = reads
    v = budget.verdict(PERSON, agent=AG, engine=ENGINE, typist=PERSON)
    assert asked == [("user", PERSON, "creator"), ("cap", "user", PERSON, ENGINE)]
    assert v.allowed and v.payer == v.reader == PERSON


def test_a_typist_on_the_shared_subscriptions_is_read_after_them(reads):
    """As a send reads its sender: the agent's limit and the shared pool,
    then the typist's own limit and own pool."""
    _said, asked = reads
    v = budget.verdict(None, agent=AG, engine=ENGINE, typist=PERSON)
    assert asked == [("agent", AG), ("cap", "platform", "", ENGINE),
                     ("user", PERSON, "creator"), ("cap", "user", PERSON, ENGINE)]
    assert v.allowed and v.payer is None and v.reader is None


def test_the_typists_own_limit_stops_a_turn_another_pays_and_says_whose(reads, monkeypatch):
    said, _asked = reads
    said["user"] = OVER
    v = budget.verdict(None, agent=AG, engine=ENGINE, typist=PERSON)
    assert (v.stopped_by, v.payer, v.reader) == (budget.LIMIT, None, PERSON)
    assert v.limit["periods"] == OVER["periods"]
    said["user"] = FREE_PERSON
    monkeypatch.setattr(pool_caps, "evaluate",
                        lambda scope, target, layer: _cap(hit=scope == "user"))
    v = budget.verdict(None, agent=AG, engine=ENGINE, typist=PERSON)
    assert (v.stopped_by, v.reader) == (budget.CAP, PERSON)


def test_the_payers_stop_comes_first_and_reads_no_typist(reads):
    said, asked = reads
    said["agent"] = OVER
    v = budget.verdict(None, agent=AG, engine=ENGINE, typist=PERSON)
    assert (v.stopped_by, v.reader) == (budget.LIMIT, None)
    assert [a[0] for a in asked] == ["agent"]


def test_with_no_stop_a_warning_of_either_stands_the_payers_first(reads):
    said, _asked = reads
    said["user"] = NEAR
    v = budget.verdict(None, agent=AG, engine=ENGINE, typist=PERSON)
    assert v.allowed and v.limit_warning and v.reader == PERSON
    said["agent"] = NEAR
    v = budget.verdict(None, agent=AG, engine=ENGINE, typist=PERSON)
    assert v.allowed and v.limit_warning and v.reader is None


# ---------------------------------------------------------------------------
# What stops a turn
# ---------------------------------------------------------------------------

def test_a_reached_limit_stops_first_and_the_cap_is_not_read(reads):
    said, asked = reads
    said["user"], said["cap"] = OVER, _cap(hit=True, on_reached=pool_caps.CONTINUE)
    v = _person()
    assert not v.allowed and v.stopped_by == budget.LIMIT and v.cap is None and not v.continues
    assert v.limit["periods"] == OVER["periods"] and [a[0] for a in asked] == ["user"]
    said["agent"] = OVER
    assert _shared().stopped_by == budget.LIMIT


def test_a_reached_cap_that_says_stop_stops(reads):
    said, asked = reads
    said["cap"] = _cap(hit=True)
    v = _person()
    assert not v.allowed and v.stopped_by == budget.CAP and v.cap.hits == ["week_pct"]
    assert not v.continues and not v.cap_warning
    assert "key" not in [a[0] for a in asked]


@pytest.mark.parametrize("verdict,sub", [(_person, PERSON), (_shared, None)])
def test_a_reached_cap_that_says_continue_goes_on_with_a_key(reads, verdict, sub):
    said, asked = reads
    said["cap"] = _cap(hit=True, on_reached=pool_caps.CONTINUE)
    v = verdict()
    assert v.allowed and v.continues and v.cap_warning and v.cap is not None
    assert asked[-1] == ("key", ENGINE, sub)
    said["key"] = False
    v = verdict()
    assert not v.allowed and v.stopped_by == budget.CAP and not v.continues and not v.cap_warning


def test_the_two_warnings_are_each_their_own(reads):
    said, _asked = reads
    said["user"] = NEAR
    v = _person()
    assert v.allowed and v.limit_warning and not v.cap_warning
    said["user"], said["cap"] = FREE, _cap(warning=True)
    v = _person()
    assert v.allowed and v.cap_warning and not v.limit_warning and not v.continues


# ---------------------------------------------------------------------------
# A reading that fails
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("verdict,limit,unread", [(_person, "user", FREE_PERSON), (_shared, "agent", FREE)])
def test_a_limit_that_cannot_be_read_never_holds_a_turn_and_the_cap_is_still_read(reads, verdict, limit, unread):
    """A door spreads the periods into its frame, so what was not read has
    the shape of what was: the agent's, and the person's with their own."""
    said, _asked = reads
    said[limit] = RuntimeError("store")
    v = verdict()
    assert v.allowed and v.limit == unread and v.cap is not None
    said["cap"] = _cap(hit=True)
    assert verdict().stopped_by == budget.CAP


def test_a_person_that_cannot_be_read_never_holds_a_turn(reads, monkeypatch):
    def _down(_sub):
        raise RuntimeError("store")
    monkeypatch.setattr(task_store, "get_user", _down)
    assert _person().allowed


def test_a_cap_that_cannot_be_read_never_holds_a_turn(reads):
    said, _asked = reads
    said["cap"] = RuntimeError("store")
    v = _person()
    assert v.allowed and v.cap is None and not v.cap_warning
    # The limit still stops.
    said["user"] = OVER
    assert _person().stopped_by == budget.LIMIT


def test_a_key_list_that_cannot_be_read_never_holds_a_turn(reads):
    """And claims no key: a door that recycles a session for one does not."""
    said, _asked = reads
    said["cap"], said["key"] = _cap(hit=True, on_reached=pool_caps.CONTINUE), RuntimeError("store")
    v = _person()
    assert v.allowed and not v.continues and not v.cap_warning


def test_a_verdict_is_a_record():
    v = budget.Verdict(None, AG, ENGINE, FREE, None, "", False, None)
    with pytest.raises(dataclasses.FrozenInstanceError):
        v.stopped_by = budget.CAP


# ---------------------------------------------------------------------------
# On the stores the doors read today
# ---------------------------------------------------------------------------

def test_the_verdict_agrees_with_the_limits_as_they_are_set(temp_db):
    """Read through the real readers: the same answer the doors give one by
    one, and what is not read in the shape they answer."""
    agent_store.create_agent(AG, "Budget")
    assert _person().allowed and _shared().allowed
    assert _person().limit == usage_service.check_user_limit(PERSON, "member") == FREE_PERSON
    assert _shared().limit == usage_service.check_agent_limit(AG) == FREE
    task_store.upsert_usage_limit("user_override", PERSON, "monthly", 0.0, "user-admin")
    v = _person()
    assert v.stopped_by == budget.LIMIT and v.limit["periods"]["monthly"]["percent"] == 100.0
    assert v.limit == usage_service.check_user_limit(PERSON, "member")
    # The person's limit is no limit of the agent's own work.
    assert _shared().allowed
    task_store.upsert_usage_limit("agent", AG, "weekly", 0.0, "user-admin")
    assert _shared().stopped_by == budget.LIMIT
    assert _shared().limit == usage_service.check_agent_limit(AG)


def _account(auth: str, owner: str, **kw) -> str:
    return subscription_store.add_subscription(
        ENGINE, "anthropic", auth, owner_sub=owner, oauth_email=f"{owner}-{auth}@x.test", **kw)["id"]


def _cap_row(scope: str, target: str, week_usd: float, on_reached: str = pool_caps.STOP) -> None:
    fields = {f: None for f in pool_caps.CAP_FIELDS} | {"week_usd": week_usd}
    subscription_store.upsert_pool_cap(scope, target, on_reached=on_reached, updated_by="t", **fields)
    pool_caps.clear_cache()


def test_the_verdict_agrees_with_the_caps_as_they_are_set(temp_db):
    """A cap row, the accounts it stands over and what they spent, read
    through the real readers: the person's pool and the shared one apart."""
    agent_store.create_agent(AG, "Budget")
    own = _account("oauth", PERSON, use_personal=True, contribute_platform=False)
    shared = _account("oauth", "user-admin", use_personal=False, contribute_platform=True)
    task_store.insert_usage_record(PERSON, AG, "user", "chat", "c", 9.0, source_key=own, message_count=1)
    _cap_row("user", PERSON, 100.0)
    v = _person()
    assert v.allowed and not v.cap_warning and v.cap.readings["week_usd"] == 9.0 and v.cap.accounts == 1
    _cap_row("user", PERSON, 10.0)
    assert _person().allowed and _person().cap_warning
    _cap_row("user", PERSON, 9.0)
    v = _person()
    assert v.stopped_by == budget.CAP and v.cap.hits == ["week_usd"] and not v.continues
    # A cap that says continue needs a key to go on with.
    _cap_row("user", PERSON, 9.0, pool_caps.CONTINUE)
    assert _person().stopped_by == budget.CAP
    _account("api_key", PERSON, use_personal=True, contribute_platform=False)
    v = _person()
    assert v.allowed and v.continues and v.cap_warning
    assert v.cap.to_public()["hits"] == ["week_usd"]
    # The person's cap is none of the shared pool's, and the other way round.
    assert _shared().allowed and _shared().cap.accounts == 1
    task_store.insert_usage_record(None, AG, "agent", "task", "c", 5.0, source_key=shared, message_count=1)
    _cap_row("platform", "", 5.0)
    assert _shared().stopped_by == budget.CAP and _person().allowed
    # An engine with no such account is under no cap.
    assert budget.verdict(PERSON, agent=AG, engine="codex-cli", typist=None).allowed


def test_one_turn_after_another_through_every_reader(temp_db):
    """No reading is faked: the person's row, the limits, the cap, the
    accounts with what they spent, and the keys. Each change of a row is the
    next turn's answer."""
    agent_store.create_agent(AG, "Budget")
    own = _account("oauth", PERSON, use_personal=True, contribute_platform=False)
    task_store.insert_usage_record(PERSON, AG, "user", "chat", "c", 9.0, source_key=own, message_count=1)
    # The limit of the platform role the row holds now.
    task_store.upsert_usage_limit("role_default", "creator", "monthly", 0.0, "user-admin")
    assert task_store.get_user(PERSON)["role"] == "member" and _person().allowed
    task_store.update_user_role(PERSON, "creator")
    _cap_row("user", PERSON, 9.0, pool_caps.CONTINUE)
    v = _person()
    assert (v.stopped_by, v.cap, v.limit_warning) == (budget.LIMIT, None, True)
    task_store.update_user_role(PERSON, "member")
    # The limit no longer stops, so the cap is read: reached, with no key.
    v = _person()
    assert (v.stopped_by, v.continues, v.cap.hits) == (budget.CAP, False, ["week_usd"])
    _account("api_key", PERSON, use_personal=True, contribute_platform=False)
    v = _person()
    assert (v.stopped_by, v.continues, v.cap_warning, v.limit_warning) == ("", True, True, False)
    # The agent's own work reads neither the person's limit nor their pool.
    assert _shared().allowed and _shared().cap.accounts == 0
    task_store.upsert_usage_limit("agent", AG, "weekly", 0.0, "user-admin")
    assert _shared().stopped_by == budget.LIMIT and _person().allowed

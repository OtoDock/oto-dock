"""What a machine's report brings back, and what it may not.

An idle session comes back on its chat's model, which the machine is told when
its own differs. A chat's session whose tools were built on an account that is
out of its agent's set never comes back, whatever the security index still
keeps; work that runs on (a task, a call, a meeting, an app, a delegated
worker's round) comes back without that account's tools.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import psycopg
import pytest

from core import placement
from core.session import session_state
from services.scheduler import run_readopt, run_recovery
from tests.fixtures.ws_dashboard_harness import make_test_agent

MACHINE, SID = "machine-1", "sid-taken-back"
TOOL, LENDER = "mail-x", "u-lender"


# -- the model ----------------------------------------------------------------------------

class _Layer:
    def __init__(self, *, adopts=True, fails=False):
        self.adopts, self.fails = adopts, fails
        self.record: dict = {}
        self.told: list[tuple[str, str]] = []

    async def adopt_idle_session(self, **kw):
        self.record = kw
        return self.adopts

    async def change_model(self, sid, model):
        assert self.record, "told before it was taken back"
        self.told.append((sid, model))
        if self.fails:
            raise RuntimeError("the link is down")


def _take_back(monkeypatch, layer, *, chats: str, reported: str | None, served=("new-model", "old-model")):
    from storage.billing import subscription_store
    monkeypatch.setattr(subscription_store, "list_models",
                        lambda path=None: [{"model_id": m} for m in served])
    entry = {"execution_path": "codex-cli", "incarnation": "i-1"}
    if reported is not None:
        entry["model"] = reported
    return asyncio.run(run_readopt._take_back_idle(
        layer, MACHINE, SID, entry, {"id": "c", "agent": "a", "model": chats}, ("ask", 7), "codex-cli", False))


@pytest.mark.parametrize(("chats", "reported", "told"), [
    ("new-model", "old-model", ["new-model"]),   # the chat's was swapped while the platform was away
    ("new-model", "new-model", []),
    ("new-model", "", []),                       # a satellite that names none
    ("new-model", None, []),
    ("elsewhere", "old-model", []),              # not this engine's: the machine's own stays
    ("", "old-model", []),
])
def test_a_machine_is_told_the_chats_model_once_when_its_own_differs(monkeypatch, chats, reported, told):
    layer = _Layer()
    assert _take_back(monkeypatch, layer, chats=chats, reported=reported) is True
    assert layer.told == [(SID, m) for m in told]
    assert layer.record["model"] == (chats if chats == "new-model" else reported)
    assert layer.record["mode"] == "ask" and layer.record["token_floor"] == 7 and layer.record["incarnation"] == "i-1"


@pytest.mark.parametrize(("chats", "reported"), [
    ("gpt-6.3-astra", "gpt-6.2-astra"),        # the first start moved the chat while its process lived
    ("gpt-6.3-astra", "gpt-6-astra"),          # down the whole chain
    ("claude-fable-5-2", "claude-fable-5-1"),
])
def test_a_process_keeps_the_retired_model_it_started_with(monkeypatch, chats, reported):
    """The process is the engine it started on, which may not know the
    successor: it runs out on its own model, and its next process starts on
    the chat's."""
    layer = _Layer()
    assert _take_back(monkeypatch, layer, chats=chats, reported=reported, served=(chats,)) is True
    assert layer.told == []
    assert layer.record["model"] == reported


def test_one_that_is_not_taken_back_is_told_nothing(monkeypatch):
    layer = _Layer(adopts=False)
    assert _take_back(monkeypatch, layer, chats="new-model", reported="old-model") is False
    assert layer.told == []


def test_a_machine_that_cannot_be_told_keeps_its_session(monkeypatch):
    layer = _Layer(fails=True)
    assert _take_back(monkeypatch, layer, chats="new-model", reported="old-model") is True
    assert layer.told == [(SID, "new-model")]


# -- an account that left -------------------------------------------------------------------

@pytest.fixture
def lender(request) -> str:
    """Who lends the agent its accounts: an id with no bar unless a test
    names another (a single sign-on person's id is the provider's own)."""
    return getattr(request, "param", LENDER)


@pytest.fixture
def agent(temp_db, lender):
    """An agent with two accounts of its own for one tool, and a session of a
    machine that was built on the first."""
    from storage import database as task_store
    from storage.identity import credential_store, service_account_set
    slug = make_test_agent("taken-back", collaborative=False, default_scope="agent")
    task_store.upsert_user(lender, "lender@x", "Lender", "member")
    task_store.add_user_agent(lender, slug, "manager", "test")
    for label in ("first", "second"):
        credential_store.set_user_credentials(lender, TOOL, {"k": label}, account_label=label)
        assert service_account_set.add_service_account_to_agent(
            TOOL, slug, account_label=label, owner_sub=lender) == ""
    yield slug
    credential_store.delete_all_mcp_credentials(TOOL)
    session_state.cleanup_session_permission_state(SID)
    session_state._sessions.pop(SID, None)


def _built_on(agent: str, *accounts: tuple[str, str, str], sid: str = SID, kind: str = "dashboard") -> None:
    """A session of ``kind`` on the machine whose tools were built on
    ``accounts`` of the agent's own set."""
    from auth.path_policy import SecurityContext
    session_state.set_session_security(sid, SecurityContext(
        role="editor", username="", agent=agent, is_admin_agent=False, agent_accounts=accounts,
        placement=placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, machine_id=MACHINE)))
    session_state._record_session_use(sid, client_type=kind, agent=agent)


def _lost() -> dict:
    return run_recovery.lost_standing(MACHINE, {SID: {}})


def test_a_session_built_on_the_agents_accounts_comes_back(agent):
    _built_on(agent, (TOOL, LENDER, "first"), (TOOL, LENDER, "second"))
    assert _lost() == {}


def test_a_chats_session_built_on_an_account_that_left_does_not_come_back(agent):
    from storage.identity import credential_store
    _built_on(agent, (TOOL, LENDER, "second"))
    assert credential_store.remove_service_agent_binding(TOOL, agent, account_label="first")
    assert _lost() == {}
    assert credential_store.remove_service_agent_binding(TOOL, agent, account_label="second")
    assert _lost() == {SID: run_recovery.LOST_ACCOUNT}


def test_an_account_of_the_same_label_lent_by_another_is_another_account(agent):
    _built_on(agent, (TOOL, "u-someone-else", "first"))
    assert _lost() == {SID: run_recovery.LOST_ACCOUNT}


def test_a_session_a_team_switch_waits_to_close_comes_back_only_with_its_answer_running(agent, monkeypatch):
    """Its computer reports after the boot's settle: the settle kept the
    switch's wait for the session (its computer had not reported). Reported
    idle, the session does not come back; reported with its answer running,
    it comes back and is not stopped (the close follows the answer)."""
    from core import drain
    from services.remote import setup_reload
    from services.scheduler import continue_pass
    from storage import database as task_store
    from storage.chat import pending_rebuilds
    _built_on(agent, (TOOL, LENDER, "first"))
    cid = "c-switch-taken-back"
    task_store.create_chat(cid, LENDER, agent, "default")
    task_store.update_chat(cid, session_id=SID)
    pending_rebuilds.save(cid, pending_rebuilds.SETUP, person="", wait_s=600,
                          target=setup_reload._Life(SID, 0).target())

    async def settle() -> bool:
        await continue_pass.settle_waiters()
        waiting = setup_reload.waits(cid)
        task, _life = setup_reload._waiters.pop(cid)
        with monkeypatch.context() as m:   # the test's end is the platform's stop: the row stays
            m.setattr(drain, "stopping", lambda: True)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        return waiting
    assert asyncio.run(settle())
    assert [r["chat_id"] for r in pending_rebuilds.listed(pending_rebuilds.SETUP_SLOT)] == [cid]
    assert run_recovery.lost_standing(MACHINE, {SID: {}}, starts=False) == {SID: run_readopt.LOST_SETUP}
    assert run_recovery.lost_standing(MACHINE, {SID: {"turn_active": True}}, starts=False) == {}
    # Its turn waits to be replayed: the answer that ended while the platform
    # was down lands first.
    assert run_recovery.lost_standing(MACHINE, {SID: {}}, starts=False, replays=frozenset({SID})) == {}


@pytest.mark.parametrize("hosted", [True, False], ids=["hosted", "self-hosted"])
def test_a_switchs_close_and_a_pause_each_keep_work_under_way(agent, monkeypatch, hosted):
    """A session a switch's close waits for, on an agent paused on the plan.
    Reported idle, either rule declines it, and the cause given is the
    pause's, whose rule reads last; with its answer running or its turn to
    replay, both rules keep it. Self-hosted, a pause the rows carry answers
    nothing and the switch's cause stands."""
    import config
    from services.remote import setup_reload
    from storage import database as task_store
    from storage.agents import agent_store
    from storage.chat import pending_rebuilds
    _built_on(agent, (TOOL, LENDER, "first"))
    cid = "c-switch-paused"
    task_store.create_chat(cid, LENDER, agent, "default")
    task_store.update_chat(cid, session_id=SID)
    target = setup_reload._Life(SID, 0).target()
    pending_rebuilds.save(cid, pending_rebuilds.SETUP, person="", wait_s=600, target=target)
    monkeypatch.setattr(config, "OTODOCK_CLOUD", hosted)
    with agent_store._paused_lock:
        agent_store.store_paused({agent})
    try:
        assert run_recovery.lost_standing(MACHINE, {SID: {}}, starts=False) == {
            SID: run_readopt.LOST_PAUSED if hosted else run_readopt.LOST_SETUP}
        assert run_recovery.lost_standing(
            MACHINE, {SID: {"turn_active": True}}, starts=False, working={SID}) == {}
        assert run_recovery.lost_standing(
            MACHINE, {SID: {}}, starts=False, replays=frozenset({SID}), working={SID}) == {}
        pending_rebuilds.clear(cid, pending_rebuilds.SETUP, target=target)
        assert run_recovery.lost_standing(MACHINE, {SID: {}}, starts=False) == (
            {SID: run_readopt.LOST_PAUSED} if hosted else {})
    finally:
        with agent_store._paused_lock:
            agent_store.store_paused(())


def _recorded(agent: str, label: str, reach: dict | None, *, person: str = "", owner: str = LENDER) -> None:
    """The descriptor a start wrote: the tool's command-line credential, the
    reach it was built with and the account it was built on."""
    from core.credentials import mcp_gateway
    from core.credentials.mcp_gateway import CliCredential, TokenRef
    cli = {TOOL: CliCredential(host="github.com", token_ref=TokenRef("/nonexistent", label, ""),
                               manifest=TOOL, reach=reach)}
    mcp_gateway.write_descriptor(SID, {}, cli=cli, machine_id=MACHINE, agent=agent, user_sub=person,
                                 task_scope="user" if person else "agent",
                                 accounts={TOOL: f"{person or owner}|{label}"})


@pytest.mark.parametrize("lender", [LENDER, "auth0|maria"], indirect=True)
def test_a_session_whose_reach_changed_while_its_machine_was_away_does_not_come_back(agent, lender):
    """The take-back compares the reach a session was built with against the
    reach now of the row of the account it was built on, whatever the
    owner's id holds: the agent's own row and a person's own row, each
    changed while the machine was away. A change of another account, the
    agent's or the person's, leaves the session alone."""
    from core.credentials import mcp_gateway
    from storage.identity import credential_store, service_account_set
    _built_on(agent, (TOOL, lender, "second"))
    _recorded(agent, "second", None, owner=lender)
    try:
        assert _lost() == {}
        assert service_account_set.set_service_reach(
            TOOL, agent, owner_sub=lender, account_label="first", installation_id="",
            repositories=["acme/app"], read_only=False) == ""
        assert _lost() == {}
        _built_on(agent, (TOOL, lender, "first"))
        _recorded(agent, "first", None, owner=lender)
        assert _lost() == {SID: run_readopt.LOST_REACH}
        _recorded(agent, "first", {"repositories": ["acme/app"], "read_only": False}, owner=lender)
        assert _lost() == {}
        _built_on(agent)
        assert credential_store.set_account_agent_binding(lender, TOOL, agent, "first")
        assert credential_store.add_account_to_agent(lender, TOOL, agent, "second")
        _recorded(agent, "second", None, person=lender)
        assert _lost() == {}
        assert credential_store.set_account_agent_binding(lender, TOOL, agent, "first", read_only=True)
        assert credential_store.add_account_to_agent(lender, TOOL, agent, "second")
        assert _lost() == {}
        assert credential_store.add_account_to_agent(lender, TOOL, agent, "second", read_only=True)
        assert _lost() == {SID: run_readopt.LOST_REACH}
    finally:
        mcp_gateway.remove_descriptor(SID)


def test_a_reach_the_store_cannot_read_ends_nobodys_session(agent, monkeypatch):
    """The compare reads the row's reach from the store: when the store
    cannot be read, the session comes back, as the removal's check lets it."""
    from core.credentials import mcp_gateway
    from services.oauth import credential_resolver
    from storage.identity import service_account_set
    _built_on(agent, (TOOL, LENDER, "first"))
    _recorded(agent, "first", None)
    assert service_account_set.set_service_reach(
        TOOL, agent, owner_sub=LENDER, account_label="first", installation_id="",
        repositories=["acme/app"], read_only=False) == ""

    def _down(*_a, **_kw):
        raise psycopg.OperationalError("the store is down")
    try:
        assert _lost() == {SID: run_readopt.LOST_REACH}
        monkeypatch.setattr(credential_resolver, "binding_reach", _down)
        assert _lost() == {}
    finally:
        mcp_gateway.remove_descriptor(SID)


def test_a_session_built_on_no_account_of_the_agents_is_not_asked(agent, monkeypatch):
    from storage.identity import service_account_set

    def _never(*_a, **_kw):
        raise AssertionError("the set was read")
    monkeypatch.setattr(service_account_set, "list_service_agent_set", _never)
    _built_on(agent)
    assert _lost() == {}


def test_a_store_that_cannot_be_read_ends_nobodys_session(agent, monkeypatch):
    from storage.identity import service_account_set

    def _down(*_a, **_kw):
        raise psycopg.OperationalError("away")
    monkeypatch.setattr(service_account_set, "list_service_agent_set", _down)
    _built_on(agent, (TOOL, LENDER, "gone"))
    assert _lost() == {}
    # ... and withdraws nothing from work that runs on.
    from core.credentials import mcp_broker
    from services.agents import offboarding_sessions
    from services.remote import account_closing
    _built_on(agent, (TOOL, LENDER, "gone"), kind="task")
    mcp_broker.provision(SID, {TOOL: mcp_broker.SecretBundle(env={"K": "v"})})
    try:
        assert offboarding_sessions.accounts_left(session_state.get_session_security(SID)) == set()
        asyncio.run(account_closing.withdraw_left([SID]))
        assert mcp_broker.get(SID, TOOL) is not None
    finally:
        mcp_broker.purge_session(SID)


def test_a_context_of_another_machine_is_not_asked(agent):
    _built_on(agent, (TOOL, LENDER, "gone"))
    assert run_recovery.lost_standing("machine-2", {SID: {}}) == {}


def test_the_records_of_an_older_version_name_none():
    assert session_state._deserialize_security_ctx(
        {"role": "editor", "username": "", "agent": "a", "is_admin_agent": False}).agent_accounts == ()
    from services.agents import offboarding_sessions
    assert offboarding_sessions.account_left(SimpleNamespace(agent="a")) is False


# -- work that runs on, without the account that left -----------------------------------------

def _gateway(tmp_path, key: str, label: str):
    """A gateway credential of the tool ``key`` on the account ``label``, its
    token file written, its host allowed."""
    import json
    import uuid

    from core.credentials.mcp_gateway import GatewayCredential, TokenRef
    from storage.identity import bearer_allowlist
    (tmp_path / f"{label}.json").write_text(json.dumps({"access_token": f"at-{label}", "expires_at": "",
                                                        "extra": {}}))
    allow = f"tb-{key}-{uuid.uuid4().hex[:6]}"
    bearer_allowlist.add_allowed(allow, "mcp.example.com", "test")
    return GatewayCredential(upstream="https://mcp.example.com", path="/mcp", allowlist_key=allow,
                             token_ref=TokenRef(str(tmp_path), label, ""), manifest=key)


@pytest.fixture
def adopted(agent, tmp_path, monkeypatch):
    """A machine's frames recorded, the vendor host reachable, and the
    session's broker and descriptor gone at the end."""
    from core.credentials import mcp_broker, mcp_gateway
    from core.remote import mcp_gateway_push as push
    from tests.remote.test_mcp_gateway_push import _Cm
    monkeypatch.setattr(mcp_gateway, "_egress_refusal", lambda u: None)
    monkeypatch.setattr(mcp_gateway, "static_values_for", lambda *a, **kw: {})
    cm = _Cm()
    monkeypatch.setattr(push, "_manager", lambda: cm)
    yield SimpleNamespace(agent=agent, cm=cm, mail=_gateway(tmp_path, TOOL, "second"),
                          drive=_gateway(tmp_path, "drive-x", "drive"))
    mcp_broker.purge_session(SID)
    mcp_gateway.remove_descriptor(SID)
    push._registry.clear()
    mcp_gateway.forget_memos()


def test_a_tasks_session_on_an_account_that_left_comes_back_without_that_tool(adopted):
    """A task's session whose account left the agent while its machine was
    away is taken back, and its re-provision holds no bundle of that tool and
    sends the machine no frame with its value; its other tool comes back."""
    from core.credentials import mcp_broker, mcp_gateway
    from core.remote import mcp_gateway_push as push
    from storage.identity import credential_store
    _built_on(adopted.agent, (TOOL, LENDER, "second"), kind="task")
    mcp_gateway.write_descriptor(SID, {TOOL: adopted.mail, "drive-x": adopted.drive}, machine_id=MACHINE,
                                 token_hash="h" * 64, agent=adopted.agent, task_scope="agent",
                                 accounts={TOOL: f"{LENDER}|second"})
    assert credential_store.remove_service_agent_binding(TOOL, adopted.agent, account_label="second")
    assert _lost() == {}
    asyncio.run(push.reprovision_adopted(SID, MACHINE, cm=adopted.cm))
    assert mcp_broker.get(SID, TOOL) is None and mcp_broker.get(SID, "drive-x") is not None
    assert [m["mcp"] for _, m in adopted.cm.sent] == ["drive-x"]
    assert "at-second" not in repr(adopted.cm.sent)


def test_a_withdrawal_between_a_starts_reads_and_its_descriptor_keeps_the_tool_out_after_a_restart(
        adopted, monkeypatch):
    """A machine start reads the broker, then writes the descriptor on a
    thread: the account leaving between the two leaves the tool in the
    descriptor, and the session taken back after a restart still holds none
    of it."""
    from auth.session_token import create_session_token
    from core.credentials import mcp_broker, mcp_gateway
    from core.remote import mcp_gateway_push as push
    from core.remote.remote_session_start import RemoteSessionStartMixin
    from services.remote import account_closing
    from storage.identity import credential_store
    _built_on(adopted.agent, (TOOL, LENDER, "second"), kind="task")
    mcp_broker.provision(SID, {TOOL: mcp_broker.SecretBundle(gateway=adopted.mail, account=f"{LENDER}|second"),
                               "drive-x": mcp_broker.SecretBundle(gateway=adopted.drive)})
    real_write = mcp_gateway.write_descriptor

    def write_after_the_removal(*args, **kw):
        assert credential_store.remove_service_agent_binding(TOOL, adopted.agent, account_label="second")
        account_closing._withdraw([SID])
        return real_write(*args, **kw)
    monkeypatch.setattr(mcp_gateway, "write_descriptor", write_after_the_removal)
    config = SimpleNamespace(agent_name=adopted.agent, account_choices={},
                             security_context=SimpleNamespace(session_scope="agent", role="editor"))
    token = create_session_token(SID, adopted.agent, "")
    asyncio.run(RemoteSessionStartMixin._provision_gateway(SID, config, {"env": {"PROXY_API_KEY": token}},
                                                           MACHINE))
    assert TOOL in (mcp_gateway.read_descriptor(SID) or {}).get("credentials", {})
    # The restart: the broker's memory and the push record are gone.
    mcp_broker._store.pop(SID, None)
    mcp_broker._withdrawn.pop(SID, None)
    push._registry.clear()
    adopted.cm.sent.clear()
    asyncio.run(push.reprovision_adopted(SID, MACHINE, cm=adopted.cm))
    assert mcp_broker.get(SID, TOOL) is None and mcp_broker.get(SID, "drive-x") is not None
    assert TOOL not in {m["mcp"] for _, m in adopted.cm.sent}


_KINDS_ON_LEAVE = {
    # case: whether an account that leaves ends it
    "a dashboard chat's session": True,
    "a chat's session no chat row names yet": True,
    "a delegated worker between its rounds": True,
    "a person's chat after its call": True,
    "a task's session": False,
    "a call's session": False,
    "a meeting's session": False,
    "an app's session": False,
    "a delegated worker whose round runs": False,
}


@pytest.mark.parametrize("case", list(_KINDS_ON_LEAVE))
def test_the_removal_and_the_restart_end_the_same_sessions(agent, monkeypatch, case):
    """One picker (``account_closing.kept_on_leave``) says which session an
    account leaving ends: the removal closes what a restart does not take
    back, and takes back what the removal keeps."""
    import uuid

    from core.session import chat_rebuild, visibility
    from services.remote import account_closing
    from storage import database as task_store
    from storage.identity import credential_store
    asked: list[str] = []
    real = account_closing.kept_on_leave
    monkeypatch.setattr(account_closing, "kept_on_leave",
                        lambda *a, **kw: asked.append(a[0]) or real(*a, **kw))
    source, kind = {"a task's session": ("task", "task"), "a call's session": ("phone", "phone"),
                    "a person's chat after its call": ("phone", "dashboard"),
                    "a meeting's session": ("", "meeting"), "an app's session": ("", "app"),
                    "a chat's session no chat row names yet": ("", "dashboard")}.get(case, ("chat", "dashboard"))
    worker = "delegated worker" in case
    cid = ""
    if source:
        cid = str(uuid.uuid4())
        parent = ""
        if worker:
            parent = str(uuid.uuid4())
            task_store.create_chat(parent, visibility.shared_chat_owner(agent), agent, "default")
        task_store.create_chat(cid, visibility.shared_chat_owner(agent), agent, "default", source_type=source,
                               parent_chat_id=parent)
        task_store.update_chat(cid, session_id=SID)
    if case == "a call's session":
        from services.phone import call_chats
        monkeypatch.setitem(call_chats._held, cid, SID)
    runs = case == "a delegated worker whose round runs"
    monkeypatch.setattr(chat_rebuild, "turn_open_while_held", lambda chat: runs and chat["id"] == cid)
    _built_on(agent, (TOOL, LENDER, "second"), kind=kind)
    assert credential_store.remove_service_agent_binding(TOOL, agent, account_label="second")
    held: list[dict] = []
    closed = SID in asyncio.run(account_closing._sessions_to_close([SID], agent, held=held))
    lost = run_recovery.lost_standing(MACHINE, {SID: {}}, stops=False, starts=False,
                                      working={SID} if runs else ())
    assert closed is _KINDS_ON_LEAVE[case]
    assert (lost.get(SID) == run_recovery.LOST_ACCOUNT) is closed
    assert [c["id"] for c in held] == ([cid] if runs else [])
    assert asked == [SID, SID]


def test_a_locked_lender_takes_the_tool_out_of_running_work_and_ends_no_session(agent, monkeypatch):
    """A lender with no seat on a hosted install: the work built on what
    they lend loses that tool, while a dashboard chat's session is still
    taken back after a restart and a continued round rides its session (the
    whole-session answer reads the set's rows alone)."""
    import config
    from services.agents import offboarding_sessions
    from services.scheduler import lanes
    from storage.pg import get_conn
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    from datetime import datetime, timezone
    with get_conn() as conn:
        conn.execute("UPDATE users SET seat_locked_at = %s WHERE sub = %s",
                     (datetime.now(timezone.utc).isoformat(), LENDER))
        conn.commit()
    _built_on(agent, (TOOL, LENDER, "first"))
    ctx = session_state.get_session_security(SID)
    assert offboarding_sessions.accounts_left(ctx) == {TOOL}
    assert offboarding_sessions.account_left(ctx) is False
    assert _lost() == {}
    assert lanes._account_left(SID) is False


def test_the_tool_is_named_by_its_key_in_the_sessions_configuration(agent, monkeypatch):
    from services.agents import offboarding_sessions
    from services.mcp import mcp_registry
    from storage.identity import credential_store
    monkeypatch.setattr(mcp_registry, "get_manifest",
                        lambda name: SimpleNamespace(name=name, server_name="mailx") if name == TOOL else None)
    _built_on(agent, (TOOL, LENDER, "second"), kind="task")
    assert offboarding_sessions.accounts_left(session_state.get_session_security(SID)) == set()
    assert credential_store.remove_service_agent_binding(TOOL, agent, account_label="second")
    assert offboarding_sessions.accounts_left(session_state.get_session_security(SID)) == {"mailx"}


# -- what a start would judge ------------------------------------------------------------------

ANN, MIA, ED = "u-ann", "u-mia", "u-ed"
M_ANN, M_SRV, M_CMP = "m-ann", "m-srv", "m-cmp"
_KINDS = {M_ANN: placement.KIND_USER_REMOTE, M_SRV: placement.KIND_ADMIN_REMOTE,
          M_CMP: placement.KIND_COMPUTE}


@pytest.fixture
def world(temp_db):
    """Two agents (one with both scopes, one Shared-only), Ann an editor with
    her own computer, Mia a manager, Ed an editor, an admin's machine that is
    the first agent's default and a compute machine."""
    from storage import database as task_store, remote_store
    from storage.agents import agent_store
    both = make_test_agent("tb-both", collaborative=True, default_scope="user")
    shared = make_test_agent("tb-shared", collaborative=False, default_scope="agent")
    for sub, role in ((ANN, "editor"), (MIA, "manager"), (ED, "editor")):
        task_store.upsert_user(sub, f"{sub}@x.test", sub, "member")
        for slug in (both, shared):
            task_store.add_user_agent(sub, slug, role, "test")
    remote_store.create_remote_machine(machine_id=M_ANN, name="Ann laptop", registered_by=ANN,
                                       pairing_scope=placement.PAIRING_USER)
    remote_store.create_remote_machine(machine_id=M_SRV, name="Server", registered_by=MIA,
                                       pairing_scope=placement.PAIRING_ADMIN)
    remote_store.create_remote_machine(machine_id=M_CMP, name="Compute", registered_by=None,
                                       pairing_scope=placement.PAIRING_COMPUTE)
    agent_store.update_agent(both, execution_target=M_SRV)
    made: list[str] = []
    yield SimpleNamespace(both=both, shared=shared, made=made)
    for sid in made:
        session_state.cleanup_session_permission_state(sid)
        session_state._sessions.pop(sid, None)


def _name(sub: str) -> str:
    from storage import database as task_store
    return task_store.get_username_by_sub(sub) or ""


def _chat(world, agent: str, owner: str, pin: str, *, origin: str = "dashboard",
          chat_id: str = "") -> tuple[str, str]:
    import uuid

    from storage import database as task_store
    cid, sid = chat_id or str(uuid.uuid4()), "tb-" + uuid.uuid4().hex
    task_store.create_chat(cid, owner, agent, "default", origin=origin)
    task_store.update_chat(cid, execution_target=pin, session_id=sid)
    world.made.append(sid)
    return cid, sid


def _round(cid: str, agent: str, scope: str, *, by: str | None, sid: str = "", run_id: str = "") -> str:
    import uuid

    from storage import database as task_store
    from tests.tasks._run_rows import set_status
    run_id = run_id or str(uuid.uuid4())
    task_store.create_run(run_id, f"task-{run_id}", agent, "delegate", None, "do it", task_type="delegate",
                          scope=scope, created_by=by)
    set_status(run_id, "running", chat_id=cid, session_id=sid or None,
               started_at="2026-11-27T05:00:00+00:00")
    return run_id


def _context(sid: str, agent: str, machine: str, *, person: str = "", role: str = "editor",
             scope: str = "user", kind: str = "dashboard") -> None:
    from auth.path_policy import SecurityContext
    session_state.set_session_security(sid, SecurityContext(
        role=role, username=_name(person) if person else "", agent=agent, is_admin_agent=False,
        session_scope=scope,
        placement=placement.PlacementCapabilities(kind=_KINDS[machine], machine_id=machine)))
    session_state._record_session_use(sid, client_type=kind, agent=agent)


def _case(world, case: str) -> tuple[str, str]:
    """``(machine, session)`` for each case, its rows written."""
    from core.session import visibility
    both, shared = world.both, world.shared
    if case in ("a personal chat on its owner's computer", "personal machines switched off"):
        _cid, sid = _chat(world, both, ANN, M_ANN)
        _context(sid, both, M_ANN, person=ANN)
        return M_ANN, sid
    if case == "a Shared-only chat on an admin's machine":
        _cid, sid = _chat(world, shared, visibility.shared_chat_owner(shared), M_SRV)
        _context(sid, shared, M_SRV, person=MIA, role="manager", scope="agent")
        return M_SRV, sid
    if case == "an agent-scope lane on an admin's machine":
        cid, sid = _chat(world, both, visibility.shared_chat_owner(both), M_SRV, origin="delegated")
        _round(cid, both, "agent", by=None, sid=sid)
        _context(sid, both, M_SRV, role="manager", scope="agent", kind="task")
        return M_SRV, sid
    if case == "a user-scope lane on the delegator's own computer":
        cid, sid = _chat(world, both, ANN, M_ANN, origin="delegated")
        _round(cid, both, "user", by=ANN, sid=sid)
        _context(sid, both, M_ANN, person=ANN, kind="task")
        return M_ANN, sid
    if case in ("a compute session", "a compute session at the agent's scope"):
        _cid, sid = _chat(world, both, ANN, "local")
        _context(sid, both, M_CMP, person=ANN, scope="agent" if "scope" in case else "user")
        return M_CMP, sid
    if case == "a task chat":
        import uuid
        run_id = str(uuid.uuid4())
        cid, sid = _chat(world, both, f"task::{run_id}", M_SRV, chat_id=f"task-{run_id}")
        _round(cid, both, "agent", by=MIA, sid=sid, run_id=run_id)
        _context(sid, both, M_SRV, role="manager", scope="agent", kind="task")
        return M_SRV, sid
    if case in ("a person's own session in a chat the agent works in as itself",
                "the agent's own session in that chat",
                "a context at a person's scope for a chat that now runs as the agent"):
        cid, sid = _chat(world, both, visibility.shared_chat_owner(both), M_SRV, origin="delegated")
        _round(cid, both, "agent", by=None, sid="" if "person" in case else sid)
        if case == "the agent's own session in that chat":
            _context(sid, both, M_SRV, role="manager", scope="agent", kind="task")
        else:
            _context(sid, both, M_SRV, person=MIA, role="manager",
                     scope="user" if "now runs" in case else "agent")
        return M_SRV, sid
    if case in ("an editor on the agent's own machine that admits every role",
                "a person who may no longer run on that admin's machine"):
        from storage import remote_store
        remote_store.set_all_roles_run_here(M_SRV, "no longer" not in case)
        _cid, sid = _chat(world, both, ED, M_SRV)
        _context(sid, both, M_SRV, person=ED)
        return M_SRV, sid
    if case == "a lane the agent started on a person's computer":
        cid, sid = _chat(world, both, visibility.shared_chat_owner(both), M_ANN, origin="delegated")
        _round(cid, both, "agent", by=None)
        _context(sid, both, M_ANN, person=ANN, scope="agent")
        return M_ANN, sid
    if case == "a chat that moved to another machine":
        _cid, sid = _chat(world, both, MIA, M_SRV)
        _context(sid, both, M_ANN, person=ANN)
        return M_ANN, sid
    if case == "a context built for another agent":
        _cid, sid = _chat(world, both, ANN, M_ANN)
        _context(sid, shared, M_ANN, person=ANN)
        return M_ANN, sid
    raise AssertionError(case)


_KEPT = [
    "a personal chat on its owner's computer",
    "a Shared-only chat on an admin's machine",
    "an agent-scope lane on an admin's machine",
    "a user-scope lane on the delegator's own computer",
    "a compute session",
    "a task chat",
    "a person's own session in a chat the agent works in as itself",
    "the agent's own session in that chat",
    "an editor on the agent's own machine that admits every role",
]


@pytest.mark.parametrize("case", _KEPT)
def test_a_session_a_start_would_build_there_comes_back(world, case):
    from storage import database as task_store
    machine, sid = _case(world, case)
    assert run_recovery.lost_standing(machine, {sid: {}}) == {}
    # The person the build is for is the context's own.
    ctx = session_state.get_session_security(sid)
    kind = session_state.get_session_client_type(sid)
    build = run_readopt._build_of(task_store.get_chat_by_session(sid), sid, ctx, kind)
    assert build is not None and (build.person, build.scope) == (ctx.username, ctx.session_scope)


@pytest.mark.parametrize(("case", "why"), [
    ("personal machines switched off", run_readopt.LOST_PLACE),
    ("a person who may no longer run on that admin's machine", run_readopt.LOST_PLACE),
    ("a lane the agent started on a person's computer", run_readopt.LOST_PLACE),
    ("a context at a person's scope for a chat that now runs as the agent", run_readopt.LOST_FOLDER),
    ("a chat that moved to another machine", run_readopt.LOST_ELSEWHERE),
    ("a context built for another agent", run_readopt.LOST_FOLDER),
])
def test_a_session_a_start_would_refuse_does_not_come_back(world, case, why):
    from storage import database as task_store
    machine, sid = _case(world, case)
    if case == "personal machines switched off":
        task_store.set_platform_setting("allow_user_paired_machines", "0")
    assert run_recovery.lost_standing(machine, {sid: {}}) == {sid: why}


def test_a_store_that_cannot_be_read_refuses_no_start(world, monkeypatch):
    from core.session import visibility
    machine, sid = _case(world, "a personal chat on its owner's computer")

    def _down(*_a, **_kw):
        raise psycopg.OperationalError("away")
    monkeypatch.setattr(visibility, "resolve_visibility", _down)
    assert run_recovery.lost_standing(machine, {sid: {}}) == {}


@pytest.mark.asyncio
async def test_every_report_declines_what_a_start_would_refuse(world, monkeypatch):
    """Not only after a restart: an idle session a report names again is
    closed on its machine, with its context, when its person may no longer
    run there."""
    import core.session.session_manager as sm
    from tests.remote.test_run_recovery import _FakeLayer
    machine, sid = _case(world, "a person who may no longer run on that admin's machine")
    layer = _FakeLayer()
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    await run_readopt.on_sessions_alive(machine, [{"session_id": sid, "turn_active": False,
                                                   "execution_path": "claude-code-cli"}])
    assert layer.unadopted_closed == [sid] and layer.idle_adopted == []
    assert session_state.get_session_security(sid) is None


# -- the terminal claim ----------------------------------------------------------------------

@pytest.mark.parametrize(("case", "claimed"), [
    ("a person's terminal on a compute machine", True),
    ("a manager's on an admin's machine", True),
    ("an owner's on their own computer", True),
    ("a chat with no pin whose session runs on its agent's default machine", True),
    ("an editor's on an admin's machine a start would refuse them", False),
])
def test_a_terminal_is_claimed_as_a_start_would_place_it(world, case, claimed):
    """The claim keeps its compute branch and its owner's rule, and each
    branch then asks what a start would judge."""
    from services.remote import machine_sessions
    both = world.both
    machine, person, pin, role = {
        "a person's terminal on a compute machine": (M_CMP, ANN, "local", "editor"),
        "a manager's on an admin's machine": (M_SRV, MIA, M_SRV, "manager"),
        "an owner's on their own computer": (M_ANN, ANN, M_ANN, "editor"),
        "a chat with no pin whose session runs on its agent's default machine": (M_SRV, ED, "", "editor"),
        "an editor's on an admin's machine a start would refuse them": (M_SRV, ED, M_SRV, "editor"),
    }[case]
    _cid, sid = _chat(world, both, person, pin)
    _context(sid, both, machine, person=person, role=role)
    assert (machine_sessions._claim_facts(machine, sid) is not None) is claimed


@pytest.mark.parametrize(("case", "why"), [
    ("a compute session at the agent's scope", run_readopt.LOST_FOLDER),
    ("a lane the agent started on a person's computer", run_readopt.LOST_PLACE),
])
def test_a_terminal_a_start_would_refuse_is_not_claimed_by_compute_or_its_owner(world, case, why):
    """A compute machine's rule and an owner's rule hold, and a start of the
    chat would still refuse: the terminal is not taken back."""
    from services.remote import machine_sessions
    from storage import database as task_store, remote_store
    machine, sid = _case(world, case)
    chat = task_store.get_chat_by_session(sid)
    assert run_readopt.start_refusal(machine, sid, session_state.get_session_security(sid), chat,
                                     remote_store.get_remote_machine(machine)) == why
    assert machine_sessions._claim_facts(machine, sid) is None


def _switch_waits(sid: str) -> str:
    """A team switch's close waits for ``sid``: the row the switch writes."""
    from services.remote import setup_reload
    from storage import database as task_store
    from storage.chat import pending_rebuilds
    cid = task_store.get_chat_by_session(sid)["id"]
    pending_rebuilds.save(cid, pending_rebuilds.SETUP, person="", wait_s=600,
                          target=setup_reload._Life(sid, 0).target())
    return cid


def test_a_terminal_a_team_switchs_close_waits_for_is_taken_back(world, monkeypatch):
    """After a restart, or its computer's sign-in after its grace, the
    terminal the close waits for is taken back as a terminal: the close
    follows its turn and the text typed in it (``pool_moves.terminal_hold``)."""
    from core.session import interactive_session
    from services.remote import chat_reload, machine_sessions
    machine, sid = _case(world, "a personal chat on its owner's computer")
    cid = _switch_waits(sid)
    assert run_recovery.lost_standing(machine, {sid: {}}, starts=False) == {sid: run_readopt.LOST_SETUP}
    adopted: list = []
    monkeypatch.setattr(interactive_session, "adopt_remote", lambda **kw: adopted.append(kw))
    monkeypatch.setattr(chat_reload, "_watch_terminal", lambda chat_id: None)
    assert asyncio.run(machine_sessions.claim_terminals(machine, frozenset({sid}))) == {sid}
    assert [(kw["session_id"], kw["chat_id"]) for kw in adopted] == [(sid, cid)]


@pytest.mark.asyncio
async def test_an_answer_that_ended_while_the_platform_was_down_lands_before_the_switchs_close(
        world, monkeypatch):
    """A cut turn its machine kept, reported with no running turn, in a chat
    a team switch's close waits for: the session is taken back as a busy
    one, its answer replayed, and the close registered after it."""
    import core.session.session_manager as sm
    from services.remote import setup_reload
    from tests.remote.test_run_recovery import _FakeLayer
    machine, sid = _case(world, "a personal chat on its owner's computer")
    cid = _switch_waits(sid)
    layer, done = _FakeLayer(), []
    monkeypatch.setattr(sm, "_get_remote_layer", lambda: layer)
    monkeypatch.setitem(run_readopt.cut_turns._parked, sid, {"record_id": -1})

    async def recover(machine_id, session_id, info, **kw):
        done.append(("replayed", session_id, kw["chat_id"]))

    async def taken_back(chat_id, session_id):
        done.append(("the close after it", session_id, chat_id))
    monkeypatch.setattr(run_readopt, "_recover_session", recover)
    monkeypatch.setattr(setup_reload, "taken_back", taken_back)
    await run_readopt.on_sessions_alive(machine, [{"session_id": sid, "turn_active": False,
                                                   "execution_path": "claude-code-cli"}])
    await asyncio.sleep(0)
    assert layer.unadopted_closed == [] and layer.idle_adopted == []
    assert sorted(done) == [("replayed", sid, cid), ("the close after it", sid, cid)]
    assert session_state.get_session_security(sid) is not None


def test_a_live_runs_session_with_no_kept_kind_comes_back_as_the_runs(world):
    """A worker chat's session that its live run holds, whose kind the index
    never kept, is recorded as the run's: a later record of it reads one."""
    from tests.tasks._run_rows import set_status
    cid, sid = _chat(world, world.both, ANN, M_ANN, origin="delegated")
    run_id = _round(cid, world.both, "user", by=ANN, sid=sid)
    assert session_state.get_session_client_type(sid) == ""
    chat, runs = run_readopt._chat_of(sid)
    assert runs is True and run_readopt._client_type_of(chat, session_id=sid, live_run=runs) == "task"
    set_status(run_id, "completed")
    chat, runs = run_readopt._chat_of(sid)
    assert runs is False and run_readopt._client_type_of(chat, session_id=sid, live_run=runs) == "dashboard"


# -- a reloaded context no report names --------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_a_reloaded_context_its_machine_does_not_report_goes_at_its_complete_report(
        temp_db, monkeypatch, complete):
    """Kept across the restart, placed on the machine, named in none of its
    lists: nothing could take it back, so it does not wait for the index's
    prune. The reported one stays, and another machine's waits for its own."""
    import time

    from auth.path_policy import SecurityContext
    from core.remote import satellite_link
    from services.scheduler import continue_pass
    monkeypatch.setattr(continue_pass, "kick", lambda: None)
    sids = {"gone": "tb-gone", "reported": "tb-reported", "terminal": "tb-terminal", "other": "tb-other"}
    for name, sid in sids.items():
        session_state._session_security[sid] = SecurityContext(
            role="editor", username="", agent="a", is_admin_agent=False,
            placement=placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE,
                                                      machine_id="m-other" if name == "other" else MACHINE))
        session_state._reloaded_state[sid] = ("ask", 0)
    try:
        await run_recovery.on_alive_report(satellite_link.AliveReport(
            machine_id=MACHINE, headless=frozenset({sids["reported"]}),
            terminals=frozenset({sids["terminal"]}), complete=complete, sessions=(),
            other_sessions=(), signed_in_at=time.monotonic(), report_id="r"))
        kept = {name for name, sid in sids.items() if session_state.get_session_security(sid) is not None}
        assert kept == ({"reported", "terminal", "other"} if complete else set(sids))
    finally:
        for sid in sids.values():
            session_state.cleanup_session_permission_state(sid)
            session_state._reloaded_state.pop(sid, None)

"""Connecting an agent to another by hand: the manager role on the source and
the editor tier on the target, judged with the write. A connection that is
there stays, whoever saves the list.

Run: cd proxy && venv/bin/python -m pytest tests/agents/test_delegation_connections.py -v
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException

from api.agents import discovery
from auth.providers import UserContext
from storage.agents import agent_store
from storage.pg import get_conn

SRC, TGT, FAR, KEPT = "conn-src", "conn-tgt", "conn-far", "conn-kept"
AGENTS = {SRC: "Source", TGT: "Target Agent", FAR: "Far Agent", KEPT: "Kept Agent"}


@pytest.fixture(autouse=True)
def world(temp_db):
    for slug, name in AGENTS.items():
        agent_store.create_agent(slug, name, created_by="user-admin")
    # A connection as 2.0.0 stored it.
    with get_conn() as conn:
        conn.execute("INSERT INTO agent_delegation_targets (agent_name, target_agent, source, observe) "
                     "VALUES (%s, %s, 'manual', FALSE)", (SRC, KEPT))
        conn.commit()


def _manager(**rows) -> UserContext:
    roles = {SRC: "manager", **{k.replace("_", "-"): v for k, v in rows.items()}}
    return UserContext(sub="user-manager", email="m@t.com", name="M", role="member",
                       agents=list(roles), agent_roles=roles)


def _admin() -> UserContext:
    return UserContext(sub="user-admin", email="a@t.com", name="A", role="admin")


def _save(u: UserContext, *targets: str) -> dict:
    return asyncio.run(discovery.set_delegation_targets(
        SRC, discovery.DelegationTargetsRequest(targets=list(targets)), user=u))


def _refused(u: UserContext, *targets: str) -> str:
    with pytest.raises(HTTPException) as e:
        _save(u, *targets)
    assert e.value.status_code == 403
    return e.value.detail


def _offered(u: UserContext) -> set[str]:
    view = asyncio.run(discovery.get_delegation_targets(SRC, user=u))
    return {a["name"] for a in view["available"]}


@pytest.mark.parametrize("role,may", [("viewer", False), ("contributor", False), ("editor", True), ("manager", True)])
def test_a_new_connection_needs_the_editor_role_on_its_target(role, may):
    u = _manager(conn_tgt=role)
    assert (TGT in _offered(u)) is may
    if may:
        assert _save(u, KEPT, TGT)["status"] == "saved"
        assert agent_store.get_delegation_targets(SRC) == [KEPT, TGT]
    else:
        _refused(u, KEPT, TGT)
        assert agent_store.get_delegation_targets(SRC) == [KEPT]


def test_the_refusal_names_what_to_ask_for():
    assert _refused(_manager(conn_tgt="viewer"), TGT) == (
        "To let Source delegate to Target Agent you need the editor role or above on Target Agent. "
        "Ask an admin for that role.")


def test_a_target_the_person_cannot_open_reads_as_one_that_is_not_there():
    said = _refused(_manager(), FAR)
    assert FAR in said and AGENTS[FAR] not in said
    assert _refused(_manager(), "conn-none") == said.replace(FAR, "conn-none")


def test_an_agent_that_is_gone_is_connected_by_no_role_left_on_it():
    """A row a request read before the agent's deletion grants nothing."""
    _refused(_manager(conn_none="manager"), "conn-none")
    assert agent_store.get_delegation_targets(SRC) == [KEPT]


def test_an_admin_connects_any_agent_and_reads_a_wrong_name_as_such():
    assert _save(_admin(), KEPT, FAR)["targets"] == [KEPT, FAR]
    assert {TGT, FAR, KEPT} <= _offered(_admin())
    with pytest.raises(HTTPException) as e:
        _save(_admin(), "conn-none")
    assert e.value.status_code == 400 and "not found" in e.value.detail


def test_an_agent_is_never_its_own_target():
    with pytest.raises(HTTPException) as e:
        _save(_manager(), SRC)
    assert e.value.status_code == 400


def test_an_old_connection_stays_for_a_manager_with_no_role_on_its_target():
    """Whatever else they save, and with the row as it was stored."""
    u = _manager(conn_tgt="editor")
    assert KEPT not in u.agents
    _save(u, KEPT, TGT)
    assert agent_store.get_delegation_targets(SRC) == [KEPT, TGT]
    _save(u, KEPT)
    assert agent_store.get_delegation_targets(SRC) == [KEPT]
    with get_conn() as conn:
        row = conn.execute("SELECT source, observe FROM agent_delegation_targets WHERE agent_name=%s "
                           "AND target_agent=%s", (SRC, KEPT)).fetchone()
    assert dict(row) == {"source": "manual", "observe": False}


def test_an_old_connection_that_is_removed_needs_the_role_to_come_back():
    u = _manager(conn_kept="viewer")
    assert KEPT in _offered(u)
    _save(u)
    assert agent_store.get_delegation_targets(SRC) == []
    assert KEPT not in _offered(u)
    _refused(u, KEPT)


def test_a_refused_save_changes_nothing():
    u = _manager(conn_tgt="editor")
    _refused(u, TGT, FAR)          # KEPT is not wanted either: it stays, the save is refused whole
    assert agent_store.get_delegation_targets(SRC) == [KEPT]


def test_what_another_save_removed_meanwhile_is_not_made_again(monkeypatch):
    """The set is judged and written in one step, and only what the person
    may make is inserted: a removal that lands while their save runs holds."""
    real = agent_store.get_conn
    landed: list = []

    class _Conn:
        """The save's connection, with an admin's removal between its read
        and its write."""

        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if sql.lstrip().startswith("DELETE") and not landed:
                landed.append(1)
                with real() as other:
                    other.execute("DELETE FROM agent_delegation_targets WHERE agent_name=%s AND target_agent=%s",
                                  (SRC, KEPT))
                    other.commit()
            return self._conn.execute(sql, *args)

        def commit(self):
            self._conn.commit()

    import contextlib

    @contextlib.contextmanager
    def _between():
        with real() as conn:
            yield _Conn(conn)
    monkeypatch.setattr(agent_store, "get_conn", _between)
    u = _manager(conn_tgt="editor")
    refused = agent_store.set_delegation_targets(SRC, [KEPT, TGT], may_add=u.can_edit_agent)
    monkeypatch.undo()
    assert landed and refused == ""
    assert agent_store.get_delegation_targets(SRC) == [TGT]


@pytest.mark.parametrize("gone", [TGT, SRC])
def test_an_agent_deleted_while_the_save_runs_is_connected_to_nothing(gone):
    """Neither as a target nor as a source: the next agent of that name
    starts with no connection."""
    def _allowed_then_deleted(target: str) -> bool:
        agent_store.delete_agent(gone)
        return True
    assert agent_store.set_delegation_targets(SRC, [KEPT, TGT, FAR], may_add=_allowed_then_deleted) == ""
    agent_store.create_agent(gone, AGENTS[gone], created_by="user-admin")
    if gone == SRC:
        assert agent_store.get_delegation_targets(SRC) == []
    else:
        assert agent_store.get_delegation_targets(SRC) == [FAR, KEPT]


def test_a_card_connects_agents_that_are_there():
    assert agent_store.add_manual_delegation_target(SRC, TGT) is True
    assert agent_store.add_manual_delegation_target(SRC, TGT) is False
    for source, target in ((SRC, "conn-none"), ("conn-none", TGT)):
        assert agent_store.add_manual_delegation_target(source, target) is False
    assert agent_store.get_delegation_targets(SRC) == [KEPT, TGT]
    assert agent_store.get_delegation_targets("conn-none") == []


def test_a_departments_connection_is_no_new_one_and_stays_the_departments():
    with get_conn() as conn:
        conn.execute("INSERT INTO agent_delegation_targets (agent_name, target_agent, source) "
                     "VALUES (%s, %s, 'department')", (SRC, FAR))
        conn.commit()
    u = _manager()
    assert agent_store.set_delegation_targets(SRC, [KEPT, FAR], may_add=u.can_edit_agent) == ""
    detailed = {d["target"]: d["source"] for d in agent_store.get_delegation_targets_detailed(SRC)}
    assert detailed == {KEPT: "manual", FAR: "department"}
    # Offered to the person who can open it, as the locked row it is.
    assert FAR not in _offered(u)
    assert FAR in _offered(_manager(conn_far="viewer"))


def test_a_save_that_judges_nothing_replaces_the_whole_set():
    """The store's other callers (the install's own edges, the suites)."""
    assert agent_store.set_delegation_targets(SRC, [TGT, TGT, FAR]) == ""
    assert agent_store.get_delegation_targets(SRC) == [FAR, TGT]
    assert agent_store.set_delegation_targets(SRC, []) == ""
    assert agent_store.get_delegation_targets(SRC) == []


def test_the_connection_is_a_persons_to_make_and_needs_the_source():
    session = UserContext(sub="user-manager", email="m@t.com", name="M", role="member",
                          agents=[SRC, TGT], agent_roles={SRC: "manager", TGT: "manager"},
                          is_api_key=True, session_id="s-1", agent=SRC)
    editor = UserContext(sub="user-manager", email="m@t.com", name="M", role="member",
                         agents=[SRC, TGT], agent_roles={SRC: "editor", TGT: "manager"})
    for u in (session, editor):
        _refused(u, KEPT, TGT)
    assert agent_store.get_delegation_targets(SRC) == [KEPT]

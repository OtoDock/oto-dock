"""Whose role a wake carries (``delivery_identity.wake_role``): one answer
for a result delivered at once (``resolve_delivery_person``), the same
result replayed from the store (``delivery._sweep_identity``) and a start
after its slot's wait (``wake_session._role_after_wait``)."""

import asyncio
import uuid

import pytest

from core.session import chat_rebuild
from core.session.visibility import shared_chat_owner, task_chat_owner
from services.scheduler import delivery, delivery_identity, wake_session
from services.scheduler.scheduler import TaskDefinition
from storage import database as task_store
from storage.agents import agent_store
from storage.identity import db_users
from tests.tasks._run_rows import owed_deliver

AGENT = "wr-agent"
SHARED = "wr-shared"
BEN = "user-ben"


@pytest.fixture
def world(temp_db):
    agent_store.create_agent(AGENT, "Wake Role", collaborative=True, default_scope="user")
    agent_store.create_agent(SHARED, "Shared Only", collaborative=False, default_scope="agent")
    task_store.upsert_user(BEN, "ben@x.test", "Ben", "member")


def _grant(sub: str, role: str, agent: str = AGENT) -> None:
    if not db_users.add_user_agent(sub, agent, role, "user-admin"):
        db_users.set_user_agent_role(sub, agent, role)


def _revoke(sub: str, agent: str = AGENT) -> None:
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("DELETE FROM user_agents WHERE sub=%s AND agent=%s", (sub, agent))
        conn.commit()


def _chat(owner: str, agent: str = AGENT) -> str:
    chat_id = f"c-{uuid.uuid4().hex[:8]}"
    task_store.create_chat(chat_id, owner, agent)
    return chat_id


def _live(chat_id: str, created_by: str, *, scope: str = "agent", cap: str = "",
          run_id: str = "run-wr", agent: str = AGENT) -> delivery_identity.DeliveryPerson:
    return asyncio.run(delivery_identity.resolve_delivery_person(
        chat_id, "", created_by, scope, agent, cap=cap, run_id=run_id))


def _record(live: delivery_identity.DeliveryPerson, created_by: str, *, cap: str = "",
            run_id: str = "run-wr", agent: str = AGENT) -> dict:
    """The record the delivery stores for ``live`` (``delivery._do_deliver``)."""
    by = "" if live.person else chat_rebuild.wake_creator(created_by, agent)
    return {"prompt": "the result", "person": live.person, "role": live.role, "by": by,
            "cap": cap, "run_id": run_id}


def _stored(chat_id: str, record: dict) -> tuple[str, str, bool]:
    wake = delivery._sweep_identity(task_store.get_chat(chat_id), record)
    return wake.person, wake.role, wake.refused


def _both(chat_id: str, created_by: str, **kw) -> tuple[tuple, tuple]:
    live = _live(chat_id, created_by, **kw)
    return (live.person, live.role, live.refused), _stored(chat_id, _record(live, created_by, **{
        k: v for k, v in kw.items() if k in ("cap", "run_id", "agent")}))


class TestAPersonsWake:
    def test_a_personal_chat_runs_as_its_owner_at_their_role_now(self, world):
        _grant("user-viewer", "editor")
        chat_id = _chat("user-viewer")
        live = _live(chat_id, "user-viewer", scope="user")
        assert (live.person, live.role, live.refused) == ("user-viewer", "editor", False)
        record = _record(live, "user-viewer")
        _grant("user-viewer", "manager")
        assert _stored(chat_id, record) == ("user-viewer", "manager", False)
        _grant("user-viewer", "contributor")
        assert _stored(chat_id, record) == ("user-viewer", "contributor", False)
        _revoke("user-viewer")
        assert _stored(chat_id, record) == ("user-viewer", "", True)
        assert _live(chat_id, "user-viewer", scope="user").refused

    def test_never_above_the_cap_of_the_work(self, world):
        _grant("user-viewer", "manager")
        chat_id = _chat("user-viewer")
        live, stored = _both(chat_id, "user-viewer", scope="user", cap="editor")
        assert live == stored == ("user-viewer", "editor", False)

    def test_a_user_scope_worker_into_a_task_chat_runs_as_its_creator(self, world):
        _grant("user-viewer", "editor")
        chat_id = _chat(task_chat_owner(AGENT))
        live, stored = _both(chat_id, "user-viewer", scope="user")
        assert live == stored == ("user-viewer", "editor", False)

    def test_a_shared_only_chat_runs_as_its_delegating_person_from_the_editor_tier(self, world):
        _grant("user-viewer", "editor", SHARED)
        chat_id = _chat(shared_chat_owner(SHARED), SHARED)
        live, stored = _both(chat_id, "user-viewer", agent=SHARED)
        assert live == stored == ("user-viewer", "editor", False)
        _grant("user-viewer", "contributor", SHARED)
        live, stored = _both(chat_id, "user-viewer", agent=SHARED)
        assert live == stored == ("user-viewer", "", True)


class TestAWakeOfNobody:
    def test_it_runs_at_its_makers_role_now_live_and_stored_alike(self, world):
        """A result of work Ben set up as a manager, after Ben is lowered to
        editor: delivered at once or from the store, it runs at editor."""
        _grant(BEN, "manager")
        chat_id = _chat(task_chat_owner(AGENT))
        live = _live(chat_id, BEN)
        assert (live.person, live.role) == ("", "manager")
        record = _record(live, BEN)
        _grant(BEN, "editor")
        assert _stored(chat_id, record) == ("", "editor", False)
        live, stored = _both(chat_id, BEN)
        assert live == stored == ("", "editor", False)

    def test_a_platform_admin_maker_is_admin_on_every_agent(self, world):
        chat_id = _chat(task_chat_owner(AGENT))
        live, stored = _both(chat_id, "user-admin")
        assert live == stored == ("", "admin", False)

    def test_a_makers_role_never_passes_the_cap(self, world):
        chat_id = _chat(task_chat_owner(AGENT))
        live, stored = _both(chat_id, "user-admin", cap="editor")
        assert live == stored == ("", "editor", False)

    def test_with_no_maker_it_runs_at_the_role_its_run_started_at(self, world):
        """The agent's own work: the role its run starts at, whatever role a
        record of it stored, at most at the work's cap."""
        chat_id = _chat(task_chat_owner(AGENT))
        live, stored = _both(chat_id, AGENT)
        assert live == stored == ("", "manager", False)
        record = {**_record(_live(chat_id, AGENT), AGENT), "role": "viewer"}
        assert _stored(chat_id, record) == ("", "manager", False)
        live, stored = _both(chat_id, AGENT, cap="editor")
        assert live == stored == ("", "editor", False)

    def test_with_no_maker_on_an_admin_only_agent_it_runs_as_its_runs_do(self, world):
        agent_store.create_agent("wr-admin-only", "Admins", admin_only=True)
        chat_id = _chat(task_chat_owner("wr-admin-only"), "wr-admin-only")
        live, stored = _both(chat_id, "wr-admin-only", agent="wr-admin-only")
        assert live == stored == ("", "admin", False)

    def test_a_record_of_no_run_keeps_the_role_it_stored(self, world):
        task_chat = task_store.get_chat(_chat(task_chat_owner(AGENT)))
        shared = task_store.get_chat(_chat(shared_chat_owner(SHARED), SHARED))
        role = delivery_identity.wake_role
        assert role({"role": "editor"}, task_chat).role == "editor"
        assert role({"role": "editor", "cap": "contributor"}, task_chat).role == "contributor"
        assert role({}, task_chat).role == "manager"
        assert role({}, shared).role == "viewer"
        # A maker on record is read now, run or no run.
        _grant(BEN, "editor")
        assert role({"role": "manager", "by": BEN}, task_chat).role == "editor"


def test_a_start_after_its_slots_wait_reads_the_same_role(world, monkeypatch):
    from services.remote import remote_status
    monkeypatch.setattr(remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))
    _grant("user-viewer", "editor")

    def after(**kw):
        return asyncio.run(wake_session._role_after_wait(AGENT, "user-viewer", "editor", "local",
                                                         "s-wr", **kw))
    assert after() == "editor"
    assert after(cap="contributor") == "contributor"
    _grant("user-viewer", "manager")
    assert after() == "manager"
    _grant("user-viewer", "contributor")
    assert after(agent_state=True) is None
    _revoke("user-viewer")
    assert after() is None


def test_a_lanes_delegator_below_the_editor_role_on_their_computer_gets_the_result_as_a_card(
        world, monkeypatch):
    """Its round could not start there: the result is kept on the chat, its
    send stores no wake of it, and no ladder is asked."""
    from storage import remote_store
    from storage.pg import get_conn
    agent_store.create_agent("wr-lane", "Lane", collaborative=True, default_scope="agent")
    task_store.upsert_user("user-ana", "ana@x.test", "Ana", "member")
    _grant("user-ana", "contributor", "wr-lane")
    run_id = f"run-{uuid.uuid4().hex[:8]}"
    task_store.create_chat("c-wr-lane", "user-ana", "wr-lane", origin="delegated")
    task_store.create_run(run_id, f"task-{run_id}", "wr-lane", "delegate", None, "do it",
                          task_type="delegate", scope="agent", created_by="user-ana")
    task_store.update_run(run_id, started_at="2026-11-26T05:00:00+00:00", chat_id="c-wr-lane")
    with get_conn() as conn:
        conn.execute("UPDATE task_runs SET spender_sub = '' WHERE id = %s", (run_id,))
        conn.commit()
    task_store.update_chat("c-wr-lane", execution_target="m-ana")
    monkeypatch.setattr(remote_store, "get_remote_machine",
                        lambda mid: {"id": mid, "pairing_scope": "user", "registered_by": "user-ana"})
    asked: list = []

    async def _ladder(chat_id, text, **kw):
        asked.append(chat_id)
        raise AssertionError("no ladder is asked")
    monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _ladder)
    task = TaskDefinition(id="task-wr-sub", name="sub", agent="wr-lane", prompt="p",
                          scope="agent", created_by="user-ana")
    sent = asyncio.run(owed_deliver("", "wr-lane", "RESULT", task, chat_id="c-wr-lane", output_text="OUT"))
    events = [m for m in task_store.get_chat_messages("c-wr-lane")
              if m.get("event_type") == "delegate_result"]
    assert len(events) == 1 and not sent["stored"]
    assert task_store.claim_pending_wake_records("c-wr-lane") == []
    assert asked == []


def _ladder_that_takes_nothing(monkeypatch) -> list[dict]:
    """The ladder every wake walks, each rung failing; what it was asked."""
    from core.session.session_delivery import DeliveryOutcome
    asked: list[dict] = []

    async def _ladder(chat_id, text, **kw):
        asked.append({"chat_id": chat_id, **kw})
        out = DeliveryOutcome("none", chat_id=chat_id)
        await kw["on_outcome"](out)
        return out
    monkeypatch.setattr(chat_rebuild, "rebuild_and_resume", _ladder)
    return asked


@pytest.mark.parametrize("chat_kind, ben, cap, kept", [
    ("shared", "viewer", "", False),
    ("shared", "editor", "viewer", True),
    ("task", "editor", "viewer", False),
], ids=["maker-lowered", "capped-on-a-judged-chat", "capped-elsewhere"])
def test_a_result_delivered_at_once_to_nobody_below_editor_starts_no_session(
        world, monkeypatch, chat_kind, ben, cap, kept):
    """A result of work Ben set up, delivered at once, that runs as nobody
    below the editor role (Ben lowered, or the work capped): no rung may
    start a session for it, and left undelivered it stays only for its
    maker's next turn on a judged chat, while its maker may write there."""
    _grant(BEN, ben)
    chat_id = _chat(shared_chat_owner(AGENT) if chat_kind == "shared" else task_chat_owner(AGENT))
    asked = _ladder_that_takes_nothing(monkeypatch)
    task = TaskDefinition(id=f"task-{uuid.uuid4().hex[:8]}", name="sub", agent=AGENT, prompt="p",
                          scope="agent", created_by=BEN, role_cap=cap)
    asyncio.run(owed_deliver("", AGENT, "RESULT", task, chat_id=chat_id, output_text="OUT"))
    (call,) = asked
    assert (call["person"], call["role"], call["spawns"]) == (None, "viewer", False)
    stored = task_store.claim_pending_wake_records(chat_id)
    assert [(r["person"], r["by"]) for r in stored] == ([("", BEN)] if kept else [])


def _lane_chat(owner: str, agent: str = "wr-lane") -> str:
    """A chat lane the agent works in as itself, which ``owner`` delegated."""
    run_id = f"run-{uuid.uuid4().hex[:8]}"
    chat_id = f"c-lane-{uuid.uuid4().hex[:6]}"
    task_store.create_chat(chat_id, owner, agent, origin="delegated")
    task_store.create_run(run_id, f"task-{run_id}", agent, "delegate", None, "do it",
                          task_type="delegate", scope="agent", created_by=owner)
    task_store.update_run(run_id, started_at="2026-11-26T05:00:00+00:00", chat_id=chat_id)
    return chat_id


@pytest.mark.parametrize("where", ["a-lane-the-agent-works-in", "a-persons-own-chat", "a-task-chat"])
def test_a_scheduled_continuation_wakes_as_its_stored_record_does(world, monkeypatch, where):
    """The fire asks the one rule a result asks (``resolve_delivery_person``):
    the person and role it runs as at once are those its stored record runs
    as (``_sweep_identity``). In a chat the agent works in as itself that
    is its round's, never the lane's owner."""
    from services.scheduler import firing, scheduler
    agent_store.create_agent("wr-lane", "Lane", collaborative=True, default_scope="agent")
    task_store.upsert_user("user-ana", "ana@x.test", "Ana", "member")
    _grant("user-ana", "editor", "wr-lane")
    _grant(BEN, "manager")
    _grant("user-viewer", "editor")
    agent, by, chat_id = {
        "a-lane-the-agent-works-in": lambda: ("wr-lane", "user-ana", _lane_chat("user-ana")),
        "a-persons-own-chat": lambda: (AGENT, "user-viewer", _chat(BEN)),
        "a-task-chat": lambda: (AGENT, BEN, _chat(task_chat_owner(AGENT))),
    }[where]()
    asked = _ladder_that_takes_nothing(monkeypatch)
    task = TaskDefinition(id=f"dyn-{uuid.uuid4().hex[:8]}", name="wake", agent=agent,
                          prompt="carry on", task_type="continuation", target_chat_id=chat_id,
                          created_by=by, scope="user" if where != "a-task-chat" else "agent",
                          notification_mode="none", delay_seconds=60)
    asyncio.run(scheduler.add_dynamic_task(task))
    asyncio.run(firing._fire_continuation(task))
    (call,) = asked
    (record,) = task_store.claim_pending_wake_records(chat_id)
    stored = delivery._sweep_identity(task_store.get_chat(chat_id), record)
    assert (call["person"] or "", call["role"]) == (stored.person, stored.role)
    assert {"a-lane-the-agent-works-in": "", "a-persons-own-chat": BEN,
            "a-task-chat": ""}[where] == stored.person

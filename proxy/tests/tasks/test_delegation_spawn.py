"""POST /v1/delegation/spawn — the atomic worker-spawn endpoint.

Authorization cells live in test_spawn_authz.py; this file covers the
endpoint's own work: worker-chat creation, callback registration BEFORE the
fire, continue_id resolution per surface, project stamping, and the
delegate_spawn badge fallback row.
"""

import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth.providers import UserContext, get_current_user
from services.scheduler import scheduler
from storage import database as task_store
from storage.agents import agent_store
from storage.mcp import mcp_store
from tests._session_state import set_state
from tests.tasks._run_rows import set_status

AGENT = "pa"
PARENT_SESSION = "11111111-1111-1111-1111-111111111111"


def _session_user(sub="user-alice", agent=AGENT, sid=PARENT_SESSION):
    return UserContext(
        sub=sub, email="alice@test.com", name="Alice", role="member",
        is_api_key=True, session_id=sid, agent=agent,
        agents=[agent], agent_roles={agent: "editor"},
    )


def _cookie_user(sub="user-alice"):
    return UserContext(
        sub=sub, email="alice@test.com", name="Alice", role="member",
        agents=[AGENT], agent_roles={AGENT: "editor"},
    )


@pytest.fixture
def client(temp_db, monkeypatch):
    """App with the delegation router, a parent chat bound to the caller's
    session, and the actual fire stubbed out."""
    from api.tasks import delegation as delegation_api

    agent_store.create_agent(AGENT, "PA", collaborative=True, default_scope="user")
    mcp_store.set_mcp_enabled("delegation-mcp", True)
    # The caller holds the row its principal claims: the drive rule reads it.
    task_store.upsert_user("user-alice", "alice@test.com", "Alice", "member")
    task_store.add_user_agent("user-alice", AGENT, "editor", "test")

    parent_chat_id = str(uuid.uuid4())
    task_store.create_chat(parent_chat_id, "user-alice", AGENT)
    task_store.update_chat(parent_chat_id, session_id=PARENT_SESSION)

    fired: list[dict] = []

    async def _fake_trigger(task, trigger_type="manual", trigger_source=None,
                            prompt_override=None, trigger_payload=None):
        fired.append({"task": task, "trigger_source": trigger_source})
        return "run-test1234"

    monkeypatch.setattr(scheduler, "trigger_task_now", _fake_trigger)
    # The delegating person can run the lane's engine (``TestWhoPays`` takes
    # it away): a chat lane spends their own accounts.
    from services.engines import subscription_pool
    monkeypatch.setattr(subscription_pool, "user_can_run", lambda layer, sub, **kw: True)

    app = FastAPI()
    app.include_router(delegation_api.router)
    app.state.user = _session_user()

    async def _current_user():
        return app.state.user

    app.dependency_overrides[get_current_user] = _current_user
    c = TestClient(app)
    c.app_ref = app
    c.parent_chat_id = parent_chat_id
    c.fired = fired
    return c


def _spawn(client, **overrides):
    body = {
        "name": "Lane 1", "prompt": "do the work", "surface": "task",
        "agent": AGENT, "source_agent": AGENT, "scope": "user",
    }
    body.update(overrides)
    return client.post("/v1/delegation/spawn", json=body)


class TestTaskSurface:
    def test_spawn_registers_callback_before_fire(self, client):
        r = _spawn(client)
        assert r.status_code == 200
        data = r.json()
        assert data["run_id"] == "run-test1234"
        assert data["chat_id"] is None
        row = task_store.get_dynamic_task(data["task_id"])
        assert row["use_persistent"] is True
        assert row["task_type"] == "delegate"   # explicit marker, not derived
        assert row["notification_mode"] == "none"
        assert row["on_complete_agent"] == AGENT
        assert row["on_complete_session_id"] == PARENT_SESSION
        assert row["on_complete_chat_id"] == client.parent_chat_id
        assert row["target_chat_id"] is None
        assert client.fired and client.fired[0]["task"].id == data["task_id"]

    @pytest.mark.parametrize("surface", ["task", "chat"])
    @pytest.mark.parametrize("full_trail", [None, False, True])
    def test_the_callback_asks_for_the_report_or_the_full_trail(self, client, surface, full_trail):
        asked = {} if full_trail is None else {"full_trail": full_trail}
        data = _spawn(client, surface=surface, **asked).json()
        stored = task_store.get_dynamic_task(data["task_id"])["on_complete_prompt"]
        assert ("{{output}}" in stored, "{{report}}" in stored) == (bool(full_trail), not full_trail)
        assert client.fired[-1]["task"].on_complete_prompt == stored
        assert stored.startswith("[BACKGROUND_TASK_RESULT]\n")

    def test_a_continue_asks_for_itself(self, client):
        task_store.create_chat("task-run-old3", "user-alice", AGENT, "auto",
                               origin="delegated", title="old lane")
        task_store.update_chat("task-run-old3", session_id=str(uuid.uuid4()))
        for full_trail in (True, False):
            data = _spawn(client, continue_id="task-run-old3", full_trail=full_trail).json()
            stored = task_store.get_dynamic_task(data["task_id"])["on_complete_prompt"]
            assert ("{{output}}" in stored) is full_trail

    def test_continue_unknown_task_404(self, client):
        r = _spawn(client, continue_id="dyn-gone")
        assert r.status_code == 404

    def test_continue_by_task_id_reuses_run_chat(self, client):
        # A finished task-surface run: chat task-run-old1 + a completed run
        # whose session links them (delegate task rows auto-clean, so the
        # task-id form resolves through the run's session to the chat).
        prior_sid = str(uuid.uuid4())
        task_store.create_run("run-old1", "dyn-old1", AGENT, "manual", None,
                              "old", task_type="delegate")
        set_status("run-old1", status="completed",
                   session_id=prior_sid, chat_id="task-run-old1")
        task_store.create_chat("task-run-old1", "user-alice", AGENT, "auto",
                               origin="delegated", title="old lane")
        task_store.update_chat("task-run-old1", session_id=prior_sid)
        r = _spawn(client, continue_id="dyn-old1")
        assert r.status_code == 200
        data = r.json()
        # The continuation appends to the SAME chat — no fresh task-run chat.
        assert data["chat_id"] == "task-run-old1"
        row = task_store.get_dynamic_task(data["task_id"])
        assert row["continue_session"] == prior_sid
        assert row["target_chat_id"] == "task-run-old1"

    def test_continue_by_task_run_chat_id(self, client):
        prior_sid = str(uuid.uuid4())
        task_store.create_chat("task-run-old2", "user-alice", AGENT, "auto",
                               origin="delegated", title="old lane")
        task_store.update_chat("task-run-old2", session_id=prior_sid)
        r = _spawn(client, continue_id="task-run-old2")
        assert r.status_code == 200
        data = r.json()
        assert data["chat_id"] == "task-run-old2"
        assert data["agent"] == AGENT
        row = task_store.get_dynamic_task(data["task_id"])
        assert row["continue_session"] == prior_sid
        assert row["target_chat_id"] == "task-run-old2"

    def test_continue_onto_a_working_lane_steers(self, client, monkeypatch):
        # The worker is mid-turn on THIS caller's delegate run: the follow-up
        # goes INTO that turn — no second task row, no run fired, the response
        # names the running run and the row wears the delegating badge.
        from core.events import stream_pump
        from core.session import session_delivery
        from services.scheduler import lane_steer

        prior_sid = str(uuid.uuid4())
        task_store.create_chat("task-run-live1", "user-alice", AGENT, "auto",
                               origin="delegated", title="live lane")
        task_store.update_chat("task-run-live1", session_id=prior_sid)
        task_store.create_dynamic_task(
            "dyn-live1", AGENT, "live lane", "do the work", "cli", "delegate",
            None, None, None, 3600, "user-alice",
            on_complete_agent=AGENT, on_complete_prompt="report",
            on_complete_session_id=PARENT_SESSION,
            on_complete_chat_id=client.parent_chat_id,
        )
        task_store.create_run("run-live1", "dyn-live1", AGENT, "manual", None,
                              "do the work", task_type="delegate")
        set_status("run-live1", status="running",
                   session_id=prior_sid, chat_id="task-run-live1")

        recorded: list = []

        class _Pump:
            session_id = prior_sid
            is_done = False
            source_type = "task"

            def record_steer(self, qi, **kw):
                # The pump finished meanwhile: the caller writes the row on
                # the lane and fans the frame out itself.
                recorded.append((qi.item.text, kw))
                return False

            def leaves_steers_unread(self):
                return False

        class _Caps:
            class behaviour:
                supports_steer = True

        steers: list = []

        class _Layer:
            def capabilities_for(self, sid):
                return _Caps()

            async def steer(self, sid, text):
                steers.append((sid, text))
                return True

        async def _chat_layer(chat):
            return _Layer()
        monkeypatch.setattr(session_delivery, "chat_layer", _chat_layer)
        pushed: list = []
        monkeypatch.setattr(lane_steer, "running_delegate_run",
                            lambda cid: task_store.get_run("run-live1"))
        from services.notifications import notification_manager
        monkeypatch.setattr(notification_manager, "push_live",
                            lambda sub, ev, **kw: pushed.append((sub, ev)) or 1)
        stream_pump._active_pumps["task-run-live1"] = _Pump()
        try:
            r = _spawn(client, continue_id="task-run-live1", prompt="also X")
        finally:
            stream_pump._active_pumps.pop("task-run-live1", None)
        assert r.status_code == 200
        data = r.json()
        assert data["steered"] is True
        assert data["run_id"] == "run-live1"
        assert data["task_id"] == "dyn-live1"
        assert data["chat_id"] == "task-run-live1"
        assert steers == [(prior_sid, "also X")]
        assert client.fired == []              # no second run
        assert task_store.list_dynamic_tasks(AGENT) == [
            task_store.get_dynamic_task("dyn-live1")]
        rows = task_store.get_chat_messages("task-run-live1")
        assert [(m["role"], m["content"]) for m in rows] == [("user", "also X")]
        import json as _json
        assert _json.loads(rows[0]["event_data"])["badge"] == "delegated by"
        assert [t for t, _kw in recorded] == ["also X"]
        assert recorded[0][1]["frame_extra"]["event_data"]["badge"] == "delegated by"
        assert pushed and pushed[0][1]["type"] == "steered"
        assert pushed[0][1]["text"] == "also X" and pushed[0][1]["message_id"] == rows[0]["id"]
        assert pushed[0][1]["event_data"]["badge"] == "delegated by"

    def test_a_continue_by_another_person_never_steers_the_round(self, client, monkeypatch):
        """The worker's running round reports to this caller's chat but acts
        for another person: the follow-up never enters it, it queues a run
        that waits for the turn's end."""
        from core.events import stream_pump
        from core.session import session_delivery
        from services.scheduler import lane_steer

        prior_sid = str(uuid.uuid4())
        task_store.create_chat("task-run-live3", "user-alice", AGENT, "auto",
                               origin="delegated", title="live lane")
        task_store.update_chat("task-run-live3", session_id=prior_sid)
        task_store.create_dynamic_task(
            "dyn-live3", AGENT, "live lane", "do the work", "cli", "delegate",
            None, None, None, 3600, "user-bob",
            on_complete_agent=AGENT, on_complete_prompt="report",
            on_complete_session_id=PARENT_SESSION,
            on_complete_chat_id=client.parent_chat_id,
        )
        task_store.create_run("run-live3", "dyn-live3", AGENT, "manual", None,
                              "do the work", task_type="delegate")
        set_status("run-live3", status="running",
                   session_id=prior_sid, chat_id="task-run-live3")
        steers: list = []

        class _Pump:
            session_id = prior_sid
            is_done = False
            source_type = "task"

        class _Caps:
            class behaviour:
                supports_steer = True

        class _Layer:
            def capabilities_for(self, sid):
                return _Caps()

            async def steer(self, sid, text):
                steers.append((sid, text))
                return True

        async def _chat_layer(chat):
            return _Layer()
        monkeypatch.setattr(session_delivery, "chat_layer", _chat_layer)
        monkeypatch.setattr(lane_steer, "running_delegate_run",
                            lambda cid: task_store.get_run("run-live3"))
        stream_pump._active_pumps["task-run-live3"] = _Pump()
        try:
            r = _spawn(client, continue_id="task-run-live3", prompt="also Y")
        finally:
            stream_pump._active_pumps.pop("task-run-live3", None)
        assert r.status_code == 200, r.text
        assert not r.json().get("steered")
        assert steers == []

    def test_continue_onto_a_lane_working_for_another_caller_queues(
            self, client, monkeypatch):
        # The running run reports to ANOTHER chat: this caller's follow-up
        # would vanish into that report, so it queues a run as before. A
        # refused steer and a human's own turn on the worker take the same
        # path.
        from core.events import stream_pump
        from core.session import session_delivery

        prior_sid = str(uuid.uuid4())
        task_store.create_chat("task-run-live2", "user-alice", AGENT, "auto",
                               origin="delegated", title="live lane")
        task_store.update_chat("task-run-live2", session_id=prior_sid)
        task_store.create_dynamic_task(
            "dyn-live2", AGENT, "live lane", "do the work", "cli", "delegate",
            None, None, None, 3600, "user-alice",
            on_complete_agent=AGENT, on_complete_prompt="report",
            on_complete_session_id="other-session",
            on_complete_chat_id="other-chat",
        )
        task_store.create_run("run-live2", "dyn-live2", AGENT, "manual", None,
                              "do the work", task_type="delegate")
        set_status("run-live2", status="running",
                   session_id=prior_sid, chat_id="task-run-live2")
        steers: list = []

        class _Caps:
            class behaviour:
                supports_steer = True

        class _Layer:
            def capabilities_for(self, sid):
                return _Caps()

            async def steer(self, sid, text):
                steers.append(text)
                return True

        async def _chat_layer(chat):
            return _Layer()
        monkeypatch.setattr(session_delivery, "chat_layer", _chat_layer)

        class _Pump:
            session_id = prior_sid
            is_done = False
            source_type = "task"
        stream_pump._active_pumps["task-run-live2"] = _Pump()
        try:
            r = _spawn(client, continue_id="task-run-live2", prompt="also Y")
            assert r.status_code == 200
            assert "steered" not in r.json()
            assert steers == []
            assert len(client.fired) == 1

            # A person's own dashboard turn on the worker chat: queued too.
            _Pump.source_type = "chat"
            task_store.update_dynamic_task_on_complete(
                "dyn-live2", AGENT, "report", PARENT_SESSION, client.parent_chat_id)
            r = _spawn(client, continue_id="task-run-live2", prompt="also Z")
            assert r.status_code == 200
            assert "steered" not in r.json()
            assert steers == []
            assert len(client.fired) == 2
        finally:
            stream_pump._active_pumps.pop("task-run-live2", None)

    def test_continue_derives_agent_from_worker(self, client):
        # Continued worker lives on ANOTHER agent: the spawn runs there even
        # when the caller omits `agent` (the old behavior defaulted to the
        # caller's agent and --resume answered "No conversation found").
        agent_store.create_agent("sa", "SA", collaborative=True,
                                 default_scope="user")
        agent_store.set_delegation_targets(AGENT, ["sa"])
        caller = _session_user()
        caller.agents.append("sa")
        caller.agent_roles["sa"] = "editor"
        task_store.add_user_agent("user-alice", "sa", "editor", "test")
        client.app_ref.state.user = caller
        prior_sid = str(uuid.uuid4())
        task_store.create_chat("task-run-sa1", "user-alice", "sa", "auto",
                               origin="delegated", title="probe")
        task_store.update_chat("task-run-sa1", session_id=prior_sid)
        r = _spawn(client, continue_id="task-run-sa1", agent="")
        assert r.status_code == 200
        data = r.json()
        assert data["agent"] == "sa"
        assert client.fired and client.fired[-1]["task"].agent == "sa"
        # An explicit mismatching agent is rejected, not silently rerouted.
        r2 = _spawn(client, continue_id="task-run-sa1", agent=AGENT)
        assert r2.status_code == 400

    def test_fresh_spawn_requires_agent(self, client):
        r = _spawn(client, agent="")
        assert r.status_code == 400

    def test_task_surface_lineage_rides_the_task(self, client):
        r = _spawn(client, project_id="slate")
        assert r.status_code == 200
        task = client.fired[-1]["task"]
        assert task.parent_chat_id == client.parent_chat_id
        assert task.project_id == "slate"


class TestChatSurface:
    def test_spawn_creates_worker_chat(self, client):
        r = _spawn(client, surface="chat", project_id="site-redesign")
        assert r.status_code == 200
        data = r.json()
        worker = task_store.get_chat(data["chat_id"])
        assert worker["user_sub"] == "user-alice"
        assert worker["origin"] == "delegated"
        assert worker["parent_chat_id"] == client.parent_chat_id
        assert worker["project_id"] == "site-redesign"
        assert worker["delegate_role"] == "worker"
        assert worker["title"] == "Lane 1"
        row = task_store.get_dynamic_task(data["task_id"])
        assert row["target_chat_id"] == data["chat_id"]
        # First project delegation stamps the parent as orchestrator.
        parent = task_store.get_chat(client.parent_chat_id)
        assert parent["project_id"] == "site-redesign"
        assert parent["delegate_role"] == "orchestrator"

    def test_plain_delegation_stamps_orchestrator_without_project(self, client):
        # Delegating at all makes the parent an orchestrator (the dock and the
        # sidebar accent key on the role); project_id only rides along when
        # one was passed.
        r = _spawn(client, surface="chat")
        assert r.status_code == 200
        parent = task_store.get_chat(client.parent_chat_id)
        assert parent["project_id"] == ""
        assert parent["delegate_role"] == "orchestrator"

    def test_continue_reuses_worker_chat(self, client):
        first = _spawn(client, surface="chat").json()
        worker_sid = str(uuid.uuid4())
        task_store.update_chat(first["chat_id"], session_id=worker_sid)
        second = _spawn(client, surface="chat", continue_id=first["chat_id"]).json()
        assert second["chat_id"] == first["chat_id"]
        row = task_store.get_dynamic_task(second["task_id"])
        assert row["target_chat_id"] == first["chat_id"]
        assert row["continue_session"] == worker_sid

    @pytest.mark.parametrize(("first", "again", "said"), [
        ("user", "agent", "This chat works as the person who started it. Continue it at that scope, "
                          "or start a new chat."),
        ("agent", "user", "This chat works as the agent. Continue it at that scope, or start a new chat."),
        ("user", "user", None), ("agent", "agent", None)])
    def test_a_continue_at_another_scope_is_refused(self, client, first, again, said):
        """A lane keeps the scope its first round ran at, for good."""
        made = _spawn(client, surface="chat", scope=first)
        assert made.status_code == 200 and made.json()["scope"] == first
        r = _spawn(client, surface="chat", continue_id=made.json()["chat_id"], scope=again)
        if said is None:
            assert r.status_code == 200
        else:
            assert r.status_code == 409 and r.json()["detail"] == said

    def test_a_lane_whose_agent_no_longer_offers_its_scope_works_as_a_person(self, client):
        """The agent's scope began the lane, and the agent is personal-only
        since: the lane builds as the person's, so a continue at the person's
        scope goes on."""
        from storage.agents import agent_store
        made = _spawn(client, surface="chat", scope="agent")
        agent_store.update_agent(AGENT, collaborative=False, default_scope="user")
        r = _spawn(client, surface="chat", continue_id=made.json()["chat_id"], scope="user")
        assert r.status_code == 200, r.text

    def test_continue_foreign_chat_403(self, client):
        foreign = str(uuid.uuid4())
        task_store.create_chat(foreign, "user-bob", AGENT)
        r = _spawn(client, surface="chat", continue_id=foreign)
        assert r.status_code == 403

    def test_a_caller_with_no_chat_cannot_continue_a_foreign_chat(self, client):
        # A cookie caller has no parent chat: its empty parent must not
        # match every chat that is nobody's worker.
        client.app_ref.state.user = _cookie_user()
        foreign = str(uuid.uuid4())
        task_store.create_chat(foreign, "user-bob", AGENT)
        r = _spawn(client, surface="chat", continue_id=foreign)
        assert r.status_code == 403
        own = str(uuid.uuid4())
        task_store.create_chat(own, "user-alice", AGENT)
        assert _spawn(client, surface="chat", continue_id=own).status_code == 200

    def test_continue_unknown_chat_404(self, client):
        r = _spawn(client, surface="chat", continue_id=str(uuid.uuid4()))
        assert r.status_code == 404


def _no_person_session(sid: str):
    return UserContext(
        sub=f"session:{sid}", email="session@internal", name="Session Token", role="member",
        is_api_key=True, session_id=sid, agent=AGENT, agents=[AGENT],
    )


class TestContinueTakesTheContinueGate:
    """A follow-up drives the worker's session. A worker a manager started
    writes the agent's knowledge, so it is a manager's to continue, through
    this door as through the dashboard's: an editor and a session with no
    person that lacks the write are refused before anything is written."""

    MANAGER = "sub-max"
    WORKER_SESSION = "44444444-4444-4444-4444-444444444444"

    def _managers_worker(self, chat_id: str, *, status: str = "completed") -> None:
        """An agent-scope worker run a manager delegated, with its chat in
        the agent's pool: a task-surface chat by its ``task-`` id, a
        chat-surface one by a plain id."""
        from core.session.visibility import shared_chat_owner
        task_store.upsert_user(self.MANAGER, "max@test.com", "Max", "member")
        task_store.add_user_agent(self.MANAGER, AGENT, "manager", "admin")
        run_id = f"run-{uuid.uuid4().hex[:8]}"
        task_store.create_run(run_id, "dyn-mgr", AGENT, "manual", None, "write the handbook",
                              task_type="delegate", scope="agent", created_by=self.MANAGER)
        set_status(run_id, status=status, session_id=self.WORKER_SESSION,
                   chat_id=chat_id)
        task_store.create_chat(chat_id, shared_chat_owner(AGENT), AGENT, "auto",
                               origin="delegated", title="handbook")
        task_store.update_chat(chat_id, session_id=self.WORKER_SESSION)

    def _refused(self, client, chat_id: str) -> None:
        from core.session.visibility import KNOWLEDGE_RUN_REFUSED
        before = len(client.fired)
        r = _spawn(client, scope="agent", continue_id=chat_id)
        assert r.status_code == 403
        assert r.json()["detail"] == KNOWLEDGE_RUN_REFUSED
        assert len(client.fired) == before

    @pytest.mark.parametrize("chat_id", ["task-run-mgr7", "7c9d1f3e-0000-4000-8000-000000000007"])
    def test_a_session_with_no_person_is_refused_a_managers_worker(self, client, chat_id):
        self._managers_worker(chat_id)
        client.app_ref.state.user = _no_person_session(PARENT_SESSION)
        self._refused(client, chat_id)

    def test_a_running_worker_is_refused_before_the_steer(self, client, monkeypatch):
        from services.scheduler import lane_steer
        self._managers_worker("task-run-mgr8", status="running")
        steers: list[str] = []

        async def _steer(chat, prompt, **_kw):
            steers.append(prompt)
            return {"run_id": "run-x", "task_id": "dyn-x", "chat_id": chat["id"]}

        monkeypatch.setattr(lane_steer, "try_steer_continue", _steer)
        client.app_ref.state.user = _no_person_session(PARENT_SESSION)
        self._refused(client, "task-run-mgr8")
        assert steers == []

    def test_a_session_that_holds_the_write_continues_it(self, client):
        """A manager's own scheduled run holds the write itself, so its
        follow-up drives nothing it lacks."""
        from auth.path_policy import SecurityContext
        from core.session import session_state
        self._managers_worker("task-run-mgr9")
        client.app_ref.state.user = _no_person_session(PARENT_SESSION)
        ctx = SecurityContext(role="manager", username="", agent=AGENT, is_admin_agent=False,
                              knowledge_rw=True)
        session_state.set_session_security(PARENT_SESSION, ctx)
        try:
            r = _spawn(client, scope="agent", continue_id="task-run-mgr9")
        finally:
            session_state.cleanup_session_permission_state(PARENT_SESSION)
        assert r.status_code == 200
        assert task_store.get_dynamic_task(r.json()["task_id"])["continue_session"] == \
            self.WORKER_SESSION

    def test_an_editor_is_refused_and_a_manager_continues(self, client):
        """A person answers with their role on the worker's agent: the
        worker sits in a pool both reach on a Shared-only agent."""
        agent_store.update_agent(AGENT, collaborative=False, default_scope="agent")
        self._managers_worker("task-run-mgr10")
        self._refused(client, "task-run-mgr10")           # user-alice is an editor
        client.app_ref.state.user = UserContext(
            sub=self.MANAGER, email="max@test.com", name="Max", role="member",
            is_api_key=True, session_id=PARENT_SESSION, agent=AGENT,
            agents=[AGENT], agent_roles={AGENT: "manager"},
        )
        assert _spawn(client, scope="agent", continue_id="task-run-mgr10").status_code == 200

    def test_a_worker_with_no_such_write_is_any_callers_to_continue(self, client):
        """The agent's own worker (its creator is the agent, never a
        person) takes no write, so the gate lets every caller through."""
        from core.session.visibility import shared_chat_owner
        task_store.create_run("run-own1", "dyn-own", AGENT, "manual", None, "sum up",
                              task_type="delegate", scope="agent", created_by=AGENT)
        set_status("run-own1", status="completed", chat_id="task-run-own1")
        task_store.create_chat("task-run-own1", shared_chat_owner(AGENT), AGENT, "auto",
                               origin="delegated", title="own")
        client.app_ref.state.user = _no_person_session(PARENT_SESSION)
        assert _spawn(client, scope="agent", continue_id="task-run-own1").status_code == 200

    def test_delegate_spawn_event_row_fallback(self, client):
        # No live pump in tests → the badge lands as a persisted event row
        # on the delegating chat, carrying the worker chat id.
        r = _spawn(client, surface="chat")
        msgs = task_store.get_chat_messages(client.parent_chat_id)
        events = [m for m in msgs if m.get("event_type") == "delegate_spawn"]
        assert len(events) == 1
        import json as _json
        data = _json.loads(events[0]["event_data"])
        assert data["chat_id"] == r.json()["chat_id"]
        assert data["surface"] == "chat"
        assert data["task_id"] == r.json()["task_id"]
        # Same shape as the pump-persisted block: the dashboard's history
        # reload keys blocks on event_data["type"], not the event_type column.
        assert data["type"] == "delegate_spawn"


class TestCallerVariants:
    def test_cookie_caller_gets_no_callback(self, client):
        client.app_ref.state.user = _cookie_user()
        r = _spawn(client)
        assert r.status_code == 200
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert row["on_complete_agent"] is None
        assert row["on_complete_session_id"] is None

    def test_invalid_project_id_400(self, client):
        r = _spawn(client, surface="chat", project_id="Not A Slug!")
        assert r.status_code == 400

    def test_kill_switch_denial_passes_through(self, client):
        mcp_store.set_mcp_enabled("delegation-mcp", False)
        r = _spawn(client)
        assert r.status_code == 403
        # And nothing was created or fired.
        assert not client.fired

    def test_add_dynamic_task_row_roundtrip(self, client):
        """Regression: positional args to create_dynamic_task shifted
        continue_session into on_complete_chat_id and use_persistent into
        continue_session (bool-as-string rows the _is_valid_session_uuid
        guard then had to paper over)."""
        import asyncio
        sid = str(uuid.uuid4())
        task = scheduler.TaskDefinition(
            id="dyn-roundtrip", name="t", agent=AGENT, prompt="p",
            continue_session=sid, use_persistent=True,
            on_complete_session_id="s-parent",
        )
        asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
            scheduler.add_dynamic_task(task)
        )
        row = task_store.get_dynamic_task("dyn-roundtrip")
        assert row["continue_session"] == sid
        assert row["use_persistent"] is True
        assert row["on_complete_chat_id"] is None

    def test_scope_note_surfaces_clamp(self, client):
        agent_store.create_agent("shared-only", "SO", collaborative=False,
                                 default_scope="agent")
        agent_store.set_delegation_targets(AGENT, ["shared-only"])
        caller = _session_user()
        caller.agents.append("shared-only")
        caller.agent_roles["shared-only"] = "editor"
        client.app_ref.state.user = caller
        r = _spawn(client, agent="shared-only", scope="user")
        assert r.status_code == 200
        data = r.json()
        assert data["scope"] == "agent"
        assert "clamped" in (data["scope_note"] or "")


class TestSpawnOverrides:
    """Per-lane execution overrides (model/layer/mode): validated against the
    agent's envelope, carried in-memory on the TaskDefinition, pinned on the
    worker chat row, and IGNORED on continue (the worker keeps its config)."""

    def test_overrides_ride_the_task_and_chat_pins(self, client, monkeypatch):
        from storage.billing import subscription_store
        monkeypatch.setattr(subscription_store, "list_models",
                            lambda layer=None: [{"model_id": "claude-opus-5-5", "enabled": True}])
        r = _spawn(client, surface="chat", model="claude-opus-5-5",
                   layer="claude-code-cli", mode="interactive")
        assert r.status_code == 200
        task = client.fired[0]["task"]
        assert task.override_model == "claude-opus-5-5"
        assert task.override_execution_path == "claude-code-cli"
        assert task.override_execution_mode == "interactive"
        chat = task_store.get_chat(r.json()["chat_id"])
        assert chat["model"] == "claude-opus-5-5"
        assert chat["execution_path"] == "claude-code-cli"
        assert chat["execution_mode"] == "interactive"

    def test_inherit_when_omitted(self, client):
        r = _spawn(client)
        assert r.status_code == 200
        task = client.fired[0]["task"]
        assert task.override_model is None
        assert task.override_execution_path is None
        assert task.override_execution_mode is None

    def test_a_model_only_pin_lands_where_the_model_is_offered(self, client, monkeypatch):
        """``delegate(model=...)`` without a layer asks the delegating
        person's engine first (the validator and the worker's row both do)
        and lands on the allowed engine that offers the model: here the
        agent's own, since the person's engine is not allowed. An unpinned
        lane follows the person."""
        from services.engines import engine_resolution as er
        from storage.billing import subscription_store
        monkeypatch.setattr(subscription_store, "list_models",
                            lambda layer=None: [{"model_id": "claude-opus-5-5", "enabled": True}])
        asked: list[str] = []

        def _resolve(agent, sub):
            asked.append(sub)
            return er.Resolution("direct-llm", "hosted-mini", er.REASON_USE,
                                 ("claude-code-cli", "direct-llm"), ("claude-code-cli", "direct-llm"), {})
        monkeypatch.setattr(er, "resolve_session_engine", _resolve)
        r = _spawn(client, surface="chat", model="claude-opus-5-5")
        assert r.status_code == 200, r.text
        chat = task_store.get_chat(r.json()["chat_id"])
        assert (chat["execution_path"], chat["model"]) == ("claude-code-cli", "claude-opus-5-5")
        assert asked and set(asked) == {"user-alice"}
        asked.clear()
        r = _spawn(client, surface="chat")
        chat = task_store.get_chat(r.json()["chat_id"])
        assert (chat["execution_path"], chat["model"]) == ("direct-llm", "hosted-mini")
        assert asked == ["user-alice"]

    @pytest.mark.parametrize("surface", ["task", "chat"])
    def test_a_retired_model_is_stored_as_it_runs_today(self, client, monkeypatch, surface):
        """A delegation that names a model the start replaced (an agent's
        memory, a persona) is not refused: the worker takes the successor,
        on the task and on the worker's chat; an unknown id is refused."""
        from storage.billing import subscription_store
        agent_store.update_agent(AGENT, execution_paths='["codex-cli"]')
        monkeypatch.setattr(subscription_store, "list_models",
                            lambda layer=None: [{"model_id": "gpt-6.3-astra", "enabled": True}])
        refused = _spawn(client, surface=surface, model="gpt-6.9-astra", layer="codex-cli")
        assert refused.status_code == 400 and client.fired == []
        for asked in ({"model": "gpt-6.2-astra", "layer": "codex-cli"}, {"model": "gpt-6.2-astra"}):
            r = _spawn(client, surface=surface, **asked)
            assert r.status_code == 200, r.text
            task = client.fired[-1]["task"]
            assert task.override_model == "gpt-6.3-astra"
            assert task_store.get_dynamic_task(task.id)["override_model"] == "gpt-6.3-astra"
            if surface == "chat":
                assert task_store.get_chat(r.json()["chat_id"])["model"] == "gpt-6.3-astra"

    def test_layer_outside_agent_envelope_400(self, client):
        r = _spawn(client, layer="codex-cli")
        assert r.status_code == 400
        assert "is not turned on" in r.json()["detail"]
        assert client.fired == []

    def test_model_foreign_to_layer_400(self, client, monkeypatch):
        from storage.billing import subscription_store
        monkeypatch.setattr(subscription_store, "list_models",
                            lambda layer=None: [{"model_id": "other-model", "enabled": True}])
        r = _spawn(client, model="gpt-5.4")
        assert r.status_code == 400
        assert client.fired == []

    def test_interactive_with_task_surface_allowed(self, client):
        # An interactive-default agent's task-surface delegate is interactive
        # today via inheritance — the explicit override is coherent with that.
        r = _spawn(client, mode="interactive")
        assert r.status_code == 200
        assert client.fired[0]["task"].override_execution_mode == "interactive"

    def test_continue_ignores_layer_and_mode(self, client):
        prior_sid = str(uuid.uuid4())
        task_store.create_run("run-old2", "dyn-old2", AGENT, "manual", None,
                              "old", task_type="delegate")
        set_status("run-old2", status="completed",
                   session_id=prior_sid, chat_id="task-run-old2")
        task_store.create_chat("task-run-old2", "user-alice", AGENT, "auto",
                               origin="delegated", title="old lane")
        task_store.update_chat("task-run-old2", session_id=prior_sid)
        r = _spawn(client, continue_id="dyn-old2",
                   layer="codex-cli", mode="interactive")
        assert r.status_code == 200          # invalid layer never validated
        task = client.fired[0]["task"]
        # The unpinned continued chat yields no overrides either way.
        assert task.override_model is None
        assert task.override_execution_path is None
        assert task.override_execution_mode is None
        assert task.respawn_for_model is False

    def test_chat_continue_repins_worker_config(self, client):
        worker = str(uuid.uuid4())
        task_store.create_chat(worker, "user-alice", AGENT,
                               origin="delegated",
                               parent_chat_id=client.parent_chat_id,
                               delegate_role="worker",
                               model="claude-opus-5",
                               execution_path="claude-code-cli",
                               execution_mode="interactive")
        task_store.update_chat(worker, session_id=str(uuid.uuid4()))
        r = _spawn(client, surface="chat", continue_id=worker)
        assert r.status_code == 200
        task = client.fired[0]["task"]
        assert task.override_model == "claude-opus-5"
        assert task.override_execution_path == "claude-code-cli"
        assert task.override_execution_mode == "interactive"


class TestContinueModelChange:
    """``delegate(continue_id=…, model=…)``: the model moves the continued
    worker — validated against its chat's layer, refused while it works or
    when the round would drive a live terminal, persisted on the chat row and
    carried on the run as a respawn."""

    CLAUDE_OLD = "claude-sonnet-5"
    CLAUDE_NEW = "claude-opus-5-5"
    CODEX = "gpt-5.5"

    @pytest.fixture(autouse=True)
    def _registry_and_frames(self, monkeypatch):
        from storage.billing import subscription_store

        registry = {
            "claude-code-cli": [{"model_id": self.CLAUDE_OLD, "enabled": True,
                                 "layer": "claude-code-cli"},
                                {"model_id": self.CLAUDE_NEW, "enabled": True,
                                 "layer": "claude-code-cli"}],
            "codex-cli": [{"model_id": self.CODEX, "enabled": True,
                           "layer": "codex-cli"}],
        }

        def _list_models(layer=None, **kw):
            if layer:
                return registry.get(layer, [])
            return [m for rows in registry.values() for m in rows]
        monkeypatch.setattr(subscription_store, "list_models", _list_models)
        self.frames: list = []
        set_state(monkeypatch, "broadcast_chat_frame", lambda cid, frame: self.frames.append((cid, frame)))

    def _frames_of(self, chat_id):
        return [frame for cid, frame in self.frames if cid == chat_id]

    def _worker(self, client, chat_id=None, *, model=CLAUDE_OLD, path="claude-code-cli"):
        chat_id = chat_id or str(uuid.uuid4())
        task_store.create_chat(chat_id, "user-alice", AGENT,
                               origin="delegated",
                               parent_chat_id=client.parent_chat_id,
                               delegate_role="worker", model=model,
                               execution_path=path)
        task_store.update_chat(chat_id, session_id=str(uuid.uuid4()))
        return chat_id

    def test_the_model_is_applied_and_persisted(self, client):
        worker = self._worker(client)
        r = _spawn(client, surface="chat", continue_id=worker,
                   model=self.CLAUDE_NEW, layer="codex-cli", mode="interactive")
        assert r.status_code == 200
        task = client.fired[0]["task"]
        assert task.override_model == self.CLAUDE_NEW
        assert task.respawn_for_model is True
        # layer and mode stay ignored: the chat's own pins ride the run.
        assert task.override_execution_path == "claude-code-cli"
        assert task.override_execution_mode is None
        assert task_store.get_chat(worker)["model"] == self.CLAUDE_NEW
        assert task_store.get_dynamic_task(task.id)["override_model"] == self.CLAUDE_NEW
        # A viewer of the worker chat sees the picker move.
        assert self._frames_of(worker) == [{"type": "model_changed",
                                           "model": self.CLAUDE_NEW,
                                           "chat_id": worker}]

    def test_a_model_of_another_layer_is_refused(self, client):
        worker = self._worker(client)
        r = _spawn(client, surface="chat", continue_id=worker, model=self.CODEX)
        assert r.status_code == 400
        detail = r.json()["detail"]
        assert self.CODEX in detail and "claude-code-cli" in detail
        assert client.fired == []
        assert task_store.get_chat(worker)["model"] == self.CLAUDE_OLD
        assert self._frames_of(worker) == []

    def test_a_disabled_model_is_refused_like_on_a_fresh_spawn(self, client, monkeypatch):
        from storage.billing import subscription_store
        rows = subscription_store.list_models("claude-code-cli")
        monkeypatch.setattr(subscription_store, "list_models", lambda layer=None, **kw: [
            {**m, "enabled": m["model_id"] != self.CLAUDE_NEW} for m in rows])
        worker = self._worker(client)
        r = _spawn(client, surface="chat", continue_id=worker, model=self.CLAUDE_NEW)
        assert r.status_code == 400
        assert client.fired == []
        assert task_store.get_chat(worker)["model"] == self.CLAUDE_OLD

    def test_a_provider_pinned_engine_keeps_its_provider(self, client, monkeypatch):
        import config as app_config
        from api.tasks import delegation as route
        from core.session import session_manager
        caps = session_manager.get_layer_capabilities("claude-code-cli")
        pinned = type("Caps", (), {"display_name": "Engine X",
                                   "behaviour": type("B", (), {"provider_pinned_per_session": True})()})()
        monkeypatch.setattr(session_manager, "get_layer_capabilities",
                            lambda layer: pinned if layer == "claude-code-cli" else caps)
        monkeypatch.setattr(app_config, "get_model_provider",
                            lambda model, layer="": "local" if model == self.CLAUDE_NEW else "vendor")
        worker = self._worker(client)
        r = _spawn(client, surface="chat", continue_id=worker, model=self.CLAUDE_NEW)
        assert r.status_code == 400
        assert "keeps its model provider" in r.json()["detail"]
        assert task_store.get_chat(worker)["model"] == self.CLAUDE_OLD
        assert route._provider_change_blocker({"model": ""}, "claude-code-cli", self.CLAUDE_NEW) == ""

    def test_refused_while_the_worker_is_mid_turn_before_any_steer(
            self, client, monkeypatch):
        # A lane working on THIS caller's run would take a plain follow-up as
        # a steer; a steer cannot change the model, so the call is refused
        # first and nothing reaches the engine.
        from core.events import stream_pump
        from core.session import session_delivery
        from services.scheduler import lane_steer

        worker = self._worker(client)
        sid = task_store.get_chat(worker)["session_id"]
        task_store.create_dynamic_task(
            "dyn-mid1", AGENT, "lane", "do the work", "cli", "delegate",
            None, None, None, 3600, "user-alice",
            on_complete_agent=AGENT, on_complete_prompt="report",
            on_complete_session_id=PARENT_SESSION,
            on_complete_chat_id=client.parent_chat_id,
        )
        task_store.create_run("run-mid1", "dyn-mid1", AGENT, "manual", None,
                              "do the work", task_type="delegate", scope="user", created_by="user-alice")
        set_status("run-mid1", status="running",
                   session_id=sid, chat_id=worker)
        steers: list = []

        class _Caps:
            class behaviour:
                supports_steer = True

        class _Layer:
            def capabilities_for(self, s):
                return _Caps()

            async def steer(self, s, text):
                steers.append(text)
                return True

        async def _chat_layer(chat):
            return _Layer()
        monkeypatch.setattr(session_delivery, "chat_layer", _chat_layer)
        monkeypatch.setattr(lane_steer, "running_delegate_run",
                            lambda cid: task_store.get_run("run-mid1"))

        class _Pump:
            session_id = sid
            is_done = False
            source_type = "task"
        stream_pump._active_pumps[worker] = _Pump()
        try:
            r = _spawn(client, surface="chat", continue_id=worker,
                       model=self.CLAUDE_NEW, prompt="also X")
        finally:
            stream_pump._active_pumps.pop(worker, None)
        assert r.status_code == 409
        assert "wait for the worker's result" in r.json()["detail"].lower()
        assert steers == []
        assert client.fired == []
        assert task_store.get_chat(worker)["model"] == self.CLAUDE_OLD
        assert task_store.get_chat_messages(worker) == []

        # The pump gone but the run still running (its delivery phase, a
        # spawn window): still mid-turn.
        r = _spawn(client, surface="chat", continue_id=worker, model=self.CLAUDE_NEW)
        assert r.status_code == 409
        assert client.fired == []

    def test_refused_while_a_follow_up_of_the_worker_still_waits(self, client):
        # An earlier follow-up waits at the lane gate with no turn on the
        # chat: it would run on the old model while the row names the new.
        worker = self._worker(client)
        task_store.create_dynamic_task(
            "dyn-wait1", AGENT, "lane", "first", "cli", "delegate",
            None, None, None, 3600, "user-alice", target_chat_id=worker)
        task_store.create_run("run-wait1", "dyn-wait1", AGENT, "manual", None, "first",
                              task_type="delegate", scope="user", created_by="user-alice")
        r = _spawn(client, surface="chat", continue_id=worker, model=self.CLAUDE_NEW)
        assert r.status_code == 409
        assert r.json()["detail"].startswith("The worker is still working")
        assert client.fired == []
        assert task_store.get_chat(worker)["model"] == self.CLAUDE_OLD
        assert self._frames_of(worker) == []

    def test_refused_while_the_worker_still_owes_a_report(self, client):
        # The worker's run ended and its report is still owed: a round queued
        # ahead of the change would run on the old model.
        from services.scheduler import lanes
        worker = self._worker(client)
        lanes.hold_report(worker)
        try:
            r = _spawn(client, surface="chat", continue_id=worker, model=self.CLAUDE_NEW)
        finally:
            lanes.release_report(worker)
        assert r.status_code == 409
        assert r.json()["detail"].startswith("The worker is still working")
        assert client.fired == []
        assert task_store.get_chat(worker)["model"] == self.CLAUDE_OLD

    def test_refused_when_the_round_would_drive_a_live_terminal(
            self, client, monkeypatch):
        from core.session import interactive_session
        worker = self._worker(client)
        term = _LiveTerminal(worker, task_store.get_chat(worker)["session_id"])
        monkeypatch.setitem(interactive_session._sessions, term.session_id, term)
        r = _spawn(client, surface="chat", continue_id=worker, model=self.CLAUDE_NEW)
        assert r.status_code == 409
        detail = r.json()["detail"]
        assert "terminal" in detail and "without a model" in detail
        assert term.queued == []
        assert client.fired == []
        assert task_store.get_chat(worker)["model"] == self.CLAUDE_OLD

    def test_the_current_model_is_a_no_op(self, client):
        worker = self._worker(client)
        r = _spawn(client, surface="chat", continue_id=worker, model=self.CLAUDE_OLD)
        assert r.status_code == 200
        task = client.fired[0]["task"]
        assert task.override_model == self.CLAUDE_OLD
        assert task.respawn_for_model is False
        assert self._frames_of(worker) == []

    def _codex_worker(self, client, monkeypatch, model):
        from storage.billing import subscription_store
        agent_store.update_agent(AGENT, execution_paths='["codex-cli"]')
        rows = [{"model_id": m, "enabled": True, "layer": "codex-cli"} for m in (self.CODEX, "gpt-6.3-astra")]
        monkeypatch.setattr(subscription_store, "list_models",
                            lambda layer=None, **kw: rows if layer in (None, "codex-cli") else [])
        return self._worker(client, model=model, path="codex-cli")

    def test_a_retired_model_moves_the_worker_to_the_model_it_runs_today(self, client, monkeypatch):
        worker = self._codex_worker(client, monkeypatch, self.CODEX)
        r = _spawn(client, surface="chat", continue_id=worker, model="gpt-6.9-astra")
        assert r.status_code == 400 and client.fired == []
        assert task_store.get_chat(worker)["model"] == self.CODEX
        r = _spawn(client, surface="chat", continue_id=worker, model="gpt-6.2-astra")
        assert r.status_code == 200, r.text
        task = client.fired[0]["task"]
        assert task.override_model == "gpt-6.3-astra" and task.respawn_for_model is True
        assert task_store.get_chat(worker)["model"] == "gpt-6.3-astra"
        assert task_store.get_dynamic_task(task.id)["override_model"] == "gpt-6.3-astra"
        assert self._frames_of(worker) == [{"type": "model_changed", "model": "gpt-6.3-astra",
                                           "chat_id": worker}]

    def test_a_retired_model_the_worker_already_runs_as_its_successor_is_no_change(
            self, client, monkeypatch):
        worker = self._codex_worker(client, monkeypatch, "gpt-6.3-astra")
        r = _spawn(client, surface="chat", continue_id=worker, model="gpt-6.2-astra")
        assert r.status_code == 200, r.text
        task = client.fired[0]["task"]
        assert task.override_model == "gpt-6.3-astra" and task.respawn_for_model is False
        assert self._frames_of(worker) == []

    def test_an_unpinned_task_run_chat_takes_the_model(self, client):
        # A task-surface lane's chat may carry no model pin: any model the
        # agent's layer serves applies.
        prior_sid = str(uuid.uuid4())
        task_store.create_chat("task-run-mc1", "user-alice", AGENT, "auto",
                               origin="delegated", title="old lane")
        task_store.update_chat("task-run-mc1", session_id=prior_sid)
        r = _spawn(client, continue_id="task-run-mc1", model=self.CLAUDE_NEW)
        assert r.status_code == 200
        task = client.fired[0]["task"]
        assert task.override_model == self.CLAUDE_NEW
        assert task.respawn_for_model is True
        assert task_store.get_chat("task-run-mc1")["model"] == self.CLAUDE_NEW


class TestAdoptProject:
    """POST /v1/delegation/adopt — takeover stamping for board/handoff pickups."""

    def _mk_project(self, project_id="proj-x", owner="user-alice"):
        lane = str(uuid.uuid4())
        task_store.create_chat(lane, owner, AGENT, "auto", origin="delegated",
                               project_id=project_id, delegate_role="worker",
                               title="old lane")
        return lane

    def test_adopt_stamps_caller_chat_and_broadcasts(self, client, monkeypatch):
        frames: list[tuple[str, dict]] = []
        set_state(monkeypatch, "broadcast_chat_frame", lambda cid, frame: frames.append((cid, frame)))
        lane = self._mk_project()
        r = client.post("/v1/delegation/adopt", json={"project_id": "proj-x"})
        assert r.status_code == 200
        data = r.json()
        assert data["chat_id"] == client.parent_chat_id
        assert [row["id"] for row in data["lanes"]] == [lane]
        chat = task_store.get_chat(client.parent_chat_id)
        assert chat["delegate_role"] == "orchestrator"
        assert chat["project_id"] == "proj-x"
        assert frames == [(client.parent_chat_id,
                           {"type": "chat_meta",
                            "chat_id": client.parent_chat_id,
                            "delegate_role": "orchestrator",
                            "project_id": "proj-x"})]

    def test_adopt_is_idempotent(self, client):
        self._mk_project()
        assert client.post("/v1/delegation/adopt",
                           json={"project_id": "proj-x"}).status_code == 200
        assert client.post("/v1/delegation/adopt",
                           json={"project_id": "proj-x"}).status_code == 200

    def test_adopt_unknown_project_404(self, client):
        r = client.post("/v1/delegation/adopt", json={"project_id": "nope"})
        assert r.status_code == 404

    def test_adopt_foreign_project_404(self, client):
        # Same slug, different owner pool — invisible, so not adoptable.
        self._mk_project(owner="user-bob")
        r = client.post("/v1/delegation/adopt", json={"project_id": "proj-x"})
        assert r.status_code == 404

    def test_adopt_needs_session_bound_chat(self, client):
        self._mk_project()
        client.app_ref.state.user = _cookie_user()
        r = client.post("/v1/delegation/adopt", json={"project_id": "proj-x"})
        assert r.status_code == 400

    def test_adopt_rejects_bad_slug(self, client):
        r = client.post("/v1/delegation/adopt", json={"project_id": "Not A Slug!"})
        assert r.status_code == 400


class _LiveTerminal:
    """A live interactive session on a lane chat, as find_live_for_chat sees
    it, recording the prompts queued on it."""

    def __init__(self, chat_id: str, session_id: str, warmer: str = "user-alice"):
        self.chat_id = chat_id
        self.session_id = session_id
        self.alive = True
        self.created_at = 1.0
        self.queued: list[dict] = []
        self.warmer = warmer

    def may_drive(self, sender_sub: str) -> bool:
        return not sender_sub or sender_sub == self.warmer

    def queue_prompt(self, text, source, **context):
        item = {"text": text, "source": source, **context}
        self.queued.append(item)
        return item


class TestContinueOntoALiveTerminal:
    """No pump, a live interactive terminal on the lane: a follow-up onto a
    round working for THIS caller goes into the terminal (that round's
    report covers it, no second run); for another caller a run queues."""

    def _lane(self, client, chat_id: str, run_id: str, *, callback_chat: str):
        sid = str(uuid.uuid4())
        task_store.create_chat(chat_id, "user-alice", AGENT, "auto",
                               origin="delegated", title="terminal lane",
                               execution_mode="interactive")
        task_store.update_chat(chat_id, session_id=sid)
        task_store.create_dynamic_task(
            f"dyn-{run_id}", AGENT, "terminal lane", "do the work", "cli", "delegate",
            None, None, None, 3600, "user-alice",
            on_complete_agent=AGENT, on_complete_prompt="report",
            on_complete_session_id=PARENT_SESSION,
            on_complete_chat_id=callback_chat,
        )
        task_store.create_run(run_id, f"dyn-{run_id}", AGENT, "manual", None,
                              "do the work", task_type="delegate")
        set_status(run_id, status="running", session_id=sid, chat_id=chat_id)
        return _LiveTerminal(chat_id, sid)

    def test_a_working_round_for_this_caller_takes_the_prompt(self, client, monkeypatch):
        from core.session import interactive_session
        from services.scheduler import lane_steer
        term = self._lane(client, "task-run-term1", "run-term1",
                          callback_chat=client.parent_chat_id)
        monkeypatch.setitem(interactive_session._sessions, term.session_id, term)
        monkeypatch.setattr(lane_steer, "running_delegate_run",
                            lambda cid: task_store.get_run("run-term1"))
        r = _spawn(client, continue_id="task-run-term1", prompt="also T")
        assert r.status_code == 200
        data = r.json()
        assert data["steered"] is True and data["run_id"] == "run-term1"
        assert client.fired == []                           # no second run
        assert [(q["text"], q["source"], q["steer"]) for q in term.queued] == [
            ("also T", "delegate_continue", True)]
        assert term.queued[0]["chat_id"] == "task-run-term1"
        # Nothing persisted before the paste: the row is written from the
        # injection, with the delegating agent's meta, and the item is noted
        # so the transcript tailer skips the journaled copy.
        assert task_store.get_chat_messages("task-run-term1") == []
        [item] = term.queued
        assert item["note"] is True
        import asyncio
        import json as _json

        async def _inject():
            item["on_injected"]()
            await asyncio.sleep(0.3)
        asyncio.run(_inject())
        [row] = task_store.get_chat_messages("task-run-term1")
        assert row["role"] == "user" and row["content"] == "also T"
        assert _json.loads(row["event_data"])["badge"] == "delegated by"
        assert _json.loads(row["event_data"])["agent_slug"] == AGENT

    def test_a_round_for_another_caller_queues_a_run(self, client, monkeypatch):
        from core.session import interactive_session
        from services.scheduler import lane_steer
        term = self._lane(client, "task-run-term2", "run-term2", callback_chat="other-chat")
        monkeypatch.setitem(interactive_session._sessions, term.session_id, term)
        monkeypatch.setattr(lane_steer, "running_delegate_run",
                            lambda cid: task_store.get_run("run-term2"))
        r = _spawn(client, continue_id="task-run-term2", prompt="also U")
        assert r.status_code == 200
        assert "steered" not in r.json()
        assert term.queued == [] and len(client.fired) == 1

    def test_a_dead_terminal_queues_a_run(self, client, monkeypatch):
        from core.session import interactive_session
        from services.scheduler import lane_steer
        term = self._lane(client, "task-run-term3", "run-term3",
                          callback_chat=client.parent_chat_id)
        term.alive = False
        monkeypatch.setitem(interactive_session._sessions, term.session_id, term)
        monkeypatch.setattr(lane_steer, "running_delegate_run",
                            lambda cid: task_store.get_run("run-term3"))
        r = _spawn(client, continue_id="task-run-term3", prompt="also V")
        assert r.status_code == 200
        assert "steered" not in r.json()
        assert term.queued == [] and len(client.fired) == 1


class TestSpawnMachine:
    """``machine`` on a fresh spawn: validated after the scope clamp, for the
    delegating person on the worker agent (nobody for an agent-scope worker),
    carried on the worker's task; ignored on continue_id, with no error."""

    @pytest.fixture
    def machines(self, client, monkeypatch):
        from services.remote import remote_status
        from storage import remote_store
        remote_store.create_remote_machine("m-alice", "alice-laptop", "user-alice", pairing_scope="user")
        remote_store.create_remote_machine("m-bob", "bob-laptop", "user-bob", pairing_scope="user")
        monkeypatch.setattr(remote_status, "get_live_machine_status", lambda mid, machine=None: {
            "state": "online", "last_heartbeat_age_s": 1, "last_seen_iso": "", "reachable": True})

    def test_the_delegating_persons_own_machine_rides_the_worker(self, client, machines):
        r = _spawn(client, machine="alice-laptop")
        assert r.status_code == 200, r.text
        assert client.fired[0]["task"].target_machine == "m-alice"
        assert task_store.get_dynamic_task(r.json()["task_id"])["target_machine"] == "m-alice"
        r = _spawn(client, machine="default")
        assert r.status_code == 200 and client.fired[-1]["task"].target_machine == ""

    def test_someone_elses_machine_is_refused_before_any_row(self, client, machines):
        r = _spawn(client, surface="chat", machine="bob-laptop")
        assert r.status_code == 400
        assert "is not a machine this work can run on" in r.json()["detail"]
        assert client.fired == []
        assert task_store.list_dynamic_tasks(enabled_only=False) == []

    def test_validated_after_the_clamp(self, client, machines):
        """A Shared-only worker runs agent-scoped (the clamp), with no
        person: even the delegating person's own machine is refused."""
        agent_store.create_agent("shared-only", "SO", collaborative=False, default_scope="agent")
        agent_store.set_delegation_targets(AGENT, ["shared-only"])
        caller = _session_user()
        caller.agents.append("shared-only")
        caller.agent_roles["shared-only"] = "editor"
        client.app_ref.state.user = caller
        r = _spawn(client, agent="shared-only", scope="user", machine="alice-laptop")
        assert r.status_code == 400
        assert client.fired == []

    def test_a_caller_without_a_person_names_only_the_default(self, client, machines):
        from auth import roles
        client.app_ref.state.user = UserContext(
            sub="session:nouser", email="", name="", role=roles.SERVICE, is_api_key=True,
            session_id=PARENT_SESSION, agent=AGENT)
        r = _spawn(client, scope="agent", machine="alice-laptop")
        assert r.status_code == 400
        assert r.json()["detail"].startswith("Only a person can pick a machine")
        assert _spawn(client, scope="agent", machine="default").status_code == 200

    def _shared_only(self, client, sub="user-alice"):
        if not agent_store.agent_exists("shared-only"):
            agent_store.create_agent("shared-only", "SO", collaborative=False, default_scope="agent")
        agent_store.set_delegation_targets(AGENT, ["shared-only"])
        task_store.upsert_user(sub, f"{sub}@test.com", sub.split("-")[-1].title(), "member")
        # Stored too: a worker's round reads its delegator's tier from the
        # store (``task_config_builder.worker_machine_owner``).
        from storage.identity import db_users
        db_users.add_user_agent(sub, "shared-only", "editor", "user-admin")
        caller = _session_user(sub=sub)
        caller.agents.append("shared-only")
        caller.agent_roles["shared-only"] = "editor"
        client.app_ref.state.user = caller

    def test_a_chat_worker_runs_on_its_delegators_own_computer_as_the_agent(self, client, machines):
        """A chat worker of a Shared-only agent runs as the agent, and may
        still name the delegating person's own computer (never another's);
        a background worker keeps the rule above."""
        self._shared_only(client)
        r = _spawn(client, agent="shared-only", surface="chat", machine="alice-laptop")
        assert r.status_code == 200, r.text
        assert r.json()["scope"] == "agent"
        assert client.fired[0]["task"].target_machine == "m-alice"
        # The chat sits on that computer from the spawn: a first round that
        # finds it offline leaves the chat there.
        chat = task_store.get_chat(r.json()["chat_id"])
        assert chat["execution_target"] == "m-alice"
        r = _spawn(client, agent="shared-only", surface="chat", machine="bob-laptop")
        assert r.status_code == 400
        r = _spawn(client, agent="shared-only", surface="task", machine="alice-laptop")
        assert r.status_code == 400

    def test_a_chat_lane_takes_its_delegators_engine_wherever_it_runs(self, client, machines, monkeypatch):
        """A chat lane on a Shared-only agent spends its delegator's accounts
        (``core/config/spender.py``), on their own computer and on the
        platform alike, so its row carries the delegator's engine, as their
        own chat there would."""
        from services.engines import engine_resolution as er
        from storage.billing import subscription_store
        monkeypatch.setattr(subscription_store, "list_models",
                            lambda layer=None: [{"model_id": "claude-opus-5-5", "enabled": True}])
        asked: list[str] = []

        def _resolve(agent, sub):
            asked.append(sub)
            return er.Resolution("direct-llm", "hosted-mini", er.REASON_OWN,
                                 ("claude-code-cli", "direct-llm"), ("direct-llm",), {})
        monkeypatch.setattr(er, "resolve_session_engine", _resolve)
        self._shared_only(client)
        r = _spawn(client, agent="shared-only", surface="chat", machine="alice-laptop")
        assert r.status_code == 200, r.text
        chat = task_store.get_chat(r.json()["chat_id"])
        assert (chat["execution_path"], chat["model"]) == ("direct-llm", "hosted-mini")
        assert asked == ["user-alice"]
        r = _spawn(client, agent="shared-only", surface="chat")
        chat = task_store.get_chat(r.json()["chat_id"])
        assert (chat["execution_path"], chat["model"]) == ("direct-llm", "hosted-mini")
        assert asked == ["user-alice", "user-alice"]

    def test_an_agent_scope_chat_worker_on_a_shared_agent_too(self, client, machines):
        task_store.upsert_user("user-alice", "alice@test.com", "Alice", "member")
        r = _spawn(client, scope="agent", surface="chat", machine="alice-laptop")
        assert r.status_code == 200, r.text
        assert client.fired[0]["task"].target_machine == "m-alice"
        assert _spawn(client, scope="agent", surface="task", machine="alice-laptop").status_code == 400

    def _worker_on(self, client, machine: str, *, owner: str) -> str:
        wid = str(uuid.uuid4())
        task_store.create_chat(wid, owner, "shared-only", "auto", origin="delegated",
                               parent_chat_id=client.parent_chat_id, delegate_role="worker")
        task_store.update_chat(wid, session_id=str(uuid.uuid4()), execution_target=machine)
        return wid

    def test_a_continue_keeps_the_computer_for_its_owner_only(self, client, machines):
        self._shared_only(client)
        wid = self._worker_on(client, "m-alice", owner="agent::shared-only")
        r = _spawn(client, agent="shared-only", continue_id=wid, prompt="more")
        assert r.status_code == 200, r.text
        assert client.fired[-1]["task"].target_machine == "m-alice"
        # A teammate's continue of the same pooled worker would start fresh
        # elsewhere, its memory left on Alice's computer: it is told instead.
        self._shared_only_teammate(client)
        r = _spawn(client, agent="shared-only", continue_id=wid, prompt="more")
        assert r.status_code == 409
        assert r.json()["detail"] == ("This chat runs on alice-laptop, which this work can't use. "
                                      "Move the chat, then continue it.")

    def test_a_continue_follows_its_worker_to_an_admin_machine(self, client, machines):
        """A lane delegated to an admin machine continues there, not on the
        agent's default (where its conversation is not)."""
        from storage import remote_store
        remote_store.create_remote_machine("m-srv", "mac-mini", "user-admin", pairing_scope="admin")
        wid = str(uuid.uuid4())
        task_store.create_chat(wid, "user-alice", AGENT, "auto", origin="delegated",
                               parent_chat_id=client.parent_chat_id, delegate_role="worker")
        task_store.update_chat(wid, session_id=str(uuid.uuid4()), execution_target="m-srv")
        r = _spawn(client, continue_id=wid, prompt="more", scope="agent")
        assert r.status_code == 200, r.text
        assert client.fired[-1]["task"].target_machine == "m-srv"

    def test_a_continue_of_a_lane_moved_to_the_platform_stays_there(self, client, machines):
        """``local`` is also the column's default: the platform is the
        place only while it holds the session's file."""
        import config
        from core import layout
        from storage import remote_store
        remote_store.create_remote_machine("m-srv", "mac-mini", "user-admin", pairing_scope="admin")
        remote_store.set_agent_remote_target(AGENT, "m-srv", "user-admin")
        sid = str(uuid.uuid4())
        wid = str(uuid.uuid4())
        task_store.create_chat(wid, "user-alice", AGENT, "auto", origin="delegated",
                               parent_chat_id=client.parent_chat_id, delegate_role="worker")
        task_store.update_chat(wid, session_id=sid, execution_target="local")
        r = _spawn(client, continue_id=wid, prompt="more", scope="agent")
        assert r.status_code == 200, r.text
        assert client.fired[-1]["task"].target_machine == ""        # never ran here
        home = Path(config.AGENTS_DIR) / AGENT / layout.scope_root("")
        (home / ".claude" / "projects" / "k").mkdir(parents=True, exist_ok=True)
        (home / ".claude" / "projects" / "k" / f"{sid}.jsonl").write_text("{}\n")
        r = _spawn(client, continue_id=wid, prompt="more", scope="agent")
        assert r.status_code == 200, r.text
        assert client.fired[-1]["task"].target_machine == "local"

    def _shared_only_teammate(self, client):
        task_store.upsert_user("user-bob", "bob@test.com", "Bob", "member")
        task_store.add_user_agent("user-bob", "shared-only", "editor", "test")
        bob = _session_user(sub="user-bob")
        bob.agents.append("shared-only")
        bob.agent_roles["shared-only"] = "editor"
        client.app_ref.state.user = bob

    def test_a_teammate_neither_continues_nor_steers_a_worker_live_on_a_persons_computer(
            self, client, machines, monkeypatch):
        from services.remote import chat_move
        from services.scheduler import lane_steer
        self._shared_only(client)
        wid = self._worker_on(client, "m-alice", owner="agent::shared-only")
        monkeypatch.setattr(chat_move, "_session_live", lambda chat: True)
        steered: list = []

        async def _steer(*a, **kw):
            steered.append(a)
            return None
        monkeypatch.setattr(lane_steer, "try_steer_continue", _steer)
        self._shared_only_teammate(client)
        r = _spawn(client, agent="shared-only", continue_id=wid, prompt="take over")
        from services.remote import chat_targets
        assert r.status_code == 409
        assert r.json()["detail"] == (
            f"This chat is running on {chat_targets.owner_name('user-alice')}'s computer.")
        assert steered == [] and client.fired == []
        # Its owner continues it there.
        self._shared_only(client)
        r = _spawn(client, agent="shared-only", continue_id=wid, prompt="go on")
        assert r.status_code == 200, r.text
        assert client.fired[-1]["task"].target_machine == "m-alice"

    def test_the_dashboard_refuses_a_teammates_frames_on_that_worker(self, client, machines, monkeypatch):
        """Every frame that drives a chat (a send, Stop, a prompt answer, the
        terminal's keys) asks ``drive_refusal`` first: on the worker live on
        Alice's computer it refuses Bob and lets Alice through."""
        import asyncio as _asyncio
        from types import SimpleNamespace

        from services.remote import chat_move
        from ws import dashboard_chat_move
        self._shared_only(client)
        task_store.upsert_user("user-bob", "bob@test.com", "Bob", "member")
        wid = self._worker_on(client, "m-alice", owner="agent::shared-only")
        monkeypatch.setattr(chat_move, "_session_live", lambda chat: True)
        dashboard_chat_move._lock_cache.clear()
        from auth.providers import UserContext

        def _on(sub):
            viewer = UserContext(sub=sub, email="", name="", role="member", agents=["shared-only"],
                                 agent_roles={"shared-only": "editor"})
            return SimpleNamespace(user_sub=sub, _viewer_context=lambda: viewer)
        bob, alice = _on("user-bob"), _on("user-alice")
        from services.remote import chat_targets
        assert _asyncio.run(dashboard_chat_move.drive_refusal(bob, wid)) == (
            f"This chat is running on {chat_targets.owner_name('user-alice')}'s computer.")
        assert _asyncio.run(dashboard_chat_move.drive_refusal(alice, wid)) == ""
        dashboard_chat_move._lock_cache.clear()

    def test_a_continue_waits_out_a_move_of_its_chat(self, client, machines, monkeypatch):
        """A continue sent while its chat moves would resume the session where
        it was: the caller is told to continue once the move ended."""
        from services.remote import chat_move
        wid = str(uuid.uuid4())
        task_store.create_chat(wid, "user-alice", AGENT, "auto", origin="delegated",
                               parent_chat_id=client.parent_chat_id, delegate_role="worker")
        task_store.update_chat(wid, session_id=str(uuid.uuid4()), execution_target="m-alice")
        monkeypatch.setitem(chat_move._running, wid,
                            chat_move._Job("mv-1", wid, "Bob laptop", "m-bob"))
        r = _spawn(client, continue_id=wid, prompt="more")
        assert r.status_code == 409
        assert r.json()["detail"] == ("This chat is moving to Bob laptop. Continue it when the "
                                      "move ends.")
        assert client.fired == []
        chat_move._running.pop(wid)
        assert _spawn(client, continue_id=wid, prompt="more").status_code == 200

    def test_a_continue_ignores_the_machine(self, client, machines):
        prior_sid = str(uuid.uuid4())
        task_store.create_chat("task-run-old9", "user-alice", AGENT, "auto",
                               origin="delegated", title="old lane")
        task_store.update_chat("task-run-old9", session_id=prior_sid)
        r = _spawn(client, continue_id="task-run-old9", machine="bob-laptop")
        assert r.status_code == 200, r.text
        assert client.fired[0]["task"].target_machine == ""


class TestFollowUpsAtTheCap:
    """The parallel cap counts a continue that starts work. A follow-up
    behind a live run of the lane, pump or not, never counts: that run holds
    the lane's place. Behind a report still owed or a turn of no run, the
    follow-up waits and counts."""

    @pytest.fixture(autouse=True)
    def _at_the_cap(self, client):
        mcp_store.set_mcp_config_values("delegation-mcp", {"MAX_PARALLEL_SPAWNS": "1"})

    @staticmethod
    def _lane(client, chat_id, *, report_to=None, running=True):
        """A task-run worker chat of Alice's; with ``running`` its delegate
        run is RUNNING on it (and fills Alice's one slot)."""
        sid = str(uuid.uuid4())
        task_store.create_chat(chat_id, "user-alice", AGENT, "auto",
                               origin="delegated", title="lane", model="claude-opus-5-5")
        task_store.update_chat(chat_id, session_id=sid)
        if running:
            task_store.create_dynamic_task(
                f"dyn-{chat_id}", AGENT, "lane", "do the work", "cli", "delegate",
                None, None, None, 3600, "user-alice",
                on_complete_agent=AGENT, on_complete_prompt="report",
                on_complete_session_id=PARENT_SESSION,
                on_complete_chat_id=report_to or client.parent_chat_id,
            )
            task_store.create_run(f"run-{chat_id}", f"dyn-{chat_id}", AGENT, "manual", None,
                                  "do the work", task_type="delegate", scope="user",
                                  created_by="user-alice")
            set_status(f"run-{chat_id}", status="running", session_id=sid,
                       chat_id=chat_id)
        return sid

    @staticmethod
    def _other_lane_running():
        task_store.create_run(f"run-{uuid.uuid4().hex[:8]}", "dyn-elsewhere", AGENT, "manual",
                              None, "work", task_type="delegate", scope="user",
                              created_by="user-alice")

    @staticmethod
    def _pump(monkeypatch, chat_id, sid, *, kind="task", steers=True):
        from core.events import stream_pump
        from core.session import session_delivery

        steered: list = []

        class _Pump:
            session_id = sid
            is_done = False
            source_type = kind

            def record_steer(self, qi, **kw):
                return True

        class _Caps:
            class behaviour:
                supports_steer = steers

        class _Layer:
            def capabilities_for(self, s):
                return _Caps()

            async def steer(self, s, text):
                steered.append(text)
                return True

        async def _chat_layer(chat):
            return _Layer()
        monkeypatch.setattr(session_delivery, "chat_layer", _chat_layer)
        monkeypatch.setitem(stream_pump._active_pumps, chat_id, _Pump())
        return steered

    @staticmethod
    def _untouched(client, n_tasks=0):
        assert client.fired == []
        assert len(task_store.list_dynamic_tasks(AGENT)) == n_tasks
        assert (task_store.get_chat(client.parent_chat_id) or {}).get("delegate_role") in (None, "")

    def test_a_follow_up_to_a_working_lane_steers_through_the_cap(self, client, monkeypatch):
        sid = self._lane(client, "task-run-busy1")
        steered = self._pump(monkeypatch, "task-run-busy1", sid)
        assert task_store.count_active_delegate_runs("user-alice") == 1
        r = _spawn(client, continue_id="task-run-busy1", prompt="also X")
        assert r.status_code == 200, r.text
        assert r.json()["steered"] is True and r.json()["run_id"] == "run-task-run-busy1"
        assert steered == ["also X"] and client.fired == []

    def test_a_continue_on_an_idle_worker_is_refused_before_any_write(self, client):
        self._lane(client, "task-run-idle1", running=False)
        self._other_lane_running()
        r = _spawn(client, continue_id="task-run-idle1", prompt="next round")
        assert r.status_code == 403 and "Delegation limit reached" in r.json()["detail"]
        self._untouched(client)

    def test_a_follow_up_behind_a_persons_turn_counts_and_one_behind_its_run_does_not(
            self, client, monkeypatch):
        # A person's own turn on the worker chat, no run of the lane: the
        # steer is not for it, and the follow-up's run, waiting behind that
        # turn, is the lane's one. It counts: at the cap it is refused.
        sid = self._lane(client, "task-run-person1", running=False)
        steered = self._pump(monkeypatch, "task-run-person1", sid, kind="chat")
        self._other_lane_running()
        r = _spawn(client, continue_id="task-run-person1", prompt="when you are done, X")
        assert r.status_code == 403 and "Delegation limit reached" in r.json()["detail"]
        assert steered == []
        self._untouched(client)
        # With room it goes; a second one while the first's run waits waits
        # behind that run, uncounted: the lane's rounds run one after another.
        mcp_store.set_mcp_config_values("delegation-mcp", {"MAX_PARALLEL_SPAWNS": "2"})
        r = _spawn(client, continue_id="task-run-person1", prompt="when you are done, X")
        assert r.status_code == 200, r.text
        assert "steered" not in r.json() and steered == [] and len(client.fired) == 1
        queued = client.fired[0]["task"]
        assert queued.target_chat_id == "task-run-person1"
        # The fire is stubbed: the run row the runner would have made.
        task_store.create_run("run-queued1", queued.id, AGENT, "manual", None, "X",
                              task_type="delegate", scope="user", created_by="user-alice")
        assert task_store.live_delegate_run_ids_for_chat("task-run-person1") == ["run-queued1"]
        assert task_store.count_active_delegate_runs("user-alice") == 2
        r = _spawn(client, continue_id="task-run-person1", prompt="and Y")
        assert r.status_code == 200, r.text
        assert len(client.fired) == 2

    def test_a_refused_steer_behind_the_lanes_own_run_waits_uncounted(self, client, monkeypatch):
        # The lane's own run fills the one slot and its engine takes no
        # steer (a parked card, an older machine): the follow-up waits
        # behind that run, uncounted.
        sid = self._lane(client, "task-run-busy4")
        steered = self._pump(monkeypatch, "task-run-busy4", sid, steers=False)
        assert task_store.count_active_delegate_runs("user-alice") == 1
        r = _spawn(client, continue_id="task-run-busy4", prompt="also X")
        assert r.status_code == 200, r.text
        assert "steered" not in r.json() and steered == [] and len(client.fired) == 1

    def test_the_spawn_window_waits_uncounted(self, client):
        # A RUNNING run and no pump yet (starting, or delivering): the
        # queued run waits behind it at the lane gate.
        self._lane(client, "task-run-start1")
        r = _spawn(client, continue_id="task-run-start1", prompt="also X")
        assert r.status_code == 200, r.text
        assert len(client.fired) == 1

    def test_a_follow_up_behind_a_round_that_waits_for_its_slot_waits_uncounted(self, client):
        # The lane's earlier round is pending (its slot, the lane gate): no
        # pump and no RUNNING run, and the follow-up waits behind it.
        self._lane(client, "task-run-slot1", running=False)
        task_store.create_dynamic_task(
            "dyn-slot1", AGENT, "lane", "first", "cli", "delegate",
            None, None, None, 3600, "user-alice", target_chat_id="task-run-slot1")
        task_store.create_run("run-slot1", "dyn-slot1", AGENT, "manual", None, "first",
                              task_type="delegate", scope="user", created_by="user-alice")
        assert task_store.count_active_delegate_runs("user-alice") == 1
        r = _spawn(client, continue_id="task-run-slot1", prompt="and then X")
        assert r.status_code == 200, r.text
        assert len(client.fired) == 1

    def test_a_follow_up_behind_a_report_still_owed_counts(self, client):
        # Lane A's run ended and its report is still being collected (a
        # Stop's settle): no run holds A's place in the count. A fresh
        # spawn B takes the one slot, and a follow-up to A is refused with
        # the cap's words: its run would be a worker above the cap.
        from services.scheduler import lanes
        self._lane(client, "task-run-owes1", running=False)
        lanes.hold_report("task-run-owes1")
        try:
            r = _spawn(client, name="Lane B")
            assert r.status_code == 200, r.text
            # The fire is stubbed: the run row the runner would have made.
            task_store.create_run("run-b1", client.fired[0]["task"].id, AGENT, "manual", None,
                                  "do the work", task_type="delegate", scope="user",
                                  created_by="user-alice")
            r = _spawn(client, continue_id="task-run-owes1", prompt="also X")
        finally:
            lanes.release_report("task-run-owes1")
        assert r.status_code == 403 and r.json()["detail"].startswith(
            "Delegation limit reached: 1 worker(s) already active (max 1).")
        assert len(client.fired) == 1

    def test_a_follow_up_whose_lanes_run_ended_as_it_arrived_counts(self, client, monkeypatch):
        # A live run of the lane at the first read, ended by the time the
        # follow-up's run would queue: it starts new work.
        from api.tasks import delegation as delegation_api
        self._lane(client, "task-run-done1")
        self._other_lane_running()
        reads = iter([True, False])

        async def _holds(chat):
            return next(reads)
        monkeypatch.setattr(delegation_api, "_run_holds_place", _holds)
        r = _spawn(client, continue_id="task-run-done1", prompt="also X")
        assert r.status_code == 403 and "Delegation limit reached" in r.json()["detail"]
        assert r.json()["detail"].endswith(
            "This follow-up counts: the worker finished its work as this follow-up arrived, so it starts new work.")
        self._untouched(client, n_tasks=1)

    def test_a_model_change_on_a_working_lane_counts(self, client, monkeypatch):
        sid = self._lane(client, "task-run-busy2")
        steered = self._pump(monkeypatch, "task-run-busy2", sid)
        r = _spawn(client, continue_id="task-run-busy2", prompt="also X", model="claude-sonnet-5-5")
        assert r.status_code == 403 and "Delegation limit reached" in r.json()["detail"]
        assert steered == [] and client.fired == []
        assert task_store.get_chat("task-run-busy2")["model"] == "claude-opus-5-5"

    def test_a_zero_limit_refuses_a_follow_up(self, client, monkeypatch):
        mcp_store.set_mcp_config_values("delegation-mcp", {"MAX_PARALLEL_SPAWNS": "0"})
        sid = self._lane(client, "task-run-busy3")
        steered = self._pump(monkeypatch, "task-run-busy3", sid)
        r = _spawn(client, continue_id="task-run-busy3", prompt="also X")
        assert r.status_code == 403 and "limited to 0" in r.json()["detail"]
        assert steered == []

    def test_a_foreign_chat_at_the_cap_gets_the_authority_refusal(self, client):
        task_store.create_chat("task-run-bobs1", "user-bob", AGENT, "auto", origin="delegated")
        self._other_lane_running()
        r = _spawn(client, continue_id="task-run-bobs1", prompt="X")
        assert r.status_code == 403
        assert "is not a worker of this chat" in r.json()["detail"]

    def test_a_fresh_spawn_at_the_cap_is_refused(self, client):
        self._other_lane_running()
        r = _spawn(client)
        assert r.status_code == 403 and "Delegation limit reached" in r.json()["detail"]
        self._untouched(client)

    def test_the_runs_tied_to_a_chat(self, client):
        self._lane(client, "task-run-tied1")
        task_store.create_dynamic_task(
            "dyn-next1", AGENT, "lane", "next", "cli", "delegate",
            None, None, None, 3600, "user-alice", target_chat_id="task-run-tied1")
        task_store.create_run("run-next1", "dyn-next1", AGENT, "manual", None, "next",
                              task_type="delegate", scope="user", created_by="user-alice")
        task_store.create_run("run-done1", "dyn-next1", AGENT, "manual", None, "old",
                              task_type="delegate", scope="user", created_by="user-alice")
        set_status("run-done1", status="completed")
        assert task_store.live_delegate_run_ids_for_chat("task-run-tied1") == [
            "run-next1", "run-task-run-tied1"]
        assert task_store.live_delegate_run_ids_for_chat("task-run-nothing") == []

    def test_the_delegations_reporting_to_a_chat(self, client):
        # The callers' side: a delegate task anchored on the chat with a live
        # run, one entry however many runs, oldest first; an ended run, an
        # anchor elsewhere and another kind of task are never named.
        def task(tid, name, anchor, kind="delegate"):
            task_store.create_dynamic_task(
                tid, AGENT, name, "p", "cli", kind, None, None, None, 3600, "user-alice",
                on_complete_chat_id=anchor)

        def run(rid, tid, status=None):
            task_store.create_run(rid, tid, AGENT, "manual", None, "p",
                                  task_type="delegate", scope="user", created_by="user-alice")
            if status:
                set_status(rid, status=status)

        task("dyn-old1", "first lane", "chat-caller1")
        run("run-old1", "dyn-old1", "running")
        run("run-old1b", "dyn-old1")
        task("dyn-new1", "second lane", "chat-caller1")
        run("run-new1", "dyn-new1")
        task("dyn-done1", "ended lane", "chat-caller1")
        run("run-done1b", "dyn-done1", "completed")
        task("dyn-else1", "other caller", "chat-caller2")
        run("run-else1", "dyn-else1")
        task("dyn-once1", "one-time task", "chat-caller1", kind="one_time")
        run("run-once1", "dyn-once1")
        assert task_store.live_delegations_reporting_to(["chat-caller1", ""]) == [
            {"id": "dyn-old1", "description": "first lane", "agent": AGENT},
            {"id": "dyn-new1", "description": "second lane", "agent": AGENT},
        ]
        assert [d["id"] for d in task_store.live_delegations_reporting_to(
            ["chat-caller1", "chat-caller2"])] == ["dyn-old1", "dyn-new1", "dyn-else1"]
        assert task_store.live_delegations_reporting_to(["chat-nobody"]) == []
        assert task_store.live_delegations_reporting_to([]) == []


class TestTwoSpawnsAtOnce:
    """The cap's count and the run row it guards are one step per creator:
    spawns of one person at the same instant never both take the last slot."""

    @staticmethod
    async def _at_once(client, monkeypatch, *bodies):
        import asyncio

        import httpx

        async def _trigger(task, trigger_type="manual", trigger_source=None,
                           prompt_override=None, trigger_payload=None):
            # The runner's own order: the run row lands a moment after the
            # count, the window two spawns met in.
            await asyncio.sleep(0.05)
            rid = f"run-{uuid.uuid4().hex[:8]}"
            await asyncio.to_thread(
                task_store.create_run, rid, task.id, AGENT, "manual", None, task.prompt,
                task_type="delegate", scope="user", created_by=task.created_by)
            return rid

        monkeypatch.setattr(scheduler, "trigger_task_now", _trigger)
        transport = httpx.ASGITransport(app=client.app_ref)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            async def _post(i, body):
                return await ac.post("/v1/delegation/spawn", json={
                    "name": f"Lane {i}", "prompt": "do the work", "surface": "task",
                    "agent": AGENT, "source_agent": AGENT, "scope": "user", **body})
            return await asyncio.gather(*(_post(i, b) for i, b in enumerate(bodies)))

    @pytest.mark.asyncio
    async def test_one_takes_the_last_slot_and_the_other_is_refused(self, client, monkeypatch):
        mcp_store.set_mcp_config_values("delegation-mcp", {"MAX_PARALLEL_SPAWNS": "1"})
        first, second = await self._at_once(client, monkeypatch, {}, {})
        assert sorted([first.status_code, second.status_code]) == [200, 403]
        refused = first if first.status_code == 403 else second
        assert "Delegation limit reached: 1 worker(s) already active (max 1)" in refused.json()["detail"]
        assert task_store.count_active_delegate_runs("user-alice") == 1

    @pytest.mark.asyncio
    async def test_one_persons_spawns_on_two_agents_share_the_last_slot(self, client, monkeypatch):
        """The cap counts a person's workers on every agent, and its lock is
        keyed by what it counts: her two spawns on two agents at one instant
        never both take the last slot."""
        agent_store.create_agent("pb", "PB", collaborative=True, default_scope="user")
        client.app_ref.state.user = UserContext(
            sub="user-alice", email="alice@test.com", name="Alice", role="member",
            agents=[AGENT, "pb"], agent_roles={AGENT: "editor", "pb": "editor"})
        mcp_store.set_mcp_config_values("delegation-mcp", {"MAX_PARALLEL_SPAWNS": "1"})
        first, second = await self._at_once(
            client, monkeypatch, {}, {"agent": "pb", "source_agent": "pb"})
        assert sorted([first.status_code, second.status_code]) == [200, 403]
        assert task_store.count_active_delegate_runs("user-alice") == 1

    @pytest.mark.asyncio
    async def test_both_go_when_there_is_room(self, client, monkeypatch):
        mcp_store.set_mcp_config_values("delegation-mcp", {"MAX_PARALLEL_SPAWNS": "2"})
        responses = await self._at_once(client, monkeypatch, {}, {})
        assert [r.status_code for r in responses] == [200, 200]
        assert task_store.count_active_delegate_runs("user-alice") == 2

    def test_the_key_is_what_the_cap_counts(self):
        from services.delegation import spawn_authz
        assert spawn_authz.cap_key(_session_user(), target_agent="other") == "user-alice"
        service = UserContext(sub="api-key", email="", name="", role="admin", is_api_key=True)
        assert spawn_authz.cap_key(service, target_agent="pa", x_agent_name="lead") == "lead"
        assert spawn_authz.cap_key(service, target_agent="pa") == "pa"
        agent_session = UserContext(sub="session:s1", email="", name="", role="member",
                                    is_api_key=True, agent="lead")
        assert spawn_authz.cap_key(agent_session, target_agent="pa") == "lead"

    @pytest.mark.asyncio
    async def test_the_lock_is_let_go_however_the_spawn_ends(self):
        import asyncio

        from services.delegation import spawn_authz
        with pytest.raises(RuntimeError):
            async with spawn_authz.cap_held("user-x"):
                raise RuntimeError("refused")
        assert "user-x" not in spawn_authz._cap_locks
        order: list[str] = []

        async def _one(tag):
            async with spawn_authz.cap_held("user-x"):
                order.append(f"in {tag}")
                await asyncio.sleep(0.01)
                order.append(f"out {tag}")

        await asyncio.gather(_one("a"), _one("b"))
        assert order == ["in a", "out a", "in b", "out b"]
        assert spawn_authz._cap_locks == {}


class TestAnAttendedLane:
    """A chat lane is attended only when its person typed the turn that
    delegates it: the spawn stamps ``dynamic_tasks.attended_by_turn`` from
    that turn (the pump's own record of who typed the turn it runs, a
    terminal's line its person sent since the platform last typed into
    it), and a turn nobody typed (a woken turn, a result, a review), a
    turn of another person, no turn at all and a task lane stamp nothing."""

    @staticmethod
    def _turn(client, monkeypatch, typed_by, *, session_id=PARENT_SESSION):
        """The caller's chat runs a turn ``typed_by`` typed on ``session_id``.
        Its pump takes the spawn's badge as a pump does (``event_queue``),
        whether or not the boot's pump callbacks are installed."""
        import asyncio

        from core.events import stream_pump

        class _Pump:
            is_done = False

        pump = _Pump()
        pump.session_id, pump.typed_by = session_id, typed_by
        pump.event_queue = asyncio.Queue()
        monkeypatch.setitem(stream_pump._active_pumps, client.parent_chat_id, pump)

    @staticmethod
    def _stamped(client) -> bool:
        task = client.fired[-1]["task"]
        return bool(task_store.get_dynamic_task(task.id)["attended_by_turn"])

    def test_a_turn_its_person_typed_stamps_the_lane(self, client, monkeypatch):
        self._turn(client, monkeypatch, "user-alice")
        r = _spawn(client, surface="chat")
        assert r.status_code == 200, r.text
        assert self._stamped(client)

    @pytest.mark.parametrize("typed_by", ["", "user-bob"])
    def test_a_turn_nobody_or_another_person_typed_stamps_nothing(self, client, monkeypatch, typed_by):
        self._turn(client, monkeypatch, typed_by)
        assert _spawn(client, surface="chat").status_code == 200
        assert not self._stamped(client)

    def test_no_turn_on_the_chat_stamps_nothing(self, client):
        assert _spawn(client, surface="chat").status_code == 200
        assert not self._stamped(client)

    def test_a_pump_on_another_session_of_the_chat_stamps_nothing(self, client, monkeypatch):
        self._turn(client, monkeypatch, "user-alice", session_id=str(uuid.uuid4()))
        assert _spawn(client, surface="chat").status_code == 200
        assert not self._stamped(client)

    def test_a_task_lane_is_never_stamped(self, client, monkeypatch):
        self._turn(client, monkeypatch, "user-alice")
        assert _spawn(client).status_code == 200
        assert not self._stamped(client)

    @pytest.mark.parametrize("surface", ["chat", "task"])
    @pytest.mark.parametrize("typed_by, typist", [("user-alice", "user-alice"), ("", None)])
    def test_the_lanes_run_carries_who_typed_the_turn(self, client, monkeypatch, surface, typed_by, typist):
        """Its start reads that person's own usage limit beside its payer's
        (``runner._limit_refusal``); a lane nobody's turn opened, none."""
        self._turn(client, monkeypatch, typed_by)
        assert _spawn(client, surface=surface).status_code == 200
        assert client.fired[-1]["task"].typist == typist

    @pytest.mark.parametrize("typed_by, stamped", [("user-alice", True), ("", False)])
    def test_a_terminal_stamps_by_the_line_its_person_sent(self, client, monkeypatch, typed_by, stamped):
        from core.session import interactive_session
        term = _LiveTerminal(client.parent_chat_id, PARENT_SESSION)
        term.typed_by = typed_by
        monkeypatch.setitem(interactive_session._sessions, PARENT_SESSION, term)
        assert _spawn(client, surface="chat").status_code == 200
        assert self._stamped(client) is stamped


class TestWhoPays:
    """The spawn records whose AI accounts the round spends
    (``core/config/spender.py``): a chat lane its person, never an agent's
    slug; a person with no account for the lane's engine is told before any
    row is written."""

    def test_a_chat_lane_records_its_person(self, client):
        r = _spawn(client, surface="chat")
        assert r.status_code == 200
        assert task_store.get_dynamic_task(r.json()["task_id"])["spender_sub"] == "user-alice"

    def test_a_task_lane_records_nothing_its_creator_answers(self, client):
        r = _spawn(client)
        assert task_store.get_dynamic_task(r.json()["task_id"])["spender_sub"] is None

    def test_a_person_with_no_account_for_the_engine_gets_the_sentence_and_no_row(self, client, monkeypatch):
        from services.engines import subscription_pool
        monkeypatch.setattr(subscription_pool, "user_can_run", lambda layer, sub, **kw: False)
        monkeypatch.setattr(subscription_pool, "user_scope_block_reason", lambda layer, sub, **kw: "none")
        r = _spawn(client, surface="chat")
        assert r.status_code == 409
        assert "Their own chat on pa would too." in r.json()["detail"]
        assert "Settings, AI Engines" in r.json()["detail"]
        assert client.fired == []
        assert task_store.list_dynamic_tasks(AGENT) == []
        assert task_store.list_chats_by_parent(client.parent_chat_id) == []

    def test_a_lanes_own_chat_lane_passes_its_person_on(self, client):
        from core.session.visibility import shared_chat_owner
        lane_session = "55555555-5555-4555-8555-555555555555"
        task_store.create_chat("c-lane-root", shared_chat_owner(AGENT), AGENT, "auto", origin="delegated")
        task_store.update_chat("c-lane-root", session_id=lane_session)
        task_store.create_run("run-root", "dyn-root", AGENT, "manual", None, "go", task_type="delegate",
                              scope="agent", created_by="user-alice", spender_sub="user-alice")
        task_store.update_run("run-root", chat_id="c-lane-root", started_at="2026-11-13T06:00:00")
        task_store.upsert_user("user-alice", "alice@test.com", "Alice", "member")
        task_store.add_user_agent("user-alice", AGENT, "editor", "admin")
        client.app_ref.state.user = _no_person_session(lane_session)
        r = _spawn(client, surface="chat", scope="agent")
        assert r.status_code == 200, r.text
        row = task_store.get_dynamic_task(r.json()["task_id"])
        assert row["created_by"] == AGENT and row["spender_sub"] == "user-alice"

    def test_a_continue_takes_its_kind_from_the_chat_never_from_the_request(self, client):
        first = _spawn(client, surface="chat").json()
        task_store.update_chat(first["chat_id"], session_id=str(uuid.uuid4()))
        second = _spawn(client, surface="task", continue_id=first["chat_id"])
        assert second.status_code == 200, second.text
        assert task_store.get_dynamic_task(second.json()["task_id"])["spender_sub"] == "user-alice"

    def test_a_passed_on_person_without_the_target_agent_is_refused(self, client):
        from core.session.visibility import shared_chat_owner
        lane_session = "66666666-6666-4666-8666-666666666666"
        agent_store.create_agent("pb", "PB", collaborative=False, default_scope="agent")
        agent_store.set_delegation_targets(AGENT, ["pb"])
        task_store.create_chat("c-lane-2", shared_chat_owner(AGENT), AGENT, "auto", origin="delegated")
        task_store.update_chat("c-lane-2", session_id=lane_session)
        task_store.create_run("run-2", "dyn-2", AGENT, "manual", None, "go", task_type="delegate",
                              scope="agent", created_by="user-alice", spender_sub="user-alice")
        task_store.update_run("run-2", chat_id="c-lane-2", started_at="2026-11-13T06:00:00")
        task_store.upsert_user("user-alice", "alice@test.com", "Alice", "member")
        task_store.add_user_agent("user-alice", AGENT, "editor", "admin")
        client.app_ref.state.user = _no_person_session(lane_session)
        r = _spawn(client, surface="chat", scope="agent", agent="pb")
        assert r.status_code == 409, r.text
        assert "cannot run work on pb now" in r.json()["detail"]
        assert client.fired == []


class TestAWorkerKeepsItsCallersMark:
    def test_a_worker_a_capped_session_spawns_stores_that_role(self, client):
        import dataclasses
        client.app_ref.state.user = dataclasses.replace(_session_user(), role_cap="editor")
        r = _spawn(client)
        assert r.status_code == 200, r.text
        assert task_store.get_dynamic_task(r.json()["task_id"])["role_cap"] == "editor"
        assert client.fired[-1]["task"].role_cap == "editor"
        client.app_ref.state.user = _session_user()
        r = _spawn(client, name="Lane 2")
        assert task_store.get_dynamic_task(r.json()["task_id"])["role_cap"] == ""


class TestATaskContinuesOnlyWhatItsCallerMay:
    """A one-time task's ``continue_session`` is taken only when it is the
    session of a run or a worker the caller may continue: the rule a
    ``delegate(continue_id=)`` asks. Never a session a person's own chat
    names, nor one no chat names."""

    OWN_RUN_SESSION = "22222222-2222-4222-8222-222222222222"
    PERSONS_SESSION = "33333333-3333-4333-8333-333333333333"
    BOBS_RUN_SESSION = "55555555-5555-4555-8555-555555555555"

    def _one_time(self, client, session_id):
        return client.post("/v1/tasks/one-time", json={
            "name": "again", "agent": AGENT, "prompt": "go on", "delay_seconds": 600,
            "scope": "user", "notification_mode": "none", "continue_session": session_id})

    def test_a_session_is_continued_only_through_a_run_its_caller_may_continue(
            self, client, monkeypatch):
        from api.tasks import delegation, tasks as tasks_api
        from core.session import session_kind
        monkeypatch.setattr(scheduler, "_register_task", lambda task: None)
        client.app_ref.include_router(tasks_api.router)
        run_chat = session_kind.task_chat_id("run-own")
        task_store.create_run("run-own", "dyn-own", AGENT, "manual", None, "p", "one_time", "user",
                              "user-alice")
        task_store.create_chat(run_chat, "user-alice", AGENT, "auto")
        task_store.update_run("run-own", chat_id=run_chat, session_id=self.OWN_RUN_SESSION)
        task_store.update_chat(run_chat, session_id=self.OWN_RUN_SESSION)
        persons_chat = str(uuid.uuid4())
        task_store.create_chat(persons_chat, "user-bob", AGENT)
        task_store.update_chat(persons_chat, session_id=self.PERSONS_SESSION)
        for refused in (self.PERSONS_SESSION, PARENT_SESSION, "44444444-4444-4444-8444-444444444444"):
            r = self._one_time(client, refused)
            assert r.status_code == 403, (refused, r.text)
            assert r.json()["detail"] == delegation.SESSION_NOT_CONTINUED
        bobs_chat = session_kind.task_chat_id("run-bob")
        task_store.create_run("run-bob", "dyn-bob", AGENT, "manual", None, "p", "one_time", "user",
                              "user-bob")
        task_store.create_chat(bobs_chat, "user-bob", AGENT, "auto")
        task_store.update_chat(bobs_chat, session_id=self.BOBS_RUN_SESSION)
        r = self._one_time(client, self.BOBS_RUN_SESSION)
        assert r.status_code == 403 and r.json()["detail"] == delegation.CONTINUE_NOT_YOURS
        ok = self._one_time(client, self.OWN_RUN_SESSION)
        assert ok.status_code == 200, ok.text
        assert task_store.get_dynamic_task(ok.json()["task_id"])["continue_session"] == \
            self.OWN_RUN_SESSION

    OTHER_AGENT = "pb"
    OTHER_RUN_SESSION = "66666666-6666-4666-8666-666666666666"
    OTHER_WORKER_SESSION = "77777777-7777-4777-8777-777777777777"

    def test_a_session_of_another_agent_is_never_continued(self, client, monkeypatch):
        """A task continues a session only on its own agent: the session of
        another agent's run, and of another agent's worker the caller's own
        chat delegated, are refused with the rule's sentence."""
        from api.tasks import delegation, tasks as tasks_api
        from core.session import session_kind
        monkeypatch.setattr(scheduler, "_register_task", lambda task: None)
        client.app_ref.include_router(tasks_api.router)
        agent_store.create_agent(self.OTHER_AGENT, "PB", collaborative=True, default_scope="user")
        run_chat = session_kind.task_chat_id("run-pb")
        task_store.create_run("run-pb", "dyn-pb", self.OTHER_AGENT, "manual", None, "p", "one_time",
                              "user", "user-alice")
        task_store.create_chat(run_chat, "user-alice", self.OTHER_AGENT, "auto")
        task_store.update_run("run-pb", chat_id=run_chat, session_id=self.OTHER_RUN_SESSION)
        task_store.update_chat(run_chat, session_id=self.OTHER_RUN_SESSION)
        worker_chat = str(uuid.uuid4())
        task_store.create_chat(worker_chat, "user-alice", self.OTHER_AGENT, "auto", origin="delegated",
                               parent_chat_id=client.parent_chat_id)
        task_store.update_chat(worker_chat, session_id=self.OTHER_WORKER_SESSION)
        for refused in (self.OTHER_RUN_SESSION, self.OTHER_WORKER_SESSION):
            r = self._one_time(client, refused)
            assert r.status_code == 403, (refused, r.text)
            assert r.json()["detail"] == delegation.SESSION_NOT_CONTINUED

    @pytest.mark.asyncio
    async def test_a_stored_task_continues_at_its_fire_only_what_the_rule_lets(
            self, client, monkeypatch, caplog):
        """A one-time task stored before the rule, with a ``continue_session``
        and no role of its own, is asked again when it fires, with no caller:
        every chat that names the session is a task run's or a worker's on
        the task's agent. A session a person's own chat names is not
        continued. Its run starts a session of its own and says so in its
        chat's first line, one log line says why, and the row keeps no
        session for a later start. A run's session on the task's own agent is
        continued as stored."""
        import json
        import logging

        from core.events import chat_writer
        from core.session import session_kind, session_state
        from services.billing import usage_service
        from services.scheduler import runner, shared
        from storage.pg import get_conn
        launched: list[tuple] = []
        monkeypatch.setattr(runner, "_launch_run", lambda run_id, sid, task, *a, **kw:
                            launched.append((run_id, sid, task.continue_session)))

        async def _no_cap(task):
            return ""
        monkeypatch.setattr(runner, "_limit_refusal", _no_cap)
        monkeypatch.setattr(usage_service, "check_user_limit", lambda sub, role: {"allowed": True})
        monkeypatch.setattr(usage_service, "check_agent_limit", lambda agent: {"allowed": True})
        monkeypatch.setattr("configuration.models.get_cli_model", lambda agent, layer=None: "test-model")
        monkeypatch.setattr(session_state, "_save_sessions", lambda: None)
        persons_chat = str(uuid.uuid4())
        task_store.create_chat(persons_chat, "user-alice", AGENT)
        task_store.update_chat(persons_chat, session_id=self.PERSONS_SESSION)
        run_chat = session_kind.task_chat_id("run-own")
        task_store.create_chat(run_chat, "user-alice", AGENT, "auto")
        task_store.update_chat(run_chat, session_id=self.OWN_RUN_SESSION)
        for task_id, sid in (("dyn-stored-persons", self.PERSONS_SESSION),
                             ("dyn-stored-run", self.OWN_RUN_SESSION)):
            with get_conn() as conn:
                conn.execute(
                    "INSERT INTO dynamic_tasks (id, agent, name, prompt, llm_mode, task_type, "
                    "delay_seconds, timeout_seconds, created_at, created_by, scope, "
                    "notification_mode, continue_session) VALUES (%s, %s, 'again', 'go on', "
                    "'cli', 'one_time', 600, 600, now()::text, 'user-alice', 'user', 'none', %s)",
                    (task_id, AGENT, sid))
                conn.commit()
        stored = scheduler._row_to_task(task_store.get_dynamic_task("dyn-stored-persons"))
        kept = scheduler._row_to_task(task_store.get_dynamic_task("dyn-stored-run"))
        assert (stored.role_cap, stored.continue_session) == ("", self.PERSONS_SESSION)
        try:
            with caplog.at_level(logging.WARNING, logger="otodock.scheduler"):
                run_id = await runner._execute_task(stored, trigger_type="manual")
                kept_run = await runner._execute_task(kept, trigger_type="manual")
            own_chat = session_kind.task_chat_id(run_id)
            await chat_writer.drain(own_chat, timeout=5.0)
            (_r, own_sid, continued), kept_launch = launched
            assert _r == run_id and continued is None
            assert own_sid != self.PERSONS_SESSION and runner._is_valid_session_uuid(own_sid)
            assert task_store.get_dynamic_task("dyn-stored-persons")["continue_session"] is None
            first = task_store.get_chat_messages(own_chat)[0]
            assert json.loads(first["event_data"]) == {
                "type": "system", "subtype": "session_reseeded",
                "message": "This task was set to continue an earlier conversation. A task may "
                           "not continue that conversation. This run started a new one."}
            said = [r for r in caplog.records if "dyn-stored-persons" in r.getMessage()]
            assert len(said) == 1
            assert kept_launch == (kept_run, self.OWN_RUN_SESSION, self.OWN_RUN_SESSION)
            assert task_store.get_dynamic_task("dyn-stored-run")["continue_session"] == \
                self.OWN_RUN_SESSION
            assert task_store.get_chat_messages(session_kind.task_chat_id(kept_run)) == []
        finally:
            for task_id in ("dyn-stored-persons", "dyn-stored-run"):
                shared._active_task_ids.pop(task_id, None)
            for _run, sid, _continued in launched:
                session_state._sessions.pop(sid, None)

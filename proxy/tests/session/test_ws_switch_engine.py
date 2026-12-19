"""WS ``switch_engine`` op — cross-engine resume
(``ws/dashboard_dispatch._handle_switch_engine``) + the ``probe_liveness``
op, the CAS rebind helper, and the ``engine_switch`` history-seed reason.

Drives the REAL handler through the ws_dashboard harness. Gate ladder in
handler order — chat bound, task/phone denied (admins included), owner/admin,
warmup-in-flight (GLOBAL registry, not just this connection), streaming, the
process-alive check (live PTY or registered headless session), engine
enabled + user-accessible, model enabled — then the happy rebind: engine +
model flipped, session ids dropped, abort flags/context cleared,
``pending_history_seed='engine_switch:<old>'`` (none for a direct-llm target,
which persists its cards immediately instead), the connection's binding
cleared, and the ``engine_switched`` ack emitted.
"""

import asyncio
import json
import uuid

from tests.fixtures.ws_dashboard_harness import (
    TEST_MODEL,
    FakeExecutionLayer,
    FakeInteractiveSession,
    dashboard_connection,
    drain_startup,
    make_test_agent,
    run_ws_scenario,
    session_cookie,
    stub_dashboard_seams,
)
from tests.tasks._run_rows import set_status


def _make_chat(agent: str, *, chat_id: str | None = None,
               session_id: str | None = None,
               messages: tuple[tuple[str, str], ...] = (),
               user_sub: str = "user-admin") -> str:
    from storage import database as task_store
    cid = chat_id or str(uuid.uuid4())
    task_store.create_chat(cid, user_sub, agent, "default",
                           model=TEST_MODEL,
                           execution_path="claude-code-cli")
    if session_id:
        task_store.update_chat(cid, session_id=session_id)
    for role, content in messages:
        task_store.add_chat_message(cid, role, content, author_sub=user_sub)
    return cid


def _enable_codex(slug: str) -> None:
    import json

    from storage.agents import agent_store
    agent_store.update_agent(slug, execution_path="claude-code-cli",
                             execution_paths=json.dumps(["codex-cli"]))


def _grant(layer: str, sub: str = "user-admin") -> None:
    from storage.billing import subscription_store
    subscription_store.add_subscription(
        layer, "openai" if layer == "codex-cli" else "anthropic", "api_key",
        owner_sub=sub, use_personal=True,
    )


def _capture_connections(monkeypatch):
    import ws.dashboard as wsd
    captured = []
    orig_init = wsd.DashboardConnection.__init__

    def _init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        captured.append(self)
    monkeypatch.setattr(wsd.DashboardConnection, "__init__", _init)
    return captured


async def _drain_until(ws, ftype, timeout: float = 3.0):
    seen = []
    while True:
        try:
            frame = await ws.next_frame(timeout)
        except asyncio.TimeoutError:
            raise AssertionError(f"no {ftype!r} frame; saw {seen}") from None
        if frame["type"] == ftype:
            return frame
        seen.append(frame)


def _switch(ws, path: str = "codex-cli", model: str = TEST_MODEL):
    ws.client_send({"type": "switch_engine",
                    "execution_path": path, "model": model})


def _off_loop_only(monkeypatch, module, name: str, *,
                   on_loop: list[str] | None = None):
    """The store read must reach ``name`` from a worker thread, never on the
    loop (a read on the loop raises). With ``on_loop`` a read on the loop is
    let through and recorded there instead, for a test that pins one."""
    real = getattr(module, name)

    def _guarded(*a, **kw):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return real(*a, **kw)
        if on_loop is None:
            raise AssertionError(f"{name} read on the loop")
        on_loop.append(name)
        return real(*a, **kw)
    monkeypatch.setattr(module, name, _guarded)


# ---------------------------------------------------------------------------
# Gate ladder — every refusal in handler order.
# ---------------------------------------------------------------------------

class TestSwitchEngineGates:
    def test_no_open_chat(self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied")
                assert frame["message"] == "Chat not found."
        run_ws_scenario(scenario)

    # ── Task-chat rule (1.5): a task-run chat switches like any chat once
    # its RUN is over — follow-up turns resolve engine/model/seed from the
    # chat row. The gates that replaced the old blanket deny: run not
    # pending/running (the run lifecycle is invisible to session probes),
    # the continue tier, TASK-identity credentials, and no active
    # continuation targeting the chat.

    @staticmethod
    def _make_task_run(cid: str, *, status: str, scope: str = "user",
                       created_by: str = "user-admin",
                       agent: str = "") -> str:
        from storage import database as task_store
        run_id = cid.removeprefix("task-")
        task_store.create_run(run_id, f"dyn-{run_id[:8]}", agent,
                              "scheduled", None, "test prompt",
                              scope=scope, created_by=created_by)
        if status != "pending":
            set_status(run_id, status=status)
        return run_id

    def test_task_chat_dead_run_switch_allowed(self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        cid = _make_chat(slug, chat_id=f"task-{uuid.uuid4()}")
        self._make_task_run(cid, status="completed", agent=slug)
        from storage import database as task_store
        on_loop: list[str] = []

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "chat_history")
                _off_loop_only(monkeypatch, task_store, "get_run", on_loop=on_loop)
                _switch(ws)
                frame = await _drain_until(ws, "engine_switched")
                assert frame["execution_path"] == "codex-cli"
            # The gate reads the run off the loop; the re-check right before
            # the commit reads it on the loop on purpose (no await between it
            # and the compare-and-set).
            assert on_loop == ["get_run"]
            chat = task_store.get_chat(cid)
            assert chat["execution_path"] == "codex-cli"
            assert chat["pending_history_seed"].startswith("engine_switch:")
        run_ws_scenario(scenario)

    def test_task_chat_running_or_pending_run_denied(self, temp_db,
                                                     monkeypatch):
        # A running/parked run reads DEAD to every session probe (spawn
        # window, admission parking) — the run-status rung must deny with
        # alive=True so the FE re-locks the picker.
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        for status in ("running", "pending"):
            cid = _make_chat(slug, chat_id=f"task-{uuid.uuid4()}")
            self._make_task_run(cid, status=status, agent=slug)

            async def scenario(cid=cid):
                async with dashboard_connection(session_cookie()) as ws:
                    await drain_startup(ws)
                    ws.client_send({"type": "resume_chat", "chat_id": cid})
                    await _drain_until(ws, "chat_history")
                    _switch(ws)
                    frame = await _drain_until(ws, "switch_engine_denied")
                    assert frame.get("process_alive") is True
            run_ws_scenario(scenario)

    def test_task_chat_agent_scope_viewer_denied(self, temp_db, monkeypatch):
        # Agent-scope task chats are the agent's own work: below the editor
        # tier a viewer cannot open one, so no switch is ever offered.
        from storage import database as task_store
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent(default_scope="agent", collaborative=False)
        _enable_codex(slug)
        task_store.set_user_agents("user-viewer", [slug], "user-admin",
                                   agent_roles={slug: "viewer"})
        cid = _make_chat(slug, chat_id=f"task-{uuid.uuid4()}",
                         user_sub=f"task::{slug}")
        self._make_task_run(cid, status="completed", scope="agent",
                            created_by=f"task::{slug}", agent=slug)

        async def scenario():
            cookie = session_cookie(sub="user-viewer", email="viewer@test.com",
                                    role="member")
            async with dashboard_connection(cookie) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                frame = await _drain_until(ws, "error")
                assert frame["message"] == "Access denied"
        run_ws_scenario(scenario)

    def test_task_chat_agent_scope_needs_platform_pool(self, temp_db,
                                                       monkeypatch):
        # Agent-scope follow-ups run on the PLATFORM POOL, not the viewer's
        # personal subscription — a personal codex grant must not green-light
        # the switch when the pool has nothing.
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")  # personal (use_personal, no contribute_platform)
        cid = _make_chat(slug, chat_id=f"task-{uuid.uuid4()}",
                         user_sub=f"task::{slug}")
        self._make_task_run(cid, status="completed", scope="agent",
                            created_by=f"task::{slug}", agent=slug)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "chat_history")
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied")
                assert "The platform has no account for that AI engine" in frame["message"]
        run_ws_scenario(scenario)

    def test_an_editor_never_switches_a_run_that_writes_knowledge(self, temp_db, monkeypatch):
        # The rule every door asks: an editor opens an agent-scope task chat,
        # and a run whose session writes the agent's knowledge is a
        # manager's to continue, so it is a manager's to switch too.
        from core.config import task_config_builder
        from storage import database as task_store
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        monkeypatch.setattr(task_config_builder, "run_holds_knowledge_write", lambda run: True)
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        task_store.set_user_agents("user-viewer", [slug], "user-admin",
                                   agent_roles={slug: "editor"})
        cid = _make_chat(slug, chat_id=f"task-{uuid.uuid4()}", user_sub=f"task::{slug}")
        self._make_task_run(cid, status="completed", scope="agent",
                            created_by="user-admin", agent=slug)

        async def scenario():
            cookie = session_cookie(sub="user-viewer", email="viewer@test.com",
                                    name="Viewer User", role="member")
            async with dashboard_connection(cookie) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "chat_history")
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied")
                assert "When the run can change the agent's knowledge, it is a manager" in frame["message"]
        run_ws_scenario(scenario)

    def test_continuation_target_chat_denied(self, temp_db, monkeypatch):
        # A chat wired as an ACTIVE continuation target keeps its row
        # coherent with the continuation's delivery ladder (a rebind NULLs
        # session_id and the oneshot delivery would silently starve — see
        # the plan doc's W2-F5; the machine-removal starvation has its own
        # fix, this deny closes the user-triggerable path).
        from storage import database as task_store
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        cid = _make_chat(slug)
        task_store.create_dynamic_task(
            f"dyn-{uuid.uuid4().hex[:8]}", slug, "wake", "continue", "chat",
            "continuation", None, None, None, 300, "user-admin",
            target_chat_id=cid,
        )

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "chat_history")
                _off_loop_only(monkeypatch, task_store, "list_continuations_for_chat")
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied")
                assert "follow-up" in frame["message"]
        run_ws_scenario(scenario)

    def test_non_owner_refused(self, temp_db, monkeypatch):
        # A Shared-only agent's assigned viewer opens the shared pool's chat
        # (the ``agent::`` owner every dashboard chat on such an agent gets)
        # but is nobody's owner there.
        from core.session.visibility import shared_chat_owner
        from storage import database as task_store
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent(default_scope="agent", collaborative=False)
        _enable_codex(slug)
        task_store.set_user_agents("user-viewer", [slug], "user-admin",
                                   agent_roles={slug: "viewer"})
        cid = _make_chat(slug, user_sub=shared_chat_owner(slug))

        async def scenario():
            cookie = session_cookie(sub="user-viewer", email="viewer@test.com",
                                    name="Viewer User", role="member")
            async with dashboard_connection(cookie) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied")
                assert frame["message"] == "Only the chat owner can switch its engine."
        run_ws_scenario(scenario)

    def test_global_warmup_registry_refused(self, temp_db, monkeypatch):
        # A SECOND connection's warmup registers globally — the gate must see
        # it (move_chat's connection-scoped blindness).
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        cid = _make_chat(slug)

        async def scenario():
            from core.session import warmup_registry
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                await warmup_registry.register(cid, "user-admin", slug)
                try:
                    _switch(ws)
                    frame = await _drain_until(ws, "switch_engine_denied")
                    assert "getting ready" in frame["message"]
                finally:
                    await warmup_registry.unregister(cid)
        run_ws_scenario(scenario)

    def test_streaming_refused(self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        conns = _capture_connections(monkeypatch)
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        cid = _make_chat(slug)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                conn = conns[-1]
                conn.streaming = True
                try:
                    _switch(ws)
                    frame = await _drain_until(ws, "switch_engine_denied")
                    assert "Finish or stop" in frame["message"]
                    assert frame["process_alive"] is True
                finally:
                    conn.streaming = False
        run_ws_scenario(scenario)

    def test_live_pty_refused(self, temp_db, monkeypatch):
        # An idle-but-alive interactive PTY is an alive PROCESS — the chat
        # stays engine-locked until it ends (turn_open not required).
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        sid = str(uuid.uuid4())
        cid = _make_chat(slug, session_id=sid)

        async def scenario():
            from core.session import interactive_session as isess_mod
            fake = FakeInteractiveSession(session_id=sid, chat_id=cid)
            try:
                async with dashboard_connection(session_cookie()) as ws:
                    await drain_startup(ws)
                    isess_mod._sessions[sid] = fake
                    ws.client_send({"type": "resume_chat", "chat_id": cid})
                    await _drain_until(ws, "chat_history")
                    _switch(ws)
                    frame = await _drain_until(ws, "switch_engine_denied")
                    assert "still active" in frame["message"]
                    assert frame["process_alive"] is True
            finally:
                isess_mod._sessions.pop(sid, None)
        run_ws_scenario(scenario)

    def test_alive_headless_session_refused(self, temp_db, monkeypatch):
        # chat_process_alive asks the LAYER that HOLDS the session (the chat's
        # stored execution_path may be stale, so membership decides, not the
        # row) — a live headless session refuses the switch.
        layer = FakeExecutionLayer()
        stub_dashboard_seams(monkeypatch, layer)
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        sid = str(uuid.uuid4())
        cid = _make_chat(slug, session_id=sid)
        layer.alive.add(sid)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied")
                assert "still active" in frame["message"]
        run_ws_scenario(scenario)

    def test_engine_not_enabled_refused(self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()  # claude only
        _grant("codex-cli")
        cid = _make_chat(slug)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied")
                assert "isn't enabled for this agent" in frame["message"]
        run_ws_scenario(scenario)

    def test_engine_not_accessible_refused(self, temp_db, monkeypatch):
        # Enabled on the agent but the CALLER can't run it (no personal sub,
        # Platform Auth off by default) → user_can_run gate.
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        cid = _make_chat(slug)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied")
                assert "don't have access" in frame["message"]
        run_ws_scenario(scenario)

    def test_unknown_model_refused(self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        cid = _make_chat(slug)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _switch(ws, model="not-a-model")
                frame = await _drain_until(ws, "switch_engine_denied")
                assert "isn't available" in frame["message"]
        run_ws_scenario(scenario)


# ---------------------------------------------------------------------------
# Happy paths.
# ---------------------------------------------------------------------------

class TestSwitchEngineHappyPath:
    def test_switch_rebinds_row_and_acks(self, temp_db, monkeypatch):
        from storage import database as task_store
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        conns = _capture_connections(monkeypatch)
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        sid = str(uuid.uuid4())  # dead: not in any registry
        cid = _make_chat(slug, session_id=sid,
                         messages=(("user", "hi"), ("assistant", "hello")))
        task_store.update_chat(cid, codex_thread_id="thread-1",
                               context_used=90_000, last_turn_aborted=True)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _switch(ws)
                frame = await _drain_until(ws, "engine_switched")
                assert frame == {"type": "engine_switched", "chat_id": cid,
                                 "execution_path": "codex-cli",
                                 "model": TEST_MODEL}
                row = task_store.get_chat(cid)
                assert row["execution_path"] == "codex-cli"
                assert row["model"] == TEST_MODEL
                assert row["session_id"] is None
                assert row["codex_thread_id"] is None
                assert row["context_used"] == 0
                assert not row["last_turn_aborted"]
                assert row["pending_history_seed"] == \
                    "engine_switch:claude-code-cli"
                assert conns[-1].session_id is None
                # The Claude session the switch left is recorded, to go
                # once Codex has answered (switch_leftovers).
                from storage import remote_store
                [left] = remote_store.switch_leftovers()
                assert (left["chat_id"], left["engine"], left["session_id"],
                        left["place"]) == (cid, "claude-code-cli", sid, "local")
        run_ws_scenario(scenario)

    def test_switch_back_supported(self, temp_db, monkeypatch):
        # Codex → Claude → Codex: each hop is a DB-history restart; the
        # return hop passes because the row is authoritative at every gate.
        from storage import database as task_store
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        _enable_codex(slug)
        _grant("codex-cli")
        _grant("claude-code-cli")
        cid = _make_chat(slug, messages=(("user", "hi"),))

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _switch(ws, path="codex-cli")
                await _drain_until(ws, "engine_switched")
                _switch(ws, path="claude-code-cli")
                await _drain_until(ws, "engine_switched")
                row = task_store.get_chat(cid)
                assert row["execution_path"] == "claude-code-cli"
                assert row["pending_history_seed"] == \
                    "engine_switch:codex-cli"
        run_ws_scenario(scenario)

    def test_direct_llm_target_no_flag_but_cards(self, temp_db, monkeypatch):
        # direct-llm never consumes seeds (full DB rebuild per turn): the
        # flag is cleared — a stale one would fire a wrong digest on a later
        # hop back — and BOTH the prior pending notice and the switch card
        # are persisted immediately instead of silently swallowed.
        import json as _json

        from storage import database as task_store
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        from storage.agents import agent_store
        agent_store.update_agent(slug, execution_path="claude-code-cli",
                                 execution_paths=_json.dumps(["direct-llm"]))
        _grant("direct-llm")
        cid = _make_chat(slug, messages=(("user", "hi"), ("assistant", "yo")))
        task_store.update_chat(cid, pending_history_seed="moved:Old-PC")

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _switch(ws, path="direct-llm")
                await _drain_until(ws, "engine_switched")
                row = task_store.get_chat(cid)
                assert row["execution_path"] == "direct-llm"
                assert row["pending_history_seed"] == ""
                events = [
                    _json.loads(m["event_data"])
                    for m in task_store.get_chat_messages(cid)
                    if m.get("event_type") == "system"
                ]
                reasons = [e.get("reason") for e in events
                           if e.get("subtype") == "session_reseeded"]
                assert reasons == ["moved", "engine_switch"]
        run_ws_scenario(scenario)


# ---------------------------------------------------------------------------
# probe_liveness + the CAS helper + the seed reason (unit-level).
# ---------------------------------------------------------------------------

class TestProbeLiveness:
    def test_probe_reports_dead_then_alive(self, temp_db, monkeypatch):
        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        sid = str(uuid.uuid4())
        cid = _make_chat(slug, session_id=sid)

        # The probe reads the run row off the loop: the synchronous
        # read must never run from the handler.
        import ws.dashboard as wsd
        from ws import dashboard_chat_state

        def _on_loop(cid):
            raise AssertionError("task_run_active read on the loop")
        monkeypatch.setattr(wsd, "task_run_active", _on_loop)
        monkeypatch.setattr(dashboard_chat_state, "task_run_active", _on_loop)
        from storage import database as task_store

        async def scenario():
            from core.session import interactive_session as isess_mod
            try:
                async with dashboard_connection(session_cookie()) as ws:
                    await drain_startup(ws)
                    ws.client_send({"type": "resume_chat", "chat_id": cid})
                    await _drain_until(ws, "queue_snapshot")
                    _off_loop_only(monkeypatch, task_store, "get_chat")
                    ws.client_send({"type": "probe_liveness"})
                    frame = await _drain_until(ws, "liveness")
                    assert frame == {"type": "liveness", "chat_id": cid,
                                     "process_alive": False}
                    isess_mod._sessions[sid] = FakeInteractiveSession(
                        session_id=sid, chat_id=cid)
                    ws.client_send({"type": "probe_liveness"})
                    frame = await _drain_until(ws, "liveness")
                    assert frame["process_alive"] is True
            finally:
                isess_mod._sessions.pop(sid, None)
        run_ws_scenario(scenario)


class TestRebindCas:
    def test_cas_mismatch_is_clean_noop(self, temp_db):
        from storage import database as task_store
        slug = make_test_agent()
        cid = _make_chat(slug, session_id="sid-current")
        # A concurrent warmup re-bound the row after the gates observed it —
        # the stale expected pair must lose without any partial write.
        ok = task_store.rebind_chat_for_engine_switch(
            cid, "codex-cli", TEST_MODEL,
            expected_old_path="claude-code-cli",
            expected_session_id="sid-STALE",
            pending_seed="engine_switch:claude-code-cli",
        )
        assert ok is False
        row = task_store.get_chat(cid)
        assert row["execution_path"] == "claude-code-cli"
        assert row["session_id"] == "sid-current"
        assert row["pending_history_seed"] == ""

    def test_cas_match_flips(self, temp_db):
        from storage import database as task_store
        slug = make_test_agent()
        cid = _make_chat(slug, session_id="sid-current")
        ok = task_store.rebind_chat_for_engine_switch(
            cid, "codex-cli", TEST_MODEL,
            expected_old_path="claude-code-cli",
            expected_session_id="sid-current",
            pending_seed="engine_switch:claude-code-cli",
        )
        assert ok is True
        assert task_store.get_chat(cid)["execution_path"] == "codex-cli"


class TestInteractiveSeedRestoreOnSpawnFailure:
    def test_failed_spawn_unburns_claimed_seed(self, temp_db, monkeypatch):
        # The interactive path claims the history digest BEFORE the spawn
        # try-block; a failed spawn (offline satellite, missing CLI after an
        # engine switch, config error) must re-stamp the claimed reason so
        # the NEXT successful warmup still restores context (else the seed
        # is silently burned).
        from storage import database as task_store
        from storage.db_settings import set_platform_setting
        from tests.fixtures.ws_dashboard_harness import set_username

        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        set_username("user-admin", "admin")
        set_platform_setting("interactive_cli_enabled", "true")
        cid = _make_chat(slug, messages=(("user", "hi"), ("assistant", "yo")))
        task_store.update_chat(
            cid, pending_history_seed="engine_switch:codex-cli")

        import ws.dashboard as wsd

        async def _boom(self, *a, **k):
            raise RuntimeError("spawn exploded")
        monkeypatch.setattr(
            wsd.DashboardConnection, "_create_or_resume_session", _boom)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({
                    "type": "warmup", "agent": slug, "chat_id": cid,
                    "text": "continue please",
                    "execution_mode": "interactive",
                })
                await _drain_until(ws, "warmup_failed", timeout=6.0)
                row = task_store.get_chat(cid)
                assert row["pending_history_seed"] == \
                    "engine_switch:codex-cli"
        run_ws_scenario(scenario)


class TestEngineSwitchSeedReason:
    def test_consume_engine_switch_reason(self, temp_db):
        import json as _json

        from core.session import history_seed
        from storage import database as task_store
        slug = make_test_agent()
        cid = _make_chat(slug, messages=(("user", "hello"),
                                         ("assistant", "world")))
        task_store.update_chat(cid,
                               pending_history_seed="engine_switch:codex-cli")
        digest, notice = history_seed.consume_pending_seed_digest(cid)
        assert "It ran on OpenAI Codex before" in notice  # the engine's display_name
        assert digest  # conversation restored
        # Claimed exactly once; card persisted with the machine-readable kind.
        assert task_store.get_chat(cid)["pending_history_seed"] == ""
        events = [
            _json.loads(m["event_data"])
            for m in task_store.get_chat_messages(cid)
            if m.get("event_type") == "system"
        ]
        assert any(e.get("reason") == "engine_switch" for e in events)


class TestBelowEditorWarmupReason:
    def test_a_refusal_below_the_editor_tier_has_its_own_reason(self, temp_db, monkeypatch):
        """The send's warmup refused below the editor tier (a chat that runs
        as the agent) answers ``warmup_failed`` with the role reason, so the
        dashboard shows a role card instead of the crash card."""
        from core.sandbox.session_config_dir import AgentStateRefused

        stub_dashboard_seams(monkeypatch, FakeExecutionLayer())
        slug = make_test_agent()
        cid = _make_chat(slug, messages=(("user", "hi"),))

        import ws.dashboard as wsd

        async def _refused(self, *a, **k):
            raise AgentStateRefused("This agent is set to Shared only (would run as viewer)")
        monkeypatch.setattr(wsd.DashboardConnection, "_create_or_resume_session", _refused)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "warmup", "agent": slug, "chat_id": cid, "text": "go"})
                frame = await _drain_until(ws, "warmup_failed", timeout=6.0)
                assert frame["reason"] == "below_editor", frame
                assert "Shared only" in frame["error"]
        run_ws_scenario(scenario)


# ---------------------------------------------------------------------------
# The switch under a waiting card: the turn is stopped as a Stop stops it.
# ---------------------------------------------------------------------------

def _card_pump(cid: str, sid: str):
    """A real pump of a turn that waits on a card on the chat, its card open
    in the hook's registry. Its producer runs until it is stopped."""
    from core.events import stream_pump
    from core.events.common_events import PRODUCER_DONE, CommonEvent
    from core.session.state import hook_state
    events: asyncio.Queue = asyncio.Queue()

    async def produce():
        try:
            await asyncio.Event().wait()
        finally:
            events.put_nowait(CommonEvent(type=PRODUCER_DONE, data={}))    # a producer's own end
    pump = stream_pump.ChatStreamPump(cid, sid, asyncio.ensure_future(produce()), events, None)
    rid = f"r-card-{uuid.uuid4().hex[:8]}"
    pump._permission_active = {"request_id": rid, "event_type": "permission_request"}
    pump.waiter = hook_state.open_permission_wait(rid, sid)
    stream_pump._active_pumps[cid] = pump
    pump.start()
    return pump


def _end(pump) -> None:
    """The test's own end of a pump the switch left running."""
    from core.events.stream_pump import _active_pumps
    pump.abort()
    _active_pumps.pop(pump.chat_id, None)


def _card_scene(monkeypatch, steps):
    from core.events.stream_pump import _active_pumps
    from core.session import chat_rebuild, session_state
    layer = FakeExecutionLayer()
    stub_dashboard_seams(monkeypatch, layer)
    slug = make_test_agent()
    _enable_codex(slug)
    _grant("codex-cli")
    sid = str(uuid.uuid4())
    cid = _make_chat(slug, session_id=sid)
    layer.alive.add(sid)
    real_close, real_deny = chat_rebuild.close_chat_session, session_state.resolve_session_permissions

    async def _close(chat, **kw):
        steps.append("closed" + (", the turn over" if cid not in _active_pumps else ", the turn still on"))
        layer.alive.discard(sid)
        return await real_close(chat, **kw)

    def _deny(session_id, approved=False):
        steps.append("cards denied")
        return real_deny(session_id, approved)
    monkeypatch.setattr(chat_rebuild, "close_chat_session", _close)
    monkeypatch.setattr(session_state, "resolve_session_permissions", _deny)
    return layer, cid, sid


class TestSwitchUnderACard:
    def test_a_switch_under_a_card_in_order(self, temp_db, monkeypatch):
        """The card denied, the turn stopped, its end awaited, then the close,
        the rebind and the chat's line, in that order."""
        from storage import database as task_store
        from ws import dashboard_turn_lock
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                pump = _card_pump(cid, sid)
                _switch(ws)
                await _drain_until(ws, "engine_switched", 10)
                assert pump.waiter.is_set()                     # an answer now meets no waiter
        run_ws_scenario(scenario)
        assert steps[:3] == ["cards denied", "cards denied", "closed, the turn over"]
        row = task_store.get_chat(cid)
        assert row["execution_path"] == "codex-cli"
        lines = [m for m in task_store.get_chat_messages(cid) if m.get("role") == "event"]
        closed = [json.loads(m["event_data"]) for m in lines
                  if dashboard_turn_lock.QUESTION_CLOSED in (m.get("event_data") or "")]
        # The line says what it is, so the page titles it "Question not answered".
        from ws import wire_events as wire
        assert [(e["subtype"], e["reason"]) for e in closed] == [
            (wire.SUBTYPE_SESSION_RESEEDED, wire.RESEEDED_QUESTION_CLOSED)]

    def test_a_switch_from_the_socket_that_streams_the_turn(self, temp_db, monkeypatch):
        """The person's own socket streams the turn under the card when the
        switch comes: it runs inside the stream, and the turn's end it waits
        for is not held up by that stream."""
        from ws import chat_phase
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                pump = _card_pump(cid, sid)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                while (await _drain_until(ws, "chat_status", 10)).get("status") != chat_phase.STREAMING:
                    pass
                _switch(ws)
                await _drain_until(ws, "engine_switched", 10)
                assert pump.is_done and pump.waiter.is_set()
        run_ws_scenario(scenario)
        assert steps[:3] == ["cards denied", "cards denied", "closed, the turn over"]

    def test_a_switch_the_request_refuses_stops_nothing(self, temp_db, monkeypatch):
        """An unknown model is refused before anything is stopped."""
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                pump = _card_pump(cid, sid)
                _switch(ws, model="no-such-model")
                frame = await _drain_until(ws, "switch_engine_denied", 10)
                assert "model isn't available" in frame["message"]
                assert not pump.is_done and not pump.waiter.is_set()
                _end(pump)
        run_ws_scenario(scenario)
        assert steps == []

    def test_another_persons_turn_takes_the_stop_rule(self, temp_db, monkeypatch):
        from ws import dashboard_turn_lock
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)
        refusal = "Ana is working in this chat. Only Ana or a manager of this agent can stop the agent."

        async def _decision(conn, chat_id):
            return dashboard_turn_lock.StopDecision(refusal, None, False, {}, None)
        monkeypatch.setattr(dashboard_turn_lock, "stop_decision", _decision)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                pump = _card_pump(cid, sid)
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied", 10)
                assert frame["message"] == refusal and not pump.is_done and not pump.waiter.is_set()
                _end(pump)
        run_ws_scenario(scenario)

    def test_an_answer_before_the_stop_refuses_the_switch(self, temp_db, monkeypatch):
        """The card was answered while the Stop's rule was read: no card is
        read again, and nothing is stopped."""
        from ws import dashboard_turn_lock
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)
        real = dashboard_turn_lock.stop_decision
        pumps: list = []

        async def _decision(conn, chat_id):
            found = await real(conn, chat_id)
            pumps[0]._permission_active = None                  # the person answered it meanwhile
            return found
        monkeypatch.setattr(dashboard_turn_lock, "stop_decision", _decision)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                pumps.append(_card_pump(cid, sid))
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied", 10)
                assert frame["message"] == "Finish or stop the current turn before switching engines."
                assert not pumps[0].is_done
                _end(pumps[0])
        run_ws_scenario(scenario)

    def test_a_rebind_that_fails_under_a_card_writes_no_line(self, temp_db, monkeypatch):
        """The turn was stopped and closed, then the row's switch lost its race:
        no line says the engine was changed."""
        from storage import database as task_store
        from ws import dashboard_turn_lock
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)
        monkeypatch.setattr(task_store, "rebind_chat_for_engine_switch", lambda *a, **k: False)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _card_pump(cid, sid)
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied", 10)
                assert frame["message"] == "The chat changed while switching. Try again."
        run_ws_scenario(scenario)
        assert task_store.get_chat(cid)["execution_path"] == "claude-code-cli"
        assert not any(dashboard_turn_lock.QUESTION_CLOSED in (m.get("event_data") or "")
                       for m in task_store.get_chat_messages(cid))

    def test_a_turn_that_moved_after_the_stops_rule_is_not_stopped(self, temp_db, monkeypatch):
        """What runs on the chat changed after the Stop's rule was read (the
        card is the same): nothing is stopped, and the switch waits."""
        import dataclasses

        from ws import dashboard_turn_lock
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)
        real = dashboard_turn_lock.stop_decision
        pumps: list = []

        async def _decision(conn, chat_id):
            return dataclasses.replace(await real(conn, chat_id), now=object())
        monkeypatch.setattr(dashboard_turn_lock, "stop_decision", _decision)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                pumps.append(_card_pump(cid, sid))
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied", 10)
                assert frame["message"] == "Finish or stop the current turn before switching engines."
                assert not pumps[0].is_done and not pumps[0].waiter.is_set()
                _end(pumps[0])
        run_ws_scenario(scenario)
        assert steps == []

    def test_a_session_that_still_runs_after_the_close_binds_nothing(self, temp_db, monkeypatch):
        from core.session import chat_rebuild
        from storage import database as task_store
        from ws import dashboard_turn_lock
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)

        async def _keeps_running(chat, **kw):
            steps.append("closed, the session still on")
            return True
        monkeypatch.setattr(chat_rebuild, "close_chat_session", _keeps_running)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _card_pump(cid, sid)
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied", 10)
                assert frame["message"] == dashboard_turn_lock.STILL_ACTIVE
        run_ws_scenario(scenario)
        assert task_store.get_chat(cid)["execution_path"] == "claude-code-cli"
        assert steps[-1] == "closed, the session still on"

    def test_a_close_that_raises_binds_nothing(self, temp_db, monkeypatch):
        from core.session import chat_rebuild
        from storage import database as task_store
        steps: list[str] = []
        _layer, cid, sid = _card_scene(monkeypatch, steps)

        async def _raises(chat, **kw):
            raise RuntimeError("the machine went away")
        monkeypatch.setattr(chat_rebuild, "close_chat_session", _raises)

        async def scenario():
            async with dashboard_connection(session_cookie()) as ws:
                await drain_startup(ws)
                ws.client_send({"type": "resume_chat", "chat_id": cid})
                await _drain_until(ws, "queue_snapshot")
                _card_pump(cid, sid)
                _switch(ws)
                frame = await _drain_until(ws, "switch_engine_denied", 10)
                assert frame["message"] == "The chat changed while switching. Try again."
        run_ws_scenario(scenario)
        from ws import dashboard_turn_lock
        assert task_store.get_chat(cid)["execution_path"] == "claude-code-cli"
        assert steps == ["cards denied", "cards denied"]
        assert not any(dashboard_turn_lock.QUESTION_CLOSED in (m.get("event_data") or "")
                       for m in task_store.get_chat_messages(cid))

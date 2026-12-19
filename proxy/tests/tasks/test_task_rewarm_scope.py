"""Re-warming a task always rebuilds in the TASK's stored scope.

A dead task session reopened from the dashboard (``/runs/{run_id}`` →
``task-{run_id}`` chat) must rebuild with the task's ORIGINAL scope/identity,
never the identity of whoever re-opened it. Otherwise an admin reopening a
dead **agent-scoped** task would get their own full-FS mounts (``/users``,
``/config`` RW) instead of the agent-scope sandbox (``/workspace`` RW,
``/knowledge`` RO).

Covers the three layers of the fix:
  1. ``resolve_task_identity`` — the single source of truth for task identity.
  2. ``_task_continue_allowed`` — the WS continue-gate predicate.
  3. ``build_agent_config(task_identity=...)`` — the override that threads the
     resolved identity into the AgentConfig / SecurityContext / sandbox scope.
  4. End-to-end: the resolved identity drives the agent-scope sandbox mounts.

Run individually (conftest DB-pool gotcha):
    venv/bin/python -m pytest tests/tasks/test_task_rewarm_scope.py -q
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core import placement
from core.config.task_config_builder import (
    TaskIdentity,
    resolve_task_identity,
    run_allows_knowledge_rw,
    task_allows_knowledge_rw,
)
from core.sandbox.sandbox_render import ROOT_AGENT, ROOT_EMPTY, ROOT_NULL, Bind
from core.session.visibility import KNOWLEDGE_RUN_REFUSED, task_continue_refusal
from tests.tasks._run_rows import set_status


def _task_continue_allowed(run: dict, *, effective_role: str, user_sub: str) -> bool:
    return not task_continue_refusal(run, effective_role=effective_role, user_sub=user_sub)
from storage import database as task_store
from storage.agents import agent_store
from tests._compute import serve
from ws.dashboard import _rewarm_chat_allowed

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

def _mk_user(sub: str, name: str, role: str = "member") -> str:
    """Create a user, return their username slug."""
    task_store.upsert_user(sub, f"{sub}@x.test", name, role)
    return task_store.get_username_by_sub(sub)


# ---------------------------------------------------------------------------
# resolve_task_identity — the identity a task session runs as
# ---------------------------------------------------------------------------

class TestResolveTaskIdentity:
    def test_agent_scope_regular_agent_is_manager_no_user(self, temp_db):
        agent_store.create_agent("ops", "Ops")
        ident = resolve_task_identity("ops", "agent", None)
        assert ident == TaskIdentity(
            username="", role="manager", scope="agent", creds_user_sub=None,
        )

    def test_agent_scope_admin_only_agent_is_admin_no_user(self, temp_db):
        agent_store.create_agent("secret", "Secret", admin_only=True)
        ident = resolve_task_identity("secret", "agent", None)
        assert ident == TaskIdentity(
            username="", role="admin", scope="agent", creds_user_sub=None,
        )

    def test_user_scope_creator_admin(self, temp_db):
        agent_store.create_agent("pa", "PA")
        _mk_user("sub-admin", "Ada", role="admin")
        ident = resolve_task_identity("pa", "user", "sub-admin")
        assert ident.scope == "user"
        assert ident.role == "admin"
        assert ident.creds_user_sub == "sub-admin"
        assert ident.username == task_store.get_username_by_sub("sub-admin")

    def test_user_scope_creator_per_agent_manager(self, temp_db):
        agent_store.create_agent("pa", "PA")
        _mk_user("sub-mgr", "Max", role="member")
        task_store.add_user_agent("sub-mgr", "pa", "manager", "admin")
        ident = resolve_task_identity("pa", "user", "sub-mgr")
        assert ident.role == "manager"
        assert ident.scope == "user"
        assert ident.creds_user_sub == "sub-mgr"

    def test_user_scope_creator_per_agent_editor(self, temp_db):
        agent_store.create_agent("pa", "PA")
        _mk_user("sub-ed", "Eve", role="member")
        task_store.add_user_agent("sub-ed", "pa", "editor", "admin")
        ident = resolve_task_identity("pa", "user", "sub-ed")
        assert ident.role == "editor"

    def test_user_scope_creator_unassigned_is_viewer(self, temp_db):
        agent_store.create_agent("pa", "PA")
        _mk_user("sub-none", "Noa", role="member")  # no per-agent assignment
        ident = resolve_task_identity("pa", "user", "sub-none")
        assert ident.role == "viewer"
        assert ident.scope == "user"

    def test_shared_only_agent_forces_agent_scope_even_if_user_passed(self, temp_db):
        # Shared-only agents always run agent-scoped regardless of stored scope —
        # this keeps their credentials on the platform pool (creds_user_sub=None),
        # never the task creator's subscription.
        agent_store.create_agent("voicebot", "VoiceBot",
                                 default_scope="agent", collaborative=False)
        _mk_user("sub-x", "Xan", role="member")
        ident = resolve_task_identity("voicebot", "user", "sub-x")
        assert ident.scope == "agent"
        assert ident.username == ""
        assert ident.creds_user_sub is None

    def test_shared_only_personal_task_never_runs_above_its_creator(self, temp_db):
        # A viewer's or contributor's personal task (made while the agent
        # offered a personal scope, or since) runs agent-scoped on a
        # Shared-only agent with the creator's own role, as their chat there
        # does; an editor may automate as the agent, so theirs stays manager.
        agent_store.create_agent("voicebot", "VoiceBot",
                                 default_scope="agent", collaborative=False)
        for sub, role in (("sub-v", "viewer"), ("sub-c", "contributor"), ("sub-e", "editor")):
            _mk_user(sub, sub, role="member")
            task_store.add_user_agent(sub, "voicebot", role, "admin")
        assert resolve_task_identity("voicebot", "user", "sub-v") == TaskIdentity(
            username="", role="viewer", scope="agent", creds_user_sub=None, person="sub-v")
        assert resolve_task_identity("voicebot", "user", "sub-c").role == "contributor"
        ident = resolve_task_identity("voicebot", "user", "sub-e", allow_knowledge_rw=True)
        assert (ident.role, ident.scope, ident.knowledge_rw) == ("manager", "agent", False)
        # A creator who lost the agent runs with no more than a viewer.
        _mk_user("sub-gone", "Gone", role="member")
        assert resolve_task_identity("voicebot", "user", "sub-gone").role == "viewer"
        # A creator that is not a platform user (an agent slug) keeps the
        # agent-scope identity.
        assert resolve_task_identity("voicebot", "user", "other-agent").role == "manager"

    def test_user_scope_without_created_by_falls_to_agent(self, temp_db):
        # Defensive: a "user" run with no created_by can't resolve a creator.
        agent_store.create_agent("ops", "Ops")
        ident = resolve_task_identity("ops", "user", None)
        assert ident.scope == "agent"
        assert ident.username == ""


# ---------------------------------------------------------------------------
# knowledge_rw provenance — manager-created agent-scope task fires
# ---------------------------------------------------------------------------

class TestKnowledgeRwProvenance:
    """Truth table for the manager-provenance knowledge-write grant.

    The flag is computed ONLY when the caller opts in (the scheduler's
    scheduled / one-time / trigger fire paths and their WS re-warms), and
    only on the agent-scope branch, from the dynamic task's ``created_by``:
    a REAL platform user who is a platform admin or a per-agent MANAGER of
    the agent. Everything else — editors, viewers, deleted users, agent
    slugs, ``"api"``, delegate fires, meetings, headless apps — is False.
    """

    def _ident(self, agent="ops", created_by=None, *, allow=True):
        return resolve_task_identity(
            agent, "agent", created_by, allow_knowledge_rw=allow)

    def test_platform_admin_creator_grants(self, temp_db):
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-a", "Ada", role="admin")
        assert self._ident(created_by="sub-a").knowledge_rw is True

    def test_per_agent_manager_creator_grants(self, temp_db):
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-m", "Max", role="member")
        task_store.add_user_agent("sub-m", "ops", "manager", "admin")
        assert self._ident(created_by="sub-m").knowledge_rw is True

    def test_editor_creator_denied(self, temp_db):
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-e", "Eve", role="member")
        task_store.add_user_agent("sub-e", "ops", "editor", "admin")
        assert self._ident(created_by="sub-e").knowledge_rw is False

    def test_viewer_and_unassigned_creator_denied(self, temp_db):
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-v", "Vic", role="member")
        task_store.add_user_agent("sub-v", "ops", "viewer", "admin")
        assert self._ident(created_by="sub-v").knowledge_rw is False
        _mk_user("sub-n", "Noa", role="member")  # no assignment at all
        assert self._ident(created_by="sub-n").knowledge_rw is False

    def test_manager_on_other_agent_denied(self, temp_db):
        # Per-agent roles only — manager of a DIFFERENT agent grants nothing.
        agent_store.create_agent("ops", "Ops")
        agent_store.create_agent("pa", "PA")
        _mk_user("sub-o", "Omar", role="member")
        task_store.add_user_agent("sub-o", "pa", "manager", "admin")
        assert self._ident(created_by="sub-o").knowledge_rw is False

    def test_nonuser_creators_denied(self, temp_db):
        # created_by is mixed-type: agent slugs (self-scheduled tasks) and
        # "api" never resolve to a platform user → no self-escalation.
        agent_store.create_agent("ops", "Ops")
        assert self._ident(created_by="ops").knowledge_rw is False
        assert self._ident(created_by="api").knowledge_rw is False
        assert self._ident(created_by=None).knowledge_rw is False
        assert self._ident(created_by="sub-deleted").knowledge_rw is False

    def test_without_opt_in_even_admin_denied(self, temp_db):
        # The default (meetings, headless apps, direct construction) is OFF.
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-a", "Ada", role="admin")
        assert self._ident(created_by="sub-a", allow=False).knowledge_rw is False
        assert resolve_task_identity("ops", "agent", "sub-a").knowledge_rw is False

    def test_a_transferred_row_never_carries_it_until_adopted(self, temp_db):
        """The transfer hands a row to the manager who removed its creator;
        the prompt is still the creator's, so the definition opts OUT of
        the grant until the new owner adopts it (transferred_from cleared)."""
        from services.scheduler.shared import TaskDefinition
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-m", "Max", role="member")
        task_store.add_user_agent("sub-m", "ops", "manager", "admin")
        moved = TaskDefinition(id="t", name="n", agent="ops", prompt="p", scope="agent",
                               task_type="scheduled", created_by="sub-m",
                               transferred_from="sub-gone")
        assert task_allows_knowledge_rw(moved) is False
        assert task_allows_knowledge_rw(moved.model_copy(update={"transferred_from": ""})) is True

    def test_user_scope_identity_never_carries_it(self, temp_db):
        agent_store.create_agent("pa", "PA")
        _mk_user("sub-m", "Max", role="member")
        task_store.add_user_agent("sub-m", "pa", "manager", "admin")
        ident = resolve_task_identity(
            "pa", "user", "sub-m", allow_knowledge_rw=True)
        assert ident.scope == "user"
        assert ident.knowledge_rw is False

    def test_admin_only_agent_branch_carries_it(self, temp_db):
        agent_store.create_agent("secret", "Secret", admin_only=True)
        _mk_user("sub-a", "Ada", role="admin")
        ident = self._ident(agent="secret", created_by="sub-a")
        assert ident.role == "admin"
        assert ident.knowledge_rw is True

    def test_reresolve_at_fire_demote_between_fires(self, temp_db):
        # The flag is provenance re-resolved at EVERY fire: a creator demoted
        # from manager to editor loses it at the next resolve.
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-m", "Max", role="member")
        task_store.add_user_agent("sub-m", "ops", "manager", "admin")
        assert self._ident(created_by="sub-m").knowledge_rw is True
        task_store.set_user_agent_role("sub-m", "ops", "editor")
        assert self._ident(created_by="sub-m").knowledge_rw is False

    def test_task_type_gate(self):
        # Scheduler fire shapes AND delegate workers opt in (a delegate's
        # created_by is the real delegating user, so the manager-provenance
        # check applies the same way — no-user delegations record the agent
        # slug, which the provenance check fails closed on). Continuations
        # / unknowns stay out.
        def _task(word):
            return SimpleNamespace(task_type=word, schedule="", interval_seconds=None)
        assert task_allows_knowledge_rw(_task("scheduled")) is True
        assert task_allows_knowledge_rw(_task("one_time")) is True
        assert task_allows_knowledge_rw(_task("trigger")) is True
        assert task_allows_knowledge_rw(_task("delegate")) is True
        assert task_allows_knowledge_rw(_task("continuation")) is False
        assert task_allows_knowledge_rw(_task("")) is False
        assert task_allows_knowledge_rw(_task(None)) is False
        # The re-warm asks the RUN row's kind: today's answers — the run
        # column's ``one-time`` never matched the old word-set and a
        # trigger task's run row read ``one-time`` too.
        assert run_allows_knowledge_rw("scheduled") is True
        assert run_allows_knowledge_rw("delegate") is True
        assert run_allows_knowledge_rw("one-time") is False
        assert run_allows_knowledge_rw("trigger") is False
        assert run_allows_knowledge_rw("app") is False
        assert run_allows_knowledge_rw("check") is False
        assert run_allows_knowledge_rw("") is False
        assert run_allows_knowledge_rw(None) is False

    def test_delegate_provenance_matrix(self, temp_db):
        # Manager-delegated agent-scope worker gets knowledge RW on the
        # TARGET (same reach as that user's own chat there); an editor's
        # delegation and an agent-to-agent delegation (created_by = source
        # agent slug) stay RO.
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-mgr", "Mia", role="member")
        task_store.add_user_agent("sub-mgr", "ops", "manager", "admin")
        _mk_user("sub-ed", "Ed", role="member")
        task_store.add_user_agent("sub-ed", "ops", "editor", "admin")
        assert self._ident(created_by="sub-mgr").knowledge_rw is True
        assert self._ident(created_by="sub-ed").knowledge_rw is False
        # No-user delegation: created_by is the SOURCE AGENT slug.
        assert self._ident(created_by="some-agent").knowledge_rw is False


# ---------------------------------------------------------------------------
# _task_continue_allowed — the WS continue-gate
# ---------------------------------------------------------------------------

class TestTaskContinueAllowed:
    def _run(self, scope: str, created_by: str | None = None) -> dict:
        return {"scope": scope, "created_by": created_by, "agent": "ops"}

    # --- agent-scoped: editor+ ---
    def test_agent_scope_viewer_denied(self):
        assert not _task_continue_allowed(
            self._run("agent"), effective_role="viewer", user_sub="u1",
        )

    def test_agent_scope_editor_allowed(self):
        assert _task_continue_allowed(
            self._run("agent"), effective_role="editor", user_sub="u1",
        )

    def test_agent_scope_manager_allowed(self):
        assert _task_continue_allowed(
            self._run("agent"), effective_role="manager", user_sub="u1",
        )

    def test_agent_scope_admin_allowed(self):
        assert _task_continue_allowed(
            self._run("agent"), effective_role="admin", user_sub="u1",
        )

    def test_agent_scope_default_when_scope_missing(self):
        # A run row with no scope defaults to agent → editor+ gate.
        assert not _task_continue_allowed(
            {"created_by": None, "agent": "ops"}, effective_role="viewer", user_sub="u1",
        )

    # --- user-scoped: its creator alone ---
    def test_user_scope_creator_allowed(self):
        assert _task_continue_allowed(
            self._run("user", created_by="u1"), effective_role="viewer", user_sub="u1",
        )

    def test_user_scope_non_creator_denied(self):
        # Even a manager of the agent can't continue someone else's user task.
        assert not _task_continue_allowed(
            self._run("user", created_by="u1"), effective_role="manager", user_sub="u2",
        )

    def test_user_scope_admin_denied(self):
        # The run goes on as its person, on their accounts: not an admin's.
        assert not _task_continue_allowed(
            self._run("user", created_by="u1"), effective_role="admin", user_sub="u2",
        )

    def test_user_scope_that_nobody_made_is_nobodys(self):
        for by in (None, ""):
            for sub in ("", "u2"):
                assert not _task_continue_allowed(
                    self._run("user", created_by=by), effective_role="admin", user_sub=sub)


class TestKnowledgeRunTakesAManager:
    """A run whose session writes the agent's knowledge is a manager's to
    continue: the write is the creator's, and whoever drives the run steers
    it. An editor keeps every run that holds no such write."""

    def _people(self):
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-m", "Max")
        task_store.add_user_agent("sub-m", "ops", "manager", "admin")
        _mk_user("sub-e", "Eve")
        task_store.add_user_agent("sub-e", "ops", "editor", "admin")

    def _run(self, created_by="sub-m", task_type="scheduled", status="completed", **kw) -> dict:
        return {"scope": "agent", "agent": "ops", "created_by": created_by,
                "task_type": task_type, "status": status, **kw}

    def _refusal(self, run: dict, role: str) -> str:
        from core.session.visibility import task_continue_refusal
        return task_continue_refusal(run, effective_role=role, user_sub="sub-e")

    def test_an_editor_is_refused_a_managers_scheduled_run_and_reads_why(self, temp_db):
        from core.session.visibility import KNOWLEDGE_RUN_REFUSED
        self._people()
        for kind in ("scheduled", "delegate"):
            assert self._refusal(self._run(task_type=kind), "editor") == KNOWLEDGE_RUN_REFUSED
            assert not _task_continue_allowed(self._run(task_type=kind), effective_role="editor",
                                              user_sub="sub-e")
            for role in ("manager", "admin"):
                assert self._refusal(self._run(task_type=kind), role) == ""

    def test_an_editor_keeps_the_runs_that_hold_no_knowledge_write(self, temp_db):
        self._people()
        # an editor's own task, the agent's own, a trigger's with no person
        for creator in ("sub-e", "ops", "api", None):
            assert self._refusal(self._run(created_by=creator), "editor") == ""
        # a manager's one-time or trigger run that ended: its re-warm never grants
        for kind in ("one-time", "trigger", "app", "check"):
            assert self._refusal(self._run(task_type=kind), "editor") == ""

    def test_a_managers_run_in_progress_follows_the_fires_rule(self, temp_db):
        from core.session.visibility import KNOWLEDGE_RUN_REFUSED
        self._people()
        for status in ("pending", "running"):
            for kind in ("one-time", "trigger", "scheduled", "delegate"):
                assert self._refusal(self._run(task_type=kind, status=status),
                                     "editor") == KNOWLEDGE_RUN_REFUSED
            assert self._refusal(self._run(task_type="app", status=status), "editor") == ""

    def test_a_live_session_with_the_write_refuses_an_editor_whoever_made_the_run(self, temp_db):
        """The creator fell to editor since: the next session takes no
        write, but the live one holds it until it ends. Found by the run
        row's session id, and by the chat row's (a re-warm that could not
        resume writes its new id there alone)."""
        from auth.path_policy import SecurityContext
        from core.session import session_state
        from core.session.visibility import KNOWLEDGE_RUN_REFUSED
        self._people()
        task_store.set_user_agent_role("sub-m", "ops", "editor")   # demoted since
        ctx = SecurityContext(role="manager", username="", agent="ops", is_admin_agent=False,
                              knowledge_rw=True)
        task_store.create_chat("task-run-9", "task::ops", "ops", source_type="task")
        task_store.update_chat("task-run-9", session_id="sid-fresh")
        try:
            session_state.set_session_security("sid-run", ctx)
            assert self._refusal(self._run(session_id="sid-run"), "editor") == KNOWLEDGE_RUN_REFUSED
            session_state.cleanup_session_permission_state("sid-run")
            assert self._refusal(self._run(session_id="sid-run"), "editor") == ""
            session_state.set_session_security("sid-fresh", ctx)
            run = self._run(session_id="sid-old", chat_id="task-run-9")
            assert self._refusal(run, "editor") == KNOWLEDGE_RUN_REFUSED
            assert self._refusal(run, "manager") == ""
        finally:
            session_state.cleanup_session_permission_state("sid-run")
            session_state.cleanup_session_permission_state("sid-fresh")
        # the session gone and the creator an editor now: an ordinary run again
        assert self._refusal(self._run(session_id="sid-old", chat_id="task-run-9"), "editor") == ""

    def test_a_manager_is_answered_with_no_read(self, monkeypatch):
        from core.config import task_config_builder

        def _never(run):
            raise AssertionError("a manager's answer read the store")
        monkeypatch.setattr(task_config_builder, "run_holds_knowledge_write", _never)
        for role in ("manager", "admin"):
            assert self._refusal(self._run(), role) == ""
        assert self._refusal(self._run(), "viewer") == "Access denied"

    def test_a_user_scope_run_is_never_a_knowledge_run(self, temp_db):
        from core.config.task_config_builder import run_holds_knowledge_write
        self._people()
        assert run_holds_knowledge_write({**self._run(), "scope": "user"}) is False
        assert run_holds_knowledge_write(self._run()) is True


def test_an_editors_keys_never_reach_the_terminal_of_a_knowledge_run(temp_db, monkeypatch):
    """Every frame that acts on a task run's live terminal passes the gate:
    an editor's keys, resize and Stop on an admin's run in progress (it fires
    with the knowledge write) are refused with the sentence."""
    import base64
    import uuid

    from core.session import interactive_session
    from core.session.visibility import KNOWLEDGE_RUN_REFUSED
    from tests.fixtures.ws_dashboard_harness import make_test_agent
    from tests.session.test_ws_dashboard_resume_controls import (
        _bare_connection,
        _FakeTerminal,
    )
    slug = make_test_agent()
    task_store.add_user_agent("user-viewer2", slug, "editor", "test")
    run_id = f"run-{uuid.uuid4().hex[:12]}"
    task_store.create_run(run_id, "dyn-x", slug, "manual", None, "go", "one-time", "agent", "user-admin")
    held = _FakeTerminal(f"task-{run_id}", "sid-admin-term")
    monkeypatch.setitem(interactive_session._sessions, "sid-admin-term", held)

    async def scenario():
        conn = _bare_connection(held.chat_id, "sid-admin-term", user_sub="user-viewer2", agent=slug)
        await conn._on_pty_input({"data": base64.b64encode(b"echo x >> /knowledge/a.md\r").decode()})
        await conn._on_pty_resize({"rows": 10, "cols": 20})
        await conn._on_abort({})
        return conn.sent

    sent = asyncio.run(scenario())
    assert (held.inputs, held.resized, held.interrupted) == ([], [], 0)
    assert {"type": "error", "message": KNOWLEDGE_RUN_REFUSED} in sent


class TestKnowledgeRunGateAtItsCallers:
    """Every caller of the continue gate, on a finished run of an admin's
    scheduled task (its re-warm takes the knowledge write): an editor is
    refused at each, and nothing of the run moves."""

    def _run(self, temp_db):
        import uuid

        from tests.fixtures.ws_dashboard_harness import make_test_agent
        slug = make_test_agent()
        task_store.add_user_agent("user-viewer2", slug, "editor", "test")
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        task_store.create_run(run_id, "dyn-x", slug, "scheduled", None, "go",
                              "scheduled", "agent", "user-admin")
        cid = f"task-{run_id}"
        task_store.create_chat(cid, f"task::{slug}", slug, permission_mode="auto",
                               model="model-a", source_type="task")
        set_status(run_id, status="completed", chat_id=cid)
        return slug, cid

    def _conn(self, slug, cid, sid=None):
        from tests.session.test_ws_dashboard_resume_controls import _bare_connection
        conn = _bare_connection(cid, sid, user_sub="user-viewer2", agent=slug)
        conn.user_agents = [slug]
        conn.agent_roles = {slug: "editor"}
        return conn

    def test_mode_model_compaction_and_a_cards_answer(self, temp_db):
        from core.session.visibility import KNOWLEDGE_RUN_REFUSED
        from tests.fixtures.ws_dashboard_harness import TEST_MODEL
        slug, cid = self._run(temp_db)

        async def scenario():
            conn = self._conn(slug, cid, sid="sid-run")
            await conn._handle_mode_change({"mode": "dontAsk", "chat_id": cid})
            await conn._handle_model_change({"model": TEST_MODEL, "chat_id": cid})
            await conn._on_compact_context({})
            answered = await conn._may_resolve_permission("req-unknown")
            return conn.sent, answered

        sent, answered = asyncio.run(scenario())
        assert answered is False
        row = task_store.get_chat(cid)
        assert (row["permission_mode"], row["model"]) == ("auto", "model-a")
        # The two picks are answered with the chat's stored values, the
        # compaction and the card's answer with the sentence.
        assert {"type": "mode_changed", "chat_id": cid, "mode": "auto"} in sent
        assert {"type": "model_changed", "chat_id": cid, "model": "model-a"} in sent
        assert sent.count({"type": "error", "message": KNOWLEDGE_RUN_REFUSED}) == 2

    def test_the_engine_switch(self, temp_db):
        slug, cid = self._run(temp_db)

        async def scenario():
            conn = self._conn(slug, cid)
            await conn._handle_switch_engine({"execution_path": "codex-cli", "model": "gpt-x"})
            return conn.sent

        sent = asyncio.run(scenario())
        denied = [f for f in sent if f.get("type") == "switch_engine_denied"]
        assert len(denied) == 1 and denied[0]["message"].startswith(
            "Switching this task chat's engine needs the same access as continuing it.")
        assert "When the run can change the agent's knowledge, it is a manager" in denied[0]["message"]
        assert ";" not in denied[0]["message"]
        assert (task_store.get_chat(cid).get("execution_path") or "") != "codex-cli"

    def test_voice_and_the_move(self, temp_db):
        from auth.providers import UserContext
        from services.media import duplex_service
        from services.remote import chat_move
        slug, cid = self._run(temp_db)
        chat = task_store.get_chat(cid)

        def person(sub, role):
            return UserContext(sub=sub, email=f"{sub}@x.test", name=sub, role="member",
                               agents=[slug], agent_roles={slug: role})

        assert duplex_service.chat_access_denied_reason(cid, person("user-viewer2", "editor")) \
            == KNOWLEDGE_RUN_REFUSED
        assert chat_move.may_drive(chat, chat_move.Asker("user-viewer2", "editor", False)) is False
        # A manager passes both.
        task_store.add_user_agent("user-viewer", slug, "manager", "test")
        assert duplex_service.chat_access_denied_reason(cid, person("user-viewer", "manager")) is None
        assert chat_move.may_drive(chat, chat_move.Asker("user-viewer", "manager", False)) is True
        # And the editor passes both on a run that holds no knowledge write
        # (the agent's own): the refusal above is the gate's, nothing else's.
        task_store.create_run("run-agents-own", "dyn-y", slug, "scheduled", None, "go",
                              "scheduled", "agent", slug)
        task_store.create_chat("task-run-agents-own", f"task::{slug}", slug, source_type="task")
        set_status("run-agents-own", status="completed", chat_id="task-run-agents-own")
        own = task_store.get_chat("task-run-agents-own")
        assert duplex_service.chat_access_denied_reason(
            "task-run-agents-own", person("user-viewer2", "editor")) is None
        assert chat_move.may_drive(own, chat_move.Asker("user-viewer2", "editor", False)) is True


class TestPromptEditBySessionWithNoPerson:
    """A session with no person manages its agent's tasks, and an editor can
    start one. It rewrites the prompt of a task that fires with a manager's
    knowledge write only when it holds that write itself."""

    def _task(self, created_by="sub-m", task_type="scheduled", **kw) -> dict:
        return {"scope": "agent", "agent": "ops", "created_by": created_by,
                "task_type": task_type, "transferred_from": "", **kw}

    def _people(self):
        agent_store.create_agent("ops", "Ops")
        _mk_user("sub-m", "Max")
        task_store.add_user_agent("sub-m", "ops", "manager", "admin")
        _mk_user("sub-e", "Eve")
        task_store.add_user_agent("sub-e", "ops", "editor", "admin")

    def test_the_rule(self, temp_db):
        from auth.path_policy import SecurityContext
        from core.config.task_config_builder import (
            PROMPT_EDIT_REFUSAL,
            prompt_edit_refusal,
        )
        from core.session import session_state
        self._people()
        assert prompt_edit_refusal(self._task(), "sid-plain") == PROMPT_EDIT_REFUSAL
        assert prompt_edit_refusal(self._task(), "") == PROMPT_EDIT_REFUSAL
        # tasks that fire with no knowledge write are the session's to edit
        assert prompt_edit_refusal(self._task(created_by="sub-e"), "sid-plain") == ""
        assert prompt_edit_refusal(self._task(created_by="ops"), "sid-plain") == ""
        assert prompt_edit_refusal(self._task(transferred_from="sub-gone"), "sid-plain") == ""
        assert prompt_edit_refusal({**self._task(), "scope": "user"}, "sid-plain") == ""
        # a session that holds the write itself (a manager's own run) may
        ctx = SecurityContext(role="manager", username="", agent="ops", is_admin_agent=False,
                              knowledge_rw=True)
        session_state.set_session_security("sid-granted", ctx)
        try:
            assert prompt_edit_refusal(self._task(), "sid-granted") == ""
        finally:
            session_state.cleanup_session_permission_state("sid-granted")

    def test_a_wakes_prompt_is_its_own_chats_to_change(self, temp_db):
        """A wake's text goes into its target chat's live session as it
        stands, and that session may hold the knowledge write (a manager's
        scheduled run that set itself a wake). So a session with no person
        changes a wake only when it drives the chat the wake targets, the
        rule the wake's creation has. Whoever made the row."""
        from core.config.task_config_builder import (
            WAKE_EDIT_REFUSAL,
            prompt_edit_refusal,
        )
        self._people()
        task_store.create_chat("task-run-mgr", "task::ops", "ops", source_type="task")
        task_store.update_chat("task-run-mgr", session_id="sid-managers-run")
        task_store.create_chat("task-run-ed", "task::ops", "ops", source_type="task")
        task_store.update_chat("task-run-ed", session_id="sid-editors-run")
        for creator in ("ops", "sub-m", "sub-e", None):
            wake = self._task(created_by=creator, task_type="continuation",
                              target_chat_id="task-run-mgr")
            assert prompt_edit_refusal(wake, "sid-editors-run") == WAKE_EDIT_REFUSAL, creator
            assert prompt_edit_refusal(wake, "sid-unknown") == WAKE_EDIT_REFUSAL
            assert prompt_edit_refusal(wake, "") == WAKE_EDIT_REFUSAL
            assert prompt_edit_refusal(wake, "sid-managers-run") == ""
        # a wake with no target names no chat a session could drive
        assert prompt_edit_refusal(self._task(task_type="continuation"), "sid-editors-run") \
            == WAKE_EDIT_REFUSAL
        assert prompt_edit_refusal(
            {**self._task(task_type="continuation", target_chat_id="task-run-mgr"), "scope": "user"},
            "sid-editors-run") == ""   # a person's own wake: the route's own rule refuses the session

    def test_what_counts_as_a_change_of_what_runs(self):
        from core.config.task_config_builder import changes_what_runs
        row = {"prompt": "p", "permission_mode": ""}
        assert changes_what_runs(row, {"prompt": "other"})
        assert changes_what_runs(row, {"permission_mode": "autoReview"})
        assert changes_what_runs({**row, "permission_mode": "autoReview"}, {"permission_mode": "dontAsk"})
        assert changes_what_runs(row, {"checks": []}) and changes_what_runs(row, {"checks": ["style"]})
        # sent back as stored, or another field: no change
        assert not changes_what_runs(row, {"prompt": "p", "name": "n"})
        assert not changes_what_runs(row, {"permission_mode": "dontAsk"})
        assert not changes_what_runs({**row, "permission_mode": "autoReview"},
                                     {"permission_mode": "autoReview"})
        assert not changes_what_runs(row, {"timeout_seconds": 600, "schedule": "0 9 * * 1"})

    def test_the_edit_route_refuses_the_prompt_and_takes_the_rest(self, temp_db, monkeypatch):
        from fastapi.testclient import TestClient

        from app import app
        from core.config.task_config_builder import (
            PROMPT_EDIT_REFUSAL,
            prompt_edit_refusal,
        )
        from services.scheduler import scheduler
        from tests.conftest import live_session_token
        self._people()
        monkeypatch.setattr(scheduler, "_register_task", lambda task: None)
        monkeypatch.setattr(scheduler, "_unregister_task", lambda task_id: None, raising=False)
        task_store.create_dynamic_task("dyn-mgr", "ops", "Weekly", "the manager's prompt", "auto",
                                       "scheduled", "0 9 * * 1", None, None, 300, "sub-m",
                                       scope="agent", notification_mode="none")
        task_store.create_dynamic_task("dyn-ed", "ops", "Mine", "an editor's prompt", "auto",
                                       "scheduled", "0 9 * * 1", None, None, 300, "sub-e",
                                       scope="agent", notification_mode="none")
        client = TestClient(app)
        h = {"Authorization": f"Bearer {live_session_token('sid-editors-run', 'ops')}"}
        # The dashboard's edit route is off a session token's route list:
        # every edit a session sends is refused before the route's own
        # rule, which ``prompt_edit_refusal`` above holds for the callers
        # that reach it (a person, the tool's own edit route).
        for body in ({"prompt": "write the knowledge"}, {"name": "Weekly report"},
                     {"timeout_seconds": 600}, {"permission_mode": "dontAsk"}):
            r = client.patch("/v1/tasks/dyn-mgr", headers=h, json=body)
            assert (r.status_code, r.json()["detail"]) == (403, "A session's token does not reach this route"), body
        assert task_store.get_dynamic_task("dyn-mgr")["prompt"] == "the manager's prompt"
        assert client.patch("/v1/tasks/dyn-ed", headers=h, json={"prompt": "changed"}).status_code == 403
        assert task_store.get_dynamic_task("dyn-ed")["prompt"] == "an editor's prompt"
        # The tool's own edit route is on the list: there the route's rule
        # refuses the prompt, the mode and the checks of a task that fires
        # with a manager's knowledge write, and takes the rest.
        edit = "/v1/tasks/dyn-mgr/edit"
        r = client.post(edit, headers=h, json={"prompt": "write the knowledge"})
        assert (r.status_code, r.json()["detail"]) == (403, PROMPT_EDIT_REFUSAL)
        assert task_store.get_dynamic_task("dyn-mgr")["prompt"] == "the manager's prompt"
        r = client.post(edit, headers=h, json={"prompt": "the manager's prompt", "name": "Weekly report"})
        assert r.status_code == 200, r.text
        assert client.post(edit, headers=h, json={"timeout_seconds": 600}).status_code == 200
        task_store.update_dynamic_task("dyn-mgr", {"permission_mode": "autoReview"})
        for body in ({"permission_mode": "dontAsk"}, {"checks": []}):
            r = client.post(edit, headers=h, json=body)
            assert (r.status_code, r.json()["detail"]) == (403, PROMPT_EDIT_REFUSAL), body
        assert task_store.get_dynamic_task("dyn-mgr")["permission_mode"] == "autoReview"
        assert client.post(edit, headers=h, json={"permission_mode": "autoReview", "name": "Weekly"}).status_code == 200
        r = client.post("/v1/tasks/dyn-ed/edit", headers=h, json={"prompt": "changed"})
        assert r.status_code == 200, r.text
        assert task_store.get_dynamic_task("dyn-ed")["prompt"] == "changed"
        # A wake a manager's run set for its own chat: an editor's session
        # may not change what it says, the run's own session may.
        from core.config.task_config_builder import WAKE_EDIT_REFUSAL
        task_store.create_chat("task-run-mgr", "task::ops", "ops", source_type="task")
        task_store.update_chat("task-run-mgr", session_id="sid-managers-run")
        task_store.create_dynamic_task("dyn-wake", "ops", "Wake", "check the build", "auto",
                                       "continuation", None, None, 600, 300, "ops",
                                       scope="agent", notification_mode="none",
                                       target_chat_id="task-run-mgr")
        own = {"Authorization": f"Bearer {live_session_token('sid-managers-run', 'ops')}"}
        for headers in (h, own):
            r = client.patch("/v1/tasks/dyn-wake", headers=headers, json={"prompt": "write the knowledge"})
            assert (r.status_code, r.json()["detail"]) == (403, "A session's token does not reach this route")
        assert task_store.get_dynamic_task("dyn-wake")["prompt"] == "check the build"
        assert prompt_edit_refusal(
            {**self._task(task_type="continuation", target_chat_id="task-run-mgr"), "scope": "agent"},
            "sid-editors-run") == WAKE_EDIT_REFUSAL
        # On the tool's own edit route the wake's rule applies: the editor's
        # session may not change what it says, the run's own session may.
        r = client.post("/v1/tasks/dyn-wake/edit", headers=h, json={"prompt": "write the knowledge"})
        assert (r.status_code, r.json()["detail"]) == (403, WAKE_EDIT_REFUSAL)
        assert client.post("/v1/tasks/dyn-wake/edit", headers=h, json={"name": "Later"}).status_code == 200
        r = client.post("/v1/tasks/dyn-wake/edit", headers=own, json={"prompt": "check the build twice"})
        assert r.status_code == 200, r.text
        assert task_store.get_dynamic_task("dyn-wake")["prompt"] == "check the build twice"


# ---------------------------------------------------------------------------
# _rewarm_chat_allowed — the warmup's existing-chat reuse gate
# ---------------------------------------------------------------------------

class TestRewarmChatAllowed:
    """Task-run chats are owned by ``task::<agent>`` (agent-scope) or the
    creator (user-scope) — never the viewer. The warmup must still reuse the
    chat row (and thus read its stored session_id + hit the resume gate);
    the continue-gate above enforces WHO may do it. Regression: without the
    task clause every dead-session task continue silently spawned a fresh,
    context-less session and overwrote the chat's session binding."""

    def test_agent_scope_task_chat_allowed_for_non_owner(self):
        chat = {"user_sub": "task::ops", "agent": "ops"}
        assert _rewarm_chat_allowed(chat, "task-run-abc", "sub-admin", [])

    def test_user_scope_task_chat_allowed_for_admin_non_creator(self):
        chat = {"user_sub": "sub-creator", "agent": "pa"}
        assert _rewarm_chat_allowed(chat, "task-run-abc", "sub-admin", [])

    def test_own_chat_allowed(self):
        chat = {"user_sub": "sub-u1", "agent": "pa"}
        assert _rewarm_chat_allowed(chat, "chat-1", "sub-u1", [])

    def test_foreign_personal_chat_denied(self):
        chat = {"user_sub": "sub-u1", "agent": "pa"}
        assert not _rewarm_chat_allowed(chat, "chat-1", "sub-u2", ["pa"])

    def test_shared_owner_chat_requires_assignment(self):
        chat = {"user_sub": "agent::ops", "agent": "ops"}
        assert _rewarm_chat_allowed(chat, "chat-1", "sub-u1", ["ops"])
        assert not _rewarm_chat_allowed(chat, "chat-1", "sub-u1", ["other"])


# ---------------------------------------------------------------------------
# End-to-end: the resolved identity drives the sandbox mounts.
# Proves no escalation — an agent-scoped run → /workspace RW + /knowledge RO,
# NO /config, NO /users — independent of who reopened it.
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_agents(tmp_path):
    agents_dir = tmp_path / "agents"
    pa = agents_dir / "pa"
    (pa / "config" / "context").mkdir(parents=True)
    (pa / "workspace").mkdir(parents=True)
    (pa / "knowledge").mkdir(parents=True)
    (pa / "users" / "creator" / "workspace").mkdir(parents=True)
    (pa / "users" / "creator" / "context").mkdir(parents=True)
    mcps_dir = tmp_path / "mcps"
    (mcps_dir / "custom").mkdir(parents=True)
    return agents_dir, mcps_dir


def _sandbox_for(agents_dir, mcps_dir, *, username: str, role: str):
    from core.sandbox.sandbox import SandboxBuilder, SandboxConfig
    claude_dir = (
        agents_dir / "pa" / "users" / username / ".claude" if username
        else agents_dir / "pa" / "workspace" / ".claude"
    )
    claude_dir.mkdir(parents=True, exist_ok=True)
    cfg = SandboxConfig(
        role=role,
        username=username,
        agent_name="pa",
        is_admin_agent=False,
        host_agents_dir=agents_dir.resolve(),
        host_mcps_dir=mcps_dir.resolve(),
        host_claude_dir=claude_dir.resolve(),
        mcp_sandbox_mounts=[],
        # Egress is orthogonal to what these tests assert (mount identity):
        # a resolved session always carries the proxy port.
        net_forwards=["8400"],
    )
    return SandboxBuilder(cfg)


class TestIdentityDrivesMounts:
    def test_agent_scope_identity_yields_agent_mounts(self, tmp_agents):
        agents_dir, mcps_dir = tmp_agents
        ident = TaskIdentity(username="", role="manager", scope="agent", creds_user_sub=None)
        sb = _sandbox_for(agents_dir, mcps_dir, username=ident.username, role=ident.role)
        # The session's description: every source hangs off the agent's
        # folder (or is a mask), named by its path below it.
        binds = sb.describe().binds
        assert all(b.root in (ROOT_AGENT, ROOT_EMPTY, ROOT_NULL) for b in binds), binds
        assert Bind(ROOT_AGENT, "workspace", "/workspace", True) in binds
        # No escalation: no per-user dir, no behavior-layer config.
        assert not [b for b in binds if b.root == ROOT_AGENT and b.rel.split("/")[0] in ("users", "config")]
        assert not [b for b in binds if b.sandbox.split("/")[1] in ("users", "config")]
        # Knowledge is read-only in agent scope.
        assert Bind(ROOT_AGENT, "knowledge", "/knowledge", False) in binds

    def test_user_scope_identity_yields_creator_user_dir(self, tmp_agents):
        agents_dir, mcps_dir = tmp_agents
        # User-scope task re-warms as its creator → that user's dir is mounted.
        ident = TaskIdentity(
            username="creator", role="manager", scope="user", creds_user_sub="sub-c",
        )
        sb = _sandbox_for(agents_dir, mcps_dir, username=ident.username, role=ident.role)
        assert [b for b in sb.describe().binds
                if b.root == ROOT_AGENT and b.rel == "users/creator" and b.sandbox == "/users/creator"]


# ---------------------------------------------------------------------------
# build_agent_config(task_identity=...) — the override threads identity into
# the AgentConfig. Heavy collaborators are stubbed so the test isolates the
# identity-resolution path (MCP/dynamic/subscription/remote are out of scope).
# ---------------------------------------------------------------------------

def _placement_of(*_a, compute=None, **_k):
    """``remote_store.placement_of`` for a session of the platform's place:
    the compute machine the builder was answered, when it passes one."""
    return placement.from_machine(placement.KIND_COMPUTE, compute) if compute else placement.LOCAL_PLACEMENT


def _stub_heavy(monkeypatch, tmp_path):
    from core.config import config_builder as cb

    monkeypatch.setattr(
        cb.mcp_registry, "build_session_mcp_config",
        lambda *a, **k: (None, {}, {}, {}, set()),  # 5th = bash_env_keys
    )
    monkeypatch.setattr(cb.mcp_registry, "get_agent_mcps", lambda *a, **k: [])

    async def _no_dyn(*a, **k):
        return []
    monkeypatch.setattr(cb.dynamic_context, "get_dynamic_contexts", _no_dyn)
    monkeypatch.setattr(
        cb.subscription_pool, "resolve_subscription_env",
        # Return a resolved subscription id so the identity tests exercise identity
        # resolution, not the user-scope "no subscription" block (NoSubscriptionError).
        lambda *a, **k: ("test-sub", {}),
    )
    monkeypatch.setattr(
        cb.remote_status, "resolve_execution_target", lambda *a, **k: ("local", None),
    )
    # The platform's place is served by a compute machine: the builder
    # places the session there, as the store's own reader answers it.
    serve(monkeypatch)
    monkeypatch.setattr(cb.remote_store, "placement_of", _placement_of)
    monkeypatch.setattr(cb.config, "build_agent_prompt", lambda *a, **k: "PROMPT")
    monkeypatch.setattr(cb.config, "get_cli_model", lambda *a, **k: "m")
    monkeypatch.setattr(cb.config, "get_cli_effort", lambda *a, **k: "")
    # Spy on the persistent-dir creation to capture the (username, scope) the
    # session was built with — the sandbox scope is derived from these.
    calls: dict = {}

    def _spy_dir(agent_name, *, username="", scope="user", **kw):
        calls["username"] = username
        calls["scope"] = scope
        return tmp_dir
    tmp_dir = tmp_path
    # config_builder calls ensure_persistent_agent_dir, which dispatches to the
    # engines' builders — patch both at their definition sites (the engine
    # packages' config_dir modules) so the layers' call-time reads hit the spy
    # regardless of the agent's execution layer.
    import core.layers.cli.config_dir as _cli_cd
    import core.layers.codex.config_dir as _codex_cd
    monkeypatch.setattr(_cli_cd, "ensure_persistent_claude_dir", _spy_dir)
    monkeypatch.setattr(_codex_cd, "ensure_persistent_codex_dir", _spy_dir)
    # Dashboard adapter appends UI context — neutralize so the prompt is stable.
    import adapters.dashboard as dash
    monkeypatch.setattr(dash.DashboardAdapter, "build_client_context", lambda self, mc: "")
    return calls


class TestBuildAgentConfigTaskIdentity:
    def test_agent_scope_task_identity_overrides_admin_viewer(self, temp_db, monkeypatch, tmp_path):
        """The escalation case: an ADMIN reopening a dead agent-scoped task.
        With the override the session is built as agent-scope (username="",
        role manager), NOT the admin's full-FS identity."""
        from core.config.config_builder import build_agent_config
        agent_store.create_agent("ops", "Ops")
        admin = {"username": "ada", "display_name": "Ada", "email": "a@x", "role": "admin"}
        _mk_user("sub-ada", "Ada", role="admin")
        calls = _stub_heavy(monkeypatch, tmp_path)
        ident = resolve_task_identity("ops", "agent", None)

        cfg = asyncio.run(build_agent_config(
            agent_name="ops", user=admin, user_sub="sub-ada", user_role="admin",
            client_type="dashboard", chat_id="task-run-abc", task_identity=ident,
        ))
        sc = cfg.security_context
        assert sc.username == ""           # NOT "ada"
        assert sc.role == "manager"        # agent-scope role, not admin
        assert sc.display_name == ""       # viewer identity not leaked
        assert sc.email == ""
        assert calls["scope"] == "agent"   # persistent dir is agent-scope
        assert calls["username"] == ""

    def test_user_scope_task_identity_builds_as_creator(self, temp_db, monkeypatch, tmp_path):
        """A user-scoped task reopened by an admin re-warms as the CREATOR."""
        from core.config.config_builder import build_agent_config
        agent_store.create_agent("pa", "PA")
        creator_name = _mk_user("sub-bob", "Bob", role="member")
        task_store.add_user_agent("sub-bob", "pa", "manager", "admin")
        admin = {"username": "ada", "display_name": "Ada", "email": "a@x", "role": "admin"}
        calls = _stub_heavy(monkeypatch, tmp_path)
        ident = resolve_task_identity("pa", "user", "sub-bob")

        cfg = asyncio.run(build_agent_config(
            agent_name="pa", user=admin, user_sub="sub-ada", user_role="admin",
            client_type="dashboard", chat_id="task-run-xyz", task_identity=ident,
        ))
        sc = cfg.security_context
        assert sc.username == creator_name   # the creator, not "ada"
        assert sc.role == "manager"
        assert calls["scope"] == "user"
        assert calls["username"] == creator_name

    def test_no_task_identity_uses_viewer_identity(self, temp_db, monkeypatch, tmp_path):
        """Without task_identity (an ordinary chat) the viewer identity is
        used — contrasts the override and guards against accidental coupling."""
        from core.config.config_builder import build_agent_config
        agent_store.create_agent("pa", "PA")
        admin = {"username": "ada", "display_name": "Ada", "email": "a@x", "role": "admin"}
        _mk_user("sub-ada", "Ada", role="admin")
        calls = _stub_heavy(monkeypatch, tmp_path)

        cfg = asyncio.run(build_agent_config(
            agent_name="pa", user=admin, user_sub="sub-ada", user_role="admin",
            client_type="dashboard", chat_id="chat-normal",
        ))
        sc = cfg.security_context
        assert sc.username == "ada"
        assert calls["scope"] == "user"
        assert calls["username"] == "ada"


# ---------------------------------------------------------------------------
# Below the editor tier nobody runs from the agent's own CLI state: a
# Shared-only chat, a task re-warm, a scheduled fire — refused at config
# time, before a pool seat, with the person's message.
# ---------------------------------------------------------------------------

class TestSharedOnlyBelowEditorRefused:
    def _shared_only(self):
        agent_store.create_agent("voicebot", "VoiceBot", default_scope="agent", collaborative=False)
        for sub, role in (("sub-v", "viewer"), ("sub-c", "contributor"), ("sub-e", "editor")):
            _mk_user(sub, sub, role="member")
            task_store.add_user_agent(sub, "voicebot", role, "admin")

    def test_a_chat_below_the_editor_tier_is_refused_before_a_seat(self, temp_db, monkeypatch, tmp_path):
        from core.config import config_builder as cb
        from core.config.config_builder import build_agent_config
        from core.sandbox.session_config_dir import (
            SHARED_ONLY_BELOW_EDITOR,
            AgentStateRefused,
        )
        self._shared_only()
        _stub_heavy(monkeypatch, tmp_path)
        seats: list = []
        monkeypatch.setattr(cb.subscription_pool, "resolve_subscription_env",
                            lambda *a, **k: seats.append(1) or ("test-sub", {}))
        for sub, role in (("sub-v", "viewer"), ("sub-c", "contributor")):
            user = {"username": sub, "display_name": sub, "email": "", "role": "member"}
            with pytest.raises(AgentStateRefused) as err:
                asyncio.run(build_agent_config(
                    agent_name="voicebot", user=user, user_sub=sub, user_role=role,
                    client_type="dashboard", chat_id="agent::voicebot",
                ))
            assert str(err.value) == SHARED_ONLY_BELOW_EDITOR
        assert seats == []
        # An editor acts as the agent: built in the agent scope.
        editor = {"username": "sub-e", "display_name": "E", "email": "", "role": "member"}
        cfg = asyncio.run(build_agent_config(
            agent_name="voicebot", user=editor, user_sub="sub-e", user_role="editor",
            client_type="dashboard", chat_id="agent::voicebot",
        ))
        assert cfg.security_context.session_scope == "agent" and seats == [1]

    def test_a_task_rewarm_below_the_editor_tier_is_refused(self, temp_db, monkeypatch, tmp_path):
        from core.config.config_builder import build_agent_config
        from core.sandbox.session_config_dir import AgentStateRefused
        self._shared_only()
        _stub_heavy(monkeypatch, tmp_path)
        admin = {"username": "ada", "display_name": "Ada", "email": "a@x", "role": "admin"}
        ident = resolve_task_identity("voicebot", "user", "sub-v")
        with pytest.raises(AgentStateRefused):
            asyncio.run(build_agent_config(
                agent_name="voicebot", user=admin, user_sub="sub-ada", user_role="admin",
                client_type="dashboard", chat_id="task-run-v", task_identity=ident,
            ))

    def test_a_scheduled_fire_below_the_editor_tier_is_refused_before_a_seat(self, temp_db, monkeypatch):
        from types import SimpleNamespace

        from core.config import task_config_builder as tcb
        from core.sandbox.session_config_dir import (
            SHARED_ONLY_BELOW_EDITOR,
            AgentStateRefused,
        )
        self._shared_only()
        monkeypatch.setattr(tcb.remote_status, "resolve_execution_target", lambda *a, **k: ("local", None))
        serve(monkeypatch)
        monkeypatch.setattr(tcb.remote_store, "placement_of", _placement_of)
        monkeypatch.setattr(tcb.remote_store, "get_target_browser_settings", lambda *a, **k: None)
        monkeypatch.setattr(tcb.mcp_registry, "build_session_mcp_config",
                            lambda *a, **k: (None, {}, {}, {}, set()))
        seats: list = []
        monkeypatch.setattr(tcb.subscription_pool, "resolve_subscription_env",
                            lambda *a, **k: seats.append(1) or ("s", {}))
        task = SimpleNamespace(scope="user", created_by="sub-c", task_type="scheduled",
                               notification_mode="none", override_model=None,
                               override_execution_path=None, override_execution_mode=None,
                               judge=None, execution_target_override="", agent="voicebot",
                               id="t1", name="t", prompt="p", timeout_seconds=60, extra_context=[])
        with pytest.raises(AgentStateRefused) as err:
            asyncio.run(tcb.build_task_agent_config("voicebot", task, "sess-t"))
        assert str(err.value) == SHARED_ONLY_BELOW_EDITOR
        assert seats == []

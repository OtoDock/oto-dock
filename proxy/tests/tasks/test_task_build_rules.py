"""Two rules of a task run's build (``core/config/task_config_builder``),
against the test database through the builder rig: a task that asks for
Auto on an engine with no reviewer keeps Auto, a call that needs a review is
refused and its chat says so, and a person's own task whose person no longer
exists is refused."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.permission_modes import AUTO_REVIEW_MODE, UNATTENDED_MODE
from tests._compute import serve
from tests.fixtures.loop_builder_rig import AGENT, install, run


@pytest.fixture
def rig(temp_db, monkeypatch, tmp_path):
    rec = install(monkeypatch, tmp_path)
    serve(monkeypatch)
    from services.scheduler import runner
    rec.notes = []

    async def _note(chat_id, subtype, message, label):
        rec.notes.append((chat_id, subtype, message))
    monkeypatch.setattr(runner, "note_run_chat", _note)
    return rec


def _task(sid: str, **over):
    base = dict(scope="agent", created_by="user-admin", task_type="scheduled",
                notification_mode="manual", name="t", id=f"dyn-{sid}",
                permission_mode=AUTO_REVIEW_MODE)
    base.update(over)
    return SimpleNamespace(**base)


def _run_chat(sid: str) -> str:
    from storage import database as task_store
    chat_id = f"task-run-{sid}"
    task_store.create_chat(chat_id, "task::" + AGENT, AGENT, source_type="task")
    task_store.update_chat(chat_id, session_id=sid)
    return chat_id


def _build(task, sid: str):
    from core.config.task_config_builder import build_task_agent_config
    return run(build_task_agent_config(AGENT, task, sid))


def _decide(monkeypatch, sid: str, mode: str, engine: str, tool: str) -> dict:
    """The permission hook's answer to a call of the run's session: a task
    session in ``mode`` on the registered ``engine``, the tool's tier
    sensitive (outside Auto's allow set)."""
    from unittest.mock import AsyncMock

    from api.hooks import permission
    from auth.path_policy import SecurityContext
    from core.session import session_manager, session_state
    from services.mcp import mcp_permissions
    monkeypatch.setattr(permission, "verify_session_match_async", AsyncMock(return_value=None))
    monkeypatch.setattr(mcp_permissions, "resolve_tool_tier", lambda s, t: "sensitive")
    monkeypatch.setattr(session_manager, "engine_layer_for_session",
                        lambda s: session_manager._ENGINES[engine])
    monkeypatch.setitem(session_state._sessions, sid, {"client_type": "task"})
    monkeypatch.setitem(session_state._session_modes, sid, mode)
    monkeypatch.setitem(session_state._session_security, sid, SecurityContext(
        role="admin", username="", agent="demo", is_admin_agent=True))
    return run(permission.hook_permission(
        permission.HookPermissionRequest(session_id=sid, tool_name=tool, tool_input={}),
        authorization=None))


def test_a_task_on_auto_keeps_auto_where_its_engine_has_no_reviewer(rig, monkeypatch):
    """What Auto allows runs, a call that needs a review is refused, and the
    run's chat says so."""
    from storage.billing import subscription_store
    from ws import wire_events as wire
    subscription_store.add_model("direct-llm", "direct-char-1", "Direct Char", provider="anthropic", tier=2)
    chat_id = _run_chat("s-auto-direct")
    cfg = _build(_task("s-auto-direct", override_execution_path="direct-llm"), "s-auto-direct")
    assert cfg.permission_mode == AUTO_REVIEW_MODE
    assert rig.notes == [(chat_id, wire.SUBTYPE_RUN_MODE,
                          "Auto needs an engine with its own review, and Direct LLM API has none. "
                          "Anything that is not clearly safe is refused.")]
    refused = _decide(monkeypatch, "s-auto-direct", cfg.permission_mode, "direct-llm", "mcp__demo__do_thing")
    assert (refused["decision"], refused["reason"]) == ("deny", (
        "mcp__demo__do_thing needs a review in Auto and this run cannot get one. "
        "Report what you wanted to do so a person can run it."))
    # An engine with its own review keeps Auto, and nothing is said.
    _run_chat("s-auto-claude")
    cfg = _build(_task("s-auto-claude", override_execution_path="claude-code-cli"), "s-auto-claude")
    assert cfg.permission_mode == AUTO_REVIEW_MODE and len(rig.notes) == 1


def test_a_persons_own_task_whose_person_is_gone_is_refused_at_its_build(rig):
    from core.config.task_config_builder import CreatorGone
    with pytest.raises(CreatorGone) as refused:
        _build(_task("s-gone", scope="user", created_by="user-gone", permission_mode=""), "s-gone")
    assert "removed from the platform" in str(refused.value)
    cfg = _build(_task("s-here", scope="user", created_by="user-viewer", permission_mode=""), "s-here")
    assert cfg.permission_mode == UNATTENDED_MODE
    # An agent's own task names no person: its creator's row is not asked.
    _build(_task("s-agent", scope="agent", created_by="user-gone", permission_mode=""), "s-agent")

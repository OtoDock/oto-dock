"""Resume spawns must re-ship the agent system prompt.

The CLI rebuilds its system prompt from each invocation's flags — session
transcripts persist messages only — so a ``--resume`` argv without
``--append-system-prompt-file`` re-warms the session with the stock SDK
prompt (no agent identity, duties, or client context). DB-free.
"""
from types import SimpleNamespace

import pytest

import config
from core.layers.cli.spawn import ClaudeSpawn
from tests._engines import stub_builder


@pytest.fixture(autouse=True)
def _agents_root(monkeypatch, tmp_path):
    # The prompt file is written beneath an agent's folder only: the engine
    # folder sits in the agent folder ``agent`` of the test's agents root.
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    (tmp_path / "agent" / ".claude").mkdir(parents=True)


def _mk(resume: bool, claude_dir) -> ClaudeSpawn:
    return ClaudeSpawn(
        session_id="sess-resume001122",
        agent_prompt="AGENT IDENTITY BLOCK",
        mcp_config_path=None,
        model="claude-opus-5",
        effort="high",
        agent_name="agent",
        resume=resume,
        sandbox_builder=stub_builder(SimpleNamespace(host_claude_dir=claude_dir, username="", role="")),
    )


def test_fresh_spawn_appends_system_prompt(tmp_path):
    cmd, _env, _cwd = _mk(False, tmp_path / "agent" / ".claude").build_spawn_command()
    assert "--append-system-prompt-file" in cmd
    assert "--session-id" in cmd


def test_resume_spawn_appends_system_prompt(tmp_path):
    spawn = _mk(True, tmp_path / "agent" / ".claude")
    cmd, _env, _cwd = spawn.build_spawn_command()
    assert "--resume" in cmd
    assert "--append-system-prompt-file" in cmd
    assert "AGENT IDENTITY BLOCK" in spawn.prompt_file.read_text()

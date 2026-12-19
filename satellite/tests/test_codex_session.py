"""Tests for Codex session management (app-server model).

The satellite drives a persistent ``codex app-server`` JSON-RPC daemon: ``start()``
writes the ``.codex`` config tree, spawns the daemon, and opens/resumes a thread;
turns run via ``run_turn`` over the daemon (no per-turn ``codex exec`` subprocess).
The end-to-end turn/event semantics are covered proxy-side
(``test_codex_subagent_turn`` / ``test_remote_codex_bg``); these tests cover the
satellite-local pieces: config writing, the resume-vs-new-thread decision, and
control-request handling.
"""

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from satellite import config
from satellite.sessions.codex_audio import audio_paths_only
from satellite.sessions.codex_session import CodexSession, _write_codex_hooks


@pytest.fixture
def tmp_agent_dir(tmp_path):
    agent_dir = tmp_path / "agents" / "test-agent"
    agent_dir.mkdir(parents=True)
    return agent_dir


@pytest.fixture
def sat_config():
    from satellite.config import SatelliteConfig
    return SatelliteConfig(
        machine_id="test-machine",
        machine_secret="test-secret",
        platform_url="ws://localhost:8400/v1/satellite",
        agents_dir=Path("/tmp/test-agents"),
        mcps_dir=Path("/tmp/test-mcps"),
    )


@pytest.fixture
def codex_config():
    return {
        "cwd_relative": "users/alice",
        "codex_dir_relative": "users/alice/.codex",
        "system_prompt": "You are a test agent.",
        "agents_md_content": "# Test Agent\nYou are a test agent.",
        "mcp_config_toml": '[mcp_servers.task-mcp]\ncommand = "python3"',
        "model": "gpt-5.4",
        "effort": "high",
        "env": {
            "PROXY_URL": "http://100.1.2.3:8400",
            "PROXY_API_KEY": "test-key",
            "CODEX_API_KEY": "sk-codex-test",
        },
    }


def _patch_daemon(session, mock_client):
    """Patch out the real daemon spawn / warm / forwarder so start() exercises
    only the config-write + thread open/resume logic against a mock app-server
    client. Returns a list of context managers to enter."""
    def _connect(env):
        session._client = mock_client

    return (
        patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)),
        patch.object(session, "_warm_mcps", new=AsyncMock()),
        patch.object(session, "_run_forwarder", new=AsyncMock()),
    )


def _thread_client(thread_id="thread-1"):
    """A mock app-server client that answers every request with ``thread_id``."""
    mock_client = AsyncMock()
    mock_client.proc = None

    async def fake_request(method, params=None):
        return {"thread": {"id": thread_id}}

    mock_client.request = fake_request
    return mock_client


class TestWriteCodexHooks:
    def test_writes_hooks_json(self, tmp_path):
        _write_codex_hooks(tmp_path)
        hooks_file = tmp_path / "hooks.json"
        assert hooks_file.exists()
        hooks = json.loads(hooks_file.read_text())
        # Codex hook schema is an OBJECT keyed by event (matches the proxy's
        # core/sandbox._build_codex_hooks); a LIST is rejected by Codex's parser.
        assert isinstance(hooks, dict)
        events = hooks["hooks"]
        # Hook parity (0.5.121): the same four events the proxy's
        # _build_codex_hooks writes for the local sandbox.
        assert set(events) == {"PreToolUse", "PostToolUse", "SubagentStop", "Stop"}
        assert events["Stop"][0]["hooks"][0]["timeout"] == config.HOOK_WAIT_S == 3 * 24 * 3600 + 3600
        assert "stop_tracker.py" in events["Stop"][0]["hooks"][0]["command"]
        assert "subagent_tracker.py" in events["SubagentStop"][0]["hooks"][0]["command"]

    def test_hook_commands_reference_dir(self, tmp_path):
        _write_codex_hooks(tmp_path)
        hooks = json.loads((tmp_path / "hooks.json").read_text())
        cmd = hooks["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        assert str(tmp_path) in cmd
        assert "permission_gate.py" in cmd


class TestCodexSessionStart:
    @pytest.mark.asyncio
    async def test_the_daemon_takes_the_builders_environment(self, tmp_agent_dir, codex_config, sat_config,
                                                             monkeypatch):
        """Every Codex spawn sets the builder's variables
        (``codex_start_settings.spawn_env``), the one place a variable of
        every Codex session goes."""
        from satellite._vendored import codex_start_settings
        monkeypatch.setattr(codex_start_settings, "spawn_env", lambda: {"OTO_CODEX_PROBE": "1"})
        session = CodexSession("sess-env", tmp_agent_dir, codex_config, sat_config)
        seen: dict = {}

        async def _connect(env):
            seen.update(env)
            session._client = _thread_client()
        with patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)), \
                patch.object(session, "_warm_mcps", new=AsyncMock()), \
                patch.object(session, "_run_forwarder", new=AsyncMock()):
            await session.start()
            await session.close()
        assert seen.get("OTO_CODEX_PROBE") == "1"

    @pytest.mark.asyncio
    async def test_creates_config_files(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-1", tmp_agent_dir, codex_config, sat_config)
        c1, c2, c3 = _patch_daemon(session, _thread_client())
        with c1, c2, c3:
            await session.start()
            await session.close()

        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        assert codex_dir.is_dir()
        assert (codex_dir / "AGENTS.md").exists()
        assert (codex_dir / "config.toml").exists()
        assert (codex_dir / "hooks.json").exists()

        # Verify content
        assert "Test Agent" in (codex_dir / "AGENTS.md").read_text()
        assert "task-mcp" in (codex_dir / "config.toml").read_text()

    @pytest.mark.asyncio
    async def test_writes_the_command_wrappers_and_names_them_in_the_daemon_env(
        self, tmp_agent_dir, codex_config, sat_config,
    ):
        """The payload's ``command_wrappers`` land under CODEX_HOME/bin and
        the daemon env carries the helper's variables with that bin first on
        PATH (the attended PTY session builds the same env)."""
        import os
        import sys
        codex_config["command_wrappers"] = {"bin/gh": "#!/bin/sh\nexec x \"$@\"\n"}
        session = CodexSession("sess-1", tmp_agent_dir, codex_config, sat_config)
        seen: dict = {}

        async def _connect(env):
            seen.update(env)
            session._client = _thread_client()
        with patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)), \
                patch.object(session, "_warm_mcps", new=AsyncMock()), \
                patch.object(session, "_run_forwarder", new=AsyncMock()):
            await session.start()
            await session.close()
        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        gh = codex_dir / "bin" / "gh"
        assert gh.is_file() and gh.stat().st_mode & 0o111
        assert seen["OTO_HOOKS_DIR"] == str(codex_dir) and seen["OTO_HOOK_PY"] == sys.executable
        assert seen["PATH"].startswith(str(codex_dir / "bin") + os.pathsep)

    @pytest.mark.asyncio
    async def test_writes_auth_json(self, tmp_agent_dir, sat_config):
        config = {
            "cwd_relative": "users/alice",
            "codex_dir_relative": "users/alice/.codex",
            "system_prompt": "test",
            "agents_md_content": "test",
            "env": {},
            "auth_json": {"auth_mode": "chatgpt", "tokens": {"id_token": "tok-123"}},
        }
        session = CodexSession("sess-1", tmp_agent_dir, config, sat_config)
        c1, c2, c3 = _patch_daemon(session, _thread_client())
        with c1, c2, c3:
            await session.start()
            await session.close()

        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        auth = json.loads((codex_dir / "auth.json").read_text())
        assert auth["auth_mode"] == "chatgpt"
        assert auth["tokens"]["id_token"] == "tok-123"


class TestCodexSessionThread:
    """start() opens a NEW thread (thread/start) or RESUMES a persisted one
    (thread/resume) over the app-server — the app-server analog of the old
    `codex exec` / `codex exec resume <id>` decision."""

    @pytest.mark.asyncio
    async def test_start_resumes_existing_thread(self, tmp_agent_dir, sat_config):
        config = {
            "cwd_relative": "users/alice",
            "codex_dir_relative": "users/alice/.codex",
            "system_prompt": "test",
            "agents_md_content": "test",
            "mcp_config_toml": "",
            "model": "gpt-5.4",
            "env": {},
            "thread_id": "thread-existing",
        }
        session = CodexSession("sess-2", tmp_agent_dir, config, sat_config)

        calls: list[tuple[str, dict]] = []
        mock_client = AsyncMock()
        mock_client.proc = None

        async def fake_request(method, params=None):
            calls.append((method, params or {}))
            return {"thread": {"id": (params or {}).get("threadId") or "new-thread"}}

        mock_client.request = fake_request

        c1, c2, c3 = _patch_daemon(session, mock_client)
        with c1, c2, c3:
            await session.start()
            await session.close()

        methods = [m for m, _ in calls]
        assert "thread/resume" in methods
        assert "thread/start" not in methods
        resume_params = next(p for m, p in calls if m == "thread/resume")
        assert resume_params.get("threadId") == "thread-existing"
        # The history stays in the rollout: Codex deprecates hydrating it.
        assert resume_params.get("excludeTurns") is True
        # This machine's folder, never the cwd the rollout recorded (a thread
        # moved here from the platform recorded the sandbox's /users/<name>,
        # and every stdio MCP failed at spawn there).
        assert resume_params.get("cwd") == str(tmp_agent_dir / "users" / "alice")
        assert session.thread_id == "thread-existing"

    @pytest.mark.asyncio
    async def test_a_refused_resume_starts_a_new_thread_and_says_so(self, tmp_agent_dir, sat_config):
        from satellite._vendored.app_server_client import AppServerError
        config = {
            "cwd_relative": "users/alice", "codex_dir_relative": "users/alice/.codex",
            "system_prompt": "test", "agents_md_content": "test", "mcp_config_toml": "",
            "model": "gpt-5.4", "env": {}, "thread_id": "thread-moved",
        }
        session = CodexSession("sess-rf", tmp_agent_dir, config, sat_config)
        mock_client = AsyncMock()
        mock_client.proc = None

        async def fake_request(method, params=None):
            if method == "thread/resume":
                raise AppServerError(-32600, "no rollout found for thread id")
            return {"thread": {"id": "thread-fresh"}}

        mock_client.request = fake_request
        c1, c2, c3 = _patch_daemon(session, mock_client)
        with c1, c2, c3:
            await session.start()
            await session.close()
        assert session.thread_id == "thread-fresh" and session.resume_refused is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("extra", [
        {"local_model_provider": {"base_url": "http://127.0.0.1:11434/v1"}},
        # A compute machine's payload names no provider to write, only that the
        # session runs on a local model.
        {"local_model": True},
    ])
    async def test_a_resume_of_a_local_session_names_its_provider(self, tmp_agent_dir, sat_config, extra):
        """Codex 0.168 and later resumes a thread on the provider its rollout
        saved, whatever ``config.toml`` names, so a chat moved from a hosted
        model to a local one would run on the old provider. A request that
        names the local provider is refused on a change by every Codex (probed
        on 0.166.0 and 0.169.0), and the refusal starts a fresh thread."""
        resume = await self._resume_request(tmp_agent_dir, sat_config, extra)
        assert resume["modelProvider"] == "oto_local" and resume["model"] == "gpt-6.1-sol"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("extra", [
        {},
        # A payload with a blank address writes no provider: a hosted session.
        {"local_model_provider": {"base_url": "  "}},
    ])
    async def test_a_resume_of_a_hosted_session_names_no_provider(self, tmp_agent_dir, sat_config, extra):
        """A hosted session gains nothing from a name: Codex refuses a thread
        born on the local endpoint there as not configured, named or not. And
        a computer whose own Codex config sets a provider births its threads
        on that one, which a named ``openai`` would refuse on every resume."""
        resume = await self._resume_request(tmp_agent_dir, sat_config, extra)
        assert "modelProvider" not in resume and resume["model"] == "gpt-6.1-sol"

    @staticmethod
    async def _resume_request(tmp_agent_dir, sat_config, extra: dict) -> dict:
        """The ``thread/resume`` params a session with ``extra`` in its
        payload sends for a thread the platform named."""
        config = {"cwd_relative": "users/alice", "codex_dir_relative": "users/alice/.codex",
                  "model": "gpt-6.1-sol", "env": {}, "thread_id": "thread-existing", **extra}
        session = CodexSession("sess-prov", tmp_agent_dir, config, sat_config)
        calls: list[tuple[str, dict]] = []

        async def fake_request(method, params=None):
            calls.append((method, params or {}))
            return {"thread": {"id": (params or {}).get("threadId") or "new-thread"}}

        session._client = AsyncMock()
        session._client.request = fake_request
        await session._open_thread()
        assert session.thread_id == "thread-existing" and session.resume_refused is False
        return next(p for m, p in calls if m == "thread/resume")

    @pytest.mark.asyncio
    async def test_a_resume_without_a_model_names_no_provider(self, tmp_agent_dir, sat_config):
        """With no model named, Codex reads a named provider as a model
        override and stops restoring the thread's saved model and effort."""
        config = {"cwd_relative": "users/alice", "codex_dir_relative": "users/alice/.codex",
                  "env": {}, "thread_id": "thread-existing"}
        session = CodexSession("sess-nomodel", tmp_agent_dir, config, sat_config)
        calls: list[tuple[str, dict]] = []

        async def fake_request(method, params=None):
            calls.append((method, params or {}))
            return {"thread": {"id": "thread-existing"}}

        session._client = AsyncMock()
        session._client.request = fake_request
        await session._open_thread()
        resume = next(p for m, p in calls if m == "thread/resume")
        assert "modelProvider" not in resume and "model" not in resume

    @pytest.mark.asyncio
    async def test_a_new_thread_names_no_provider(self, tmp_agent_dir, sat_config):
        config = {"cwd_relative": "users/alice", "codex_dir_relative": "users/alice/.codex",
                  "model": "gpt-6.1-sol", "env": {},
                  "local_model_provider": {"base_url": "http://127.0.0.1:11434/v1"}}
        session = CodexSession("sess-newprov", tmp_agent_dir, config, sat_config)
        calls: list[tuple[str, dict]] = []

        async def fake_request(method, params=None):
            calls.append((method, params or {}))
            return {"thread": {"id": "thread-new"}}

        session._client = AsyncMock()
        session._client.request = fake_request
        await session._open_thread()
        assert [m for m, _ in calls] == ["thread/start"]
        assert "modelProvider" not in calls[0][1]

    @pytest.mark.asyncio
    async def test_a_resume_refused_for_its_provider_starts_a_new_thread(self, tmp_agent_dir, sat_config):
        from satellite._vendored.app_server_client import AppServerError
        config = {"cwd_relative": "users/alice", "codex_dir_relative": "users/alice/.codex",
                  "model": "qwen3.6-35b-a3b:latest", "env": {}, "thread_id": "thread-hosted",
                  "local_model_provider": {"base_url": "http://127.0.0.1:11434/v1"}}
        session = CodexSession("sess-moved", tmp_agent_dir, config, sat_config)
        calls: list[tuple[str, dict]] = []

        async def fake_request(method, params=None):
            calls.append((method, params or {}))
            if method == "thread/resume":
                raise AppServerError(-32600, "failed to load configuration: Cannot change this thread's "
                                             "model provider from `openai` to `oto_local` on resume.")
            return {"thread": {"id": "thread-fresh"}}

        session._client = AsyncMock()
        session._client.request = fake_request
        await session._open_thread()
        assert [m for m, _ in calls] == ["thread/resume", "thread/start"]
        assert "modelProvider" not in calls[1][1]
        assert session.thread_id == "thread-fresh" and session.resume_refused is True

    @pytest.mark.asyncio
    async def test_start_opens_new_thread_when_none(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-new", tmp_agent_dir, codex_config, sat_config)

        calls: list[tuple[str, dict]] = []
        mock_client = AsyncMock()
        mock_client.proc = None

        async def fake_request(method, params=None):
            calls.append((method, params or {}))
            return {"thread": {"id": "thread-fresh"}}

        mock_client.request = fake_request

        c1, c2, c3 = _patch_daemon(session, mock_client)
        with c1, c2, c3:
            await session.start()
            await session.close()

        methods = [m for m, _ in calls]
        assert "thread/start" in methods
        assert "thread/resume" not in methods
        start_params = next(p for m, p in calls if m == "thread/start")
        assert start_params.get("cwd") == str(tmp_agent_dir / "users" / "alice")
        assert session.thread_id == "thread-fresh"


class TestCodexSessionControlRequest:
    @pytest.mark.asyncio
    async def test_set_model_updates_config(self, tmp_agent_dir, codex_config, sat_config):
        """set_model is stored as a per-turn override (applied on the next
        turn/start — no daemon respawn)."""
        session = CodexSession("sess-1", tmp_agent_dir, codex_config, sat_config)
        await session.send_control_request("set_model", model="gpt-4.1-mini")
        assert session.config["model"] == "gpt-4.1-mini"

    @pytest.mark.asyncio
    async def test_set_permission_mode_updates_sandbox(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-1", tmp_agent_dir, codex_config, sat_config)
        await session.send_control_request("set_permission_mode", sandbox_mode="danger-full-access")
        assert session.config["sandbox_mode"] == "danger-full-access"

    @pytest.mark.asyncio
    async def test_plan_follows_the_live_sandbox_unless_a_judge(self, tmp_agent_dir, codex_config, sat_config):
        """A mode change carries the sandbox alone: with no shipped mode (the
        proxy ships one only for a judge) plan follows it both ways."""
        session = CodexSession("sess-1", tmp_agent_dir, {**codex_config, "permission_mode": "",
                                                         "sandbox_mode": "read-only"}, sat_config)
        assert session._plan_mode(session.config["sandbox_mode"]) is True
        await session.send_control_request("set_permission_mode", sandbox_mode="workspace-write")
        assert session._plan_mode(session.config["sandbox_mode"]) is False
        await session.send_control_request("set_permission_mode", sandbox_mode="read-only")
        assert session._plan_mode(session.config["sandbox_mode"]) is True
        judge = CodexSession("sess-2", tmp_agent_dir, {**codex_config, "permission_mode": "judge",
                                                       "sandbox_mode": "read-only"}, sat_config)
        assert judge._plan_mode("read-only") is False


class TestTurnParams:
    @pytest.mark.asyncio
    async def test_every_turn_asks_for_the_reasoning_summary_and_keeps_the_effort(
            self, tmp_agent_dir, codex_config, sat_config):
        """Twin of the proxy's turn params: Codex's catalog defaults every
        hosted model to no summary, so the turn asks for one."""
        session = CodexSession("sess-sum", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "t1"
        sent: list = []

        async def fake_request(method, params=None):
            sent.append((method, params))
            session._main_turn_done.set()
            return {"turn": {"id": "u1"}}

        session._client = AsyncMock()
        session._client.request = fake_request
        await asyncio.wait_for(session._run_turn_locked("hello"), 5)
        (method, params), = sent
        assert method == "turn/start"
        assert params["summary"] == "auto"
        assert params["effort"] == "high"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode,sandbox,word", [
        ("plan", "read-only", "plan"), ("autoReview", "workspace-write", "default")])
    async def test_every_turn_sends_its_collaboration_mode_where_codex_reads_it(
            self, tmp_agent_dir, codex_config, sat_config, mode, sandbox, word):
        """Twin of the proxy's: turn/start's experimental top-level
        ``collaborationMode`` with the model it requires (no ``settings`` key
        in the protocol), the shipped effort, the mode's built-in text."""
        session = CodexSession("sess-cm", tmp_agent_dir, {
            **codex_config, "permission_mode": mode, "sandbox_mode": sandbox}, sat_config)
        session.thread_id = "t1"
        sent: list = []

        async def fake_request(method, params=None):
            sent.append((method, params))
            session._main_turn_done.set()
            return {"turn": {"id": "u1"}}

        session._client = AsyncMock()
        session._client.request = fake_request
        await asyncio.wait_for(session._run_turn_locked("hello"), 5)
        (_method, params), = sent
        assert "settings" not in params
        assert params["collaborationMode"] == {"mode": word, "settings": {
            "model": "gpt-5.4", "reasoning_effort": "high", "developer_instructions": None}}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["ask", "autoReview"])
    async def test_a_turns_box_has_no_network_in_any_mode(
            self, tmp_agent_dir, codex_config, sat_config, mode):
        """Ask too. The platform's card judges a command before it runs, and
        Codex calls no hook for text typed into a running terminal: with the
        network on in the box, a typed command reached a host with nobody
        asked. Off, a command that needs a host crosses the box, and the
        crossing raises the platform's card. A mode change moves the next
        turn's reviewer, never the box's network."""
        from satellite._vendored.codex_approvals import build_sandbox_policy
        session = CodexSession("sess-net", tmp_agent_dir, {
            **codex_config, "permission_mode": mode, "sandbox_mode": "workspace-write"}, sat_config)
        session.thread_id = "t1"
        session._cwd = tmp_agent_dir / "users" / "alice"
        sent: list = []

        async def fake_request(method, params=None):
            sent.append((method, dict(params or {})))
            session._main_turn_done.set()
            return {"turn": {"id": "u1"}}

        session._client = AsyncMock()
        session._client.request = fake_request
        await asyncio.wait_for(session._run_turn_locked("hello"), 5)
        other = "autoReview" if mode == "ask" else "ask"
        await session.send_control_request(
            "set_permission_mode", sandbox_mode="workspace-write", permission_mode=other)
        await asyncio.wait_for(session._run_turn_locked("again"), 5)
        first, later = [p for m, p in sent if m == "turn/start"]
        policy = first["sandboxPolicy"]
        assert policy == build_sandbox_policy("workspace-write", str(session._cwd))
        assert (policy["type"], policy["networkAccess"], policy["writableRoots"]) == (
            "workspaceWrite", False, [str(session._cwd)])
        assert later["sandboxPolicy"]["networkAccess"] is False
        assert first["approvalsReviewer"] != later["approvalsReviewer"]

    def test_an_unpinned_session_plans_with_the_threads_model(
            self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-cm2", tmp_agent_dir, {
            **codex_config, "model": "", "effort": "", "permission_mode": "plan",
            "sandbox_mode": "read-only"}, sat_config)
        assert session._collaboration_mode("read-only") == {}
        session._note_thread_settings({"model": "gpt-6.1-sol", "reasoningEffort": None})
        assert session._collaboration_mode("read-only") == {"mode": "plan", "settings": {
            "model": "gpt-6.1-sol", "reasoning_effort": None, "developer_instructions": None}}


    def test_only_the_refusal_words_count_as_a_refused_summary(self):
        from satellite.sessions.codex_session import _summary_refused
        refusal = {"message": "unexpected status 400 Bad Request: Your organization must be verified to "
                              "generate reasoning summaries.", "codexErrorInfo": "badRequest"}
        assert _summary_refused({"error": refusal})
        assert _summary_refused({"turn": {"status": "failed", "error": {
            "message": "400 Bad Request: invalid value for reasoning.summary"}}})
        assert not _summary_refused({"error": {"message": "usage limit reached",
                                               "codexErrorInfo": "usageLimitExceeded"}})
        assert not _summary_refused({"error": {"message": "reasoning.summary is great"}})
        assert not _summary_refused(None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error_first", [True, False])
    async def test_a_refused_summary_runs_the_turn_again_without_it_and_never_reaches_the_platform(
            self, tmp_agent_dir, codex_config, sat_config, error_first):
        """An unverified OpenAI organization refuses reasoning summaries (a
        400): the forwarder drops the refused turn, the turn runs once more
        without the summary, and no later turn asks."""
        refusal = {"message": "unexpected status 400 Bad Request: Your organization must be "
                              "verified to generate reasoning summaries.", "codexErrorInfo": "badRequest"}
        session = CodexSession("sess-ref", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "t1"
        forwarded: list = []

        async def forward(event):
            forwarded.append(event)

        session._forward_event = forward
        sent: list = []

        class Client:
            is_alive = True

            def __init__(self):
                self.notif_queue: asyncio.Queue = asyncio.Queue()

            async def request(self, method, params=None):
                sent.append((method, dict(params or {})))
                if len([m for m, _ in sent if m == "turn/start"]) == 1:
                    if error_first:
                        self.notif_queue.put_nowait(("error", {"threadId": "t1", "error": refusal,
                                                               "willRetry": False}))
                    self.notif_queue.put_nowait(("turn/completed", {"threadId": "t1", "turn": {
                        "status": "failed", "error": refusal}}))
                else:
                    self.notif_queue.put_nowait(("turn/completed", {"threadId": "t1",
                                                                    "turn": {"status": "completed"}}))
                return {"turn": {"id": "u1"}}

        session._client = Client()
        forwarder = asyncio.create_task(session._run_forwarder())
        try:
            await asyncio.wait_for(session._run_turn_locked("hello"), 5)
            await asyncio.wait_for(session._run_turn_locked("again"), 5)
        finally:
            forwarder.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await forwarder
        assert [("summary" in p) for _m, p in sent] == [True, False, False]
        assert [e["method"] for e in forwarded] == ["turn/completed", "turn/completed"]
        assert all(e["params"]["turn"]["status"] == "completed" for e in forwarded)


class TestRequestStopTurn:
    def test_accepts_drain_bg_kwarg(self, tmp_agent_dir, codex_config, sat_config):
        """session_manager forwards stop_turn's drain_bg to whichever session type
        holds the id; Codex has no bg-drain concept but must accept the kwarg
        (regression: TypeError on codex sessions when the proxy sent drain_bg)."""
        session = CodexSession("sess-stop", tmp_agent_dir, codex_config, sat_config)
        session.request_stop_turn(drain_bg=True)
        assert session._stop_requested
        assert session._main_turn_done.is_set()


class TestRunTurnSerialization:
    """The per-session _turn_lock must keep two run_turn calls from overlapping.

    Regression for the abort→resend race: the satellite create_tasks every WS
    command and the proxy drops its session lock on abort, so a fast Stop-then-
    send started a second run_turn while the aborted one was still unwinding;
    the two shared _current_turn_id + the single _main_turn_done event, so the
    new turn returned with zero streamed events (daemon ran it, dashboard blank).
    """

    @pytest.mark.asyncio
    async def test_run_turn_serializes_overlapping_calls(
        self, tmp_agent_dir, codex_config, sat_config,
    ):
        session = CodexSession("sess-lock", tmp_agent_dir, codex_config, sat_config)

        active = 0
        max_active = 0
        release = asyncio.Event()

        async def fake_inner(prompt, *, inject_time=False):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await release.wait()  # hold the lock until released
            active -= 1

        with patch.object(session, "_run_turn_locked", side_effect=fake_inner):
            t1 = asyncio.create_task(session.run_turn("A"))
            t2 = asyncio.create_task(session.run_turn("B"))
            await asyncio.sleep(0.02)  # let both reach the lock
            # Only ONE inner body may run; the other is parked on _turn_lock.
            assert active == 1, "second turn entered before the first released"
            assert max_active == 1
            release.set()  # first finishes → second now proceeds
            await asyncio.gather(t1, t2)
        assert max_active == 1

    @pytest.mark.asyncio
    async def test_abort_does_not_acquire_turn_lock(
        self, tmp_agent_dir, codex_config, sat_config,
    ):
        """abort() must stay lock-free — it has to interrupt a turn that is
        HOLDING _turn_lock, so taking the lock would deadlock against the very
        turn it is meant to stop."""
        session = CodexSession("sess-lock2", tmp_agent_dir, codex_config, sat_config)
        await session._turn_lock.acquire()  # simulate a turn in flight
        try:
            mock_client = AsyncMock()
            mock_client.is_alive = True
            session._client = mock_client
            session._current_turn_id = "turn-x"
            # Returns promptly (sends turn/interrupt) without waiting on the lock.
            await asyncio.wait_for(session.abort(), timeout=1.0)
            mock_client.request.assert_awaited()  # turn/interrupt was issued
        finally:
            session._turn_lock.release()


class _Daemon:
    """A stand-in app-server client: ``turn/start`` answers a turn id,
    ``turn/interrupt`` does what ``interrupt`` says (``"timeout"``, ``"error"``
    or ``"ok"``), and a close ends it."""

    def __init__(self, interrupt: str = "ok", turn_id: str = "turn-1"):
        self.interrupt, self.turn_id = interrupt, turn_id
        self.proc = None
        self.notif_queue: asyncio.Queue = asyncio.Queue()
        self.closed = False
        self.requests: list[str] = []

    @property
    def is_alive(self) -> bool:
        return not self.closed

    async def request(self, method, params=None, *, timeout=None):
        from satellite._vendored.app_server_client import AppServerError
        self.requests.append(method)
        if method == "turn/start":
            return {"turn": {"id": self.turn_id}}
        if method == "turn/interrupt" and self.interrupt == "timeout":
            raise AppServerError(f"codex: turn/interrupt timed out after {timeout}s")
        if method == "turn/interrupt" and self.interrupt == "error":
            raise AppServerError("codex: turn/interrupt failed: no active turn")
        return {}

    async def close(self):
        self.closed = True


async def _until(check, what: str) -> None:
    for _ in range(200):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError(what)


class TestAnInterruptThatIsNotAnswered:
    """A turn waits for the daemon's ``turn/completed`` under the session's
    turn lock. A daemon that does not take the interrupt (no answer, or an
    error while the turn stays open) never sends it: the turn kept the lock
    and every later message waited behind it, a Stop included. The daemon is
    dropped, the thread kept, and the next turn re-warms with the thread."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("answer", ["timeout", "error"])
    async def test_the_turn_ends_and_the_next_one_starts(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch, answer):
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_INTERRUPT_SETTLE_S", 0.05)
        session = CodexSession("sess-wedge", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "thread-9"
        wedged = _Daemon(interrupt=answer)
        session._client = wedged
        session._forwarder_task = asyncio.create_task(session._run_forwarder())
        first = asyncio.create_task(session.run_turn("A"))
        await _until(lambda: session._current_turn_id == "turn-1", "the turn never started")
        await asyncio.wait_for(session.abort(), 5)
        await asyncio.wait_for(first, 5)                   # the wait ended: the lock is free
        assert wedged.closed and not session._turn_lock.locked()
        assert session.thread_id == "thread-9" and not session._closed
        # What the turn's end tells the platform: its own interrupt ended it.
        assert session.take_turn_end() == {"reason": "interrupted"}
        assert session.take_turn_end() == {}
        # The next message re-warms the daemon on the same thread and runs.
        fresh = _Daemon(turn_id="turn-2")
        started: list[str] = []

        async def _start():
            started.append(session.thread_id)
            session._client = fresh
        with patch.object(session, "start", side_effect=_start):
            second = asyncio.create_task(session.run_turn("B"))
            await _until(lambda: session._current_turn_id == "turn-2", "the next turn never started")
            session._main_turn_done.set()
            await asyncio.wait_for(second, 5)
        assert started == ["thread-9"] and fresh.requests == ["turn/start"]

    @pytest.mark.asyncio
    async def test_two_stops_drop_the_daemon_once_and_the_next_turn_waits(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch):
        """Two Stops while the interrupt goes unanswered both reach the drop.
        The real client is marked closed at its close's first line and then
        takes a while to die: the second drop met a closed client, ended the
        turn's wait at once, and the first drop's end later ended the next
        turn's wait, with no ``turn/completed``."""
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_INTERRUPT_SETTLE_S", 0.05)

        class _SlowDeath(_Daemon):
            def __init__(self):
                super().__init__(interrupt="timeout")
                self.closes, self.dying = 0, asyncio.Event()

            async def close(self):
                self.closes += 1
                if self.closed:
                    return
                self.closed = True
                await self.dying.wait()

        session = CodexSession("sess-twice", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "thread-9"
        wedged = _SlowDeath()
        session._client = wedged
        session._forwarder_task = asyncio.create_task(session._run_forwarder())
        first = asyncio.create_task(session.run_turn("A"))
        await _until(lambda: session._current_turn_id == "turn-1", "the turn never started")
        stops = [asyncio.create_task(session.abort())]
        await asyncio.sleep(0.05)
        stops.append(asyncio.create_task(session.abort()))
        await _until(lambda: wedged.closes >= 1, "the daemon was never dropped")
        await asyncio.sleep(0.2)
        assert wedged.closes == 1 and not first.done()     # one drop, still dying
        wedged.dying.set()
        await asyncio.wait_for(asyncio.gather(first, *stops), 5)
        fresh = _Daemon(turn_id="turn-2")

        async def _start():
            session._client = fresh
        with patch.object(session, "start", side_effect=_start):
            second = asyncio.create_task(session.run_turn("B"))
            await _until(lambda: session._current_turn_id == "turn-2", "the next turn never started")
            await asyncio.sleep(0.2)
            assert not second.done()                       # it waits for its own end
            session._main_turn_done.set()
            await asyncio.wait_for(second, 5)

    @pytest.mark.asyncio
    async def test_a_stop_whose_turn_was_replaced_drops_nothing(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch):
        """The interrupt's error arrives after its turn ended and the next
        one started: the daemon answers the next turn, so it stays."""
        from satellite._vendored.app_server_client import AppServerError
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_INTERRUPT_SETTLE_S", 0.05)

        class _LateError(_Daemon):
            def __init__(self):
                super().__init__()
                self.answer = asyncio.Event()

            async def request(self, method, params=None, *, timeout=None):
                if method == "turn/interrupt":
                    self.requests.append(method)
                    await self.answer.wait()
                    raise AppServerError("codex: turn/interrupt failed: no active turn")
                return await super().request(method, params, timeout=timeout)

        session = CodexSession("sess-late", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "thread-9"
        daemon = _LateError()
        session._client = daemon
        session._forwarder_task = asyncio.create_task(session._run_forwarder())
        first = asyncio.create_task(session.run_turn("A"))
        await _until(lambda: session._current_turn_id == "turn-1", "the turn never started")
        stop = asyncio.create_task(session.abort())
        await _until(lambda: "turn/interrupt" in daemon.requests, "no interrupt was sent")
        daemon.notif_queue.put_nowait(("turn/completed", {"threadId": "thread-9", "turn": {"id": "turn-1"}}))
        await asyncio.wait_for(first, 5)
        daemon.turn_id = "turn-2"
        second = asyncio.create_task(session.run_turn("B"))
        await _until(lambda: session._current_turn_id == "turn-2", "the next turn never started")
        daemon.answer.set()
        await asyncio.wait_for(stop, 5)
        assert not daemon.closed and not second.done() and session.take_turn_end() == {}
        daemon.notif_queue.put_nowait(("turn/completed", {"threadId": "thread-9", "turn": {"id": "turn-2"}}))
        await asyncio.wait_for(second, 5)
        await session._stop_forwarder()

    @pytest.mark.asyncio
    async def test_an_error_for_a_turn_that_just_ended_keeps_the_daemon(
            self, tmp_agent_dir, codex_config, sat_config):
        """The turn completed while the interrupt was on its way: the daemon
        answers an error and its ``turn/completed`` ends the wait by itself."""
        session = CodexSession("sess-race", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "thread-9"
        daemon = _Daemon(interrupt="error")
        session._client = daemon
        session._forwarder_task = asyncio.create_task(session._run_forwarder())
        turn = asyncio.create_task(session.run_turn("A"))
        await _until(lambda: session._current_turn_id == "turn-1", "the turn never started")
        daemon.notif_queue.put_nowait(("turn/completed", {"threadId": "thread-9", "turn": {"id": "turn-1"}}))
        await asyncio.wait_for(session.abort(), 5)
        await asyncio.wait_for(turn, 5)
        assert not daemon.closed and session.take_turn_end() == {}
        await session._stop_forwarder()

    @pytest.mark.asyncio
    async def test_an_answered_interrupt_keeps_the_daemon(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-ok", tmp_agent_dir, codex_config, sat_config)
        daemon = _Daemon()
        session._client = daemon
        session._current_turn_id = "turn-1"
        await asyncio.wait_for(session.abort(), 5)
        assert daemon.requests == ["turn/interrupt"] and not daemon.closed
        assert session.take_turn_end() == {}


class _SlowStart(_Daemon):
    """A daemon whose ``turn/start`` answers when ``answer`` is set, each
    start with the next turn id."""

    def __init__(self):
        super().__init__()
        self.answer = asyncio.Event()
        self.interrupted: list[str] = []
        self._n = 0

    async def request(self, method, params=None, *, timeout=None):
        if method == "turn/start":
            self.requests.append(method)
            await self.answer.wait()
            self._n += 1
            return {"turn": {"id": f"turn-{self._n}"}}
        if method == "turn/interrupt":
            self.interrupted.append(params["turnId"])
        return await super().request(method, params, timeout=timeout)


class TestAStopDuringATurnsStart:
    """A Stop pressed while the turn is inside its ``turn/start`` has no turn
    id to interrupt yet. It was dropped, and the turn streamed on until the
    platform's watchdog killed the session. It waits for the id, a short
    bounded time, then interrupts."""

    @pytest.mark.asyncio
    async def test_the_interrupt_waits_for_the_turns_id(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-d6", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "thread-9"
        daemon = _SlowStart()
        session._client = daemon
        turn = asyncio.create_task(session.run_turn("A"))
        await _until(lambda: daemon.requests == ["turn/start"], "the turn never asked to start")
        assert session._current_turn_id is None
        stop = asyncio.create_task(session.abort())
        await asyncio.sleep(0.05)
        assert not stop.done() and daemon.interrupted == []      # no id yet: it waits
        daemon.answer.set()
        await asyncio.wait_for(stop, 5)
        assert daemon.interrupted == ["turn-1"]
        session._main_turn_done.set()
        await asyncio.wait_for(turn, 5)

    @pytest.mark.asyncio
    async def test_the_wait_is_bounded_and_a_stop_with_no_turn_does_nothing(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch):
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_TURN_ID_WAIT_S", 0.1)
        session = CodexSession("sess-d6b", tmp_agent_dir, codex_config, sat_config)
        daemon = _SlowStart()
        session._client = daemon
        await asyncio.wait_for(session.abort(), 1)            # no turn at all: at once
        assert daemon.interrupted == []
        turn = asyncio.create_task(session.run_turn("A"))
        await _until(lambda: daemon.requests == ["turn/start"], "the turn never asked to start")
        await asyncio.wait_for(session.abort(), 2)            # the start never answers: the wait ends
        assert daemon.interrupted == [] and not daemon.closed
        turn.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await turn

    @pytest.mark.asyncio
    async def test_a_turn_started_again_takes_its_stop_on_its_own_id(self, tmp_agent_dir, codex_config, sat_config):
        """The turn the API refused the summary for runs again under a new
        id: a Stop in that second start interrupts the new turn, never the
        one that already ended."""
        session = CodexSession("sess-d6c", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "thread-9"
        daemon = _SlowStart()
        daemon.answer.set()
        session._client = daemon
        turn = asyncio.create_task(session.run_turn("A"))
        await _until(lambda: session._current_turn_id == "turn-1", "the turn never started")
        daemon.answer.clear()
        session._summary_retry = True
        session._main_turn_done.set()                        # the refused turn's end
        await _until(lambda: daemon.requests == ["turn/start", "turn/start"], "the turn never started again")
        stop = asyncio.create_task(session.abort())
        await asyncio.sleep(0.05)
        assert daemon.interrupted == []
        daemon.answer.set()
        await asyncio.wait_for(stop, 5)
        assert daemon.interrupted == ["turn-2"]
        session._main_turn_done.set()
        await asyncio.wait_for(turn, 5)


class TestTheDaemonExitsInATurn:
    """The daemon went while a turn waited for it. The turn's end says the
    engine exited, with its exit code, and the platform is sent no error of
    the machine's own making beside it (it read two endings for one turn).
    Between turns nothing waits: the platform hears the error as before."""

    @pytest.mark.asyncio
    async def test_the_turns_end_says_exited_with_the_code(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-exit", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "thread-9"
        daemon = _Daemon()
        daemon.proc = SimpleNamespace(returncode=101, pid=1)
        daemon.last_stderr_line = "thread 'main' panicked at core/src/codex.rs"
        session._client = daemon
        forwarded: list[dict] = []

        async def _forward(event):
            forwarded.append(event)
        session.set_event_forwarder(_forward)
        session._forwarder_task = asyncio.create_task(session._run_forwarder())
        turn = asyncio.create_task(session.run_turn("A"))
        await _until(lambda: session._current_turn_id == "turn-1", "the turn never started")
        daemon.notif_queue.put_nowait(("item/completed", {"threadId": "thread-9", "item": {"id": "i1"}}))
        daemon.notif_queue.put_nowait(("__daemon_exit__", {}))
        await asyncio.wait_for(turn, 5)
        assert [e["method"] for e in forwarded] == ["item/completed"]
        assert session.take_turn_end() == {"reason": "exited", "exit_code": 101,
                                           "last_line": "thread 'main' panicked at core/src/codex.rs"}

    @pytest.mark.asyncio
    async def test_between_turns_the_platform_hears_the_error_as_before(
            self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-exit2", tmp_agent_dir, codex_config, sat_config)
        daemon = _Daemon()
        session._client = daemon
        forwarded: list[dict] = []

        async def _forward(event):
            forwarded.append(event)
        session.set_event_forwarder(_forward)
        daemon.notif_queue.put_nowait(("__daemon_exit__", {}))
        await asyncio.wait_for(session._run_forwarder(), 5)
        assert [e["method"] for e in forwarded] == ["error"]
        assert session.take_turn_end() == {}


class TestConnectReportAndRevive:
    """What the connect report reads off a Codex session, and a revive that
    had to open a new thread telling the platform before the turn's events
    (it routes them by thread)."""

    @pytest.mark.asyncio
    async def test_the_report_properties(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-r", tmp_agent_dir, codex_config, sat_config)
        assert session.resume_handle == ""
        session.thread_id = "thread-7"
        session._mcp_server_names = ["file-tools"]
        assert session.resume_handle == "thread-7"
        assert session.mcp_server_names == ["file-tools"]
        assert session.turn_active is False
        async with session._turn_lock:
            assert session.turn_active is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("new_thread, told", [("thread-new", True), ("thread-old", False)])
    async def test_a_revive_on_a_new_thread_is_announced_first(
            self, tmp_agent_dir, codex_config, sat_config, new_thread, told):
        session = CodexSession("sess-rv", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "thread-old"
        dead = AsyncMock()
        dead.is_alive = False
        session._client = dead
        forwarded: list[dict] = []

        async def _forward(event):
            forwarded.append(event)
        session.set_event_forwarder(_forward)

        class _TurnStarted(Exception):
            pass
        fresh = AsyncMock()
        fresh.is_alive = True
        fresh.request.side_effect = _TurnStarted()

        async def _start():
            session._client = fresh
            session.thread_id = new_thread

        with patch.object(session, "start", side_effect=_start):
            with pytest.raises(_TurnStarted):
                await session._run_turn_locked("go on")
        assert forwarded == ([{"type": "_resume_handle", "handle": "thread-new", "resumed": False}]
                             if told else [])


class TestAskQuestionRemote:
    """The remote request_user_input bridge: POST the questions to the proxy's
    /v1/hooks/codex-question and return the answers MAP; fail-closed to empty
    answers (never hang the held turn) on any missing-coords/transport error."""

    def _session(self, tmp_agent_dir, codex_config, sat_config, *, coords=True):
        session = CodexSession("sess-q", tmp_agent_dir, codex_config, sat_config)
        if coords:
            session._proxy_url = "http://127.0.0.1:9"
            session._proxy_api_key = "tok"
        return session

    @pytest.mark.asyncio
    async def test_returns_answers_on_200(self, tmp_agent_dir, codex_config, sat_config):
        session = self._session(tmp_agent_dir, codex_config, sat_config)
        answers = {"color": {"answers": ["Dark"]}}

        class _Resp:
            status = 200
            async def text(self): return json.dumps({"answers": answers})
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        class _Http:
            def post(self, *a, **k): return _Resp()
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        with patch("aiohttp.ClientSession", lambda *a, **k: _Http()):
            got = await session._ask_question_remote([{"id": "color"}])
        assert got == answers

    @pytest.mark.asyncio
    async def test_no_coords_returns_empty(self, tmp_agent_dir, codex_config, sat_config):
        session = self._session(tmp_agent_dir, codex_config, sat_config, coords=False)
        assert await session._ask_question_remote([{"id": "x"}]) == {}

    @pytest.mark.asyncio
    async def test_non_200_returns_empty(self, tmp_agent_dir, codex_config, sat_config):
        session = self._session(tmp_agent_dir, codex_config, sat_config)

        class _Resp:
            status = 500
            async def json(self): return {}
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        class _Http:
            def post(self, *a, **k): return _Resp()
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        with patch("aiohttp.ClientSession", lambda *a, **k: _Http()):
            assert await session._ask_question_remote([{"id": "x"}]) == {}

    @pytest.mark.asyncio
    async def test_transport_error_returns_empty(self, tmp_agent_dir, codex_config, sat_config,
                                                 monkeypatch):
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_HOOK_BACKOFF", (0.01,))
        monkeypatch.setattr(cs, "_HOOK_HOLD_S", 0.05)  # held, then empty
        session = self._session(tmp_agent_dir, codex_config, sat_config)

        class _Http:
            def post(self, *a, **k): raise RuntimeError("boom")
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        with patch("aiohttp.ClientSession", lambda *a, **k: _Http()):
            assert await session._ask_question_remote([{"id": "x"}]) == {}


# ---------------------------------------------------------------------------
# Interactive TUI config header — satellite twin of the proxy writer
# ---------------------------------------------------------------------------

def test_pty_config_toml_header_keys():
    from satellite.terminal.codex_pty_session import _build_codex_config_toml
    from satellite.tests._toml import toml_loads
    cfg = toml_loads(_build_codex_config_toml("/home/u/work", ""))
    # Root keys must parse at root (not swallowed by a [table] header): the
    # update check would break the version pin, the suppress key pairs with
    # the request_user_input feature flag below.
    assert cfg["check_for_update_on_startup"] is False
    assert cfg["suppress_unstable_features_warning"] is True
    assert cfg["features"]["plugins"] is False
    assert cfg["features"]["hooks"] is True
    assert cfg["features"]["default_mode_request_user_input"] is True
    assert cfg["projects"]["/home/u/work"]["trust_level"] == "trusted"
    # Codex 0.152.0 made update_plan opt-in — the plan tool stays on.
    assert cfg["tools"]["update_plan"]["enabled"] is True
    # No local endpoint in the payload → no selector and no provider table.
    assert "model_provider" not in cfg
    assert "model_providers" not in cfg
    # Without a codex_dir no worktree root either.
    assert "desktop" not in cfg


def test_pty_config_toml_puts_codex_worktrees_beside_the_codex_dir():
    # Twin of the proxy writer: Codex 0.162's managed worktrees (TUI tools)
    # default to $CODEX_HOME/worktrees, the protected .codex dir; the root is
    # the hidden sibling at the scope root, satellite-absolute as Codex needs.
    from pathlib import Path

    from satellite.terminal.codex_pty_session import _build_codex_config_toml
    from satellite.tests._toml import toml_loads
    text = _build_codex_config_toml(
        "/home/u/work", "", codex_dir=Path("/home/u/.oto-dock/agents/pa/users/u/.codex"),
    )
    cfg = toml_loads(text)
    assert cfg["desktop"]["git-worktree-root"] == "/home/u/.oto-dock/agents/pa/users/u/.codex-worktrees"
    # Twin of the proxy writer: no model picker near a limit.
    assert cfg["notice"]["hide_rate_limit_model_nudge"] is True
    # A table, after the trust table and before any MCP section.
    assert text.index("[desktop]") > text.index("[projects.")
    assert cfg["projects"]["/home/u/work"]["trust_level"] == "trusted"


# ---------------------------------------------------------------------------
# Local OpenAI-compatible endpoint carried in the start payload
# (``local_model_provider``) — twin of the proxy's provider block
# ---------------------------------------------------------------------------

_LOCAL = {"base_url": "http://192.168.1.30:8080/v1", "env_key": "OTO_LOCAL_API_KEY"}


_CATALOG = '{"models": [{"slug": "qwen3.6-35b-a3b", "supports_search_tool": true}]}\n'
_LOCAL_FULL = {
    "base_url": "http://127.0.0.1:11434/v1", "env_key": "",
    "stream_idle_timeout_ms": 1800000, "catalog_json": _CATALOG,
}


def test_local_provider_toml_shapes():
    from satellite.sessions.codex_files import local_provider_toml
    assert local_provider_toml(None) == ("", "")
    assert local_provider_toml({}) == ("", "")
    assert local_provider_toml({"base_url": "  "}) == ("", "")
    root, table = local_provider_toml({"base_url": 'http://h/v1"x', "env_key": ""})
    assert root == 'model_provider = "oto_local"'
    assert 'base_url = "http://h/v1\\"x"' in table
    assert 'wire_api = "responses"' in table
    # Keyless → no env_key line (codex-rs refuses a provider naming an unset var).
    assert "env_key" not in table
    # A 0.5.116-era payload (no timeout, no catalog) → neither line.
    assert "stream_idle_timeout_ms" not in table
    assert "model_catalog_json" not in root
    _, keyed = local_provider_toml(_LOCAL)
    assert 'env_key = "OTO_LOCAL_API_KEY"' in keyed


def test_local_provider_toml_catalog_and_idle_timeout(tmp_path):
    from satellite.sessions.codex_files import local_provider_toml
    from satellite.tests._toml import toml_loads
    codex_dir = tmp_path / "users" / "alice" / ".codex"
    root, table = local_provider_toml(_LOCAL_FULL, codex_dir)
    cfg = toml_loads(root + "\n" + table + "\n")
    # Both root keys precede the table; the catalog path is this host's
    # absolute CODEX_HOME path (TOML-escaped, so a Windows path round-trips).
    assert cfg["model_provider"] == "oto_local"
    assert cfg["model_catalog_json"] == str(codex_dir / "models.json")
    assert cfg["model_providers"]["oto_local"]["stream_idle_timeout_ms"] == 1800000
    assert "env_key" not in cfg["model_providers"]["oto_local"]
    win = Path(r"C:\Users\d\.codex") if sys.platform == "win32" else None
    if win is not None:
        assert toml_loads(local_provider_toml(_LOCAL_FULL, win)[0])["model_catalog_json"] == str(win / "models.json")
    # No codex_dir (a caller without a CODEX_HOME) or an empty catalog → no key.
    assert "model_catalog_json" not in local_provider_toml(_LOCAL_FULL)[0]
    assert "model_catalog_json" not in local_provider_toml(dict(_LOCAL_FULL, catalog_json=""), codex_dir)[0]
    # A garbage timeout is ignored rather than breaking the TOML.
    _, bad = local_provider_toml(dict(_LOCAL_FULL, stream_idle_timeout_ms="soon"), codex_dir)
    assert "stream_idle_timeout_ms" not in bad


def test_write_or_drop_model_catalog(tmp_path):
    from satellite.sessions.codex_files import write_or_drop_model_catalog
    write_or_drop_model_catalog(tmp_path, _LOCAL_FULL)
    path = tmp_path / "models.json"
    assert path.read_text(encoding="utf-8") == _CATALOG
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o600
    # A session without one removes the previous session's file.
    write_or_drop_model_catalog(tmp_path, {"base_url": "http://h/v1", "catalog_json": ""})
    assert not path.exists()
    write_or_drop_model_catalog(tmp_path, None)
    assert not path.exists()


def test_pty_config_toml_local_provider_block(tmp_path):
    from satellite.terminal.codex_pty_session import _build_codex_config_toml
    from satellite.tests._toml import toml_loads
    text = _build_codex_config_toml(
        "/home/u/work", '[mcp_servers.task-mcp]\ncommand = "python3"',
        local_provider=_LOCAL,
    )
    cfg = toml_loads(text)
    # The selector is a ROOT key: it parses at root, i.e. precedes every table.
    assert cfg["model_provider"] == "oto_local"
    assert text.index('model_provider = "oto_local"') < text.index("[memories]")
    prov = cfg["model_providers"]["oto_local"]
    assert prov["base_url"] == "http://192.168.1.30:8080/v1"
    assert prov["wire_api"] == "responses"
    assert prov["env_key"] == "OTO_LOCAL_API_KEY"
    # Header keys unchanged; the MCP section survives after the provider table.
    assert cfg["features"]["hooks"] is True
    assert cfg["projects"]["/home/u/work"]["trust_level"] == "trusted"
    assert cfg["mcp_servers"]["task-mcp"]["command"] == "python3"
    # With the catalog + timeout (0.5.117 payload): the catalog root key sits
    # with the other root keys and the timeout in the provider table.
    text = _build_codex_config_toml(
        "/home/u/work", "", local_provider=_LOCAL_FULL, codex_dir=tmp_path,
    )
    cfg = toml_loads(text)
    assert cfg["model_catalog_json"] == str(tmp_path / "models.json")
    assert text.index("model_catalog_json") < text.index("[memories]")
    assert cfg["model_providers"]["oto_local"]["stream_idle_timeout_ms"] == 1800000


class TestCodexSessionLocalProvider:
    """Headless app-server path: the provider block lands in config.toml, the
    file is ALWAYS written (a hosted session never inherits a stale block), and
    the proxy's leading [features] block keeps the root key first."""

    def _config(self, **overrides):
        base = {
            "cwd_relative": "users/alice",
            "codex_dir_relative": "users/alice/.codex",
            "system_prompt": "You are a test agent.",
            "agents_md_content": "# Test Agent",
            "mcp_config_toml": '[mcp_servers.task-mcp]\ncommand = "python3"',
            "model": "qwen3.6-35b-a3b",
            "env": {"PROXY_URL": "http://100.1.2.3:8400", "PROXY_API_KEY": "test-key",
                    "OTO_CLI_TOKEN": "cli-test-token"},
        }
        base.update(overrides)
        return base

    async def _start(self, tmp_agent_dir, sat_config, config) -> Path:
        session = CodexSession("sess-lp", tmp_agent_dir, config, sat_config)
        mock_client = AsyncMock()
        mock_client.proc = None

        async def fake_request(method, params=None):
            return {"thread": {"id": "thread-lp"}}

        mock_client.request = fake_request
        c1, c2, c3 = _patch_daemon(session, mock_client)
        with c1, c2, c3:
            await session.start()
            await session.close()
        return tmp_agent_dir / "users" / "alice" / ".codex" / "config.toml"

    @pytest.mark.asyncio
    async def test_keyed_provider_block_with_mcp_sections(self, tmp_agent_dir, sat_config):
        from satellite.tests._toml import toml_loads
        path = await self._start(
            tmp_agent_dir, sat_config, self._config(local_model_provider=_LOCAL),
        )
        text = path.read_text()
        cfg = toml_loads(text)
        assert cfg["model_provider"] == "oto_local"
        # Root keys (the headless header's cap + the provider's) precede every
        # [table] header.
        assert text.index('model_provider = "oto_local"') < text.index("[")
        assert cfg["project_doc_max_bytes"] == 300000
        # The [tools] table sits between the root keys and the MCP sections.
        assert cfg["tools"]["update_plan"]["enabled"] is True
        assert text.index("[tools]") < text.index("[mcp_servers")
        prov = cfg["model_providers"]["oto_local"]
        assert prov["base_url"] == "http://192.168.1.30:8080/v1"
        assert prov["wire_api"] == "responses"
        assert prov["env_key"] == "OTO_LOCAL_API_KEY"
        assert "task-mcp" in cfg["mcp_servers"]
        # The provider table closes the file (after every MCP transform).
        assert text.rstrip().endswith('env_key = "OTO_LOCAL_API_KEY"')
        if sys.platform != "win32":
            assert path.stat().st_mode & 0o777 == 0o600
        # A 0.5.116-era payload: no catalog file, no key.
        assert not (path.parent / "models.json").exists()
        assert "model_catalog_json" not in cfg

    @pytest.mark.asyncio
    async def test_catalog_and_idle_timeout_land_in_codex_home(self, tmp_agent_dir, sat_config):
        from satellite.tests._toml import toml_loads
        path = await self._start(
            tmp_agent_dir, sat_config, self._config(local_model_provider=_LOCAL_FULL),
        )
        text = path.read_text()
        cfg = toml_loads(text)
        codex_dir = path.parent
        assert cfg["model_catalog_json"] == str(codex_dir / "models.json")
        assert text.index("model_catalog_json") < text.index("[mcp_servers")
        assert (codex_dir / "models.json").read_text(encoding="utf-8") == _CATALOG
        assert cfg["model_providers"]["oto_local"]["stream_idle_timeout_ms"] == 1800000
        # The warm gate knows the declared servers and the local model.
        assert "task-mcp" in cfg["mcp_servers"]

    @pytest.mark.asyncio
    async def test_hosted_session_drops_a_stale_catalog(self, tmp_agent_dir, sat_config):
        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "models.json").write_text(_CATALOG)
        await self._start(
            tmp_agent_dir, sat_config, self._config(
                mcp_config_toml="", model="gpt-6.1-terra", env={"CODEX_API_KEY": "sk-test"},
            ),
        )
        assert not (codex_dir / "models.json").exists()

    @pytest.mark.asyncio
    async def test_keyless_provider_and_empty_mcp_toml_still_writes(
        self, tmp_agent_dir, sat_config,
    ):
        from satellite.tests._toml import toml_loads
        path = await self._start(
            tmp_agent_dir, sat_config, self._config(
                mcp_config_toml="",
                local_model_provider={"base_url": "http://127.0.0.1:8080/v1", "env_key": ""},
            ),
        )
        cfg = toml_loads(path.read_text())
        assert cfg["model_provider"] == "oto_local"
        assert "env_key" not in cfg["model_providers"]["oto_local"]
        assert "mcp_servers" not in cfg

    @pytest.mark.asyncio
    async def test_root_key_precedes_the_proxys_features_block(
        self, tmp_agent_dir, sat_config,
    ):
        from satellite.tests._toml import toml_loads
        path = await self._start(
            tmp_agent_dir, sat_config, self._config(
                mcp_config_toml=(
                    "[features]\ndefault_mode_request_user_input = true\n\n"
                    '[mcp_servers.task-mcp]\ncommand = "python3"'
                ),
                local_model_provider=_LOCAL,
            ),
        )
        text = path.read_text()
        cfg = toml_loads(text)
        assert cfg["model_provider"] == "oto_local"
        assert text.index("model_provider") < text.index("[features]")
        assert cfg["features"]["default_mode_request_user_input"] is True
        assert cfg["model_providers"]["oto_local"]["base_url"] == _LOCAL["base_url"]

    @pytest.mark.asyncio
    async def test_a_tool_timeout_line_reaches_the_written_config(
        self, tmp_agent_dir, sat_config,
    ):
        # The proxy's ``tool_timeout_sec`` line (a manifest's per-call limit)
        # is not one the satellite's transforms know: the env path
        # translation, the display env and the interceptor wrapper (this
        # server carries the path marker, so it IS wrapped) keep it in the
        # server's own table.
        from satellite.tests._toml import toml_loads
        path = await self._start(
            tmp_agent_dir, sat_config, self._config(
                mcp_config_toml=(
                    "[mcp_servers.video-gen-mcp]\nstartup_timeout_sec = 60\n"
                    'tool_timeout_sec = 600\ncommand = "python3"\nargs = ["server.py"]\n'
                    'env = { "OTO_TOOL_ARG_PATHS" = "[]" }\n\n'
                    '[mcp_servers.task-mcp]\ncommand = "python3"\n'
                ),
            ),
        )
        cfg = toml_loads(path.read_text())
        video = cfg["mcp_servers"]["video-gen-mcp"]
        assert video["tool_timeout_sec"] == 600
        assert video["startup_timeout_sec"] == 60
        assert video["args"][-2:] == ["python3", "server.py"]  # wrapped
        assert "tool_timeout_sec" not in cfg["mcp_servers"]["task-mcp"]

    @pytest.mark.asyncio
    async def test_hosted_session_overwrites_a_stale_provider(
        self, tmp_agent_dir, sat_config,
    ):
        # A local-endpoint session leaves the block behind in the persistent
        # CODEX_HOME; the next hosted session with NO MCP toml must not inherit
        # it — config.toml is always rewritten (empty here).
        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "config.toml").write_text(
            'model_provider = "oto_local"\n\n[model_providers.oto_local]\n'
            'base_url = "http://192.168.1.30:8080/v1"\nenv_key = "OTO_LOCAL_API_KEY"\n'
        )
        from satellite.tests._toml import toml_loads
        path = await self._start(
            tmp_agent_dir, sat_config, self._config(
                mcp_config_toml="", model="gpt-6.1-terra",
                env={"CODEX_API_KEY": "sk-test"},
            ),
        )
        assert path.exists()
        cfg = toml_loads(path.read_text())
        # Only the always-on headless header remains — no provider, no MCPs,
        # no hook floor (an attended session).
        assert cfg == {
            "project_doc_max_bytes": 300000,
            "tools": {"update_plan": {"enabled": True}},
            "memories": {"use_memories": False, "generate_memories": False},
            "features": {"plugins": False, "apps": False, "omit_skill_descriptions": False},
        }

    @pytest.mark.asyncio
    async def test_session_without_oauth_drops_a_stale_auth_json(
        self, tmp_agent_dir, sat_config,
    ):
        # A ChatGPT session left auth.json in the persistent CODEX_HOME; the
        # local-endpoint session that follows carries no auth_json and must not
        # let Codex load (and loop on refreshing) the stale token.
        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "auth.json").write_text(
            '{"auth_mode": "chatgpt", "tokens": {"refresh_token": ""}}'
        )
        await self._start(
            tmp_agent_dir, sat_config, self._config(local_model_provider=_LOCAL),
        )
        assert not (codex_dir / "auth.json").exists()


def test_an_openai_key_rides_the_same_sign_in_file(tmp_path):
    from satellite.sessions import session_homes
    key_file = {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-stand-in"}
    session_homes.write_or_drop_sign_in(tmp_path, "auth.json", key_file, indent=2)
    assert json.loads((tmp_path / "auth.json").read_text()) == key_file
    if sys.platform != "win32":
        assert (tmp_path / "auth.json").stat().st_mode & 0o777 == 0o600


class TestHooksFloor:
    """The PreToolUse permission floor for UNATTENDED remote Codex sessions
    (0.5.118): the proxy's ``codex_hooks_floor`` payload field turns on the
    three per-session pieces — ``[features] hooks = true``, thread-level
    ``bypass_hook_trust`` on thread/start AND thread/resume, and the deny-only
    / no-forward hook env. An attended session (no field) gets none of them
    and keeps the JSON-RPC approval bridge alone."""

    def _config(self, **overrides):
        base = {
            "cwd_relative": "users/alice",
            "codex_dir_relative": "users/alice/.codex",
            "system_prompt": "You are a test agent.",
            "agents_md_content": "# Test Agent",
            "mcp_config_toml": '[mcp_servers.task-mcp]\ncommand = "python3"',
            "model": "gpt-5.6-sol",
            "env": {"PROXY_URL": "http://100.1.2.3:8400", "PROXY_API_KEY": "test-key",
                    "OTO_CLI_TOKEN": "cli-test-token"},
        }
        base.update(overrides)
        return base

    async def _start(self, tmp_agent_dir, sat_config, config):
        """Run start()+close() against the mock daemon; return
        (config.toml text, [(method, params)], daemon env)."""
        session = CodexSession("sess-hf", tmp_agent_dir, config, sat_config)
        calls: list[tuple[str, dict]] = []
        seen_env: dict = {}
        mock_client = AsyncMock()
        mock_client.proc = None

        async def fake_request(method, params=None):
            calls.append((method, params or {}))
            return {"thread": {"id": (params or {}).get("threadId") or "thread-hf"}}

        mock_client.request = fake_request

        async def _connect(env):
            seen_env.update(env)
            session._client = mock_client

        with patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)), \
                patch.object(session, "_warm_mcps", new=AsyncMock()), \
                patch.object(session, "_run_forwarder", new=AsyncMock()):
            await session.start()
            await session.close()
        text = (tmp_agent_dir / "users" / "alice" / ".codex" / "config.toml").read_text()
        return text, calls, seen_env

    @pytest.mark.asyncio
    async def test_floor_writes_the_feature_trusts_the_thread_and_sets_the_env(
        self, tmp_agent_dir, sat_config,
    ):
        from satellite.tests._toml import toml_loads
        text, calls, env = await self._start(
            tmp_agent_dir, sat_config, self._config(codex_hooks_floor=True),
        )
        cfg = toml_loads(text)
        assert cfg["features"] == {"plugins": False, "apps": False, "omit_skill_descriptions": False,
                                   "hooks": True}
        assert text.count("[features]") == 1
        start = next(p for m, p in calls if m == "thread/start")
        assert start["config"] == {"bypass_hook_trust": True}
        assert start["approvalPolicy"] == "on-request"   # mode-derived, unchanged
        assert env["OTO_HOOK_DENY_ONLY"] == "1"
        assert env["OTO_HOOK_NO_FORWARD"] == "1"
        assert env["OTO_SESSION_ID"] == "sess-hf"
        assert env["OTO_CLI_TOKEN"] == "cli-test-token"   # passed on as the platform minted it

    @pytest.mark.asyncio
    async def test_an_attended_chat_runs_the_floor_and_the_hook_judges(self, tmp_agent_dir, sat_config):
        """0.5.143: ``codex_attended_floor`` trusts the hook on the thread;
        from 1.9 the hook judges every call (no session is marked bridged),
        so under Don't Ask the policy is never."""
        from satellite.tests._toml import toml_loads
        text, calls, env = await self._start(tmp_agent_dir, sat_config, self._config(
            codex_attended_floor=True, permission_mode="dontAsk",
            sandbox_mode="danger-full-access"))
        assert toml_loads(text)["features"] == {
            "plugins": False, "apps": False, "omit_skill_descriptions": False, "hooks": True,
        }
        start = next(p for m, p in calls if m == "thread/start")
        assert start["config"] == {"bypass_hook_trust": True}
        assert start["approvalPolicy"] == "never" and start["approvalsReviewer"] == "user"
        assert env["OTO_HOOK_DENY_ONLY"] == "1" and env["OTO_HOOK_NO_FORWARD"] == "1"
        assert "OTO_HOOK_BRIDGED" not in env

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode,sandbox,policy,reviewer", [
        ("ask", "danger-full-access", "never", "user"),
        ("default", "danger-full-access", "never", "user"),
        ("ask", "workspace-write", "on-request", "user"),
        ("autoReview", "workspace-write", "on-request", "auto_review"),
        ("acceptEdits", "workspace-write", "on-request", "auto_review"),
    ])
    async def test_the_mode_picks_the_policy_and_the_reviewer(
            self, tmp_agent_dir, sat_config, mode, sandbox, policy, reviewer):
        """Ask takes its sandbox's policy (the hook judges every call); Auto
        runs on-request with Codex's own reviewer. A word from before 1.9
        reads as its current one."""
        _, calls, _ = await self._start(tmp_agent_dir, sat_config, self._config(
            codex_attended_floor=True, permission_mode=mode, sandbox_mode=sandbox))
        start = next(p for m, p in calls if m == "thread/start")
        assert (start["approvalPolicy"], start["approvalsReviewer"]) == (policy, reviewer)
        assert start["sandbox"] == sandbox

    @pytest.mark.asyncio
    async def test_a_floored_session_never_runs_bridged(self, tmp_agent_dir, sat_config, monkeypatch):
        monkeypatch.setenv("OTO_HOOK_BRIDGED", "1")
        _, _, env = await self._start(tmp_agent_dir, sat_config, self._config(
            codex_hooks_floor=True, codex_attended_floor=False))
        assert "OTO_HOOK_BRIDGED" not in env

    @pytest.mark.asyncio
    async def test_a_mode_change_moves_the_policy_and_plan(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-m", tmp_agent_dir, {
            **codex_config, "codex_attended_floor": True, "permission_mode": "ask",
            "sandbox_mode": "danger-full-access"}, sat_config)
        assert session._approval_policy() == "never"
        await session.send_control_request(
            "set_permission_mode", sandbox_mode="workspace-write", permission_mode="autoReview")
        assert (session._approval_policy(), session._reviewer()) == ("on-request", "auto_review")
        await session.send_control_request(
            "set_permission_mode", sandbox_mode="danger-full-access", permission_mode="dontAsk")
        assert (session._approval_policy(), session._reviewer()) == ("never", "user")
        await session.send_control_request(
            "set_permission_mode", sandbox_mode="read-only", permission_mode="plan")
        assert session._approval_policy() == "on-request" and session._plan_mode("read-only")
        # An older proxy ships no mode: the sandbox decides, as before.
        old = CodexSession("sess-o", tmp_agent_dir, {
            **codex_config, "permission_mode": "", "sandbox_mode": "danger-full-access"}, sat_config)
        assert old._approval_policy() == "never"
        await old.send_control_request("set_permission_mode", sandbox_mode="workspace-write")
        assert old._approval_policy() == "on-request"

    @pytest.mark.asyncio
    async def test_attended_session_gets_none_of_it(self, tmp_agent_dir, sat_config):
        # A proxy that ships no codex_attended_floor (older): the chat runs as
        # before, its hook dormant.
        from satellite.tests._toml import toml_loads
        text, calls, env = await self._start(tmp_agent_dir, sat_config, self._config())
        cfg = toml_loads(text)
        assert cfg["features"] == {"plugins": False, "apps": False, "omit_skill_descriptions": False}
        assert "hooks" not in cfg["features"]
        start = next(p for m, p in calls if m == "thread/start")
        assert "config" not in start
        assert "OTO_HOOK_DENY_ONLY" not in env and "OTO_HOOK_NO_FORWARD" not in env
        assert "OTO_HOOK_BRIDGED" not in env
        # hooks.json is still written (dormant without trust).
        assert (tmp_agent_dir / "users" / "alice" / ".codex" / "hooks.json").exists()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("floor_key", ["codex_hooks_floor", "codex_attended_floor"])
    async def test_resume_carries_the_trust_too(self, tmp_agent_dir, sat_config, floor_key):
        _, calls, _ = await self._start(
            tmp_agent_dir, sat_config,
            self._config(**{floor_key: True}, thread_id="thread-existing"),
        )
        resume = next(p for m, p in calls if m == "thread/resume")
        assert resume["threadId"] == "thread-existing"
        assert resume["config"] == {"bypass_hook_trust": True}

    @pytest.mark.asyncio
    async def test_floor_merges_with_the_proxys_features_block(self, tmp_agent_dir, sat_config):
        from satellite.tests._toml import toml_loads
        text, _, _ = await self._start(
            tmp_agent_dir, sat_config, self._config(
                codex_hooks_floor=True,
                mcp_config_toml=(
                    "[features]\ndefault_mode_request_user_input = true\n\n"
                    '[mcp_servers.task-mcp]\ncommand = "python3"'
                ),
                local_model_provider=_LOCAL,
            ),
        )
        cfg = toml_loads(text)
        assert text.count("[features]") == 1
        assert cfg["features"] == {
            "plugins": False, "apps": False, "omit_skill_descriptions": False,
            "default_mode_request_user_input": True, "hooks": True,
        }
        assert "task-mcp" in cfg["mcp_servers"]
        # Root keys still first, the provider table still closes the file.
        assert text.index("model_provider") < text.index("[")
        assert text.rstrip().endswith('env_key = "OTO_LOCAL_API_KEY"')

    @pytest.mark.asyncio
    async def test_headless_header_matches_the_local_writer(self, tmp_agent_dir, sat_config):
        from satellite.tests._toml import toml_loads
        text, _, _ = await self._start(tmp_agent_dir, sat_config, self._config())
        cfg = toml_loads(text)
        assert cfg["project_doc_max_bytes"] == 300000
        assert cfg["memories"] == {"use_memories": False, "generate_memories": False}
        assert cfg["features"]["plugins"] is False
        assert cfg["tools"]["update_plan"]["enabled"] is True
        assert text.index("project_doc_max_bytes") < text.index("[")


def test_features_table_shapes():
    from satellite.sessions.codex_files import features_table
    mcp = '[mcp_servers.task-mcp]\ncommand = "python3"'
    prepended = "[features]\ndefault_mode_request_user_input = true\n# note\n\n" + mcp
    # The builder's own keys, which lead every table.
    lead = "[features]\nplugins = false\napps = false\nomit_skill_descriptions = false"

    assert features_table(False, "") == (lead, "")
    assert features_table(True, mcp) == (lead + "\nhooks = true", mcp)
    assert features_table(False, prepended) == (lead + "\ndefault_mode_request_user_input = true", mcp)
    assert features_table(True, prepended) == (
        lead + "\ndefault_mode_request_user_input = true\nhooks = true", mcp,
    )
    # A prepended block that is the whole TOML leaves no MCP sections.
    assert features_table(True, "[features]\nhooks = true") == (lead + "\nhooks = true", "")
    # A key the proxy already set is not repeated.
    block, _ = features_table(True, "[features]\nplugins = false\nhooks = true\n\n" + mcp)
    assert block == lead + "\nhooks = true"


class TestRetriedErrorKeepsTheTurn:
    """An ``error`` notification Codex retries (``willRetry`` at the params'
    top level, app-server 0.156.1) does not end the main turn; a final one
    does. Older builds nested the flag in ``error``."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("params,ends", [
        ({"error": {"message": "stream disconnected"}, "threadId": "t1", "turnId": "u1",
          "willRetry": True}, False),
        ({"error": {"message": "stream disconnected", "willRetry": True}}, False),
        ({"error": {"message": "usage limit", "codexErrorInfo": "usageLimitExceeded"},
          "threadId": "t1", "turnId": "u1", "willRetry": False}, True),
    ])
    async def test_only_a_final_error_ends_the_main_turn(
            self, tmp_agent_dir, codex_config, sat_config, params, ends):
        session = CodexSession("sess-r", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "t1"
        forwarded: list = []

        async def forward(event):
            forwarded.append(event)

        session._forward = forward

        class Client:
            def __init__(self):
                self.notif_queue: asyncio.Queue = asyncio.Queue()

        session._client = Client()
        session._client.notif_queue.put_nowait(("error", params))
        task = asyncio.create_task(session._run_forwarder())
        for _ in range(20):
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert forwarded and forwarded[0]["method"] == "error"
        assert session._main_turn_done.is_set() is ends


class _Notifications:
    """The part of the app-server client the forwarder reads."""

    def __init__(self):
        self.notif_queue: asyncio.Queue = asyncio.Queue()


class TestSubAgentThreadNeverEndsTheMainTurn:
    """A sub-agent runs on its own thread and emits its own ``turn/completed``
    (and possibly a final ``error``) while the main turn runs: both are
    forwarded and neither releases the main turn, which ends on the main
    thread's own."""

    @pytest.mark.asyncio
    async def test_only_the_main_threads_end_releases_the_turn(
            self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-sub", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "t-main"
        released: list = []

        async def forward(event):
            released.append((event["method"], event["params"].get("threadId"),
                             session._main_turn_done.is_set()))

        session._forward_event = forward
        session._client = _Notifications()
        q = session._client.notif_queue
        q.put_nowait(("error", {"threadId": "t-sub", "willRetry": False,
                                "error": {"message": "sub boom"}}))
        q.put_nowait(("turn/completed", {"threadId": "t-sub", "turn": {"status": "completed"}}))
        q.put_nowait(("item/completed", {"threadId": "t-main", "item": {
            "type": "agentMessage", "id": "m1", "text": "The sub-agent returned."}}))
        q.put_nowait(("turn/completed", {"threadId": "t-main", "turn": {"status": "completed"}}))
        task = asyncio.create_task(session._run_forwarder())
        for _ in range(20):
            await asyncio.sleep(0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        # Each event as it left for the platform, with the turn still held
        # through the sub-agent's end and the main agent's message after it.
        assert released == [
            ("error", "t-sub", False), ("turn/completed", "t-sub", False),
            ("item/completed", "t-main", False), ("turn/completed", "t-main", False)]
        assert session._main_turn_done.is_set()


class TestRecordingsTheModelHears:
    """``sounds`` (the platform's paths) become one ``localAudio`` item each,
    after the text: translated on a paired computer, as sent on a compute
    machine, and only for a regular file inside the session's workspace.
    Each kept item adds the agent's "You hear" line, by the path the text
    shows, at the end of the text; a dropped one adds none."""

    _FILES = "/users/alice/workspace/uploads/files"

    @staticmethod
    def _heard(*paths) -> str:
        return "\n\n" + "\n".join(f"You hear {p} with this message." for p in paths)

    @staticmethod
    def _recording(agent_dir: Path, rel: str) -> Path:
        path = agent_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"RIFF" + b"\0" * 64)
        return path

    @staticmethod
    async def _turn_input(session, prompt: str = "hello", **kw) -> list:
        sent: list = []

        async def fake_request(method, params=None):
            sent.append((method, params))
            session._main_turn_done.set()
            return {"turn": {"id": "u1"}}

        session.thread_id = "t1"
        session._client = AsyncMock()
        session._client.request = fake_request
        await asyncio.wait_for(session.run_turn(prompt, **kw), 5)
        (method, params), = sent
        assert method == "turn/start"
        return params["input"]

    @pytest.mark.asyncio
    async def test_the_items_follow_the_text_in_their_order_translated(
            self, tmp_agent_dir, codex_config, sat_config):
        b = self._recording(tmp_agent_dir, "users/alice/workspace/uploads/files/b.wav")
        a = self._recording(tmp_agent_dir, "users/alice/workspace/uploads/files/a.m4a")
        session = CodexSession("sess-snd", tmp_agent_dir, codex_config, sat_config)
        session._username = "alice"
        prompt = f"Listen.\n- {self._FILES}/b.wav\n- {self._FILES}/a.m4a"
        items = await self._turn_input(session, prompt,
                                       sounds=[f"{self._FILES}/b.wav", f"{self._FILES}/a.m4a"])
        here = f"{tmp_agent_dir}{self._FILES}"
        assert items[0]["type"] == "text" and f"{here}/b.wav" in items[0]["text"]
        assert items[1:] == [{"type": "localAudio", "path": str(b.resolve())},
                             {"type": "localAudio", "path": str(a.resolve())}]
        assert items[0]["text"].endswith(f"/files/a.m4a{self._heard(f'{here}/b.wav', f'{here}/a.m4a')}")

    @pytest.mark.asyncio
    async def test_the_line_names_the_path_the_text_shows_and_the_item_the_real_one(
            self, tmp_path, codex_config, sat_config):
        """The agent's folder behind a link: the line names the link's path,
        as the text's path line does, and the item the file's real path."""
        note = self._recording(tmp_path / "disk", "users/alice/workspace/uploads/files/a.m4a")
        (tmp_path / "test-agent").symlink_to(tmp_path / "disk", target_is_directory=True)
        session = CodexSession("sess-snd6", tmp_path / "test-agent", codex_config, sat_config)
        items = await self._turn_input(session, f"- {self._FILES}/a.m4a", sounds=[f"{self._FILES}/a.m4a"])
        shown = f"{tmp_path}/test-agent{self._FILES}/a.m4a"
        assert items[0]["text"] == f"- {shown}{self._heard(shown)}"
        assert items[1:] == [{"type": "localAudio", "path": str(note.resolve())}]

    @pytest.mark.asyncio
    async def test_a_compute_session_hands_the_path_as_sent(self, tmp_agent_dir, codex_config, sat_config):
        self._recording(tmp_agent_dir, "users/alice/workspace/uploads/files/a.m4a")
        session = CodexSession("sess-snd2", tmp_agent_dir, codex_config, sat_config)
        session._compute = True
        items = await self._turn_input(session, sounds=[f"{self._FILES}/a.m4a", f"{self._FILES}/gone.m4a"])
        assert items[1:] == [{"type": "localAudio", "path": f"{self._FILES}/a.m4a"}]
        assert items[0]["text"] == "hello" + self._heard(f"{self._FILES}/a.m4a")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("compute", [False, True])
    async def test_a_path_outside_the_sessions_folder_or_a_missing_file_gives_no_item(
            self, tmp_agent_dir, tmp_path, codex_config, sat_config, compute):
        """Another person's folder, the person's own above the workspace (the
        session's ``.codex``, plainly, by its virtual root and by a link in the
        workspace), a ``..`` out of the folder, a link inside it that points
        out, a path that is not the platform's, a folder and a missing file:
        none becomes an item or adds a "You hear" line, and with none kept
        the text stays as it was."""
        kept = self._recording(tmp_agent_dir, "users/alice/workspace/uploads/files/kept.wav")
        signin = self._recording(tmp_agent_dir, "users/alice/.codex/auth.wav")
        self._recording(tmp_agent_dir, "users/alice/context/n.wav")
        (kept.parent / "in.wav").symlink_to(signin)
        self._recording(tmp_agent_dir, "users/bob/workspace/uploads/files/bob.wav")
        self._recording(tmp_agent_dir, "workspace/uploads/files/shared.wav")
        outside = tmp_path / "outside.wav"
        outside.write_bytes(b"RIFF")
        (kept.parent / "link.wav").symlink_to(outside)
        session = CodexSession("sess-snd3", tmp_agent_dir, codex_config, sat_config)
        session._compute = compute
        session._username = "alice"
        refused = [
            "/users/alice/.codex/auth.wav", "/.codex/auth.wav", "/users/alice/context/n.wav",
            f"{self._FILES}/in.wav", "/users/bob/workspace/uploads/files/bob.wav",
            "/users/alice/../bob/workspace/uploads/files/bob.wav", "/workspace/uploads/files/shared.wav",
            f"{self._FILES}/link.wav", str(outside), f"{self._FILES}", f"{self._FILES}/missing.m4a",
        ]
        items = await self._turn_input(session, "hello", sounds=[*refused, f"{self._FILES}/kept.wav"])
        kept_path = f"{self._FILES}/kept.wav" if compute else str(kept.resolve())
        assert items[0] == {"type": "text", "text": "hello" + self._heard(kept_path), "text_elements": []}
        assert items[1:] == [{"type": "localAudio", "path": kept_path}]
        assert await self._turn_input(session, "hello", sounds=refused) == [
            {"type": "text", "text": "hello", "text_elements": []}]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("compute", [False, True])
    async def test_an_agent_scoped_session_hears_the_shared_workspace(
            self, tmp_agent_dir, codex_config, sat_config, compute):
        shared = self._recording(tmp_agent_dir, "workspace/uploads/files/n.mp3")
        self._recording(tmp_agent_dir, "users/alice/workspace/uploads/files/a.m4a")
        for rel in ("knowledge/n.mp3", "workspace/.codex/auth.wav", "workspace/.claude/n.wav"):
            self._recording(tmp_agent_dir, rel)
        session = CodexSession("sess-snd4", tmp_agent_dir, {
            **codex_config, "cwd_relative": "workspace", "codex_dir_relative": "workspace/.codex"}, sat_config)
        session._compute = compute
        sent = "/workspace/uploads/files/n.mp3"
        items = await self._turn_input(session, sounds=[sent, f"{self._FILES}/a.m4a", "/knowledge/n.mp3", "/.codex/auth.wav",
                                                        "/workspace/.codex/auth.wav", "/.claude/n.wav"])
        path = sent if compute else str(shared.resolve())
        assert items[1:] == [{"type": "localAudio", "path": path}]
        assert items[0]["text"] == "hello" + self._heard(path)

    @pytest.mark.asyncio
    async def test_a_turn_without_sounds_is_the_text_alone(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-snd5", tmp_agent_dir, codex_config, sat_config)
        assert await self._turn_input(session) == [{"type": "text", "text": "hello", "text_elements": []}]
        assert await self._turn_input(session, sounds=[]) == [
            {"type": "text", "text": "hello", "text_elements": []}]


class TestTheForwarderKeepsARecordingsPathOnly:
    """Codex echoes the person's input back (a ``userMessage`` item whose
    content is the turn's input, and the turn's items). The platform's link
    refuses a frame over 16 MiB and closes the machine's connection with
    every chat on it: what the forwarder sends keeps an audio entry's type
    and path alone."""

    _DATA_URL = "data:audio/wav;base64," + "A" * (20 * 1024 * 1024)
    _PATH = "/users/alice/workspace/uploads/files/note.m4a"

    def _user_message(self) -> dict:
        return {"type": "userMessage", "id": "um1", "content": [
            {"type": "text", "text": "What does this say?", "text_elements": []},
            {"type": "audio", "url": self._DATA_URL},
            {"type": "localAudio", "path": self._PATH, "data": "QUJD" * 4096},
        ]}

    @pytest.mark.asyncio
    async def test_a_user_message_with_a_20_mib_data_url_leaves_under_64_kib(
            self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-au", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "T"
        frames: list[str] = []

        async def forward(event):
            frames.append(json.dumps(event))

        session._forward_event = forward
        session._client = _Notifications()
        item = self._user_message()
        q = session._client.notif_queue
        q.put_nowait(("item/started", {"threadId": "T", "turnId": "u1", "item": item}))
        q.put_nowait(("item/completed", {"threadId": "T", "turnId": "u1", "item": item}))
        q.put_nowait(("turn/completed", {"threadId": "T", "turn": {
            "id": "u1", "status": "completed",
            "items": [item, {"type": "agentMessage", "id": "m1", "text": "A greeting."}]}}))
        q.put_nowait(("__daemon_exit__", {}))
        await asyncio.wait_for(session._run_forwarder(), timeout=10)
        assert len(frames) == 4
        assert all(len(frame) < 64 * 1024 for frame in frames)
        kept = [{"type": "text", "text": "What does this say?", "text_elements": []},
                {"type": "audio"}, {"type": "localAudio", "path": self._PATH}]
        started, completed, turn = (json.loads(f)["params"] for f in frames[:3])
        assert started["item"]["content"] == kept
        assert completed["item"]["content"] == kept
        assert turn["turn"]["items"][0]["content"] == kept
        assert turn["turn"]["items"][1] == {"type": "agentMessage", "id": "m1", "text": "A greeting."}
        # The daemon's own event is not changed in place.
        assert item["content"][1]["url"] == self._DATA_URL

    @pytest.mark.asyncio
    async def test_an_event_with_no_audio_leaves_as_it_came(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-au2", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "T"
        received: list = []

        async def forward(event):
            received.append(event)

        session._forward_event = forward
        session._client = _Notifications()
        params = {"threadId": "T", "turn": {"id": "u1", "status": "completed", "items": [
            {"type": "userMessage", "id": "um1", "content": [
                {"type": "text", "text": "hi", "text_elements": []},
                {"type": "localImage", "path": "/users/alice/workspace/uploads/photos/p.png"}]},
            {"type": "commandExecution", "id": "c1", "aggregatedOutput": "x" * 4096}]}}
        snapshot = json.loads(json.dumps(params))
        session._client.notif_queue.put_nowait(("turn/completed", params))
        session._client.notif_queue.put_nowait(("__daemon_exit__", {}))
        await asyncio.wait_for(session._run_forwarder(), timeout=5)
        assert received[0]["params"] is params
        assert params == snapshot

    def test_every_audio_entry_keeps_its_type_and_path_alone(self):
        event = {"method": "rawResponseItem/completed", "params": {"item": {
            "type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "hi"},
                {"type": "input_audio", "audio_url": self._DATA_URL[:4096]},
                {"type": "input_audio", "file_id": "file-1"}]}},
            "tool": [{"type": "inputAudio", "audioUrl": "data:audio/wav;base64,QUJD"}],
            "fileOnly": {"type": "audio", "fileId": "file-2"},
            "odd": {"type": "localAudio", "path": ["not", "a", "path"]}}
        out = audio_paths_only(event)
        assert out["params"]["item"]["content"] == [
            {"type": "input_text", "text": "hi"}, {"type": "input_audio"}, {"type": "input_audio"}]
        assert out["tool"] == [{"type": "inputAudio"}]
        assert out["fileOnly"] == {"type": "audio"}
        assert out["odd"] == {"type": "localAudio"}
        assert out["method"] == "rawResponseItem/completed"
        assert event["params"]["item"]["content"][1]["audio_url"].startswith("data:")
        assert audio_paths_only({"type": "localAudio", "path": "/p", "data": "QUJD"}) == {
            "type": "localAudio", "path": "/p"}

    def test_a_deep_event_meets_no_recursion_limit(self):
        plain: list = []
        deep = plain
        for _ in range(sys.getrecursionlimit() * 3):
            deep.append([])
            deep = deep[0]
        assert audio_paths_only(plain) is plain
        deep.append({"type": "audio", "url": "data:audio/wav;base64,QUJD"})
        out = audio_paths_only(plain)
        node = out
        while node and isinstance(node[0], list):
            node = node[0]
        assert node == [{"type": "audio"}]


class _PipedDaemon:
    """The part of a process the app-server client touches: a stdout the
    test feeds, a stdin that answers ``initialize`` and keeps every line."""

    def __init__(self):
        self.pid = 4242
        self.returncode = None
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stderr.feed_eof()
        self.written: list[dict] = []
        daemon = self

        class _In:
            def write(self, data):
                msg = json.loads(data)
                daemon.written.append(msg)
                if msg.get("method") == "initialize":
                    daemon.say({"id": msg["id"], "result": {}})

            async def drain(self):
                pass

            def close(self):
                pass

        self.stdin = _In()

    def say(self, *messages: dict) -> None:
        """Write the messages as ONE stdout chunk."""
        self.stdout.feed_data(b"".join(
            (json.dumps({"jsonrpc": "2.0", **m}) + "\n").encode() for m in messages))

    async def wait(self):
        return self.returncode


class TestPatchPathsBeforeApproval:
    """A patch's lean approval (``item/fileChange/requestApproval``, the item
    id alone) names its files from the ``item/started`` before it. The
    approval is answered in its own task, so the paths are recorded where
    the notification is first read, or the decision sees a pathless Write."""

    _STARTED = {"type": "fileChange", "id": "fc1", "changes": [{"path": "/users/a/x.py"}]}

    @pytest.mark.asyncio
    async def test_the_forwarder_records_a_patchs_paths_before_the_event_leaves(
            self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-fc", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "T"
        known_at_forward: list = []

        async def forward(event):
            known_at_forward.append(sorted(session._item_paths))

        session._forward_event = forward
        session._client = _Notifications()
        q = session._client.notif_queue
        q.put_nowait(("item/started", {"threadId": "T", "item": self._STARTED}))
        # A sub-agent's patch asks through the same bridge.
        q.put_nowait(("item/started", {"threadId": "SUB", "item": {
            "type": "fileChange", "id": "fc2", "changes": [{"path": "/users/a/y.py"}]}}))
        q.put_nowait(("__daemon_exit__", {}))
        await asyncio.wait_for(session._run_forwarder(), timeout=5)
        assert session._item_paths == {"fc1": ["/users/a/x.py"], "fc2": ["/users/a/y.py"]}
        assert known_at_forward[:2] == [["fc1"], ["fc1", "fc2"]]

    @pytest.mark.asyncio
    async def test_an_approval_in_the_same_chunk_as_its_item_names_the_file(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch):
        """The daemon's client, its reader and the session's bridge as a
        start wires them, over a daemon that writes the item and its
        approval in one chunk."""
        from satellite.sessions import codex_session as codex_session_mod
        daemon = _PipedDaemon()

        async def _spawn(argv, *, cwd, env, limit):
            return daemon

        real_client = codex_session_mod.AppServerClient
        monkeypatch.setattr(codex_session_mod, "AppServerClient",
                            lambda **kw: real_client(**kw, spawn=_spawn))
        session = CodexSession("sess-fc2", tmp_agent_dir, codex_config, sat_config)
        session.thread_id = "T"
        session._cwd = tmp_agent_dir
        asked: list = []

        async def decide(tool_name, tool_input):
            asked.append((tool_name, dict(tool_input)))
            return {"decision": "deny"}

        session._decide_permission_remote = decide
        forwarder = None
        try:
            await session._connect_with_retry({}, codex_bin="codex")
            forwarder = asyncio.create_task(session._run_forwarder())
            await asyncio.sleep(0)
            daemon.say(
                {"method": "item/started", "params": {"threadId": "T", "item": self._STARTED}},
                {"id": 7, "method": "item/fileChange/requestApproval",
                 "params": {"threadId": "T", "itemId": "fc1"}})
            for _ in range(200):
                if any(m.get("id") == 7 for m in daemon.written):
                    break
                await asyncio.sleep(0.01)
        finally:
            if forwarder is not None:
                forwarder.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await forwarder
            daemon.returncode = 0  # exited: the client's close signals no process group
            if session._client is not None:
                await session._client.close()
        assert [(name, tool_input["file_path"]) for name, tool_input in asked] == [
            ("Write", "/users/a/x.py")]
        answer = next(m for m in daemon.written if m.get("id") == 7)
        assert answer["result"] == {"decision": "decline"}


class TestBridgeHold:
    """The approval and question bridges hold a call while the platform
    cannot be reached (the tunnel's 502/503, a connection error, a stream
    that ends before its JSON), read a streamed answer of keepalives and
    JSON, and deny at once on a definitive refusal."""

    async def _serve(self, answers):
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        calls = {"n": 0}

        async def handler(request):
            i = min(calls["n"], len(answers) - 1)
            calls["n"] += 1
            status, body, *delay = answers[i]
            if delay:
                await asyncio.sleep(delay[0])
            if status == 200 and body.startswith(b" "):
                resp = web.StreamResponse(status=200, headers={"Content-Type": "application/json"})
                await resp.prepare(request)
                await resp.write(body)
                await resp.write_eof()
                return resp
            return web.Response(status=status, body=body, content_type="application/json")

        app = web.Application()
        app.router.add_post("/v1/hooks/permission", handler)
        app.router.add_post("/v1/hooks/codex-question", handler)
        server = TestServer(app)
        await server.start_server()
        return server, calls

    def _session(self, tmp_agent_dir, codex_config, sat_config, server):
        session = CodexSession("sess-b", tmp_agent_dir, codex_config, sat_config)
        session._proxy_url = str(server.make_url("")).rstrip("/")
        session._proxy_api_key = "tok"
        return session

    @pytest.mark.asyncio
    async def test_held_through_the_outage_then_the_streamed_answer(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch):
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_HOOK_BACKOFF", (0.01,))
        server, calls = await self._serve([
            (503, b'{"error": "tunnel-not-connected"}'), (502, b"{}"),
            (200, b"     "),  # a stream that dropped before its JSON
            (200, b'   {"decision": "allow"}'),
        ])
        try:
            session = self._session(tmp_agent_dir, codex_config, sat_config, server)
            assert await session._decide_permission_remote("Bash", {}) == {"decision": "allow"}
            assert calls["n"] == 4
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_a_definitive_refusal_denies_at_once(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch):
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_HOOK_BACKOFF", (0.01,))
        server, calls = await self._serve([(403, b'{"detail": "no"}')])
        try:
            session = self._session(tmp_agent_dir, codex_config, sat_config, server)
            assert await session._decide_permission_remote("Bash", {}) == {"decision": "deny"}
            assert await session._ask_question_remote([{"id": "q"}]) == {}
            assert calls["n"] == 2
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_the_hold_ends(self, tmp_agent_dir, codex_config, sat_config, monkeypatch):
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_HOOK_BACKOFF", (0.01,))
        monkeypatch.setattr(cs, "_HOOK_HOLD_S", 0.05)
        server, calls = await self._serve([(503, b"{}")])
        try:
            session = self._session(tmp_agent_dir, codex_config, sat_config, server)
            assert await session._decide_permission_remote("Bash", {}) == {"decision": "deny"}
            assert calls["n"] >= 2
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_the_hold_names_its_last_failure(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch, caplog):
        """Which link failed is in the final warning: the tunnel's own 503,
        or a loopback port nobody answers on."""
        import logging
        import socket

        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_HOOK_BACKOFF", (0.01,))
        monkeypatch.setattr(cs, "_HOOK_HOLD_S", 0.05)
        server, _ = await self._serve([(503, b'{"error": "tunnel-not-connected"}')])
        try:
            session = self._session(tmp_agent_dir, codex_config, sat_config, server)
            with caplog.at_level(logging.WARNING):
                assert await session._decide_permission_remote("Bash", {}) == {"decision": "deny"}
        finally:
            await server.close()
        assert "(last: HTTP 503 tunnel-not-connected)" in caplog.text

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            dead = s.getsockname()[1]
        session._proxy_url = f"http://127.0.0.1:{dead}"
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            assert await session._decide_permission_remote("Bash", {}) == {"decision": "deny"}
        assert f"127.0.0.1:{dead}" in caplog.text and "(last: ClientConnectorError" in caplog.text

    @pytest.mark.asyncio
    async def test_the_hold_counts_from_the_first_failure(
            self, tmp_agent_dir, codex_config, sat_config, monkeypatch):
        """A prompt answered slowly and then dropped is still held: the hold
        starts at the failure, not at the first call."""
        from satellite.sessions import codex_session as cs
        monkeypatch.setattr(cs, "_HOOK_BACKOFF", (0.01,))
        monkeypatch.setattr(cs, "_HOOK_HOLD_S", 0.05)
        server, calls = await self._serve([(503, b"{}", 0.2), (200, b' {"decision": "allow"}')])
        try:
            session = self._session(tmp_agent_dir, codex_config, sat_config, server)
            assert await session._decide_permission_remote("Bash", {}) == {"decision": "allow"}
            assert calls["n"] == 2
        finally:
            await server.close()

    @pytest.mark.asyncio
    async def test_the_question_bridge_reads_its_answers(
            self, tmp_agent_dir, codex_config, sat_config):
        server, _ = await self._serve([(200, b' {"answers": {"q": {"answers": ["yes"]}}}')])
        try:
            session = self._session(tmp_agent_dir, codex_config, sat_config, server)
            assert await session._ask_question_remote([{"id": "q"}]) == {"q": {"answers": ["yes"]}}
        finally:
            await server.close()


class TestSessionText:
    """The platform gives a session its text as its own (``codex_session_text``):
    no AGENTS.md every session of the home reads, the text on the thread, the
    SessionStart hook for a resumed thread. Without the flag (an older
    platform) the session starts as before."""

    @staticmethod
    async def _start(tmp_agent_dir, config, sat_config, sid="sess-st"):
        session = CodexSession(sid, tmp_agent_dir, config, sat_config)
        calls: list[tuple[str, dict]] = []
        mock_client = AsyncMock()
        mock_client.proc = None

        async def fake_request(method, params=None):
            calls.append((method, params or {}))
            return {"thread": {"id": "thread-1"}}

        mock_client.request = fake_request
        c1, c2, c3 = _patch_daemon(session, mock_client)
        with c1, c2, c3:
            await session.start()
        return session, calls

    @pytest.mark.asyncio
    async def test_the_text_is_the_sessions_own(self, tmp_agent_dir, codex_config, sat_config):
        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        codex_dir.mkdir(parents=True)
        (codex_dir / "AGENTS.md").write_text("an earlier session's text")
        config = {**codex_config, "codex_session_text": True, "codex_attended_floor": True}
        session, calls = await self._start(tmp_agent_dir, config, sat_config)
        assert not (codex_dir / "AGENTS.md").exists()
        own = json.loads((codex_dir / "sess-st.session.json").read_text())
        assert own["developer_instructions"] == "# Test Agent\nYou are a test agent."
        start = next(p for m, p in calls if m == "thread/start")
        assert start["developerInstructions"] == own["developer_instructions"]
        hooks = json.loads((codex_dir / "hooks.json").read_text())["hooks"]
        entry = hooks["SessionStart"][0]["hooks"][0]
        assert "session_text.py" in entry["command"] and entry["additionalContextLimit"] == 0
        await session.close()
        assert not (codex_dir / "sess-st.session.json").exists()

    @pytest.mark.asyncio
    async def test_an_older_platform_gets_agents_md(self, tmp_agent_dir, codex_config, sat_config):
        session, calls = await self._start(tmp_agent_dir, codex_config, sat_config)
        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        assert "Test Agent" in (codex_dir / "AGENTS.md").read_text()
        start = next(p for m, p in calls if m == "thread/start")
        assert "developerInstructions" not in start
        assert "SessionStart" not in json.loads((codex_dir / "hooks.json").read_text())["hooks"]
        await session.close()

    def test_a_compute_thread_carries_the_platforms_files(self, tmp_agent_dir, codex_config, sat_config):
        session = CodexSession("sess-c", tmp_agent_dir, {**codex_config, "codex_attended_floor": True},
                               sat_config)
        session._compute = True
        session._developer_instructions = "INSTR-A"
        session._session_config = {"mcp_servers": {"echo": {"command": "python3"}}}
        overrides = session._thread_overrides()
        assert overrides["developerInstructions"] == "INSTR-A"
        assert overrides["config"] == {"mcp_servers": {"echo": {"command": "python3"}},
                                       "bypass_hook_trust": True}


class _Stop(Exception):
    """Ends a compute start right after it read the session's files."""


@pytest.mark.asyncio
@pytest.mark.parametrize("flag,present", [(True, True), (True, False), (False, False)])
async def test_a_compute_start_reads_its_own_file_only_under_the_flag(
        tmp_agent_dir, codex_config, sat_config, flag, present):
    """The platform's flag says it wrote the session's own file and no
    AGENTS.md: the machine reads the file then, and a missing one refuses the
    start (no text, no tools otherwise). Without the flag nothing is read or
    removed."""
    from satellite._vendored import session_text
    from satellite.sessions import codex_session as cs
    rel = "users/alice/.codex"
    codex_dir = tmp_agent_dir / rel
    codex_dir.mkdir(parents=True)
    (codex_dir / "AGENTS.md").write_text("the platform's text")
    if present:
        session_text.write_session_files(codex_dir, "sess-c", text="INSTR-A", config={"a": 1},
                                         writer=config.write_if_changed)
    cfg = {**codex_config, "codex_dir_relative": rel, **({"codex_session_text": True} if flag else {})}
    session = CodexSession("sess-c", tmp_agent_dir, cfg, sat_config)
    with patch.object(cs.sandbox_host, "ready_own_copy", new=AsyncMock(return_value=False)), \
            patch.object(cs.sandbox_host, "spawn_env", side_effect=_Stop), \
            pytest.raises(RuntimeError if flag and not present else _Stop):
        await session._start_compute()
    assert (codex_dir / "AGENTS.md").exists() is not flag
    assert session._developer_instructions == ("INSTR-A" if present else "")
    assert session._session_config == ({"a": 1} if present else {})


@pytest.mark.asyncio
@pytest.mark.parametrize("flag,present", [(True, True), (True, False), (False, False)])
async def test_a_compute_terminal_needs_its_profile_under_the_flag(
        tmp_agent_dir, codex_config, sat_config, flag, present):
    from satellite._vendored import session_text
    from satellite.terminal.codex_pty_session import CodexPtySession
    rel = "users/alice/.codex"
    codex_dir = tmp_agent_dir / rel
    codex_dir.mkdir(parents=True)
    (codex_dir / "AGENTS.md").write_text("the platform's text")
    if present:
        session_text.write_session_files(codex_dir, "sess-t", text="INSTR-A", config={}, profile="",
                                         writer=config.write_if_changed)
    cfg = {**codex_config, "codex_dir_relative": rel, **({"codex_session_text": True} if flag else {})}
    session = CodexPtySession("sess-t", tmp_agent_dir, cfg, sat_config, ws=None)
    with patch("satellite.sessions.sandbox_host.ready_own_copy", new=AsyncMock(return_value=False)), \
            patch.object(session, "_apply_resume_guard", side_effect=_Stop), \
            pytest.raises(RuntimeError if flag and not present else _Stop):
        await session._start_compute()
    assert (codex_dir / "AGENTS.md").exists() is not flag

class TestTerminalSessionText:
    """A paired computer's Codex terminal names its own profile when the
    platform gives the session its own text, and writes AGENTS.md otherwise."""

    @staticmethod
    async def _argv(tmp_agent_dir, config, sat_config):
        from satellite.terminal.codex_pty_session import CodexPtySession
        session = CodexPtySession("sess-term", tmp_agent_dir, config, sat_config, ws=None)
        seen: dict = {}

        async def _spawn(cmd, env, cwd):
            seen["cmd"] = cmd

        async def _files():
            return {}

        with patch.object(session, "_wire_and_spawn", new=_spawn), \
                patch.object(session, "_session_agent_env", new=_files):
            await session.start()
        return seen["cmd"]

    @pytest.mark.asyncio
    async def test_the_terminal_names_its_profile(self, tmp_agent_dir, codex_config, sat_config):
        cmd = await self._argv(tmp_agent_dir, {**codex_config, "codex_session_text": True}, sat_config)
        assert cmd[cmd.index("-p") + 1] == "sess-term"
        codex_dir = tmp_agent_dir / "users" / "alice" / ".codex"
        profile = (codex_dir / "sess-term.config.toml").read_text()
        assert profile.startswith('developer_instructions = "# Test Agent')
        assert not (codex_dir / "AGENTS.md").exists()

    @pytest.mark.asyncio
    async def test_an_older_platforms_terminal_reads_agents_md(self, tmp_agent_dir, codex_config, sat_config):
        cmd = await self._argv(tmp_agent_dir, codex_config, sat_config)
        assert "-p" not in cmd
        assert (tmp_agent_dir / "users" / "alice" / ".codex" / "AGENTS.md").exists()


def test_the_codex_start_hooks_carry_the_text_and_the_starts_data(tmp_path):
    """The thread's text and the start's riding part, one SessionStart group,
    neither trimmed (``additionalContextLimit`` 0)."""
    from satellite.sessions.codex_session import _write_codex_hooks
    _write_codex_hooks(tmp_path, session_text_hook=True, start_context=True)
    group = json.loads((tmp_path / "hooks.json").read_text())["hooks"]["SessionStart"]
    hooks = group[0]["hooks"]
    assert len(group) == 1 and [("session_text.py" in h["command"], "start_context.py" in h["command"])
                                for h in hooks] == [(True, False), (False, True)]
    assert all(h["additionalContextLimit"] == 0 for h in hooks)
    _write_codex_hooks(tmp_path)
    assert "SessionStart" not in json.loads((tmp_path / "hooks.json").read_text())["hooks"]


@pytest.mark.asyncio
@pytest.mark.parametrize("signal", ("thread/compacted", "item/completed"), ids=("thread-compacted", "item"))
async def test_a_compaction_completes_on_either_signal(tmp_agent_dir, sat_config, signal):
    """A compaction's end: the contextCompaction item, or the older
    ``thread/compacted`` notification alone; the turn's end then returns the
    size the usage update named."""
    config = {"cwd_relative": "users/alice", "codex_dir_relative": "users/alice/.codex",
              "env": {}, "thread_id": "thread-c"}
    session = CodexSession("sess-compact", tmp_agent_dir, config, sat_config)
    params = {"item": {"type": "contextCompaction"}} if signal == "item/completed" else {}

    async def fake_request(method, params_=None, timeout=None):
        sniffer = session._sniffers[-1]
        for note in (("thread/tokenUsage/updated", {"tokenUsage": {"last": {"inputTokens": 1234}}}),
                     (signal, params), ("turn/completed", {})):
            sniffer.put_nowait(note)
        return {}

    session._client = AsyncMock()
    session._client.is_alive = True
    session._client.request = fake_request
    assert await asyncio.wait_for(session.compact(), 10) == {"post_tokens": 1234}


@pytest.mark.asyncio
async def test_a_compaction_turn_with_no_signal_is_no_compaction(tmp_agent_dir, sat_config):
    config = {"cwd_relative": "users/alice", "codex_dir_relative": "users/alice/.codex",
              "env": {}, "thread_id": "thread-c"}
    session = CodexSession("sess-compact2", tmp_agent_dir, config, sat_config)

    async def fake_request(method, params_=None, timeout=None):
        session._sniffers[-1].put_nowait(("turn/completed", {}))
        return {}

    session._client = AsyncMock()
    session._client.is_alive = True
    session._client.request = fake_request
    assert await asyncio.wait_for(session.compact(), 10) is None

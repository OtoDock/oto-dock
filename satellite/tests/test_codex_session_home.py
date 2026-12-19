"""A Codex session on a paired computer run from a home of its own
(``session_home``): what its start writes there, what it leaves in its
store, and the store's databases no start deletes."""

import contextlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from satellite import config
from satellite.sessions.codex_session import CodexSession
from satellite.tests._sign_in_watch import holds_nothing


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


def _thread_client(thread_id="thread-1"):
    """A mock app-server client that answers every request with ``thread_id``."""
    mock_client = AsyncMock()
    mock_client.proc = None

    async def fake_request(method, params=None):
        return {"thread": {"id": thread_id}}

    mock_client.request = fake_request
    return mock_client


_HOME_SPEC = {"links": ["sessions", "skills", "prompts", "thread-writer-locks", "rules", "archived_sessions"],
              "own_files": ["auth.json", "config.toml", "hooks.json", "models.json"],
              "seed": {"installation_id": []}}
_SID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
_LEFTOVERS = ("config.toml", "hooks.json", "auth.json", "models.json")


def _store_with_leftovers(agent_dir):
    store = agent_dir / "users" / "alice" / ".codex"
    store.mkdir(parents=True)
    for name in _LEFTOVERS:
        (store / name).write_text("left by an earlier version")
    return store


class TestCodexSessionHome:
    """A paired computer runs a Codex session from its home when the start asks:
    its settings, hooks, model catalog, text and sign-in there, the hook
    scripts and the rollouts the store's, the databases in the store."""

    @pytest.mark.asyncio
    async def test_the_app_server_runs_from_its_home(self, tmp_agent_dir, codex_config, sat_config):
        store = _store_with_leftovers(tmp_agent_dir)
        cfg = {**codex_config, "session_home": _HOME_SPEC, "codex_session_text": True,
               "hook_scripts": {"permission_gate.py": "print(1)\n"},
               "auth_json": {"auth_mode": "chatgpt", "tokens": {"access_token": "at"}},
               "local_model_provider": {"base_url": "http://127.0.0.1:11434/v1",
                                        "catalog_json": '{"models": []}'}}
        session = CodexSession(_SID, tmp_agent_dir, cfg, sat_config)
        seen: dict = {}

        async def _connect(env):
            seen.update(env)
            session._client = _thread_client()
        home = store / "own" / _SID
        with patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)), \
                patch.object(session, "_warm_mcps", new=AsyncMock()), \
                patch.object(session, "_run_forwarder", new=AsyncMock()):
            await session.start()
            assert session._engine_dir == home and session._codex_dir == store
            assert seen["CODEX_HOME"] == str(home) and seen["CODEX_SQLITE_HOME"] == str(store)
            assert seen["OTO_HOOKS_DIR"] == str(store)
            for name in (*_LEFTOVERS, f"{_SID}.session.json"):
                assert (home / name).is_file(), name
                assert holds_nothing(store / name), name
            assert (store / "permission_gate.py").is_file()
            assert str(store / "permission_gate.py") in (home / "hooks.json").read_text()
            assert str(home / "models.json") in (home / "config.toml").read_text()
            assert json.loads((home / "auth.json").read_text())["tokens"]["access_token"] == "at"
            for link in _HOME_SPEC["links"]:
                assert (home / link).is_symlink(), link
            await session.close()
        assert not home.exists()

    @pytest.mark.asyncio
    async def test_a_close_whose_first_step_raises_still_removes_the_home(self, tmp_agent_dir, codex_config,
                                                                           sat_config):
        """Whatever a close's earlier step raises, the home with the sign-in
        goes: nothing else removes it while the satellite runs."""
        store = _store_with_leftovers(tmp_agent_dir)
        cfg = {**codex_config, "session_home": _HOME_SPEC, "codex_session_text": True,
               "auth_json": {"auth_mode": "chatgpt", "tokens": {"access_token": "at"}}}
        session = CodexSession(_SID, tmp_agent_dir, cfg, sat_config)

        async def _connect(env):
            session._client = _thread_client()
        home = store / "own" / _SID
        with patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)), \
                patch.object(session, "_warm_mcps", new=AsyncMock()), \
                patch.object(session, "_run_forwarder", new=AsyncMock()):
            await session.start()
            assert (home / "auth.json").is_file()
            with patch.object(session, "_stop_forwarder", new=AsyncMock(side_effect=RuntimeError("stuck"))), \
                    pytest.raises(RuntimeError):
                await session.close()
        assert not home.exists()

    @pytest.mark.asyncio
    async def test_a_terminals_close_that_raises_still_removes_the_home(self, tmp_agent_dir, codex_config,
                                                                         sat_config, monkeypatch):
        from satellite.sessions import ssh_agent
        from satellite.terminal.codex_pty_session import CodexPtySession
        store = _store_with_leftovers(tmp_agent_dir)
        cfg = {**codex_config, "session_home": _HOME_SPEC, "codex_session_text": True,
               "auth_json": {"auth_mode": "chatgpt", "tokens": {"access_token": "at"}}}
        session = CodexPtySession(_SID, tmp_agent_dir, cfg, sat_config, ws=None)

        async def _spawn(cmd, env, cwd):
            return None

        async def _files():
            return {}
        with patch.object(session, "_wire_and_spawn", new=_spawn), \
                patch.object(session, "_session_agent_env", new=_files):
            await session.start()
        home = store / "own" / _SID
        assert (home / "auth.json").is_file()

        def _stuck(_sid):
            raise RuntimeError("stuck")
        monkeypatch.setattr(ssh_agent, "stop", _stuck)
        with pytest.raises(RuntimeError):
            await session.close()
        assert not home.exists()

    @pytest.mark.skipif(not sys.platform.startswith("linux"), reason="reads a descriptor's path in /proc")
    @pytest.mark.asyncio
    @pytest.mark.parametrize("terminal", [False, True])
    async def test_a_start_writes_its_sign_in_private_from_its_first_byte(self, tmp_agent_dir, codex_config,
                                                                          sat_config, monkeypatch, terminal):
        from satellite.terminal.codex_pty_session import CodexPtySession
        from satellite.tests._sign_in_watch import watch_sign_in_writes
        _store_with_leftovers(tmp_agent_dir)
        cfg = {**codex_config, "session_home": _HOME_SPEC, "codex_session_text": True,
               "auth_json": {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-stand-in"}}
        if terminal:
            session = CodexPtySession(_SID, tmp_agent_dir, cfg, sat_config, ws=None)

            async def _spawn(cmd, env, cwd):
                return None

            async def _files():
                return {}
            stubs = (patch.object(session, "_wire_and_spawn", new=_spawn),
                     patch.object(session, "_session_agent_env", new=_files))
        else:
            session = CodexSession(_SID, tmp_agent_dir, cfg, sat_config)

            async def _connect(env):
                session._client = _thread_client()
            stubs = (patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)),
                     patch.object(session, "_warm_mcps", new=AsyncMock()),
                     patch.object(session, "_run_forwarder", new=AsyncMock()))
        with contextlib.ExitStack() as stack:
            for stub in stubs:
                stack.enter_context(stub)
            with watch_sign_in_writes(monkeypatch, f"{_SID}/.auth.json") as seen:
                await session.start()
            await session.close()
        assert seen and set(seen) == {0o600}

    @pytest.mark.asyncio
    async def test_two_codex_starts_of_one_store_each_keep_their_own_settings(self, tmp_agent_dir, codex_config,
                                                                              sat_config):
        """Two Codex sessions of one store started one after the other, each
        with its own tools and its own sign-in: each home's settings carry its
        own tools, and neither start wrote the other's or the store's."""
        store = _store_with_leftovers(tmp_agent_dir)
        other = "11111111-2222-3333-4444-555555555555"
        sessions = []
        for sid, tool in ((_SID, "first-mcp"), (other, "second-mcp")):
            cfg = {**codex_config, "session_home": _HOME_SPEC, "codex_session_text": True,
                   "mcp_config_toml": f'[mcp_servers.{tool}]\ncommand = "python3"',
                   "auth_json": {"auth_mode": "chatgpt", "tokens": {"access_token": f"at-{tool}"}}}
            session = CodexSession(sid, tmp_agent_dir, cfg, sat_config)

            async def _connect(env, session=session):
                session._client = _thread_client()
            with patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)), \
                    patch.object(session, "_warm_mcps", new=AsyncMock()), \
                    patch.object(session, "_run_forwarder", new=AsyncMock()):
                await session.start()
            sessions.append(session)
        mine, theirs = store / "own" / _SID, store / "own" / other
        assert "first-mcp" in (mine / "config.toml").read_text()
        assert "second-mcp" not in (mine / "config.toml").read_text()
        assert "second-mcp" in (theirs / "config.toml").read_text()
        assert json.loads((mine / "auth.json").read_text())["tokens"]["access_token"] == "at-first-mcp"
        assert json.loads((theirs / "auth.json").read_text())["tokens"]["access_token"] == "at-second-mcp"
        assert holds_nothing(store / "config.toml") and holds_nothing(store / "auth.json")
        for session in sessions:
            await session.close()

    @pytest.mark.asyncio
    async def test_a_session_with_no_home_keeps_the_store(self, tmp_agent_dir, codex_config, sat_config):
        """A start that asks no home (an older platform) runs from the store as before."""
        store = _store_with_leftovers(tmp_agent_dir)
        session = CodexSession(_SID, tmp_agent_dir, {**codex_config, "codex_session_text": True}, sat_config)
        seen: dict = {}

        async def _connect(env):
            seen.update(env)
            session._client = _thread_client()
        with patch.object(session, "_connect_with_retry", new=AsyncMock(side_effect=_connect)), \
                patch.object(session, "_warm_mcps", new=AsyncMock()), \
                patch.object(session, "_run_forwarder", new=AsyncMock()):
            await session.start()
            await session.close()
        assert seen["CODEX_HOME"] == str(store) and "CODEX_SQLITE_HOME" not in seen
        assert session._engine_dir == store
        assert (store / "config.toml").read_text() != "left by an earlier version"
        assert not (store / "own").exists()

    @pytest.mark.asyncio
    async def test_the_terminal_runs_from_its_home(self, tmp_agent_dir, codex_config, sat_config):
        from satellite.terminal.codex_pty_session import CodexPtySession
        store = _store_with_leftovers(tmp_agent_dir)
        cfg = {**codex_config, "session_home": _HOME_SPEC, "codex_session_text": True,
               "auth_json": {"auth_mode": "chatgpt", "tokens": {"access_token": "at"}}}
        session = CodexPtySession(_SID, tmp_agent_dir, cfg, sat_config, ws=None)
        seen: dict = {}

        async def _spawn(cmd, env, cwd):
            seen["cmd"], seen["env"] = cmd, env

        async def _files():
            return {}
        with patch.object(session, "_wire_and_spawn", new=_spawn), \
                patch.object(session, "_session_agent_env", new=_files):
            await session.start()
        home = store / "own" / _SID
        assert session._engine_dir == home
        assert seen["env"]["CODEX_HOME"] == str(home) and seen["env"]["CODEX_SQLITE_HOME"] == str(store)
        assert seen["env"]["OTO_HOOKS_DIR"] == str(store)
        assert seen["cmd"][seen["cmd"].index("-p") + 1] == _SID
        for name in ("config.toml", "hooks.json", "auth.json", f"{_SID}.config.toml"):
            assert (home / name).is_file(), name
            assert holds_nothing(store / name), name
        # The worktrees stay beside the store, never in a home.
        assert str(store.parent / ".codex-worktrees") in (home / "config.toml").read_text()
        await session.close()
        assert not home.exists()


class _HomeStop(Exception):
    """Ends a compute start right after it read the session's files."""


@pytest.mark.asyncio
async def test_a_compute_session_reads_its_text_in_its_home(tmp_agent_dir, codex_config, sat_config):
    from satellite._vendored import session_text
    from satellite.sessions import codex_session as cs
    rel = "users/alice/.codex"
    home = tmp_agent_dir / rel / "own" / _SID
    home.mkdir(parents=True)
    session_text.write_session_files(home, _SID, text="INSTR-H", config={"h": 1}, writer=config.write_if_changed)
    cfg = {**codex_config, "codex_dir_relative": rel, "codex_session_text": True, "session_home": _HOME_SPEC}
    session = CodexSession(_SID, tmp_agent_dir, cfg, sat_config)
    with patch.object(cs.sandbox_host, "ready_own_copy", new=AsyncMock(return_value=False)), \
            patch.object(cs.sandbox_host, "spawn_env", side_effect=_HomeStop), \
            pytest.raises(_HomeStop):
        await session._start_compute()
    assert session._developer_instructions == "INSTR-H" and session._session_config == {"h": 1}
    assert session._engine_dir == home


@pytest.mark.asyncio
async def test_a_compute_terminal_finds_its_profile_in_its_home(tmp_agent_dir, codex_config, sat_config):
    from satellite._vendored import session_text
    from satellite.terminal.codex_pty_session import CodexPtySession
    rel = "users/alice/.codex"
    home = tmp_agent_dir / rel / "own" / _SID
    home.mkdir(parents=True)
    session_text.write_session_files(home, _SID, text="INSTR-H", config={}, profile="",
                                     writer=config.write_if_changed)
    cfg = {**codex_config, "codex_dir_relative": rel, "codex_session_text": True, "session_home": _HOME_SPEC}
    session = CodexPtySession(_SID, tmp_agent_dir, cfg, sat_config, ws=None)
    with patch("satellite.sessions.sandbox_host.ready_own_copy", new=AsyncMock(return_value=False)), \
            patch.object(session, "_apply_resume_guard", side_effect=_HomeStop), \
            pytest.raises(_HomeStop):
        await session._start_compute()
    assert session._engine_dir == home


# ---------------------------------------------------------------------------
# the store's databases: no start deletes what another session reads
# ---------------------------------------------------------------------------

_DATABASES = ("state_5.sqlite", "state_5.sqlite-wal", "logs_2.sqlite", "goals_1.sqlite")


def _store_with_databases(agent_dir):
    store = agent_dir / "users" / "alice" / ".codex"
    store.mkdir(parents=True, exist_ok=True)
    for name in _DATABASES:
        (store / name).write_bytes(b"another session's")
    return store


@pytest.mark.asyncio
async def test_a_terminals_start_leaves_the_stores_databases(tmp_agent_dir, codex_config, sat_config):
    """Codex 0.169 opens the databases another version wrote and rebuilds a
    damaged one itself; the store's are every session's (CODEX_SQLITE_HOME)."""
    from satellite.terminal.codex_pty_session import CodexPtySession
    store = _store_with_databases(tmp_agent_dir)
    session = CodexPtySession(_SID, tmp_agent_dir, {**codex_config, "session_home": _HOME_SPEC}, sat_config, ws=None)

    async def _spawn(cmd, env, cwd):
        return None

    async def _files():
        return {}
    with patch.object(session, "_wire_and_spawn", new=_spawn), \
            patch.object(session, "_session_agent_env", new=_files):
        await session.start()
    for name in _DATABASES:
        assert (store / name).read_bytes() == b"another session's", name


@pytest.mark.asyncio
async def test_a_retried_app_server_start_leaves_the_stores_databases(tmp_agent_dir, codex_config, sat_config):
    from satellite.sessions import codex_session as cs
    store = _store_with_databases(tmp_agent_dir)
    session = CodexSession(_SID, tmp_agent_dir, codex_config, sat_config)
    session._codex_dir = store
    session._cwd = tmp_agent_dir
    tries: list[int] = []

    class _Client:
        def __init__(self, **_k):
            self.proc = None

        def set_server_request_handler(self, _h):
            return None

        async def start(self, _params):
            tries.append(1)
            if len(tries) == 1:
                raise cs.AppServerError("the first start failed")

        async def close(self):
            return None
    with patch.object(cs, "AppServerClient", _Client):
        await session._connect_with_retry({})
    assert len(tries) == 2
    for name in _DATABASES:
        assert (store / name).read_bytes() == b"another session's", name

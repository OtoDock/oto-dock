"""The remote path against the engine contract.

The remote layer is a PLACEMENT: a session on a satellite still runs one of
the registered engines, and every per-session question is answered by that
engine's descriptor or its remote adapter — never by an engine-id compare in
``core/remote``. These tests pin the seams shared code relies on.
"""

import asyncio
import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core import placement
from core.execution_layer import AgentConfig, ResumeVerdict
from core.remote import remote_turn
from core.remote.remote_execution import RemoteExecutionLayer, RemoteSessionInfo
from core.remote.satellite_connection import (
    SatelliteConnection,
    SatelliteConnectionManager,
)
from core.session.session_manager import get_layer_by_path

_FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _layer(cm=None) -> RemoteExecutionLayer:
    layer = RemoteExecutionLayer.__new__(RemoteExecutionLayer)
    layer._cm = cm if cm is not None else MagicMock()
    layer._sessions = {}
    layer._spawning = set()
    return layer


def _info(sid: str, path: str, machine: str = "m-1") -> RemoteSessionInfo:
    return RemoteSessionInfo(
        session_id=sid, machine_id=machine, agent_name="agent-1",
        execution_path=path, event_queue=asyncio.Queue(),
    )


# --- capabilities_for: the engine's descriptor, per session ------------------

class TestCapabilitiesFor:
    def test_a_headless_session_answers_its_engines_descriptor(self):
        layer = _layer()
        layer._sessions["s-codex"] = _info("s-codex", "codex-cli")
        layer._sessions["s-claude"] = _info("s-claude", "claude-code-cli")
        assert layer.capabilities_for("s-codex") is get_layer_by_path("codex-cli").capabilities
        assert layer.capabilities_for("s-claude") is get_layer_by_path("claude-code-cli").capabilities
        # What the placement's own flags would have hidden (the live defect:
        # a remote chat's mode change never reached the CLI).
        assert "set_permission_mode" in layer.capabilities_for("s-codex").control_commands
        assert layer.capabilities_for("s-codex").permission_modes

    def test_a_remote_interactive_session_answers_from_the_interactive_registry(self):
        from core.session import interactive_session
        layer = _layer()
        fake = MagicMock()
        fake.target = "m-1"
        fake.execution_path = "codex-cli"
        with patch.object(interactive_session, "get", return_value=fake):
            assert layer.capabilities_for("s-tui").name == "codex-cli"

    def test_an_unknown_session_answers_the_placement(self):
        layer = _layer()
        caps = layer.capabilities_for("nope")
        assert caps.name == "remote" and caps.supports_control_commands
        assert layer.capabilities_for("").name == "remote"

    def test_a_layer_that_holds_its_own_sessions_is_its_own_engine(self):
        lay = get_layer_by_path("direct-llm")
        assert lay.capabilities_for("any") is lay.capabilities


# --- session_self_wakes: the engine's runtime fact, per session ---------------

class TestSelfWakes:
    @pytest.mark.asyncio
    async def test_remote_answers_for_the_engine_it_runs(self):
        layer = _layer()
        layer._sessions["s-claude"] = _info("s-claude", "claude-code-cli")
        layer._sessions["s-codex"] = _info("s-codex", "codex-cli")
        assert await layer.session_self_wakes("s-claude") is True
        assert await layer.session_self_wakes("s-codex") is False
        assert await layer.session_self_wakes("unknown") is False

    @pytest.mark.asyncio
    async def test_direct_llm_reads_its_own_flag_for_a_session_it_holds(self):
        # The rule a layer inherits (its flag, for a session it holds) is
        # pinned in ``contract/layer-declared``; Direct LLM declares no wake.
        direct = get_layer_by_path("direct-llm")
        assert direct.capabilities.runtime.self_wakes is False
        with patch.object(type(direct), "owns_session", return_value=True):
            assert await direct.session_self_wakes("s") is False


# --- the remote interactive spawn (the phase-2 NameError) ---------------------

class TestRemoteInteractiveSpawn:
    def test_the_session_is_known_before_its_terminal_can_call(self):
        """Its context, its mode and its token's verdict are registered before
        the payload that carries the token and the frame that opens the
        terminal, so the first hook of a fresh TUI is judged by them."""
        import inspect

        from core.remote.remote_session_start import RemoteSessionStartMixin
        source = inspect.getsource(RemoteSessionStartMixin._start_session_impl)
        steps = [source.index(step) for step in (
            "register_session_state(session_id", "self._build_start_payload(", "self._start_interactive_remote(")]
        assert steps == sorted(steps)

    @pytest.mark.asyncio
    async def test_reaches_register_remote_with_the_engines_first_prompt_rule(self):
        from core.session import interactive_session
        layer = _layer()
        config = AgentConfig(
            agent_name="agent-1", execution_target="m-1", interactive=True,
            chat_id="chat-1", interactive_first_prompt="hello there",
            security_context=None, subscription_id="",
        )
        reg = AsyncMock()
        with patch.object(interactive_session, "register_remote", reg), \
             patch("core.session.session_state._record_session_use"), \
             patch("core.session.session_state.set_session_mode"):
            await layer._start_interactive_remote(
                "s-1", config, "codex-cli", {"k": "v"}, "m-1",
                first_prompt_via_argv=True, credential_file_delivered=False,
            )
            kw = reg.await_args.kwargs
            assert kw["execution_path"] == "codex-cli"
            assert kw["prompt_in_argv"] is True
            assert kw["config_payload"] == {"k": "v"}
            # Claude's TUI takes no launch prompt — the rule comes from the caller's descriptor read.
            await layer._start_interactive_remote(
                "s-2", config, "claude-code-cli", {}, "m-1",
                first_prompt_via_argv=False, credential_file_delivered=False,
            )
            assert reg.await_args.kwargs["prompt_in_argv"] is False


# --- the connection manager reads the registry, not engine ids ---------------

class TestConnectionManagerEngineReads:
    def _cm(self) -> SatelliteConnectionManager:
        cm = SatelliteConnectionManager()
        cm._connections["m-1"] = SatelliteConnection(
            machine_id="m-1", ws=None, satellite_version="0.5.123",
        )
        return cm

    def test_session_queue_depth_is_the_engines(self):
        cm = self._cm()
        assert cm.create_session_queue("m-1", "s-codex", "codex-cli").maxsize == 4096
        assert cm.create_session_queue("m-1", "s-claude", "claude-code-cli").maxsize == 1000
        # An explicit size (the adopt replay burst) still wins.
        assert cm.create_session_queue("m-1", "s-x", "claude-code-cli", maxsize=4096).maxsize == 4096

    @pytest.mark.asyncio
    async def test_the_resume_handle_frame_becomes_the_generic_marker(self):
        cm = self._cm()
        q = cm.create_session_queue("m-1", "s-1", "codex-cli")
        # The satellite's frame keeps Codex's wire spelling; the queue marker
        # is the one every engine's remote adapter understands.
        await cm.handle_message("m-1", {
            "type": "codex_thread_id", "session_id": "s-1", "thread_id": "thread-9",
        })
        assert q.get_nowait() == {"type": "_resume_handle", "handle": "thread-9"}


# --- the resume handle: recorded at the marker, persisted on the first turn ---
#
# The satellite's frame lands right behind session_started, before the
# warmup binds the chat to the session — a chat lookup at that instant finds
# nothing, and every remote Codex chat would lose its thread id. So the marker
# only records the handle on the session, and the adapter yields the METADATA
# event on the first turn — the pump writes the column.

class TestResumeHandle:
    def test_the_marker_records_on_the_session_and_touches_no_table(self):
        info = _info("s-1", "codex-cli")
        with patch("storage.database.get_chat_by_session") as lookup, \
             patch("storage.database.update_chat") as upd:
            remote_turn.record_resume_handle(info, "thread-9")
            remote_turn.record_resume_handle(info, "thread-9")
            remote_turn.record_resume_handle(info, "")
        assert info.resume_handle == "thread-9"
        lookup.assert_not_called()
        upd.assert_not_called()

    @staticmethod
    def _codex_turn(info, handle: str):
        from core.layers.codex.remote import CodexRemoteState
        from core.layers.codex.translator import CodexEventTranslator
        info.resume_handle = handle
        info.current_send_command_id = "cmd-1"
        if info.engine_state is None:
            info.engine_state = CodexRemoteState(
                translator=CodexEventTranslator(model="m", supervised_bg=True))
        info.engine_state.default_consumer = asyncio.Queue()
        info.engine_state.default_consumer.put_nowait(
            {"method": "turn/completed", "params": {"turn": {"status": "completed"}}})
        return get_layer_by_path("codex-cli").remote_adapter().stream_turn(info, MagicMock())

    @pytest.mark.asyncio
    async def test_the_first_turn_yields_the_frozen_metadata_key_once(self):
        from core.events.common_events import DONE, METADATA
        info = _info("s-1", "codex-cli")
        first = [ev async for ev in self._codex_turn(info, "thread-9")]
        # The handle's frozen key rides the first turn's first event; the
        # daemon's own usage metadata and the DONE follow it.
        assert first[0].type == METADATA and first[-1].type == DONE
        assert first[0].data == {"codex_thread_id": "thread-9"}   # what the pump persists
        second = [ev async for ev in self._codex_turn(info, "thread-9")]
        assert second[-1].type == DONE
        assert not [ev for ev in second if "codex_thread_id" in ev.data]

    @pytest.mark.asyncio
    async def test_a_turn_before_the_frame_leaves_the_emit_for_the_next_one(self):
        from core.events.common_events import DONE, METADATA
        info = _info("s-1", "codex-cli")
        early = [ev async for ev in self._codex_turn(info, "")]
        assert early[-1].type == DONE
        assert not [ev for ev in early if "codex_thread_id" in ev.data]
        later = [ev async for ev in self._codex_turn(info, "thread-9")]
        assert later[0].type == METADATA and later[0].data == {"codex_thread_id": "thread-9"}
        assert later[-1].type == DONE


# --- the old-satellite contract: the start payload, byte for byte -------------
#
# The payloads below were snapshotted from the builder BEFORE the engine
# adapters existed (tests/remote/fixtures/remote_start_payloads.json), for nine
# configurations across both engines. A released satellite reads exactly these
# keys, so the adapters must reproduce them dict-for-dict — with the session
# token, the hook scripts, the machine row, the MCP registry and the tools' path
# declarations pinned (the only inputs that vary; the declarations are a
# manifest's, and the registry is empty here) and no secret bundles (the MCP
# rewriters would mint per-call cap tokens).

_CLAUDE_BLOB = {"claudeAiOauth": {"accessToken": "at", "refreshToken": "", "expiresAt": 5,
                                  "scopes": [], "subscriptionType": "", "rateLimitTier": ""}}
_CODEX_AUTH = {"auth_mode": "chatgpt", "tokens": {"id_token": "ID", "access_token": "NEW",
                                                   "refresh_token": "", "account_id": "A"}}
_CODEX_KEY_AUTH = {"auth_mode": "apikey", "OPENAI_API_KEY": "sk-openai"}
_MCP_JSON = {"mcpServers": {
    "display": {"command": "/opt/otodock/mcps/custom/display-mcp/venv/bin/python",
                "args": ["/opt/otodock/mcps/custom/display-mcp/server.py"],
                "env": {"PROXY_URL": "http://10.0.0.1:8400"}},
    "file-tools": {"type": "http", "url": "http://localhost:8901/mcp/",
                   "headers": {"Authorization": "Bearer OTO_SESSION_JWT"}},
}}
_MCP_TOML = (
    '[mcp_servers.display]\ncommand = "/opt/otodock/mcps/custom/display-mcp/venv/bin/python"\n'
    'args = ["/opt/otodock/mcps/custom/display-mcp/server.py"]\n'
    'env = { PROXY_URL = "http://10.0.0.1:8400" }\n\n'
    '[mcp_servers.file-tools]\nurl = "http://localhost:8901/mcp/"\n'
)


def _snapshot_config(tmp_path: Path, **over) -> AgentConfig:
    base = dict(agent_name="test-agent", execution_target="machine-1",
                system_prompt="You are a test agent.", model="claude-sonnet-5",
                effort="high", permission_mode="ask", client_type="dashboard",
                extra_env={}, multi_value_envs={"OTO_ALLOWED_ROOTS": ":"},
                credential_env={"OTO_ALLOWED_ROOTS": "/users/alice/workspace:/workspace"},
                security_context=SimpleNamespace(mount_username="alice", username="alice",
                                                 role="manager", read_only=False, placement=placement.PlacementCapabilities(allow_full_fs=False)))
    base.update(over)
    return AgentConfig(**base)


def _snapshot_cases(tmp_path: Path) -> dict[str, tuple[str, AgentConfig]]:
    mcp_json = tmp_path / "mcp-config.json"
    mcp_json.write_text(json.dumps(_MCP_JSON))
    mcp_toml = tmp_path / "config.toml"
    mcp_toml.write_text(_MCP_TOML)
    judge_ctx = SimpleNamespace(mount_username="", username="", role="admin",
                                read_only=True, placement=placement.PlacementCapabilities(allow_full_fs=True))
    c = lambda **kw: _snapshot_config(tmp_path, **kw)
    return {
        "claude_oauth_dashboard": ("claude-code-cli", c(
            permission_mode="autoReview", extra_env={"_CLAUDE_CREDS_BLOB": json.dumps(_CLAUDE_BLOB)},
            mcp_config_path=str(mcp_json))),
        "claude_api_key_ultra_effort": ("claude-code-cli", c(
            extra_env={"ANTHROPIC_API_KEY": "sk-test"}, effort="ultra")),
        "claude_resume_judge": ("claude-code-cli", c(
            resume=True, permission_mode="judge", security_context=judge_ctx)),
        "claude_interactive_first_prompt": ("claude-code-cli", c(
            interactive=True, interactive_first_prompt="hello", use_native_permissions=True,
            work_cwd="/home/u/proj", term="xterm-kitty")),
        "codex_oauth_dashboard": ("codex-cli", c(
            model="gpt-5.6-sol", effort="ultra", permission_mode="autoReview",
            extra_env={"_CODEX_AUTH_JSON": json.dumps(_CODEX_AUTH)},
            mcp_config_path=str(mcp_toml))),
        "codex_task_hooks_floor": ("codex-cli", c(
            model="gpt-5.6-sol", effort="high", client_type="task",
            permission_mode="autoReview", extra_env={"_CODEX_AUTH_JSON": json.dumps(_CODEX_KEY_AUTH)})),
        "codex_local_endpoint_ollama": ("codex-cli", c(
            model="qwen3.6-35b-a3b", effort="medium",
            extra_env={"_CODEX_ENDPOINT_URL": "http://127.0.0.1:11434/v1",
                       "_CODEX_LOCAL_API_KEY": "k", "_CODEX_ENDPOINT_PROVIDER": "ollama"})),
        "codex_interactive_resume_thread": ("codex-cli", c(
            model="gpt-5.6-sol", effort="high", interactive=True, resume=True,
            resume_handle="thread-abc", permission_mode="plan")),
        "codex_judge_full_fs": ("codex-cli", c(
            model="gpt-5.6-sol", effort="high", permission_mode="judge",
            security_context=judge_ctx)),
    }


def _snapshot_layer() -> RemoteExecutionLayer:
    lay = RemoteExecutionLayer(MagicMock())
    lay._cm.satellite_version.return_value = "0.5.171"
    return lay


def _comparable(payload: dict) -> dict:
    # ``disallowed_tools`` is built from a set — order is per-process.
    out = dict(payload)
    if "disallowed_tools" in out:
        out["disallowed_tools"] = sorted(out["disallowed_tools"])
    return out


@contextlib.contextmanager
def _pinned_inputs():
    """The inputs of a start that vary, pinned (the snapshot's note above)."""
    from services.mcp import mcp_manifest_store
    machine = {"capabilities": json.dumps({"local_tunnel_port": 18400, "os": "linux"}),
               "pairing_scope": "admin"}
    with patch.dict(mcp_manifest_store._manifests, clear=True), \
         patch("core.remote.remote_mcp_rewrite._tool_arg_paths_env", return_value=None), \
         patch("storage.remote_store.get_remote_machine", return_value=machine), \
         patch("auth.session_token.create_session_token", return_value="JWT"), \
         patch("storage.database.get_user_sub_by_username", return_value="sub-alice"), \
         patch("core.remote.remote_start_payload._load_hook_scripts",
               return_value={"permission_gate.py": "#gate"}):
        yield


@pytest.mark.asyncio
async def test_start_payloads_match_the_pre_adapter_snapshot(tmp_path):
    expected = json.loads((_FIXTURES / "remote_start_payloads.json").read_text())
    cases = _snapshot_cases(tmp_path)
    assert set(cases) == set(expected)
    with _pinned_inputs():
        for name, (path, cfg) in cases.items():
            plan = await _snapshot_layer()._build_start_payload("sess-1", cfg, path)
            assert _comparable(plan.payload) == _comparable(expected[name]), name
            # The plan's own answers.
            file_keys = {"credentials_json", "auth_json"}
            assert plan.credential_file_delivered == bool(file_keys & set(plan.payload)), name
            assert plan.start_timeout_s == (
                180.0 if "local_model_provider" in plan.payload else 60.0), name


@pytest.mark.asyncio
async def test_a_paired_claude_code_start_names_the_admins_window(tmp_path, temp_db, loop_db_guard):
    """A paired computer's Claude Code start carries the session retention
    as the window of the CLI's own clean-up (ten years while it is off),
    read off the loop; a Codex start carries none."""
    cases = _snapshot_cases(tmp_path)
    claude, codex = cases["claude_oauth_dashboard"], cases["codex_oauth_dashboard"]

    async def start(case) -> dict:
        with _pinned_inputs(), loop_db_guard.active():
            return (await _snapshot_layer()._build_start_payload("sess-1", case[1], case[0])).payload

    await asyncio.to_thread(temp_db.set_platform_setting, "session_retention_days", "90")
    assert (await start(claude))["retention_days"] == 90
    assert "retention_days" not in await start(codex)
    await asyncio.to_thread(temp_db.set_platform_setting, "session_retention_enabled", "0")
    assert (await start(claude))["retention_days"] == 3650


@pytest.mark.asyncio
async def test_a_paired_claude_code_start_tells_the_model_its_commands_run_in_bash(tmp_path):
    """The computer's program names its own root-owned bash for Claude Code,
    so its system prompt carries the note on its shell, once, as Codex's
    carries its own."""
    from core.layers.codex.helpers import SHELL_NOTE
    cases = _snapshot_cases(tmp_path)
    with _pinned_inputs():
        for name in ("claude_oauth_dashboard", "claude_interactive_first_prompt"):
            prompt = (await _snapshot_layer()._build_start_payload(
                "sess-1", cases[name][1], cases[name][0])).payload["system_prompt"]
            assert prompt.count(SHELL_NOTE) == 1 and prompt.rstrip().endswith(SHELL_NOTE), name


@pytest.mark.asyncio
async def test_a_paired_start_offers_none_of_the_functions_a_tool_limit_leaves_out(tmp_path, monkeypatch):
    """A tool limit reaches the engine on a paired computer as on the
    platform: Claude Code is started without the functions left out
    (``session_disallowed_tools``, the argv's list), Codex's tool file names
    the ones kept (``enabled_tools``). A start with no limit carries neither."""
    from services.mcp import mcp_permissions
    monkeypatch.setattr(mcp_permissions, "known_tools",
                        lambda key: ["show_image", "send_url"] if key == "display" else [])
    cases = _snapshot_cases(tmp_path)
    limited = (("display", ("show_image",)),)

    async def start(name: str, limits: tuple, *, interactive: bool = False) -> dict:
        path, cfg = cases[name]
        cfg.security_context.tool_limits = limits
        cfg.interactive = interactive
        with _pinned_inputs():
            return (await _snapshot_layer()._build_start_payload("sess-1", cfg, path)).payload

    for terminal in (False, True):
        claude = await start("claude_oauth_dashboard", limited, interactive=terminal)
        assert claude["session_disallowed_tools"] == ["mcp__display__send_url"], terminal
        assert "mcp__display__send_url" not in claude["disallowed_tools"]
    codex = await start("codex_oauth_dashboard", limited)
    assert 'enabled_tools = ["show_image"]' in codex["mcp_config_toml"]
    assert "session_disallowed_tools" not in codex
    assert "session_disallowed_tools" not in await start("claude_oauth_dashboard", ())
    assert "enabled_tools" not in (await start("codex_oauth_dashboard", ()))["mcp_config_toml"]


@pytest.mark.asyncio
async def test_every_start_asks_its_hook_for_the_starts_data(tmp_path):
    """Every start of a machine is asked for the start hook's entries (the
    settings file is the scope's), a terminal's and a headless one's, and no
    start carries the riding part in its text."""
    from core.session import start_context
    cfg = _snapshot_config(tmp_path, extra_env={"_CLAUDE_CREDS_BLOB": json.dumps(_CLAUDE_BLOB)})
    machine = {"capabilities": json.dumps({"local_tunnel_port": 18400, "os": "linux"}),
               "pairing_scope": "admin"}
    with patch("storage.remote_store.get_remote_machine", return_value=machine), \
         patch("auth.session_token.create_session_token", return_value="JWT"), \
         patch("storage.database.get_user_sub_by_username", return_value="sub-alice"):
        for interactive in (True, False):
            cfg.interactive = interactive
            plan = await _snapshot_layer()._build_start_payload("sess-1", cfg, "claude-code-cli")
            assert plan.payload["start_context_parts"] == start_context.HOOK_PARTS
            assert "<start-context>" not in plan.payload["system_prompt"]


@pytest.mark.asyncio
async def test_no_engine_ships_another_engines_private_variable(tmp_path):
    # The union strip: a Claude session's env carrying Codex's private
    # carriers (impossible today, cheap to guarantee) never ships them.
    cfg = _snapshot_config(tmp_path, extra_env={
        "_CODEX_ENDPOINT_URL": "http://x/v1", "_CODEX_LOCAL_API_KEY": "k",
        "_CODEX_ENDPOINT_PROVIDER": "ollama", "_CODEX_AUTH_JSON": "{}",
        "_CLAUDE_CREDS_BLOB": json.dumps(_CLAUDE_BLOB),
    })
    machine = {"capabilities": json.dumps({"local_tunnel_port": 18400, "os": "linux"}),
               "pairing_scope": "admin"}
    with patch("storage.remote_store.get_remote_machine", return_value=machine), \
         patch("core.remote.remote_start_payload._load_hook_scripts", return_value={}):
        plan = await _snapshot_layer()._build_start_payload("sess-1", cfg, "claude-code-cli")
    private = set().union(*(
        lay.remote_adapter().private_env_keys
        for lay in (get_layer_by_path("claude-code-cli"), get_layer_by_path("codex-cli"))
    ))
    assert not private & set(plan.payload["env"]), private & set(plan.payload["env"])
    assert plan.credential_file_delivered is True   # its own blob became the file


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["claude-code-cli", "codex-cli"])
async def test_a_remote_start_carries_the_shells_command_line_token(tmp_path, path):
    """Every satellite overlays the payload env on the CLI's, so the token
    the platform mints here reaches the remote shell, a 1.8 machine's too;
    it mirrors the payload's final session token."""
    from auth.session_token import validate_cli_token, validate_session_token
    cfg = _snapshot_config(tmp_path, model="gpt-5.6-sol" if path == "codex-cli" else "claude-sonnet-5")
    machine = {"capabilities": json.dumps({"local_tunnel_port": 18400, "os": "linux"}),
               "pairing_scope": "admin"}
    with patch("storage.remote_store.get_remote_machine", return_value=machine), \
         patch("storage.database.get_user_sub_by_username", return_value="sub-alice"), \
         patch("core.remote.remote_start_payload._load_hook_scripts", return_value={}):
        plan = await _snapshot_layer()._build_start_payload("sess-1", cfg, path)
    env = plan.payload["env"]
    cli = validate_cli_token(env["OTO_CLI_TOKEN"])
    session = validate_session_token(env["PROXY_API_KEY"])
    assert cli["sid"] == session["sid"] == "sess-1"
    assert cli["user_sub"] == session["user_sub"] == "sub-alice"
    assert cli["iat"] == session["iat"] and cli["exp"] == session["exp"]


# --- the frames: each engine's, sent through the adapter ----------------------

class TestTheEnginesModeDuringAReply:
    """A mode picked while the agent works reaches the engine at once where it
    takes one then, else at its next reply's start; an engine in Plan, or
    whose mode a restart left unknown, leaves it only then."""

    SID = "s-mode"

    def _session(self, path: str, *, engine_mode: str, recorded: str, replying: bool):
        from core.session.session_state import _session_modes, set_session_mode
        layer = _layer()
        layer._cm.send_fire_and_forget = AsyncMock()
        info = _info(self.SID, path)
        info.mode, info.turn_active = engine_mode, replying
        layer._sessions[self.SID] = info
        _session_modes.pop(self.SID, None)
        if recorded:
            set_session_mode(self.SID, recorded)
        return layer, info

    def _sent(self, layer) -> list:
        return [c.args[1]["kwargs"] for c in layer._cm.send_fire_and_forget.call_args_list]

    def teardown_method(self):
        from core.session.session_state import _session_modes
        _session_modes.pop(self.SID, None)

    @pytest.mark.asyncio
    async def test_a_claude_code_session_takes_a_mode_picked_while_it_works_at_once(self):
        layer, info = self._session("claude-code-cli", engine_mode="ask", recorded="ask", replying=True)
        await layer.change_mode(self.SID, "dontAsk")
        assert self._sent(layer) == [{"mode": "dontAsk"}] and info.mode == "dontAsk"

    @pytest.mark.asyncio
    async def test_a_codex_session_takes_the_mode_at_its_next_reply(self):
        from core.session.session_state import get_session_mode
        layer, info = self._session("codex-cli", engine_mode="ask", recorded="ask", replying=True)
        await layer.change_mode(self.SID, "dontAsk")
        assert self._sent(layer) == [] and info.mode == "ask"
        assert get_session_mode(self.SID) == "dontAsk"        # the gate follows at once
        info.turn_active = False
        await layer.sync_engine_mode(info)
        assert [k["permission_mode"] for k in self._sent(layer)] == ["dontAsk"] and info.mode == "dontAsk"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("engine_mode", ["plan", ""])
    async def test_an_engine_in_plan_keeps_it_until_its_next_reply(self, engine_mode):
        """A pick while the engine runs in Plan, or in a mode a restart left
        unknown, reaches the gate at once and the engine at its next reply:
        decided by what the engine runs, never by the session's mode before
        the pick (the doors that put it in Plan: TestAPlanTheAgentEnteredByItself)."""
        layer, info = self._session("claude-code-cli", engine_mode=engine_mode, recorded="plan", replying=True)
        await layer.change_mode(self.SID, "autoReview")
        assert self._sent(layer) == [] and info.mode == engine_mode
        info.turn_active = False
        await layer.sync_engine_mode(info)
        assert self._sent(layer) == [{"mode": "auto"}] and info.mode == "autoReview"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("approved", "runs"), [(True, "autoReview"), (False, "plan")])
    async def test_the_plans_answer_moves_what_the_engine_runs(self, approved, runs):
        """The allow of ExitPlanMode's own question moves the CLI out of Plan
        (``setMode``): a pick later in that reply reaches it at once. A
        refusal moves nothing, so the pick waits for the next reply."""
        from core.session import engine_prompts
        layer, info = self._session("claude-code-cli", engine_mode="plan", recorded="autoReview",
                                    replying=True)
        engine_prompts._note_implement_mode(self.SID, "r-exit", "ExitPlanMode")
        await layer.answer_engine_prompt(self.SID, "r-exit", approved, {})
        assert info.mode == runs
        await layer.change_mode(self.SID, "ask")
        modes = [c.args[1]["kwargs"]["mode"] for c in layer._cm.send_fire_and_forget.call_args_list
                 if c.args[1].get("subtype") == "set_permission_mode"]
        assert modes == (["default"] if approved else [])

    @pytest.mark.asyncio
    async def test_between_replies_a_pick_goes_at_once_on_every_engine(self):
        layer, info = self._session("codex-cli", engine_mode="plan", recorded="plan", replying=False)
        await layer.change_mode(self.SID, "ask")
        assert [k["permission_mode"] for k in self._sent(layer)] == ["ask"] and info.mode == "ask"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("engine_mode", "recorded"), [("ask", "ask"), ("ask", "")])
    async def test_a_reply_start_sends_nothing_the_engine_already_runs(self, engine_mode, recorded):
        """Nor anything to a session that records no mode (a task, a call)."""
        layer, info = self._session("claude-code-cli", engine_mode=engine_mode, recorded=recorded,
                                    replying=False)
        await layer.sync_engine_mode(info)
        assert self._sent(layer) == []

    @pytest.mark.asyncio
    async def test_a_session_taken_back_after_a_restart_gets_its_mode_at_its_next_reply(self):
        from core.layers.cli.remote import ClaudeRemoteAdapter
        layer, info = self._session("claude-code-cli", engine_mode="dontAsk", recorded="dontAsk",
                                    replying=False)
        with patch("core.layers.cli.remote._server_to_manifest_name", return_value={}):
            ClaudeRemoteAdapter(layer).adopt_state(info, layer._cm)
        assert info.mode == ""                                # the machine reports none
        await layer.sync_engine_mode(info)
        assert self._sent(layer) == [{"mode": "dontAsk"}]

    @pytest.mark.asyncio
    async def test_every_reply_start_sends_the_mode_the_engine_lacks(self):
        """Whatever door starts the reply (a person, voice, a result's wake,
        a task's nudge): the frame goes before the message."""
        from core.remote import remote_execution as re_mod
        from core.session.session_state import _session_modes, set_session_mode
        order: list[str] = []
        cm = MagicMock()
        cm.wait_abort_acked = AsyncMock(return_value=True)
        cm.send_fire_and_forget = AsyncMock(side_effect=lambda *a, **k: order.append("mode"))
        cm.send_command = AsyncMock(side_effect=lambda *a, **k: order.append("message") or (_ for _ in ()).throw(
            RuntimeError("Satellite m-1 command timeout (30s)")))
        layer = re_mod.RemoteExecutionLayer(cm)
        info = _info(self.SID, "claude-code-cli")
        info.mode = "ask"
        layer._sessions[self.SID] = info
        _session_modes.pop(self.SID, None)
        set_session_mode(self.SID, "dontAsk")
        [e async for e in layer.send_message(self.SID, "go on")]
        assert order[:2] == ["mode", "message"] and info.mode == "dontAsk"


class TestControlFrames:
    def _layer_with(self, path: str):
        layer = _layer()
        layer._cm.send_fire_and_forget = AsyncMock()
        info = _info("s-1", path)
        info.allow_full_fs = True
        layer._sessions["s-1"] = info
        return layer, info

    @pytest.mark.asyncio
    async def test_claude_forwards_model_and_mode_to_the_stdin_control_channel(self):
        layer, info = self._layer_with("claude-code-cli")
        await layer.change_model("s-1", "claude-opus-5")
        await layer.change_mode("s-1", "plan")
        frames = [c.args[1] for c in layer._cm.send_fire_and_forget.call_args_list]
        assert frames == [
            {"type": "control_request", "session_id": "s-1", "subtype": "set_model",
             "kwargs": {"model": "claude-opus-5"}},
            {"type": "control_request", "session_id": "s-1", "subtype": "set_permission_mode",
             "kwargs": {"mode": "plan"}},
        ]
        assert (info.model, info.mode) == ("claude-opus-5", "plan")

    @pytest.mark.asyncio
    async def test_claude_gets_its_own_word_for_a_queued_mode_change(self):
        """A change queued during a turn carries the platform's word: Claude
        Code is sent its own (Auto is its auto mode, Ask its default) and
        the session's record keeps the platform's."""
        layer, info = self._layer_with("claude-code-cli")
        kept = []
        for mode in ("autoReview", "ask", "plan"):
            await layer.send_control_request("s-1", "set_permission_mode", mode=mode)
            kept.append(info.mode)
        await layer.send_control_request("s-1", "set_model", model="m")
        frames = [c.args[1] for c in layer._cm.send_fire_and_forget.call_args_list]
        assert [(f["subtype"], f["kwargs"]) for f in frames] == [
            ("set_permission_mode", {"mode": "auto"}), ("set_permission_mode", {"mode": "default"}),
            ("set_permission_mode", {"mode": "plan"}), ("set_model", {"model": "m"})]
        assert kept == ["autoReview", "ask", "plan"] and info.model == "m"

    @pytest.mark.asyncio
    async def test_codex_sends_the_model_and_the_sandbox_mode(self):
        # The live defect: the remote layer sent NOTHING for a Codex model
        # change while the satellite's CodexSession has honoured set_model as
        # a per-turn override in every release. The mode travels with the
        # platform mode (the approval policy follows it).
        from core.layers.codex.helpers import permission_to_sandbox
        layer, info = self._layer_with("codex-cli")
        await layer.change_model("s-1", "gpt-5.6-sol")
        await layer.change_mode("s-1", "plan")
        frames = [c.args[1] for c in layer._cm.send_fire_and_forget.call_args_list]
        assert frames == [
            {"type": "control_request", "session_id": "s-1", "subtype": "set_model",
             "kwargs": {"model": "gpt-5.6-sol"}},
            {"type": "control_request", "session_id": "s-1", "subtype": "set_permission_mode",
             "kwargs": {"sandbox_mode": permission_to_sandbox("plan", allow_full_fs=True),
                        "permission_mode": "plan"}},
        ]
        assert (info.model, info.mode) == ("gpt-5.6-sol", "plan")

    @pytest.mark.asyncio
    async def test_a_codex_start_ships_its_live_mode(self, tmp_path):
        """The satellite plans and picks its approval policy by the shipped
        ``permission_mode``, and every mode change carries it again
        (``control_request``), so a chat started in plan leaves plan at
        Implement. A judge ships its own."""
        machine = {"capabilities": json.dumps({"local_tunnel_port": 18400, "os": "linux"}),
                   "pairing_scope": "admin"}
        judge_ctx = SimpleNamespace(mount_username="", username="", role="admin", read_only=True,
                                    placement=placement.PlacementCapabilities(allow_full_fs=False))
        shipped = {}
        with patch("storage.remote_store.get_remote_machine", return_value=machine), \
             patch("auth.session_token.create_session_token", return_value="JWT"), \
             patch("storage.database.get_user_sub_by_username", return_value="sub-alice"):
            for mode in ("plan", "ask", "autoReview", "judge"):
                over = {"security_context": judge_ctx} if mode == "judge" else {}
                cfg = _snapshot_config(tmp_path, model="gpt-6-sol", permission_mode=mode, **over)
                plan = await _snapshot_layer()._build_start_payload("sess-1", cfg, "codex-cli")
                shipped[mode] = (plan.payload["permission_mode"], plan.payload["sandbox_mode"])
        assert shipped == {"plan": ("plan", "read-only"), "ask": ("ask", "workspace-write"),
                           "autoReview": ("autoReview", "workspace-write"), "judge": ("judge", "read-only")}

    @pytest.mark.asyncio
    async def test_a_queued_control_request_keeps_the_session_record_in_step(self):
        # The dashboard flushes queued requests through send_control_request;
        # the Codex plan card reads info.mode, so the flush must route through
        # change_mode rather than fire a bare frame.
        layer, info = self._layer_with("codex-cli")
        await layer.send_control_request("s-1", "set_permission_mode", mode="plan")
        assert info.mode == "plan"
        await layer.send_control_request("s-1", "set_model", model="gpt-6.1-terra")
        assert info.model == "gpt-6.1-terra"
        # An unknown subtype is the engine's to forward or ignore (Codex ignores).
        n = layer._cm.send_fire_and_forget.call_count
        await layer.send_control_request("s-1", "set_thinking_tokens", tokens=1)
        assert layer._cm.send_fire_and_forget.call_count == n

    def test_soft_interrupt_frames_are_the_engines(self):
        assert get_layer_by_path("claude-code-cli").remote_adapter().soft_interrupt_frame() == "interrupt_turn"
        assert get_layer_by_path("codex-cli").remote_adapter().soft_interrupt_frame() == "abort"
        assert get_layer_by_path("codex-cli").remote_adapter().owns_event_queue is True
        assert get_layer_by_path("claude-code-cli").remote_adapter().owns_event_queue is False


# --- the engines gate ----------------------------------------------------------

class TestSatelliteEngines:
    def _cm(self, caps: dict | None) -> SatelliteConnectionManager:
        cm = SatelliteConnectionManager()
        conn = SatelliteConnection(machine_id="m-1", ws=None, satellite_version="0.5.123")
        if caps is not None:
            conn.capabilities = caps
        cm._connections["m-1"] = conn
        return cm

    def test_absent_and_malformed_read_as_no_engine(self):
        assert self._cm({}).satellite_engines("m-1") == frozenset()
        assert self._cm({"engines": "codex-cli"}).satellite_engines("m-1") == frozenset()
        assert self._cm({"engines": []}).satellite_engines("m-1") == frozenset()
        assert self._cm({"engines": [42, ""]}).satellite_engines("m-1") == frozenset()
        assert SatelliteConnectionManager().satellite_engines("nope") == frozenset()

    def test_a_list_is_the_set_bounded(self):
        cm = self._cm({"engines": ["codex-cli", "acme-cli", "x" * 65]})
        assert cm.satellite_engines("m-1") == {"codex-cli", "acme-cli"}

    @pytest.mark.asyncio
    async def test_start_refuses_an_engine_the_satellite_cannot_run_before_any_frame(self):
        layer = _layer()
        cm = layer._cm
        cm.is_connected.return_value = True
        cm.machine_at_capacity.return_value = False
        cm.satellite_engines.return_value = frozenset({"codex-cli"})
        cm.satellite_name.return_value = "old-sat"
        cm.satellite_version.return_value = "0.5.123"
        cm.send_command = AsyncMock()
        from auth.path_policy import SecurityContext
        config = AgentConfig(agent_name="agent-1", execution_target="m-1",
                             execution_path="claude-code-cli",
                             security_context=SecurityContext(role="manager", username="", agent="agent-1",
                                                              is_admin_agent=False, session_scope="agent"))
        with pytest.raises(RuntimeError, match="not available on old-sat"):
            await layer.start_session("s-1", config)
        cm.send_command.assert_not_awaited()


# --- the model's CLI floor -----------------------------------------------------

_FLOORED_MODEL = "gpt-6.3-astra"


class TestModelCliFloor:
    def _cm(self, cli_status: object) -> SatelliteConnectionManager:
        cm = SatelliteConnectionManager()
        conn = SatelliteConnection(machine_id="m-1", ws=None, satellite_version="0.5.180")
        conn.capabilities = {"cli_status": cli_status}
        cm._connections["m-1"] = conn
        return cm

    def test_the_floor_is_the_models(self):
        import config
        assert config.model_cli_floor(_FLOORED_MODEL) == "0.177.3"
        assert config.model_cli_floor("gpt-6.2-sol") == ""
        assert config.model_cli_floor("") == ""

    def test_the_reported_version_is_its_number(self):
        binary = get_layer_by_path("codex-cli").capabilities.runtime.binary
        cm = self._cm({binary: {"version": "codex-cli 0.177.4", "path": "/bin/x"}})
        assert cm.reported_cli_version("m-1", binary) == "0.177.4"
        assert self._cm({binary: {"version": "0.170.0", "path": None}}).reported_cli_version("m-1", binary) == "0.170.0"

    def test_garbage_and_absence_read_as_unknown(self):
        binary = get_layer_by_path("codex-cli").capabilities.runtime.binary
        for status in ({binary: {"version": "garbage", "path": "/bin/x"}},
                       {binary: {"version": None, "path": None}},
                       {binary: {"version": 177, "path": None}},
                       {binary: "0.177.4"},
                       {"other": {"version": "0.177.4", "path": None}},
                       "0.177.4", None):
            assert self._cm(status).reported_cli_version("m-1", binary) == ""
        assert SatelliteConnectionManager().reported_cli_version("nope", binary) == ""

    @staticmethod
    def _start(model: str, reported: str):
        layer = _layer()
        cm = layer._cm
        cm.is_connected.return_value = True
        cm.tunnel_ok.return_value = True
        cm.machine_at_capacity.return_value = False
        cm.satellite_engines.return_value = frozenset({"codex-cli"})
        cm.reported_cli_version.return_value = reported
        cm.send_command = AsyncMock()
        from auth.path_policy import SecurityContext
        config = AgentConfig(agent_name="agent-1", execution_target="m-1",
                             execution_path="codex-cli", model=model,
                             security_context=SecurityContext(role="manager", username="", agent="agent-1",
                                                              is_admin_agent=False, session_scope="agent"))
        return layer, cm, config

    @pytest.mark.asyncio
    async def test_a_cli_older_than_the_floor_is_refused_before_any_frame(self):
        import config as app_config
        layer, cm, config = self._start(_FLOORED_MODEL, "0.170.0")
        caps = get_layer_by_path("codex-cli").capabilities
        with pytest.raises(RuntimeError) as refused:
            await layer.start_session("s-1", config)
        assert str(refused.value) == (
            f"This computer's {caps.display_name} is too old for "
            f"{app_config.MODEL_REGISTRY[_FLOORED_MODEL]['label']}. "
            "It updates when the computer signs in again. "
            "Pick another model for this chat until then."
        )
        cm.reported_cli_version.assert_called_once_with("m-1", caps.runtime.binary)
        cm.send_command.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model, reported", [
        (_FLOORED_MODEL, "0.177.4"),
        (_FLOORED_MODEL, "0.177.3"),
        (_FLOORED_MODEL, ""),
        ("gpt-6.2-sol", "0.170.0"),
    ])
    async def test_a_cli_at_the_floor_an_unknown_one_and_another_model_start(self, model, reported):
        layer, cm, config = self._start(model, reported)
        # The step after the floor: an engine with no remote adapter stops
        # the start there, so reaching it is passing the floor.
        no_adapter = SimpleNamespace(capabilities=get_layer_by_path("codex-cli").capabilities,
                                     remote_adapter=lambda: None)
        with patch("core.session.session_manager.get_layer_by_path", return_value=no_adapter), \
                pytest.raises(RuntimeError, match="has no remote adapter"):
            await layer.start_session("s-1", config)
        cm.send_command.assert_not_awaited()


# --- the resume probe: the engine's, on the resolved engine --------------------

class TestCanResume:
    @pytest.mark.asyncio
    async def test_a_codex_chat_with_an_empty_engine_column_resolves_the_agent_engine(self):
        # Delegate worker chats never stamp chats.execution_path; the raw
        # compare sent them through Claude's JSONL probe and refused the
        # thread-id resume. The engine is resolved the way the spawn does.
        layer = _layer()
        layer._cm.begin_command = AsyncMock()
        chat = {"agent": "codex-agent", "execution_path": "", "codex_thread_id": "thread-9",
                "execution_target": "m-1"}
        with patch("storage.database.get_chat_by_session", return_value=chat), \
             patch("core.session.session_manager.resolve_execution_path",
                   return_value="codex-cli") as resolve:
            assert await layer.can_resume_session("s-gone") is ResumeVerdict.RESUMABLE
        resolve.assert_called_once_with("codex-agent", "")
        layer._cm.begin_command.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_claude_chat_asks_the_machine_it_ran_on(self):
        layer = _layer()
        layer._cm.is_connected.return_value = True
        answered = asyncio.get_running_loop().create_future()
        answered.set_result({"resumable": True})
        layer._cm.begin_command = AsyncMock(return_value=("cid-1", answered))
        chat = {"agent": "pa", "execution_path": "claude-code-cli", "codex_thread_id": "",
                "execution_target": "m-1"}
        with patch("storage.database.get_chat_by_session", return_value=chat):
            assert await layer.can_resume_session("s-gone", username="alice") is ResumeVerdict.RESUMABLE
        msg = layer._cm.begin_command.await_args.args[1]
        assert msg["type"] == "check_session_resumable"
        assert msg["agent_slug"] == "pa" and msg["username"] == "alice"

def _priced_tools(tmp_path: Path, monkeypatch) -> Path:
    """A session config naming a priced tool whose limit is ten minutes and
    a tool with no price."""
    from services.mcp import mcp_manifest_store
    manifest = SimpleNamespace(name="walk-cost", server_name="walk-cost", costs=SimpleNamespace(rules=[object()]),
                               server=SimpleNamespace(tool_timeout_sec=600))
    monkeypatch.setattr(mcp_manifest_store, "get_all_manifests", lambda: {"walk-cost": manifest})
    monkeypatch.setattr(mcp_manifest_store, "get_manifest_by_config_key",
                        lambda key: manifest if key == "walk-cost" else None)
    path = tmp_path / "mcp-priced.json"
    path.write_text(json.dumps({"mcpServers": {"walk-cost": {"command": "x"}, "plain": {"command": "y"}}}))
    return path


@pytest.mark.asyncio
async def test_a_paired_terminal_with_a_priced_tool_waits_past_its_limit(tmp_path, monkeypatch):
    """A paired computer's terminal gets the wait in its payload's
    environment, which every computer lays over the CLI's; a terminal with
    no priced tool keeps the CLI's own."""
    machine = {"capabilities": json.dumps({"local_tunnel_port": 18400, "os": "linux"}),
               "pairing_scope": "admin"}
    priced = _priced_tools(tmp_path, monkeypatch)
    plain = tmp_path / "mcp-plain.json"
    plain.write_text(json.dumps({"mcpServers": {"plain": {"command": "y"}}}))
    with patch("core.remote.remote_mcp_rewrite._tool_arg_paths_env", return_value=None), \
         patch("storage.remote_store.get_remote_machine", return_value=machine), \
         patch("auth.session_token.create_session_token", return_value="JWT"), \
         patch("storage.database.get_user_sub_by_username", return_value="sub-alice"):
        waits = []
        for path in (priced, plain):
            cfg = _snapshot_config(tmp_path, interactive=True, mcp_config_path=str(path),
                                   extra_env={"_CLAUDE_CREDS_BLOB": json.dumps(_CLAUDE_BLOB)})
            plan = await _snapshot_layer()._build_start_payload("sess-1", cfg, "claude-code-cli")
            waits.append(plan.payload["env"].get("CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS"))
    assert waits == ["660000", None]


@pytest.mark.asyncio
async def test_a_start_on_a_computer_carries_every_sessions_git_settings(tmp_path):
    """The settings every session's git runs with ride the start's
    environment whole, a judge's start included, on both engines."""
    import dataclasses

    from services.oauth import credential_resolver
    git_env = credential_resolver.session_git_env()
    cases = _snapshot_cases(tmp_path)
    for name in ("claude_resume_judge", "codex_oauth_dashboard"):
        path, cfg = cases[name]
        cfg = dataclasses.replace(cfg, credential_env={**cfg.credential_env, **git_env})
        with _pinned_inputs():
            payload = (await _snapshot_layer()._build_start_payload("sess-1", cfg, path)).payload
        assert {k: payload["env"].get(k) for k in git_env} == git_env, name


@pytest.mark.asyncio
async def test_a_start_on_a_computer_denies_the_engine_the_state_files_the_judge_refuses(tmp_path):
    """A Claude Code start on a paired computer ships the state files the
    path judge refuses to read as the engine's own read rules, on that
    computer's agent folder; a computer that reported no folder gets the
    built-in tools alone."""
    import dataclasses

    from core.layers.cli.config_dir import DISALLOWED_BUILTIN_TOOLS
    from services import path_roles
    path, cfg = _snapshot_cases(tmp_path)["claude_oauth_dashboard"]
    for agents_dir, reads in (
            ("/home/dave/.oto-dock/agents", path_roles.engine_read_denials(
                f"/home/dave/.oto-dock/agents/{cfg.agent_name}")),
            ("", [])):
        where = placement.PlacementCapabilities(agents_dir=agents_dir)
        ctx = SimpleNamespace(**{**vars(cfg.security_context), "placement": where})
        with _pinned_inputs():
            payload = (await _snapshot_layer()._build_start_payload(
                "sess-1", dataclasses.replace(cfg, security_context=ctx), path)).payload
        assert payload["disallowed_tools"] == [*DISALLOWED_BUILTIN_TOOLS, *reads], agents_dir

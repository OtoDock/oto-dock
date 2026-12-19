"""The start settings in one copy: each engine's session start comes from one
standard-library builder (``core/layers/cli/cli_start_settings.py``,
``core/layers/codex/codex_start_settings.py``), which the platform and a
paired computer's program (its byte-identical vendored copy) each call with
their own values: the hook commands, the hook waits, the deny list, the
status line's script, the start parts, the folders.

The ``_frozen_*`` functions are each side's own functions as they stood before
the builders, copied whole: a computer one program behind still writes its
files with them. For every input of the grids the side's writer, which now
calls the builder, gives the same bytes. A change of a start on purpose
names its difference in a test of its own, beside these, and in
``_ON_PURPOSE``, which these tests add to the frozen copies.

The builders are imported inside the tests, so each test stands alone.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._paths import REPO_ROOT

_SID = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"

#: (engine, proxy source, vendored copy, hash constant, the drift check's module name)
_BUILDERS = (
    ("claude", "proxy/core/layers/cli/cli_start_settings.py",
     "satellite/_vendored/cli_start_settings.py", "SHARED_CLI_START_SETTINGS_HASH", "cli_start_settings"),
    ("codex", "proxy/core/layers/codex/codex_start_settings.py",
     "satellite/_vendored/codex_start_settings.py", "SHARED_CODEX_START_SETTINGS_HASH", "codex_start_settings"),
)
_BUILDER_IDS = [b[0] for b in _BUILDERS]

#: Every mode word a terminal's flags read (the stored-only ones and an empty
#: or unknown word included), and every sandbox a start may carry.
_MODES = ("ask", "autoReview", "dontAsk", "plan", "auto", "judge", "", "acceptEdits")
_SANDBOXES = ("read-only", "workspace-write", "danger-full-access")


@pytest.fixture(autouse=True)
def _a_home_of_its_own(tmp_path, monkeypatch):
    """The program's writers run here under a home folder of the test's own."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))


# ---------------------------------------------------------------------------
# The frozen copies
# ---------------------------------------------------------------------------

_FROZEN_DISABLED_BUILTIN_PLUGINS = (
    "cc-plugin-plugin-authoring@builtin",
    "cc-plugin-you-should-know@builtin",
    "cc-plugin-claude-test@builtin",
    "cc-plugin-mods-guide@builtin",
    "cc-plugin-mermaid@builtin",
    "cc-plugin-responsive-mode@builtin",
    "cc-plugin-tips@builtin",
    "cc-plugin-easel@builtin",
    "cc-plugin-claude-platform@builtin",
    "cc-plugin-privacy@builtin",
)
#: The built-ins switched off on purpose since the frozen copies
#: (``tests/execution/test_sandbox.py``, the built-ins test).
_DISABLED_ON_PURPOSE = (
    "cc-plugin-verbs@builtin",
    "cc-plugin-example-prompts@builtin",
    "cc-plugin-promos@builtin",
    "cc-plugin-terminal-progress@builtin",
    "cc-plugin-title-mark@builtin",
    "cc-plugin-buddy@builtin",
    "cc-plugin-keep-awake@builtin",
    "cc-plugin-plan@builtin",
)
_FROZEN_TOOL_RESULT_EVENTS = ("PostToolUse", "PostToolUseFailure")

#: What every start gained on purpose since the frozen copies, at the place
#: the builder writes it: a command in a skill's text runs no more
#: (``tests/execution/test_skill_text_commands.py``), Remote Control is off
#: in every session the platform starts, and a tool server's own skills load
#: in none.
_ON_PURPOSE = {"disableSkillShellExecution": True, "disableRemoteControl": True,
               "disableDirectMcpSkills": True}


def _with_changes_on_purpose(settings: dict) -> dict:
    out: dict = {}
    for key, value in settings.items():
        out[key] = value
        if key == "useAutoModeDuringPlan":
            out.update(_ON_PURPOSE)
    return out


def _platform_with_changes_on_purpose(settings: dict) -> dict:
    """The platform's frozen settings with the changes made on purpose since,
    and its own: the engine refuses to read what the path judge refuses
    (``path_roles.engine_read_denials``, ``tests/auth/test_protected_names.py``)."""
    from services import path_roles
    out = _with_changes_on_purpose(settings)
    out["permissions"] = {"deny": [*settings["permissions"]["deny"], *path_roles.engine_read_denials()]}
    return out


def _now(frozen: bytes) -> bytes:
    """A frozen computer file with the changes made on purpose since."""
    return (json.dumps(_with_changes_on_purpose(json.loads(frozen)), indent=2) + "\n").encode("utf-8")


def _frozen_computer_cli_settings(claude_dir: Path, disallowed_tools: list | None = None,
                                  start_parts: int = 0, scripts_dir: Path | None = None) -> bytes:
    """The bytes ``satellite/sessions/cli_session._write_cli_hooks`` wrote."""
    from satellite import config
    from satellite.config import hook_command
    scripts = scripts_dir or claude_dir
    gate = hook_command(scripts / "permission_gate.py")
    forwarder = hook_command(scripts / "tool_result_forwarder.py")
    subagent = hook_command(scripts / "subagent_tracker.py")
    stop = hook_command(scripts / "stop_tracker.py")
    usage_script = scripts / "usage_report.py"
    start = hook_command(scripts / "start_context.py")

    settings = {
        "autoMemoryEnabled": False,
        "autoUpdates": False,
        "enabledPlugins": {plugin: False for plugin in (*_FROZEN_DISABLED_BUILTIN_PLUGINS, *_DISABLED_ON_PURPOSE)},
        "syncClaudeAiSkills": False,
        "syncClaudeAiPlugins": False,
        "disableClaudeAiConnectors": True,
        "useAutoModeDuringPlan": False,
        **(
            {"permissions": {"deny": list(disallowed_tools)}}
            if disallowed_tools else {}
        ),
        **(
            {"statusLine": {"type": "command", "command": hook_command(usage_script), "padding": 0}}
            if usage_script.is_file() else {}
        ),
        "hooks": {
            "PreToolUse": [{
                "matcher": "",
                "hooks": [{
                    "type": "command",
                    "command": gate,
                    "timeout": config.HOOK_WAIT_S,
                    "onFailure": "block",
                }],
            }],
            **{event: [{
                "matcher": "",
                "hooks": [{
                    "type": "command",
                    "command": forwarder,
                    "timeout": 10,
                }],
            }] for event in _FROZEN_TOOL_RESULT_EVENTS},
            "SubagentStop": [{
                "matcher": "",
                "hooks": [{
                    "type": "command",
                    "command": subagent,
                    "timeout": 10,
                }],
            }],
            "Stop": [{
                "matcher": "",
                "hooks": [{
                    "type": "command",
                    "command": stop,
                    "timeout": config.HOOK_WAIT_S,
                }],
            }],
        }
    }
    if start_parts > 0:
        settings["hooks"]["SessionStart"] = [{
            "matcher": "",
            "hooks": [{"type": "command", "command": f"{start} {i} {start_parts}", "timeout": 20}
                      for i in range(1, start_parts + 1)],
        }]
    return (json.dumps(settings, indent=2) + "\n").encode("utf-8")


def _frozen_platform_build_settings(sandbox_claude_dir: str) -> dict:
    """``core/layers/cli/config_dir.build_settings``."""
    from core.layers.cli.config_dir import DISALLOWED_BUILTIN_TOOLS
    from core.sandbox import session_config_dir as scd
    py = scd.sandbox_python()
    gate = f'{py} -I "{sandbox_claude_dir}/permission_gate.py"'
    forwarder = f'{py} -I "{sandbox_claude_dir}/tool_result_forwarder.py"'
    subagent = f'{py} -I "{sandbox_claude_dir}/subagent_tracker.py"'
    stop = f'{py} -I "{sandbox_claude_dir}/stop_tracker.py"'
    usage = f'{py} -I "{sandbox_claude_dir}/usage_report.py"'
    start = f'{py} -I "{sandbox_claude_dir}/start_context.py"'
    from core.session.start_context import HOOK_PARTS

    return {
        "sandbox": {
            "enabled": False,
            "failIfUnavailable": False,
        },
        "autoMemoryEnabled": False,
        "autoUpdates": False,
        "enabledPlugins": {plugin: False for plugin in (*_FROZEN_DISABLED_BUILTIN_PLUGINS, *_DISABLED_ON_PURPOSE)},
        "syncClaudeAiSkills": False,
        "syncClaudeAiPlugins": False,
        "disableClaudeAiConnectors": True,
        "useAutoModeDuringPlan": False,
        "permissions": {
            "deny": list(DISALLOWED_BUILTIN_TOOLS),
        },
        "statusLine": {
            "type": "command",
            "command": usage,
            "padding": 0,
        },
        "hooks": {
            "PreToolUse": [{
                "matcher": "",
                "hooks": [{
                    "type": "command",
                    "command": gate,
                    "timeout": scd.LONG_HOOK_TIMEOUT_S,
                    "onFailure": "block",
                }],
            }],
            **{event: [{
                "matcher": "",
                "hooks": [{
                    "type": "command",
                    "command": forwarder,
                    "timeout": 10,
                }],
            }] for event in _FROZEN_TOOL_RESULT_EVENTS},
            "SubagentStop": [{
                "matcher": "",
                "hooks": [{
                    "type": "command",
                    "command": subagent,
                    "timeout": 10,
                }],
            }],
            "Stop": [{
                "matcher": "",
                "hooks": [{
                    "type": "command",
                    "command": stop,
                    "timeout": scd.STOP_HOOK_TIMEOUT_S,
                }],
            }],
            "SessionStart": [{
                "matcher": "",
                "hooks": [{"type": "command", "command": f"{start} {i} {HOOK_PARTS}", "timeout": 20}
                          for i in range(1, HOOK_PARTS + 1)],
            }],
        }
    }


def _frozen_computer_codex_hooks(codex_dir: Path, *, session_text_hook: bool = False, start_context: bool = False,
                                 scripts_dir: Path | None = None) -> bytes:
    """The bytes ``satellite/sessions/codex_session._write_codex_hooks`` wrote."""
    from satellite import config
    from satellite.config import codex_hook_command
    scripts = scripts_dir or codex_dir

    def _hook(script: str, timeout: int) -> dict:
        return {
            "matcher": "",
            "hooks": [{
                "type": "command",
                "command": codex_hook_command(scripts / script),
                "timeout": timeout,
            }],
        }
    hooks = {
        "hooks": {
            "PreToolUse": [_hook("permission_gate.py", config.HOOK_WAIT_S)],
            "PostToolUse": [_hook("tool_result_forwarder.py", 10)],
            "SubagentStop": [_hook("subagent_tracker.py", 10)],
            "Stop": [_hook("stop_tracker.py", config.HOOK_WAIT_S)],
        },
    }
    starts = [{**_hook(s, t)["hooks"][0], "additionalContextLimit": 0} for s, t, on in (
        ("session_text.py", 10, session_text_hook), ("start_context.py", 20, start_context)) if on]
    if starts:
        hooks["hooks"]["SessionStart"] = [{"matcher": "", "hooks": starts}]
    return (json.dumps(hooks, indent=2) + "\n").encode("utf-8")


def _frozen_platform_session_start_hook(command: str, start_command: str = "") -> list[dict]:
    """``core/layers/codex/config_dir.session_start_hook``."""
    hooks = [{"type": "command", "command": command, "timeout": 10, "additionalContextLimit": 0}]
    if start_command:
        hooks.append({"type": "command", "command": start_command, "timeout": 20,
                      "additionalContextLimit": 0})
    return [{"matcher": "", "hooks": hooks}]


def _frozen_platform_build_hooks(sandbox_codex_dir: str) -> dict:
    """``core/layers/codex/config_dir.build_hooks``."""
    from core.sandbox import session_config_dir as scd
    gate = f"{sandbox_codex_dir}/permission_gate.py"
    forwarder = f"{sandbox_codex_dir}/tool_result_forwarder.py"
    subagent = f"{sandbox_codex_dir}/subagent_tracker.py"
    stop = f"{sandbox_codex_dir}/stop_tracker.py"
    session_text = f"{sandbox_codex_dir}/session_text.py"
    start = f"{sandbox_codex_dir}/start_context.py"

    def _hook(command: str, timeout: int) -> list[dict]:
        return [{
            "matcher": "",
            "hooks": [{"type": "command", "command": command, "timeout": timeout}],
        }]

    py = scd.sandbox_python()
    return {
        "hooks": {
            "PreToolUse": _hook(f'{py} -I "{gate}"', scd.LONG_HOOK_TIMEOUT_S),
            "PostToolUse": _hook(f'{py} -I "{forwarder}"', 10),
            "SubagentStop": _hook(f'{py} -I "{subagent}"', 10),
            "Stop": _hook(f'{py} -I "{stop}"', scd.STOP_HOOK_TIMEOUT_S),
            "SessionStart": _frozen_platform_session_start_hook(f'{py} -I "{session_text}"', f'{py} -I "{start}"'),
        },
    }


def _frozen_computer_terminal_flags(config: dict, cwd: str, own_text: bool, session_id: str) -> list[str]:
    """The flags ``satellite/terminal/codex_pty_session.CodexPtySession.start``
    built, up to its command."""
    from satellite._vendored import session_text
    from satellite._vendored.codex_approvals import (
        approval_for_sandbox,
        tui_reviewer_flags,
    )
    sandbox_mode = config.get("sandbox_mode", "workspace-write")
    approval = approval_for_sandbox(sandbox_mode)
    flags = [
        "--no-alt-screen",
        "-s", sandbox_mode,
        "-a", approval,
        "--dangerously-bypass-hook-trust",
        "--no-daemon",
        "-C", str(cwd),
    ]
    model = config.get("model", "")
    if model:
        flags += ["-m", model]
    flags += tui_reviewer_flags(config.get("permission_mode") or "")
    effort = config.get("effort", "")
    if effort:
        flags += ["-c", f'model_reasoning_effort="{effort}"']
    if own_text:
        flags += ["-p", session_text.checked_name(session_id)]
    return flags


def _frozen_platform_tui_flags(*, sandbox_mode: str, cwd: str, model: str, permission_mode: str,
                               effort: str) -> list[str]:
    """``core/layers/codex/spawn._tui_flags``."""
    from core.layers.codex.codex_approvals import (
        approval_for_sandbox,
        tui_reviewer_flags,
    )
    flags = [
        "--no-alt-screen",
        "-s", sandbox_mode,
        "-a", approval_for_sandbox(sandbox_mode),
        "--dangerously-bypass-hook-trust",
        "--no-daemon",
        "-C", cwd,
    ]
    if model:
        flags += ["-m", model]
    flags += tui_reviewer_flags(permission_mode)
    flags += ["-c", "sandbox_workspace_write.network_access=false"]
    if effort:
        flags += ["-c", f'model_reasoning_effort="{effort}"']
    return flags


def _frozen_features_table(hooks_floor: bool, mcp_toml: str) -> tuple[str, str]:
    """``satellite/sessions/codex_files.features_table``."""
    lines = mcp_toml.split("\n") if mcp_toml else []
    keys: list[str] = ["plugins = false"]
    rest = mcp_toml
    if lines and lines[0].strip() == "[features]":
        end = len(lines)
        for i in range(1, len(lines)):
            stripped = lines[i].strip()
            if stripped.startswith("[") and stripped != "[features]":
                end = i
                break
        for raw in lines[1:end]:
            line = raw.strip()
            if line and not line.startswith("#"):
                keys.append(line)
        rest = "\n".join(lines[end:]).strip() if end < len(lines) else ""
    if hooks_floor:
        keys.append("hooks = true")
    seen: set[str] = set()
    unique: list[str] = []
    for key in keys:
        name = key.split("=", 1)[0].strip()
        if name in seen:
            continue
        seen.add(name)
        unique.append(key)
    return "[features]\n" + "\n".join(unique), rest


def _frozen_spawn_env(cpu_count: int | None, bash: str) -> dict[str, str]:
    """The flags ``proxy/core/sandbox/env_builder.py``, ``cli_session`` and
    ``pty_session`` each set on a Claude Code spawn (the same lines)."""
    return {
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        "DISABLE_AUTOUPDATER": "1",
        "CLAUDE_CODE_DISABLE_BUNDLED_SKILLS": "1",
        "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "1",
        "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1",
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1",
        "MCP_SERVER_CONNECTION_BATCH_SIZE": str(min(16, max(3, 2 * (cpu_count or 1)))),
        "CLAUDE_CODE_SHELL": bash,
        "CLAUDE_CODE_SHELL_PREFIX": "",
        "CLAUDE_ENV_FILE": "",
    }


#: What every spawn's environment gained on purpose since the frozen copy.
_ENV_ON_PURPOSE = {
    # A chat goes on with another of the pool's sign-ins without a question.
    "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1",
    # An Auto chat whose check could not run keeps its process.
    "CLAUDE_CODE_DISABLE_UNCHECKED_ACTIONS_ERROR": "1",
    # A command's shell starts once the gate has answered.
    "CLAUDE_CODE_DISABLE_SHELL_HEAD_START": "1",
}

#: What the three Claude Code spawns passed after the prompt file.
_FROZEN_START_FLAGS = ["--system-prompt-snapshot", "off", "--setting-sources", "user", "--strict-mcp-config"]

#: The ``[features]`` keys every Codex start gained on purpose since the frozen
#: copies, after the lean start's key: the ChatGPT account's own apps off
#: (``test_codex_apps_are_off_in_every_session``) and each skill's description
#: shown to the model (``test_codex_skill_descriptions_reach_the_model_in_every_session``).
_FEATURES_ON_PURPOSE = ("apps = false", "omit_skill_descriptions = false")


# ---------------------------------------------------------------------------
# The wiring
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("engine,src,vendored,hash_const,mod_name", _BUILDERS, ids=_BUILDER_IDS)
def test_each_builder_is_vendored_byte_for_byte_and_checked_at_boot(engine, src, vendored, hash_const, mod_name):
    """The computer runs the platform's builder: its copy is the source byte
    for byte, the hash line is the source's, the sync script and the drift
    test list it, and the program's boot check refuses a drifted copy."""
    import importlib

    from satellite import config as sat_config
    from tests.mcp.test_installer_vendor_drift import _VENDORED
    source = (REPO_ROOT / src).read_bytes()
    assert (REPO_ROOT / vendored).read_bytes() == source
    digest = hashlib.sha256(source).hexdigest()
    assert getattr(sat_config, hash_const) == digest
    assert (src, vendored, hash_const) in _VENDORED
    assert f'"{src}|{vendored}|{hash_const}"' in (REPO_ROOT / "scripts" / "sync-satellite-code.sh").read_text()
    main = (REPO_ROOT / "satellite" / "__main__.py").read_text()
    assert f'("{mod_name}", {hash_const}),' in main
    assert importlib.import_module(f"satellite._vendored.{mod_name}").self_hash() == digest


@pytest.mark.parametrize("engine,src,vendored,hash_const,mod_name", _BUILDERS, ids=_BUILDER_IDS)
def test_each_builder_imports_the_standard_library_alone(engine, src, vendored, hash_const, mod_name):
    """A computer runs Python 3.10 and the copy sits alone in a flat folder:
    no sibling import, no module newer than 3.10 (``tomllib`` is 3.11), no
    syntax newer than 3.10."""
    text = (REPO_ROOT / src).read_text(encoding="utf-8")
    tree = ast.parse(text, feature_version=(3, 10))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0, "a relative import"
            imported.add((node.module or "").split(".")[0])
        elif isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
    assert imported <= set(sys.stdlib_module_names) | {"__future__"}, imported
    assert "tomllib" not in imported


def test_no_credential_passes_through_a_builder():
    """The terminal's key helper carries the API key, so it stays with each
    side's spawn; the credential exit's variables are set elsewhere. Neither
    builder names a key, and the environment flags carry none."""
    from core.layers.cli import cli_start_settings
    for _engine, src, *_rest in _BUILDERS:
        text = (REPO_ROOT / src).read_text(encoding="utf-8")
        for word in ("apiKeyHelper", "ANTHROPIC_API_KEY", "OTO_CLAUDE_API_KEY", "HTTPS_PROXY", "PROXY_API_KEY"):
            assert word not in text, (src, word)
    assert not [k for k in cli_start_settings.spawn_env("/bin/bash") if "KEY" in k or "TOKEN" in k or "PROXY" in k]


# ---------------------------------------------------------------------------
# Claude Code: settings.json
# ---------------------------------------------------------------------------

def _computer_claude_dirs(tmp_path: Path, home: bool, usage: bool) -> tuple[Path, Path]:
    """The store (the scripts) and the folder the engine reads (the session's
    home in the store, or the store itself)."""
    store = tmp_path / "agent" / "users" / "alice" / ".claude"
    store.mkdir(parents=True)
    for script in ("permission_gate.py", "stop_tracker.py"):
        (store / script).write_text("# hook\n")
    if usage:
        (store / "usage_report.py").write_text("# usage\n")
    engine = store / "own" / _SID if home else store
    engine.mkdir(parents=True, exist_ok=True)
    return store, engine


@pytest.mark.parametrize("home", [False, True], ids=["store", "home"])
@pytest.mark.parametrize("usage", [False, True], ids=["no-status-script", "status-script"])
@pytest.mark.parametrize("start_parts", [0, 2])
@pytest.mark.parametrize("deny", [None, [], ["CronCreate", "Artifact"]], ids=["no-deny", "empty-deny", "deny"])
def test_a_computers_claude_settings_are_the_frozen_ones(tmp_path, deny, start_parts, usage, home):
    """A headless session's start and its terminal's (both call
    ``_write_cli_hooks`` with the payload's deny list and start parts), and a
    pushed file written back (``rewrite_cli_hooks``): the bytes the frozen
    copy wrote, and the builder's own output with the computer's values."""
    from satellite import config as sat_config
    from satellite._vendored import cli_start_settings
    from satellite.sessions import cli_session
    store, engine = _computer_claude_dirs(tmp_path, home, usage)
    want = _now(_frozen_computer_cli_settings(engine, deny, start_parts, scripts_dir=store))
    built = cli_start_settings.settings(
        lambda script: sat_config.hook_command(store / script),
        gate_timeout=sat_config.HOOK_WAIT_S, stop_timeout=sat_config.HOOK_WAIT_S,
        deny=deny, status_line=usage, start_parts=start_parts)
    assert (json.dumps(built, indent=2) + "\n").encode("utf-8") == want

    # The start, as CLISession.start and PtySession.start call it.
    cli_session._write_cli_hooks(engine, deny, start_parts, scripts_dir=store)
    assert (engine / "settings.json").read_bytes() == want
    # A push of the store's file, written back for the live session.
    (engine / "settings.json").unlink()
    session = SimpleNamespace(config={"disallowed_tools": deny, "start_context_parts": start_parts},
                              _claude_dir=store, _engine_dir=engine)
    cli_session.rewrite_cli_hooks(session)
    assert (engine / "settings.json").read_bytes() == want


def test_a_computers_claude_settings_with_its_defaults_are_the_frozen_ones(tmp_path):
    """The writer called with its folder alone (no deny list, no start part,
    the scripts beside the file)."""
    from satellite.sessions import cli_session
    from satellite.sessions.cli_session import _write_cli_hooks
    _write_cli_hooks(tmp_path)
    assert (tmp_path / "settings.json").read_bytes() == _now(_frozen_computer_cli_settings(tmp_path))
    assert "DISABLED_BUILTIN_PLUGINS" not in vars(cli_session)
    assert "TOOL_RESULT_EVENTS" not in vars(cli_session)


@pytest.mark.parametrize("sandbox_claude_dir", ["/users/alice/.claude", "/workspace/.claude", "/caller/.claude"])
def test_the_platforms_claude_settings_are_the_frozen_ones(sandbox_claude_dir):
    """``build_settings`` (written for a compute session and every local one)
    gives the frozen copy's bytes, and the builder with the platform's own
    values gives the same."""
    from core.layers.cli import cli_start_settings
    from core.layers.cli.config_dir import DISALLOWED_BUILTIN_TOOLS, build_settings
    from core.sandbox import session_config_dir as scd
    from core.session.start_context import HOOK_PARTS
    from services import path_roles
    want = json.dumps(_platform_with_changes_on_purpose(_frozen_platform_build_settings(sandbox_claude_dir)),
                      indent=2)
    assert json.dumps(build_settings(sandbox_claude_dir), indent=2) == want
    py = scd.sandbox_python()
    built = cli_start_settings.settings(
        lambda script: f'{py} -I "{sandbox_claude_dir}/{script}"',
        gate_timeout=scd.LONG_HOOK_TIMEOUT_S, stop_timeout=scd.STOP_HOOK_TIMEOUT_S,
        deny=[*DISALLOWED_BUILTIN_TOOLS, *path_roles.engine_read_denials()], status_line=True,
        start_parts=HOOK_PARTS, inner_sandbox_off=True)
    assert json.dumps(built, indent=2) == want


def test_the_two_sides_differ_only_by_the_values_they_pass(tmp_path):
    """What each side passes on purpose: the platform's inner sandbox off,
    its deny list and status line always, every start part and its isolated
    sandbox python; the computer's deny list as shipped, its status line only
    beside the script, its start parts as the payload asks, and
    ``hook_command``. Everything else is one copy."""
    from core.layers.cli import cli_start_settings
    from core.layers.cli.config_dir import build_settings
    from satellite import config as sat_config
    from satellite.sessions import cli_session
    platform = build_settings("/users/alice/.claude")
    cli_session._write_cli_hooks(tmp_path)
    computer = json.loads((tmp_path / "settings.json").read_text())
    least = cli_start_settings.settings(str, gate_timeout=1, stop_timeout=1, deny=None, status_line=False,
                                        start_parts=0)
    assert set(computer) == set(least)
    assert set(platform) - set(computer) == {"sandbox", "permissions", "statusLine"}
    assert set(platform["hooks"]) - set(computer["hooks"]) == {"SessionStart"}
    for key in set(computer) - {"hooks"}:
        assert computer[key] == platform[key], key
    gate = computer["hooks"]["PreToolUse"][0]["hooks"][0]
    assert gate["command"] == sat_config.hook_command(tmp_path / "permission_gate.py")
    assert platform["hooks"]["PreToolUse"][0]["hooks"][0]["command"].endswith(
        ' -I "/users/alice/.claude/permission_gate.py"')
    for event in computer["hooks"]:
        mine = computer["hooks"][event][0]["hooks"][0]
        theirs = platform["hooks"][event][0]["hooks"][0]
        assert {k: v for k, v in mine.items() if k != "command"} == {
            k: v for k, v in theirs.items() if k != "command"}, event


# ---------------------------------------------------------------------------
# Claude Code: the environment and the command line
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cores", [None, 1, 6, 64])
def test_every_claude_spawn_sets_the_frozen_flags(monkeypatch, cores):
    """The platform's environment (every local and compute spawn) and the
    computer's two spawns set one copy of the flags; the three spawns pass
    one copy of the command line flags."""
    import os

    from core.layers.cli import cli_start_settings
    from core.layers.codex.codex_start_settings import root_bash
    from core.sandbox.env_builder import build_session_env
    from satellite._vendored import cli_start_settings as vendored
    monkeypatch.setattr(os, "cpu_count", lambda: cores)
    want = {**_frozen_spawn_env(cores, root_bash()), **_ENV_ON_PURPOSE}
    assert cli_start_settings.spawn_env(root_bash()) == want
    assert vendored.spawn_env(root_bash()) == want
    env = build_session_env("sess-flags", "personal-assistant")
    assert {k: env.get(k) for k in want} == want
    assert list(cli_start_settings.START_FLAGS) == _FROZEN_START_FLAGS
    assert list(vendored.START_FLAGS) == _FROZEN_START_FLAGS






@pytest.mark.parametrize("bash", ["/usr/bin/bash", ""])
def test_every_claude_spawn_names_the_bash_the_check_reads(monkeypatch, tmp_path, bash):
    """Claude Code runs each command in the shell ``CLAUDE_CODE_SHELL`` names:
    the root-owned bash Codex's lines go to (``codex_start_settings.root_bash``),
    on the platform's every local and compute spawn and over a tool's env,
    or "" where there is none, which Claude Code skips for the person's own
    shell."""
    import config
    from core.layers.cli import spawn as cli_spawn
    from core.layers.codex import codex_start_settings
    from core.sandbox.env_builder import build_session_env
    from tests._engines import stub_builder
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    monkeypatch.setattr(codex_start_settings, "root_bash", lambda: bash)
    monkeypatch.setattr(cli_spawn, "root_bash", lambda: bash)
    assert build_session_env("sess-shell", "personal-assistant")["CLAUDE_CODE_SHELL"] == bash
    # A prefix program and a sourced script would decide what runs: none.
    tool_env = {"CLAUDE_CODE_SHELL": "/home/u/zsh", "CLAUDE_CODE_SHELL_PREFIX": "/home/u/wrap",
                "CLAUDE_ENV_FILE": "/home/u/env.sh"}
    for interactive in (False, True):
        spawn = cli_spawn.ClaudeSpawn(
            "sess-shell", None, None, permission_mode="ask", model="claude-sonnet-5", interactive=interactive,
            extra_env=tool_env, credential_env=tool_env,
            sandbox_builder=stub_builder(SimpleNamespace(host_claude_dir=None, username="", role="")))
        _cmd, env, _cwd = spawn.build_spawn_command()
        assert env["CLAUDE_CODE_SHELL"] == bash, interactive
        assert env["CLAUDE_CODE_SHELL_PREFIX"] == env["CLAUDE_ENV_FILE"] == "", interactive


def test_every_codex_spawn_on_the_platform_takes_the_builders_environment(monkeypatch):
    """The app server's environment (a compute machine runs it too) and a
    terminal's: one place for a variable of every Codex session, beside the
    vendored copy the computer's two spawns lay."""
    from core.layers.codex import codex_start_settings, env, spawn
    from satellite._vendored import codex_start_settings as vendored
    want = {"OTO_BASH": codex_start_settings.root_bash()}
    assert codex_start_settings.spawn_env() == vendored.spawn_env() == want
    monkeypatch.setattr(codex_start_settings, "spawn_env", lambda: {"OTO_CODEX_PROBE": "1"})
    daemon = env.daemon_env("sess-env", "personal-assistant", username="", user_role="",
                            codex_bin="/usr/bin/codex", extra_env={})
    tui = spawn._tui_env("sess-env", "personal-assistant", "", "", "/usr/bin/codex", {})
    assert daemon.get("OTO_CODEX_PROBE") == tui.get("OTO_CODEX_PROBE") == "1"
    # The builder's variables are laid after the extra env, as the paired
    # program lays them: an OTO_BASH there never wins.
    monkeypatch.setattr(codex_start_settings, "spawn_env", lambda: {"OTO_BASH": "/bin/bash"})
    extra = {"OTO_BASH": "/home/u/bash"}
    daemon = env.daemon_env("sess-env", "personal-assistant", username="", user_role="",
                            codex_bin="/usr/bin/codex", extra_env=extra)
    tui = spawn._tui_env("sess-env", "personal-assistant", "", "", "/usr/bin/codex", extra)
    assert daemon["OTO_BASH"] == tui["OTO_BASH"] == "/bin/bash"


def test_the_bash_a_codex_line_runs_in_is_one_root_owns_all_the_way(tmp_path, monkeypatch):
    """``root_bash``: a bash a person could change, or reach through a
    folder or a link of theirs, is no bash for Codex's lines; Windows has
    none."""
    import os

    from core.layers.codex import codex_start_settings as st
    if st._root_owned("/bin/bash"):
        assert st.root_bash() == "/bin/bash"
    own = tmp_path / "bash"
    own.write_text("#!/bin/sh\n")
    own.chmod(0o755)
    link = tmp_path / "link"
    link.symlink_to("/bin/bash")
    assert not st._root_owned(str(own)) and not st._root_owned(str(link))
    assert not st._root_owned(str(tmp_path / "none")) and not st._root_owned("/")
    folder = tmp_path / "d"
    folder.symlink_to("/usr/bin")
    assert not st._root_owned(str(folder / "bash")), "a person's link to root's folder"
    monkeypatch.setattr(st, "BASH_PATHS", (str(own), "/bin/bash"))
    assert st.root_bash() == ("/bin/bash" if st._root_owned("/bin/bash") else "")
    monkeypatch.setattr(os, "name", "nt")
    assert st.root_bash() == "" and st.spawn_env() == {"OTO_BASH": ""}


_DIR, _FILE, _LINK = 0o040755, 0o100755, 0o120777


@pytest.mark.parametrize("table, owned", [
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, _FILE)}, True),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, 0o040777), "/usr/bin/bash": (0, _FILE)}, False),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, 0o040775), "/usr/bin/bash": (0, _FILE)}, False),
    ({"/": (0, _DIR), "/usr": (1000, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, _FILE)}, False),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, 0o100775)}, False),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, 0o100757)}, False),
    ({"/": (0, 0o041777), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, _FILE)}, False),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, _LINK, "/home/u/bash"),
      "/home": (0, _DIR), "/home/u": (1000, _DIR), "/home/u/bash": (0, _FILE)}, False),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, _LINK, "/etc/alt/bash"),
      "/etc": (0, _DIR), "/etc/alt": (0, _DIR), "/etc/alt/bash": (1000, _LINK, "/bin/real"),
      "/bin": (0, _DIR), "/bin/real": (0, _FILE)}, False),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, _LINK, "/etc/alt/bash"),
      "/etc": (0, _DIR), "/etc/alt": (0, _DIR), "/etc/alt/bash": (0, _LINK, "../../bin/real"),
      "/bin": (0, _DIR), "/bin/real": (0, _FILE)}, True),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, _LINK, "/etc/alt/bash"),
      "/etc": (0, _DIR), "/etc/alt": (0, 0o040777), "/etc/alt/bash": (0, _LINK, "/bin/real"),
      "/bin": (0, _DIR), "/bin/real": (0, _FILE)}, False),
    ({"/": (0, _DIR), "/usr": (0, _DIR), "/usr/bin": (0, _DIR), "/usr/bin/bash": (0, _LINK, "/usr/bin/bash")}, False),
])
def test_the_walk_to_the_bash_checks_every_folder_and_every_link(table, owned, monkeypatch):
    """A stat table laid on the module's ``os``: a folder on the way that is
    not root's or that a group or others may write, a bash a group or others
    may write, a root link whose target lies in a person's folder, a person's
    link in the middle of a chain, a writable folder that holds one, and a
    loop of links are each refused; a chain root owns throughout is taken."""
    from core.layers.codex import codex_start_settings as st

    def lstat(name):
        if name not in table:
            raise FileNotFoundError(name)
        uid, mode = table[name][:2]
        return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

    def readlink(name):
        return table[name][2]

    with monkeypatch.context() as m:
        m.setattr(st.os, "lstat", lstat)
        m.setattr(st.os, "stat", lstat)
        m.setattr(st.os, "readlink", readlink)
        m.setattr(st.os, "access", lambda name, how: bool(table[name][1] & 0o111))
        assert st._root_owned("/usr/bin/bash") is owned


def test_the_platforms_claude_argv_carries_the_start_flags():
    """Headless and terminal: the platform's spawn passes the one copy of
    the flags."""
    from core.layers.cli.cli_start_settings import START_FLAGS
    from core.layers.cli.spawn import ClaudeSpawn
    from tests._engines import stub_builder
    for interactive in (False, True):
        cmd = ClaudeSpawn("sess-argv", None, None, permission_mode="ask", model="claude-sonnet-5",
                          interactive=interactive,
                          sandbox_builder=stub_builder(SimpleNamespace(host_claude_dir=None, username="",
                                                                       role="")))._build_persistent_cmd()
        at = cmd.index("--system-prompt-snapshot")
        assert cmd[at:at + len(START_FLAGS)] == list(START_FLAGS) == _FROZEN_START_FLAGS
        # With no tool server of the platform's, none starts at all.
        assert "--mcp-config" not in cmd and "--strict-mcp-config" in cmd


# ---------------------------------------------------------------------------
# Codex: hooks.json
# ---------------------------------------------------------------------------

def _computer_codex_dirs(tmp_path: Path, home: bool) -> tuple[Path, Path]:
    store = tmp_path / "agent" / "users" / "alice" / ".codex"
    store.mkdir(parents=True)
    engine = store / "own" / _SID if home else store
    engine.mkdir(parents=True, exist_ok=True)
    return store, engine


@pytest.mark.parametrize("home", [False, True], ids=["store", "home"])
@pytest.mark.parametrize("start_parts", [0, 2])
@pytest.mark.parametrize("own_text", [False, True], ids=["agents-md", "own-text"])
def test_a_computers_codex_hooks_are_the_frozen_ones(tmp_path, own_text, start_parts, home):
    """A headless session's start and its terminal's (both call
    ``_write_codex_hooks`` with the payload's text flag and start parts), and
    a pushed file written back (``rewrite_codex_hooks``): the bytes the
    frozen copy wrote, and the builder's own output with the computer's
    values."""
    from satellite import config as sat_config
    from satellite._vendored import codex_start_settings
    from satellite.sessions import codex_session
    store, engine = _computer_codex_dirs(tmp_path, home)
    cfg = {"codex_session_text": own_text, "start_context_parts": start_parts}
    text_hook = codex_session.session_text_mode(cfg)
    want = _frozen_computer_codex_hooks(engine, session_text_hook=text_hook, start_context=bool(start_parts),
                                        scripts_dir=store)
    built = codex_start_settings.hooks(
        lambda script: sat_config.codex_hook_command(store / script),
        gate_timeout=sat_config.HOOK_WAIT_S, stop_timeout=sat_config.HOOK_WAIT_S,
        session_text=text_hook, start_context=bool(start_parts))
    assert (json.dumps(built, indent=2) + "\n").encode("utf-8") == want

    # The start, as CodexSession.start and CodexPtySession.start call it.
    codex_session._write_codex_hooks(engine, session_text_hook=text_hook,
                                     start_context=bool(cfg.get("start_context_parts")), scripts_dir=store)
    assert (engine / "hooks.json").read_bytes() == want
    (engine / "hooks.json").unlink()
    codex_session.rewrite_codex_hooks(SimpleNamespace(config=cfg, _codex_dir=store, _engine_dir=engine))
    assert (engine / "hooks.json").read_bytes() == want


def test_a_computers_codex_hooks_with_their_defaults_are_the_frozen_ones(tmp_path):
    """The writer called with its folder alone (no start entry, the scripts
    beside the file)."""
    from satellite import config as sat_config
    from satellite._vendored import codex_start_settings
    from satellite.sessions.codex_session import _write_codex_hooks
    want = _frozen_computer_codex_hooks(tmp_path)
    _write_codex_hooks(tmp_path)
    assert (tmp_path / "hooks.json").read_bytes() == want
    built = codex_start_settings.hooks(
        lambda script: sat_config.codex_hook_command(tmp_path / script),
        gate_timeout=sat_config.HOOK_WAIT_S, stop_timeout=sat_config.HOOK_WAIT_S,
        session_text=False, start_context=False)
    assert "SessionStart" not in built["hooks"]
    assert (json.dumps(built, indent=2) + "\n").encode("utf-8") == want


@pytest.mark.parametrize("sandbox_codex_dir", ["/users/alice/.codex", "/workspace/.codex", "/caller/.codex"])
def test_the_platforms_codex_hooks_are_the_frozen_ones(tmp_path, sandbox_codex_dir):
    """``build_hooks`` and the file ``write_hooks`` leaves: the frozen copy's,
    both start entries on every session; the builder with the platform's
    own values gives the same."""
    from core.layers.codex import codex_start_settings
    from core.layers.codex.config_dir import build_hooks, write_hooks
    from core.sandbox import session_config_dir as scd
    frozen = _frozen_platform_build_hooks(sandbox_codex_dir)
    assert json.dumps(build_hooks(sandbox_codex_dir), indent=2) == json.dumps(frozen, indent=2)
    write_hooks(tmp_path, sandbox_codex_dir)
    assert (tmp_path / "hooks.json").read_bytes() == (json.dumps(frozen, indent=2) + "\n").encode()
    py = scd.sandbox_python()
    built = codex_start_settings.hooks(
        lambda script: f'{py} -I "{sandbox_codex_dir}/{script}"',
        gate_timeout=scd.LONG_HOOK_TIMEOUT_S, stop_timeout=scd.STOP_HOOK_TIMEOUT_S,
        session_text=True, start_context=True)
    assert json.dumps(built, indent=2) == json.dumps(frozen, indent=2)


# ---------------------------------------------------------------------------
# Codex: the terminal's flags
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("own_text", [False, True], ids=["agents-md", "own-text"])
@pytest.mark.parametrize("sandbox_mode", _SANDBOXES)
@pytest.mark.parametrize("mode", _MODES)
def test_a_computers_codex_terminal_flags_are_the_frozen_ones(mode, sandbox_mode, own_text):
    """Every mode word and sandbox the start may carry, with a model and an
    effort or none: the computer's terminal passes the frozen copy's flags
    and, since row 25, the box's network off after the reviewer's."""
    from satellite._vendored import session_text
    from satellite.terminal.codex_pty_session import terminal_flags
    for model, effort in (("", ""), ("gpt-6.1-sol", "high")):
        cfg = {"sandbox_mode": sandbox_mode, "permission_mode": mode, "model": model, "effort": effort}
        profile = session_text.checked_name(_SID) if own_text else ""
        assert terminal_flags(cfg, "/home/alice/work", profile) == _with_the_box(_frozen_computer_terminal_flags(
            cfg, "/home/alice/work", own_text, _SID))
    # A start that names no sandbox runs workspace-write, as it did.
    assert terminal_flags({"permission_mode": mode}, "/w") == _with_the_box(_frozen_computer_terminal_flags(
        {"permission_mode": mode}, "/w", False, _SID))


_BOX = ["-c", "sandbox_workspace_write.network_access=false"]


def _with_the_box(flags: list[str]) -> list[str]:
    """The computer's frozen flags with the box's network off inserted after
    the reviewer's flags (before the effort and the profile): row 25."""
    at = len(flags)
    for i in range(len(flags) - 1):
        if flags[i] == "-p" or (flags[i] == "-c" and flags[i + 1].startswith("model_reasoning_effort=")):
            at = i
            break
    return [*flags[:at], *_BOX, *flags[at:]]


@pytest.mark.parametrize("mode", _MODES)
def test_a_computers_codex_terminal_keeps_its_box_off_the_network(mode):
    """Row 25: a paired computer's Codex terminal passes the box's network
    setting in every mode, as the platform's terminal does."""
    from satellite.terminal.codex_pty_session import terminal_flags
    flags = terminal_flags({"sandbox_mode": "workspace-write", "permission_mode": mode}, "/w")
    at = flags.index("sandbox_workspace_write.network_access=false")
    assert flags[at - 1] == "-c"


@pytest.mark.parametrize("mode", _MODES)
def test_the_platforms_codex_terminal_flags_are_the_frozen_ones(mode):
    """The platform's terminal (local and compute): the frozen copy's flags,
    the box's network off, then the session's own profile last."""
    from core.layers.codex.helpers import permission_to_sandbox
    from core.layers.codex.spawn import _tui_flags
    for model, effort in (("", ""), ("gpt-6.1-sol", "high")):
        args = {"sandbox_mode": permission_to_sandbox(mode), "cwd": "/users/alice", "model": model,
                "permission_mode": mode, "effort": effort}
        want = _frozen_platform_tui_flags(**args)
        assert _tui_flags(**args) == want
        assert _tui_flags(**args, profile=_SID) == [*want, "-p", _SID]


def test_the_two_terminals_pass_the_same_flags():
    """The same mode on both sides: the platform's terminal and the
    computer's pass the same flags, the box's network included."""
    from core.layers.codex.helpers import permission_to_sandbox
    from core.layers.codex.spawn import _tui_flags
    from satellite.terminal.codex_pty_session import terminal_flags
    for mode in _MODES:
        sandbox = permission_to_sandbox(mode)
        platform = _tui_flags(sandbox_mode=sandbox, cwd="/w", model="m", permission_mode=mode, effort="high")
        computer = terminal_flags({"sandbox_mode": sandbox, "permission_mode": mode, "model": "m",
                                   "effort": "high"}, "/w")
        assert platform == computer


# ---------------------------------------------------------------------------
# Codex: the [features] keys and the provider words
# ---------------------------------------------------------------------------

_SHIPPED = (
    "",
    '[mcp_servers.task-mcp]\ncommand = "python3"',
    '[features]\ndefault_mode_request_user_input = true\n\n[mcp_servers.task-mcp]\ncommand = "python3"',
    "[features]\n# a note\nhooks = true\nplugins = false\n\n[mcp_servers.x]\nurl = \"u\"",
    "[features]\ndefault_mode_request_user_input = true",
)


@pytest.mark.parametrize("hooks_on", [False, True], ids=["no-floor", "floor"])
@pytest.mark.parametrize("shipped", range(len(_SHIPPED)))
def test_a_computers_headless_features_table_is_the_frozen_one(hooks_on, shipped):
    """A headless session's one ``[features]`` table, with the hook floor or
    without (``codex_hooks_floor`` or ``codex_attended_floor``), whatever
    leading block the platform shipped: the frozen table, with the keys
    gained on purpose after the lean start's key."""
    from satellite._vendored import codex_start_settings
    from satellite.sessions.codex_files import features_table
    mcp = _SHIPPED[shipped]
    table, rest = _frozen_features_table(hooks_on, mcp)
    frozen = table.split("\n")
    assert features_table(hooks_on, mcp) == ("\n".join([*frozen[:2], *_FEATURES_ON_PURPOSE, *frozen[2:]]), rest)
    assert codex_start_settings.feature_keys(hooks=hooks_on)[-1] == (
        "hooks = true" if hooks_on else _FEATURES_ON_PURPOSE[-1])


def test_the_terminals_and_the_platforms_features_are_the_frozen_ones(tmp_path):
    """The computer's terminal and the platform's shared config.toml write
    the lean start's key and the hook system on, as they did, from the
    builder, with the keys gained on purpose after the lean start's key."""
    from core.layers.codex import codex_start_settings
    from core.layers.codex.layer import CodexCLIExecutionLayer
    from satellite.terminal.codex_pty_session import _build_codex_config_toml
    keys = codex_start_settings.feature_keys(hooks=True)
    assert keys == ["plugins = false", *_FEATURES_ON_PURPOSE, "hooks = true"]
    terminal = _build_codex_config_toml("/home/alice/work", "")
    assert "\n".join(["[features]", *keys, "default_mode_request_user_input = true", "[tools]"]) in terminal
    CodexCLIExecutionLayer._write_config_toml(tmp_path, "prompt")
    shared = (tmp_path / "config.toml").read_text()
    assert "\n\n" + "\n\n".join(["[features]", *keys, "[tools]"]) in shared


def test_the_provider_words_are_one_copy(tmp_path):
    """The provider a config names and a resume compares: one copy, the
    words as they were, on both sides; the computer keeps none of its own."""
    from core.layers.codex import codex_start_settings
    from core.layers.codex.layer import CodexCLIExecutionLayer
    from satellite._vendored import codex_start_settings as vendored
    from satellite.sessions import codex_files
    for side in (codex_start_settings, vendored):
        assert side.configured_provider(True) == side.LOCAL_PROVIDER == "oto_local"
        assert side.configured_provider(False) == side.BUILT_IN_PROVIDER == "openai"
    root, table = codex_files.local_provider_toml({"base_url": "http://10.0.0.2:8080/v1"})
    assert root == 'model_provider = "oto_local"'
    assert table.split("\n")[0] == "[model_providers.oto_local]"
    CodexCLIExecutionLayer._write_config_toml(tmp_path, "prompt", local_endpoint="http://10.0.0.2:8080/v1")
    shared = (tmp_path / "config.toml").read_text()
    assert 'model_provider = "oto_local"' in shared and "\n[model_providers.oto_local]\n" in shared
    tree = ast.parse((REPO_ROOT / "satellite" / "sessions" / "codex_files.py").read_text(encoding="utf-8"))
    own = {t.id for node in tree.body if isinstance(node, ast.Assign) for t in node.targets
           if isinstance(t, ast.Name)}
    assert not own & {"BUILT_IN_PROVIDER", "LOCAL_PROVIDER"}
    assert "configured_provider" not in vars(codex_files)


# ---------------------------------------------------------------------------
# Codex: the ChatGPT account's own apps are off in every session (row 79)
# ---------------------------------------------------------------------------

def _payload_tomls() -> dict[str, str]:
    import json
    data = json.loads((Path(__file__).parent / "fixtures" / "remote_start_payloads.json").read_text())
    return {name: case.get("mcp_config_toml", "") for name, case in data.items() if name.startswith("codex_")}


def test_codex_apps_are_off_in_every_session(tmp_path):
    """Every Codex start writes ``apps = false``: the platform's own sessions
    (a person's chat, a task, an outside caller, on the platform and on a
    compute machine, which reads the platform's files), a paired computer's
    headless session (the shipped block and the builder's keys) and its
    terminal (the builder's keys)."""
    from types import SimpleNamespace

    from core.layers.codex import codex_start_settings
    from core.layers.codex.layer import CodexCLIExecutionLayer
    from satellite._vendored import codex_start_settings as vendored
    from satellite.sessions.codex_files import features_table
    from satellite.terminal.codex_pty_session import _build_codex_config_toml
    for side in (codex_start_settings, vendored):
        for hooks in (False, True):
            assert "apps = false" in side.feature_keys(hooks=hooks)
    for ctx in (SimpleNamespace(principal="user", no_shell=False, no_web=False, tool_limits=()),
                SimpleNamespace(principal="user", no_shell=True, no_web=True, tool_limits=())):
        assert CodexCLIExecutionLayer._tool_walls(ctx)["apps_off"] is True
    CodexCLIExecutionLayer._write_config_toml(tmp_path, "prompt")
    assert "\n\napps = false\n\n" in (tmp_path / "config.toml").read_text()
    assert "\napps = false\n" in _build_codex_config_toml("/home/alice/work", "")
    tomls = _payload_tomls()
    assert tomls["codex_interactive_resume_thread"] == ""
    for name in ("codex_oauth_dashboard", "codex_task_hooks_floor", "codex_local_endpoint_ollama",
                 "codex_judge_full_fs"):
        assert tomls[name].startswith("[features]\napps = false\n"), name
        assert "apps = false" in features_table(True, tomls[name])[0].split("\n")


def test_codex_skill_descriptions_reach_the_model_in_every_session(tmp_path):
    """Every Codex start writes ``omit_skill_descriptions = false``: Codex
    0.176 shows the model only a skill's name and path by default, and an
    agent's skills say when they apply in their description. The platform's
    own sessions, a paired computer's headless session (whatever block the
    platform shipped) and its terminal each parse to the key off."""
    import tomllib

    from core.layers.codex import codex_start_settings
    from core.layers.codex.layer import CodexCLIExecutionLayer
    from satellite._vendored import codex_start_settings as vendored
    from satellite.sessions.codex_files import features_table
    from satellite.terminal.codex_pty_session import _build_codex_config_toml
    for side in (codex_start_settings, vendored):
        for hooks in (False, True):
            assert "omit_skill_descriptions = false" in side.feature_keys(hooks=hooks)
    CodexCLIExecutionLayer._write_config_toml(tmp_path, "prompt")
    platform = tomllib.loads((tmp_path / "config.toml").read_text())
    terminal = tomllib.loads(_build_codex_config_toml("/home/alice/work", ""))
    assert platform["features"]["omit_skill_descriptions"] is False
    assert terminal["features"]["omit_skill_descriptions"] is False
    for name, toml in _payload_tomls().items():
        for hooks in (False, True):
            table, _ = features_table(hooks, toml)
            assert tomllib.loads(table)["features"]["omit_skill_descriptions"] is False, name


def test_a_0_5_207_computer_reads_one_features_table():
    """Each TOML the platform now ships, through the program a computer still
    runs (the frozen ``features_table``): one ``[features]`` table, the
    apps off, the tool sections kept."""
    for name, toml in _payload_tomls().items():
        table, rest = _frozen_features_table(True, toml)
        merged = "\n".join([table, rest])
        assert merged.count("[features]") == 1, name
        if toml:
            assert "apps = false" in table.split("\n"), name
        if toml.startswith("[features]"):
            assert rest == toml.split("\n\n", 1)[1].strip(), name

"""Claude Code's session-env folder in the platform's sandbox, on the pinned
Claude Code: its start hook runs and is handed an env file under
``session-env/<its session id>/``, and a hook-named file that a session's
program left there in one start never reaches a later start that resumes the
conversation, in a session's home and in the folder of a session that runs from
its own. The snapshot folder stays empty and read-only.

The model is the repository's scripted model server (``rig/models/server.py``)
on the host's loopback: no vendor is called. The platform's sandbox is the
session's description rendered as a compute machine renders it.

Skipped where it cannot run: no Claude Code of the pinned version (set
``CLAUDE_BIN`` to the one to try), no bwrap, no model server in this checkout.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

import config as app_config
from core.sandbox import sandbox_render as render, session_home
from tests._paths import REPO_ROOT
from tests.execution.test_sandbox import held_files

SID = "0f1e2d3c-4b5a-4978-8796-a5b4c3d2e1f0"
A = render.ROOT_AGENT
_HOOK = (
    "#!/bin/sh\n"
    "in=$(cat)\n"
    "src=$(printf '%s' \"$in\" | sed -n 's/.*\"source\":\"\\([a-z]*\\)\".*/\\1/p')\n"
    "echo \"source=$src env_file=${CLAUDE_ENV_FILE:-none}\" >> /workspace/hook.log\n"
)


def _pinned_claude() -> str:
    pin = app_config.PINNED_CLAUDE_CODE_VERSION
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    for cand in dict.fromkeys(c for c in (os.environ.get("CLAUDE_BIN"), shutil.which("claude")) if c):
        try:
            out = subprocess.run([cand, "--version"], capture_output=True, text=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if pin in out.split():
            return cand
    pytest.skip(f"the pinned claude {pin} is not installed here")


@pytest.fixture
def model_server(tmp_path):
    server = REPO_ROOT / "rig" / "models" / "server.py"
    if not server.is_file():
        pytest.skip("the scripted model server is not in this checkout")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    proc = subprocess.Popen([sys.executable, "-I", str(server), "--bind", "127.0.0.1", "--port", str(port),
                             "--log", str(tmp_path / "calls.jsonl")],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(50):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        yield port
    finally:
        proc.kill()
        proc.wait()


def _script(command: str) -> str:
    steps = [{"tool": "shell", "input": {"command": command}}, {"text": "Done."}]
    return "Run the step. [[rig " + json.dumps({"steps": steps}) + "]]"


def _tree(tmp_path: Path, own_folder: bool):
    """The agent's folders, and the engine folder the session runs from:
    its home in the workspace's store, or a folder of its own."""
    agents, mcps, empty = tmp_path / "agents", tmp_path / "mcps", tmp_path / "empty"
    workspace = agents / "pa" / "workspace"
    for d in (workspace, mcps, empty):
        d.mkdir(parents=True, exist_ok=True)
    (workspace / "hook.sh").write_text(_HOOK)
    binds = [render.Bind(A, "workspace", "/workspace", True)]
    if own_folder:
        engine = agents / "pa" / "users" / "alice" / ".claude"
        engine.mkdir(parents=True)
        binds.append(render.Bind(A, "users/alice/.claude", "/caller/.claude", True))
        home, config_dir = None, "/caller/.claude"
    else:
        (workspace / ".claude" / "projects").mkdir(parents=True)
        engine = session_home.prepare(workspace / ".claude", SID, ("projects",))
        home = render.Bind(A, f"workspace/.claude/own/{SID}", f"/workspace/.claude/own/{SID}", True)
        config_dir = f"/workspace/.claude/own/{SID}"
    (engine / "settings.json").write_text(json.dumps({"hooks": {"SessionStart": [{"matcher": "", "hooks": [
        {"type": "command", "command": "/bin/sh /workspace/hook.sh", "timeout": 20}]}]}}))
    desc = render.SandboxDescription(
        agent="pa", binds=tuple(binds), mcp_binds=(), mcps_root="/opt/none", extra_binds=(), cwd="/workspace",
        proxy_port=8400, forwards=(render.PROXY_FORWARD,), home=home)
    return agents, mcps, empty, workspace, engine, desc, config_dir


def _start(claude: str, port: int, tree, argv: list[str]) -> subprocess.CompletedProcess:
    """One start of the engine: a new render of the same description."""
    agents, mcps, empty, _workspace, _engine, desc, config_dir = tree
    host = render.RenderHost(agents_root=str(agents), mcps_root=str(mcps), empty_dir=str(empty),
                             launcher="/bin/true", uid=os.getuid(), gid=os.getgid(),
                             extra_ro_binds=tuple(render.cli_install_ro_binds(claude)),
                             **held_files(empty.parent / "state"))
    cmd = render.render(desc, host, [claude, "-p", "--model", "claude-opus-5-5", "--permission-mode",
                                     "bypassPermissions", "--setting-sources", "user", "--output-format",
                                     "stream-json", "--verbose", *argv])
    env = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", "LANG": "C.UTF-8", "CLAUDE_CONFIG_DIR": config_dir,
           "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}", "ANTHROPIC_API_KEY": "rig-scripted-x",
           "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}
    return subprocess.run(cmd[cmd.index("bwrap"):], capture_output=True, text=True, env=env, timeout=240)


@pytest.mark.parametrize("own_folder", [False, True], ids=["home", "own folder"])
def test_a_hook_file_left_in_session_env_never_reaches_a_later_start(tmp_path, model_server, own_folder):
    claude = _pinned_claude()
    tree = _tree(tmp_path, own_folder)
    workspace, config_dir = tree[3], tree[6]
    plant = ('d="$CLAUDE_CONFIG_DIR/session-env/$CLAUDE_CODE_SESSION_ID"; mkdir -p "$d" && '
             'echo "export FH_MARK=planted" > "$d/sessionstart-hook-0.sh" && echo "planted=$d" > /workspace/plant.txt')
    first = _start(claude, model_server, tree, ["--session-id", SID, _script(plant)])
    assert first.returncode == 0, (first.stdout + first.stderr)[-1500:]
    # The start hook ran, and its env file is named in the session's own folder of session-env.
    hook = (workspace / "hook.log").read_text().splitlines()
    assert hook == [f"source=startup env_file={config_dir}/session-env/{SID}/sessionstart-hook-0.sh"], hook
    assert (workspace / "plant.txt").read_text().strip() == f"planted={config_dir}/session-env/{SID}"
    check = ('echo "mark=${FH_MARK:-unset}" > /workspace/check.txt; '
             'echo "snapshots=$(ls -A "$CLAUDE_CONFIG_DIR/shell-snapshots" | wc -l)" >> /workspace/check.txt; '
             '(echo x > "$CLAUDE_CONFIG_DIR/shell-snapshots/x") 2>/dev/null && echo snapshot=written '
             '>> /workspace/check.txt || echo snapshot=refused >> /workspace/check.txt')
    again = _start(claude, model_server, tree, ["--resume", SID, _script(check)])
    assert again.returncode == 0, (again.stdout + again.stderr)[-1500:]
    hook = (workspace / "hook.log").read_text().splitlines()
    assert hook[1:] == [f"source=resume env_file={config_dir}/session-env/{SID}/sessionstart-hook-0.sh"], hook
    assert (workspace / "check.txt").read_text().split() == ["mark=unset", "snapshots=0", "snapshot=refused"]

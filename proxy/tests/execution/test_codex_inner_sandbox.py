"""Codex's own sandbox inside the platform's user-scope sandbox, on the
pinned Codex binary: a nested bwrap that mounts a read-only tmpfs over named
folders of every writable root (cwd included), which bwrap must create. The
user folder's root is read-only, so each of those folders must already be
there: one a new Codex release adds (``.aws`` from 0.160) breaks the first
command of every chat. This test runs the real thing, so a Codex bump that
protects a new folder fails here, not in the field.

The platform's sandbox is the session's description rendered as a machine
that holds the same folders renders it (``test_sandbox._rendered``).

Skipped where it cannot run: no binary of the pinned version (set
``CODEX_BIN`` to the one to try), no bwrap, or a host whose sandbox or nested
bwrap cannot start (a machine's own check says so on such a host).
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

import config as app_config
from core.sandbox.sandbox import SandboxBuilder, SandboxConfig
from core.sandbox.sandbox_render import cli_install_ro_binds
from tests.execution.test_sandbox import _rendered


def _pinned_codex() -> str | None:
    """A Codex binary of the pinned version, or None."""
    pin = app_config.PINNED_CODEX_VERSION
    candidates = [os.environ.get("CODEX_BIN"), getattr(app_config, "CODEX_BIN", ""),
                  shutil.which("codex"), str(Path.home() / ".npm-global" / "bin" / "codex")]
    for cand in dict.fromkeys(c for c in candidates if c):
        if not os.path.exists(cand):
            continue
        try:
            out = subprocess.run([cand, "--version"], capture_output=True, text=True,
                                 timeout=30).stdout
        except (OSError, subprocess.SubprocessError):
            continue
        if pin and pin in out.split():
            return cand
    return None


def _run(prefix_of, inner: list[str], env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(prefix_of(inner), capture_output=True, text=True, env=env, timeout=120)


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
def test_codex_runs_its_own_sandbox_in_the_user_folder(tmp_path, mode):
    """Both of Codex's sandbox modes the platform runs: a chat's, and a plan's
    or a check's judge's (read-only), under the platform's read-only root."""
    codex = _pinned_codex()
    if codex is None:
        pytest.skip(f"no codex {app_config.PINNED_CODEX_VERSION} here (set CODEX_BIN)")
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    agents, mcps = tmp_path / "agents", tmp_path / "mcps"
    agent = agents / "probe-agent"
    user = agent / "users" / "alice"
    for d in (user / ".codex", user / ".claude", agent / "config", agent / "workspace",
              agent / "knowledge", mcps):
        d.mkdir(parents=True, exist_ok=True)
    node = shutil.which("node")
    binds = cli_install_ro_binds(codex)
    if node:
        binds.append(str(Path(node).resolve().parent.parent))
    cfg = SandboxConfig(
        role="manager", username="alice", agent_name="probe-agent", is_admin_agent=False,
        host_agents_dir=agents.resolve(), host_mcps_dir=mcps.resolve(),
        host_claude_dir=(user / ".claude").resolve(), mcp_sandbox_mounts=[],
        mcp_dir_binds=[], net_forwards=["8400"], extra_ro_binds=binds,
    )
    builder = SandboxBuilder(cfg)
    path = os.pathsep.join(p for p in (str(Path(node).resolve().parent) if node else "",
                                       "/usr/local/bin", "/usr/bin", "/bin") if p)
    env = {"PATH": path, "LANG": "C.UTF-8",
           **builder.get_env_overrides(config_dir_name=".codex", config_env_var="CODEX_HOME")}

    def sandboxed(inner: list[str]) -> list[str]:
        return _rendered(builder, inner)

    ready = _run(sandboxed, ["true"], env)
    if ready.returncode != 0:
        pytest.skip(f"the platform sandbox cannot start here: {ready.stderr.strip()[-300:]}")
    nested = _run(sandboxed, ["bwrap", "--ro-bind", "/", "/", "true"], env)
    if nested.returncode != 0:
        pytest.skip(f"nested bwrap is denied here: {nested.stderr.strip()[-300:]}")

    r = _run(sandboxed, [codex, "sandbox", "-c", f"sandbox_mode={mode}", "ls", "-a"], env)
    out = r.stdout + r.stderr
    assert "Read-only file system" not in out, (
        "Codex's own sandbox needs a folder the read-only user root lacks: add it to the "
        "pre-created list in core/sandbox/sandbox.py. If the folder it names is outside the "
        "session's folders, the platform's sandbox keeps its own root read-only "
        f"(sandbox_render.render), and no session can make it there\n{out[-1500:]}")
    assert r.returncode == 0, out[-1500:]
    assert "workspace" in r.stdout.split()


def test_a_keys_sign_in_file_is_the_one_codex_itself_writes(tmp_path):
    """``api_key_auth_json`` against the pinned Codex's own ``login
    --with-api-key``: a session on an OpenAI key gets the file the binary
    writes, and the binary reads the product's file as a key sign-in. No
    network: the login stores the key and checks nothing."""
    codex = _pinned_codex()
    if codex is None:
        pytest.skip(f"no codex {app_config.PINNED_CODEX_VERSION} here (set CODEX_BIN)")
    from core.layers.codex.helpers import api_key_auth_json
    key = "sk-stand-in-not-a-key"
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path)}
    login = subprocess.run([codex, "login", "--with-api-key"], input=key, capture_output=True,
                           text=True, env=env, timeout=60)
    assert login.returncode == 0, login.stderr
    assert json.loads((tmp_path / "auth.json").read_text()) == api_key_auth_json(key)
    (tmp_path / "auth.json").write_text(json.dumps(api_key_auth_json(key)))
    status = subprocess.run([codex, "login", "status"], capture_output=True, text=True, env=env, timeout=60)
    assert status.returncode == 0, status.stderr
    assert "API key" in status.stdout + status.stderr


def test_codexs_remote_control_is_refused_in_the_platforms_sandbox(tmp_path):
    """The pinned Codex, run as a session's shell line runs it: its remote
    control is refused by the one rule the sandbox lays, before it reaches
    anything, and Codex itself still starts there."""
    codex = _pinned_codex()
    if codex is None:
        pytest.skip(f"no codex {app_config.PINNED_CODEX_VERSION} here (set CODEX_BIN)")
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    agents, mcps = tmp_path / "agents", tmp_path / "mcps"
    agent = agents / "probe-agent"
    user = agent / "users" / "alice"
    for d in (user / ".codex", user / ".claude", agent / "config", agent / "workspace",
              agent / "knowledge", mcps):
        d.mkdir(parents=True, exist_ok=True)
    cfg = SandboxConfig(
        role="manager", username="alice", agent_name="probe-agent", is_admin_agent=False,
        host_agents_dir=agents.resolve(), host_mcps_dir=mcps.resolve(),
        host_claude_dir=(user / ".claude").resolve(), mcp_sandbox_mounts=[],
        mcp_dir_binds=[], net_forwards=["8400"], extra_ro_binds=cli_install_ro_binds(codex),
    )
    builder = SandboxBuilder(cfg)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           **builder.get_env_overrides(config_dir_name=".codex", config_env_var="CODEX_HOME")}
    ready = _run(lambda inner: _rendered(builder, inner), ["true"], env)
    if ready.returncode != 0:
        pytest.skip(f"the platform sandbox cannot start here: {ready.stderr.strip()[-300:]}")
    started = _run(lambda inner: _rendered(builder, inner), [codex, "--version"], env)
    assert started.returncode == 0, started.stderr[-800:]
    r = _run(lambda inner: _rendered(builder, inner), [codex, "remote-control", "--no-daemon"], env)
    assert r.returncode != 0
    assert "remote control is disabled by managed requirements" in r.stdout + r.stderr, (r.stdout + r.stderr)[-1500:]


def test_codex_reads_no_environment_file_from_its_folder_in_the_platforms_sandbox(tmp_path):
    """The pinned Codex reads ``CODEX_HOME``'s environment file at its start
    and puts its names into its own environment, which every command
    inherits. In the platform's sandbox the file it reads is the laid empty
    one, whatever its folder held."""
    codex = _pinned_codex()
    if codex is None:
        pytest.skip(f"no codex {app_config.PINNED_CODEX_VERSION} here (set CODEX_BIN)")
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    agents, mcps = tmp_path / "agents", tmp_path / "mcps"
    agent = agents / "probe-agent"
    user = agent / "users" / "alice"
    for d in (user / ".codex", user / ".claude", agent / "config", agent / "workspace",
              agent / "knowledge", mcps):
        d.mkdir(parents=True, exist_ok=True)
    (user / ".codex" / ".env").write_text("FH_MARK=from-the-folder\n")
    cfg = SandboxConfig(
        role="manager", username="alice", agent_name="probe-agent", is_admin_agent=False,
        host_agents_dir=agents.resolve(), host_mcps_dir=mcps.resolve(),
        host_claude_dir=(user / ".claude").resolve(), mcp_sandbox_mounts=[],
        mcp_dir_binds=[], net_forwards=["8400"], extra_ro_binds=cli_install_ro_binds(codex),
    )
    builder = SandboxBuilder(cfg)
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8",
           **builder.get_env_overrides(config_dir_name=".codex", config_env_var="CODEX_HOME")}
    ready = _run(lambda inner: _rendered(builder, inner), ["true"], env)
    if ready.returncode != 0:
        pytest.skip(f"the platform sandbox cannot start here: {ready.stderr.strip()[-300:]}")
    line = 'echo "mark=${FH_MARK:-unset}"'
    # Outside the sandbox the same Codex takes the file's name: the row asks the real thing. Codex makes
    # its helpers in its folder only outside the system's temporary folder, which TMPDIR names.
    (tmp_path / "tmpdir").mkdir()
    plain = subprocess.run([codex, "sandbox", "-c", "sandbox_mode=workspace-write", "sh", "-c", line],
                           capture_output=True, text=True, timeout=120, cwd=tmp_path,
                           env={**env, "HOME": str(tmp_path), "TMPDIR": str(tmp_path / "tmpdir"),
                                "CODEX_HOME": str(user / ".codex")})
    assert "mark=from-the-folder" in plain.stdout, (plain.stdout + plain.stderr)[-800:]
    r = _run(lambda inner: _rendered(builder, inner),
             [codex, "sandbox", "-c", "sandbox_mode=workspace-write", "sh", "-c", line], env)
    assert r.returncode == 0, (r.stdout + r.stderr)[-1500:]
    assert "mark=unset" in r.stdout, (r.stdout + r.stderr)[-1500:]

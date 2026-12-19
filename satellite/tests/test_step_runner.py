"""App steps on the satellite (0.5.122).

Load-bearing: the frame is validated before anything is written (the
delivery id, the slug, the hash, the working folder inside the agent's
tree, the bounds); the script and the payload land in the private steps
directory, never the synced workspace, and go with the run; the
interpreter the script names runs in the synced folder with the shipped
environment plus the four paths only this machine knows; the output
streams as ``step_output`` frames and the ack carries the exit code, the
first 32 KB and the timeout; a timed-out script is killed; the link
dropping kills every running step; the capability is advertised.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sys
import uuid

import pytest

from satellite.config import SatelliteConfig
from satellite.sessions import step_runner
from satellite.sessions.session_manager import SessionManager

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="posix shell scripts")


class _WS:
    def __init__(self):
        self.sent: list[dict] = []
        self.bulk: list[dict] = []

    async def enqueue_send(self, msg):
        self.sent.append(msg)

    async def enqueue_bulk(self, msg):
        self.bulk.append(msg)
        return True

    def ack(self) -> dict:
        acks = [m for m in self.sent if m.get("type") == "ack"]
        assert len(acks) == 1, self.sent
        return acks[0]

    def output(self) -> str:
        return "".join(m.get("text", "") for m in self.sent if m.get("type") == "step_output")

    def bulk_output(self) -> str:
        return "".join(m.get("text", "") for m in self.bulk if m.get("type") == "step_output")


@pytest.fixture
def sat(tmp_path, monkeypatch):
    monkeypatch.setattr(step_runner, "otodock_dir", lambda: tmp_path / ".oto-dock")
    agents = tmp_path / "agents"
    (agents / "dev-agent" / "workspace" / "notes").mkdir(parents=True)
    (agents / "dev-agent" / "knowledge").mkdir(parents=True)
    (agents / "dev-agent" / "users" / "alice" / "workspace").mkdir(parents=True)
    cfg = SatelliteConfig(machine_id="m", machine_secret="s", platform_url="ws://x",
                          agents_dir=agents, mcps_dir=tmp_path / "mcps")
    return cfg, agents


def _frame(script: str, **over) -> dict:
    data = script.encode()
    msg = {
        "type": "step_run", "command_id": "step-abc", "delivery_id": str(uuid.uuid4()),
        "app_id": str(uuid.uuid4()), "agent_slug": "dev-agent", "run": "scripts/sync.sh",
        "script": script, "sha256": hashlib.sha256(data).hexdigest(),
        "workspace_relative": "workspace", "knowledge_relative": "knowledge",
        "env": {"OTODOCK_STEP_TOKEN": "fake-step-claim", "OTODOCK_APP_SLUG": "flow"},
        "payload_json": json.dumps({"n": 1}), "timeout": 30,
    }
    msg.update(over)
    return msg


SCRIPT = """#!/bin/sh
echo hello from the machine
echo payload: $(cat "$OTODOCK_STEP_PAYLOAD")
echo cwd: $(pwd)
echo ws: $OTODOCK_WORKSPACE_DIR
echo kn: $OTODOCK_KNOWLEDGE_DIR
echo proxy: $OTODOCK_PROXY_URL
echo token: $OTODOCK_STEP_TOKEN
echo written > "$OTODOCK_WORKSPACE_DIR/notes/step.txt"
echo script-dir: $(dirname "$OTODOCK_STEP_SCRIPT")
exit 3
"""


@pytest.mark.asyncio
async def test_a_step_runs_in_the_synced_folder_from_the_private_directory(sat):
    cfg, agents = sat
    sm = SessionManager(cfg)
    sm.local_tunnel_port = 4321
    ws = _WS()
    await sm.step_run(_frame(SCRIPT), ws)
    ack = ws.ack()
    assert ack["status"] == "ok" and ack["exit_code"] == 3 and ack["timed_out"] is False
    out = ack["output"]
    assert "hello from the machine" in out and 'payload: {"n": 1}' in out
    ws_dir = str((agents / "dev-agent" / "workspace").resolve())
    assert f"cwd: {ws_dir}" in out and f"ws: {ws_dir}" in out
    assert f"kn: {(agents / 'dev-agent' / 'knowledge').resolve()}" in out
    assert "proxy: http://127.0.0.1:4321" in out and "token: fake-step-claim" in out
    assert (agents / "dev-agent" / "workspace" / "notes" / "step.txt").read_text().strip() == "written"
    # The script ran from the private directory, outside the agents tree,
    # and the directory is gone with the run.
    assert "script-dir: " + str(step_runner.steps_root()) in out
    assert not step_runner.steps_root().exists() or not any(step_runner.steps_root().iterdir())
    # What the script printed also streamed as frames.
    assert "hello from the machine" in ws.output()
    assert sm._steps == {}


@pytest.mark.asyncio
async def test_a_personal_apps_step_runs_in_the_owners_workspace_without_knowledge(sat):
    cfg, agents = sat
    sm = SessionManager(cfg)
    ws = _WS()
    await sm.step_run(_frame("#!/bin/sh\necho cwd: $(pwd)\necho kn: [$OTODOCK_KNOWLEDGE_DIR]\n",
                             workspace_relative="users/alice/workspace", knowledge_relative=""), ws)
    ack = ws.ack()
    assert ack["exit_code"] == 0
    assert f"cwd: {(agents / 'dev-agent' / 'users' / 'alice' / 'workspace').resolve()}" in ack["output"]
    assert "kn: []" in ack["output"]


@pytest.mark.asyncio
async def test_a_checks_fields_point_the_payload_and_the_working_folder(sat, tmp_path):
    """0.5.123: ``payload_env`` names more env variables
    that point at the payload file; ``cwd_absolute`` runs the script in a
    session's folder outside the synced tree, through the same guard the
    PTY spawn uses."""
    cfg, agents = sat
    sm = SessionManager(cfg)
    ws = _WS()
    await sm.step_run(_frame("#!/bin/sh\necho in: $(cat \"$OTODOCK_CHECK_INPUT\")\necho cwd: $(pwd)\n",
                             payload_env=["OTODOCK_CHECK_INPUT"]), ws)
    ack = ws.ack()
    assert ack["exit_code"] == 0 and 'in: {"n": 1}' in ack["output"]
    repo = tmp_path / "repo"
    repo.mkdir()
    ws = _WS()
    await sm.step_run(_frame("#!/bin/sh\necho cwd: $(pwd)\n", cwd_absolute=str(repo)), ws)
    ack = ws.ack()
    assert ack["exit_code"] == 0 and f"cwd: {repo.resolve()}" in ack["output"]
    for fragment, over in [("env names", {"payload_env": ["bad name"]}),
                           ("env names", {"payload_env": ["A"] * 5}),
                           ("refused", {"cwd_absolute": str(tmp_path / "missing")}),
                           ("absolute", {"cwd_absolute": "relative/path"})]:
        ws = _WS()
        await sm.step_run(_frame("#!/bin/sh\necho x\n", **over), ws)
        ack = ws.ack()
        assert ack["status"] == "error" and fragment in ack["error"], ack


@pytest.mark.asyncio
async def test_the_frame_is_refused_before_anything_is_written(sat):
    cfg, agents = sat
    sm = SessionManager(cfg)

    async def refused(fragment, **over):
        ws = _WS()
        script = over.pop("script", "#!/bin/sh\necho x\n")
        await sm.step_run(_frame(script, **over), ws)
        ack = ws.ack()
        assert ack["status"] == "error" and fragment in ack["error"], ack
        assert not step_runner.steps_root().exists() or not any(step_runner.steps_root().iterdir())

    await refused("not a uuid", delivery_id="../x")
    await refused("slug", agent_slug="../etc")
    await refused("hash", sha256="0" * 64)
    await refused("workspace", workspace_relative="../../etc")
    await refused("workspace", workspace_relative="config")
    await refused("knowledge", knowledge_relative="users/bob")
    await refused("missing on this machine", workspace_relative="users/bob/workspace")
    await refused("timeout", timeout=0)
    await refused("timeout", timeout=99999)
    await refused("environment", env={"A": 1})
    await refused("no script", script="")
    big = "#!/bin/sh\n" + "#" * (257 * 1024)
    await refused("256 KB", script=big, sha256=hashlib.sha256(big.encode()).hexdigest())


@pytest.mark.asyncio
async def test_a_working_folder_ending_in_a_line_break_is_refused(sat):
    cfg, _agents = sat
    ws = _WS()
    await SessionManager(cfg).step_run(_frame("#!/bin/sh\necho x\n", workspace_relative="workspace\n"), ws)
    ack = ws.ack()
    assert ack["status"] == "error" and "the working folder is not a workspace" in ack["error"], ack
    assert not step_runner.steps_root().exists() or not any(step_runner.steps_root().iterdir())


@pytest.mark.asyncio
async def test_a_timeout_kills_the_script_and_a_dropped_link_kills_them_all(sat):
    cfg, agents = sat
    sm = SessionManager(cfg)
    ws = _WS()
    await sm.step_run(_frame("#!/bin/sh\necho start\nsleep 30\necho never\n", timeout=1), ws)
    ack = ws.ack()
    assert ack["status"] == "ok" and ack["timed_out"] is True and ack["exit_code"] is None
    assert "start" in ack["output"] and "never" not in ack["output"]
    # A running step killed when the link drops.
    ws2 = _WS()
    task = asyncio.create_task(sm.step_run(_frame("#!/bin/sh\nsleep 30\n", timeout=60), ws2))
    for _ in range(50):
        if sm._steps:
            break
        await asyncio.sleep(0.05)
    assert len(sm._steps) == 1
    assert sm.kill_steps("test") == 1
    await asyncio.wait_for(task, timeout=10)
    assert ws2.ack()["status"] == "ok" and ws2.ack()["exit_code"] not in (0, None)
    assert sm._steps == {}


@pytest.mark.asyncio
async def test_a_timeout_signals_the_whole_group_and_a_trap_still_runs(sat):
    """The timeout's SIGTERM reaches the shell and its child together (a
    child-first walk let the shell run its next line on a loaded machine);
    a script that traps it cleans up, as on the local run, and one that
    ignores it is killed after the grace."""
    cfg, agents = sat
    sm = SessionManager(cfg)
    ws = _WS()
    script = "#!/bin/sh\ntrap 'echo cleaned; exit 3' TERM\necho start\nsleep 30 &\nwait\necho never\n"
    await sm.step_run(_frame(script, timeout=1), ws)
    ack = ws.ack()
    assert ack["timed_out"] is True and "cleaned" in ack["output"] and "never" not in ack["output"]
    ws2 = _WS()
    started = asyncio.get_running_loop().time()
    await sm.step_run(_frame("#!/bin/sh\ntrap '' TERM\nwhile :; do sleep 1; done\n", timeout=1), ws2)
    assert ws2.ack()["timed_out"] is True and asyncio.get_running_loop().time() - started < 15
    assert sm._steps == {}


@pytest.mark.asyncio
async def test_a_dropped_link_ends_a_script_that_ignores_term(sat):
    """The link's SIGTERM is followed by SIGKILL after the grace, as at the
    timeout: a script cannot outlive the link by trapping TERM."""
    cfg, agents = sat
    sm = SessionManager(cfg)
    ws = _WS()
    task = asyncio.create_task(sm.step_run(
        _frame("#!/bin/sh\ntrap '' TERM\necho armed\nwhile :; do sleep 1; done\n", timeout=600), ws))
    for _ in range(100):
        if sm._steps and "armed" in ws.output():
            break
        await asyncio.sleep(0.05)
    assert sm.kill_steps("test") == 1
    await asyncio.wait_for(task, timeout=15)
    assert ws.ack()["exit_code"] not in (0, None) and sm._steps == {}


@pytest.mark.asyncio
async def test_the_scripts_exit_is_the_verdict_and_nothing_it_left_behind_survives(sat):
    """A child left holding the pipe neither stretches the run to its
    timeout nor outlives it: the verdict is the script's own exit."""
    import os
    cfg, agents = sat
    sm = SessionManager(cfg)
    ws = _WS()
    marker = agents / "dev-agent" / "workspace" / "child.pid"
    script = f"#!/bin/sh\nsleep 300 &\necho $! > {marker}\necho done\nexit 0\n"
    started = asyncio.get_running_loop().time()
    await sm.step_run(_frame(script, timeout=60), ws)
    ack = ws.ack()
    assert ack["status"] == "ok" and ack["exit_code"] == 0 and ack["timed_out"] is False, ack
    assert "done" in ack["output"] and asyncio.get_running_loop().time() - started < 20
    pid = int(marker.read_text())
    await asyncio.sleep(0.2)
    try:
        os.kill(pid, 0)
        alive = open(f"/proc/{pid}/stat").read().split()[2] != "Z" if os.path.exists(f"/proc/{pid}/stat") else True  # noqa: ASYNC230,ASYNC240  # a test reads a child's state from /proc
    except ProcessLookupError:
        alive = False
    assert not alive


@pytest.mark.asyncio
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the memory guard runs on Linux")
async def test_a_step_the_memory_guard_stops_says_so_in_its_output(sat):
    """The guard's stop of a running step: its verdict's output ends with the
    sentence, the exit is the kill (mutation: no sentence written)."""
    from satellite.sessions import memory_guard as mg
    cfg, _agents = sat
    sm = SessionManager(cfg)
    ws = _WS()
    task = asyncio.create_task(sm.step_run(_frame("#!/bin/sh\necho start\nsleep 30\necho never\n",
                                                  timeout=60), ws))
    for _ in range(100):
        if sm._steps and "start" in ws.output():
            break
        await asyncio.sleep(0.05)
    guard = mg.Guard(lambda: [u for u in sm.memory_units() if u.kind == "step"], compute=False)
    [step] = [w for w in await asyncio.to_thread(guard.walk) if w.unit.kind == "step"]
    await asyncio.to_thread(guard.stop, step, step.parts[0], guard.numbers(8192), 0.0, why="reserve", now=0.0)
    await asyncio.wait_for(task, timeout=10)
    ack = ws.ack()
    assert ack["exit_code"] == -9 and "never" not in ack["output"]
    assert ack["output"].rstrip().endswith(mg.SENTENCES["step"]), ack["output"]


@pytest.mark.asyncio
async def test_a_failure_before_the_script_runs_still_answers(sat, monkeypatch):
    """No verdict would leave the proxy waiting the whole timeout for it."""
    cfg, agents = sat
    sm = SessionManager(cfg)
    ws = _WS()

    def full(*a, **k):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(step_runner.Path, "write_bytes", full)
    await sm.step_run(_frame("#!/bin/sh\necho hi\n"), ws)
    ack = ws.ack()
    assert ack["status"] == "error" and "No space left" in ack["error"]
    assert sm._steps == {}


@pytest.mark.asyncio
async def test_the_same_delivery_never_runs_twice_at_once(sat):
    cfg, agents = sat
    sm = SessionManager(cfg)
    frame = _frame("#!/bin/sh\nsleep 2\n", timeout=30)
    ws1, ws2 = _WS(), _WS()
    t1 = asyncio.create_task(sm.step_run(frame, ws1))
    for _ in range(50):
        if sm._steps:
            break
        await asyncio.sleep(0.05)
    await sm.step_run(dict(frame), ws2)
    assert ws2.ack()["status"] == "error" and "already running" in ws2.ack()["error"]
    sm.kill_steps("test")
    await asyncio.wait_for(t1, timeout=10)


def test_the_argv_rule_and_the_capability(sat):
    cfg, _agents = sat
    assert step_runner.argv_for(b"#!/usr/bin/env bash\n", "/x.sh") == ["/usr/bin/env", "bash", "/x.sh"]
    assert step_runner.argv_for(b"echo\n", "/x.sh") == ["/bin/sh", "/x.sh"]
    caps = SessionManager(cfg).detect_capabilities()
    assert caps["steps"] is True


# The Windows table, the same on the proxy's twin (proxy/tests/apps/test_app_steps.py).
_WIN = {"bash": r"C:\Git\bin\bash.exe", "sh": r"C:\Git\bin\sh.exe",
        "env": r"C:\Git\usr\bin\env.exe", "python": r"C:\Py\python.exe"}
_WIN_PATH = r"C:\OtoDock\steps\d\check.sh"
_WIN_CASES = [
    (b"echo no shebang\n", [_WIN["sh"], "C:/OtoDock/steps/d/check.sh"]),
    (b"#!/bin/sh -e\n", [_WIN["sh"], "-e", "C:/OtoDock/steps/d/check.sh"]),
    (b"#!/usr/bin/env bash\n", [_WIN["bash"], "C:/OtoDock/steps/d/check.sh"]),
    (b"#!/usr/bin/env -S bash -eu\n", [_WIN["bash"], "-eu", "C:/OtoDock/steps/d/check.sh"]),
    (b"#!/usr/bin/python3 -u\n", [_WIN["python"], "-u", _WIN_PATH]),
    (b"#!/usr/bin/env python\n", [_WIN["python"], _WIN_PATH]),
    (b"#!/usr/bin/env LANG=C bash\n", [_WIN["env"], "LANG=C", _WIN["bash"], "C:/OtoDock/steps/d/check.sh"]),
    (b"#!/usr/bin/env -u FOO bash\n", [_WIN["env"], "-u", "FOO", _WIN["bash"], "C:/OtoDock/steps/d/check.sh"]),
    (b"#!/usr/bin/env node\n", [r"C:\Node\node.exe", _WIN_PATH]),
]


def _which(name):
    return {"node": r"C:\Node\node.exe", "npx": r"C:\Node\npx.cmd"}.get(name)


@pytest.mark.parametrize("script,argv", _WIN_CASES)
def test_the_argv_rule_on_windows(script, argv):
    """A Windows machine has no /bin/sh: a shell line and the default run
    under Git Bash, a Python line under the machine's Python."""
    assert step_runner.argv_for(script, _WIN_PATH, windows=_WIN, which=_which) == argv


@pytest.mark.parametrize("script,word", [
    (b"echo\n", "bash"), (b"#!/bin/bash\n", "bash"), (b"#!/usr/bin/env python3\n", "Python"),
    (b"#!/usr/bin/env npx tsx\n", "npx"), (b"#!/usr/bin/env ruby\n", "ruby"), (b"#!/usr/bin/env\n", "env"),
])
def test_an_interpreter_the_machine_lacks_is_named(script, word):
    """Without the baseline tools (no Git Bash, no Python) or with a word
    that resolves to nothing or to a .cmd: the interpreter is named, never
    the OS's error code."""
    with pytest.raises(step_runner.MissingInterpreter) as e:
        step_runner.argv_for(script, _WIN_PATH, windows=dict.fromkeys(_WIN, ""), which=_which)
    assert str(e.value) == word


def test_a_missing_interpreter_answers_its_sentence():
    assert step_runner.missing_sentence("bash") == (
        "Scripts need bash on this computer: install the baseline tools.")
    assert step_runner.missing_sentence("Python").startswith("Scripts need Python on this computer")
    assert step_runner.missing_sentence("ruby") == "Scripts need ruby on this computer."


@pytest.mark.asyncio
async def test_a_windows_machine_without_the_baseline_answers_the_sentence(sat, monkeypatch):
    """A script check on Windows ended "[WinError 2] The system cannot find
    the file specified": now the ack names what is missing."""
    from satellite import config as sat_config
    cfg, _agents = sat
    monkeypatch.setattr(step_runner.config, "HOST", sat_config._table()[sat_config.WINDOWS])
    monkeypatch.setattr(step_runner, "windows_interpreters",
                        lambda: dict.fromkeys(("bash", "sh", "env", "python"), ""))
    ws = _WS()
    await SessionManager(cfg).step_run(_frame("echo hi\n"), ws)
    ack = ws.ack()
    assert ack["status"] == "error"
    assert ack["error"] == "Scripts need bash on this computer: install the baseline tools."


# ── a compute machine: the platform's sandbox, nothing unsandboxed ─────────


def _compute_cfg(tmp_path) -> SatelliteConfig:
    (tmp_path / "agents").mkdir(exist_ok=True)
    (tmp_path / "mcps").mkdir(exist_ok=True)
    return SatelliteConfig(machine_id="c", machine_secret="s", platform_url="ws://127.0.0.1:8400/v1/satellite",
                           agents_dir=tmp_path / "agents", mcps_dir=tmp_path / "mcps", compute=True)


def _compute_frame(**over) -> dict:
    msg = {"type": "step_run", "command_id": "step-c", "delivery_id": str(uuid.uuid4()), "run": "sync.sh",
           "sandbox": {"agent": "a", "binds": [], "mcp_binds": [], "mcps_root": "/m", "extra_binds": [], "cwd": "/workspace",
                       "proxy_port": 8400, "forwards": ["proxy"]},
           "argv": ["/usr/bin/env", "bash", "/app/sync.sh"], "env": {"OTODOCK_STEP_TOKEN": "t"}, "timeout": 30}
    msg.update(over)
    return msg


@pytest.mark.asyncio
async def test_a_compute_machine_refuses_a_step_with_no_sandbox(tmp_path):
    ws = _WS()
    frame = _frame("#!/bin/sh\necho x\n")
    await step_runner.run_compute_step(frame, ws, _compute_cfg(tmp_path), 45000, {})
    assert ws.ack()["status"] == "error" and "sandbox" in ws.ack()["error"]


@pytest.mark.asyncio
async def test_a_compute_step_needs_the_local_link(tmp_path):
    ws = _WS()
    await step_runner.run_compute_step(_compute_frame(), ws, _compute_cfg(tmp_path), 0, {})
    assert ws.ack()["status"] == "error" and "local link" in ws.ack()["error"]


@pytest.mark.asyncio
async def test_a_compute_step_refuses_a_field_its_render_does_not_know(tmp_path):
    ws = _WS()
    frame = _compute_frame(sandbox={**_compute_frame()["sandbox"], "new_mask": True})
    await step_runner.run_compute_step(frame, ws, _compute_cfg(tmp_path), 45000, {})
    assert ws.ack()["status"] == "error" and "new_mask" in ws.ack()["error"]


@pytest.mark.asyncio
async def test_a_compute_step_runs_what_the_render_built_and_acks_its_verdict(tmp_path, monkeypatch):
    seen: dict = {}

    def render_command(desc, cfg, *, tunnel_port, argv, bin_path="", swap_binary=False):
        seen.update(tunnel_port=tunnel_port, argv=argv, swap=swap_binary, tmp=desc.tmp_size_mb)
        return ["/bin/sh", "-c", 'echo hello; echo token=$OTODOCK_STEP_TOKEN; exit 3']

    from satellite.sessions import sandbox_host
    monkeypatch.setattr(sandbox_host, "render_command", render_command)
    ws = _WS()
    running: dict = {}
    await step_runner.run_compute_step(_compute_frame(), ws, _compute_cfg(tmp_path), 45000, running)
    ack = ws.ack()
    assert ack["status"] == "ok" and ack["exit_code"] == 3
    # The bounded lane: every session of the install shares the control lane
    # here, and it drops the oldest frame of any kind when full.
    assert "hello" in ws.bulk_output() and ws.output() == ""
    assert "token=t" in ack["output"]
    assert seen == {"tunnel_port": 45000, "argv": ["/usr/bin/env", "bash", "/app/sync.sh"], "swap": False, "tmp": 0}
    assert running == {}


@pytest.mark.asyncio
async def test_a_compute_step_writes_nothing_of_its_own_on_the_machine(tmp_path, monkeypatch):
    """The scratch is the platform's, under the agent's folder."""
    from satellite.sessions import sandbox_host
    monkeypatch.setattr(sandbox_host, "render_command",
                        lambda desc, cfg, *, tunnel_port, argv, bin_path="", swap_binary=False: ["/bin/true"])
    monkeypatch.setattr(step_runner, "otodock_dir", lambda: tmp_path / ".oto-dock")
    ws = _WS()
    await step_runner.run_compute_step(_compute_frame(), ws, _compute_cfg(tmp_path), 45000, {})
    assert ws.ack()["status"] == "ok"
    assert not step_runner.steps_root().exists()


@pytest.mark.asyncio
async def test_a_paired_machine_refuses_a_step_with_a_sandbox(sat):
    cfg, _agents = sat
    sm = SessionManager(cfg)
    ws = _WS()
    await sm.step_run(_compute_frame(), ws)
    assert ws.ack()["status"] == "error" and "sandboxed" in ws.ack()["error"]


@pytest.mark.asyncio
@pytest.mark.skipif(not all(shutil.which(t) for t in ("pasta", "bwrap")), reason="needs pasta and bwrap")
async def test_a_real_compute_step_cannot_source_a_sibling_its_sandbox_does_not_bind(tmp_path, monkeypatch):
    """The platform stages the signed script alone and binds that folder at
    ``/app``: a file beside the script in the release is not there to source,
    so a redeploy that changes only that file changes nothing a step runs."""
    monkeypatch.setattr(step_runner, "otodock_dir", lambda: tmp_path / ".oto-dock")
    cfg = _compute_cfg(tmp_path)
    agent = cfg.agents_dir / "a"
    release = agent / "app-releases" / "shared" / "x" / "1" / "scripts"
    run_dir = agent / "app-releases" / "shared" / "x" / "steps" / "d1"
    release.mkdir(parents=True)
    (run_dir / "app" / "scripts").mkdir(parents=True)
    (agent / "workspace").mkdir()
    script = "#!/bin/sh\n. /app/scripts/lib.sh\necho after-source\n"
    (release / "sync.sh").write_text(script)
    (release / "lib.sh").write_text("echo SIBLING-RAN\n")
    (run_dir / "app" / "scripts" / "sync.sh").write_text(script)
    (run_dir / "payload.json").write_text("{}")
    steps = "app-releases/shared/x/steps/d1"
    sandbox = {**_compute_frame()["sandbox"], "mcps_root": str(cfg.mcps_dir),
               "binds": [{"root": "agents", "rel": "workspace", "sandbox": "/workspace", "rw": True}],
               "extra_binds": [{"root": "agents", "rel": f"{steps}/app", "sandbox": "/app", "rw": False},
                               {"root": "agents", "rel": steps, "sandbox": "/step", "rw": False}]}
    env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp"}

    async def run(argv: list[str]) -> dict:
        ws = _WS()
        await step_runner.run_compute_step(_compute_frame(sandbox=sandbox, argv=argv, env=env), ws, cfg, 45000, {})
        return ws.ack()

    # The staged script is what the sandbox holds at /app, and it is all of it.
    listed = await run(["/bin/sh", "-c", "cd /app && find . -type f"])
    assert listed["status"] == "ok" and listed["output"].split() == ["./scripts/sync.sh"], listed
    ack = await run(["/bin/sh", "/app/scripts/sync.sh"])
    assert ack["status"] == "ok" and ack["exit_code"] not in (0, None), ack
    assert "SIBLING-RAN" not in ack["output"] and "after-source" not in ack["output"]
    assert "lib.sh" in ack["output"]

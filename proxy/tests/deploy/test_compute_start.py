"""The compute machine's start (``proxy/compute_start.py``): the credential
waited for, an agents folder that is not the proxy's refused by its marker,
the tools built only on its own copy, the sandbox's preflight read and its
reason kept for the healthcheck, then the satellite in its place. On another
server the sign-in comes on the start's input alone and reaches the satellite
on a pipe.

No process is started: ``subprocess.run`` and ``os.execve`` are fakes that
record their argv and the environment they are handed, and a real one would
fail the test. The step that takes the start out of reach of ``/proc`` is a
fake too, so the test process stays as it is. One test runs the start's real
step in a process of its own."""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import compute_start as cs
from satellite.transport import compute_link


@pytest.fixture
def world(tmp_path, monkeypatch):
    state = tmp_path / "home" / ".oto-dock"
    monkeypatch.setattr(cs, "STATE", state)
    monkeypatch.setattr(cs, "STATUS", state / "compute-status")
    monkeypatch.setattr(cs, "CONF", state / "satellite.conf")
    monkeypatch.setattr(cs, "REFUSED", state / "compute-refused")
    monkeypatch.setattr(cs, "ROOT", tmp_path / "opt")
    link, agents, mcps = tmp_path / "link", tmp_path / "agents", tmp_path / "mcps"
    for folder in (link, agents, mcps):
        folder.mkdir()
    (agents / cs.MARKER).write_text("tok-1\n")
    (link / "credential").write_text(json.dumps({"machine_id": "compute-1", "machine_secret": "s3",
                                                 "marker": "tok-1"}))
    for name, value in (("OTODOCK_COMPUTE_LINK_DIR", link), ("OTODOCK_COMPUTE_PLATFORM_URL", "http://p:8400"),
                        ("OTODOCK_COMPUTE_AGENTS_DIR", agents), ("OTODOCK_COMPUTE_MCPS_DIR", mcps)):
        monkeypatch.setenv(name, str(value))
    monkeypatch.delenv("CLAUDE_BIN", raising=False)
    monkeypatch.delenv("CODEX_BIN", raising=False)
    ran: list[list[str]] = []
    handed: list[tuple[str, list[str], dict]] = []
    preflight = {"code": 0, "out": ""}

    def _run(argv, **kw):
        ran.append([str(a) for a in argv])
        handed.append(("run", [str(a) for a in argv], dict(kw.get("env") or os.environ)))
        if "-c" in argv and "preflight" in argv[argv.index("-c") + 1]:
            return SimpleNamespace(returncode=preflight["code"], stdout=preflight["out"], stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    class _Became(Exception):
        pass

    def _execve(path, argv, env):
        ran.append(["exec", *argv])
        handed.append(("exec", [str(path), *argv], dict(env)))
        raise _Became

    def _pause():
        raise SystemExit("paused")

    out_of_reach: list[str] = []
    monkeypatch.setattr(cs, "_compute_link", lambda: SimpleNamespace(
        not_dumpable=lambda: out_of_reach.append("out of reach") or True), raising=False)
    monkeypatch.setattr(cs.subprocess, "run", _run)
    monkeypatch.setattr(cs.os, "execve", _execve)
    monkeypatch.setattr(cs.os, "chdir", lambda _p: None)
    monkeypatch.setattr(cs.signal, "pause", _pause)
    monkeypatch.setattr(cs.shutil, "which", lambda b: f"/usr/local/bin/{b}")
    return SimpleNamespace(state=state, agents=agents, link=link, mcps=mcps, ran=ran, preflight=preflight,
                           became=_Became, out_of_reach=out_of_reach, handed=handed)


@pytest.fixture
def given(monkeypatch):
    """What the start's input holds: a pipe read to its end, as its host
    service's ``docker run -i ... < credential`` gives it."""
    opened: list[int] = []
    writers: list[threading.Thread] = []

    def _write(fd: int, data: bytes) -> None:
        with contextlib.suppress(OSError):
            os.write(fd, data)    # more than the pipe holds waits for the reader
        os.close(fd)

    def _give(data: bytes) -> None:
        read_end, write_end = os.pipe()
        writer = threading.Thread(target=_write, args=(write_end, data), daemon=True)
        writer.start()
        writers.append(writer)
        opened.append(read_end)
        monkeypatch.setattr(cs, "_INPUT_FD", read_end, raising=False)
    yield _give
    for fd in opened:
        with contextlib.suppress(OSError):
            os.close(fd)
    for writer in writers:
        writer.join(5)


def _secret_of(argv: list[str]) -> str:
    """What the satellite reads on the pipe its argv names."""
    fd = int(argv[argv.index("--secret-fd") + 1])
    assert os.get_inheritable(fd)
    data = b""
    while chunk := os.read(fd, 1024):
        data += chunk
    os.close(fd)
    return data.decode()


def _status(w) -> str:
    return (w.state / "compute-status").read_text().strip()


def test_a_good_start_writes_the_conf_and_becomes_the_satellite(world):
    with pytest.raises(world.became):
        cs.main()
    conf = (world.state / "satellite.conf").read_text()
    assert "machine_id = compute-1" in conf and "machine_secret = s3" in conf
    assert "platform_url = ws://p:8400/v1/satellite" in conf and "kind = compute" in conf
    assert f"agents_dir = {world.agents}" in conf
    assert "[cli]\nclaude_bin = /usr/local/bin/claude" in conf
    assert "[codex]\ncodex_bin = /usr/local/bin/codex" in conf
    assert oct(os.stat(world.state / "satellite.conf").st_mode & 0o777) == "0o600"
    assert _status(world) == "running"
    assert world.ran[-1][:4] == ["exec", str(cs.ROOT / "satellite" / "venv" / "bin" / "python"), "-m", "satellite"]
    # The tools' environments come with the image: this start builds nothing.
    assert not any("mcp_venv_bootstrap" in " ".join(a) for a in world.ran)


class _Stopped(Exception):
    pass


def test_an_agents_folder_that_is_not_the_proxys_is_refused_until_the_two_agree(world, monkeypatch):
    """A stale credential (a restore onto a new host: the compute service
    starts before the proxy writes its own) names another marker: the start
    says why and reads the credential again until the proxy's write agrees
    with the folder, then goes on."""
    (world.agents / cs.MARKER).write_text("another\n")
    naps: list[str] = []

    def _nap(_s):
        naps.append(_status(world))
        if len(naps) == 2:  # the proxy's boot writes the credential for this folder
            (world.link / "credential").write_text(json.dumps(
                {"machine_id": "compute-2", "machine_secret": "s4", "marker": "another"}))
    monkeypatch.setattr(cs.time, "sleep", _nap)
    with pytest.raises(world.became):
        cs.main()
    assert naps[0].startswith("refused: the agents folder is not the platform's")
    assert "machine_id = compute-2" in (world.state / "satellite.conf").read_text()
    assert _status(world) == "running"


def test_a_refused_start_waits_until_it_is_stopped(world, monkeypatch):
    (world.agents / cs.MARKER).unlink()
    naps: list[int] = []

    def _nap(_s):
        naps.append(1)
        if len(naps) == 3:
            raise _Stopped
    monkeypatch.setattr(cs.time, "sleep", _nap)
    with pytest.raises(_Stopped):
        cs.main()
    assert "otodock-compute too" in _status(world)
    assert not any(a and a[0] == "exec" for a in world.ran)


def test_a_host_that_cannot_run_the_sandbox_is_refused_with_its_reason(world):
    world.preflight.update(code=1, out="unprivileged user namespaces are not allowed")
    with pytest.raises(SystemExit):
        cs.main()
    assert _status(world) == ("refused: this machine cannot run the platform's sandbox: "
                              "unprivileged user namespaces are not allowed")
    assert not any(a and a[0] == "exec" for a in world.ran)


def test_a_note_of_the_preflight_is_said_and_refuses_nothing(world, capsys):
    """The preflight is handed the pasta this release names
    (``PASST_MIN_VERSION`` of VERSIONS.md). One that passes and prints a line
    (a pasta older than that) is said by the start, which goes on to become
    the satellite. One that passes and prints nothing adds no line."""
    cs.ROOT.mkdir()
    (cs.ROOT / "VERSIONS.md").write_text("PASST_VERSION=2026_10_02.cba3570\nPASST_MIN_VERSION=2023_12_30\n")
    note = ("pasta 0.0~git20230309.7c7625d-1 is older than 2023_12_30, the pasta the sandbox's launcher "
            "options are written against. Sessions still run.")
    world.preflight.update(code=0, out=note + "\n")
    with pytest.raises(world.became):
        cs.main()
    asked = next(a for a in world.ran if "-c" in a and "preflight" in a[a.index("-c") + 1])
    assert asked[-2:] == [str(world.state / "satellite.conf"), "2023_12_30"]
    assert capsys.readouterr().out.splitlines() == [f"compute: {note}", "compute: signing in"]
    assert _status(world) == "running" and world.ran[-1][0] == "exec"
    world.ran.clear()
    world.preflight.update(out="")
    with pytest.raises(world.became):
        cs.main()
    assert capsys.readouterr().out.splitlines() == ["compute: signing in"]
    assert _status(world) == "running" and world.ran[-1][0] == "exec"


def test_the_old_own_tools_key_is_ignored(world, monkeypatch):
    """A compose file from before the tools came with the image still sets
    the key: nothing builds."""
    monkeypatch.setenv("OTODOCK_COMPUTE_OWN_TOOLS", "1")
    with pytest.raises(world.became):
        cs.main()
    assert not any("mcp_venv_bootstrap" in " ".join(a) for a in world.ran)


def test_the_engines_binaries_dotenv_names_win_over_the_images(world, monkeypatch):
    monkeypatch.setenv("CLAUDE_BIN", "/opt/rig-bin/claude")
    with pytest.raises(world.became):
        cs.main()
    conf = (world.state / "satellite.conf").read_text()
    assert "[cli]\nclaude_bin = /opt/rig-bin/claude" in conf
    assert "[codex]\ncodex_bin = /usr/local/bin/codex" in conf


def test_the_platforms_address_becomes_the_satellites_link():
    assert cs.satellite_url("http://otodock-proxy-compute:8400") == "ws://otodock-proxy-compute:8400/v1/satellite"
    assert cs.satellite_url("https://agents.example.com/") == "wss://agents.example.com/v1/satellite"
    assert cs.satellite_url("ws://127.0.0.1:8400/v1/satellite") == "ws://127.0.0.1:8400/v1/satellite"


def test_without_its_settings_it_refuses_and_names_them(world, monkeypatch):
    monkeypatch.delenv("OTODOCK_COMPUTE_PLATFORM_URL")
    with pytest.raises(SystemExit):
        cs.main()
    assert "OTODOCK_COMPUTE_PLATFORM_URL" in _status(world)


def test_on_another_host_it_keeps_its_own_copy_with_no_marker(world, monkeypatch, tmp_path, given):
    # Another host: the sign-in on its input (no marker), its own folders made
    # here, and the configuration says so.
    own_agents, own_mcps = tmp_path / "own" / "agents", tmp_path / "own" / "mcps"
    _own(world, monkeypatch, tmp_path, given)
    with pytest.raises(world.became):
        cs.main()
    conf = (world.state / "satellite.conf").read_text()
    assert "machine_id = rack-2" in conf and "kind = compute\nfiles = own" in conf
    assert own_agents.is_dir() and own_mcps.is_dir()
    assert not (own_agents / cs.MARKER).exists()


def test_another_server_writes_no_secret_into_the_conf(world, monkeypatch, tmp_path, given, capsys):
    """The secret reaches the satellite on a pipe alone: not the file it
    reads, not the arguments or the environment the program and the
    preflight child are handed, not a line the start prints, not its status."""
    secret = "made-for-this-test-7f3a"
    _own(world, monkeypatch, tmp_path, given, secret=secret)
    with pytest.raises(world.became):
        cs.main()
    conf = (world.state / "satellite.conf").read_text()
    assert "machine_secret" not in conf and secret not in conf
    assert [(kind, "-c" in argv) for kind, argv, _env in world.handed] == [("run", True), ("exec", False)]
    for _kind, argv, env in world.handed:
        assert secret not in " ".join(argv)
        assert env and not any(secret in name or secret in value for name, value in env.items())
    printed = capsys.readouterr()
    assert "signing in" in printed.out and secret not in printed.out + printed.err
    assert _status(world) == "running"
    assert _secret_of(world.ran[-1][1:]) == secret


def test_the_start_takes_itself_out_of_reach_with_the_programs_own_step(tmp_path):
    """No fake: the start, in a process of its own, takes itself out of reach
    of ``/proc`` with the program's own ``not_dumpable`` before it reads its
    input, and loads no other module of the program for it."""
    proxy = Path(cs.__file__).resolve().parent
    child = (
        "import ctypes, json, os, sys\n"
        f"sys.path.insert(0, {str(proxy)!r})\n"
        "import compute_start as cs\n"
        "libc = ctypes.CDLL(None)\n"
        "before = libc.prctl(3, 0, 0, 0, 0)\n"  # PR_GET_DUMPABLE
        "credential = cs.read_input_sign_in()\n"
        "print(json.dumps({'before': before, 'after': libc.prctl(3, 0, 0, 0, 0),\n"
        "                  'machine': credential['machine_id'], 'input': os.read(0, 16).decode(),\n"
        "                  'modules': sorted(m for m in sys.modules if m.split('.')[0] == 'satellite'),\n"
        "                  'link': getattr(sys.modules.get('satellite.transport.compute_link'), '__file__', '')}))\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", child], cwd=tmp_path, capture_output=True, text=True,
                          input=json.dumps({"machine_id": "rack-2", "machine_secret": "s9"}), timeout=60,
                          check=False)
    assert done.returncode == 0, done.stderr[-500:]
    seen = json.loads(done.stdout)
    assert (seen["before"], seen["after"]) == (1, 0)
    assert seen["modules"] == ["satellite", "satellite.transport", "satellite.transport.compute_link"]
    assert seen["link"] == str(proxy.parent / "satellite" / "transport" / "compute_link.py")
    assert seen["machine"] == "rack-2" and seen["input"] == ""


def test_the_secret_reaches_the_program_on_a_closed_pipe(world, monkeypatch, tmp_path, given):
    """The pipe's write end is closed before the program starts: it reads the
    secret, then its end, and the read end is the one descriptor handed on."""
    _own(world, monkeypatch, tmp_path, given)
    with pytest.raises(world.became):
        cs.main()
    argv = world.ran[-1]
    assert argv[:6] == ["exec", str(cs.ROOT / "satellite" / "venv" / "bin" / "python"), "-m", "satellite",
                        "--config", str(world.state / "satellite.conf")]
    assert argv[6] == "--secret-fd" and len(argv) == 8
    assert _secret_of(argv[1:]) == "s9"


def test_the_input_is_read_and_closed_before_the_preflight_child(world, monkeypatch, tmp_path, given):
    """Its order: out of reach of /proc, the input read to its end and
    closed, the conf with no secret, the preflight child, the pipe, then the
    satellite. Beside the platform nothing of it runs."""
    _own(world, monkeypatch, tmp_path, given)
    steps = world.out_of_reach
    real_read, real_dup2, real_pipe, real_write_conf = cs.os.read, cs.os.dup2, cs.os.pipe, cs.write_conf
    input_fd = cs._INPUT_FD

    def _read(fd, n):
        if fd == input_fd and steps[-1:] != ["read"]:
            steps.append("read")
        return real_read(fd, n)

    def _dup2(fd, to, *a, **k):
        if to == input_fd:
            steps.append("input closed")
        return real_dup2(fd, to, *a, **k)

    def _write_conf(credential, **kw):
        steps.append("conf")
        return real_write_conf(credential, **kw)

    def _pipe():
        steps.append("pipe")
        return real_pipe()
    monkeypatch.setattr(cs.os, "read", _read)
    monkeypatch.setattr(cs.os, "dup2", _dup2)
    monkeypatch.setattr(cs.os, "pipe", _pipe)
    monkeypatch.setattr(cs, "write_conf", _write_conf)
    real_run = cs.subprocess.run

    def _run(argv, **kw):
        steps.append("preflight")
        assert "machine_secret" not in (world.state / "satellite.conf").read_text()
        return real_run(argv, **kw)
    monkeypatch.setattr(cs.subprocess, "run", _run)
    with pytest.raises(world.became):
        cs.main()
    assert steps == ["out of reach", "read", "input closed", "conf", "preflight", "pipe"]
    assert world.ran[-1][0] == "exec"
    _secret_of(world.ran[-1][1:])


def test_a_start_with_no_sign_in_on_its_input_stops_and_opens_no_file(world, monkeypatch, tmp_path, given):
    """Started by a host service whose sign-in file its container can still
    read (one installed before this release): the start says one sentence
    and stops at once. It reads no file for a sign-in, that one included."""
    _own(world, monkeypatch, tmp_path, given, data=b"")
    monkeypatch.setenv("OTODOCK_COMPUTE_LINK_DIR", str(world.link))
    opened: list[str] = []
    real_open, real_os_open = open, os.open

    def _open(path, *a, **k):
        opened.append(str(path))
        return real_open(path, *a, **k)

    def _os_open(path, *a, **k):
        opened.append(str(path))
        return real_os_open(path, *a, **k)
    monkeypatch.setattr("builtins.open", _open)
    monkeypatch.setattr(cs.os, "open", _os_open)
    with pytest.raises(SystemExit) as stopped:
        cs.main()
    assert stopped.value.code == cs.NO_SIGN_IN_EXIT == 1
    assert cs.NO_SIGN_IN == ("No sign-in reached this compute machine. Press Pair again on its card in OtoDock "
                             "and run the new command on this server.")
    assert (cs.NO_SIGN_IN, cs.NO_SIGN_IN_EXIT) == (compute_link.NO_SIGN_IN, compute_link.NO_SIGN_IN_EXIT)
    assert not [p for p in opened if str(world.link) in p or "credential" in p]
    assert not (world.state / "satellite.conf").exists()
    assert not any(a and a[0] == "exec" for a in world.ran) and world.out_of_reach == ["out of reach"]


@pytest.mark.parametrize("data", [b"", b"{}", b"not a sign-in", b'{"machine_id": "rack-2"}', b"x" * (70 * 1024)],
                         ids=["empty", "no fields", "no json", "no secret", "too long"])
def test_an_input_that_holds_no_sign_in_stops_the_start(world, monkeypatch, tmp_path, given, data, capsys):
    _own(world, monkeypatch, tmp_path, given, data=data)
    with pytest.raises(SystemExit):
        cs.main()
    assert capsys.readouterr().out.strip().splitlines()[-1] == f"compute: {cs.NO_SIGN_IN}"
    assert not any(a and a[0] == "exec" for a in world.ran)


@pytest.mark.parametrize("own", [False, True], ids=["beside the platform", "another server"])
def test_writable_code_is_said_and_not_refused(world, monkeypatch, tmp_path, given, capsys, own):
    """A compose file older than this release's runs the service on a root it
    can write: the start says so once and goes on, and the healthcheck reads
    as before. On a read-only root it says nothing. On another server the host
    tool's root is not read-only yet, so nothing is said there."""
    main = cs.ROOT / "satellite" / "__main__.py"
    main.parent.mkdir(parents=True)
    main.write_text("")
    if own:
        _own(world, monkeypatch, tmp_path, given)
    with pytest.raises(world.became):
        cs.main()
    said = capsys.readouterr().out
    assert (f"compute: {cs.CODE_WRITABLE}" in said) is not own
    assert _status(world) == "running"
    if own:
        return
    main.chmod(0o444)
    with pytest.raises(world.became):
        cs.main()
    assert cs.CODE_WRITABLE not in capsys.readouterr().out
    assert cs.CODE_WRITABLE == "The platform's code can be written by this machine. Use this release's compose file."


def test_beside_the_platform_the_configuration_names_no_own_copy(world):
    with pytest.raises(world.became):
        cs.main()
    assert "files = own" not in (world.state / "satellite.conf").read_text()


def test_the_installs_own_machine_keeps_the_community_tools_itself(world, monkeypatch, tmp_path, given):
    """Beside the platform the configuration says ``tools = own`` and the
    community folder is made. On another server every folder is the
    machine's own, so the line is never written with ``files = own``."""
    with pytest.raises(world.became):
        cs.main()
    conf = (world.state / "satellite.conf").read_text()
    assert "kind = compute\ntools = own\n" in conf
    assert (world.mcps / "community").is_dir()
    _own(world, monkeypatch, tmp_path, given)
    with pytest.raises(world.became):
        cs.main()
    conf = (world.state / "satellite.conf").read_text()
    assert "files = own" in conf and "tools = own" not in conf


def test_a_community_folder_that_cannot_be_written_is_refused_with_the_way_out(world):
    """A compose file that still mounts the proxy's tools there read-only,
    or a unit without the bind: the start refuses and names both fixes. It
    never goes on to read the proxy's tools."""
    community = world.mcps / "community"
    community.mkdir()
    os.chmod(community, 0o555)
    try:
        with pytest.raises(SystemExit):
            cs.main()
    finally:
        os.chmod(community, 0o755)
    assert _status(world) == (
        f"refused: the community tools folder cannot be written: {community}. With Docker, use this "
        "release's docker-compose.yml: it mounts the volume otodock-compute-tools there for otodock-compute. "
        "Without Docker, run scripts/dev-setup.sh --service again.")
    assert not (world.state / "satellite.conf").exists()
    assert not any(a and a[0] == "exec" for a in world.ran)


def test_a_community_folder_that_cannot_be_made_is_refused(world):
    os.chmod(world.mcps, 0o555)
    try:
        assert cs.community_problem(world.mcps).startswith("the community tools folder cannot be written")
    finally:
        os.chmod(world.mcps, 0o755)
    assert cs.community_problem(world.mcps) == ""


def _own(world, monkeypatch, tmp_path, given, secret="s9", data=None):
    """Another server: the sign-in on the start's input, as its host service
    gives it, and no sign-in folder named (none is mounted)."""
    given(json.dumps({"machine_id": "rack-2", "machine_secret": secret}).encode() if data is None else data)
    monkeypatch.delenv("OTODOCK_COMPUTE_LINK_DIR")
    monkeypatch.setenv("OTODOCK_COMPUTE_FILES", "own")
    monkeypatch.setenv("OTODOCK_COMPUTE_AGENTS_DIR", str(tmp_path / "own" / "agents"))
    monkeypatch.setenv("OTODOCK_COMPUTE_MCPS_DIR", str(tmp_path / "own" / "mcps"))


def test_the_sign_ins_mark_is_the_satellites():
    # The satellite leaves this mark of a refused sign-in
    # (``satellite/transport/compute_link.sign_in_mark``): one formula.
    import hashlib
    assert cs.sign_in_mark({"machine_id": "rack-2", "machine_secret": "s9"}) == \
        hashlib.sha256(b"rack-2\ns9").hexdigest()


def test_a_refused_sign_in_on_another_host_waits_an_hour_then_tries_once_more(world, monkeypatch, tmp_path, given):
    # The platform refused it (a new sign-in was made, or the machine was
    # removed): a restart would only be refused again, so the start says so
    # and waits (a new pairing starts it again with its new sign-in). After an
    # hour it tries once more: a machine removed meanwhile hears of it then,
    # its sign-in finding no row, and its host service removes it.
    _own(world, monkeypatch, tmp_path, given)
    world.state.mkdir(parents=True, exist_ok=True)
    (world.state / "compute-refused").write_text(cs.sign_in_mark({"machine_id": "rack-2", "machine_secret": "s9"}))
    said: list[str] = []

    def _sleep(s):
        said.append((_status(world), s))
    monkeypatch.setattr(cs.time, "sleep", _sleep)
    with pytest.raises(world.became):
        cs.main()
    assert said == [("refused: the platform refused this sign-in. Pair it again from its card.",
                     cs._RETRY_REFUSED_S)]
    assert _secret_of(world.ran[-1][1:]) == "s9"


def test_the_install_looks_at_its_image_before_it_pairs(world, monkeypatch, tmp_path, capsys):
    """``--check``: the satellite's version and the sandbox's preflight, one
    line, signed in to nothing."""
    calls: list[list[str]] = []

    def _run(argv, **_kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="ok\n", stderr="")
    monkeypatch.setattr(cs.subprocess, "run", _run)
    monkeypatch.setattr(cs, "STATE", tmp_path / "check-home")
    monkeypatch.setattr(cs, "CONF", tmp_path / "check-home" / "satellite.conf")
    assert cs.check("0.5.177") == 0
    assert capsys.readouterr().out.strip() == "ok"
    assert calls[0][-1] == "0.5.177" and "SATELLITE_VERSION" in calls[0][2]
    conf = (tmp_path / "check-home" / "satellite.conf").read_text()
    assert "machine_id = check" in conf and "files = own" in conf and "tools" not in conf
    # The look's child reads a conf with no secret, and is handed none.
    assert "machine_secret" not in conf and "machine_secret=''" in calls[0][2]

    def _refused(argv, **_kw):
        return subprocess.CompletedProcess(argv, 1, stdout="this image runs satellite 0.5.170, the platform runs 0.5.177\n",
                                           stderr="")
    monkeypatch.setattr(cs.subprocess, "run", _refused)
    assert cs.check("0.5.177") == 1
    assert "runs satellite 0.5.170" in capsys.readouterr().out


def test_a_mark_of_another_sign_in_does_not_hold_the_start(world, monkeypatch, tmp_path, given):
    _own(world, monkeypatch, tmp_path, given)
    world.state.mkdir(parents=True, exist_ok=True)
    (world.state / "compute-refused").write_text(cs.sign_in_mark({"machine_id": "rack-2", "machine_secret": "old"}))
    monkeypatch.setattr(cs.time, "sleep", lambda _s: pytest.fail("the start waited"))
    with pytest.raises(world.became):
        cs.main()
    assert not (world.state / "compute-refused").exists()


def test_the_refused_mark_sits_where_the_satellite_leaves_it():
    # Unpatched: the start reads the satellite's state folder
    # (``satellite.config.otodock_dir``, ``compute_link.REFUSED_FILE``).
    from pathlib import Path
    assert cs.REFUSED == Path.home() / ".oto-dock" / "compute-refused"


def test_beside_the_platform_the_start_waits_for_the_platform(world, monkeypatch):
    (world.link / "credential").unlink()
    seen: list[str] = []

    def _sleep(_s):
        seen.append(_status(world))
        (world.link / "credential").write_text(json.dumps({"machine_id": "compute-1", "machine_secret": "s3",
                                                           "marker": "tok-1"}))
    monkeypatch.setattr(cs.time, "sleep", _sleep)
    with pytest.raises(world.became):
        cs.main()
    assert seen == ["waiting for the platform"]

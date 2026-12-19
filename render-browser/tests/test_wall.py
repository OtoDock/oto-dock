"""The render browser's wall: the firewall script drops first and fails
closed, the server's proof refuses to serve without the wall, and the
server marks itself not dumpable before anything else. The real firewall
runs in the image's boot check and the proof on a box; here its commands
are read through stand-ins on the PATH."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
import wall

import server

FOLDER = Path(__file__).resolve().parents[1]


def _fake_bin(tmp_path: Path, *, nft_ok=True, legacy_ok=True, fail_on: str = "", addr="172.30.250.2") -> Path:
    """Stand-ins for iptables and getent that log every call."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    for backend, ok in (("nft", nft_ok), ("legacy", legacy_ok)):
        for tool in ("iptables", "ip6tables"):
            script = bin_dir / f"{tool}-{backend}"
            script.write_text(
                "#!/bin/sh\n"
                f'echo "{tool}-{backend} $*" >> {log}\n'
                f'[ "{int(ok)}" = 1 ] || exit 1\n'
                f'case "$*" in *"{fail_on or "@@never@@"}"*) exit 1 ;; esac\n'
                "exit 0\n")
            script.chmod(0o755)
    getent = bin_dir / "getent"
    getent.write_text(f"#!/bin/sh\necho '{addr} STREAM otodock-proxy'\n" if addr else "#!/bin/sh\nexit 2\n")
    getent.chmod(0o755)
    return bin_dir


def _run_firewall(tmp_path: Path, bin_dir: Path, proxy_url="http://otodock-proxy:8400"):
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "PROXY_URL": proxy_url}
    return subprocess.run(["sh", str(FOLDER / "firewall.sh")], env=env, capture_output=True, text=True,
                          timeout=30)


def _v4_calls(tmp_path: Path) -> list[str]:
    return [ln.split(" ", 1)[1] for ln in (tmp_path / "calls.log").read_text().splitlines()
            if ln.startswith("iptables-") and " -S " not in f" {ln.split(' ', 1)[1]} "]


def test_the_firewall_drops_first_then_lets_out_the_proxy_alone(tmp_path):
    r = _run_firewall(tmp_path, _fake_bin(tmp_path))
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "172.30.250.2"
    assert _v4_calls(tmp_path) == [
        "-w -P OUTPUT DROP",
        "-w -F OUTPUT",
        "-w -A OUTPUT -o lo -d 127.0.0.1 -j ACCEPT",
        "-w -A OUTPUT -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT",
        "-w -A OUTPUT -p tcp -d 172.30.250.2 --dport 8400 -j ACCEPT",
        "-w -A OUTPUT -p tcp -j REJECT --reject-with tcp-reset",
        "-w -A OUTPUT -j REJECT",
    ]
    v6 = [ln for ln in (tmp_path / "calls.log").read_text().splitlines() if ln.startswith("ip6tables-")]
    assert v6[0].endswith("-P OUTPUT DROP") and "-o lo -d ::1 -j ACCEPT" in v6[-1]


@pytest.mark.parametrize("step", ["-P OUTPUT DROP", "-F OUTPUT", "--dport 8400", "REJECT --reject-with"])
def test_a_firewall_step_that_fails_fails_the_start(tmp_path, step):
    r = _run_firewall(tmp_path, _fake_bin(tmp_path, fail_on=step))
    assert r.returncode != 0
    assert r.stdout.strip() == ""


def test_the_legacy_backend_takes_over_and_none_fails_the_start(tmp_path):
    r = _run_firewall(tmp_path, _fake_bin(tmp_path, nft_ok=False))
    assert r.returncode == 0 and "iptables-legacy" in r.stderr
    other = tmp_path / "none"
    other.mkdir()
    r = _run_firewall(other, _fake_bin(other, nft_ok=False, legacy_ok=False))
    assert r.returncode != 0 and "neither iptables backend answers" in r.stderr


def test_a_proxy_with_no_address_fails_the_start(tmp_path):
    r = _run_firewall(tmp_path, _fake_bin(tmp_path, addr=""))
    assert r.returncode != 0


def test_the_proof_refuses_a_wall_with_a_road_out(monkeypatch):
    monkeypatch.setattr(wall, "reaches", lambda host, port, timeout=0: False)
    monkeypatch.setattr(wall, "proxy_answers", lambda url, wait_s=0: True)
    monkeypatch.setattr(wall, "resolvers", lambda path="": ["127.0.0.11"])
    args = ("http://otodock-proxy:8400", "172.30.250.2", 8400)
    assert wall.prove(*args) == ""
    for road in (("1.1.1.1", 443), ("10.255.255.1", 80), ("127.0.0.11", 53), ("172.30.250.2", 22)):
        monkeypatch.setattr(wall, "reaches", lambda host, port, timeout=0, road=road: (host, port) == road)
        assert wall.prove(*args), road
    monkeypatch.setattr(wall, "reaches", lambda host, port, timeout=0: False)
    monkeypatch.setattr(wall, "proxy_answers", lambda url, wait_s=0: False)
    monkeypatch.setattr(wall, "host_answers", lambda host, port, timeout=0: True)
    assert wall.prove(*args) == "the proxy is not up yet"
    monkeypatch.setattr(wall, "host_answers", lambda host, port, timeout=0: False)
    assert wall.prove(*args) == "the proxy does not answer"
    assert wall.prove("http://x:1", "", 1) == "the proxy's address is not known"


def _no_server(monkeypatch) -> list[bool]:
    started: list[bool] = []

    class NoServer:
        def __init__(self, config):
            started.append(True)

    monkeypatch.setattr(server.uvicorn, "Server", NoServer)
    monkeypatch.setattr(server, "not_dumpable", lambda: True)
    return started


def test_a_run_that_ends_before_the_server_is_up_is_no_failure(monkeypatch, caplog):
    """The stack's own start runs this container beside a server still
    starting (an update migrating its database): the run ends with 0 and a
    line that is no error, so the container never reads as failed."""
    started = _no_server(monkeypatch)
    monkeypatch.setattr(server.wall, "prove", lambda *a: server.wall.NOT_UP)
    with caplog.at_level("INFO"):
        assert server.main() == 0 and started == []
    assert ("The server is not up yet, so this run ends. The next picture starts it again."
            in caplog.text)
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_a_run_that_cannot_reach_the_server_fails(monkeypatch, caplog):
    """No connection to the proxy's host at all, not even a refusal: what the
    page must reach, it cannot. The run fails, with its ERROR line."""
    started = _no_server(monkeypatch)
    monkeypatch.setattr(server.wall, "prove", lambda *a: server.wall.NO_ANSWER)
    monkeypatch.setattr(server.render, "PROXY_ADDR", "10.206.0.2")
    with caplog.at_level("ERROR"):
        assert server.main() == 1 and started == []
    assert "The server cannot be reached at 10.206.0.2:" in caplog.text
    assert "not up yet" not in caplog.text


def test_a_host_that_refuses_answers_and_one_that_is_not_there_does_not(monkeypatch):
    """A refusal comes from the proxy's host itself (the firewall lets that
    address and port out): the server is not listening yet. No route or no
    answer in time is no host."""
    import socket
    with socket.socket() as listening:
        listening.bind(("127.0.0.1", 0))
        listening.listen(1)
        assert wall.host_answers("127.0.0.1", listening.getsockname()[1])
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    assert wall.host_answers("127.0.0.1", port)
    for error in (TimeoutError("timed out"), OSError(113, "No route to host")):
        def refuse(*a, error=error, **k):
            raise error
        monkeypatch.setattr(wall.socket, "create_connection", refuse)
        assert not wall.host_answers("10.206.0.2", 8400)


def test_the_server_serves_nothing_without_the_wall(monkeypatch):
    started: list[bool] = []

    class NoServer:
        def __init__(self, config):
            started.append(True)

        def run(self):
            return None

    monkeypatch.setattr(server.uvicorn, "Server", NoServer)
    monkeypatch.setattr(server, "not_dumpable", lambda: True)
    monkeypatch.setattr(server.wall, "prove", lambda *a: "1.1.1.1:443 is reachable")
    assert server.main() == 1 and started == []
    monkeypatch.setattr(server, "not_dumpable", lambda: False)
    monkeypatch.setattr(server.wall, "prove", lambda *a: "")
    assert server.main() == 1 and started == []
    monkeypatch.setattr(server, "not_dumpable", lambda: True)
    assert server.main() == 0 and started == [True]


def test_a_spent_run_answers_its_health_as_not_ready(monkeypatch):
    import render
    from starlette.testclient import TestClient
    monkeypatch.setattr(render, "render_available", lambda: True)
    monkeypatch.setattr(render, "_spent", False)
    client = TestClient(server.app)
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["wall"] is True
    monkeypatch.setattr(render, "_spent", True)
    r = client.get("/health")
    assert r.status_code == 503 and r.json()["status"] == "spent"


@pytest.mark.skipif(os.uname().sysname != "Linux", reason="prctl is Linux's")
def test_the_server_can_mark_itself_not_dumpable():
    probe = subprocess.run(
        [sys.executable, "-c", f"import sys; sys.path.insert(0, {str(FOLDER)!r}); import server; "
                               "print(server.not_dumpable())"],
        capture_output=True, text=True, timeout=30)
    assert probe.stdout.splitlines()[0] == "True"

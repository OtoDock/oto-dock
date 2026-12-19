"""A sign-out typed in a platform terminal ends that terminal's sign-in alone:
every platform Codex start points Codex's revoke at an address no client
can send to (``codex.env.LOCAL_SIGN_OUT``). The pinned CLIs are run here in
a sandbox with no network, beside a recorder that writes down and refuses
every request they make, so nothing reaches the engines' makers. Claude Code
asks to end only a stored renewal token, which the platform's file never
holds."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import config_paths
from core.layers.codex.env import LOCAL_SIGN_OUT, daemon_env

_SID = "11111111-2222-4333-8444-555555555555"


def test_every_platform_codex_start_keeps_a_sign_out_to_its_own_session(monkeypatch):
    """A headless start, whatever its kind, and a terminal both carry the
    setting, and a session's own environment cannot turn it back."""
    from core.layers.codex.spawn import _tui_env
    from core.sandbox import env_builder
    monkeypatch.setattr(env_builder, "build_session_env", lambda *a, **k: {"PATH": "/usr/bin"})
    turn_back = {"CODEX_REVOKE_TOKEN_URL_OVERRIDE": "https://auth.openai.com/oauth/revoke"}
    for env in (daemon_env(_SID, "support", username="", user_role="", codex_bin="/usr/bin/codex",
                           extra_env=turn_back),
                _tui_env(_SID, "support", "alice", "editor", "/usr/bin/codex", turn_back)):
        assert {k: env[k] for k in LOCAL_SIGN_OUT} == LOCAL_SIGN_OUT


# The recorder: a proxy on the sandbox's own loopback that writes down each
# request's first line (a CONNECT's host, a plain request's address) and
# refuses it. Two run: one every process names, and one a single command
# can be pointed at, so its requests are told apart from its session's.
_RECORDER = """
import socket, sys
s = socket.socket(); s.bind(("127.0.0.1", int(sys.argv[2]))); s.listen(16)
while True:
    c, _ = s.accept()
    c.settimeout(5)
    try:
        line = c.recv(4096).split(b"\\r\\n", 1)[0].decode("latin-1")
        open(sys.argv[1], "a").write(line + "\\n")
        c.sendall(b"HTTP/1.1 403 Forbidden\\r\\nContent-Length: 0\\r\\nConnection: close\\r\\n\\r\\n")
    except OSError:
        pass
    c.close()
"""


def _pinned(binary: str, pin: str) -> str:
    """The pinned CLI's path, or a skip where this host cannot run it with no
    network or has another version. A GitHub runner skips here, so the
    release check runs this file (``runner_skips.py``), whose ``NEEDS``
    knows these two reasons."""
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    path = shutil.which(binary)
    found = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=30).stdout if path else ""
    if pin not in found:
        pytest.skip(f"the pinned {binary} {pin} is not installed here")
    return path


_PROXY_NAMES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy")
_COMMAND_PROXY = "http://127.0.0.1:18898"


def _sign_out(cmd: list[str], home: Path, **env) -> tuple[subprocess.CompletedProcess, list[str]]:
    """``cmd`` in a sandbox with no network but its loopback, every proxy
    variable naming the recorder there: the run's result and the requests
    the recorder refused. What a command sent to ``_COMMAND_PROXY`` is
    written to ``command.log``."""
    (home / "recorder.py").write_text(_RECORDER)
    log, command_log = home / "requests.log", home / "command.log"
    log.touch()
    command_log.touch()
    proxy = "http://127.0.0.1:18899"
    script = (f'"{sys.executable}" {home}/recorder.py {log} 18899 & a=$!; '
              f'"{sys.executable}" {home}/recorder.py {command_log} 18898 & b=$!; '
              'sleep 0.5; "$@"; rc=$?; kill $a $b; exit $rc')
    run_env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
    run_env.update({name: proxy for name in _PROXY_NAMES})
    run_env.update({"NO_PROXY": "", "no_proxy": "", "HOME": str(home), **env})
    done = subprocess.run(["bwrap", "--dev-bind", "/", "/", "--unshare-net", "--die-with-parent",
                           "sh", "-c", script, "sh", *cmd],
                          cwd=home, capture_output=True, text=True, timeout=90, env=run_env)
    return done, [line for line in log.read_text().splitlines() if line]


def _token() -> str:
    """A made-up token shaped as a ChatGPT sign-in's."""
    def part(obj) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return ".".join((part({"alg": "none"}), part({
        "exp": 4102444800, "https://api.openai.com/auth": {
            "chatgpt_account_id": "a-1", "chatgpt_plan_type": "plus", "chatgpt_user_id": "u-1"}}), "sig"))


def _platform_codex_sign_in(home: Path) -> Path:
    """A made-up ChatGPT sign-in in the platform's shape: no renewal token."""
    path = home / "auth.json"
    path.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
        "id_token": _token(), "access_token": _token(), "refresh_token": "", "account_id": "a-1"}}))
    return path


def test_the_pinned_codex_sign_out_ends_its_sign_in_and_sends_nothing(tmp_path):
    """With the setting a sign-out removes the session's sign-in and makes
    no request; without it the pinned CLI asks OpenAI to end the token,
    which the recorder refuses here."""
    codex = _pinned("codex", config_paths.PINNED_CODEX_VERSION)
    home = tmp_path / "with"
    home.mkdir()
    sign_in = _platform_codex_sign_in(home)
    done, requests = _sign_out([codex, "logout"], home, CODEX_HOME=str(home), **LOCAL_SIGN_OUT)
    assert done.returncode == 0, done.stderr
    assert not sign_in.exists() and requests == []
    home = tmp_path / "without"
    home.mkdir()
    sign_in = _platform_codex_sign_in(home)
    done, requests = _sign_out([codex, "logout"], home, CODEX_HOME=str(home))
    assert done.returncode == 0 and not sign_in.exists()
    assert any("auth.openai.com" in line for line in requests), requests


def _claude_sign_in(home: Path, renewal: str) -> Path:
    path = home / (".credentials" + ".json")
    path.write_text(json.dumps({"claudeAiOauth": {
        "accessToken": "made-up", "refreshToken": renewal, "expiresAt": 4102444800000,
        "scopes": ["user:inference", "user:profile"], "subscriptionType": "max", "rateLimitTier": ""}}))
    return path


# Where the pinned Claude Code asks to end a sign-in (``TOKEN_URL/revoke``).
_CLAUDE_REVOKE_HOST = "platform.claude.com"


def test_the_pinned_claude_sign_out_ends_no_token(tmp_path):
    """Claude Code asks to end only a stored renewal token, which the
    platform's file never holds: its sign-out removes the file and never
    asks the address that ends a sign-in. A file with a renewal token does
    ask it, which the recorder refuses here. Its usage data, which the
    platform leaves on, is off here."""
    claude = _pinned("claude", config_paths.PINNED_CLAUDE_CODE_VERSION)
    quiet = {"DISABLE_TELEMETRY": "1", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
    for renewal, asks in (("", False), ("made-up-renewal", True)):
        home = tmp_path / (renewal or "platform")
        home.mkdir()
        sign_in = _claude_sign_in(home, renewal)
        done, requests = _sign_out([claude, "auth", "logout"], home, CLAUDE_CONFIG_DIR=str(home), **quiet)
        assert done.returncode == 0 and not sign_in.exists(), done.stderr
        assert any(_CLAUDE_REVOKE_HOST in line for line in requests) is asks, requests


# A Codex session's app-server asked one thing: ``account/logout``, the
# account sign-out a terminal's ``/logout`` asks of its own app-server, or
# ``command/exec``, a command run the way Codex runs a model's (with the
# session's shell policy).
_COMMAND = """
import json, os, subprocess, sys
proc = subprocess.Popen([sys.argv[1], "-c", 'sandbox_mode="danger-full-access"', "app-server"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
def send(o):
    proc.stdin.write(json.dumps(o) + "\\n"); proc.stdin.flush()
def reply(i):
    for line in proc.stdout:
        try:
            m = json.loads(line)
        except ValueError:
            continue
        if m.get("id") == i:
            return m
send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "clientInfo": {"name": "test", "title": "test", "version": "1"}, "capabilities": {"experimentalApi": True}}})
reply(1)
send({"jsonrpc": "2.0", "method": "initialized"})
ask = {"jsonrpc": "2.0", "id": 2, "method": sys.argv[2]}
if sys.argv[3:]:
    ask["params"] = {"command": sys.argv[3:], "cwd": os.getcwd()}
send(ask)
print(json.dumps(reply(2)))
proc.kill()
"""


def _run_command(codex: str, home: Path, command: list[str], **env) -> list[str]:
    """``command`` run by a Codex session whose home is ``home``, its own
    requests sent to the second recorder: what that recorder refused. The
    session's own requests go to the first."""
    (home / "command.py").write_text(_COMMAND)
    own_proxy = ["env", *(f"{name}={_COMMAND_PROXY}" for name in _PROXY_NAMES)]
    done, _ = _sign_out([sys.executable, str(home / "command.py"), codex, "command/exec", *own_proxy, *command],
                        home, CODEX_HOME=str(home), **env)
    assert done.stdout.strip(), done.stderr
    result = json.loads(done.stdout.strip().splitlines()[-1])["result"]
    assert result["exitCode"] == 0, result
    return [line for line in (home / "command.log").read_text().splitlines() if line]


def test_a_sign_out_a_session_runs_as_a_command_ends_its_sign_in_alone(tmp_path):
    """An agent that runs the sign-out as a command in its own shell: the
    command inherits the setting from the session (the pinned Codex passes
    every variable to a command by default), so it removes that session's
    sign-in alone, a neighbour's stays, and the sign-out makes no request.
    Without the setting it asks OpenAI to end the token."""
    codex = _pinned("codex", config_paths.PINNED_CODEX_VERSION)
    for setting, asks in ((LOCAL_SIGN_OUT, False), ({}, True)):
        home = tmp_path / ("with" if setting else "without")
        (home / "neighbour").mkdir(parents=True)
        sign_in = _platform_codex_sign_in(home)
        neighbour = _platform_codex_sign_in(home / "neighbour")
        requests = _run_command(codex, home, [codex, "logout"], **setting)
        assert not sign_in.exists() and neighbour.exists()
        assert (any("auth.openai.com" in line for line in requests) if asks else requests == []), requests


def test_the_pinned_codex_terminal_sign_out_ends_its_sign_in_alone(tmp_path):
    """A ``/logout`` typed in a Codex terminal asks the terminal's own
    app-server for the account sign-out, then the terminal closes. With the
    setting it removes the session's sign-in and never asks the address that
    ends a token. Without it it does, which the recorder refuses here."""
    codex = _pinned("codex", config_paths.PINNED_CODEX_VERSION)
    for setting, asks in ((LOCAL_SIGN_OUT, False), ({}, True)):
        home = tmp_path / ("with" if setting else "without")
        home.mkdir()
        sign_in = _platform_codex_sign_in(home)
        (home / "command.py").write_text(_COMMAND)
        done, requests = _sign_out([sys.executable, str(home / "command.py"), codex, "account/logout"], home,
                                   CODEX_HOME=str(home), **setting)
        assert done.stdout.strip(), done.stderr
        assert "result" in json.loads(done.stdout.strip().splitlines()[-1]), done.stdout
        assert not sign_in.exists()
        assert any("auth.openai.com" in line for line in requests) is asks, requests

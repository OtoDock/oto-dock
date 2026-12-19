"""Every session's git runs with the settings that start a program on a
status, a diff, a log or a commit turned off (``git_writer.SESSION_SETTINGS``,
written by ``credential_resolver.settle_git_hosts``). Proved on real git in a
temporary repository: the daily commands still work under the list, and each
line keeps a program the repository names from starting, which the same call
starts without the list."""

from __future__ import annotations

import http.server
import os
import shutil
import stat
import subprocess
import threading
from pathlib import Path

import pytest

from services.infra import git_writer
from services.oauth import credential_resolver

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def _script(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


@pytest.fixture
def repo(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    base = {k: v for k, v in os.environ.items()
            if not k.startswith("GIT_") and k not in ("PAGER", "SSH_ASKPASS")}
    base.update(HOME=str(home), GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0",
                GIT_AUTHOR_NAME="A", GIT_AUTHOR_EMAIL="a@example.com",
                GIT_COMMITTER_NAME="A", GIT_COMMITTER_EMAIL="a@example.com")
    work = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], env=base, check=True)
    (work / "a.txt").write_text("one\n")
    subprocess.run(["git", "add", "a.txt"], cwd=work, env=base, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "first"], cwd=work, env=base, check=True)
    return work, base, tmp_path


def _session(env: dict) -> dict:
    return {**env, **credential_resolver.session_git_env()}


def _git(work, env, *args, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=work, env=env, capture_output=True, text=True,
                          timeout=30, **kw)


def _signer(tmp_path: Path, mark: Path) -> str:
    """A stand-in signing program: signs anything, and leaves a mark when it
    is asked to verify."""
    return _script(tmp_path / "signer", (
        f'for a in "$@"; do [ "$a" = "--verify" ] && echo verify >> "{mark}" && exit 0; done\n'
        "cat > /dev/null\n"
        'printf "[GNUPG:] BEGIN_SIGNING\\n[GNUPG:] SIG_CREATED D 1 8 00 1 X\\n" >&2\n'
        'printf -- "-----BEGIN PGP SIGNATURE-----\\n\\nAAAA\\n-----END PGP SIGNATURE-----\\n"\n'))


def test_the_list_is_the_proxys_own_lines():
    assert set(git_writer.SESSION_SETTINGS) <= set(git_writer.SETTINGS)
    env = credential_resolver.session_git_env()
    pairs = {(env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"])
             for i in range(int(env["GIT_CONFIG_COUNT"]))}
    assert pairs == {("core.fsmonitor", "false"), ("core.pager", "cat"),
                     ("log.showSignature", "false"), ("core.askPass", ""),
                     ("format.pretty", "medium"), ("diff.submodule", "short")}


def test_the_daily_commands_work_under_the_list(repo):
    work, base, tmp_path = repo
    env = _session(base)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], env=base, check=True)
    signer = _signer(tmp_path, tmp_path / "unused-mark")
    (work / "a.txt").write_text("two\n")
    steps = [
        ("status",), ("diff",), ("log", "--oneline"), ("add", "a.txt"), ("commit", "-q", "-m", "second"),
        ("-c", f"gpg.program={signer}", "commit", "-q", "-S", "--allow-empty", "-m", "signed"),
        ("remote", "add", "origin", str(remote)), ("push", "-q", "origin", "main"),
    ]
    for args in steps:
        r = _git(work, env, *args)
        assert r.returncode == 0, (args, r.stderr)
    (work / "a.txt").write_text("three\n")
    assert _git(work, env, "stash", "-q").returncode == 0
    assert _git(work, env, "stash", "pop", "-q").returncode == 0
    assert _git(work, env, "checkout", "-q", "a.txt").returncode == 0
    assert _git(work, env, "pull", "-q", "--rebase", "origin", "main").returncode == 0
    assert _git(work, env, "rebase", "-q", "HEAD~1").returncode == 0


def test_the_file_watcher_a_repository_names_does_not_start(repo):
    work, base, tmp_path = repo
    mark = tmp_path / "watched"
    _git(work, base, "config", "core.fsmonitor", _script(tmp_path / "watch", f'echo x >> "{mark}"\nexit 1\n'))
    _git(work, _session(base), "status")
    assert not mark.exists()
    _git(work, base, "status")
    assert mark.exists()


def test_the_pager_a_repository_names_does_not_start(repo):
    work, base, tmp_path = repo
    mark = tmp_path / "paged"
    _git(work, base, "config", "core.pager", _script(tmp_path / "pager", f'echo x >> "{mark}"\ncat\n'))

    def log_on_a_terminal(env):
        main, side = os.openpty()
        try:
            subprocess.run(["git", "log"], cwd=work, env={**env, "TERM": "dumb"}, stdin=side,
                           stdout=side, stderr=side, timeout=30)
        finally:
            os.close(side)
            os.close(main)

    log_on_a_terminal(_session(base))
    assert not mark.exists()
    log_on_a_terminal(base)
    assert mark.exists()


def test_the_signature_display_a_repository_asks_for_does_not_start(repo):
    work, base, tmp_path = repo
    mark = tmp_path / "verified"
    signer = _signer(tmp_path, mark)
    assert _git(work, base, "-c", f"gpg.program={signer}", "commit", "-q", "-S", "--allow-empty",
                "-m", "signed").returncode == 0
    _git(work, base, "config", "log.showSignature", "true")
    _git(work, base, "config", "gpg.program", signer)
    _git(work, _session(base), "log")
    assert not mark.exists()
    _git(work, base, "log")
    assert mark.exists()


class _AskForAPassword(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="r"')
        self.end_headers()

    def log_message(self, *args):
        pass


def test_the_password_prompt_a_repository_names_does_not_start(repo):
    work, base, tmp_path = repo
    mark = tmp_path / "asked"
    _git(work, base, "config", "core.askPass", _script(tmp_path / "ask", f'echo x >> "{mark}"\necho no\n'))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _AskForAPassword)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/r.git"
        r = _git(work, _session(base), "ls-remote", url)
        assert r.returncode != 0 and not mark.exists(), r.stderr
        _git(work, base, "ls-remote", url)
        assert mark.exists()
    finally:
        server.shutdown()


def test_the_log_format_a_repository_names_does_not_start(repo):
    """A format the folder's settings name, with a signature in it: a plain
    log and show print git's own format, and the signing program does not
    start."""
    work, base, tmp_path = repo
    mark = tmp_path / "verified"
    signer = _signer(tmp_path, mark)
    assert _git(work, base, "-c", f"gpg.program={signer}", "commit", "-q", "-S", "--allow-empty",
                "-m", "signed").returncode == 0
    for key, value in (("gpg.program", signer), ("format.pretty", "sig"), ("pretty.sig", "%H %G?")):
        _git(work, base, "config", key, value)
    for command in (("log",), ("show", "HEAD"), ("show", "--no-textconv", "--format=", "--name-only", "HEAD"),
                    ("log", "--no-textconv", "--pretty=", "--stat")):
        _git(work, _session(base), *command)
        assert not mark.exists(), command
    _git(work, base, "log")
    assert mark.exists()


def test_a_submodules_own_diff_does_not_start(repo):
    """The folder's settings ask for a submodule's diff: the judge's own
    diff and a log's patch show the submodule's commits, and the diff program
    the submodule names does not start."""
    work, base, tmp_path = repo
    mark = tmp_path / "diffed"
    sub = tmp_path / "sub"
    subprocess.run(["git", "init", "-q", "-b", "main", str(sub)], env=base, check=True)
    (sub / "s.txt").write_text("one\n")
    for args in (("add", "s.txt"), ("commit", "-q", "-m", "s")):
        subprocess.run(["git", *args], cwd=sub, env=base, check=True)
    assert _git(work, base, "-c", "protocol.file.allow=always", "submodule", "-q", "add", str(sub),
                "sub").returncode == 0
    _git(work, base, "commit", "-q", "-m", "sub")
    inner = work / "sub"
    _git(inner, base, "config", "diff.external", _script(tmp_path / "ext", f'echo x >> "{mark}"\nexit 0\n'))
    (inner / "s.txt").write_text("two\n")
    _git(inner, base, "commit", "-qam", "two")
    _git(work, base, "config", "diff.submodule", "diff")
    for command in (("diff", "--no-textconv", "--no-ext-diff"), ("log", "-p", "--no-textconv", "-1")):
        _git(work, _session(base), *command)
        assert not mark.exists(), command
    _git(work, base, "diff", "--no-textconv", "--no-ext-diff")
    assert mark.exists()


def test_a_tools_entry_for_the_same_setting_does_not_win(repo):
    """A tool's git entry for a setting of the list is written first, and
    git reads the session's own line after it."""
    work, base, _tmp_path = repo
    result = credential_resolver.ResolvedCredentials()
    result.git_order = [("tool", "git.example.com")]
    result.env_by_mcp = {"tool": {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.pager",
                                  "GIT_CONFIG_VALUE_0": "less"}}
    credential_resolver.settle_git_hosts(result)
    git_env = {k: v for k, v in result.env_vars.items() if k.startswith("GIT_CONFIG_")}
    keys = [git_env[f"GIT_CONFIG_KEY_{i}"] for i in range(int(git_env["GIT_CONFIG_COUNT"]))]
    assert keys.count("core.pager") == 2
    r = _git(work, {**base, **git_env}, "config", "--get", "core.pager")
    assert r.stdout.strip() == "cat"


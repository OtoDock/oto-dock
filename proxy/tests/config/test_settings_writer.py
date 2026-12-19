"""config.env's one writer (``config._edit_config_env``): under the file's
lock, the file read again, a value asked as the loader reads it, written
from the first byte that differs, synced and read back. The file holds the
key that locks every stored secret, so no write may lose a line another
process wrote, and none may leave the file cut or empty."""

from __future__ import annotations

import fcntl
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import config
import config_env

PROXY = Path(__file__).resolve().parents[2]
ROOT = PROXY.parent


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / "config.env"
    path.write_text("")
    monkeypatch.setattr(config, "_config_env", path)
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", False)
    file_cfg: dict = {}
    monkeypatch.setattr(config, "_file_cfg", file_cfg)
    monkeypatch.setattr(config_env, "_file_cfg", file_cfg)
    return path


class _Held:
    """The file's lock held by another open file, as another process holds it."""

    def __init__(self, path: Path):
        self.fd = os.open(path, os.O_RDWR)
        fcntl.flock(self.fd, fcntl.LOCK_EX)

    def release(self) -> None:
        fcntl.flock(self.fd, fcntl.LOCK_UN)
        os.close(self.fd)


def _in_thread(call):
    out: dict = {}

    def run():
        try:
            out["value"] = call()
        except BaseException as exc:  # noqa: BLE001  # handed to the test
            out["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread, out


def test_a_secret_is_written_under_a_lock_and_read_back(env_file):
    env_file.write_text("KEEP=1\n")
    held = _Held(env_file)
    thread, out = _in_thread(lambda: config._persist_secret("NEW_SECRET", "s3cret"))
    time.sleep(0.3)
    try:
        assert thread.is_alive(), "the write did not wait for the file's lock"
        assert env_file.read_text() == "KEEP=1\n"
    finally:
        held.release()
    thread.join(5)
    assert out == {"value": "s3cret"}
    assert env_file.read_text() == "KEEP=1\nNEW_SECRET=s3cret\n"
    assert config._file_cfg["NEW_SECRET"] == "s3cret"


def test_a_second_writer_takes_the_first_value(env_file):
    """Two starts made a secret each: the one that writes second finds the
    first one's value in the file and takes it."""
    env_file.write_text("JWT_SECRET=written-by-the-first\n")
    assert config._persist_secret("JWT_SECRET", "made-by-the-second") == "written-by-the-first"
    assert env_file.read_text() == "JWT_SECRET=written-by-the-first\n"
    assert config._file_cfg["JWT_SECRET"] == "written-by-the-first"


def test_a_line_rewrite_keeps_a_key_another_process_appended(env_file):
    env_file.write_text("A=1\nCOLLABORA_SSL_TERMINATION=false\n")
    held = _Held(env_file)
    thread, out = _in_thread(lambda: config._set_config_line("COLLABORA_SSL_TERMINATION", "true"))
    time.sleep(0.3)
    try:
        assert thread.is_alive(), "the rewrite did not wait for the file's lock"
        with open(env_file, "a") as fh:
            fh.write("CREDENTIAL_ENCRYPTION_KEY=appended-meanwhile\n")
    finally:
        held.release()
    thread.join(5)
    assert "error" not in out
    assert env_file.read_text() == (
        "A=1\nCOLLABORA_SSL_TERMINATION=true\nCREDENTIAL_ENCRYPTION_KEY=appended-meanwhile\n")


def test_a_key_is_appended_after_a_last_line_with_no_line_break(env_file):
    env_file.write_text("A=1")
    assert config._persist_secret("NEW_SECRET", "v") == "v"
    assert env_file.read_text() == "A=1\nNEW_SECRET=v\n"


_FULL = r'''
import resource, signal, sys
import config
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
limit = config._config_env.stat().st_size + 3
resource.setrlimit(resource.RLIMIT_FSIZE, (limit, resource.getrlimit(resource.RLIMIT_FSIZE)[1]))
try:
    config._set_config_line("COLLABORA_SSL_TERMINATION", "x" * 200)
except OSError:
    print("refused")
'''


def test_a_failed_write_never_leaves_the_file_empty(tmp_path):
    """The disk takes three more bytes, the rewrite needs two hundred: the
    write fails and the file is as it was, its last line included."""
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (tmp_path / "data").mkdir()
    original = ("JWT_SECRET=" + "j" * 64 + "\nPROXY_API_KEY=" + "p" * 43 + "\nPHONE_API_SECRET=" + "q" * 43
                + "\nOTODOCK_INSTALL_ID=a1b2c3d4\nVAPID_PUBLIC_KEY=pub\nVAPID_PRIVATE_KEY=priv\n"
                "COLLABORA_SSL_TERMINATION=false\nCREDENTIAL_ENCRYPTION_KEY=the-last-line\n")
    (cfg / "config.env").write_text(original)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8", "TZ": "UTC",
           "PYTHONPATH": f"{PROXY}{os.pathsep}{ROOT}", "RUNNING_IN_DOCKER": "false",
           "PLATFORM_CONFIG_DIR": str(cfg), "PLATFORM_DATA_DIR": str(tmp_path / "data"),
           "OTO_AUDIOSOCKET_PUBLIC_HOST": "203.0.113.7"}
    run = subprocess.run([sys.executable, "-c", _FULL], cwd=str(tmp_path), env=env, capture_output=True,
                         text=True, timeout=120, check=False)
    assert run.returncode == 0, run.stderr[-3000:]
    assert run.stdout.strip() == "refused"
    assert (cfg / "config.env").read_text() == original


def test_the_writer_reads_a_value_as_the_loader_does(env_file):
    """A name twice: the loader reads the last line, so the writer does too,
    and finds the secret set."""
    env_file.write_text("JWT_SECRET=\nJWT_SECRET=the-loaders-value\n")
    assert config._persist_secret("JWT_SECRET", "made-again") == "the-loaders-value"
    assert env_file.read_text() == "JWT_SECRET=\nJWT_SECRET=the-loaders-value\n"

"""One program per install (``config.hold_install_lock``): the first program
holds the install's lock for its whole life, a second one waits, then leaves
with one line, and the lock never stops a program for a reason other than
another program holding it."""

import errno
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from satellite import __main__ as sat_main, config

_ROOT = Path(__file__).resolve().parents[2]

# A program that takes the lock and holds it until it is stopped.
_HOLDER = ("import sys, time\n"
           "from satellite import config\n"
           "assert config.hold_install_lock(wait_s=0)\n"
           "print('held', flush=True)\n"
           "time.sleep(60)\n")
# A second program, started as the service starts one: its main() with a
# short wait. A boot guard it reached would exit 99.
_SECOND = ("import sys\n"
           "from satellite import __main__ as m\n"
           "m.satconfig.INSTALL_LOCK_WAIT_S = 0.3\n"
           "m.satconfig._INSTALL_LOCK_TRY_S = 0.1\n"
           "def _reached():\n"
           "    sys.exit(99)\n"
           "m._install_crash_diagnostics = _reached\n"
           "m._check_post_update_state = _reached\n"
           "sys.argv = ['satellite']\n"
           "m.main()\n")


def _env(home: Path) -> dict:
    return {**os.environ, "HOME": str(home), "USERPROFILE": str(home), "PYTHONPATH": str(_ROOT)}


def _start_holder(home: Path) -> subprocess.Popen:
    proc = subprocess.Popen([sys.executable, "-c", _HOLDER], env=_env(home), stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_a_second_program_waits_then_leaves_with_one_line(_home_is_a_temp_folder):
    home = _home_is_a_temp_folder
    holder = _start_holder(home)
    try:
        second = subprocess.run([sys.executable, "-c", _SECOND], env=_env(home), capture_output=True, text=True,
                                timeout=60)
    finally:
        holder.kill()
        holder.wait()
    assert second.returncode == 0, second.stderr[-1500:]
    lines = [ln for ln in second.stderr.splitlines() if "Another OtoDock program" in ln]
    assert len(lines) == 1 and f"process {holder.pid}. This one stops." in lines[0]


@pytest.mark.parametrize("stop", ["exit", "hard"])
def test_the_lock_follows_its_process(_home_is_a_temp_folder, stop):
    home = _home_is_a_temp_folder
    holder = _start_holder(home)
    if stop == "hard":
        holder.kill()
    else:
        holder.terminate()
    holder.wait()
    assert config.hold_install_lock(wait_s=0)
    assert (config.otodock_dir() / config.INSTALL_LOCK_NAME).read_text().strip() == str(os.getpid())


def test_a_left_file_with_another_process_number_does_not_block():
    lock = config.otodock_dir() / config.INSTALL_LOCK_NAME
    lock.parent.mkdir(parents=True, exist_ok=True)
    lock.write_text("1\n")
    assert config.hold_install_lock(wait_s=0)


class _Msvcrt:
    """``msvcrt`` as the Windows lock calls it: ``locking`` answers each
    error the test gives, in turn, and records where the file stood."""
    LK_NBLCK = 2
    LK_LOCK = 1

    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = []

    def locking(self, fd, mode, nbytes):
        self.calls.append((mode, nbytes, os.lseek(fd, 0, os.SEEK_CUR)))
        if self.errors:
            raise OSError(self.errors.pop(0), "locking")


@pytest.fixture
def windows_lock(monkeypatch):
    monkeypatch.setattr(config, "HOST", config.ROWS[config.WINDOWS])
    monkeypatch.setattr(config, "_INSTALL_LOCK_TRY_S", 0.01)

    def use(errors):
        stand_in = _Msvcrt(errors)
        monkeypatch.setitem(sys.modules, "msvcrt", stand_in)
        return stand_in
    return use


def test_the_windows_lock_takes_its_byte_past_the_number(windows_lock):
    stand_in = windows_lock([errno.EACCES])
    assert config.hold_install_lock(wait_s=5)
    assert [call[:2] for call in stand_in.calls] == [(stand_in.LK_NBLCK, 1)] * 2
    assert {call[2] for call in stand_in.calls} == {config._WINDOWS_LOCK_BYTE}
    lock = config.otodock_dir() / config.INSTALL_LOCK_NAME
    assert lock.read_text().split("\n")[0] == str(os.getpid())


@pytest.mark.parametrize("row, error, held", [
    ("posix", errno.EAGAIN, True),
    ("posix", errno.EWOULDBLOCK, True),
    ("posix", errno.ENOLCK, False),
    ("posix", errno.EINVAL, False),
    ("windows", errno.EACCES, True),
    ("windows", errno.EDEADLOCK, False),
    ("windows", errno.EBADF, False),
])
def test_the_lock_never_raises(monkeypatch, caplog, windows_lock, row, error, held):
    """Only another process holding the lock keeps a program out, and then
    only past the wait. Every other failure starts it with one line."""
    if row == "windows":
        windows_lock([error] * 1000)
    else:
        monkeypatch.setattr(config, "HOST", config.ROWS[config.LINUX])

        def flock(fd, flags):
            raise OSError(error, "flock")
        import fcntl
        monkeypatch.setattr(fcntl, "flock", flock)
    assert config.hold_install_lock(wait_s=0.05) is (not held)
    said = [r.getMessage() for r in caplog.records if r.name == "satellite"]
    assert len(said) == 1
    assert ("Another OtoDock program" in said[0]) is held


@pytest.mark.parametrize("step", ["open", "write"])
def test_a_lock_file_that_fails_starts_the_program(monkeypatch, caplog, step):
    def failing(*_a, **_k):
        raise OSError(errno.EACCES, step)
    monkeypatch.setattr(config.os, step, failing)
    assert config.hold_install_lock(wait_s=0) is True
    assert any("lock" in r.getMessage() for r in caplog.records)


def test_a_start_on_another_config_file_is_refused_at_once(monkeypatch, tmp_path):
    """Its own sentence and exit 2 at once, before the install's lock."""
    order = []
    own = config._DEFAULT_CONFIG_PATH
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("[satellite]\n")
    monkeypatch.setattr(sat_main.satconfig, "hold_install_lock", lambda: order.append("lock") or True)
    monkeypatch.setattr(sys, "argv", ["satellite", "--config", str(tmp_path / "other.conf")])
    with pytest.raises(SystemExit) as exc:
        sat_main.main()
    assert exc.value.code == 2 and order == []


def test_main_takes_the_lock_before_the_boot_guard(monkeypatch):
    order = []
    monkeypatch.setattr(sat_main, "_setup_logging", lambda: order.append("logging"))
    monkeypatch.setattr(sat_main, "_refuse_second_satellite", lambda path: order.append("other config"))
    monkeypatch.setattr(sat_main.satconfig, "hold_install_lock", lambda: order.append("lock") or False)
    monkeypatch.setattr(sat_main, "_install_crash_diagnostics", lambda: order.append("fault log"))
    monkeypatch.setattr(sat_main, "_check_post_update_state", lambda: order.append("boot guard"))
    monkeypatch.setattr(sys, "argv", ["satellite"])
    with pytest.raises(SystemExit) as exc:
        sat_main.main()
    assert exc.value.code == 0 and order == ["logging", "other config", "lock"]


def test_a_held_lock_waits_its_whole_wait(_home_is_a_temp_folder):
    home = _home_is_a_temp_folder
    holder = _start_holder(home)
    try:
        started = time.monotonic()
        assert config.hold_install_lock(wait_s=0.5) is False
        assert time.monotonic() - started >= 0.5
    finally:
        holder.kill()
        holder.wait()

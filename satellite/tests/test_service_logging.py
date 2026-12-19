"""The program's own log where no service manager rotates one: Windows (the
runner names the file) and a Mac (launchd rotates nothing). Each test runs
the program's setup in a child process with the Mac row stood in, under the
home folder the tests' fixture gives them."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

_SATELLITE_PARENT = Path(__file__).resolve().parents[2]
_CHILD = """
import logging, os, sys
from satellite import config as satconfig
from satellite import __main__ as sat_main
satconfig.HOST = satconfig.ROWS[sys.argv[1]]
if sys.argv[2] == "log":
    sat_main._setup_logging()
    for n in range(int(sys.argv[3])):
        logging.getLogger("satellite").warning("line %04d %s", n, "x" * 80)
else:
    sat_main._own_launchd_output()
    print("to stdout", flush=True)
    print("to stderr", file=sys.stderr, flush=True)
    os.write(2, b"from a native crash\\n")
"""


def _child(home: Path, family: str, step: str, *args: str, **env: str) -> subprocess.CompletedProcess:
    oto = home / ".oto-dock"
    oto.mkdir(exist_ok=True)
    clean = {k: v for k, v in os.environ.items() if not k.startswith("OTO_SATELLITE_LOG")}
    return subprocess.run([sys.executable, "-c", _CHILD, family, step, *args],
                          env={**clean, "HOME": str(home), "PYTHONPATH": str(_SATELLITE_PARENT), **env},
                          capture_output=True, text=True, timeout=60)


def test_a_mac_program_writes_its_own_rotated_log(_home_is_a_temp_folder):
    from satellite import config as satconfig
    home = _home_is_a_temp_folder
    done = _child(home, satconfig.DARWIN, "log", "200", OTO_SATELLITE_LOG_MAX_MB="0.002")
    assert done.returncode == 0 and done.stderr == "", done.stderr
    oto = home / ".oto-dock"
    assert sorted(p.name for p in oto.iterdir()) == [
        "satellite.log", "satellite.log.1", "satellite.log.2", "satellite.log.3"]
    assert "line 0199" in (oto / "satellite.log").read_text()
    # On Linux journald keeps the log: the lines go to stderr, no file is made.
    linux = home / "linux"
    linux.mkdir()
    done = _child(linux, satconfig.LINUX, "log", "1")
    assert "line 0000" in done.stderr and not (linux / ".oto-dock" / "satellite.log").exists()


def test_launchds_output_goes_to_a_file_the_program_keeps_small(_home_is_a_temp_folder):
    from satellite import __main__ as sat_main, config as satconfig
    home = _home_is_a_temp_folder
    err = home / ".oto-dock" / "satellite.err"
    err.parent.mkdir()
    err.write_bytes(b"x" * (sat_main.LAUNCHD_ERR_MAX_BYTES + 1))
    done = _child(home, satconfig.DARWIN, "output")
    assert done.returncode == 0 and done.stdout == "" and done.stderr == "", done
    assert err.read_text() == "to stdout\nto stderr\nfrom a native crash\n"
    assert (err.parent / "satellite.err.1").stat().st_size == sat_main.LAUNCHD_ERR_MAX_BYTES + 1
    # Under the size, the file is kept and grows.
    done = _child(home, satconfig.DARWIN, "output")
    assert err.read_text().count("to stdout") == 2


def test_a_log_that_cannot_open_keeps_stderr(_home_is_a_temp_folder):
    from satellite import config as satconfig
    home = _home_is_a_temp_folder
    folder = home / "a-folder-not-a-file"
    folder.mkdir()
    done = _child(home, satconfig.DARWIN, "log", "1", OTO_SATELLITE_LOG=str(folder))
    assert done.returncode == 0 and "line 0000" in done.stderr, done.stderr


def test_windows_keeps_its_console_beside_the_runners_file(_home_is_a_temp_folder):
    from satellite import config as satconfig
    home = _home_is_a_temp_folder
    log = home / "satellite.log"
    done = _child(home, satconfig.WINDOWS, "log", "1", OTO_SATELLITE_LOG=str(log))
    assert "line 0000" in done.stderr and "line 0000" in log.read_text()


def test_a_mac_program_in_a_terminal_prints_its_lines_there_too(_home_is_a_temp_folder):
    """Started by hand in a terminal, the Mac's program writes each line to
    the terminal as well as to satellite.log."""
    pty = pytest.importorskip("pty")
    from satellite import config as satconfig
    home = _home_is_a_temp_folder
    (home / ".oto-dock").mkdir()
    clean = {k: v for k, v in os.environ.items() if not k.startswith("OTO_SATELLITE_LOG")}
    terminal, child_side = pty.openpty()
    try:
        done = subprocess.run([sys.executable, "-c", _CHILD, satconfig.DARWIN, "log", "1"],
                              env={**clean, "HOME": str(home), "PYTHONPATH": str(_SATELLITE_PARENT)},
                              stdout=subprocess.PIPE, stderr=child_side, timeout=60)
        os.close(child_side)
        child_side = -1
        shown = b""
        while True:
            try:
                chunk = os.read(terminal, 4096)
            except OSError:
                break
            if not chunk:
                break
            shown += chunk
    finally:
        os.close(terminal)
        if child_side >= 0:
            os.close(child_side)
    assert done.returncode == 0
    assert b"line 0000" in shown
    assert "line 0000" in (home / ".oto-dock" / "satellite.log").read_text()

"""The installers' package step calls pip through the environment's own Python:
a script inside an environment names, on its first line, the folder the
environment was built in, and an update builds it in ``satellite.new`` and
renames that folder."""

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from .test_runner_script import _PWSH, needs_pwsh

_SATELLITE = Path(__file__).resolve().parents[1]
_INSTALL_SH = (_SATELLITE / "install.sh").read_text(encoding="utf-8")
_INSTALL_PS1 = (_SATELLITE / "install.ps1").read_text(encoding="utf-8")


def _package_step(text: str) -> str:
    """install.sh's package step, from the environment's creation to its
    last line."""
    start = text.index('if [ ! -d "$SATELLITE_DIR/venv" ]; then')
    end = text.index('ok "Python dependencies installed"')
    return text[start:end]


def _run_package_step(step: str, satellite_dir: Path) -> subprocess.CompletedProcess:
    script = "set -euo pipefail\nok() { :; }\nwarn() { echo \"$*\" >&2; }\n" + step
    env = {**os.environ, "SATELLITE_DIR": str(satellite_dir), "PYTHON_CMD": sys.executable,
           "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}
    return subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=300)


def test_the_installer_calls_pip_through_the_environments_python(tmp_path):
    """An environment built in one folder and renamed, as an update leaves
    it: the installer's package step still installs."""
    built = tmp_path / "satellite.new" / "venv"
    subprocess.run([sys.executable, "-m", "venv", str(built)], check=True, timeout=300)
    satellite_dir = tmp_path / "satellite"
    satellite_dir.mkdir()
    built.rename(satellite_dir / "venv")
    (satellite_dir / "requirements.txt").write_text("# the program's packages\n")
    done = _run_package_step(_package_step(_INSTALL_SH), satellite_dir)
    assert done.returncode == 0, done.stderr[-2000:]


def test_no_installer_calls_a_script_inside_the_environment():
    step = _package_step(_INSTALL_SH)
    assert "venv/bin/pip" not in step
    assert step.count('"$SATELLITE_DIR/venv/bin/python" -m pip install') == 2
    assert not re.search(r"pip\.exe|\$VenvPip", _INSTALL_PS1)
    assert len(re.findall(r"& \$VenvPy -m pip install", _INSTALL_PS1)) == 2


def test_the_installers_install_their_lists_by_hash_alone():
    """Each pip call installs one of the program's lists, every file checked
    against the hash the list names, and none upgrades pip."""
    for text, call in ((_package_step(_INSTALL_SH), '"$SATELLITE_DIR/venv/bin/python" -m pip install'),
                       (_INSTALL_PS1, "& $VenvPy -m pip install")):
        lines = [line for line in text.splitlines() if call in line]
        assert len(lines) == 2 and all("--require-hashes" in line and " -r " in line for line in lines), lines
        assert "--upgrade" not in text and " -U " not in text


def _stand_in_python(venv: Path, said: str) -> None:
    """An environment whose pip fails, printing `said` as its own lines."""
    (venv / "bin").mkdir(parents=True)
    python = venv / "bin" / "python"
    python.write_text(f"#!/bin/sh\nprintf '%s\\n' '{said}' >&2\nexit 1\n")
    python.chmod(0o755)


_NO_HEADERS = "      src/psutil/_psutil_common.c:9:10: fatal error: Python.h: No such file or directory"
_NO_INDEX = "ERROR: Could not find a version that satisfies the requirement psutil==5.9.8"


@pytest.mark.parametrize("os_type, said, sentence", [
    ("linux", _NO_HEADERS, "This computer must build some of OtoDock's packages, and it lacks Python's build "
                           "files. Run sudo apt install python3-dev, then run this command again."),
    ("linux", _NO_INDEX, "OtoDock's packages did not install. The lines above say why."),
    ("macos", _NO_HEADERS, "OtoDock's packages did not install. The lines above say why."),
])
def test_a_package_step_names_pythons_build_files_only_when_pip_missed_them(tmp_path, os_type, said, sentence):
    """The build sentence is said when pip's own lines named Python.h: a
    computer whose index did not answer builds nothing and is not sent to
    install Python's build files."""
    satellite_dir = tmp_path / "satellite"
    _stand_in_python(satellite_dir / "venv", said)
    (satellite_dir / "requirements.txt").write_text("psutil==5.9.8 --hash=sha256:" + "0" * 64 + "\n")
    script = ('set -euo pipefail\nok() { :; }\nwarn() { echo "$*" >&2; }\nerr() { echo "$*" >&2; }\n'
              + _package_step(_INSTALL_SH) + 'echo "the step went on"\n')
    env = {**os.environ, "SATELLITE_DIR": str(satellite_dir), "PYTHON_CMD": sys.executable, "OS_TYPE": os_type,
           "TMPDIR": str(tmp_path)}
    done = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)
    assert done.returncode == 1 and done.stderr.splitlines() == [said, sentence], done.stderr
    assert "the step went on" not in done.stdout
    assert [p.name for p in tmp_path.iterdir()] == ["satellite"]


def _install_ps1_function(name: str) -> str:
    match = re.search(rf"^function {name} \{{\n.*?^\}}\n", _INSTALL_PS1, re.S | re.M)
    assert match, name
    return match.group(0)


def test_each_failed_step_that_runs_an_installed_program_names_smart_app_control():
    """The environment's creation and its packages run programs the installer
    put there: each failure says so when Smart App Control is on, then stops."""
    failures = re.findall(r"if \(\$LASTEXITCODE -ne 0\) \{\n((?:.*\n)*?)\s*\}", _INSTALL_PS1)
    stops = [body for body in failures if "exit 1" in body]
    assert len(stops) == 2 and all("Test-SmartAppControl" in body for body in stops), failures


@needs_pwsh
@pytest.mark.parametrize("state, said", [("1", True), ("2", False), ("0", False), ("", False)])
def test_smart_app_control_is_named_only_when_it_is_on(state, said):
    script = ('function Err { param([string]$m) Write-Output "[ERROR] $m" }\n'
              'function Get-ItemProperty { if ($env:FAKE_STATE) { [pscustomobject]@{ '
              'VerifiedAndReputablePolicyState = [int]$env:FAKE_STATE } } }\n'
              + _install_ps1_function("Test-SmartAppControl") + "Test-SmartAppControl\n")
    done = subprocess.run([_PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                          env={**os.environ, "FAKE_STATE": state}, capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    sentence = "[ERROR] Smart App Control is on on this computer and may have blocked a program the installer needs."
    assert done.stdout.strip() == (sentence if said else "")


_BASELINE_PS1 = (_SATELLITE.parent / "scripts" / "install-baseline-tools.ps1").read_text(encoding="utf-8")


@needs_pwsh
def test_a_person_without_admin_rights_is_told_what_was_skipped():
    """The Windows baseline reads the Administrators group in whoami's list,
    a deny-only entry too, and names what it skipped in one sentence."""
    functions = "".join(re.search(rf"^function {name} \{{\n.*?^\}}\n", _BASELINE_PS1, re.S | re.M).group(0)
                        for name in ("Test-CanElevate", "Get-AdminSkipSentence"))
    script = (functions
              + "function whoami { $env:FAKE_GROUPS }\n"
              + '"admin " + (Test-CanElevate)\n'
              + "Get-AdminSkipSentence -Names @('Git', 'the GitHub command', 'Node.js')\n"
              + "Get-AdminSkipSentence -Names @('Git')\n")
    said = {}
    for groups in ("BUILTIN\\Administrators Alias S-1-5-32-544 Group used for deny only",
                   "BUILTIN\\Users Alias S-1-5-32-545 Mandatory group"):
        done = subprocess.run([_PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                              env={**os.environ, "FAKE_GROUPS": groups}, capture_output=True, text=True, timeout=120)
        assert done.returncode == 0, done.stderr
        said[groups.split()[0]] = done.stdout.strip().splitlines()
    assert said["BUILTIN\\Administrators"][0] == "admin True" and said["BUILTIN\\Users"][0] == "admin False"
    assert said["BUILTIN\\Users"][1:] == [
        "You are not an administrator of this computer, so Git, the GitHub command and Node.js were not installed. "
        "Claude Code and Codex need Node.js. Ask an administrator to install it, then run this command again.",
        "You are not an administrator of this computer, so Git was not installed. Ask an administrator to install "
        "it, then run this command again."]

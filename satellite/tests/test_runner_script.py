"""The Windows runner (``runner.ps1``), run as the task runs it: the shipped
file under PowerShell in a temp OtoDock folder, with a stand-in
``python.exe`` where the script looks for it. The stand-in follows one line
of a plan per start and writes what it was started with.

The run proves the parse, the loop, the counts and the order. The calls only
Windows has (the task, ``cmd.exe``'s removal in ``Invoke-DirSwap``) and the
folder a process works in, which Linux renames freely, stay the rig's."""

import glob
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_SATELLITE = Path(__file__).resolve().parents[1]
_RUNNER = _SATELLITE / "runner.ps1"
_GIVE_UP = "times soon after its start, so it is not started again until the next sign-in."


def _pwsh() -> str | None:
    """The gate's own PowerShell (``~/tools/pwsh/<version>/pwsh``), else one
    on the PATH."""
    try:
        import pwd
        home = pwd.getpwuid(os.getuid()).pw_dir
    except (ImportError, KeyError):
        home = ""
    found = sorted(glob.glob(os.path.join(home, "tools", "pwsh", "*", "pwsh"))) if home else []
    return found[-1] if found else shutil.which("pwsh")


_PWSH = _pwsh()
needs_pwsh = pytest.mark.skipif(
    _PWSH is None or sys.platform == "win32",
    reason="PowerShell is not installed" if _PWSH is None else "the stand-in program is a POSIX shell script",
)

# One line of the plan per start: "<seconds it runs> <exit code> [steps]".
# A start past the plan's end exits 0, so every run of the runner ends.
_STAND_IN = """#!/bin/sh
oto='{oto}'
here=$(dirname "$0")
n=$(( $(cat "$oto/count" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$oto/count"
marker=-
[ -e "$oto/.rollback-pending" ] && marker=R
echo "$n $(cat "$here/../../TREE") $(basename "$0") $marker $(date +%s.%N) $*" >> "$oto/starts"
set -- $(sed -n "${{n}}p" "$oto/plan") 0 0
ran=$1; code=$2; shift 2
for step in "$@"; do
  case "$step" in
    stage) cp -r "$oto/../trees/new" "$oto/satellite.new"; echo 2.1.0 > "$oto/.update-pending" ;;
    rollback) echo 2.0.0 > "$oto/.rollback-pending"; echo 2 > "$oto/.update_in_progress" ;;
    hold-new) mkdir -p "$oto/satellite.new/held"; touch "$oto/satellite.new/held/f"; chmod 555 "$oto/satellite.new/held" ;;
    free-new) chmod 755 "$oto/satellite.new/held" ;;
    hold-scripts) rm -f "$here/OtoDockSatellite.exe"; chmod 555 "$here" ;;
  esac
done
sleep "$ran"
exit "$code"
"""


def _tree(root: Path, name: str, oto: Path) -> Path:
    (root / "venv" / "Scripts").mkdir(parents=True)
    (root / "TREE").write_text(name)
    python = root / "venv" / "Scripts" / "python.exe"
    python.write_text(_STAND_IN.format(oto=oto))
    python.chmod(0o755)
    return root


@pytest.fixture
def install(tmp_path):
    """A temp OtoDock folder with the shipped runner in its satellite tree,
    and a second tree the stand-in stages as an update."""
    oto = tmp_path / "OtoDock"
    _tree(oto / "satellite", "old", oto)
    shutil.copy(_RUNNER, oto / "satellite" / "runner.ps1")
    _tree(tmp_path / "trees" / "new", "new", oto)
    yield oto
    for held in (oto / "satellite.new" / "held", oto / "satellite" / "venv" / "Scripts"):
        if held.exists():
            held.chmod(0o755)


def _run(oto: Path, plan: list[str], **params: str) -> tuple[subprocess.CompletedProcess, list[list[str]]]:
    """The runner with small counts. The task passes none: the defaults are
    600 s, 10, 30 and 60 s, five quick deaths and 12 swap tries."""
    (oto / "plan").write_text("\n".join(plan) + "\n")
    env = {**os.environ, "POWERSHELL_TELEMETRY_OPTOUT": "1", "POWERSHELL_UPDATECHECK": "Off"}
    counts = {"QuickExitS": "2", "PausesS": "0,0,0", "SwapTries": "2", **params}
    done = subprocess.run(
        [_PWSH, "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(oto / "satellite" / "runner.ps1"),
         *[arg for name, value in counts.items() for arg in (f"-{name}", value)]],
        cwd=oto, env=env, capture_output=True, text=True, timeout=180)
    starts_file = oto / "starts"
    starts = [line.split() for line in starts_file.read_text().splitlines()] if starts_file.exists() else []
    return done, starts


def _runner_log(oto: Path) -> str:
    log = oto / "runner.log"
    return log.read_text() if log.exists() else ""


@needs_pwsh
def test_five_quick_deaths_end_the_runner_with_one_line(install):
    done, starts = _run(install, ["0 1"] * 7, PausesS="0.2,0.4,0.6")
    assert len(starts) == 5, done.stdout[-2000:] + done.stderr[-2000:]
    assert done.returncode == 1
    assert _runner_log(install).count(_GIVE_UP) == 1
    times = [float(s[4]) for s in starts]
    gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
    assert all(gap >= pause for gap, pause in zip(gaps, [0.2, 0.4, 0.6, 0.6], strict=True)), gaps


@needs_pwsh
def test_a_long_run_resets_the_count(install):
    done, starts = _run(install, ["0 1"] * 4 + ["3 1"] + ["0 1"] * 4 + ["0 0"])
    assert len(starts) == 10, done.stdout[-2000:] + done.stderr[-2000:]
    assert done.returncode == 0
    assert _GIVE_UP not in _runner_log(install)


@needs_pwsh
def test_a_clean_exit_ends_the_runner(install):
    """Exit 2 is started again, exit 0 ends the runner."""
    done, starts = _run(install, ["0 2", "0 0", "0 1"])
    assert [s[0] for s in starts] == ["1", "2"], done.stdout[-2000:] + done.stderr[-2000:]
    assert done.returncode == 0


@needs_pwsh
def test_a_staged_update_is_swapped_inside_the_loop(install):
    done, starts = _run(install, ["0 1 stage", "0 0"])
    assert [s[1] for s in starts] == ["old", "new"], done.stdout[-2000:] + done.stderr[-2000:]
    assert not (install / ".update-pending").exists()
    assert (install / "satellite.previous" / "TREE").read_text() == "old"


@needs_pwsh
def test_the_swap_section_runs_before_each_start(install):
    """An update staged by the first start, a rollback asked by the second:
    the third start runs the build from before the update."""
    done, starts = _run(install, ["0 1 stage", "0 1 rollback", "0 0"])
    assert [s[1] for s in starts] == ["old", "new", "old"], done.stdout[-2000:] + done.stderr[-2000:]
    for marker in (".update-pending", ".rollback-pending", ".update_in_progress"):
        assert not (install / marker).exists()


@needs_pwsh
def test_a_failed_rollback_swap_keeps_its_marker_and_is_tried_again(install):
    """The rollback's swap fails while satellite.new cannot be removed: the
    broken build starts again with both markers kept, and the next pass
    rolls back."""
    done, starts = _run(install, ["0 1 stage", "0 1 rollback hold-new", "0 1 free-new", "0 0"])
    assert [(s[1], s[3]) for s in starts] == [("old", "-"), ("new", "-"), ("new", "R"), ("old", "-")], (
        done.stdout[-2000:] + done.stderr[-2000:])
    assert "rollback swap FAILED" in _runner_log(install)
    assert not (install / ".update_in_progress").exists()


@needs_pwsh
def test_each_pass_starts_in_the_install_folder_with_stop(install):
    """A branded copy that fails on the second pass falls back to python.exe,
    which only a terminating error reaches: the launch of the first pass
    left 'Continue' set."""
    done, starts = _run(install, ["0 1 hold-scripts", "0 0"])
    assert [s[2] for s in starts] == ["OtoDockSatellite.exe", "python.exe"], done.stdout[-2000:] + done.stderr[-2000:]
    assert done.returncode == 0
    loop = _code_only(_RUNNER.read_text(encoding="utf-8")).split("while ($true) {", 1)[1]
    head = [line.strip() for line in loop.splitlines() if line.strip()][:3]
    assert head == ["Set-Location $OtoDir", "$ErrorActionPreference = ''", "Invoke-PendingSwap"]
    assert "$ErrorActionPreference = 'Stop'" in _RUNNER.read_text(encoding="utf-8").split("while ($true) {", 1)[1]


def _code_only(text: str) -> str:
    """The script's code: comments removed, every string emptied."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "#":
            while i < n and text[i] != "\n":
                i += 1
        elif c == "'":
            i += 1
            while i < n and not (text[i] == "'" and text[i + 1:i + 2] != "'"):
                i += 2 if text[i] == "'" else 1
            out.append("''")
            i += 1
        elif c == '"':
            i += 1
            while i < n and text[i] != '"':
                i += 2 if text[i] == "`" else 1
            out.append('""')
            i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _opening(code: str, close: int) -> int:
    depth = 0
    for j in range(close, -1, -1):
        depth += {")": 1, "(": -1}.get(code[j], 0)
        if depth == 0:
            return j
    return -1


_WINDOWS_SCRIPTS = (_RUNNER, _SATELLITE / "install.ps1", _SATELLITE.parent / "scripts" / "install-baseline-tools.ps1")


@pytest.mark.parametrize("script", _WINDOWS_SCRIPTS, ids=lambda p: p.name)
def test_the_windows_scripts_speak_powershell_5(script):
    """Windows runs the runner and both installers under Windows PowerShell
    5.1: nothing only PowerShell 7 reads, and no .Count or .Length on a value
    that may be one object or nothing (strict mode in 5.1 refuses that). The
    file is ASCII: 5.1 reads a file with no byte order mark in the computer's
    code page."""
    script.read_bytes().decode("ascii")
    code = _code_only(script.read_text(encoding="utf-8"))
    forbidden = {
        "?? ??= ?. ?[ and the ternary": r"(?<!\$)\?",
        "&& and || between pipelines": r"&&|\|\|",
        "ForEach-Object -Parallel": r"(?i)-Parallel\b",
        "the $Is variables": r"(?i)\$Is(Windows|Linux|MacOS|CoreCLR)\b",
    }
    for name, pattern in forbidden.items():
        assert not re.search(pattern, code), name
    for m in re.finditer(r"\.(Count|Length)\b", code):
        before = code[:m.start()]
        if before.endswith(")"):
            start = _opening(code, m.start() - 1)
            ok = code[:start].endswith("@") or code[:start].endswith("[System.IO.FileInfo]::new")
        else:
            name = re.search(r"\$(\w+)$", before)
            ok = bool(name) and set(re.findall(rf"\${name.group(1)}\s*=\s*(\S\S)", code)) == {"@("}
        assert ok, code[max(0, m.start() - 60):m.end()]


def test_no_two_runner_variables_differ_by_case():
    """PowerShell reads $QuickExitS and $quickExits as one variable."""
    spellings: dict[str, set[str]] = {}
    for name in re.findall(r"\$(?:\w+:)?(\w+)", _code_only(_RUNNER.read_text(encoding="utf-8"))):
        spellings.setdefault(name.lower(), set()).add(name)
    assert not {key: names for key, names in spellings.items() if len(names) > 1}

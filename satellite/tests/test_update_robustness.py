"""Auto-update robustness.

`_reap_own_children_before_restart` (lifecycle_update) kills the satellite's child
tree before an update-restart exit, so no orphaned hook/CLI child keeps a
handle on ``satellite\\`` and blocks runner.ps1's swap (the silent "updates but
stays on the old version forever" loop). `_finalize_post_update_state`
(ws_client) is version-aware: it declares an update "finalized" ONLY when the
running version matches the marker's target, otherwise it surfaces the failed
swap instead of looping. `_check_post_update_state` (__main__) is the boot-time
crash-loop rollback guard.
"""

import re
from pathlib import Path

import pytest

from satellite import __main__ as sat_main
from satellite.transport import lifecycle_update

_REAL_EXIT_INSTALL = lifecycle_update.install_exit_packages

# --- child reap (the actual swap-unlock fix) -------------------------------

def test_reap_never_raises_on_error(monkeypatch):
    def boom(pid):
        raise RuntimeError("psutil exploded")
    monkeypatch.setattr("satellite.config.snapshot_descendants", boom)
    # Runs right before os._exit — a raise must NEVER derail the exit path.
    lifecycle_update._reap_own_children_before_restart()


def test_reap_noop_when_no_children(monkeypatch):
    reaped = {}
    monkeypatch.setattr("satellite.config.snapshot_descendants", lambda pid: [])
    monkeypatch.setattr(
        "satellite.config.reap_descendants",
        lambda procs, timeout=5.0: reaped.setdefault("called", True),
    )
    lifecycle_update._reap_own_children_before_restart()
    assert "called" not in reaped  # empty snapshot → reap skipped


def test_reap_reaps_snapshotted_children(monkeypatch):
    sentinel = [object(), object()]
    seen = {}
    monkeypatch.setattr("satellite.config.snapshot_descendants", lambda pid: sentinel)
    monkeypatch.setattr(
        "satellite.config.reap_descendants",
        lambda procs, timeout=5.0: seen.update(procs=procs, timeout=timeout),
    )
    lifecycle_update._reap_own_children_before_restart()
    assert seen["procs"] is sentinel
    assert seen["timeout"] == 5.0


# --- version-aware finalize ------------------------------------------------

def _marker(oto: Path, *, target: str, prev: str = "0.5.27", attempts: int = 1):
    (oto / ".update_in_progress").write_text(f"{prev}\n{target}\n{attempts}\n")


def test_finalize_success_when_version_matches(tmp_path):
    _marker(tmp_path, target="0.5.31")
    (tmp_path / "satellite.previous").mkdir()
    (tmp_path / ".update-failed").write_text("stale crumb from a prior failure")

    lifecycle_update._finalize_post_update_state(tmp_path, "0.5.31")

    assert not (tmp_path / ".update_in_progress").exists()   # finalized
    assert not (tmp_path / "satellite.previous").exists()    # rollback copy dropped
    assert not (tmp_path / ".update-failed").exists()        # prior crumb cleared
    assert (tmp_path / ".last_successful_boot").exists()
    # The stamp records the running VERSION on line 1 — the boot guard's
    # clock-independent success signal.
    assert (tmp_path / ".last_successful_boot").read_text().splitlines()[0] == "0.5.31"


def test_finalize_surfaces_failed_swap_on_version_mismatch(tmp_path):
    _marker(tmp_path, target="0.5.31")                # aimed for 0.5.31 …
    (tmp_path / "satellite.previous").mkdir()

    lifecycle_update._finalize_post_update_state(tmp_path, "0.5.27")   # … but still 0.5.27

    assert not (tmp_path / ".update_in_progress").exists()   # marker cleared (no pointless rollback)
    assert (tmp_path / ".update-failed").exists()            # loud breadcrumb written
    crumb = (tmp_path / ".update-failed").read_text().splitlines()
    assert crumb[0] == "0.5.27" and crumb[1] == "0.5.31"
    assert (tmp_path / "satellite.previous").exists()        # rollback copy KEPT
    assert (tmp_path / ".last_successful_boot").exists()


def test_finalize_no_marker_is_clean_boot(tmp_path):
    (tmp_path / "satellite.previous").mkdir()  # a stale leftover from a past update
    lifecycle_update._finalize_post_update_state(tmp_path, "0.5.31")
    assert (tmp_path / ".last_successful_boot").exists()
    assert not (tmp_path / "satellite.previous").exists()   # cleaned on a normal boot
    assert not (tmp_path / ".update-failed").exists()


# --- boot-guard crash-loop rollback (__main__._check_post_update_state) -----

def test_boot_guard_rollback_swaps_and_relaunches(tmp_path, monkeypatch):
    """attempts>=2 without ever authing → roll back: swap satellite.previous
    onto satellite, drop the marker, exit(0). Exercises the REAL config helpers
    (force_rmtree / atomic_replace / relaunch_self) deliberately — they were
    called here but never imported into __main__, so every rollback branch
    NameError'd. Forces the Unix path (relaunch_self is a no-op on Linux)."""
    monkeypatch.setattr(sat_main.satconfig, "HOST", sat_main.satconfig.ROWS[sat_main.satconfig.LINUX])
    (tmp_path / "satellite").mkdir()
    prev = tmp_path / "satellite.previous"
    prev.mkdir()
    (prev / "VERSION").write_text("rolled-back")             # proves the swap ran
    (tmp_path / ".update_in_progress").write_text("0.5.27\n0.5.64\n2\n")  # attempts=2
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: tmp_path)

    with pytest.raises(SystemExit) as exc:
        sat_main._check_post_update_state()
    assert exc.value.code == 0

    assert not prev.exists()                                 # previous swapped away
    assert (tmp_path / "satellite" / "VERSION").read_text() == "rolled-back"
    assert not (tmp_path / ".update_in_progress").exists()   # marker cleared


def test_boot_guard_increments_attempts_before_giving_up(tmp_path, monkeypatch):
    """attempts<2 → no rollback yet; just bump the counter and let the new code
    try to auth. (Guards the other side of the >=2 branch.)"""
    monkeypatch.setattr(sat_main.satconfig, "HOST", sat_main.satconfig.ROWS[sat_main.satconfig.LINUX])
    (tmp_path / "satellite").mkdir()
    (tmp_path / "satellite.previous").mkdir()
    (tmp_path / ".update_in_progress").write_text("0.5.27\n0.5.64\n0\n")  # attempts=0
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: tmp_path)

    sat_main._check_post_update_state()                      # returns, no exit

    assert (tmp_path / "satellite.previous").exists()        # NOT rolled back
    body = (tmp_path / ".update_in_progress").read_text().split("\n")
    assert body[2] == "1"                                    # counter incremented


# --- Fix A: the guard must be reachable on a broken update -------------------

def test_main_top_level_imports_stay_leaf_only():
    """The boot guard runs from main() BEFORE the heavy subpackage imports
    (which live in _main). That only protects against an import-crash if
    __main__ imports nothing heavier than `.config` at MODULE TOP — a
    `from .transport… import` up there would crash before the guard runs and
    re-brick the exact way the subpackage split did. Enforce it via AST so the
    invariant can't silently rot on a future 'tidy the imports' refactor."""
    import ast
    from pathlib import Path as _P

    tree = ast.parse(_P(sat_main.__file__).read_text())
    heavy = {"transport", "sessions", "terminal", "host", "_vendored"}
    offenders = [
        ast.dump(n)
        for n in tree.body  # module level only — function-local imports are nested
        if isinstance(n, ast.ImportFrom) and (n.module or "").split(".")[0] in heavy
    ]
    assert not offenders, f"heavy subpackage import at __main__ module top: {offenders}"


def test_main_does_not_bind_heavy_classes_at_module_scope():
    """Companion to the AST check: the deferred classes must not leak back as
    __main__ module attributes (which would mean a module-top import sneaked
    in)."""
    for name in (
        "LocalTunnelServer", "LocalControlServer", "SessionManager", "SatelliteWSClient",
    ):
        assert not hasattr(sat_main, name), f"{name} leaked to __main__ module scope"


# --- Fix B: rollback must restore a RUNNABLE tree (carry the venv) -----------

def test_boot_guard_rollback_carries_venv_into_previous(tmp_path, monkeypatch):
    """The reuse-venv update path MOVES the venv into the new build, leaving
    satellite.previous venv-less. On rollback the guard must carry the venv back
    from the crash-looping build, else the restored code has no interpreter and
    systemd's ExecStart dies 203/EXEC (the second bug that re-bricked the box)."""
    monkeypatch.setattr(sat_main.satconfig, "HOST", sat_main.satconfig.ROWS[sat_main.satconfig.LINUX])
    sat = tmp_path / "satellite"
    sat.mkdir()
    (sat / "VERSION").write_text("broken-new")
    venv = sat / "venv"                       # the ONLY venv lives in the broken build
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n")
    prev = tmp_path / "satellite.previous"
    prev.mkdir()
    (prev / "VERSION").write_text("old-good")  # ...and prev has NO venv
    (tmp_path / ".update_in_progress").write_text("0.5.64\n0.5.67\n2\n")  # attempts=2
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: tmp_path)

    with pytest.raises(SystemExit) as exc:
        sat_main._check_post_update_state()
    assert exc.value.code == 0

    restored = tmp_path / "satellite"
    assert (restored / "VERSION").read_text() == "old-good"          # prev swapped in
    assert (restored / "venv" / "pyvenv.cfg").exists()               # venv CARRIED back
    assert not prev.exists()                                         # previous consumed
    assert not (tmp_path / ".update_in_progress").exists()           # marker cleared


def test_boot_guard_keeps_marker_when_rollback_swap_fails(tmp_path, monkeypatch):
    """A failed rollback swap must NOT clear the marker or relaunch — otherwise
    the next boot sees no marker and silently crash-loops the broken build. The
    failure has to retry, not give up quietly."""
    monkeypatch.setattr(sat_main.satconfig, "HOST", sat_main.satconfig.ROWS[sat_main.satconfig.LINUX])
    (tmp_path / "satellite").mkdir()
    (tmp_path / "satellite.previous").mkdir()
    (tmp_path / ".update_in_progress").write_text("0.5.64\n0.5.67\n2\n")
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: tmp_path)

    def boom(*a, **k):
        raise OSError("swap blocked")
    monkeypatch.setattr(sat_main, "atomic_replace", boom)

    sat_main._check_post_update_state()                      # returns, NO SystemExit

    assert (tmp_path / ".update_in_progress").exists()       # marker PRESERVED for retry
    assert (tmp_path / ".update_in_progress").read_text().split("\n")[2] == "2"


def test_boot_guard_loud_when_no_previous_to_roll_back_to(tmp_path, monkeypatch):
    """attempts>=2 but satellite.previous is gone (e.g. a prior successful update
    dropped it) → fail loud + KEEP the marker; do not relaunch into the broken
    build pretending success."""
    monkeypatch.setattr(sat_main.satconfig, "HOST", sat_main.satconfig.ROWS[sat_main.satconfig.LINUX])
    (tmp_path / "satellite").mkdir()
    # NO satellite.previous on disk
    (tmp_path / ".update_in_progress").write_text("0.5.64\n0.5.67\n2\n")
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: tmp_path)

    sat_main._check_post_update_state()                      # returns, NO exit/relaunch

    assert (tmp_path / ".update_in_progress").exists()       # marker kept (loud, not silent)


# --- stale-marker detection is VERSION-based, not clock-based ----------------

def test_boot_guard_stale_marker_cleared_when_target_already_authed(tmp_path, monkeypatch):
    """If .last_successful_boot records the marker's TARGET version, the new code
    already authed → the marker is stale (finalize's unlink must have failed).
    Clean it up + drop satellite.previous; never roll back working code — even
    with a high attempt count (the version signal wins over the counter)."""
    monkeypatch.setattr(sat_main.satconfig, "HOST", sat_main.satconfig.ROWS[sat_main.satconfig.LINUX])
    (tmp_path / "satellite").mkdir()
    prev = tmp_path / "satellite.previous"
    prev.mkdir()
    (tmp_path / ".update_in_progress").write_text("0.5.66\n0.5.68\n2\n")  # attempts=2
    (tmp_path / ".last_successful_boot").write_text("0.5.68\n1750000000.0\n")  # target authed
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: tmp_path)

    sat_main._check_post_update_state()                      # returns, NO rollback

    assert not (tmp_path / ".update_in_progress").exists()   # stale marker cleared
    assert not prev.exists()                                 # rollback copy dropped
    assert (tmp_path / "satellite").exists()                 # current tree untouched


def test_boot_guard_stale_check_is_clock_independent(tmp_path, monkeypatch):
    """The whole point of the version check: a .last_successful_boot with a
    NEWER mtime than the marker must NOT look stale on its own — only a VERSION
    match does. This is the backward-clock-jump shape (CMOS reset / NTP step /
    VM snapshot) that the old mtime comparison misread, dropping a LIVE update's
    rollback copy. Here the stamp is a DIFFERENT version but far-future mtime."""
    import os
    import time as _t
    monkeypatch.setattr(sat_main.satconfig, "HOST", sat_main.satconfig.ROWS[sat_main.satconfig.LINUX])
    (tmp_path / "satellite").mkdir()
    (tmp_path / "satellite.previous").mkdir()
    marker = tmp_path / ".update_in_progress"
    marker.write_text("0.5.66\n0.5.68\n0\n")                 # in-flight update to 0.5.68
    last_ok = tmp_path / ".last_successful_boot"
    last_ok.write_text("0.5.66\n1750000000.0\n")             # OLD version on line 1...
    future = _t.time() + 100_000
    os.utime(last_ok, (future, future))                      # ...but a far-FUTURE mtime
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: tmp_path)

    sat_main._check_post_update_state()                      # must NOT treat as stale

    assert marker.exists()                                   # rollback path preserved
    assert (tmp_path / "satellite.previous").exists()        # copy NOT dropped
    assert marker.read_text().split("\n")[2] == "1"          # fell through to increment


def test_boot_guard_legacy_timestamp_stamp_is_not_stale(tmp_path, monkeypatch):
    """A pre-0.5.68 .last_successful_boot is a bare timestamp (no version on
    line 1), so it never matches a target version → the guard safely falls
    through to the attempts path. Backward compatible across the upgrade."""
    monkeypatch.setattr(sat_main.satconfig, "HOST", sat_main.satconfig.ROWS[sat_main.satconfig.LINUX])
    (tmp_path / "satellite").mkdir()
    (tmp_path / "satellite.previous").mkdir()
    (tmp_path / ".update_in_progress").write_text("0.5.66\n0.5.68\n0\n")
    (tmp_path / ".last_successful_boot").write_text("1750000000.123")  # legacy bare ts
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: tmp_path)

    sat_main._check_post_update_state()                      # not stale → increment

    assert (tmp_path / ".update_in_progress").exists()
    assert (tmp_path / ".update_in_progress").read_text().split("\n")[2] == "1"


# --- the program's lists -------------------------------------------------------

_SATELLITE_DIR = Path(__file__).resolve().parents[1]


def _requirements(text: str) -> list[str]:
    """The list's requirements, each with its continuation lines joined."""
    joined = re.sub(r"\\\n\s*", " ", text)
    return [line.strip() for line in joined.splitlines() if line.strip() and not line.lstrip().startswith("#")]


@pytest.mark.parametrize("name", ["requirements.txt", "requirements-exit.txt"])
def test_every_package_of_the_program_names_its_hash(name):
    """A pip call with these lists installs only the files whose SHA-256 the
    list names, and the old updater, which reads the same file, does too."""
    text = (_SATELLITE_DIR / name).read_text()
    assert "--only-binary" not in text
    requirements = _requirements(text)
    assert requirements
    for line in requirements:
        assert re.match(r"[A-Za-z0-9_.\-]+==[^\s;]+(\s*;[^-]+)?\s+--hash=sha256:", line), line
        hashes = re.findall(r"--hash=(\S+)", line)
        assert hashes and all(re.fullmatch(r"sha256:[0-9a-f]{64}", h) for h in hashes), line


# --- the credential exit's packages, best effort ------------------------------

def test_the_exits_packages_install_from_wheels_alone_and_a_failure_keeps_the_update(tmp_path, monkeypatch):
    """A host with no wheel for one of the exit's packages (cryptography on
    a 32-bit ARM without piwheels) keeps the update: the install fails fast
    (wheels only, no compiler run), is said once and raises nothing, and the
    satellite then runs no exit."""
    (tmp_path / "requirements-exit.txt").write_text("cryptography==50.0.2\n")
    calls: list[list[str]] = []

    def failing(argv, bound, *, check=True, no_stdin=False):
        calls.append(list(argv))
        assert no_stdin and not check and bound == lifecycle_update.EXIT_PACKAGES_BOUND_S
        return 1
    monkeypatch.setattr(lifecycle_update, "_run_step", failing)
    assert lifecycle_update.install_exit_packages("/v/bin/python", tmp_path) is False
    argv = calls[-1]
    assert argv[:4] == ["/v/bin/python", "-m", "pip", "install"]
    assert "--only-binary" in argv and argv[argv.index("--only-binary") + 1] == ":all:" and "--no-input" in argv
    assert "--require-hashes" in argv
    assert argv[-1] == str(tmp_path / "requirements-exit.txt")

    def raising(argv, bound, **_kw):
        raise lifecycle_update.StepFailed("past its bound")
    monkeypatch.setattr(lifecycle_update, "_run_step", raising)
    assert lifecycle_update.install_exit_packages("/v/bin/python", tmp_path) is False

    monkeypatch.setattr(lifecycle_update, "_run_step", lambda argv, bound, **_kw: 0)
    assert lifecycle_update.install_exit_packages("/v/bin/python", tmp_path) is True
    # A satellite package that carries no such file has nothing to install.
    assert lifecycle_update.install_exit_packages("/v/bin/python", tmp_path / "none") is True


@pytest.mark.asyncio
@pytest.mark.parametrize("filtered", [True, False])
@pytest.mark.parametrize("installed", [True, False])
async def test_the_update_installs_the_exits_lock_into_the_swapped_venv_and_restarts_either_way(
        tmp_path, monkeypatch, request, installed, filtered):
    """The update (the Unix path, both lists unchanged so the venv is kept)
    installs the exit's lock into the kept venv before the swap, from
    the new tree's list, and a failed install still ends in the restart: the
    machine then runs no exit. A Python with no tar filter unpacks it too."""
    if not filtered:
        request.getfixturevalue("python_without_tar_filter")
    import base64
    import hashlib
    import io
    import tarfile

    from satellite import config as satconfig
    oto = tmp_path / ".oto-dock"
    (oto / "satellite" / "venv" / "bin").mkdir(parents=True)
    (oto / "satellite" / "requirements.txt").write_text("psutil==7.0.0\n")
    (oto / "satellite" / "requirements-exit.txt").write_text("cryptography==50.0.2\n")
    files = {"requirements.txt": b"psutil==7.0.0\n", "requirements-exit.txt": b"cryptography==50.0.2\n",
             "satellite/__init__.py": b""}
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    raw = packed.getvalue()
    monkeypatch.setattr(lifecycle_update, "otodock_dir", lambda: oto)
    monkeypatch.setattr(satconfig, "HOST", satconfig.HOST.__class__(**{**satconfig.HOST.__dict__,
                                                                         "locks_running_files": False}))
    calls: list[tuple[str, Path]] = []

    def install(python, folder):
        calls.append((python, folder))
        assert (folder / "requirements-exit.txt").is_file()
        return installed
    monkeypatch.setattr(lifecycle_update, "install_exit_packages", install)
    relaunched: list[int] = []
    monkeypatch.setattr(lifecycle_update, "relaunch_self", lambda: relaunched.append(1))
    monkeypatch.setattr(lifecycle_update, "_reap_own_children_before_restart", lambda: None)

    async def no_wait(_s):
        return None
    monkeypatch.setattr(lifecycle_update.asyncio, "sleep", no_wait)
    with pytest.raises(SystemExit):
        await lifecycle_update._self_update_and_restart({
            "target_version": "0.5.175", "previous_version": "0.5.174",
            "tarball_b64": base64.b64encode(raw).decode(), "expected_sha256": hashlib.sha256(raw).hexdigest()})
    assert calls == [(str(lifecycle_update.venv_exe(oto / "satellite" / "venv", "python")), oto / "satellite.new")]
    assert relaunched == [1] and (oto / "satellite.previous").is_dir()
    assert (oto / "satellite" / "venv").is_dir() and not (oto / "satellite.previous" / "venv").exists()


# --- the one-time relaunch task (Windows) ------------------------------------

def test_the_one_time_task_starts_on_battery(monkeypatch):
    """The relaunch after an update or a roll back, and the uninstall, run
    from a one-time task: registered with no settings, Windows refuses its
    start on battery and never makes a missed start up, so a laptop's
    program stays off. It gets the main task's three settings."""
    from satellite import config as satconfig

    commands: list[str] = []

    def run(argv, **_kw):
        commands.append(argv[-1])

        class _Done:
            returncode, stdout, stderr = 0, "", ""
        return _Done()
    monkeypatch.setattr(satconfig.subprocess, "run", run)
    assert satconfig.windows_schedule_oneshot("OtoDockSatelliteRelaunch", "schtasks.exe",
                                              "/Run /TN OtoDockSatellite", delay_s=30) == (True, "")
    ps = commands[0]
    assert ("$s=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries"
            " -DontStopIfGoingOnBatteries -StartWhenAvailable;") in ps
    assert "-Trigger $t -Action $a -Settings $s -Force" in ps


# --- the update beside the program --------------------------------------------

def _payload(files: dict[str, bytes]) -> dict:
    import base64
    import hashlib
    import io
    import tarfile
    packed = io.BytesIO()
    with tarfile.open(fileobj=packed, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    raw = packed.getvalue()
    return {"target_version": "0.5.300", "previous_version": "0.5.200",
            "tarball_b64": base64.b64encode(raw).decode(), "expected_sha256": hashlib.sha256(raw).hexdigest()}


_NEW_TREE = {"requirements.txt": b"psutil==7.1.0\n", "requirements-exit.txt": b"cryptography==50.0.2\n",
             "satellite/__init__.py": b"", "new-tree": b"new"}


@pytest.fixture
def update_rig(tmp_path, monkeypatch):
    """A running tree under the test's home (its requirements differ from the
    package's, so the update builds a new environment), each step recorded:
    the unpack, the child processes (``_run_step``), the exit's packages, the
    swap or the stage, the relaunch and the reap. A step's hook may inspect
    or fail the moment it runs."""
    from types import SimpleNamespace

    from satellite import config as satconfig
    oto = tmp_path / ".oto-dock"
    (oto / "satellite" / "venv" / "bin").mkdir(parents=True)
    (oto / "satellite" / "requirements.txt").write_text("psutil==7.0.0\n")
    (oto / "satellite" / "old-tree").write_text("old")
    rig = SimpleNamespace(oto=oto, events=[], hooks={}, argvs=[])
    monkeypatch.setattr(lifecycle_update, "otodock_dir", lambda: oto)
    monkeypatch.setattr(sat_main, "otodock_dir", lambda: oto)
    real_unpack = lifecycle_update.auth_paths.unpack_tarball

    def unpack(tar, dest, **kw):
        rig.events.append("unpack" + ("" if kw == {"program": True} else f" {kw}"))
        return real_unpack(tar, dest, **kw)
    monkeypatch.setattr(lifecycle_update.auth_paths, "unpack_tarball", unpack)

    def run_step(argv, bound, *, check=True, no_stdin=False):
        kind = "venv" if "venv" in argv else "pip-upgrade" if "--upgrade" in argv else "pip"
        rig.events.append(kind)
        rig.argvs.append(list(argv))
        if kind == "venv":
            Path(argv[-1]).mkdir(parents=True)
        hook = rig.hooks.get(kind)
        if hook is not None:
            hook()
        return 0
    monkeypatch.setattr(lifecycle_update, "_run_step", run_step)
    monkeypatch.setattr(lifecycle_update, "install_exit_packages",
                        lambda python, folder: rig.events.append("exit-packages") or True)
    real_swap = lifecycle_update._swap_new_tree

    def swap(oto_dir, *, reuse_venv):
        rig.events.append("swap" + ("+marker" if (oto_dir / ".update_in_progress").exists() else ""))
        return real_swap(oto_dir, reuse_venv=reuse_venv)
    monkeypatch.setattr(lifecycle_update, "_swap_new_tree", swap)
    monkeypatch.setattr(lifecycle_update, "relaunch_self", lambda: rig.events.append("relaunch"))
    monkeypatch.setattr(lifecycle_update, "_reap_own_children_before_restart", lambda: rig.events.append("reap"))

    def _exit(code):
        rig.events.append("exit")
        raise SystemExit(code)
    monkeypatch.setattr(lifecycle_update.os, "_exit", _exit)

    async def no_wait(_s):
        return None
    monkeypatch.setattr(lifecycle_update.asyncio, "sleep", no_wait)
    rig.host = lambda row: monkeypatch.setattr(satconfig, "HOST", satconfig.ROWS[row])
    rig.host(satconfig.LINUX)
    return rig


@pytest.mark.asyncio
async def test_the_update_runs_beside_the_loop(update_rig):
    """pip works in a worker thread: the loop goes on meanwhile, so the
    program's log, its local terminal and its tray answer."""
    import asyncio
    import threading
    loop_ran = threading.Event()
    update_rig.hooks["pip"] = lambda: (_ for _ in ()).throw(AssertionError("the loop stood still")) \
        if not loop_ran.wait(5) else None

    async def ticker():
        for _ in range(3):
            await asyncio.sleep(0)
            await asyncio.sleep(0.01)
        loop_ran.set()
    tick = asyncio.ensure_future(ticker())
    # Awaited as it is, never through a task of its own: a task's SystemExit
    # leaves through the loop on Python 3.10. The hook bounds the wait.
    with pytest.raises(SystemExit):
        await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    await tick


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ["linux", "windows"])
async def test_the_update_keeps_one_order_on_every_system(update_rig, row):
    """The same steps in the same order on every system: the package, its
    environment and the exit's packages before anything is in place, then
    the marker with the swap (or the stage mark runner.ps1 swaps), the
    relaunch, the reap and the exit."""
    from satellite import config as satconfig
    update_rig.host(satconfig.LINUX if row == "linux" else satconfig.WINDOWS)
    with pytest.raises(SystemExit):
        await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    built = ["unpack", "venv", "pip", "exit-packages"]
    oto = update_rig.oto
    if row == "linux":
        assert update_rig.events == built + ["swap+marker", "relaunch", "reap"]
        assert (oto / "satellite" / "new-tree").is_file() and (oto / "satellite.previous" / "old-tree").is_file()
    else:
        assert update_rig.events == built + ["relaunch", "reap", "exit"]
        assert (oto / ".update-pending").is_file() and (oto / ".update_in_progress").is_file()
        assert (oto / "satellite" / "old-tree").is_file() and (oto / "satellite.new" / "new-tree").is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("row", ["linux", "windows"])
async def test_the_update_installs_its_lists_alone(update_rig, monkeypatch, row):
    """Each pip call is the new environment's own Python with one of the
    program's lists, every file checked against its hash; none names a
    package, and pip itself is not upgraded."""
    from satellite import config as satconfig
    update_rig.host(satconfig.LINUX if row == "linux" else satconfig.WINDOWS)
    monkeypatch.setattr(lifecycle_update, "install_exit_packages", _REAL_EXIT_INSTALL)
    with pytest.raises(SystemExit):
        await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    new = update_rig.oto / "satellite.new"
    python = str(lifecycle_update.venv_exe(new / "venv", "python"))
    pips = [a for a in update_rig.argvs if a[1:3] == ["-m", "pip"] or "pip" in Path(a[0]).name]
    assert [a[-1] for a in pips] == [str(new / "requirements.txt"), str(new / "requirements-exit.txt")]
    for argv in pips:
        assert argv[:4] == [python, "-m", "pip", "install"] and "--require-hashes" in argv, argv
        named = [w for w in argv[4:] if not w.startswith("-") and w != ":all:"]
        assert named == [argv[-1]] and argv[-2] == "-r", argv
    assert update_rig.events.count("pip-upgrade") == 0


@pytest.mark.asyncio
async def test_a_staging_folder_that_stays_stops_the_update(update_rig, monkeypatch):
    """A staging folder the update cannot empty (Windows keeps a locked
    file) stops the update before the unpack: the old tree stays, with no
    marker and no swap."""
    import shutil
    oto = update_rig.oto
    (oto / "satellite.new").mkdir()
    (oto / "satellite.new" / "locked.pyd").write_text("held")
    real_rmtree = shutil.rmtree
    monkeypatch.setattr(shutil, "rmtree", lambda path, *a, **k: None if Path(path).name == "satellite.new"
                        else real_rmtree(path, *a, **k))
    await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    assert "unpack" not in update_rig.events and not any(e.startswith("swap") for e in update_rig.events)
    assert (oto / "satellite" / "old-tree").is_file() and not (oto / ".update_in_progress").exists()
    assert "relaunch" not in update_rig.events


@pytest.mark.asyncio
async def test_nothing_of_the_new_tree_is_in_place_while_pip_runs(update_rig):
    """While the packages install the running tree is whole and no marker
    stands; a step that fails leaves it so, and removes the staged tree."""
    oto = update_rig.oto
    seen = {}

    def at_pip():
        seen["old"] = (oto / "satellite" / "old-tree").is_file()
        seen["marker"] = (oto / ".update_in_progress").exists()
        raise lifecycle_update.StepFailed("pip ended with 1")
    update_rig.hooks["pip"] = at_pip
    await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    assert seen == {"old": True, "marker": False}
    assert (oto / "satellite" / "old-tree").is_file() and not (oto / "satellite.new").exists()
    assert not (oto / ".update_in_progress").exists() and "relaunch" not in update_rig.events


@pytest.mark.asyncio
async def test_a_program_stopped_while_packages_install_starts_on_its_old_tree(update_rig):
    """A start during the package step (the laptop was shut) finds no marker:
    the boot guard leaves the running tree as it is."""
    oto = update_rig.oto

    def at_pip():
        sat_main._check_post_update_state()
        raise lifecycle_update.StepFailed("the program stopped")
    update_rig.hooks["pip"] = at_pip
    await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    assert (oto / "satellite" / "old-tree").is_file() and not (oto / "satellite.previous").exists()


@pytest.mark.parametrize("fail_at", [2, 3])
def test_a_swap_that_fails_leaves_the_old_tree_with_its_environment(tmp_path, monkeypatch, fail_at):
    """The swap is all or nothing: a rename that fails undoes the ones before
    it, so the old tree and its kept environment are whole again."""
    import os
    oto = tmp_path / ".oto-dock"
    (oto / "satellite" / "venv").mkdir(parents=True)
    (oto / "satellite" / "venv" / "python").write_text("venv")
    (oto / "satellite" / "old-tree").write_text("old")
    (oto / "satellite.new").mkdir()
    (oto / "satellite.new" / "new-tree").write_text("new")
    real = os.replace
    calls = []

    def replace(src, dst):
        calls.append((src, dst))
        if len(calls) == fail_at:
            raise OSError("the folder is in use")
        return real(src, dst)
    monkeypatch.setattr(lifecycle_update.os, "replace", replace)
    with pytest.raises(OSError):
        lifecycle_update._swap_new_tree(oto, reuse_venv=True)
    monkeypatch.setattr(lifecycle_update.os, "replace", real)
    assert (oto / "satellite" / "old-tree").is_file() and (oto / "satellite" / "venv" / "python").is_file()
    assert not (oto / "satellite.previous").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_list", ["the same", "moved"])
async def test_the_running_environment_is_kept_only_when_neither_list_moved(update_rig, monkeypatch, exit_list):
    """The program's list is the package's. The running environment is kept
    when the exit's list did not move either; when it moved, the update
    builds a new environment in the staged tree, so nothing installs into
    the running one before the swap."""
    oto = update_rig.oto
    (oto / "satellite" / "requirements.txt").write_bytes(_NEW_TREE["requirements.txt"])
    (oto / "satellite" / "requirements-exit.txt").write_bytes(
        _NEW_TREE["requirements-exit.txt"] if exit_list == "the same" else b"cryptography==49.0.0\n")
    into: list[str] = []
    monkeypatch.setattr(lifecycle_update, "install_exit_packages", lambda python, folder: into.append(python) or True)
    with pytest.raises(SystemExit):
        await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    built = "venv" in update_rig.events
    assert built is (exit_list == "moved")
    staged = str(lifecycle_update.venv_exe(oto / "satellite.new" / "venv", "python"))
    running = str(lifecycle_update.venv_exe(oto / "satellite" / "venv", "python"))
    assert into == [staged if built else running]


@pytest.mark.asyncio
async def test_a_failed_swap_ends_the_update_with_no_mark_and_no_restart(update_rig, monkeypatch):
    """A swap that fails is undone, and the update ends there: neither mark
    stays, the staged tree goes, and no relaunch or exit follows. The
    program signs in again on its own version."""
    oto = update_rig.oto

    def swap(oto_dir, *, reuse_venv):
        update_rig.events.append("swap")
        raise OSError("the folder is in use")
    monkeypatch.setattr(lifecycle_update, "_swap_new_tree", swap)
    await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    assert update_rig.events[-1] == "swap"
    assert not (oto / ".update_in_progress").exists() and not (oto / ".update-pending").exists()
    assert not (oto / "satellite.new").exists() and (oto / "satellite" / "old-tree").is_file()


@pytest.mark.asyncio
async def test_a_swap_whose_undo_failed_keeps_the_environment_in_the_staged_tree(update_rig, monkeypatch, caplog):
    """When the undo fails too, the kept environment is still inside the
    staged tree: that tree stays, and the log says where the environment is."""
    import logging
    import os
    oto = update_rig.oto
    for name in ("requirements.txt", "requirements-exit.txt"):
        (oto / "satellite" / name).write_bytes(_NEW_TREE[name])
    (oto / "satellite" / "venv" / "bin" / "python").write_text("venv")

    def swap(oto_dir, *, reuse_venv):
        assert reuse_venv
        os.replace(oto_dir / "satellite" / "venv", oto_dir / "satellite.new" / "venv")
        raise OSError("the folder is in use")
    monkeypatch.setattr(lifecycle_update, "_swap_new_tree", swap)
    with caplog.at_level(logging.ERROR):
        await lifecycle_update._self_update_and_restart(_payload(_NEW_TREE))
    assert (oto / "satellite.new" / "venv" / "bin" / "python").is_file()
    assert any("satellite.new keeps it" in r.getMessage() for r in caplog.records)
    assert not (oto / ".update_in_progress").exists() and "relaunch" not in update_rig.events


def test_no_step_starts_once_the_program_stops(monkeypatch):
    started: list = []
    monkeypatch.setattr(lifecycle_update.subprocess, "Popen", lambda *a, **k: started.append(a))
    lifecycle_update._stopping.set()
    with pytest.raises(lifecycle_update.StepFailed, match="the program stops"):
        lifecycle_update._run_step(["true"], 60)
    assert started == []


def test_the_programs_stop_ends_a_running_update_step():
    """_main's way out ends the update's running step with its tree, so the
    exit never waits out the step's bound."""
    import inspect
    source = inspect.getsource(sat_main._main)
    assert source.find("lifecycle_update.end_running_step()") > source.find("await asyncio.wait(") > -1


def test_a_step_past_its_bound_ends_with_its_process_tree(tmp_path):
    import os
    import sys
    import time

    import psutil
    pid_file = tmp_path / "grandchild"
    script = ("import subprocess, sys, time\n"
              f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
              "time.sleep(60)\n")
    started = time.monotonic()
    with pytest.raises(lifecycle_update.StepFailed, match="past its bound"):
        lifecycle_update._run_step([sys.executable, "-c", script], 1.5)
    assert time.monotonic() - started < 15
    grandchild = int(pid_file.read_text())
    for _ in range(50):
        if not psutil.pid_exists(grandchild) or psutil.Process(grandchild).status() == psutil.STATUS_ZOMBIE:
            break
        time.sleep(0.1)
    else:
        os.kill(grandchild, 9)
        pytest.fail("the step's child outlived its bound")


def test_the_programs_stop_does_not_wait_out_a_step():
    import sys
    import threading
    import time
    out = {}

    def run():
        try:
            out["rc"] = lifecycle_update._run_step([sys.executable, "-c", "import time; time.sleep(60)"], 60,
                                                   check=False)
        except lifecycle_update.StepFailed as exc:
            out["failed"] = str(exc)
    worker = threading.Thread(target=run)
    worker.start()
    for _ in range(100):
        if lifecycle_update._running_step is not None:
            break
        time.sleep(0.05)
    started = time.monotonic()
    lifecycle_update.end_running_step()
    worker.join(10)
    assert not worker.is_alive() and time.monotonic() - started < 10
    # Ended by the stop, the step never reads as done (the tree's end reaped
    # it, so its own exit code would read 0), and no later step starts.
    assert out == {"failed": "the program stops"}
    with pytest.raises(lifecycle_update.StepFailed, match="the program stops"):
        lifecycle_update._run_step([sys.executable, "-c", "pass"], 60)


@pytest.mark.asyncio
async def test_the_link_closes_when_the_update_starts(monkeypatch):
    """The program says the push arrived, starts the update beside it and
    closes its link: no frame reaches it while the update runs."""
    import asyncio
    from types import SimpleNamespace

    from satellite.transport import ws_frames
    said: list[str] = []

    class _WS:
        async def close(self, code=1000, reason=""):
            said.append(f"close {code} {reason}")

    async def ack(msg):
        said.append("update_received")

    async def apply(msg):
        said.append("apply")
    monkeypatch.setattr(ws_frames, "_apply_update", apply)
    client = SimpleNamespace(_takes_no_code=False, _ws=_WS(), _acknowledge_update=ack)
    await ws_frames.WsFramesMixin._frame_update_required(client, {"target_version": "9.9.9"})
    for _ in range(20):
        await asyncio.sleep(0)
    assert said[0] == "update_received" and sorted(said[1:]) == ["apply", "close 4007 updating"]


@pytest.mark.asyncio
async def test_no_sign_in_while_an_update_applies():
    import asyncio
    assert lifecycle_update.claim_update({"target_version": "9.9.9"}) == ""
    gate = asyncio.ensure_future(lifecycle_update.update_settled())
    await asyncio.sleep(0.05)
    assert not gate.done()
    lifecycle_update.release_update()
    await asyncio.wait_for(gate, 1)
    await asyncio.wait_for(lifecycle_update.update_settled(), 1)

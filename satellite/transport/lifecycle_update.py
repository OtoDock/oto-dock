"""Satellite self-update + self-uninstall machinery.

The free functions that tear the satellite down or replace its own code on disk,
extracted from ws_client so the WS client stays focused on the connection/dispatch
loop. ws_client calls these; __main__ and the update tests import them directly.

  * ``_self_uninstall_and_exit`` runs the platform uninstaller then ``os._exit``
    (inbound ``uninstall`` message / WS close 4006).
  * ``_self_update_and_restart`` applies a tarball update, atomic-swaps the install
    dir, and relaunches (inbound ``update_required`` / WS close 4007).
  * ``_finalize_post_update_state`` resolves the in-flight update after a successful
    auth (the post-auth counterpart to ``__main__._check_post_update_state``).
  * ``claim_update`` / ``release_update`` let one update apply at a time, and never
    the version already running; ``update_settled`` is the sign-in's gate while
    one applies.
"""
import asyncio
import contextlib
import logging
import os
import subprocess
import threading
import time
from pathlib import Path

from .. import config
from ..config import otodock_dir, relaunch_self, venv_exe
from ..host import auth_paths

logger = logging.getLogger("satellite")

# Whether this process applies an update now (``claim_update``): an apply ends
# in the process's exit, and a second frame read before it must not start a
# second apply over the same folders.
_applying = False
#: Set when no update applies here (``release_update``): the sign-in waits on
#: it (``update_settled``), one event per claim.
_settled: asyncio.Event | None = None


def claim_update(payload: dict) -> str:
    """Take the one apply this process runs for ``payload``, or say why not:
    the target is the version running here, or an update is being applied.
    Synchronous, so two frames read one after the other never both take it.
    The apply's caller releases it (``release_update``) when the apply comes
    back without the exit it ends in."""
    global _applying
    target = str(payload.get("target_version") or "")
    if target and target == config.SATELLITE_VERSION:
        return f"it already runs {target}"
    if _applying:
        return "an update is already being applied"
    global _settled
    _applying, _settled = True, asyncio.Event()
    return ""


def release_update() -> None:
    """The apply came back without exiting: a later update may apply, and
    the program may sign in again."""
    global _applying
    _applying = False
    if _settled is not None:
        _settled.set()


async def update_settled() -> None:
    """Returns once no update applies in this process: the program signs in
    again only then. A sign-in during the apply would read the platform's
    answer before the update ended, and a failed apply is counted at the
    sign-in that follows it, once."""
    while _applying and _settled is not None:
        await _settled.wait()


def _windows_schedule_detached_uninstall(script, oto_dir) -> bool:
    """Register a one-shot Scheduled Task to run uninstall.ps1 ~15s from now,
    OUTSIDE the satellite's own logon-task Job Object.

    The per-user logon Scheduled Task runs the daemon inside a Task Scheduler
    job object. A child process (a plain ``Popen`` of uninstall.ps1) lives in
    that SAME job, so when the daemon exits — or the task is stopped — Task
    Scheduler kills the whole tree, including uninstall.ps1 mid-wipe, leaving
    the OtoDock dir half-removed (the tray disappears but the folder survives).
    A SEPARATE one-shot task launches in its own fresh job, independent of the
    dying daemon, so the wipe runs to completion.
    The ~15s delay lets the daemon exit + release its venv file locks first
    (``windows_schedule_oneshot`` is second-precision and locale-safe — the
    old 70s minute-floor padding is gone).

    Returns True if the task registered; False to fall back to inline cleanup.
    """
    from ..config import windows_schedule_oneshot

    argument = (
        f'-NoProfile -ExecutionPolicy Bypass '
        f'-WindowStyle Hidden -File "{script}" -Yes -OtoDir "{oto_dir}"'
    )
    ok, detail = windows_schedule_oneshot(
        "OtoDockSatelliteUninstall", "powershell.exe", argument, delay_s=15,
    )
    if ok:
        logger.info("Scheduled one-shot self-uninstall (+15s, locale-safe)")
        return True
    logger.warning("self-uninstall one-shot create failed: %s", detail)
    return False


async def _self_uninstall_and_exit() -> None:
    """Run the platform-appropriate uninstaller and exit.

    Triggered by inbound ``{type: "uninstall"}`` WS message or close code
    4006 (``machine_deleted``).

    Layout (created by install.sh / install.ps1):
      * Linux/macOS: ``<OtoDock>/satellite/uninstall.sh``
      * Windows:     ``<OtoDock>/satellite/uninstall.ps1``

    The uninstaller is spawned **detached** so it outlives our exit and can
    delete the install dir (incl. our own running code) without racing us.
    On Unix that's ``start_new_session=True``; on Windows it's a separate
    one-shot Scheduled Task (``_windows_schedule_detached_uninstall``). The
    per-user logon task does not kill it when we exit, so the teardown survives. We
    exit cleanly (0), which the logon task does NOT auto-restart, so nothing
    respawns to race the wipe; uninstall.ps1 stops + unregisters the task
    itself. If the script is missing, falls back to a sudo-free inline
    cleanup.
    """
    import os
    import shutil
    import subprocess
    from pathlib import Path

    # Guard against double-invocation. BOTH the inbound `uninstall` WS message
    # AND the 4006 (machine_deleted) close fire this within the same second —
    # each would spawn its own detached uninstaller, and two uninstallers race:
    # each kills the other's process tree mid-wipe, leaving the OtoDock dir only
    # partially removed. Run the teardown once.
    if getattr(_self_uninstall_and_exit, "_started", False):
        return
    _self_uninstall_and_exit._started = True

    oto_dir = otodock_dir()
    is_windows = not config.HOST.posix
    uninstall_script = oto_dir / "satellite" / f"uninstall{config.HOST.script_suffix}"

    script_spawned = False
    try:
        if uninstall_script.exists():
            if is_windows:
                # Register a one-shot Scheduled Task instead of spawning a
                # child: a child lives inside the daemon's logon-task Job
                # Object and gets killed when the daemon exits, leaving the
                # OtoDock dir half-wiped. The one-shot task runs in its own
                # fresh job ~15s later, after we've exited + released locks.
                logger.info("Scheduling %s -Yes via Task Scheduler",
                            uninstall_script)
                script_spawned = _windows_schedule_detached_uninstall(
                    uninstall_script, oto_dir,
                )
            else:
                logger.info("Running %s --yes", uninstall_script)
                # Spawn in a SEPARATE cgroup via systemd-run so the uninstaller
                # survives `systemctl --user stop oto-dock-satellite` (which the
                # script itself runs). start_new_session alone only makes a new
                # session — the child stays in the satellite unit's cgroup, so
                # stopping the unit (KillMode=control-group) kills the
                # uninstaller mid-`rm -rf`, leaving ~/.oto-dock half-removed (the
                # Linux twin of the Windows self-kill race). `--collect` GCs the
                # transient unit when it exits. Falls back to plain detached
                # bash on non-systemd hosts + macOS (no cgroup, so no race).
                env = {
                    **os.environ,
                    "XDG_RUNTIME_DIR": os.environ.get(
                        "XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}"
                    ),
                }
                spawned = False
                if config.HOST.service_manager == config.SERVICE_SYSTEMD and shutil.which("systemd-run"):
                    try:
                        subprocess.Popen(  # noqa: ASYNC220  # the uninstall ends the process: nothing else runs after it
                            ["systemd-run", "--user", "--collect",
                             "bash", str(uninstall_script), "--yes"],
                            cwd="/tmp", env=env,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        spawned = True
                    except (OSError, subprocess.SubprocessError):
                        logger.warning(
                            "systemd-run spawn failed; falling back to bash",
                            exc_info=True,
                        )
                if not spawned:
                    # start_new_session detaches from our cwd so the script can
                    # remove the OtoDock dir without rmdir failing.
                    subprocess.Popen(  # noqa: ASYNC220  # the uninstall ends the process: nothing else runs after it
                        ["bash", str(uninstall_script), "--yes"],
                        cwd="/tmp",
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                script_spawned = True
        if not script_spawned:
            if is_windows:
                # Inline fallback (uninstall.ps1 missing). Best-effort: delete
                # the logon task so it won't restart, then wipe what we can.
                # The running venv is locked, so the dir may not fully clear;
                # the rare missing-script case accepts that.
                logger.info("uninstall.ps1 missing, doing inline cleanup")
                with contextlib.suppress(Exception):
                    subprocess.run(  # noqa: ASYNC221  # the uninstall ends the process: nothing else runs after it
                        ["schtasks", "/Delete", "/TN", "OtoDockSatellite", "/F"],
                        timeout=15, stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL, check=False,
                    )
                if oto_dir.exists():
                    shutil.rmtree(oto_dir, ignore_errors=True)
            else:
                # Inline fallback — sudo-free, user scope. The unit is touched
                # only when it runs THIS install: another install of the same
                # OS user (a rig started from a checkout under another HOME)
                # reaches the same user manager, where the unit is theirs.
                logger.info("uninstall.sh missing, doing inline cleanup")
                from ..host import service_unit
                if service_unit.is_own_unit():
                    env = service_unit.systemctl_env()
                    unit = (Path.home() / ".config/systemd/user"
                            / f"{service_unit.UNIT_NAME}.service")
                    for cmd in (
                        ["systemctl", "--user", "stop", service_unit.UNIT_NAME],
                        ["systemctl", "--user", "disable", service_unit.UNIT_NAME],
                    ):
                        with contextlib.suppress(Exception):
                            subprocess.run(  # noqa: ASYNC221  # the uninstall ends the process: nothing else runs after it
                                cmd, env=env, timeout=15,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, check=False,
                            )
                    with contextlib.suppress(OSError):
                        unit.unlink()
                    with contextlib.suppress(OSError):
                        shutil.rmtree(unit.parent / f"{service_unit.UNIT_NAME}.service.d")
                else:
                    logger.info("the %s unit belongs to another install; left alone",
                                service_unit.UNIT_NAME)
                if oto_dir.exists():
                    shutil.rmtree(oto_dir, ignore_errors=True)
    except Exception:
        logger.exception("Self-uninstall failed (continuing to exit)")

    finally:
        # Give the spawned uninstall a moment to start, then exit. Use
        # ``os._exit`` (not ``sys.exit``) so asyncio doesn't catch the
        # SystemExit at the task layer and log "Task exception was never
        # retrieved" noise — this code path INTENDS to terminate the
        # process; cooperative asyncio shutdown isn't useful here.
        await asyncio.sleep(1.0)
        os._exit(0)


def _resolve_base_python() -> str:
    """Path to the BASE (non-venv) Python interpreter.

    Used to REBUILD the satellite venv during a Unix update AFTER the dir
    swap. The swap moves our running venv out of ``sat_root/venv`` (to
    ``satellite.previous/``), so ``sys.executable`` — which points INTO that
    venv (``…/satellite/venv/bin/python``) — no longer exists on disk and
    ``subprocess.run([sys.executable, "-m", "venv", …])`` dies with
    ``FileNotFoundError``, leaving ``sat_root`` with no venv (a hard brick that
    only a reinstall recovers). The base interpreter lives OUTSIDE the venv and
    survives the swap.

    Resolution prefers ``sys.base_prefix`` — which, inside a venv, is
    DEFINITIONALLY the base install (``≠ sys.prefix``), so the interpreter
    under it is never the venv we're replacing. We deliberately do NOT trust
    ``sys._base_executable`` first: for copied / venv-of-venv interpreters it
    can point right back at the venv python (observed locally). The last
    resort is the bare name (resolved via PATH at exec time) — NEVER
    ``sys.executable``, which is the moved-away path itself.
    """
    import os
    import shutil
    import sys

    # The base interpreter's place under the prefix is the host's fact
    # (Windows keeps it at the prefix root — Scripts/ is venv-only).
    cand = os.path.join(sys.base_prefix, *config.HOST.base_python)
    name = config.HOST.base_python[-1]
    if os.path.exists(cand):
        return cand
    for nm in ("python3", "python"):
        w = shutil.which(nm)
        if w:
            return w
    # _base_executable only if it's genuinely a DIFFERENT interpreter than the
    # (about-to-be-moved) venv one.
    be = getattr(sys, "_base_executable", "") or ""
    if be and os.path.exists(be) and os.path.realpath(be) != os.path.realpath(sys.executable):
        return be
    return name


def _reap_own_children_before_restart() -> None:
    """Kill the satellite's entire child tree before an update-restart exit.

    ``os._exit``/``sys.exit`` do NOT reap children, so the CLI/Codex sessions,
    their MCP subprocesses, and hook processes would be ORPHANED across the
    restart — they keep running AND, on Windows, keep a handle on ``satellite\\``
    (hooks run as ``OtoDockSatellite.exe`` from ``satellite\\venv\\Scripts``).
    That handle blocks runner.ps1's swap (``Move-Item satellite ->
    satellite.previous`` fails the whole retry window) so the OLD code silently
    keeps running and the update never applies. Reaping here releases the lock
    so the swap succeeds. Same orphan-lock class as the 0.5.28 MCP-update fix,
    here in the update-restart path. Best-effort + bounded; never raises into
    the exit path."""
    try:
        from ..config import reap_descendants, snapshot_descendants
        procs = snapshot_descendants(os.getpid())
        if procs:
            logger.info(
                "Reaping %d child process(es) before update-restart", len(procs),
            )
            reap_descendants(procs, timeout=5.0)
    except Exception:  # noqa: BLE001  # reaping children on the exit path must not stop the restart
        logger.warning(
            "pre-restart child reap failed (continuing to exit)", exc_info=True,
        )


def _finalize_post_update_state(oto_dir, running_version: str) -> None:
    """Resolve any in-flight update after a successful auth. Stamps
    ``.last_successful_boot`` (the boot guard's success signal), then:

      * No ``.update_in_progress`` marker → a normal boot; nothing to finalize.
      * Marker target == ``running_version`` → the swap applied and the new code
        is on the wire → finalize: drop the marker + the rollback copy.
      * Marker target != ``running_version`` → the runner.ps1 swap SILENTLY
        FAILED (we are still the OLD code). Log LOUD + leave a ``.update-failed``
        breadcrumb + KEEP ``satellite.previous``; clear the in-progress marker so
        the boot guard doesn't pointlessly "roll back" identical old code. The
        proxy re-offers the update on the next reconnect (the child-reap fix
        should let the swap succeed next time). This replaces the old behavior
        that logged "Update finalized" on ANY auth — which masked a silent
        stuck-update loop (the exact failure seen on a slow Windows laptop).

    Best-effort; never raises."""
    import shutil
    import time
    with contextlib.suppress(OSError):
        # Record the running VERSION (line 1) + a timestamp (line 2). The boot
        # guard compares the VERSION (not the file mtime) to decide whether an
        # update's target already authed — a clock-independent signal, immune to
        # a backward clock jump (CMOS reset / NTP step-back / dual-boot RTC / VM
        # snapshot) that an mtime comparison would misread and could then drop a
        # live update's rollback copy.
        (oto_dir / ".last_successful_boot").write_text(
            f"{running_version}\n{time.time()}\n"
        )
    marker = oto_dir / ".update_in_progress"
    sat_prev = oto_dir / "satellite.previous"
    if marker.exists():
        target_v = ""
        try:
            parts = marker.read_text().strip().split("\n")
            target_v = parts[1] if len(parts) > 1 else ""
        except OSError:
            pass
        if target_v and target_v != running_version:
            logger.error(
                "Update to %s did NOT apply — still running %s. The staged "
                "runner.ps1 swap was blocked (see runner.log); clearing the "
                "in-progress marker — the proxy will re-offer the update.",
                target_v, running_version,
            )
            with contextlib.suppress(OSError):
                (oto_dir / ".update-failed").write_text(
                    f"{running_version}\n{target_v}\n"
                )
            with contextlib.suppress(OSError):
                marker.unlink()
            return  # KEEP satellite.previous (the rollback copy) on a failed swap
        # Target matches (or unknown/legacy) → genuine finalize.
        with contextlib.suppress(OSError):
            marker.unlink()
        with contextlib.suppress(OSError):
            (oto_dir / ".update-failed").unlink()  # clear any prior failure crumb
        logger.info("Update finalized — now running %s", running_version)
    # No marker, or a real success → clean any stale rollback copy.
    if sat_prev.exists():
        shutil.rmtree(sat_prev, ignore_errors=True)


#: The credential exit's packages, a lock of their own beside requirements.txt.
EXIT_REQUIREMENTS = "requirements-exit.txt"

#: The bound of each step of the update, in seconds: a step past it ends with
#: its whole process tree (``_run_step``), and the update fails.
VENV_BOUND_S = 300.0
PIP_BOUND_S = 1800.0
EXIT_PACKAGES_BOUND_S = 600.0

#: The update's running step, ended at the program's stop (``end_running_step``),
#: after which no step reads as done and none starts.
_step_lock = threading.Lock()
_running_step: "subprocess.Popen | None" = None
_stopping = threading.Event()


class StepFailed(Exception):
    """A step of the update failed. The message is its log line's reason."""


def _run_step(argv: list[str], bound: float, *, check: bool = True, no_stdin: bool = False) -> int:
    """One child process of the update. Past ``bound`` it is ended with its
    whole tree (``config.kill_process_tree``: a build pip started would go on
    writing into the folder the clean-up removes), and so it is at the
    program's stop (``end_running_step``). Returns its exit code; with
    ``check`` any other than 0 raises ``StepFailed``."""
    global _running_step
    if _stopping.is_set():
        raise StepFailed("the program stops")
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if no_stdin else None)
    with _step_lock:
        _running_step = proc
    try:
        rc = proc.wait(timeout=bound)
    except subprocess.TimeoutExpired:
        config.kill_process_tree(proc.pid)
        raise StepFailed(f"{Path(argv[0]).name} {' '.join(argv[1:4])} ran past its bound of {bound:.0f} s") from None
    finally:
        with _step_lock:
            _running_step = None
    # A step the stop ended may read 0: the tree's end reaped it first.
    if _stopping.is_set():
        raise StepFailed("the program stops")
    if check and rc != 0:
        raise StepFailed(f"{Path(argv[0]).name} {' '.join(argv[1:4])} ended with {rc}")
    return rc


def end_running_step() -> None:
    """The program stops: the update's running step ends with its tree, so
    the exit never waits out the step's bound, and no step of it reads as
    done after that. Never raises."""
    _stopping.set()
    with _step_lock:
        proc = _running_step
    if proc is not None and proc.poll() is None:
        with contextlib.suppress(Exception):
            config.kill_process_tree(proc.pid, timeout=2.0)


def install_exit_packages(python: str, satellite_dir: Path) -> bool:
    """The credential exit's packages (``requirements-exit.txt``) into the
    venv of ``python``, best effort and from wheels alone: a host with no
    wheel for one of them (cryptography on a 32-bit ARM without piwheels)
    fails fast, keeps its update, and runs no exit (the listener says why
    at boot, and the platform leaves the tools that need a key out of its
    sessions). Never raises. True when installed, or when the package
    carries no such file."""
    req = satellite_dir / EXIT_REQUIREMENTS
    if not req.is_file():
        return True
    try:
        # No prompt and no stdin: an index that asks for credentials fails
        # at once instead of waiting out the bound.
        rc = _run_step([python, "-m", "pip", "install", "-q", "--no-input", "--only-binary", ":all:",
                        "--require-hashes", "-r", str(req)], EXIT_PACKAGES_BOUND_S, check=False, no_stdin=True)
    except (OSError, StepFailed) as exc:
        logger.warning("Update: the credential exit's packages were not installed (%s): this machine runs no exit",
                       type(exc).__name__)
        return False
    if rc != 0:
        logger.warning("Update: the credential exit's packages were not installed (rc=%s): this machine runs no "
                       "exit", rc)
        return False
    return True


async def _in_worker(fn, *args):
    """``fn(*args)`` in a daemon thread of its own: the loop goes on while it
    runs, and the program's exit never waits for it (the loop's default
    executor would, at ``asyncio.run``'s end)."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future = loop.create_future()

    def _settle(result, error) -> None:
        if done.done():
            return
        if error is not None:
            done.set_exception(error)
        else:
            done.set_result(result)

    def _run() -> None:
        try:
            result, error = fn(*args), None
        except BaseException as exc:  # noqa: BLE001  # handed to the awaiting coroutine
            result, error = None, exc
        with contextlib.suppress(RuntimeError):  # the loop closed while the step ran
            loop.call_soon_threadsafe(_settle, result, error)

    threading.Thread(target=_run, name="satellite-update", daemon=True).start()
    return await done


def _apply_steps(payload: dict) -> bool:
    """The update's blocking steps, run in a worker thread
    (``_self_update_and_restart``), in this order on every system: the
    package checked against its hash, unpacked into ``satellite.new``, and
    its environment made there. When the lists did not change the running
    environment is kept: copied in on a host that locks running files, moved
    at the swap elsewhere. Then the credential exit's packages. Nothing of
    the new tree is in place yet, and no marker is written. Returns whether
    the running environment is kept. Raises on a failure, after removing
    ``satellite.new``."""
    import base64 as _b64
    import hashlib
    import io
    import shutil
    import sys
    import tarfile

    tarball_b64 = payload.get("tarball_b64", "")
    expected_sha256 = payload.get("expected_sha256", "")
    if not tarball_b64 or not expected_sha256:
        raise StepFailed("missing tarball_b64 or expected_sha256")
    tarball_bytes = _b64.b64decode(tarball_b64)
    actual_sha = hashlib.sha256(tarball_bytes).hexdigest()
    if actual_sha != expected_sha256:
        raise StepFailed(f"hash mismatch: expected={expected_sha256} actual={actual_sha}")

    oto_dir = otodock_dir()
    sat_root = oto_dir / "satellite"
    sat_new = oto_dir / "satellite.new"
    sat_prev = oto_dir / "satellite.previous"
    try:
        # Into an empty folder alone: a file a failed removal left (Windows
        # keeps a locked one) would ride into the new tree.
        if sat_new.exists():
            shutil.rmtree(sat_new, ignore_errors=True)
        if sat_new.exists():
            raise StepFailed(f"the staging folder {sat_new} could not be emptied")
        sat_new.mkdir(parents=True)
        with tarfile.open(fileobj=io.BytesIO(tarball_bytes), mode="r:gz") as tar:
            auth_paths.unpack_tarball(tar, sat_new, program=True)

        old_venv = sat_root / "venv"
        new_venv = sat_new / "venv"

        def same(name: str) -> bool:
            old, new = sat_root / name, sat_new / name
            return (old.read_text() if old.is_file() else "") == (new.read_text() if new.is_file() else "")
        # Kept only when neither list moved: the exit's packages then install
        # nothing new into the running environment before the swap.
        reuse_venv = old_venv.is_dir() and same("requirements.txt") and same(EXIT_REQUIREMENTS)

        if reuse_venv and config.HOST.locks_running_files:
            # Copy (not move) so the running interpreter keeps working: Windows
            # refuses to rename a folder whose files are open. Retry the copy:
            # Defender can briefly lock a freshly-written venv file mid-copy.
            for _attempt in range(12):
                try:
                    shutil.copytree(str(old_venv), str(new_venv))
                    break
                except (PermissionError, OSError):
                    if _attempt == 11:
                        raise
                    # copytree refuses a pre-existing dest, so clear any
                    # partial copy before retrying.
                    if new_venv.exists():
                        shutil.rmtree(new_venv, ignore_errors=True)
                    time.sleep(0.5)
            venv_python = venv_exe(new_venv, "python")
        elif reuse_venv:
            # Moved into the new tree at the swap (``_swap_new_tree``): until
            # then it is the running one.
            venv_python = venv_exe(old_venv, "python")
        else:
            # A fresh environment in the new tree, never touching the running
            # interpreter's files. Built with the base interpreter, which
            # lives outside the OtoDock folder.
            base = sys.executable if config.HOST.locks_running_files else _resolve_base_python()
            _run_step([base, "-m", "venv", str(new_venv)], VENV_BOUND_S)
            venv_python = venv_exe(new_venv, "python")
            # pip through the environment's own Python: a script inside the
            # environment names on its first line the folder it was built
            # in, which the swap renames. The bundled pip installs the list,
            # and only the files whose SHA-256 it names.
            _run_step([str(venv_python), "-m", "pip", "install", "-q", "--require-hashes",
                       "-r", str(sat_new / "requirements.txt")], PIP_BOUND_S)
        install_exit_packages(str(venv_python), sat_new)
        if not config.HOST.locks_running_files and sat_prev.exists():
            # An earlier update's copy: the swap parks the running tree there.
            shutil.rmtree(sat_prev, ignore_errors=True)
    except BaseException:
        shutil.rmtree(sat_new, ignore_errors=True)
        raise
    return reuse_venv


def _swap_new_tree(oto_dir: Path, *, reuse_venv: bool) -> None:
    """Put ``satellite.new`` in place of the running tree (POSIX: a folder
    with open files renames), all or nothing. The kept environment moves into
    the new tree, the running tree becomes ``satellite.previous`` (the boot
    guard's way back) and the new tree takes its place. A step that fails
    undoes the ones before it, so the old tree and its environment are whole
    again, and raises."""
    sat_root = oto_dir / "satellite"
    sat_new = oto_dir / "satellite.new"
    sat_prev = oto_dir / "satellite.previous"
    moved_venv = parked = False
    try:
        if reuse_venv:
            os.replace(sat_root / "venv", sat_new / "venv")
            moved_venv = True
        os.replace(sat_root, sat_prev)
        parked = True
        os.replace(sat_new, sat_root)
    except OSError:
        if parked:
            with contextlib.suppress(OSError):
                os.replace(sat_prev, sat_root)
        if moved_venv:
            with contextlib.suppress(OSError):
                os.replace(sat_new / "venv", sat_root / "venv")
        raise


async def _self_update_and_restart(payload: dict) -> None:
    """Apply a tarball update from the proxy and restart.

    The blocking steps (``_apply_steps``) run in a worker thread, so the
    program goes on while pip works: its log, its local terminal, its tray.
    Nothing of the new tree is in place until they all succeeded. Then, on
    the loop with no await between them, the boot guard's marker
    (``.update_in_progress``) and the swap: ``_swap_new_tree`` on POSIX, the
    stage mark ``runner.ps1`` swaps at the next start on Windows. Then the
    relaunch, the reap of the child tree and the exit.

    Rollback safety:
      * The previous tree is kept at ``satellite.previous/`` until the new
        code authenticates with the proxy successfully.
      * On boot, ``__main__.py::_check_post_update_state`` reads the marker:
        if the new code crashes before authenticating, it swaps back.
      * The proxy sends ``expected_sha256``; it is checked before anything is
        unpacked.
      * A failed step leaves the running tree as it was, with no marker: the
        program signs in again on its own version, and the proxy counts the
        failure at that sign-in.

    Restart trigger is platform-specific (centralized in
    ``config.relaunch_self``): Linux simply exits and lets the systemd
    *user* unit's ``Restart=always`` respawn us; macOS uses ``launchctl
    kickstart``; Windows relaunches via the logon task (``schtasks /Run``).
    """
    import shutil
    import sys

    target_version = payload.get("target_version", "")
    previous_version = payload.get("previous_version", "")
    oto_dir = otodock_dir()
    marker = oto_dir / ".update_in_progress"
    pending_marker = oto_dir / ".update-pending"

    try:
        reuse_venv = await _in_worker(_apply_steps, payload)
    except StepFailed as e:
        logger.error("self-update failed: %s", e)
        return
    except Exception as e:
        logger.exception("self-update failed: %s", e)
        return

    try:
        # Format: <previous_version>\n<target_version>\n<attempt_count>\n
        marker.write_text(f"{previous_version}\n{target_version}\n0\n")
        if config.HOST.locks_running_files:
            # runner.ps1 swaps on the next start, before any import: the name
            # and format here must match its marker contract.
            pending_marker.write_text(f"{previous_version}\n{target_version}\n")
            logger.info("Update staged for runner.ps1 swap — relaunching via logon task")
        else:
            _swap_new_tree(oto_dir, reuse_venv=reuse_venv)
            logger.info("Update extracted, swap done — triggering service-manager restart")
    except OSError:
        logger.exception("self-update failed at its swap: the running tree stays")
        for left in (marker, pending_marker):
            with contextlib.suppress(OSError):
                left.unlink()
        # A swap whose undo failed too leaves the kept environment inside
        # satellite.new: that folder goes only once the environment is back.
        if (oto_dir / "satellite" / "venv").is_dir():
            await _in_worker(shutil.rmtree, oto_dir / "satellite.new", True)
        else:
            logger.error("self-update: the running environment is not back in satellite/ after the failed swap; "
                         "satellite.new keeps it")
        return

    relaunch_self()
    await asyncio.sleep(1.0)
    # Reap our child tree first so no orphaned CLI/MCP/hook process keeps a
    # handle on satellite\ and blocks runner.ps1's swap (see
    # _reap_own_children_before_restart).
    _reap_own_children_before_restart()
    if config.HOST.locks_running_files:
        # os._exit (not sys.exit) so the intentional update-restart doesn't
        # surface as a noisy "Task exception was never retrieved: SystemExit"
        # through the asyncio task: the relaunch task respawns us cleanly.
        os._exit(0)
    sys.exit(0)

"""Configuration + cross-platform helpers for the satellite daemon.

Loads ``satellite.conf`` (INI format) from:
  * ``~/.oto-dock/satellite.conf`` on Linux/macOS
  * ``~/OtoDock/satellite.conf`` on Windows

Cross-platform helpers used across the package:
  * ``OTODOCK_DIRNAME`` / ``otodock_dir()`` — install root location
  * ``venv_bin()`` / ``venv_exe()`` — Windows ``Scripts`` vs Unix ``bin``
  * ``kill_process_tree()`` — psutil-backed tree termination (kills
    ``cmd.exe`` → ``node.exe`` grandchildren on Windows)
  * ``atomic_replace()`` — ``os.replace`` with AV-retry on Windows
  * ``force_rmtree()`` — ``shutil.rmtree`` with AV-retry + cmd-rmdir
    fallback on Windows
  * ``relaunch_self()`` — per-user service-manager respawn after a
    clean exit (no-op on Linux; kickstart/schtasks on macOS/Windows)
  * ``hook_command()`` — settings.json hook-command string with
    quoted Python path for both platforms
  * ``WINDOWS_DETACHED_FLAGS`` — ``subprocess`` creationflags for
    detaching children from the satellite's process group
"""

import configparser
import contextlib
import dataclasses
import logging
import os
import platform
import secrets
import shutil
import stat
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .engines import ENGINES

logger = logging.getLogger("satellite")

# ---------------------------------------------------------------------------
# The host OS table — the TWIN of ``proxy/core/host_os.py`` (core-seams
# phase 10). This module is the boot guard's leaf: it may import nothing but
# the standard library, so the table cannot be vendored here — the gate's
# twin rule pins ``_table`` / ``family_of`` / ``of`` to the proxy's and the
# proxy suite compares every row. Every satellite module asks a FACT on
# ``config.HOST`` at call time (never ``from .config import HOST`` — the
# tests patch the global); ``HOST`` is bound once at import, from
# ``sys.platform``. Edit the proxy module first, then this block, verbatim.
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# The words (twin: satellite/config.py)
# ---------------------------------------------------------------------------

LINUX = "linux"
DARWIN = "darwin"
WINDOWS = "windows"
#: The three families a satellite runs on, keyed by their wire word.
FAMILIES = (LINUX, DARWIN, WINDOWS)

#: The per-user service manager that (re)starts the satellite.
SERVICE_SYSTEMD = "systemd"
SERVICE_LAUNCHD = "launchd"
SERVICE_SCHTASKS = "schtasks"

#: The display server a machine reports (``capabilities.display.server``).
DISPLAY_X11 = "x11"
DISPLAY_WAYLAND = "wayland"
DISPLAY_QUARTZ = "quartz"
DISPLAY_WINDOWS = "windows"
DISPLAY_NONE = "none"
DISPLAY_SERVERS = (DISPLAY_X11, DISPLAY_WAYLAND, DISPLAY_QUARTZ, DISPLAY_WINDOWS, DISPLAY_NONE)


@dataclass(frozen=True)
class HostOS:
    """One host family's facts. ``name`` is the wire word (``""`` on the
    ``OTHER`` row until ``host_os()`` fills it with the interpreter's)."""

    name: str
    dirname: str                # the per-user install root: .oto-dock | OtoDock
    exe_suffix: str             # "" | .exe
    venv_bin: str               # a venv's binary dir: bin | Scripts
    python_exe: str             # the interpreter a venv ships: python3 | python
    base_python: tuple          # the base interpreter under sys.base_prefix
    posix: bool                 # mode bits, signals, process groups, AF_UNIX, setproctitle, symlinked shims
    peercred: bool              # SO_PEERCRED on a unix socket (Linux)
    case_insensitive: bool      # the default filesystem folds case
    conpty: bool                # the PTY backend is ConPTY (pywinpty)
    locks_running_files: bool   # a running tree cannot be swapped in place (the update stages through runner.ps1)
    service_manager: str        # SERVICE_* or "" (none known)
    powershell: bool            # the install language: install.ps1 / uninstall.ps1 / the PowerShell bootstrap
    tray: bool                  # a system-tray icon
    display_server: str         # DISPLAY_* or "" (probed at connect)
    xdg_user_dirs: bool         # ~/.config/user-dirs.dirs names the well-known folders
    videos_folder: str          # Videos | Movies
    memory_guard: bool = False  # the memory guard runs: the reading is measured here (Linux)
    oom_score: bool = False     # /proc/self/oom_score_adj orders the kernel's last-resort kill

    @property
    def script_suffix(self) -> str:
        """The install scripts' suffix (``uninstall.sh`` / ``uninstall.ps1``)."""
        return ".ps1" if self.powershell else ".sh"


def _table() -> dict:
    linux = HostOS(
        name=LINUX, dirname=".oto-dock", exe_suffix="", venv_bin="bin",
        python_exe="python3", base_python=("bin", "python3"), posix=True,
        peercred=True, case_insensitive=False, conpty=False,
        locks_running_files=False, service_manager=SERVICE_SYSTEMD,
        powershell=False, tray=False, display_server="", xdg_user_dirs=True,
        videos_folder="Videos", memory_guard=True, oom_score=True,
    )
    darwin = HostOS(
        name=DARWIN, dirname=".oto-dock", exe_suffix="", venv_bin="bin",
        python_exe="python3", base_python=("bin", "python3"), posix=True,
        peercred=False, case_insensitive=True, conpty=False,
        locks_running_files=False, service_manager=SERVICE_LAUNCHD,
        powershell=False, tray=False, display_server=DISPLAY_QUARTZ,
        xdg_user_dirs=False, videos_folder="Movies",
    )
    windows = HostOS(
        name=WINDOWS, dirname="OtoDock", exe_suffix=".exe", venv_bin="Scripts",
        python_exe="python", base_python=("python.exe",), posix=False,
        peercred=False, case_insensitive=True, conpty=True,
        locks_running_files=True, service_manager=SERVICE_SCHTASKS,
        powershell=True, tray=True, display_server=DISPLAY_WINDOWS,
        xdg_user_dirs=False, videos_folder="Videos",
    )
    other = HostOS(
        name="", dirname=".oto-dock", exe_suffix="", venv_bin="bin",
        python_exe="python3", base_python=("bin", "python3"), posix=True,
        peercred=False, case_insensitive=False, conpty=False,
        locks_running_files=False, service_manager="", powershell=False,
        tray=False, display_server=DISPLAY_NONE, xdg_user_dirs=False,
        videos_folder="Videos",
    )
    return {LINUX: linux, DARWIN: darwin, WINDOWS: windows, "": other}


#: The rows by wire word; ``ROWS[""]`` is the row of an interpreter outside
#: the three families (POSIX facts, no service manager, no probes).
ROWS: dict = _table()
OTHER: HostOS = ROWS[""]


def family_of(sys_platform: str) -> str:
    """The family of an interpreter's ``sys.platform`` word, or ``""``."""
    if sys_platform == "win32":
        return WINDOWS
    if sys_platform == "darwin":
        return DARWIN
    if sys_platform.startswith("linux"):
        return LINUX
    return ""


def of(word) -> HostOS | None:
    """The row of a reported ``os`` word (folded: ``strip().lower()``), or
    ``None`` when unreported or unknown — an unreported OS never gets a
    POSIX fact."""
    w = str(word or "").strip().lower()
    if not w or w not in FAMILIES:
        return None
    return ROWS[w]


def host_os() -> HostOS:
    """The row of THIS interpreter. Outside the three families the ``OTHER``
    row, its name the interpreter's own ``platform.system().lower()`` — the
    wire word an exotic host always reported."""
    fam = family_of(sys.platform)
    if fam:
        return ROWS[fam]
    return dataclasses.replace(ROWS[""], name=platform.system().lower())


#: THIS machine's row — the one table every satellite module asks.
HOST: HostOS = host_os()

# Per-user install root. Dotfile on Unix, visible folder on Windows
# (dotfiles are unusual on Windows and would render as hidden in Explorer).
OTODOCK_DIRNAME = HOST.dirname

# Executable suffix, platform-aware (the venv binary subdir is ``venv_bin``).
EXE_SUFFIX = HOST.exe_suffix

# subprocess creationflags for spawning detached children on Windows
# (used by self-uninstall + self-relaunch so the child outlives the
# satellite's own exit — its own process group, not killed when we go).
# 0 on a POSIX host, so the same constant can be used unconditionally.
WINDOWS_DETACHED_FLAGS = (
    0 if HOST.posix
    else subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP  # type: ignore[attr-defined]
)


def otodock_dir() -> Path:
    """Absolute path to the per-user OtoDock root."""
    return Path.home() / OTODOCK_DIRNAME


def venv_bin(venv_dir: Path) -> Path:
    """Return the venv's binary directory (``Scripts``/Win, ``bin``/Unix)."""
    return venv_dir / HOST.venv_bin


def venv_exe(venv_dir: Path, name: str) -> Path:
    """Return path to a named venv executable. ``venv_exe(v, "pip")`` →
    ``<v>/bin/pip`` on Unix, ``<v>\\Scripts\\pip.exe`` on Windows.
    """
    return venv_bin(venv_dir) / f"{name}{EXE_SUFFIX}"


# The CLI's timeout on the permission gate and the Stop hook, and the
# tunnel's default request timeout: an hour past the platform's own wait on a
# person (its ``PROMPT_WAIT_S``, three days), so the platform answers first.
HOOK_WAIT_S = 3 * 24 * 3600 + 3600


def hook_command(hook_path: Path) -> str:
    """Build the ``settings.json::hooks.command`` string for CLAUDE hooks.

    Form: ``"<python.exe>" "<hook.py>"`` — both quoted because user home
    dirs commonly contain spaces (``C:\\Users\\First Last\\…``) and Claude
    Code's Node hook runner splits the field quote-aware on every OS.
    Codex hooks must NOT use this form on Windows — see codex_hook_command.
    """
    return f'"{sys.executable}" "{hook_path}"'


def codex_hook_command(hook_path: Path) -> str:
    """Build the ``hooks.json`` command string for CODEX hooks.

    Codex's Rust hook runner executes the string via ``sh -lc`` on POSIX
    (quote-aware — the Claude form works) but via ``cmd.exe /C <string>`` on
    Windows, where Rust's MSVC arg-escaping of a string with embedded quotes
    produces a line cmd cannot re-parse: the hook dies with exit code 1
    before Python ever starts, on EVERY tool call ("PreToolUse hook
    (failed)" spam in interactive Codex on Windows satellites; verified
    against codex-rs hooks/engine/command_runner.rs @ 0.144.x).

    Windows therefore gets a QUOTE-FREE command: the bare path of a
    pure-ASCII ``.cmd`` wrapper written next to the hook script. The wrapper
    resolves the script ``%~dp0``-relative and the interpreter through the
    ``OTO_HOOK_PY`` env var (set in the codex session env), so non-ASCII
    user paths never appear in the batch text — cmd reads batch files in
    the OEM codepage, not UTF-8. Residual limit: a ``&<>()@^|`` character
    in the .codex dir path would still defeat cmd's quote handling.
    """
    if HOST.posix:
        return hook_command(hook_path)
    wrapper = hook_path.with_suffix(".cmd")
    write_if_changed(wrapper, (
        '@if "%OTO_HOOK_PY%"=="" set "OTO_HOOK_PY=python"\r\n'
        f'@"%OTO_HOOK_PY%" "%~dp0{hook_path.name}"\r\n'
        "@exit /b %errorlevel%\r\n"
    ).encode("ascii"))
    return str(wrapper)


#: The marker in the name of an in-flight temp file of ``write_if_changed``
#: (``.<name>.oto-tmp-<hex>`` beside its target); file sync keeps these
#: host-local (``transport/file_sync.py``), as the proxy does with its own.
WRITE_TEMP_MARKER = ".oto-tmp-"
#: A temp older than this is a crashed start's; a younger one may be a
#: concurrent start's write in flight.
STALE_TEMP_S = 600.0
_REPLACE_ATTEMPTS = 3


def _holds(path: Path, data: bytes, mode: int) -> bool:
    """Whether ``path`` is a regular file holding exactly ``data`` (and, on
    POSIX, one link and ``mode``), judged on the opened descriptor: a link
    at the name is not followed, a FIFO cannot block the read."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size != len(data):
            return False
        if HOST.posix and (st.st_nlink != 1 or stat.S_IMODE(st.st_mode) != mode):
            return False
        with os.fdopen(fd, "rb") as f:
            fd = -1
            return f.read(len(data) + 1) == data
    finally:
        if fd != -1:
            os.close(fd)


def is_fresh_write_temp(entry: os.DirEntry, now: float | None = None) -> bool:
    """A temp of ``write_if_changed`` young enough to be another start's
    write in flight (a directory sweep leaves it alone)."""
    if not entry.name.startswith(".") or WRITE_TEMP_MARKER not in entry.name:
        return False
    try:
        mtime = entry.stat(follow_symlinks=False).st_mtime
    except OSError:
        return False
    return (time.time() if now is None else now) - mtime < STALE_TEMP_S


def _sweep_stale_temps(directory: Path) -> None:
    try:
        entries = os.scandir(directory)
    except OSError:
        return
    with entries:
        for entry in entries:
            if (not entry.name.startswith(".") or WRITE_TEMP_MARKER not in entry.name
                    or entry.is_dir(follow_symlinks=False) or is_fresh_write_temp(entry)):
                continue
            with contextlib.suppress(OSError):
                os.unlink(entry.path)


def _write_in_place(path: Path, data: bytes, mode: int) -> None:
    """The fallback when a rename cannot land (Windows refuses one onto a
    file another process holds open): bytes as given, no newline change."""
    with open(path, "wb") as f:
        f.write(data)
    if HOST.posix:
        with contextlib.suppress(OSError):
            path.chmod(mode)


def write_if_changed(path: Path, data: bytes, mode: int = 0o644) -> bool:
    """Make ``path`` hold ``data``; True when it was written. The twin of
    the proxy's ``core/sandbox/session_config_dir.write_if_changed``: the
    hook files are written at every session start while a sibling session
    of the dir may launch a hook from them, so an unchanged file is left
    alone and a changed one goes to a temp beside it renamed onto the name
    (a reader sees the old file or the new one, never a part; a link at the
    name is replaced, never followed; a directory there is removed). On
    POSIX the name must then hold the temp's own inode or the same bytes a
    concurrent start wrote, else the write is retried. On Windows a rename
    onto a file another process holds open fails: three tries 50 ms apart,
    then the file is written in place, as before."""
    if _holds(path, data, mode):
        return False
    _sweep_stale_temps(path.parent)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
             | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    for _ in range(_REPLACE_ATTEMPTS):
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        tmp = path.with_name(f".{path.name}{WRITE_TEMP_MARKER}{secrets.token_hex(6)}")
        fd = os.open(tmp, flags, 0o600)
        try:
            if HOST.posix:
                os.fchmod(fd, mode)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            if not HOST.posix:
                os.close(fd)
                fd = -1
            for attempt in range(3):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:
                    if HOST.posix or attempt == 2:
                        raise
                    time.sleep(0.05)
            if not HOST.posix:
                return True
            mine = os.fstat(fd)
            try:
                there = os.lstat(path)
            except FileNotFoundError:
                there = None
            if (there is not None and (there.st_ino, there.st_dev) == (mine.st_ino, mine.st_dev)
                    and mine.st_nlink == 1):
                return True
        except PermissionError:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            if HOST.posix:
                raise
            _write_in_place(path, data, mode)
            return True
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
            raise
        finally:
            if fd != -1:
                os.close(fd)
        if _holds(path, data, mode):
            return True
        logging.getLogger("satellite").warning(
            "%s was replaced or linked during its write; writing it again", path,
        )
        with contextlib.suppress(OSError):
            os.unlink(path)
    raise RuntimeError(f"Refusing {path}: it was replaced during every write (possible tampering)")


def write_command_wrappers(config_dir: Path, wrappers: dict) -> None:
    """Write the start payload's ``command_wrappers`` (``bin/gh``,
    ``bin/gh.cmd``: the shims that hand a command to the credential helper
    beside them) under the session's config dir, executable on POSIX, bytes
    as sent (the Windows one is CRLF). Their directory holds exactly them
    afterwards, the twin of the proxy's rule for a sandbox: an entry left
    there by anything else is removed (a subdirectory whole), a link or a
    directory at a wrapper's name replaced. A name without a directory is
    dropped, so the config dir itself is never cleared; a payload without
    wrappers (an older proxy) changes nothing."""
    wanted: dict[Path, str] = {}
    for relpath, content in (wrappers or {}).items():
        if not relpath or not content or not isinstance(relpath, str) or not isinstance(content, str):
            continue
        rel = Path(relpath)
        if rel.is_absolute() or len(rel.parts) < 2 or ".." in rel.parts or "." in rel.parts:
            continue
        wanted[rel] = content
    for parent in {rel.parent for rel in wanted}:
        bin_dir = config_dir / parent
        if bin_dir.is_symlink() or (bin_dir.exists() and not bin_dir.is_dir()):
            bin_dir.unlink()
        bin_dir.mkdir(parents=True, exist_ok=True)
        keep = {rel.name for rel in wanted if rel.parent == parent}
        with os.scandir(bin_dir) as entries:
            for entry in entries:
                if entry.name in keep and entry.is_file(follow_symlinks=False):
                    continue
                if is_fresh_write_temp(entry):
                    continue
                # A concurrent start of the scope may remove the same entry.
                with contextlib.suppress(FileNotFoundError):
                    if entry.is_dir(follow_symlinks=False):
                        shutil.rmtree(entry.path)
                    else:
                        os.unlink(entry.path)
    for rel, content in wanted.items():
        write_if_changed(config_dir / rel, content.encode("utf-8"), 0o755)


def session_tools_env(env: dict, config_dir: Path) -> dict:
    """The variables git's credential helper and the command wrappers expand
    (``OTO_HOOKS_DIR`` the dir the scripts were written into, ``OTO_HOOK_PY``
    this satellite's interpreter) and the wrappers' directory first on
    PATH. Applied after the path translation, so a machine path stays as it
    is; the proxy ships both variables in virtual form for a satellite that
    lacks this function."""
    env["OTO_HOOKS_DIR"] = str(config_dir)
    env["OTO_HOOK_PY"] = sys.executable
    env["PATH"] = str(config_dir / "bin") + os.pathsep + env.get("PATH", "")
    return env


def kill_process_tree(pid: int, timeout: float = 5.0) -> None:
    """Terminate a process and all descendants, best-effort.

    On Windows, ``claude.CMD`` runs via ``cmd.exe`` which spawns
    ``node.exe`` — ``proc.terminate()`` only kills the shim and orphans
    node. psutil walks the tree so we get all of them.

    psutil is a hard runtime requirement (see requirements.txt). If
    import fails we raise rather than silently orphaning processes.
    """
    import psutil  # raises ImportError loudly if missing

    try:
        parent = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return

    try:
        descendants = parent.children(recursive=True)
    except psutil.NoSuchProcess:
        descendants = []

    # Terminate children first so they don't get reparented mid-cleanup.
    for proc in descendants:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            proc.terminate()
    with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
        parent.terminate()

    _, alive = psutil.wait_procs([parent] + descendants, timeout=timeout)
    for proc in alive:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            proc.kill()


def snapshot_descendants(pid: int) -> list:
    """Snapshot a live process's descendant processes for later reaping.

    MUST be called while ``pid`` is still alive: once a parent exits, its
    children are reparented (Unix) or orphaned (Windows) and can no longer be
    enumerated from the parent. Capturing the ``psutil.Process`` objects up
    front lets the caller gracefully exit the parent (e.g. let claude flush and
    persist its session for ``--resume``) and *then* reap any MCP children the
    parent left running. Returns ``[]`` if the process is already gone.
    """
    import psutil  # hard runtime requirement (see kill_process_tree)

    try:
        return psutil.Process(pid).children(recursive=True)
    except psutil.NoSuchProcess:
        return []


def reap_descendants(procs: list, timeout: float = 5.0) -> None:
    """Terminate then kill a previously-snapshotted descendant list.

    Best-effort companion to :func:`snapshot_descendants`. Reaping leaked MCP
    children matters most on Windows, where a still-running ``.exe``/``.pyd``
    keeps its parent directory locked — which blocks the in-place MCP-update
    swap (``os.replace``/rename both fail with ``WinError 5``). No-op on an
    empty list.
    """
    if not procs:
        return
    import psutil

    for proc in procs:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            proc.terminate()
    _, alive = psutil.wait_procs(procs, timeout=timeout)
    for proc in alive:
        with contextlib.suppress(psutil.NoSuchProcess, psutil.AccessDenied):
            proc.kill()


def atomic_replace(src: Path, dst: Path, *, attempts: int = 3, delay: float = 0.2) -> None:
    """``os.replace(src, dst)`` with retry on Windows.

    Antivirus and Windows Defender briefly hold handles on freshly-
    written executables, raising ``PermissionError`` from ``os.replace``.
    Three 200ms retries clears the typical scan window. On Unix the
    first attempt succeeds and we never sleep.
    """
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except (PermissionError, OSError):
            if attempt == attempts - 1 or not HOST.locks_running_files:
                raise
            time.sleep(delay)


def force_rmtree(path: Path, *, attempts: int = 12, delay: float = 0.5) -> None:
    """``shutil.rmtree`` with aggressive retry + ``rmdir /s /q`` fallback.

    Unlike ``shutil.rmtree(..., ignore_errors=True)`` which silently
    leaves partial state behind, this raises on persistent failure so
    the caller knows the directory wasn't fully cleared. Critical for
    the satellite MCP install path: a stale ``<name>.new/`` dir from a
    prior failed install causes the next attempt to extract over a
    broken venv, manifesting as cryptic uv "Failed to inspect Python
    interpreter" errors with no obvious cause.

    On Windows, Defender / Search-Indexer / explorer.exe / antivirus
    can hold handles on freshly-written Python venv files for
    several seconds — especially right after MCP install creates a
    venv with newly-written ``python.exe``. Real-world testing showed
    5×200ms was not enough; 12×500ms (~6s total) covers the typical
    Defender scan window.

    If ``shutil.rmtree`` still fails after all Python-side retries,
    on Windows we fall back to ``cmd.exe /c rmdir /s /q`` which uses
    the Win32 file APIs directly (no Python file-handle layer). This
    sometimes succeeds when ``shutil.rmtree`` gives up because cmd's
    rmdir handles read-only attributes and some lock types better.

    On Unix the first attempt succeeds and we never sleep.

    Returns silently if ``path`` doesn't exist (idempotent).
    """
    import shutil
    import subprocess

    if not path.exists():
        return
    last_err: Exception | None = None
    for attempt in range(attempts):
        try:
            shutil.rmtree(path)
            return
        except (PermissionError, OSError) as e:
            last_err = e
            if attempt == attempts - 1 or not HOST.locks_running_files:
                break
            time.sleep(delay)

    # On Windows: last-ditch ``cmd /c rmdir /s /q``. cmd's rmdir
    # uses the Win32 file APIs directly and sometimes succeeds when
    # ``shutil.rmtree`` (which goes through Python's path-handling
    # layer) gives up — particularly for read-only attributes and
    # some lock types. Synchronous; ~5s timeout for large trees.
    if HOST.locks_running_files and path.exists():
        try:
            r = subprocess.run(
                ["cmd.exe", "/c", "rmdir", "/s", "/q", str(path)],
                capture_output=True,
                timeout=30,
                check=False,
            )
            if not path.exists():
                return
            # rmdir failed too — surface its stderr in the raise so the
            # caller's log has both Python's and cmd's diagnostics.
            cmd_err = r.stderr.decode("utf-8", errors="replace").strip()
            if cmd_err:
                last_err = OSError(
                    f"{type(last_err).__name__}: {last_err}; "
                    f"cmd.exe rmdir fallback: {cmd_err}"
                )
        except (subprocess.TimeoutExpired, OSError) as e:
            last_err = OSError(f"{last_err}; rmdir fallback raised: {e}")

    if last_err is not None:
        raise last_err


def _ps_squote(s: str) -> str:
    """Single-quote a value for embedding in a PowerShell ``-Command`` snippet."""
    return "'" + str(s).replace("'", "''") + "'"


def windows_schedule_oneshot(
    task_name: str, execute: str, argument: str, delay_s: int,
) -> tuple[bool, str]:
    """Register a one-shot per-user Scheduled Task (Windows), locale-safe.

    Replaces the old ``schtasks /Create /SC ONCE /SD <date> /ST <time>`` form,
    which had TWO landmines:

      * ``/SD`` is parsed in the SYSTEM LOCALE's short-date format. The
        hardcoded ``%m/%d/%Y`` failed on any non-US locale (``dd/MM/yyyy``)
        whenever the day was > 12 ("ERROR: Invalid Start Date.") — the task
        was never created, so the satellite silently stayed DOWN after an
        auto-update (the Win11/Greek-locale "doesn't autostart" bug; en-US
        machines were immune).
      * ``/ST`` is minute-granularity (floors to ``HH:MM:00``), which forced
        the 70 s delay workaround.

    ``New-ScheduledTaskTrigger -Once -At`` takes a real DateTime — no locale
    string parsing, second precision. Default principal = current user,
    interactive token, RunLevel Limited (same as the old ``/RU … /IT
    /RL LIMITED``). Synchronous and fast — safe to call from a dying daemon
    before its ``os._exit``.

    Returns ``(ok, detail)`` — ``detail`` carries rc/stdout/stderr on failure.
    """
    ps = (
        "$ErrorActionPreference='Stop';"
        f"$t=New-ScheduledTaskTrigger -Once -At (Get-Date).AddSeconds({int(delay_s)});"
        f"$a=New-ScheduledTaskAction -Execute {_ps_squote(execute)}"
        f" -Argument {_ps_squote(argument)};"
        # With no settings Windows refuses the start on battery and never
        # makes a missed one up: the main task's three settings.
        "$s=New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries"
        " -DontStopIfGoingOnBatteries -StartWhenAvailable;"
        f"Register-ScheduledTask -TaskName {_ps_squote(task_name)}"
        " -Trigger $t -Action $a -Settings $s -Force | Out-Null"
    )
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=60, check=False, text=True,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError) as e:
        return False, f"powershell spawn failed: {e}"
    if r.returncode != 0:
        return False, (
            f"rc={r.returncode} out={(r.stdout or '').strip()!r} "
            f"err={(r.stderr or '').strip()!r}"
        )
    return True, ""


# --- One program per install ---------------------------------------------------

#: The install's lock file, under its OtoDock folder (``hold_install_lock``).
INSTALL_LOCK_NAME = "satellite.lock"
#: How long a second program waits for the lock before it leaves, and how
#: often it tries meanwhile: an update's restart frees it within seconds.
INSTALL_LOCK_WAIT_S = 60.0
_INSTALL_LOCK_TRY_S = 1.0
#: The byte the Windows lock takes: past the process id the file holds, since
#: a byte lock there is mandatory and would hide the number from a second
#: program.
_WINDOWS_LOCK_BYTE = 4096
#: The lock's file, open for the whole life of the program that holds it.
_install_lock_fd: int | None = None


def _try_install_lock(fd: int) -> None:
    """One non-blocking try of the install's lock on ``fd``; raises
    ``OSError`` when it is not taken. Windows' blocking form answers
    ``EDEADLOCK`` after its own ten tries, which would read as "start anyway",
    so only the non-blocking form is ever called."""
    if HOST.posix:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    else:
        import msvcrt
        os.lseek(fd, _WINDOWS_LOCK_BYTE, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]


def _install_lock_held(exc: OSError) -> bool:
    """Whether a failed try means another process holds the lock: ``flock``'s
    ``EWOULDBLOCK``/``EAGAIN`` on POSIX, ``_locking``'s ``EACCES`` (a locking
    violation) on Windows. Anything else is a home with no locks."""
    import errno
    held = (errno.EWOULDBLOCK, errno.EAGAIN) if HOST.posix else (errno.EACCES,)
    return exc.errno in held


def hold_install_lock(wait_s: float | None = None) -> bool:
    """One program per install. The first program to start holds
    ``<otodock dir>/satellite.lock`` with the system's own file lock for its
    whole life, and the system frees it when the process ends, however it
    ends. A second program tries again every second for ``wait_s`` (an
    update's restart frees it within seconds), then writes one line naming
    the running program's process and answers False: it stops with exit
    code 0. Never raises: any failure other than "another process holds it"
    (the open, the lock call, the write of the number) starts the program
    with one log line. The process id in the file is for that line alone;
    nothing judges by it."""
    global _install_lock_fd
    wait = INSTALL_LOCK_WAIT_S if wait_s is None else wait_s
    path = otodock_dir() / INSTALL_LOCK_NAME
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        logger.warning("The install's lock %s could not be opened (%s): this program starts without it", path, exc)
        return True
    deadline = time.monotonic() + wait
    while True:
        try:
            _try_install_lock(fd)
            break
        except OSError as exc:
            if not _install_lock_held(exc):
                logger.warning("The install's lock %s cannot be taken here (%s): this program starts without it",
                               path, exc)
                os.close(fd)
                return True
        except Exception as exc:  # noqa: BLE001  # a lock that cannot be read never stops the program
            logger.warning("The install's lock %s failed (%s): this program starts without it", path, exc)
            os.close(fd)
            return True
        if time.monotonic() >= deadline:
            holder = ""
            with contextlib.suppress(Exception):
                os.lseek(fd, 0, os.SEEK_SET)
                holder = os.read(fd, 64).decode("ascii", "replace").strip().split("\n")[0]
            os.close(fd)
            logger.warning("Another OtoDock program already runs for this install, process %s. This one stops.",
                           holder or "unknown")
            return False
        time.sleep(_INSTALL_LOCK_TRY_S)
    _install_lock_fd = fd
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        if HOST.posix:
            os.ftruncate(fd, len(f"{os.getpid()}\n"))
    except OSError as exc:
        logger.warning("The install's lock %s holds no process number (%s)", path, exc)
    return True


def relaunch_self() -> None:
    """(Re)start the satellite via the per-user service manager.

    Called after a clean ``exit(0)`` that still needs a respawn the service
    manager won't do on its own — an auto-update apply or a boot-guard
    rollback. The caller performs the actual ``sys.exit(0)`` AFTER this
    returns, so the exit stays visible at the call site.

      * Linux:   no-op. The systemd *user* unit's ``Restart=always``
                 respawns us the instant we exit.
      * macOS:   ``launchctl kickstart`` the per-user LaunchAgent.
      * Windows: the logon Scheduled Task restarts neither a clean
                 ``exit(0)`` nor a program that started and exited with an
                 error, AND it runs the
                 daemon inside a kill-on-close Job Object — so a plain detached
                 child (``DETACHED_PROCESS`` is NOT breakaway) is killed the
                 instant we exit and the relaunch never fires. We instead
                 register a **one-shot Scheduled Task in its own fresh job**
                 (``windows_schedule_oneshot`` — locale-safe, second-precision)
                 that ``schtasks /Run``s the logon task ~30 s after we're gone —
                 by then our instance has exited, so ``IgnoreNew`` lets a fresh
                 one start.

                 BOUNDARY GOTCHA: a fix here only takes effect from the update
                 where the ALREADY-running code has it. The update that first
                 installs it is relaunched by the OLD code, so THAT one may
                 still need a one-time manual start; every update after
                 self-restarts.
    """
    if HOST.service_manager == SERVICE_SCHTASKS:
        ok, detail = windows_schedule_oneshot(
            "OtoDockSatelliteRelaunch",
            "schtasks.exe", "/Run /TN OtoDockSatellite",
            delay_s=30,
        )
        if ok:
            logger.info(
                "relaunch: scheduled OtoDockSatelliteRelaunch (+30s, locale-safe)"
            )
        else:
            # Make the failure VISIBLE, then use the last-ditch fallback
            # (kill-prone — the detached child shares our Job Object — but
            # better than nothing).
            logger.error(
                "relaunch: one-shot task create failed (%s) — falling back "
                "to detached PowerShell /Run", detail,
            )
            subprocess.Popen(
                ["powershell.exe", "-NoProfile", "-Command",
                 "Start-Sleep -Seconds 3; schtasks /Run /TN OtoDockSatellite"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=WINDOWS_DETACHED_FLAGS,
            )
    elif HOST.service_manager == SERVICE_LAUNCHD:
        subprocess.Popen(
            ["launchctl", "kickstart", "-k",
             f"gui/{os.getuid()}/com.otodock.satellite"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    # Linux: intentionally nothing — Restart=always handles the respawn.


_WINDOWS_TASK_NAME = "OtoDockSatellite"

# Canonical start-tray.vbs — MUST match install.ps1's heredoc so the heal
# below and the installer converge on identical content.
_START_TRAY_VBS = (
    "' OtoDock Satellite -- silent tray launcher (no console window). Starts the\r\n"
    "' daemon via its logon Scheduled Task: launches it if it was Quit, no-ops if\r\n"
    "' already running. Invoked by the Start Menu shortcut.\r\n"
    'CreateObject("WScript.Shell").Run "schtasks /Run /TN OtoDockSatellite", 0, False\r\n'
)


def ensure_windows_install_artifacts() -> None:
    """Converge install-time Windows artifacts that auto-update never touches.

    The logon-task definition, the silent ``start-tray.vbs`` launcher and the
    Start-Menu shortcut are written by ``install.ps1`` at INSTALL time only —
    an auto-update swaps ``satellite\\`` but re-registers none of them. A
    machine whose task action predates the ``conhost --headless`` form hosts
    the daemon in a VISIBLE terminal window (Windows Terminal — Win11's
    default console host — ignores ``-WindowStyle Hidden`` for scheduled
    tasks; closing the window kills the satellite). Runs at every daemon
    start, best-effort, each piece independent:

      1. Task action not the canonical ``conhost.exe --headless powershell …``
         → ``Set-ScheduledTask`` with the canonical action (triggers/settings/
         principal preserved; the RUNNING instance is unaffected — takes
         effect next start).
      2. ``start-tray.vbs`` missing or stale → rewrite.
      3. Start-Menu ``OtoDock Satellite.lnk`` missing or mis-targeted →
         (re)write.
    """
    if HOST.posix:
        return
    oto = otodock_dir()
    runner = oto / "satellite" / "runner.ps1"

    # 1. Logon-task action — converge on the canonical headless form:
    #    `conhost.exe --headless powershell.exe … runner.ps1`. Win11 delegates
    #    console apps to Windows Terminal by default, and WT IGNORES the
    #    powershell -WindowStyle Hidden for scheduled tasks — the daemon ran
    #    inside a VISIBLE terminal window that killed it when closed (Win10's
    #    legacy conhost honors the hide, hence the machine split). A headless
    #    classic console shows no window under either terminal; conhost
    #    passes the child's exit code on to the task's result.
    try:
        r = subprocess.run(
            ["schtasks", "/Query", "/TN", _WINDOWS_TASK_NAME, "/XML"],
            capture_output=True, timeout=20, check=False, text=True,
        )
        xml = r.stdout or ""
        if r.returncode == 0 and (
            "conhost" not in xml.lower() or "--headless" not in xml
        ):
            canonical = (
                f'--headless powershell.exe -NoProfile -ExecutionPolicy Bypass '
                f'-WindowStyle Hidden -File "{runner}"'
            )
            ps = (
                "$ErrorActionPreference='Stop';"
                "$a=New-ScheduledTaskAction -Execute 'conhost.exe'"
                f" -Argument {_ps_squote(canonical)}"
                f" -WorkingDirectory {_ps_squote(str(oto))};"
                f"Set-ScheduledTask -TaskName {_ps_squote(_WINDOWS_TASK_NAME)}"
                " -Action $a | Out-Null"
            )
            rc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, timeout=60, check=False, text=True,
            )
            if rc.returncode == 0:
                logger.info(
                    "install-heal: task action converged to conhost --headless "
                    "(next start runs windowless)"
                )
            else:
                logger.warning(
                    "install-heal: task action update failed rc=%s err=%r",
                    rc.returncode, (rc.stderr or "").strip(),
                )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        logger.debug("install-heal: task check skipped", exc_info=True)

    # 2. Silent launcher script.
    vbs = oto / "start-tray.vbs"
    try:
        current = ""
        if vbs.exists():
            current = vbs.read_text(encoding="utf-8", errors="replace")
        if current.replace("\r\n", "\n") != _START_TRAY_VBS.replace("\r\n", "\n"):
            vbs.write_text(_START_TRAY_VBS, encoding="ascii", newline="")
            logger.info("install-heal: start-tray.vbs (re)written")
    except OSError:
        logger.debug("install-heal: vbs write skipped", exc_info=True)

    # 3. Start-Menu shortcut — create if missing (pre-0.5.4 installs never
    #    had one) AND validate an existing one (rewrite unless it points at
    #    wscript + start-tray.vbs — a stale/manual shortcut targeting
    #    runner.ps1 directly bypasses the task entirely).
    try:
        appdata = os.environ.get("APPDATA") or ""
        if appdata:
            lnk = (
                Path(appdata) / "Microsoft" / "Windows" / "Start Menu"
                / "Programs" / "OtoDock Satellite.lnk"
            )
            ico = oto / "satellite" / "bin" / "otodock.ico"
            icon_line = (
                f"$l.IconLocation={_ps_squote(str(ico))};" if ico.exists() else ""
            )
            # One PS pass: load-or-create, check canonical target, fix if off.
            ps = (
                "$ErrorActionPreference='Stop';"
                "$w=New-Object -ComObject WScript.Shell;"
                f"$l=$w.CreateShortcut({_ps_squote(str(lnk))});"
                "$base=[System.IO.Path]::GetFileName($l.TargetPath);"
                f"$ok=($base -ieq 'wscript.exe') -and "
                "($l.Arguments -like '*start-tray.vbs*');"
                "if (-not $ok) {"
                "$l.TargetPath='wscript.exe';"
                f"$l.Arguments={_ps_squote(chr(34) + str(vbs) + chr(34))};"
                f"$l.WorkingDirectory={_ps_squote(str(oto))};"
                + icon_line +
                "$l.Description='Start the OtoDock Satellite "
                "(connects in the background; no window)';"
                "$l.Save();"
                "Write-Output 'FIXED'"
                "}"
            )
            rc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", ps],
                capture_output=True, timeout=60, check=False, text=True,
            )
            if rc.returncode == 0:
                if "FIXED" in (rc.stdout or ""):
                    logger.info("install-heal: Start-Menu shortcut (re)written")
            else:
                logger.warning(
                    "install-heal: shortcut check failed rc=%s err=%r",
                    rc.returncode, (rc.stderr or "").strip(),
                )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        logger.debug("install-heal: shortcut skipped", exc_info=True)


_DEFAULT_CONFIG_PATH = otodock_dir() / "satellite.conf"

# Wire-protocol version (satellite <-> proxy). The proxy refuses to drive a
# satellite older than its MIN_SATELLITE_VERSION (proxy/ws/satellite.py). Bump
# this on any change to the satellite<->proxy contract; a purely additive frame
# an older proxy can safely ignore needs a bump only when the proxy must gate
# behaviour on it (e.g. satellite_supports_pty). Per-change history is in git.
SATELLITE_VERSION = "0.5.218"
SHARED_CLI_START_SETTINGS_HASH = "dcfa53370700f3ef50f37897fbe9bf0ea1288f6009afd49e9f5d167a753360f6"
SHARED_CODEX_START_SETTINGS_HASH = "e2b4a401409ea7d7328b0ece507ed080b5f14aad831c435a504318cb328c9482"
SHARED_SYNC_RULES_HASH = "23a46405e2ce8ceac31d9236fca5e1e84ae3174c6d40752554ea15e81c3e2162"
SHARED_FILE_HASH_HASH = "669db9c0d7435a2145485b1bb25827f24c64ffcc6ec99a5e1beb505db6782759"
SHARED_MCP_PIN_HASH = "de9087df4defcd6d7e8fa4ba48691f3c59489e30798cef8ae7adfbc53b1fc515"
SHARED_SESSION_HOME_HASH = "0662aeb73e17d310b58bbfd557ed3ec6c28e8ffaffa992869ddfc1bb41520c1b"
SHARED_SESSION_TEXT_HASH = "8b321254917fd39578469127c1e0ddcd962063c972e0cb21dc3c253b7557ec90"
SHARED_OUTBOUND_URL_HASH = "15bd622f4277bda4ef2a8fa2365c8b9301f81d419dd26385eb20f1e24056b12f"
SHARED_EXIT_AUTHORITY_HASH = "5752e2ea4f8eba4f0195c4d80f0c7064af6eec01b0b35de2bc3d6148960c006d"
SHARED_EXIT_RELAY_HASH = "c8d87872160a401d8aa6d9bff451e65acc33e78c1dda55da5b6f2cde8a3ce40e"
SHARED_HOST_RESOURCES_HASH = "a845ce9d3487477cdf08cabaaee6f7a14b89927792f5d723ef4b1535187b2d3b"
SHARED_SANDBOX_NET_HASH = "de1c6df674edf8e849c03b3af5c4c1dfffd84217e1645a40abbb271f7ec50f00"
SHARED_SANDBOX_RENDER_HASH = "daffd0bfd55601f984e61b919f352f9f08a0b05945f1ee782a3e69d291631900"
SHARED_LOOP_WATCHDOG_HASH = "3627e437d8e1d3c373c2a4f96a9f0cfe3978be4050850e56e71764f3358d2dc4"
SHARED_LAYOUT_HASH = "b983d50ef585f7f99913275933811903696633aa34de78631d64d385cc6bdc54"
SHARED_TERMINAL_QUERIES_HASH = "3cbc0e533e4aef2d4a532f7e97117bb30a1cdc4bfcf73bad82aee1385e95e0ac"
SHARED_STDIO_INTERCEPTOR_HASH = "2791a3f11cbd50410443b53c9247943a0e67e042084bf680bc95df17a712f1b0"
SHARED_CODEX_APPROVALS_HASH = "f99698b5adec30fe7ad1c7e500b39cee7bdb0f35f74bc75c2df51079544cb5f1"
SHARED_APP_SERVER_CLIENT_HASH = "fd47d77ad68d1cb6fd9c3e1955401969c586a5f2b945c4a8f58c7e448f9f509b"
SHARED_MCP_SYSTEM_DEPS_HASH = "a6de0494fcbd81b19397b9d9512156b2d63dfc65d4f102b13446ae0eac1051fe"
SHARED_MCP_INSTALLER_HASH = "b27d1abd9b9dc658dafd927ab1bb76c107a1ac94a9151594d827c4c60737cc35"


def _default_cli_bins() -> dict[str, str]:
    """Every engine's binary hint defaults to the bare binary name (PATH)."""
    return {e.binary: e.binary for e in ENGINES.values()}


#: The ``[satellite] kind`` word of a compute machine's configuration file.
COMPUTE_KIND = "compute"
#: The ``[satellite] files`` word of a compute machine on another host, which
#: keeps its own copy of the folders.
OWN_FILES = "own"
#: The ``[satellite] tools`` word of the install's own compute machine, which
#: builds and keeps the community tools in a folder of its own.
OWN_TOOLS = "own"


@dataclass
class SatelliteConfig:
    machine_id: str
    machine_secret: str
    platform_url: str
    agents_dir: Path
    mcps_dir: Path
    # Per-engine binary hints from ``satellite.conf`` (each engine's row names
    # its INI section and key), keyed by the binary name the pin reconcile and
    # the spawns resolve. The pin-verified path wins over the hint.
    cli_bins: dict[str, str] = field(default_factory=_default_cli_bins)
    # Opt-in for plaintext ws:// to a publicly-resolving host (split-horizon
    # DNS / VPN overlays) — without it the daemon refuses that transport
    # (transport/ws_client.assert_transport_secure).
    allow_insecure_transport: bool = False
    # ``[satellite] kind = compute``: this process runs the platform's own
    # sessions in the platform's sandbox, reading the platform's agents and
    # tools folders itself (``sessions/sandbox_host.py``). It takes no files,
    # no tools, no code and no uninstall from the link, and it writes
    # nothing into the folders on its own.
    compute: bool = False
    # ``[satellite] files = own`` with ``kind = compute``: a compute machine
    # on another host. Its folders are its own copy, which the platform syncs
    # as it does a paired machine's: it takes files and tools from the link,
    # and reports its sessions' changes. Its sessions still run in the
    # platform's sandbox.
    own_copy: bool = False
    # ``[satellite] tools = own`` with ``kind = compute`` and no ``files = own``:
    # the install's own compute machine keeps the community tools itself. Its
    # ``mcps/community`` folder is its own (a volume of its own), it takes the
    # tool frames from the link and builds each tool in its sandbox. The agents
    # folder and every other tools folder stay the platform's.
    own_tools: bool = False

    def bin_hint(self, binary: str) -> str:
        """The configured hint for ``binary`` (``claude`` / ``codex``), else
        the bare name."""
        return self.cli_bins.get(binary) or binary


def load_config(path: Path | None = None, *, machine_secret: str | None = None) -> SatelliteConfig:
    """Load configuration from INI file. ``machine_secret``: the secret when
    the file holds none (a compute machine on another server takes it on a
    pipe, ``compute_link.take_secret``)."""
    config_path = path or _DEFAULT_CONFIG_PATH
    if not config_path.exists():
        raise FileNotFoundError(
            f"Config file not found: {config_path}\n"
            f"Run the installer or create {config_path} manually."
        )

    cp = configparser.ConfigParser()
    # ``utf-8-sig`` transparently strips a UTF-8 BOM if present. PS 5.1's
    # ``Set-Content -Encoding UTF8`` writes BOM by default; the Windows
    # installer now uses BOM-less UTF-8, but tolerating BOM here means
    # a hand-edited conf doesn't break the satellite at startup.
    cp.read(config_path, encoding="utf-8-sig")

    sat = cp["satellite"]
    agents_str = sat.get("agents_dir") or ""
    mcps_str = sat.get("mcps_dir") or ""
    compute = (sat.get("kind", fallback="") or "").strip().lower() == COMPUTE_KIND
    own_copy = compute and (sat.get("files", fallback="") or "").strip().lower() == OWN_FILES
    return SatelliteConfig(
        machine_id=sat["machine_id"],
        machine_secret=sat["machine_secret"] if machine_secret is None else machine_secret,
        platform_url=sat["platform_url"],
        agents_dir=(
            Path(agents_str).expanduser() if agents_str
            else otodock_dir() / "agents"
        ),
        mcps_dir=(
            Path(mcps_str).expanduser() if mcps_str
            else otodock_dir() / "mcps"
        ),
        # The INI sections and keys are the engine rows' — an installed file's
        # vocabulary ([cli] claude_bin, [codex] codex_bin), kept as written.
        cli_bins={
            e.binary: cp.get(e.conf_section, e.conf_key, fallback=e.binary)
            for e in ENGINES.values()
        },
        allow_insecure_transport=sat.getboolean(
            "allow_insecure_transport", fallback=False,
        ),
        compute=compute,
        own_copy=own_copy,
        own_tools=(compute and not own_copy
                   and (sat.get("tools", fallback="") or "").strip().lower() == OWN_TOOLS),
    )

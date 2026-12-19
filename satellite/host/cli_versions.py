"""Pin-and-freeze: make every spawn use the platform-pinned Claude/Codex CLI.

The proxy ships its pinned CLI versions (VERSIONS.md) in the WS ``auth_result``
(``cli_pins``). This module is the authority on WHICH binary satisfies a pin:

- ``set_pins`` records the pins synchronously at auth parse — before the WS
  message loop starts, so spawn commands (which only arrive through that loop)
  can always consult them.
- ``reconcile_cli_versions`` (off-thread, fail-open) scans candidate binaries
  and verifies ``--version`` against the pin; only when NO candidate matches
  does it npm-install. The verified binary's absolute path is recorded
  in-process.
- ``resolve_spawn_bin``/``resolve_spawn_bin_async`` are what session spawns
  call: verified path → configured hint (``satellite.conf``) → bare name. The
  async form additionally runs a fast candidate-verify on first spawn when the
  reconcile hasn't landed yet, so a session never starts on a stale binary
  merely because npm is slow.

PATH is deliberately NOT the authority: the incident class this prevents is a
stale native-installer copy shadowing the pinned one (installer shells and the
service see different PATHs, and ``satellite.conf`` used to freeze whatever
``command -v`` hit at install time). With no pin shipped, the configured hint
keeps full authority — private setups behave exactly as before.

The CLIs' own auto-update is disabled (Claude: ``autoUpdates: false`` in
settings.json + ``DISABLE_AUTOUPDATER=1`` env; Codex has no silent updater), so
the reconcile is the ONLY thing that ever changes the installed version.

Fail-open by design: any error (npm missing, registry unreachable, version
unparseable, install non-zero) is logged and swallowed — it must NEVER block
the WS connection or the session loop.
"""
import asyncio
import errno
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import NamedTuple

from .. import config
from ..engines import ENGINES

logger = logging.getLogger("satellite")

_VER_RE = re.compile(r"(\d+\.\d+\.\d+)")

# Per-user npm prefix the reconcile falls back to when the GLOBAL prefix
# isn't writable by the service user — the normal state on Linux with the
# NodeSource packages (prefix ``/usr``, root-owned; the satellite runs
# sudo-less), and on a Mac whose Homebrew belongs to another account (the
# installer leaves the CLIs to this road there). Windows' prefix is the
# user's own. ``ensure_user_npm_bin_on_path`` (called at satellite startup)
# makes binaries installed here resolvable by every spawn.
_USER_NPM_PREFIX = Path.home() / ".npm-global"

# cli_pins key -> (npm package, bin name on PATH) — each engine's row.
_PACKAGES = {e.pin_key: (e.npm_package, e.binary) for e in ENGINES.values()}
_PIN_KEY_TO_BIN = {key: bin_name for key, (_pkg, bin_name) in _PACKAGES.items()}

# Module state. Writes go through _state_lock; readers are lock-free — every
# mutation replaces a whole dict value (single item assignment, atomic under
# the GIL), never edits an entry in place.
_pins: dict[str, str] = {}          # bin name -> pinned version
_config_bins: dict[str, str] = {}   # bin name -> satellite.conf hint
_verified: dict[str, dict] = {}     # bin name -> {"path": ..., "version": ...}
_state_lock = threading.Lock()
_reconcile_lock = threading.Lock()  # single-flight reconcile passes

# Last pin map we fully reconciled — skips redundant full passes on reconnect
# storms. Only set after a clean pass so a failed install retries.
_last_reconciled: dict = {}

# Throttle for the spawn-time fast verify: when it fails (binary genuinely
# absent), don't re-pay the probe cost on every spawn.
_FAST_VERIFY_RETRY_S = 30.0
_fast_verify_attempted: dict[str, float] = {}

# What the last failed scan actually found (first candidate = what spawn
# resolution would pick): feeds the cli_status report for a pinned-but-
# unverified CLI so the platform sees the REAL version running, not a blank.
_unverified_probe: dict[str, dict] = {}


def ensure_user_npm_bin_on_path() -> None:
    """Prepend ``~/.npm-global/bin`` to this process's PATH when it exists.

    Called once at satellite startup, BEFORE any session/MCP spawn: children
    inherit the augmented PATH, so CLIs installed via the per-user fallback
    below resolve exactly like globally-installed ones. No-op when the dir
    doesn't exist or is already on PATH.
    """
    bin_dir = str(_USER_NPM_PREFIX / "bin")
    if not os.path.isdir(bin_dir):
        return
    path = os.environ.get("PATH", "")
    if bin_dir in path.split(os.pathsep):
        return
    os.environ["PATH"] = bin_dir + os.pathsep + path


# The Mac's tool folders, in the order a login shell's `brew shellenv` puts
# them first: launchd starts the login item with only the system folders on
# PATH, so without these no CLI, npm, node or git of Homebrew's resolves.
_DARWIN_TOOL_DIRS = ("/opt/homebrew/bin", "/opt/homebrew/sbin", "/usr/local/bin", "/usr/local/sbin",
                     "~/.local/bin")


def ensure_darwin_tool_dirs_on_path() -> None:
    """On a Mac, put the tool folders that exist and are missing in front of
    this process's PATH, as one block in ``_DARWIN_TOOL_DIRS``'s order.

    Called once at startup with the npm one, before any spawn. The installer
    writes the same folders into the login item; a Mac paired before it did
    gets them with the update alone. No-op off macOS."""
    if config.HOST.name != config.DARWIN:
        return
    path = os.environ.get("PATH", "")
    have = set(path.split(os.pathsep))
    add = [d for d in (os.path.expanduser(x) for x in _DARWIN_TOOL_DIRS)
           if d not in have and os.path.isdir(d)]
    if add:
        os.environ["PATH"] = os.pathsep.join([*add, path] if path else add)


def _normalize_pins(cli_pins: dict) -> dict[str, str]:
    """``{"claude_code": "x.y.z", ...}`` → ``{"claude": "x.y.z", ...}``, empties dropped."""
    out: dict[str, str] = {}
    for key, bin_name in _PIN_KEY_TO_BIN.items():
        want = str((cli_pins or {}).get(key) or "").strip()
        if want:
            out[bin_name] = want
    return out


def set_pins(cli_pins: dict, config_bins: dict[str, str] | None = None) -> None:
    """Record the platform pins (and the satellite.conf bin hints).

    Called synchronously while ``auth_result`` is parsed — the WS message loop
    (the only source of spawn commands) starts after, so resolution provably
    sees the pins from the first session of every connection.
    """
    global _pins, _config_bins
    pins = _normalize_pins(cli_pins)
    with _state_lock:
        _pins = pins
        if config_bins is not None:
            _config_bins = {k: str(v or "") for k, v in config_bins.items()}
        # A pin that disappeared hands authority back to the config hint.
        for bin_name in list(_verified):
            if bin_name not in pins:
                _verified.pop(bin_name, None)
        for bin_name in list(_unverified_probe):
            if bin_name not in pins:
                _unverified_probe.pop(bin_name, None)


def _is_windows() -> bool:
    return not config.HOST.posix


class _Probe(NamedTuple):
    """What ``--version`` said at a path: the bare x.y.z (``""`` when it
    printed none), and whether the probe RAN to a verdict. A probe that did
    not run (the machine's moment: no memory, a kill, a stall past the
    timeout) says nothing about the binary and must never read as "absent"."""

    version: str
    ran: bool


# An ``OSError`` starting the probe that is the machine's, not the binary's.
_PROBE_DID_NOT_RUN_ERRNOS = frozenset({errno.ENOMEM, errno.EAGAIN})
# Windows error codes of the same moment: not enough storage (8), out of
# memory (14), the commitment limit (1455, a paging file too small); the
# errno they map to (``EINVAL``) says nothing.
_PROBE_DID_NOT_RUN_WINERRORS = frozenset({8, 14, 1455})
# Exit codes of a process ended from outside: a node abort under memory
# pressure (134), a kill (137). A negative return code is a signal; a code
# at or above this is an NTSTATUS (an access violation, a stack overflow,
# a heap corruption: 0xC0000005, 0xC00000FD, 0xC0000374), a crash on Windows.
_PROBE_KILLED_EXITS = frozenset({134, 137})
_NTSTATUS_FLOOR = 0xC0000000


def _probe_version_at(path: str) -> _Probe:
    """Probe ``--version`` at an explicit binary path."""
    if not path:
        return _Probe("", True)
    try:
        done = subprocess.run(
            [path, "--version"], capture_output=True, text=True, timeout=15,
        )
    except subprocess.TimeoutExpired:
        return _Probe("", False)
    except OSError as e:
        # A missing binary, a denied or unrunnable file ran to a verdict:
        # the install path heals those. Only a resource failure did not.
        ran = (e.errno not in _PROBE_DID_NOT_RUN_ERRNOS
               and getattr(e, "winerror", None) not in _PROBE_DID_NOT_RUN_WINERRORS)
        return _Probe("", ran)
    except subprocess.SubprocessError:
        return _Probe("", True)
    if (done.returncode < 0 or done.returncode in _PROBE_KILLED_EXITS
            or done.returncode >= _NTSTATUS_FLOOR):
        return _Probe("", False)
    m = _VER_RE.search(done.stdout or "")
    return _Probe(m.group(1) if m else "", True)


def _npm_global_bin_dirs() -> list[str]:
    """Directories npm-installed shims may live in, most likely first."""
    dirs: list[str] = []
    npm = shutil.which("npm")
    if npm:
        try:
            prefix = subprocess.run(
                [npm, "prefix", "-g"], capture_output=True, text=True, timeout=10,
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            prefix = ""
        if prefix:
            # POSIX puts shims under <prefix>/bin; Windows npm puts them
            # directly in the prefix dir.
            dirs.append(prefix if _is_windows() else os.path.join(prefix, "bin"))
    if _is_windows():
        appdata = os.environ.get("APPDATA", "")
        if appdata:
            dirs.append(os.path.join(appdata, "npm"))
    else:
        dirs.append(str(_USER_NPM_PREFIX / "bin"))
    return dirs


def _candidates(bin_name: str, configured: str) -> list[str]:
    """Ordered candidate binaries for ``bin_name``, realpath-deduped, capped.

    Order encodes authority: previously verified path, then the operator/
    installer hint from satellite.conf, then the process PATH, then npm's
    global bin dirs (which may not be on the service PATH at all). Dedupe key
    is the REALPATH (usrmerge /bin↔/usr/bin, PATH duplicates) but the
    CANDIDATE path is what gets recorded — npm shim symlinks resolve into a
    version-specific package dir that breaks on the next upgrade.
    """
    ordered: list[str] = []

    entry = _verified.get(bin_name)
    if entry and entry.get("path"):
        ordered.append(entry["path"])

    cand = (configured or "").strip()
    if cand:
        if os.path.dirname(cand):
            ordered.append(cand)
        else:
            w = shutil.which(cand)
            if w:
                ordered.append(w)

    for d in os.environ.get("PATH", "").split(os.pathsep):
        if not d:
            continue
        w = shutil.which(bin_name, path=d)
        if w:
            ordered.append(w)

    for d in _npm_global_bin_dirs():
        if _is_windows():
            # .exe before .cmd: pywinpty's CreateProcess can't launch .cmd
            # shims, so when both verify at the pin the .exe must win.
            for ext in (".exe", ".cmd"):
                p = os.path.join(d, bin_name + ext)
                if os.path.exists(p):
                    ordered.append(p)
        else:
            p = os.path.join(d, bin_name)
            if os.path.exists(p):
                ordered.append(p)

    seen: set[str] = set()
    out: list[str] = []
    for p in ordered:
        if not p or not os.path.exists(p):
            continue
        try:
            key = os.path.realpath(p)
        except OSError:
            key = p
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
        if len(out) >= 6:
            break
    return out


def _scan_for_pin(
    bin_name: str, configured: str, want: str,
) -> tuple[str, list[tuple[str, str]], list[str]]:
    """Probe candidates in authority order; return (first match, all probed,
    the candidates whose probe did not run)."""
    probed: list[tuple[str, str]] = []
    not_run: list[str] = []
    for path in _candidates(bin_name, configured):
        probe = _probe_version_at(path)
        probed.append((path, probe.version))
        if not probe.ran:
            not_run.append(path)
        elif probe.version == want:
            return path, probed, not_run
    return "", probed, not_run


def _record(bin_name: str, path: str, version: str) -> None:
    with _state_lock:
        _verified[bin_name] = {"path": path, "version": version}
        _unverified_probe.pop(bin_name, None)


def _note_unverified(bin_name: str, probed: list[tuple[str, str]]) -> None:
    """Remember what a failed scan found so the status report shows the real
    running version instead of a blank."""
    with _state_lock:
        _unverified_probe[bin_name] = {
            "path": probed[0][0] if probed else None,
            "version": (probed[0][1] or None) if probed else None,
        }


def _build_status_report() -> dict:
    """Per-pinned-CLI ``{"version", "path"}`` from CURRENT module state.

    Data only — never a pin-match verdict; the proxy owns the pins and
    computes mismatch itself. Built at report time (not from a reconcile
    invocation's arguments) so a long install finishing after a reconnect
    can't report superseded pins.
    """
    report: dict = {}
    for bin_name in _pins:
        entry = _verified.get(bin_name) or _unverified_probe.get(bin_name) or {}
        report[bin_name] = {
            "version": entry.get("version"),
            "path": entry.get("path"),
        }
    return report


def _fast_verify_and_record(bin_name: str, configured: str) -> str:
    """Spawn-time verify: candidate scan only, NO install. Returns path or ""."""
    want = _pins.get(bin_name, "")
    if not want:
        return ""
    path, _probed, _not_run = _scan_for_pin(bin_name, configured, want)
    if path:
        _record(bin_name, path, want)
        logger.info(
            "CLI resolve: %s verified at pinned %s (%s)", bin_name, want, path,
        )
    return path


def _finalize_spawn_path(bin_name: str, path: str, for_pty: bool) -> str:
    """Windows PTY neutrality: pywinpty can't launch .cmd/.bat/.ps1 shims —
    hand the PTY layer the bare name and let its own PATHEXT resolution run
    (it prefers .exe). POSIX and headless paths take the path verbatim."""
    if (
        for_pty
        and _is_windows()
        and path.lower().endswith((".cmd", ".bat", ".ps1"))
    ):
        return bin_name
    return path


def resolve_spawn_bin(bin_name: str, configured: str, for_pty: bool = False) -> str:
    """Resolve the binary a spawn should exec, synchronously (no probing).

    Verified pin → configured hint → bare name. Bare names pass through
    ``shutil.which`` so Windows resolves the PATHEXT shim; when nothing
    resolves, the bare/configured value is returned as-is and the spawn fails
    with the same clear error as today.
    """
    entry = _verified.get(bin_name)
    if entry:
        p = entry.get("path", "")
        if p and os.path.exists(p):
            return _finalize_spawn_path(bin_name, p, for_pty)
    cand = (configured or "").strip() or bin_name
    if os.path.dirname(cand):
        return _finalize_spawn_path(bin_name, cand, for_pty)
    w = shutil.which(cand)
    if w:
        return _finalize_spawn_path(bin_name, w, for_pty)
    return cand


async def resolve_spawn_bin_async(
    bin_name: str, configured: str, for_pty: bool = False,
) -> str:
    """`resolve_spawn_bin` + a spawn-time fast verify when the pin is known
    but the reconcile hasn't recorded a binary yet (first spawn racing a slow
    ``npm install``). The verify is the candidate scan only — bounded by the
    probe timeouts, never an install — and failures are throttled so repeated
    spawns on a genuinely pinless machine don't re-pay it every time.
    """
    entry = _verified.get(bin_name)
    if (not entry) and _pins.get(bin_name):
        now = time.monotonic()
        last = _fast_verify_attempted.get(bin_name, 0.0)
        if now - last >= _FAST_VERIFY_RETRY_S:
            _fast_verify_attempted[bin_name] = now
            try:
                await asyncio.to_thread(_fast_verify_and_record, bin_name, configured)
            except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
                logger.debug("spawn-time CLI verify failed", exc_info=True)
    return resolve_spawn_bin(bin_name, configured, for_pty)


def _npm_install(pkg: str, version: str) -> bool:
    """Install/upgrade an npm-global package to the EXACT version. Fail-open.

    Tries the global prefix first (works when it's user-writable: Windows,
    a Mac's own Homebrew, a preconfigured user prefix). On failure — the
    sudo-less service can't write NodeSource's root-owned ``/usr`` prefix,
    or another account's Homebrew on a Mac — retries into the
    per-user ``~/.npm-global`` prefix, whose ``bin/`` is on PATH via
    ``ensure_user_npm_bin_on_path``.
    """
    npm = shutil.which("npm")
    if not npm:
        logger.warning("CLI reconcile: npm not found; cannot pin %s@%s", pkg, version)
        return False
    # npm 12 blocks a package's install scripts unless they are allowed, and
    # Claude Code's postinstall is what puts its native binary in place:
    # without the allowance the install succeeds and leaves a stub `claude`
    # that exits 1. Older npm (11.16 and later know the option, 10 ignores it)
    # runs the scripts either way.
    allow = f"--allow-scripts={pkg}"
    attempts = (
        [npm, "install", "-g", allow, f"{pkg}@{version}"],
        [npm, "install", "-g", "--prefix", str(_USER_NPM_PREFIX), allow,
         f"{pkg}@{version}"],
    )
    for i, cmd in enumerate(attempts):
        try:
            r = subprocess.run(
                cmd, capture_output=True, text=True, timeout=300,
            )
        except (OSError, subprocess.SubprocessError) as e:
            logger.warning(
                "CLI reconcile: npm install %s@%s failed: %s", pkg, version, e,
            )
            return False
        if r.returncode == 0:
            if i == 1:
                # PATH must cover the fallback bin dir for THIS process too —
                # the dir may not have existed at startup.
                ensure_user_npm_bin_on_path()
                logger.info(
                    "CLI reconcile: %s@%s installed to user prefix %s "
                    "(global npm prefix not writable)",
                    pkg, version, _USER_NPM_PREFIX,
                )
            return True
        logger.warning(
            "CLI reconcile: npm install %s@%s (%s) exited %d: %s",
            pkg, version,
            "global" if i == 0 else "user prefix",
            r.returncode, (r.stderr or "")[-300:],
        )
    return False


def _warn_unpinned(bin_name: str, want: str, probed: list[tuple[str, str]]) -> None:
    """One loud, self-diagnosing warning: every candidate and its version."""
    listing = "; ".join(
        f"{path} ({ver or 'unknown'})" for path, ver in probed
    ) or "none found"
    logger.warning(
        "CLI reconcile: no %s binary satisfies the pin %s — sessions will "
        "spawn the configured/PATH binary instead. Candidates probed: %s",
        bin_name, want, listing,
    )


def reconcile_cli_versions(cli_pins: dict, on_status=None) -> None:
    """Bring the spawn binaries in line with the platform pins.

    Verify-first: a candidate already at the pin is recorded with NO install
    (the common case, and the self-heal for machines whose configured path
    went stale). Installs only when nothing satisfies the pin. Single-flight —
    a pass that finds another in progress returns; the holder does the work
    (including the status report, so no-pins and lock-held returns stay
    silent).

    ``on_status`` (optional) receives ``_build_status_report()`` from the
    lock-held ``finally`` — so the unchanged-pins fast path AND a crashed
    pass still report (capabilities were just wiped at auth; a missing
    report would leave the platform blank until the next connect). Its
    exceptions are swallowed here on purpose: the trampoline raises when the
    event loop is already closed at shutdown.
    """
    global _last_reconciled
    pins = _normalize_pins(cli_pins)
    if not pins:
        return
    if not _reconcile_lock.acquire(blocking=False):
        return
    try:
        if cli_pins == _last_reconciled:
            # Fast path — but re-probe the recorded paths first: an in-place
            # replacement (manual npm install) must not keep spawning
            # unnoticed behind the short-circuit. A probe that did not run
            # is not drift: the binary is whatever it was.
            drifted = False
            for bin_name, want in pins.items():
                entry = _verified.get(bin_name)
                if not entry:
                    drifted = True
                    break
                probe = _probe_version_at(entry.get("path", ""))
                if probe.ran and probe.version != want:
                    drifted = True
                    break
            if not drifted:
                return
        all_ok = True
        for _key, (pkg, bin_name) in _PACKAGES.items():
            want = pins.get(bin_name, "")
            if not want:
                continue  # platform didn't pin this CLI → config keeps authority
            configured = _config_bins.get(bin_name, "")
            path, probed, not_run = _scan_for_pin(bin_name, configured, want)
            if path:
                _record(bin_name, path, want)
                logger.info(
                    "CLI reconcile: %s verified at pinned %s (%s)",
                    bin_name, want, path,
                )
                continue
            if not_run:
                # The machine could not run the probe (no memory, a kill, a
                # stall): nothing is known about the binary, so nothing is
                # installed over it. The recorded path keeps spawning; the
                # next reconnect tries again (the pass is not recorded).
                logger.warning(
                    "CLI reconcile: the %s probe at %s did not run; nothing "
                    "installed this pass", bin_name, not_run[0],
                )
                all_ok = False
                continue
            have = probed[0][1] if probed else "absent"
            logger.info(
                "CLI reconcile: %s %s → %s (pinning to platform version)",
                bin_name, have or "absent", want,
            )
            if _npm_install(pkg, want):
                path2, probed2, _not_run2 = _scan_for_pin(bin_name, configured, want)
                if path2:
                    _record(bin_name, path2, want)
                    logger.info(
                        "CLI reconcile: %s now pinned at %s (%s)",
                        bin_name, want, path2,
                    )
                    continue
                _warn_unpinned(bin_name, want, probed2)
                _note_unverified(bin_name, probed2)
            else:
                _warn_unpinned(bin_name, want, probed)
                _note_unverified(bin_name, probed)
            all_ok = False
            # A previously verified binary that no longer exists must not
            # keep winning resolution.
            entry = _verified.get(bin_name)
            if entry and not os.path.exists(entry.get("path", "")):
                with _state_lock:
                    _verified.pop(bin_name, None)
        if all_ok:
            _last_reconciled = dict(cli_pins)
    finally:
        if on_status is not None:
            try:
                on_status(_build_status_report())
            except Exception:  # noqa: BLE001  # the status callback must not skip releasing the reconcile lock
                logger.debug("cli_status report failed", exc_info=True)
        _reconcile_lock.release()

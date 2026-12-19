"""Where a file push, pull or stat may reach on this machine: the satellite-host path's
structural check and its policy re-check (home only or full filesystem, the machine's own
OtoDock state refused, the Claude runtime tree admitted), and an engine home only a session
move writes."""

import os
import tempfile
from pathlib import Path

from .. import config
from .._vendored import sync_rules


def _under_engine_home(path: str, path_kind: str, agents_dir: Path) -> bool:
    """Whether a pushed path lands where only a session move may write: under
    an engine home, beyond the person's own folders that sync. On Windows
    every segment first loses its trailing dots and spaces (Win32 drops them:
    ``.claude.`` lands in ``.claude``), a segment left empty dropped. An
    ``agent_tree`` path is judged with ``.`` and empty segments dropped, its
    names read by layout's rule for names where the filesystem folds them.
    A ``satellite_host`` path is compared canonical with the agents root
    (realpath on both sides, the Win32 device prefix dropped:
    ``_host_real``), as given and resolved, so an alias of the agents folder
    or a link inside it is caught; the parts after the agents root, the
    agent slug dropped, are judged the same way."""
    fold = config.HOST.case_insensitive
    text = path.replace("\\", "/")
    if config.HOST.name == config.WINDOWS:
        # A segment of dots only keeps its spelling (the path rules judge
        # those); an empty one stays so a root keeps its "/".
        segs = [(s, s.rstrip(". ") if s.strip(".") else s) for s in text.split("/")]
        text = "/".join(t for s, t in segs if t or not s)
    if path_kind != "satellite_host":
        rel = "/".join(p for p in text.split("/") if p not in ("", "."))
        return sync_rules.is_unsynced_engine_home_path(rel, folds=fold)
    root = _host_real(str(agents_dir)).rstrip("/")
    for spelling in dict.fromkeys((text, _host_real(text))):
        if not _under(spelling, root, fold=fold):
            continue
        parts = [p for p in spelling[len(root):].split("/") if p not in ("", ".")][1:]
        rel = "/".join(parts)
        if sync_rules.is_unsynced_engine_home_path(rel, folds=fold):
            return True
    return False


def _validate_satellite_host_path(raw: str) -> None:
    """Defensive validation before writing/reading a satellite-host path.

    Structural checks only — absolute form, no NUL, no `..`, and on Windows
    no network or device path. The semantic policy check (home-only vs
    full-FS) lives in `_check_satellite_host_policy` and runs in addition to
    this one.
    """
    if not raw:
        raise ValueError("empty satellite-host path")
    if "\x00" in raw:
        raise ValueError("path contains NUL byte")
    windows = config.HOST.name == config.WINDOWS
    # Permit absolute Unix paths and Windows drive-rooted paths (forward
    # or backward slash variants); on Windows a root-relative path names the
    # current drive in either slash.
    lead = raw.replace("\\", "/") if windows else raw
    is_unix_abs = lead.startswith("/")
    is_win_abs = (
        len(raw) >= 3 and raw[1] == ":" and raw[2] in ("/", "\\")
    )
    if not (is_unix_abs or is_win_abs):
        raise ValueError(f"satellite-host path must be absolute: {raw!r}")
    # A leading `//` or `\\` on Windows is a UNC share or a device path
    # (`\\?\C:\...`, `\\.\...`, `\\localhost\c$\...`): it can name any drive,
    # and realpath keeps the spelling, so no root compare would match it.
    if windows and lead.startswith("//"):
        raise ValueError(
            f"satellite-host path {raw!r} is a network or device path, which "
            "sessions cannot use; state the drive path (C:/...)"
        )
    # Reject ``..`` segments (post-normalize they'd resolve to a
    # different path than the policy admitted).
    normalized = raw.replace("\\", "/")
    if any(seg == ".." for seg in normalized.split("/")):
        raise ValueError(f"satellite-host path contains '..': {raw!r}")


def _claude_runtime_root() -> str:
    """The Claude Code CLI's per-user runtime root on this machine.

    POSIX: ``<tempdir>/claude-<uid>`` (the CLI namespaces by uid there);
    Windows: ``<tempdir>/claude`` (temp already sits under the user
    profile). gettempdir() honors the same TMPDIR/TEMP env the spawned
    CLI inherits, so both sides agree on the root. Forward-slash form.
    """
    base = Path(tempfile.gettempdir())
    leaf = f"claude-{os.getuid()}" if hasattr(os, "getuid") else "claude"
    return str(base / leaf).replace("\\", "/")


def _is_claude_runtime_path(raw: str) -> bool:
    """True when ``raw`` lies inside THIS machine's own Claude-CLI runtime
    root — with the tightenings the proxy's lexical check cannot do:

    * realpath re-check: the RESOLVED path must still sit under the
      resolved root (``/tmp`` is sticky/world-writable, so a symlink
      planted inside the tree must not escape it — unlike the home band,
      which is user-owned);
    * ownership: when the root exists it must belong to this uid and not
      be writable by others (anti-squatting by another local user).

    Deliberately NOT bound to live session ids: media pulls of scratchpad
    artifacts legitimately arrive after the session is reaped, and the
    proxy (the policy authority) already scoped the path to the session's
    own tree.
    """
    root = _claude_runtime_root()
    is_ci = config.HOST.case_insensitive

    def _under(child: str, parent: str) -> bool:
        c, p = child.replace("\\", "/"), parent.replace("\\", "/")
        if is_ci:
            c, p = c.lower(), p.lower()
        c, p = c.rstrip("/"), p.rstrip("/")
        return c == p or c.startswith(p + "/")

    if not _under(raw, root):
        return False
    try:
        real = os.path.realpath(raw)
        real_root = os.path.realpath(root)
        if not _under(real, real_root):
            return False
        if os.path.isdir(real_root) and hasattr(os, "getuid"):
            st = os.stat(real_root)
            if st.st_uid != os.getuid() or (st.st_mode & 0o002):
                return False
    except OSError:
        return False
    return True


def _host_real(path: str) -> str:
    """``os.path.realpath`` in forward-slash form, without the Win32 device
    prefix realpath keeps when the input had it or adds for a long path
    (``\\\\?\\C:\\...`` -> ``C:/...``, ``\\\\?\\UNC\\host\\share`` ->
    ``//host/share``), so every root compare sees the plain spelling."""
    real = os.path.realpath(path).replace("\\", "/")
    if real[:8].upper() == "//?/UNC/":
        return "/" + real[7:]
    if real.startswith(("//?/", "//./")):
        return real[4:]
    return real


def _under(path: str, root: str, *, fold: bool) -> bool:
    """Whether ``path`` is ``root`` or below it, on whole segments, both in
    forward-slash form; ``fold`` compares case-insensitively (Windows, the
    default macOS filesystem)."""
    p, r = path.rstrip("/"), root.rstrip("/")
    if fold:
        p, r = p.lower(), r.lower()
    return bool(r) and (p == r or p.startswith(r + "/"))


def _check_satellite_host_policy(
    raw: str, *, own_agent: str = "", agents_dir: "Path | None" = None,
    mcps_dir: "Path | None" = None,
) -> None:
    """Local policy re-check before a satellite-host
    write or read. Defense in depth: the proxy already policy-gated the
    call via ``path_policy_v2``, but a compromised proxy could lie. We
    independently verify against the satellite's own cached
    ``allow_full_fs`` flag (received at WS auth or via ``policy_update``).

    First, on every pairing (``allow_full_fs`` included): the machine's own
    OtoDock state (``config.otodock_dir()``: the machine secret, the
    configuration, the browser profiles, the installed MCPs; on Windows also
    ``<home>/.oto-dock``, where earlier releases kept the browser profiles),
    the MCP folder and the agents root are refused, with realpath on both
    sides and the Win32 device prefix dropped (``_host_real``), except the
    session's own ``agents/<own_agent>`` subtree when ``own_agent`` is a safe
    slug (the agent-tree frames never take this branch; a host-path frame
    that names no slug gets no exception). The re-check stays independent of
    the proxy's decision.

    Then, when ``allow_full_fs`` is True: admit anything that passes
    structural validation (proxy is trusted on path scope when the toggle
    was explicitly enabled).

    When ``allow_full_fs`` is False: require the path to be under the OS
    user's home directory, OR inside this machine's own Claude-CLI
    runtime root (the proxy scopes that admission to the session's own
    tree; see ``_is_claude_runtime_path`` for the local tightenings).
    Anything else gets rejected with a clear error so the proxy operator
    sees the boundary they tried to cross.

    Raises ``ValueError`` on policy violation.
    """
    from ..host.auth_paths import is_safe_slug
    from ..host.satellite_policy import is_full_fs_allowed
    fold = config.HOST.case_insensitive
    real = _host_real(raw)
    state_roots = [_host_real(str(config.otodock_dir()))]
    if config.HOST.name == config.WINDOWS:
        # The proxy refuses this folder too (placement.state_dirs).
        state_roots.append(_host_real(str(Path.home() / ".oto-dock")))
    if mcps_dir is not None:
        state_roots.append(_host_real(str(mcps_dir)))
    agents_root = _host_real(str(agents_dir)) if agents_dir is not None else ""
    own_root = f"{agents_root}/{own_agent}" if agents_root and is_safe_slug(own_agent) else ""
    if own_root and _under(real, own_root, fold=fold):
        pass  # the session's own synced tree, judged by the home band below
    elif any(_under(real, root, fold=fold) for root in state_roots) or (
            agents_root and _under(real, agents_root, fold=fold)):
        raise ValueError(
            f"satellite-host path {raw!r} is inside this machine's own OtoDock "
            "state (its configuration, installed MCPs or another agent's tree) "
            "and is never reachable from a session"
        )
    if is_full_fs_allowed():
        return
    if _is_claude_runtime_path(raw):
        return
    home_dir = _host_real(str(Path.home()))
    if not home_dir:
        raise ValueError(
            "satellite cannot determine its OS home directory — "
            "rejecting satellite-host I/O until allow_full_fs is enabled"
        )
    # Resolve symlinks BEFORE the home comparison — a symlink under $HOME
    # pointing outside would otherwise pass this lexical check while the
    # actual I/O lands outside home (the exact escape this band exists to
    # block). realpath keeps non-existent tails, so pushes that CREATE a
    # new file still validate against the real parent chain.
    normalized = real
    # Case-fold for Windows / macOS-HFS+ (matches the proxy's
    # `_normalize_for_compare`).
    is_case_insensitive = config.HOST.case_insensitive
    if is_case_insensitive:
        c = normalized.lower().rstrip("/")
        p = home_dir.lower().rstrip("/")
    else:
        c = normalized.rstrip("/")
        p = home_dir.rstrip("/")
    if c == p or c.startswith(p + "/"):
        return
    raise ValueError(
        f"satellite-host path {raw!r} is outside the OS user's home "
        f"directory ({home_dir}) and allow_full_fs is disabled — "
        "ask an admin to enable full-FS access for this machine if "
        "broader scope is needed"
    )

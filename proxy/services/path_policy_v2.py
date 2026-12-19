"""Universal MCP path framework: policy resolver.

Single source of truth for "is this path arg allowed on this session,
and what host path should the caller actually use?". Used by:

  * ``auth.path_policy.check_tool_access`` on every native-tool call
    (Read / Edit / Glob / etc.) — replaces the old remote short-circuit
    so satellite-host paths now get policy-checked.
  * ``api.hooks.paths`` ``/v1/hooks/resolve-path`` — batched hook
    used by the satellite stdio interceptor and by Docker MCPs.

Edge cases are covered one-for-one by the tests in
``test_path_policy_v2.py``.

The module is intentionally pure: callers build a ``PathPolicyContext``
from fresh DB state and pass it in. The module never queries the DB,
making it easy to unit test exhaustively.
"""

from __future__ import annotations

import os
import posixpath
import re
from dataclasses import dataclass, field, replace
from typing import Literal

from auth import roles
from core import host_os, layout
from core.placement import PlacementCapabilities

# ---------------------------------------------------------------------------
# Result + context dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PathRef:
    """How a path is rooted. Used by ``cm.push_file`` / ``cm.pull_file``
    and the hook contract to distinguish agent-tree-relative
    writes from satellite-host-absolute writes.

      * ``kind="agent_tree"``  → ``value`` is a sandbox-relative slug
        (e.g. ``users/alice/workspace/foo.png``). Written under the
        satellite's ``agents_dir/{slug}/`` root.
      * ``kind="satellite_host"`` → ``value`` is an absolute forward-slash
        path on the satellite's filesystem (e.g.
        ``/home/alice/Desktop/foo.png``).
    """
    kind: Literal["agent_tree", "satellite_host"]
    value: str


@dataclass(frozen=True)
class PathResolution:
    """Outcome of a single path-arg policy check.

    Callers ALWAYS get a structured result — the resolver never raises
    on user-visible policy decisions. Use ``allowed`` to gate the call,
    and surface ``error`` verbatim to the LLM on reject.
    """
    access_path: str            # Host path the caller should USE on
                                # writes/reads. Empty when allowed=False.
    allowed: bool               # Policy verdict.
    error: str = ""             # Human-readable rejection reason.
    path_ref: PathRef | None = None  # Discriminator for downstream
                                     # push/pull semantics.
    is_remote_pull: bool = False     # True when Docker MCPs must lazy-
                                     # pull the file from satellite
                                     # before reading.
    is_remote_push: bool = False     # True when writes must push back
                                     # to the satellite.
    sandbox_relative: str = ""       # Sandbox-virtual form for logs /
                                     # display. Empty when not
                                     # sandbox-translatable.
    protected: bool = False          # The denial is the universal one:
                                     # OAuth credentials or the agent's
                                     # own CLI config / hook scripts —
                                     # holds for every role, an admin on
                                     # an admin agent included.


@dataclass(frozen=True)
class ResolveItem:
    """Single item in a batched ``resolve_path_batch`` call."""
    raw_path: str
    write: bool = False
    json_path: str = ""          # Echo back for diagnostics; ignored
                                 # by the resolver.
    realpath_verify: bool = False  # Satellite sets True on the
                                   # second-pass check after running
                                   # realpath() on its filesystem.
    relative_anchor: str = ""      # A declared argument's own: a
                                   # sandbox-virtual folder,
                                   # ``ANCHOR_WORKSPACE``, or that word
                                   # and a folder (``anchor_folder``).


@dataclass(frozen=True)
class PathPolicyContext:
    """All session state the policy needs.

    Built fresh per request by the caller (hook handler or
    ``check_tool_access``). Pure data, no DB lookups inside the resolver.
    """
    # The session's resolved placement (``core.placement``): the kind, the
    # machine id, the OS home / user / well-known folders, ``allow_full_fs``,
    # the agent-tree root and the reported OS (``os_family`` is what the
    # path normalisation keys on). The local placement for local sessions.
    placement: PlacementCapabilities = field(default_factory=PlacementCapabilities)
    agent_slug: str = ""
    user_sub: str = ""
    role: str = roles.MANAGER
    # otodock-CLI: extra absolute satellite-host roots admitted for THIS
    # session only (the arbitrary cwd the user ran `otodock` in), realpath-
    # normalized at build time. Checked after the protected-path / .env denials
    # and before the home/full-fs matrix. Empty for every normal session.
    session_allowed_roots: tuple = ()
    # otodock-CLI: the session's actual working directory (satellite-host
    # absolute). When set, RELATIVE tool-arg paths anchor here instead of
    # the sandbox-virtual session cwd — the collapsed absolute target then
    # flows through the normal admission chain (no new reach for `..`).
    work_cwd: str = ""
    # Every OTHER session's anchor for RELATIVE tool-arg paths: the
    # sandbox-virtual session cwd ("/users/{u}" or "/workspace" — what
    # sandbox.get_cwd pins, and what the satellite PTY spawn mirrors).
    # ALWAYS sandbox-virtual, never a host path (a real ``C:\…`` value
    # would be mangled by the posix join in the relative branch). Distinct
    # from work_cwd on purpose: work_cwd feeds ``session_allowed_roots``
    # (an RBAC-exempt satellite root) and the PTY spawn cwd — reusing it
    # would widen remote file access and break satellite session spawn.
    relative_anchor: str = ""
    # The session's own workspace folder, sandbox-virtual (the form of its
    # ``OTO_WORKSPACE_DIR``): what a declared argument's ``workspace`` anchor
    # names.
    workspace: str = layout.V_WORKSPACE
    # Claude-CLI runtime-tree carve input: THIS session's CLI session id (the
    # placement carries the satellite's reported ``<tempdir>/claude-<uid>``
    # root). Both non-empty → the session's own runtime subtree
    # (``<root>/<cwd-slug>/<session-id>/...``) is admitted read+write even
    # in home-only mode. Either empty → carve disabled (fail closed).
    cli_session_id: str = ""


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class SessionTargetRevoked(Exception):
    """Raised when a session's cached target no longer matches the
    current target (admin unpaired the satellite mid-session, user
    cleared their user_remote_target, etc.).

    The hook handler catches this and synthesizes a clean tool-error
    response that ends the turn with an actionable message.
    """
    def __init__(self, old: str, new: str, reason: str = "") -> None:
        self.old = old
        self.new = new
        self.reason = reason or "Remote pairing changed mid-session"
        super().__init__(self.reason)


# ---------------------------------------------------------------------------
# Normalization + classification
# ---------------------------------------------------------------------------


_WINDOWS_DRIVE_RE = re.compile(r"^([a-zA-Z]):[\\/]")

# Sandbox-virtual prefix segments. The trailing-slash variants are
# treated identically (handled in the classifier).
_SANDBOX_VIRTUAL_SEGMENTS = (
    *layout.HEADS, "screenshots",
    "caller",   # an external caller's tree (local sessions only — never synced)
)

#: The word a declaration's ``relative_anchor`` names the session's own
#: workspace folder by, beside a sandbox-virtual folder (``/...``). With a
#: folder after it (``workspace:generated-assets``), a value with no folder
#: goes into that folder of the workspace, where the tool's own guard puts it.
ANCHOR_WORKSPACE = layout.WORKSPACE
_ANCHOR_FOLDER_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")


def anchor_folder(anchor: str) -> str | None:
    """The folder of a ``workspace:<folder>`` anchor, "" for the plain word,
    None for any other anchor or a folder that is no one plain name."""
    word, colon, folder = anchor.partition(":")
    if word != ANCHOR_WORKSPACE:
        return None
    if not colon:
        return ""
    if not _ANCHOR_FOLDER_RE.fullmatch(folder) or not folder.strip("."):
        return None
    return folder

# A text that is an address and no path. A scheme has two letters or more, so
# ``C://x`` stays the path it is.
_ADDRESS_RE = re.compile(r"file:|[a-z][a-z0-9+.-]+://", re.IGNORECASE)

ADDRESS_REFUSED = "An address is not the path of a file. Save the file first and give its path."
ADDRESS_NO_PLACE = "An address is no place to save a file. Write the path to save it at."
CLIMBS_REFUSED = "The path leaves the session's folders. Write the absolute path."
EDGE_SPACE_REFUSED = "The path begins or ends with white space. Write it without."
NO_DRIVE_REFUSED = "The path has no drive letter. Write it with its drive, as in C:/Users."
MAC_NAME_REFUSED = ("The path goes through a second name of the disk or of a file. Write it from the "
                    "root, as in /Users/name/file.txt, with no '..' in it.")
LINUX_NAME_REFUSED = ("The path goes through a link of the system to another place. Write that place's "
                      "own path from the root, with no '..' in it. pwdx shows a process's folder.")
OWN_STATE_REFUSED = "the machine's own OtoDock folder and agents root are not available to sessions"
STREAM_REFUSED = "A process's streams are no file. Write the path of a file."
DOTDOT_REFUSED = "The path holds a '..'. Write it from the root without one."
WINDOWS_NAME_REFUSED = ("The path goes through an older name of the Users folder. Write it from Users, as in "
                        "C:/Users.")
BACKSLASH_REFUSED = ("A backslash is a letter of a name on this computer. Write / between the "
                     "folders of the path.")

# What a program drops around a path before it opens it: Python's white space
# and U+FEFF, which JavaScript's ``trim`` takes too.
_EDGE_EXTRA = "\ufeff"


def without_edge_space(text: str) -> str:
    """``text`` without the white space around it, as most programs drop it."""
    while (out := text.strip().strip(_EDGE_EXTRA)) != text:
        text = out
    return text


def edge_space(text: str) -> bool:
    """``text`` begins or ends with white space: a program that drops it
    opens another place than the text names."""
    return without_edge_space(text) != text


def normalize_path(raw: str) -> str:
    """Normalize a path string for comparison/resolution.

    Performs:
      * Backslash → forward slash (Windows arguments).
      * Lower-case the drive letter (Windows, case-insensitive FS).
      * Collapse repeated ``/`` (except where it would convert ``//host``
        to ``/host``; UNC paths are NOT supported in v1 — they get
        rejected by the policy layer).
      * Strip trailing slash on non-root paths.

    Does NOT do ``..`` collapse — caller controls that (callers that
    need it use ``os.path.normpath``).
    """
    if not raw:
        return raw
    s = raw.replace("\\", "/")
    m = _WINDOWS_DRIVE_RE.match(s)
    if m:
        s = m.group(1).lower() + s[1:]
    # Collapse multi-slashes mid-path (preserve leading ``//`` as-is for
    # potential future UNC; policy layer rejects UNC for now).
    s = re.sub(r"(?<=[^/])/{2,}", "/", s)
    # Strip trailing slash unless root or drive root.
    if len(s) > 1 and s.endswith("/") and not s.endswith(":/"):
        s = s.rstrip("/")
    return s


def expand_tilde(raw: str, home_dir: str) -> tuple[str, bool]:
    """Expand ``~/...`` to ``{home_dir}/...``. Returns ``(expanded,
    was_tilde)``. ``~`` alone expands to ``home_dir`` itself.
    ``~otheruser/...`` is left untouched — the policy layer rejects it
    explicitly (we never resolve another OS user's home).
    """
    if not raw or not home_dir:
        return raw, False
    if raw == "~":
        return home_dir, True
    if raw.startswith("~/"):
        return home_dir.rstrip("/") + raw[1:], True
    return raw, False


def is_other_user_tilde(raw: str) -> bool:
    """Detect ``~otheruser`` / ``~otheruser/...`` forms.

    The policy rejects these regardless of ``allow_full_fs`` —
    cross-OS-user access is never granted.
    """
    return raw.startswith("~") and not (raw == "~" or raw.startswith("~/"))


_PathKind = Literal["sandbox_virtual", "satellite_host", "relative", "invalid"]


def classify_path(path: str) -> _PathKind:
    """Classify a normalized path string. Caller must run
    ``normalize_path`` first.

    Sandbox-virtual: starts with a known platform-virtual segment
    (``/users/``, ``/workspace/``, etc.).

    Satellite-host: any other absolute path (Unix-style ``/...`` or
    Windows drive-rooted).

    Relative: anything else (e.g. ``Desktop/foo.png``). Caller resolves
    against ``OTO_WORKSPACE_DIR`` per the existing convention.

    Invalid: empty, NUL-containing, or otherwise unsafe.
    """
    if not path or "\x00" in path:
        return "invalid"
    if path.startswith("/"):
        # Check sandbox-virtual prefixes first.
        first = path[1:].split("/", 1)[0]
        if first in _SANDBOX_VIRTUAL_SEGMENTS:
            return "sandbox_virtual"
        return "satellite_host"
    if _WINDOWS_DRIVE_RE.match(path):
        return "satellite_host"
    return "relative"


# ---------------------------------------------------------------------------
# Path policy core
# ---------------------------------------------------------------------------


def _agent_tree_subroot(rel: str) -> str:
    """Return the agent-tree sub-root the path is under (workspace,
    knowledge, config, users, screenshots), or ``""`` if not in the
    synced tree. ``rel`` is relative to the agent slug root (no leading
    slash). Used to translate satellite-host paths inside the synced
    tree back to their sandbox-virtual form.
    """
    first = rel.split("/", 1)[0] if rel else ""
    if first in _SANDBOX_VIRTUAL_SEGMENTS:
        return first
    return ""


def _normalize_for_compare(value: str, target_os: str) -> str:
    """Lower-case-normalize a path for FS-correct prefix comparison.

    On Windows + macOS-HFS+ the filesystem is case-insensitive. On
    Linux it's case-sensitive. Over-matching on Linux (when the
    satellite reports a case-insensitive OS but the underlying FS isn't)
    only loosens admission for a case-twin path — harmless.
    """
    s = value.replace("\\", "/")
    row = host_os.of(target_os)
    if row is not None and row.case_insensitive:
        return s.lower()
    return s


def _is_under(child: str, parent: str, target_os: str) -> bool:
    """``child`` is equal to or inside ``parent`` (post-normalize).

    Both args should be normalized via ``normalize_path`` first.
    """
    if not parent:
        return False
    c = _normalize_for_compare(child, target_os).rstrip("/")
    p = _normalize_for_compare(parent, target_os).rstrip("/")
    return c == p or c.startswith(p + "/")


# A Windows 8.3 short name: a base ending in ``~`` and digits, with an
# optional extension (``PROGRA~1``, ``OTO-DO~1``, ``REPORT~2.TXT``).
_SHORT_NAME_RE = re.compile(r"~[0-9]+(\.[^.]*)?$")

# A Windows device, which opens under its name in any folder and with any
# extension (``NUL``, ``con.txt``, ``COM1``).
_DEVICE_NAME_RE = re.compile(
    r"(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9\u00b9\u00b2\u00b3])\s*(?:\..*)?", re.IGNORECASE)


# The names a system gives a place beside the one from the root, each as the
# parts read so far (a system that folds case: without it), and what is said:
# a Mac's lookup prefixes and its data volume's mount (xnu ``sys/paths.h``),
# the links of Linux's process folder that lead to a place, the streams of a
# process, and the folder Windows keeps beside ``Users`` for older programs.
_STREAMS = r"/dev/(?:fd|std(?:in|out|err))"
_SECOND_NAMES = {
    host_os.DARWIN: (re.compile(r"/(?:\.vol|\.nofollow|\.resolve|system/volumes/data)|" + _STREAMS),
                     MAC_NAME_REFUSED),
    host_os.LINUX: (re.compile(r"/proc/[^/]+(?:/task/[^/]+)?/(?:root|cwd|fd|map_files)|" + _STREAMS),
                    LINUX_NAME_REFUSED),
    host_os.WINDOWS: (re.compile(r"/documents and settings"), WINDOWS_NAME_REFUSED),
}
# No name above has more parts, and none of a name's own words has as many
# letters (a process's number may be any text): what the walk keeps is
# bounded, so its time grows with the path and no faster.
_NAME_PARTS = 5
_NAME_LETTERS = 32
# The fork of a file is a name at any depth, one part of its own.
_MAC_FORK = "..namedfork"
# A process's numbered stream, a stream's name and the folder that lists them:
# a shell's own words (``tee /dev/fd/2``, ``ls /proc/77/fd``), and no path of
# a tool's.
_SHELL_WORD_RE = re.compile(
    r"/dev/(?:fd(?:/[0-9]+)?|std(?:in|out|err))"
    r"|/proc/(?:self|thread-self|[0-9]+)(?:/task/[0-9]+)?/(?:fd(?:/[0-9]+)?|map_files)")


# How many disks of ``/Volumes`` a Mac's path may go through: each is one more
# reading of the rest.
_DISKS = 8


def _second_name(path: str, where: PlacementCapabilities, *, shell_word: bool = False) -> str:
    """Why a path as the tool wrote it is refused before its ``..`` is
    folded, or "": it goes through another name the computer's own system
    gives a place. Each rule below reads a place by its name from the root,
    so that is the one name a path here has. The parts are read in order,
    and a ``..`` after one that may be a link is refused too, since the
    place it leads to is not in the text. A disk under ``/Volumes`` is a
    root of its own (``_below_disk``). What a person links, mounts or joins
    has no name here."""
    family = where.os_family
    if family not in _SECOND_NAMES:
        return ""
    if family != host_os.WINDOWS and path.startswith("/") and _SHELL_WORD_RE.fullmatch(
            "/" + "/".join(part for part in path.split("/") if part not in ("", "."))):
        return "" if shell_word else STREAM_REFUSED
    from services import path_roles
    names, refused = _SECOND_NAMES[family]
    if family == host_os.WINDOWS and _WINDOWS_DRIVE_RE.match(path):
        path = path[2:]
    fold = host_os.ROWS[family].case_insensitive
    # A relative path's parts are no names from the root.
    at: list[str] = [] if path.startswith("/") else [""]
    disks = 0
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if (disks and not at) or (family == host_os.LINUX and at[:1] == ["proc"]):
                return refused
            del at[-1:]
            continue
        name = path_roles.folded_name(part) if fold else part
        if family == host_os.DARWIN and name == _MAC_FORK:
            return refused
        at.append(name[:_NAME_LETTERS])
        if len(at) <= _NAME_PARTS and names.fullmatch("/" + "/".join(at)):
            return refused
        if family == host_os.DARWIN and len(at) == 2 and at[0] == "volumes":
            at, disks = [], disks + 1
            if disks > _DISKS:
                return refused
    return ""


def _below_disk(normalized: str, where: PlacementCapabilities) -> str:
    """A Mac's path on a disk of ``/Volumes`` with the disk taken off, or "":
    the boot disk shows there by its name, so what lies below a disk is
    judged by both readings."""
    from services import path_roles
    _root, *parts = normalized.split("/")
    if where.os_family != host_os.DARWIN or path_roles.folded_name(parts[0]) != "volumes":
        return ""
    return "/" + "/".join(parts[2:])


def _host_alias(normalized: str, where: PlacementCapabilities) -> str:
    """Why a satellite-host path is refused before any root compare, or "":
    the host resolves it to another spelling than its text. A leading
    ``//`` on every family (on Windows a UNC or device path, which can name
    any drive or the loopback share; on POSIX a second spelling of ``/``).
    On Windows also a component with the 8.3 short-name shape, one ending in
    a dot or a space (Win32 drops both), a colon past the drive (a stream
    name) and a device's name. The machine's own reported runtime root is its
    own spelling (the temp folder often carries the profile's short name):
    only what follows it is judged. ``_second_name`` has the names a system
    gives a place beside these spellings of one."""
    if normalized.startswith("//"):
        return ("network, device and double-slash paths are not available to "
                "sessions; state the plain absolute path")
    if where.os_family != host_os.WINDOWS:
        return ""
    root = (where.claude_runtime_root or "").replace("\\", "/").rstrip("/")
    if root and _is_under(normalized, root, host_os.WINDOWS):
        rest = normalized[len(root):]
    elif _WINDOWS_DRIVE_RE.match(normalized):
        rest = normalized[2:]
    else:
        rest = normalized
    # The path is normalized: no dot segment is left to skip.
    for seg in rest.split("/"):
        if not seg:
            continue
        if seg[-1] in ". ":
            return (f"the path component {seg!r} ends in a dot or a space, which "
                    "Windows drops; state the name without it")
        if ":" in seg:
            return f"the path component {seg!r} names a stream; state the plain path"
        if _SHORT_NAME_RE.search(seg):
            return (f"the path component {seg!r} looks like a Windows short (8.3) "
                    "name; state the full name")
        if _DEVICE_NAME_RE.fullmatch(seg):
            return f"the path component {seg!r} names a Windows device; use another name"
    return ""


def _is_session_runtime_path(normalized: str, ctx: PathPolicyContext) -> bool:
    """``normalized`` lies inside THIS session's Claude-CLI runtime tree.

    The tree is ``<claude_runtime_root>/<cwd-slug>/<session-id>/...`` — the
    root comes from the satellite's capabilities probe (uid-exact, so no
    structural guessing) and the session id must appear as a path segment
    below it. The session-id equality is the capability: another platform
    user's session on the same shared-admin satellite (same OS uid, same
    root) can never name this session's UUID. Widening-only — callers MUST
    run the credential / agent-config / cross-user / .env denies first.
    """
    from services import path_roles  # lazy — mirrors the other path_roles uses
    return path_roles.is_session_runtime_path(
        normalized, ctx.placement.claude_runtime_root, ctx.cli_session_id,
        case_insensitive=host_os.ROWS[ctx.placement.os_family].case_insensitive,
    )


def _agent_root(ctx: PathPolicyContext) -> str:
    """The agent's own folder on the satellite,
    ``{target_agents_dir}/{agent_slug}``; empty when the context lacks
    either."""
    if not ctx.placement.agents_dir or not ctx.agent_slug:
        return ""
    return ctx.placement.agents_dir.rstrip("/") + "/" + ctx.agent_slug


def _virtual_to_satellite_host(
    sandbox_virtual: str, ctx: PathPolicyContext,
) -> str:
    """Translate a sandbox-virtual path to its satellite-host equivalent.

    ``/users/alice/workspace/foo.png`` →
    ``{target_agents_dir}/{agent_slug}/users/alice/workspace/foo.png``

    Returns empty string when the context doesn't have the satellite's
    agents_dir or agent_slug (programming error — caller checks).
    """
    base = _agent_root(ctx)
    return base + sandbox_virtual if base else ""  # sandbox_virtual already starts with /


def _satellite_host_to_virtual(
    abs_path: str, ctx: PathPolicyContext,
) -> str:
    """Inverse of ``_virtual_to_satellite_host`` — returns the
    sandbox-virtual form when the absolute path sits inside the synced
    tree, or empty string otherwise.
    """
    base = _agent_root(ctx)
    if not base or not _is_under(abs_path, base, ctx.placement.os_family):
        return ""
    rel = abs_path[len(base):].lstrip("/")
    sub = _agent_tree_subroot(rel)
    if not sub:
        return ""
    return "/" + rel


def _in_own_state(normalized: str, ctx: PathPolicyContext) -> bool:
    """Whether a computer's own path lies in its OtoDock folder, its MCP
    folder or its agents root, which holds every agent's synced tree."""
    return any(_is_under(normalized, root, ctx.placement.os_family)
               for root in (*ctx.placement.state_dirs, ctx.placement.agents_dir) if root)


def _reject(error: str, *, protected: bool = False) -> PathResolution:
    return PathResolution(access_path="", allowed=False, error=error, protected=protected)


def _is_secret_path(normalized: str, *, writing: bool, agent_root: str = "") -> bool:
    """The universal set: OAuth credential material and the agent's own CLI
    config (with the hook scripts and settings, and the agent's checks
    folder below ``agent_root``, on a write) — the denials that hold for
    every role, an admin on an admin agent included."""
    from services import path_roles
    return (path_roles.is_protected_credentials_path(normalized)
            or path_roles.is_protected_agent_config_path(normalized, writing=writing)
            or (writing and path_roles.is_agent_checks_path(normalized, agent_root)))


def _protected_path_denial(normalized: str, *, writing: bool, agent_root: str = "") -> str:
    """Denial reason if ``normalized`` (forward-slash form) targets protected
    credential / secret material, else ``""``.

    Mirrors ``auth.path_policy`` so the MCP path resolvers
    (``/v1/hooks/resolve-path`` for Docker MCPs, ``/v1/hooks/resolve-tool-arg-
    paths`` for the stdio interceptor) enforce the same protections. On remote
    satellites there is NO bwrap to hide these files, so this resolver is the
    only software gate for those callers.

    Universal (read + write, every path kind): OAuth credential token dirs and
    SSH key material — neither has any legitimate agent path-tool use, and both
    live under the OS user's ``$HOME`` so home-only mode would otherwise admit
    them. One exact READ carve-out: ``.ssh/config`` + ``.ssh/known_hosts*``
    (directly under a ``.ssh`` dir) are host/alias metadata a session that may
    RUN ssh legitimately needs — see the inline comment below. ``.env`` files
    are write-protected everywhere (parity with local); ``.env`` *reads* are
    gated separately for pure satellite-host paths so an agent's own in-tree
    workspace ``.env`` stays readable, matching local.

    NOTE (residual): matching is name-based on the normalized path. A symlink
    placed on the satellite (``~/safe -> ~/.ssh``) would defeat it; fully
    closing that needs the satellite to ``realpath()`` then re-call with
    ``realpath_verify=True`` (the second-pass contract exists but isn't yet
    wired to re-screen).
    """
    from services import path_roles
    if path_roles.is_protected_credentials_path(normalized):
        return ("OAuth credentials are protected. Manage accounts in "
                "User Settings, Integrations")
    # The agent's own CLI config (.claude/*.json, .codex/config.toml|
    # auth.json at a scope root) holds this session's broker cap-token, swapped
    # HTTP bearer, session JWT + model token — deny via the MCP-arg / remote
    # resolver too (no bwrap on satellites; this is the only software gate
    # there). On a write the set also covers the hook scripts and settings
    # the permission system runs from.
    if path_roles.is_protected_agent_config_path(normalized, writing=writing):
        return "agent CLI config files are protected"
    # The agent's checks folder, in the sandbox's form or below the agent's
    # own folder on the computer: a check changes only through a person.
    if writing and path_roles.is_agent_checks_path(normalized, agent_root):
        return path_roles.AGENT_CHECKS_REFUSED
    segs = [p for p in normalized.split("/") if p]
    if any(s.lower() == ".ssh" for s in segs):
        # Read-only carve-out: ``.ssh/config`` + ``.ssh/known_hosts*`` are
        # host/alias METADATA, not key material — a session that is allowed
        # to RUN ssh (which uses the keys without disclosing them) needs
        # them to know its destinations. Keys and every other file stay
        # denied, and ALL writes stay denied: a config write would plant
        # ``ProxyCommand`` (code execution on the operator's next ssh).
        if (not writing and len(segs) >= 2 and segs[-2].lower() == ".ssh"
                and (segs[-1].lower() == "config"
                     or segs[-1].lower().startswith("known_hosts"))):
            pass
        else:
            return "access to .ssh key material is denied"
    if writing and segs and segs[-1].lower() == ".env":
        return ".env files are write-protected"
    return ""


def resolve_path_for_session(
    ctx: PathPolicyContext,
    raw_path: str,
    *,
    writing: bool = False,
    realpath_verify: bool = False,
    shell_word: bool = False,
    host_only: bool = False,
) -> PathResolution:
    """Resolve a single tool-arg path against the session's policy.

    Returns a structured ``PathResolution``. Never raises on
    user-visible policy decisions — surface ``error`` verbatim to the
    LLM when ``allowed`` is False.

    The ``realpath_verify`` flag is set by the satellite's interceptor
    on the second-pass check after running ``realpath()``. Semantically
    identical to a normal check; the flag is preserved in logs for
    diagnostics.

    ``shell_word``: a word of a shell's command, which may name a process's
    streams. ``host_only``: the computer's own path, whatever its first
    folder is called.
    """
    from services import path_roles  # lazy (mirrors _protected_path_denial) —
    # also used below for the Claude bg-output read exception; without this bind
    # any satellite-host read reaching that check NameErrors.
    # 1. Reject empty / NUL / non-string values up-front.
    if not raw_path or not isinstance(raw_path, str):
        return _reject("empty path")
    if "\x00" in raw_path:
        return _reject("path contains NUL character")
    # 2. Reject other-user tilde forms unconditionally.
    if is_other_user_tilde(raw_path):
        return _reject(
            "cannot resolve another OS user's home directory"
        )
    # Fail loud when an LLM-supplied tilde-path arrives but
    # the satellite's capabilities probe never reported a home_dir.
    # Previously expand_tilde silently passed `~/Desktop` through, which
    # then classified as relative and anchored to OTO_WORKSPACE_DIR —
    # confusing for the agent (it thought the path would resolve to the
    # OS Desktop).
    if (
        raw_path.startswith("~/") or raw_path == "~"
    ) and not ctx.placement.home_dir and ctx.placement.needs_path_translation:
        return _reject(
            "satellite has not reported a home directory yet — cannot "
            "expand '~' prefix"
        )
    # 3. Tilde expansion.
    expanded, _was_tilde = expand_tilde(raw_path, ctx.placement.home_dir)
    # 4. Normalize.
    normalized = normalize_path(expanded)
    if ctx.placement.needs_path_translation:
        walked = normalized
        if ctx.work_cwd and classify_path(normalized) == "relative":
            walked = ctx.work_cwd.rstrip("/") + "/" + normalized
        why = _second_name(walked, ctx.placement, shell_word=shell_word)
        if why:
            return _reject(why, protected=True)
    # 5. Collapse `..` segments.
    if "/" in normalized:
        normalized = os.path.normpath(normalized).replace("\\", "/")
    # 6. Classify.
    kind = classify_path(normalized)
    if kind == "invalid":
        return _reject("invalid path")
    if host_only and kind == "sandbox_virtual":
        kind = "satellite_host"

    # Credential / secret denylist (mirrors auth.path_policy). Runs for EVERY
    # kind here — agent_tree included, because the OAuth token dirs live at
    # users/{u}/.credentials/<provider>-tokens/ which IS an agent-tree path,
    # and the stdio interceptor / Docker-MCP callers trust this verdict
    # verbatim (they don't re-check via auth.path_policy). resolve_path_batch
    # loops this fn, so it's covered too.
    _root = _agent_root(ctx)
    _denial = _protected_path_denial(normalized, writing=writing, agent_root=_root)
    if _denial:
        return _reject(_denial, protected=_is_secret_path(normalized, writing=writing, agent_root=_root))

    # ----- Sandbox-virtual paths ---------------------------------------
    if kind == "sandbox_virtual":
        # Inside the agent tree: existing role-based RBAC applies (the
        # caller dispatches to auth.path_policy after we translate).
        # For local sessions, we don't translate — the caller passes the
        # raw path to its existing local-sandbox logic. For remote
        # sessions, we translate to the satellite-host path.
        if not ctx.placement.needs_path_translation:
            return PathResolution(
                access_path=normalized,
                allowed=True,
                path_ref=PathRef("agent_tree", normalized.lstrip("/")),
                sandbox_relative=normalized,
            )
        # A Mac's disk folds case, so this text is also a name of its own
        # ``Users``: where nothing hands a rewritten path back, the computer
        # opens that one.
        if ctx.placement.os_family == host_os.DARWIN and _in_own_state(normalized, ctx):
            return _reject(MAC_NAME_REFUSED if _satellite_host_to_virtual(normalized, ctx) else OWN_STATE_REFUSED,
                           protected=True)
        # Remote: translate to satellite-host.
        access = _virtual_to_satellite_host(normalized, ctx)
        if not access:
            return _reject("agent context incomplete for path translation")
        return PathResolution(
            access_path=access,
            allowed=True,
            path_ref=PathRef("agent_tree", normalized.lstrip("/")),
            is_remote_pull=not writing,  # Docker MCP reads pull-through
            is_remote_push=writing,
            sandbox_relative=normalized,
        )

    # ----- Relative paths ----------------------------------------------
    if kind == "relative":
        # otodock-CLI sessions know their REAL working directory (the folder
        # the user ran `otodock` in) — anchor every relative path there,
        # `..` included, exactly like the shell the author is thinking in.
        # posixpath.normpath collapses the dots; the absolute result flows
        # through the normal admission chain (session root → home / full-fs
        # matrix → RBAC), so `..` gains no new reach — it just stops lying
        # about its base. work_cwd is only ever set for otodock-CLI
        # sessions (cwd provenance); every other session takes the
        # sandbox-virtual anchor below.
        if ctx.work_cwd:
            anchored = posixpath.normpath(
                ctx.work_cwd.rstrip("/") + "/" + normalized)
            return resolve_path_for_session(
                ctx, anchored, writing=writing,
                realpath_verify=realpath_verify, shell_word=shell_word,
            )
        # A leading `..` would escape the virtual anchor below, and the
        # policy can't know the caller's real cwd — any resolution we pick
        # is a guess (`../x` used to silently resolve to `/x` and deny with
        # a baffling error, or worse, land on a real sandbox path the
        # author never meant). Deny deterministically and say what to do.
        if normalized == ".." or normalized.startswith("../"):
            return _reject(
                "relative '..' paths resolve against the session's own "
                "root here, not your shell's working directory — state "
                "the absolute path instead"
            )
        # Anchor at the sandbox-virtual session cwd (/users/{u} for user
        # mounts, /workspace for agent scope — sandbox.get_cwd pins these,
        # and the satellite PTY spawn mirrors them), so the policy judges
        # the path the tool will actually touch. The result re-enters as
        # sandbox_virtual and flows through the normal RBAC.
        anchor = (ctx.relative_anchor or layout.V_WORKSPACE).rstrip("/")
        anchored = anchor + "/" + normalized
        return resolve_path_for_session(
            ctx, anchored, writing=writing, realpath_verify=realpath_verify,
        )

    # ----- Satellite-host absolute paths -------------------------------
    if not ctx.placement.needs_path_translation:
        # Local sandbox — no satellite. Reject absolute paths that
        # aren't sandbox-virtual.
        return _reject(
            "absolute paths outside the sandbox are not allowed in "
            "local sessions"
        )

    # Every root compare below is lexical; a spelling the host resolves to
    # another path than its text would pass them all (the machine's own
    # state included), so it is refused first, whatever the band.
    alias = _host_alias(normalized, ctx.placement)
    if alias:
        return _reject(alias, protected=True)

    # First — maybe it's actually inside the synced tree but stated as
    # an absolute satellite-host path. Translate back to sandbox-virtual
    # so role-based RBAC still applies (same admission rule whether the
    # LLM writes /workspace/foo.png or the host-equivalent).
    virtual = _satellite_host_to_virtual(normalized, ctx)
    if virtual:
        return resolve_path_for_session(
            ctx, virtual, writing=writing, realpath_verify=realpath_verify,
        )

    # The machine's own OtoDock state, its folder (the configuration and
    # machine secret, the browser profiles, the installed MCPs, the daemon)
    # and the agents root, which holds the OTHER agents' synced trees, is
    # refused to every remote session, full-filesystem pairings included.
    # Ordered AFTER the own-tree translation above (the session's own
    # ``agents/<slug>`` subtree never lands here; a name-only rule before it
    # would refuse that tree too) and BEFORE every admission band below, so
    # no band can widen it. ``protected`` closes the admin fast path as well.
    if _in_own_state(normalized, ctx):
        return _reject(OWN_STATE_REFUSED, protected=True)

    # A path on a Mac's disk is judged without the disk as well, and refused
    # when that reading is: whatever it is on a whole-disk pairing, and what
    # is refused to every session on any.
    below = _below_disk(normalized, ctx.placement)
    if below:
        again = resolve_path_for_session(ctx, below, writing=writing, shell_word=shell_word, host_only=True)
        if not again.allowed and (again.protected or ctx.placement.allow_full_fs):
            return again
        if again.allowed and again.sandbox_relative:
            return _reject(MAC_NAME_REFUSED, protected=True)

    # Pure satellite-host path (outside the agent tree): also block READING
    # the OS user's real .env secret files. Write is already denied above; an
    # agent's own in-tree workspace .env stays readable (that path resolves as
    # sandbox_virtual, never reaching this branch) — parity with local.
    if normalized.rstrip("/").rsplit("/", 1)[-1].lower() == ".env":
        return _reject(".env files are protected")

    # Claude Code CLI background-command output (.../claude-<uid>/.../tasks/
    # <id>.output): the agent's own ephemeral task output. Admit READS regardless
    # of the home / full-FS policy so Linux/macOS satellites reach parity with
    # Windows (whose temp dir happens to sit under $HOME). Ordered AFTER the
    # protected-path + .env denies above, so it can never weaken them.
    if not writing and path_roles.is_claude_bg_output_path(normalized, ctx.cli_session_id):
        return PathResolution(
            access_path=normalized,
            allowed=True,
            path_ref=PathRef("satellite_host", normalized),
            is_remote_pull=True,
            is_remote_push=False,
        )

    # Claude-CLI session runtime tree (scratchpad, background-task outputs):
    # the session's OWN subtree under the satellite-reported
    # ``<tempdir>/claude-<uid>`` root, admitted read+write so the harness's
    # own machinery works in home-only mode. Session-scoped by the sid path
    # segment (shared-admin satellites host many platform users on one OS
    # uid — they can't name each other's session UUIDs). Ordered AFTER the
    # protected-path + .env denies above, so it can never weaken them; the
    # satellite mirrors this admission with realpath + ownership tightening
    # on the file push/pull channel.
    if _is_session_runtime_path(normalized, ctx):
        return PathResolution(
            access_path=normalized,
            allowed=True,
            path_ref=PathRef("satellite_host", normalized),
            is_remote_pull=not writing,
            is_remote_push=writing,
        )

    # otodock-CLI: extra per-session allowed roots — the arbitrary cwd the
    # user ran `otodock` in (its own subtree). Admitted AFTER the protected-path
    # / .env denials above (so it can never weaken them) and BEFORE the
    # home/full-fs matrix, so an out-of-home work_cwd is reachable without
    # enabling machine-wide full-fs. Roots are realpath-normalized at build time
    # (session_state); admission here is lexical, at exact parity with the home /
    # full-fs branches below.
    for _root in ctx.session_allowed_roots:
        if _root and _is_under(normalized, _root, ctx.placement.os_family):
            return PathResolution(
                access_path=normalized,
                allowed=True,
                path_ref=PathRef("satellite_host", normalized),
                is_remote_pull=not writing,
                is_remote_push=writing,
            )

    # Pure satellite-host path. Apply the home / full-FS policy matrix.
    if ctx.placement.allow_full_fs:
        return PathResolution(
            access_path=normalized,
            allowed=True,
            path_ref=PathRef("satellite_host", normalized),
            is_remote_pull=not writing,
            is_remote_push=writing,
        )

    # Home-only mode. Path must be under the owner's home dir.
    if not ctx.placement.home_dir:
        return _reject(
            "home directory unknown for this satellite; ask the admin "
            "to enable full filesystem access for this machine"
        )
    if _is_under(normalized, ctx.placement.home_dir, ctx.placement.os_family):
        return PathResolution(
            access_path=normalized,
            allowed=True,
            path_ref=PathRef("satellite_host", normalized),
            is_remote_pull=not writing,
            is_remote_push=writing,
        )
    return _reject(
        f"path '{raw_path}' is outside the OS user's home directory; "
        "ask the user to enable full filesystem access for this "
        "machine if broader access is needed"
    )


def resolve_path_batch(
    ctx: PathPolicyContext,
    items: list[ResolveItem],
) -> list[PathResolution]:
    """Batched form. The hook always uses this — single round-trip per
    tool call regardless of arg count. Output order matches input.
    """
    return [_resolve_declared(ctx, item) for item in items]


def _resolve_declared(ctx: PathPolicyContext, item: ResolveItem) -> PathResolution:
    """The answer for one declared argument's value. Every text is judged as
    it is written, whatever its shape, without the white space around it
    (tools drop it), and the tool gets the answer. Refused beside the
    policy's own refusals: an address, an answer the host opens as another
    place (``refusal_of``), and on Windows an answer with no drive, which
    the tool would open on its current one."""
    raw = without_edge_space(item.raw_path)
    if _ADDRESS_RE.match(raw):
        return _reject(ADDRESS_NO_PLACE if item.write else ADDRESS_REFUSED)
    if item.relative_anchor:
        raw = _anchored(raw, item.relative_anchor, ctx)
        if not raw:
            return _reject(CLIMBS_REFUSED)
    res = resolve_path_for_session(
        ctx, raw, writing=item.write, realpath_verify=item.realpath_verify,
    )
    if not res.allowed:
        return res
    why = refusal_of(res, ctx.placement)
    if why:
        return _reject(why, protected=True)
    if (res.path_ref is not None and res.path_ref.kind == "satellite_host"
            and ctx.placement.os_family == host_os.WINDOWS and not _WINDOWS_DRIVE_RE.match(res.access_path)):
        return _reject(NO_DRIVE_REFUSED)
    if (anchor_folder(item.relative_anchor) and without_edge_space(item.raw_path).endswith(("/", "\\"))
            and not res.access_path.endswith(("/", "\\"))):
        # A final slash names a folder, where the tool's guard makes a file.
        return replace(res, access_path=res.access_path + "/")
    return res


def _anchored(raw: str, anchor: str, ctx: PathPolicyContext) -> str:
    """``raw`` as the declared ``anchor`` places it: a relative path below
    that folder, its ``..`` folded, anything else as it is; under
    ``workspace:<folder>`` a value with no folder (read on the raw text)
    goes into that folder of the workspace, and one that leaves the
    workspace is refused (the tool's guard would keep its name alone). ""
    for one that leaves the session's folders: what is above them has no
    name here."""
    normalized = normalize_path(raw)
    if normalized.startswith("~") or classify_path(normalized) != "relative":
        return raw
    folder = anchor_folder(anchor)
    if folder is None:
        base = anchor
    elif folder and "/" not in raw and "\\" not in raw:
        base = ctx.workspace.rstrip("/") + "/" + folder
    else:
        base = ctx.workspace
    placed = posixpath.normpath(base.rstrip("/") + "/" + normalized)
    home = ctx.workspace.rstrip("/")
    if folder and placed != home and not placed.startswith(home + "/"):
        return ""
    return placed if classify_path(placed) == "sandbox_virtual" else ""


def refusal_of(res: PathResolution, where: PlacementCapabilities) -> str:
    """Why an answer is refused to a tool, or "": the policy's own denial, an
    allowed answer that begins or ends with white space, and one that names a
    place in the agent's own tree that the host opens as another one (a path
    outside the tree meets ``_host_alias`` on its way)."""
    if not res.allowed:
        return res.error or "path denied by machine policy"
    if edge_space(res.access_path):
        return EDGE_SPACE_REFUSED
    if res.sandbox_relative and where.needs_path_translation:
        return _host_alias(res.sandbox_relative, where)
    return ""


def native_text_refusal(raw: str, where: PlacementCapabilities) -> str:
    """Why the path of an engine's own file tool, or of a patch, is refused
    by its text, or "": the engine opens another text than the policy judges.
    It drops the white space around a path (on every placement). On a
    computer that is not Windows it reads a backslash as a letter of a name,
    which the policy reads as a separator, and may walk a ``..`` the policy
    folds by text (a relative path's is the session's own anchor's). On every
    computer it may read a leading ``~`` as a name, and fold a ``..`` after it
    from another place than the home."""
    if edge_space(raw):
        return EDGE_SPACE_REFUSED
    if not where.needs_path_translation:
        return ""
    windows = where.os_family == host_os.WINDOWS
    if "\\" in raw and not windows:
        return BACKSLASH_REFUSED
    if raw.startswith("~" if windows else ("/", "~")) and ".." in raw.replace("\\", "/").split("/"):
        return DOTDOT_REFUSED
    return ""


# ---------------------------------------------------------------------------
# Context builders
# ---------------------------------------------------------------------------


def context_from_security(security_ctx: object) -> PathPolicyContext:
    """Build a ``PathPolicyContext`` from an
    ``auth.path_policy.SecurityContext`` instance.

    Used by ``check_tool_access`` so native tools (Read / Edit / Glob)
    flow through the same policy as MCP tool args. The placement is the
    context's own object, copied — no field is re-derived here. Lazy
    import keeps this module free of auth dependencies.
    """
    # Avoid circular import — security_ctx is duck-typed.
    target = getattr(security_ctx, "placement", None) or PlacementCapabilities()
    role = getattr(security_ctx, "role", roles.MANAGER) or roles.MANAGER
    # NOTE: SecurityContext.username is the filesystem slug, NOT the
    # user_sub. The policy resolver doesn't currently key on user_sub so
    # we leave it empty here; callers that need user_sub for revocation
    # checks fetch it separately.
    user_sub = ""
    agent_slug = getattr(security_ctx, "agent", "") or ""
    session_allowed_roots = tuple(
        getattr(security_ctx, "session_allowed_roots", ()) or ()
    )
    work_cwd = normalize_path(getattr(security_ctx, "work_cwd", "") or "")
    mount_username = getattr(security_ctx, "mount_username", "") or ""
    relative_anchor = layout.virtual_user_root(mount_username) if mount_username else layout.V_WORKSPACE
    return PathPolicyContext(
        placement=target,
        agent_slug=agent_slug,
        user_sub=user_sub,
        role=role,
        session_allowed_roots=session_allowed_roots,
        work_cwd=work_cwd,
        relative_anchor=relative_anchor,
        workspace=layout.virtual_workspace(mount_username),
        cli_session_id=getattr(security_ctx, "cli_session_id", "") or "",
    )


# ---------------------------------------------------------------------------
# Per-turn target revocation check
# ---------------------------------------------------------------------------


def check_target_still_valid(security_ctx: object) -> str:
    """Detect mid-session pairing revocation.

    Returns an empty string when the session's cached target is still
    valid; otherwise a human-readable rejection reason the caller can
    surface to the LLM before tearing the session down.

    v1 scope: detect the most common revocation case — the admin
    deletes the satellite row. Subtler cases (user removes their
    per-agent override while the machine still exists) are detected by
    other downstream signals (the WS reconnect tears the session
    differently).

    Local sessions short-circuit to "valid" — there's nothing to revoke.
    """
    target = getattr(security_ctx, "placement", None) or PlacementCapabilities()
    if not target.is_remote:
        return ""
    machine_id = target.machine_id
    if not machine_id:
        # An older session warmed up without the machine_id field. Treat
        # as valid to avoid false positives on transition.
        return ""
    # Late import to keep this module free of storage deps at import time.
    from storage import remote_store as _store
    machine = _store.get_remote_machine(machine_id)
    if not machine:
        return (
            "This chat's remote machine has been unpaired. "
            "Please start a new chat to continue."
        )
    return ""

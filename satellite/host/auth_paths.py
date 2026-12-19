"""Central allowlist for paths the proxy is allowed to ask the
satellite to write to or read from.

A compromised proxy could in principle craft a ``file_push`` with
``agent_slug=".."`` or an absolute-looking ``path`` to escape the
agent directory. The per-call checks in ``file_sync.apply_file_push``
already block traversal AFTER joining, but they don't validate the
slug itself. This module centralizes those rules in one place so
every receive-side handler can call the same primitive.

Authorized roots are determined at startup from ``SatelliteConfig``:
  * ``agents_dir``   — agent workspaces, user dirs, config, knowledge
  * ``mcps_dir``     — MCP packages (also written via sync_mcps, not file_push)

Anything outside these roots is rejected. The check uses path
resolution (``resolve()``) so symlinks can't escape either.
"""

from __future__ import annotations

import logging
import os
import re
import tarfile
from pathlib import Path, PureWindowsPath

logger = logging.getLogger("satellite.auth-paths")


# Agent slugs are plain identifiers — no path separators, no leading dot,
# no '..'. Reject anything else to keep ``agents_dir / slug`` from
# escaping the agents root.
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$", re.IGNORECASE)
_DRIVE = re.compile(r"[A-Za-z]:")
_PARTS = re.compile(r"[\\/]")


def is_safe_slug(slug: str) -> bool:
    """A safe slug is non-empty, no path separators, no traversal segments."""
    if not slug:
        return False
    if not _SLUG_RE.fullmatch(slug):
        return False
    return True


def is_path_under_root(path: Path, root: Path) -> bool:
    """Return True iff `path.resolve()` lives under `root.resolve()`.

    Handles symlinks (they're followed by ``resolve()`` before comparison).
    On Windows, also applies ``os.path.normcase`` to both sides since NTFS
    is case-insensitive but ``Path.relative_to``'s string compare is not —
    ``C:\\users\\…`` and ``C:\\Users\\…`` would otherwise be treated as
    distinct. Unix paths stay case-sensitive (real distinction on ext4/xfs).
    """
    try:
        resolved_path = path.resolve()
        resolved_root = root.resolve()
        # ``normcase`` folds case where the OS does (Windows) and is the
        # identity on POSIX — one call for every host.
        resolved_path = Path(os.path.normcase(str(resolved_path)))
        resolved_root = Path(os.path.normcase(str(resolved_root)))
        resolved_path.relative_to(resolved_root)
        return True
    except (ValueError, OSError):
        return False


def is_authorized_relative_path(rel_path: str) -> bool:
    """Sanity check for a relative path string: not absolute, no drive, no
    traversal segments, no NUL bytes. A drive is refused on every system, as
    ``safe_fs`` refuses it (``C:/x`` names a drive on Windows). The CALLER
    still has to join with a root and re-check via ``is_path_under_root``
    after resolution.
    """
    if not rel_path:
        return False
    if "\0" in rel_path:
        return False
    p = Path(rel_path)
    if p.is_absolute() or p.drive or _DRIVE.fullmatch(_PARTS.split(rel_path, maxsplit=1)[0]):
        return False
    if any(part == ".." for part in p.parts):
        return False
    return True


def check_start_folders(config: dict) -> None:
    """Every folder a session's start names, each key of its config that ends
    in ``_relative``, lies inside the agent's folder: text, relative, no
    drive, no ``..``, no empty part, no NUL. An empty value names the agent's
    folder itself, as ``safe_fs`` reads it: the platform sends one for an
    engine's home it keeps outside that folder. Raises ``ValueError`` naming
    the first key refused."""
    for key, value in config.items():
        if not (isinstance(key, str) and key.endswith("_relative")):
            continue
        if not isinstance(value, str):
            raise ValueError(f"the start's folder {key} is not text")
        if value and (not is_authorized_relative_path(value) or "" in _PARTS.split(value)):
            raise ValueError(f"the start's folder {key} is outside the agent's folder: {value!r}")


def agent_rel(rel_path: str, agent_slug: str) -> str:
    """The checked ``"<slug>/<rel>"`` a handler opens beneath ``agents_dir``
    through ``host.safe_fs`` (the first component is the slug itself, so a
    linked agent folder is refused at the open). The same rules as
    ``assert_agent_path_safe`` on the text: a safe slug, a relative path with
    no ``..``, no NUL, no empty or ``.`` segment. Raises ``ValueError``."""
    if not is_safe_slug(agent_slug):
        raise ValueError(f"unsafe agent_slug: {agent_slug!r}")
    if not is_authorized_relative_path(rel_path):
        raise ValueError(f"unsafe rel_path: {rel_path!r}")
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError(f"unsafe rel_path: {rel_path!r}")
    return agent_slug + "/" + "/".join(parts)


def assert_agent_path_safe(
    rel_path: str, agent_slug: str, agents_dir: Path,
) -> Path:
    """Validate + resolve an (agent_slug, rel_path) tuple to an absolute
    path under agents_dir/agent_slug. Raises ``ValueError`` with a short
    machine-readable reason on rejection.

    Caller is responsible for logging the rejection alongside ``machine_id``
    for audit context. Used by ``session_manager.file_push`` and
    ``session_manager.file_pull``.
    """
    if not is_safe_slug(agent_slug):
        raise ValueError(f"unsafe agent_slug: {agent_slug!r}")
    if not is_authorized_relative_path(rel_path):
        raise ValueError(f"unsafe rel_path: {rel_path!r}")

    agent_dir = (agents_dir / agent_slug).resolve()
    if not is_path_under_root(agent_dir, agents_dir):
        # Belt-and-suspenders: even though is_safe_slug() should prevent
        # this, double-check post-join in case the slug RE drifts.
        raise ValueError(f"agent_dir escapes agents_dir: {agent_dir}")

    target = (agent_dir / rel_path).resolve()
    if not is_path_under_root(target, agent_dir):
        raise ValueError(f"target escapes agent_dir: {target}")
    return target


#: The program's own package at most (it is 85 files and 2.4 MB unpacked).
PROGRAM_MAX_MEMBERS = 4000
PROGRAM_MAX_BYTES = 64 * 1024 * 1024


def unpack_tarball(tar: tarfile.TarFile, dest: Path, *, program: bool = False) -> None:
    """Unpack ``tar`` into ``dest``: the platform's update and a tool's
    package. Every member's path must stay under ``dest`` once resolved
    (``is_path_under_root``), checked before anything is written. Python's
    ``data`` filter then refuses links out of ``dest``, devices and pipes,
    and drops set-id bits. Where Python has no filter (python.org's last
    3.10 for Windows), this function keeps those promises itself, before
    anything is written: a regular file or a folder alone, a name with no
    drive, no root and no ``..`` read as Windows reads it, and modes as the
    filter sets them. Raises ``ValueError`` naming the first member refused.

    ``program=True`` is the program's own update: ``dest`` must be an empty
    folder, and on every Python the members are regular files and folders
    alone, at most ``PROGRAM_MAX_MEMBERS`` of them and ``PROGRAM_MAX_BYTES``
    unpacked. They are read one at a time, so the archive is refused at the
    first member past a bound, before the rest of it is read."""
    if program:
        if any(dest.iterdir()):
            raise ValueError(f"the program unpacks only into an empty folder: {dest}")
        members = _program_members(tar)
    else:
        members = tar.getmembers()
    for member in members:
        if not is_path_under_root(dest / member.name, dest):
            raise ValueError(f"tarball escaped: {member.name}")
    if hasattr(tarfile, "data_filter"):
        tar.extractall(dest, filter="data")
        return
    for member in members:
        why = _refused_without_filter(member)
        if why:
            raise ValueError(f"tarball member {member.name!r} refused: {why}")
    for member in members:
        if member.isreg():
            mode = (member.mode & 0o755) | 0o600
            member.mode = mode if mode & 0o100 else mode & ~0o111
        else:
            member.mode = (member.mode & 0o755) | 0o700
    tar.extractall(dest)


def _program_members(tar: tarfile.TarFile) -> list[tarfile.TarInfo]:
    """The program package's members, each checked as it is read."""
    members: list[tarfile.TarInfo] = []
    size = 0
    for member in tar:
        if len(members) == PROGRAM_MAX_MEMBERS:
            raise ValueError(f"the package has more than {PROGRAM_MAX_MEMBERS} members")
        why = _refused_without_filter(member)
        if why:
            raise ValueError(f"tarball member {member.name!r} refused: {why}")
        size += member.size if member.isreg() else 0
        if size > PROGRAM_MAX_BYTES:
            raise ValueError(f"the package unpacks to more than {PROGRAM_MAX_BYTES} bytes")
        members.append(member)
    return members


def _refused_without_filter(member: tarfile.TarInfo) -> str:
    """Why the ``data`` filter would refuse ``member`` (stricter on links:
    none at all), or ``""``."""
    if not (member.isreg() or member.isdir()):
        return "not a regular file or a folder"
    name = PureWindowsPath(member.name)
    if not member.name or "\0" in member.name or name.drive or name.root or ".." in name.parts:
        return "its name is absolute, names a drive or climbs"
    return ""

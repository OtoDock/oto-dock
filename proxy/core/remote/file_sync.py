"""File sync protocol — proxy side of bidirectional file sync with satellites.

Computes file manifests, diffs local vs remote, and prepares files for
push/pull operations over WebSocket. The rules of what a sync lists live in
``core/sync_rules.py``, the zones of a tree, which way a path may travel and the
three-way merge in ``core/remote/sync/``, all re-exported here.
"""

import base64
import contextlib
import logging
import os
from pathlib import Path
from stat import S_ISDIR, S_ISREG

import config
from core import file_hash, layout
from core.layers.codex import session_text
from core.remote.sync.merge import (  # noqa: F401
    FileAction,
    FileEntry,
    MergePlan,
    diff_manifests,
)
from core.remote.sync.paths import (  # noqa: F401
    PLATFORM_ONLY_TREES,
    SATELLITE_OWNED_SUBPATHS,
    is_platform_only_tree,
)
from core.remote.sync.policy import (  # noqa: F401
    DEFAULT_PUSH_ONLY_PREFIXES,
    DEFAULT_PUSH_ONLY_SEGMENTS,
    _is_other_user_or_sensitive,
    can_write_back,
    is_canonical_rel_path,
    is_engine_machinery_path,
    library_for_mirror_rel,
    library_mirror_source,
    should_sync_to_target,
)
from core.sync_rules import (  # noqa: F401
    _CACHEDIR_SIG,
    _CLAUDE_HOST_LOCAL_FILES,
    _CLAUDE_HOST_LOCAL_RE,
    _CLI_RUNTIME_CHILD_DIRS,
    _CODEX_HOST_LOCAL_FILES,
    _CODEX_RUNTIME_GLOBS,
    _ENGINE_HOME_SYNCED_CHILDREN,
    _RULE_PROTECTED_DIR_NAMES,
    _RULES_MAX_LIST,
    _RULES_MAX_MARKERS,
    _RULES_MAX_SERIALIZED,
    _RULES_MAX_STR,
    INCLUDE_DOTTED_DIRS,
    SKIP_DIRS,
    WRITE_TEMP_MARKER,
    WalkSide,
    _engine_home_children,
    _IgnoreMatcher,
    _is_claude_runtime_state,
    _is_cli_runtime_cruft_file,
    _is_engine_home,
    _is_venv_dir,
    compiled_ignore_matcher,
    is_codex_runtime_state,
    is_host_local_config_name,
    is_runtime_child,
    is_session_copy_name,
    is_unsynced_engine_home_path,
    validate_ignore_rules,
    walk_files,
)
from services.infra import safe_fs
from services.infra.path_confinement import PathOutsideRoot, normalize_rel_path

logger = logging.getLogger("otodock.file-sync")


MAX_CHUNK_SIZE = 512 * 1024  # 512KB per chunk
# Cap on individual files entering sync (manifest + push/pull legs). Config-
# driven (OTODOCK_MAX_FILE_MB); satellites receive the same value in the
# auth_result policy handshake.
MAX_FILE_SIZE = config.SYNC_MAX_FILE_BYTES


def _is_codex_runtime_state(rel_path: str) -> bool:
    """``sync_rules.is_codex_runtime_state`` with this tree's ``session_text``."""
    return is_codex_runtime_state(rel_path, session_text.is_session_file)


class _PlatformSide(WalkSide):
    """The platform's side of the one walk (``sync_rules.walk_files``): every
    folder judged beneath the agent's handle, a marker read from its own
    descriptor, the platform's own trees never entered. What it cannot list
    or read it leaves out, as a file it does not have."""

    def __init__(self, rootfd: int, pruned_at_top: frozenset[str]) -> None:
        self.rootfd = rootfd
        self.pruned_at_top = pruned_at_top

    def refused(self, rel_dir: str, dirs: list[str], files: list[str]) -> str | None:
        # Listed by name: a folder swapped for a link since is refused where
        # it stands, and nothing below it is listed or read.
        if rel_dir == ".":
            return None
        try:
            return None if S_ISDIR(safe_fs.lstat_beneath(self.rootfd, rel_dir).st_mode) else ""
        except OSError:
            return ""

    def head(self, rel: str, size: int) -> bytes:
        try:
            fd, _st = safe_fs.open_regular_for_read(self.rootfd, rel)
        except OSError:
            return b""
        try:
            return os.pread(fd, size, 0)
        except OSError:
            return b""
        finally:
            os.close(fd)

    def is_session_file(self, name: str) -> bool:
        return session_text.is_session_file(name)


def compute_manifest(
    agent_dir: Path,
    *,
    scope: str = "full",
    target_username: str | None = None,
    target_role: str = "",
    exclude_user_dirs: bool = False,
    ignore_rules: dict | None = None,
) -> list[FileEntry]:
    """Compute file manifest for an agent directory.

    Args:
        agent_dir: Root agent directory on the platform.
        scope: "full" | "config_only" (for push-only config dir).
        exclude_user_dirs: True for SHARED-ONLY agents — their mode has no
            per-user scope at all, so the ``users/`` subtree never syncs to
            any satellite (stray dirs from older installs stay platform-side).
        target_username: When set, the manifest is computed for a user-paired
            satellite owned by this username — apply the per-user
            isolation blacklist so the manifest excludes OTHER users'
            data and agent-scoped credentials. None = admin-shared
            target, no filtering (default).
        target_role: the per-agent role of the session driving
            this sync (``auth/roles.EFFECTIVE_ROLES``, or ``""`` — a
            user-paired machine whose owner holds no row, the fail-closed
            sync role). When the role is not in the owner tier
            (``roles.can_manage``), ``config/`` paths are excluded so the
            satellite never receives the agent's prompt / context files —
            ``""`` and any word the table does not know are non-owners.
        ignore_rules: VALIDATED sync-ignore rule table to apply to this
            walk, or None for a walk with no rules. The machine's walk
            applies the same table: the two walks must apply the SAME rules
            or the diff misattributes deletes.

    The walk lists by name, and what it lists is read beneath the agent's
    folder with no link followed (``safe_fs``): every folder it visits is
    checked where it stands, a file is hashed from its own descriptor, a
    pipe is never waited on. The agent's folder itself is held by its
    realpath, as the sandbox render takes it: an operator who moved it to
    another disk behind a link keeps syncing.
    """
    if not agent_dir.exists():
        return []
    with contextlib.ExitStack() as stack:
        try:
            rootfd = stack.enter_context(safe_fs.open_root(agent_dir))
        except OSError:
            return []
        return _manifest_beneath(
            agent_dir, rootfd, scope=scope, target_username=target_username,
            target_role=target_role, exclude_user_dirs=exclude_user_dirs,
            ignore_rules=ignore_rules)


def _manifest_beneath(
    agent_dir: Path, rootfd: int, *, scope: str, target_username: str | None,
    target_role: str, exclude_user_dirs: bool, ignore_rules: dict | None,
) -> list[FileEntry]:
    """``compute_manifest``'s walk, ``rootfd`` held on the agent's folder: the
    one walk of both sides (``sync_rules.walk_files``), then who may see a
    file. The platform-only trees (external callers' trees, app release
    copies, chat snapshots) live on the proxy host only, and a shared-only
    agent's ``users/`` never syncs."""
    entries: list[FileEntry] = []
    size_cap = MAX_FILE_SIZE
    pruned = frozenset(PLATFORM_ONLY_TREES) | (frozenset({layout.USERS}) if exclude_user_dirs else frozenset())
    side = _PlatformSide(rootfd, pruned)
    for file_path, rel_path, st in walk_files(agent_dir, compiled_ignore_matcher(ignore_rules), side):
        if scope == "config_only":
            rel_dir = rel_path.rpartition("/")[0]
            if rel_dir and not rel_dir.startswith(layout.CONFIG):
                continue
        # Per-user + role isolation. Single source of truth shared with the
        # active-session fan-out (``services/remote/workspace_fanout.py``) via
        # ``should_sync_to_target`` — a file ships under identical push-direction
        # policy whether it lands at session start (this manifest) or mid-turn
        # (fan-out). Drops other users' data + agent-scope credentials on
        # user-paired targets, and ``config/`` for non-owner sessions.
        if not should_sync_to_target(rel_path, target_username, target_role):
            continue
        # A file whose status could not be read, and anything but a regular
        # file (a pipe, a socket, a device), is left out: a file it does not
        # have, as before the one walk.
        if st is None or not S_ISREG(st.st_mode):
            continue
        if st.st_size > size_cap:
            logger.warning(
                "Skipping %s in manifest: %.1f MB exceeds %d MB limit",
                rel_path, st.st_size / 1024 / 1024, size_cap // 1024 // 1024,
            )
            continue
        try:
            file_hash, st = _hash_listed(rootfd, rel_path, file_path, st, max_size=size_cap)
        except OSError:
            continue
        entries.append(FileEntry(path=rel_path, hash=file_hash, size=st.st_size, mtime=st.st_mtime))
    return entries


def _unlink_quiet(p: Path) -> None:
    """Best-effort unlink — used to reap a ``.partial`` left by a failed write."""
    with contextlib.suppress(OSError):
        p.unlink(missing_ok=True)


def prune_empty_parents(file_path: Path, root: Path) -> None:
    """After a file delete, remove now-empty parent directories bottom-up.

    Sync has no rmdir action (manifests/snapshots are file-based), so a tree
    delete propagates per-file deletes and leaves the empty dir skeleton
    behind — this mirrors the deleter's intent instead. Never touches: the
    sync root, its depth-1 children (the platform skeleton — workspace/
    users/ config/ knowledge/ …), or per-user roots (users/<name>). The
    first non-empty directory stops the walk (rmdir refuses it)."""
    try:
        root_r = Path(root).resolve()
        cur = Path(file_path).parent.resolve()
    except OSError:
        return
    while True:
        try:
            rel = cur.relative_to(root_r)
        except ValueError:
            return
        depth = len(rel.parts)
        if depth < 2 or (depth == 2 and rel.parts[0] == layout.USERS):
            return
        try:
            cur.rmdir()
        except OSError:
            return
        cur = cur.parent


def _prune_empty_parents_beneath(rootfd: int, rel: str) -> None:
    """``prune_empty_parents`` on handles: after a delete beneath the root,
    remove the now-empty parents of ``rel`` bottom-up, each with ``rmdir``
    from its own parent's handle, never the root, its depth-1 children or a
    per-user root; the first directory that is not empty stops the walk."""
    parts = rel.split("/")[:-1]
    while parts:
        depth = len(parts)
        if depth < 2 or (depth == 2 and parts[0] == layout.USERS):
            return
        try:
            pfd = safe_fs.open_dir_beneath(rootfd, "/".join(parts[:-1]))
        except OSError:
            return
        try:
            os.rmdir(parts[-1], dir_fd=pfd)
        except OSError:
            return
        finally:
            os.close(pfd)
        parts.pop()


def apply_incoming_file(
    agent_dir: Path,
    path: str,
    action: str,
    content_b64: str | None = None,
    *,
    final_chunk: bool = False,
) -> None:
    """Apply a file change received from the satellite.

    Every step opens beneath the agent's folder, reached strictly from the
    agents root (``open_root(agent_dir.parent, agent_dir.name)``), with no
    component followed: a path swapped for a link after any check is refused
    (an ``OSError`` the caller logs, the sync state left un-advanced). Writes
    are atomic: `write` is ``atomic_write_beneath`` (a ``.partial`` temp
    renamed within the parent handle); `write_chunk` appends to
    ``<path>.partial`` beneath the root until `final_chunk=True`, then
    renames it onto the name.
    """
    agent_dir = Path(agent_dir)
    try:
        rel = normalize_rel_path(path)
    except PathOutsideRoot:
        logger.warning("Path traversal in incoming file: %s", path)
        return
    partial_rel = rel + ".partial"

    with safe_fs.open_root(agent_dir.parent, agent_dir.name) as rootfd:
        if action == "delete":
            safe_fs.unlink_beneath(rootfd, rel, missing_ok=True)
            _prune_empty_parents_beneath(rootfd, rel)
        elif action == "mkdir":
            safe_fs.mkdirs_beneath(rootfd, rel)
        elif action == "write":
            # "" is a real ZERO-BYTE write (b64 of empty content); only None means
            # "no inline content" (large-file flow: the caller pulls instead).
            # EDQUOT / ENOSPC / I/O: the helper removes its temp (a left-behind
            # partial would consume the agent's quota and wedge every retry)
            # and raises, so the caller leaves sync_state un-advanced and the
            # satellite re-sends once space frees up.
            if content_b64 is not None:
                safe_fs.atomic_write_beneath(
                    rootfd, rel, base64.b64decode(content_b64), mkdirs=True, fsync=True,
                )
        elif action == "write_chunk":
            parent = rel.rpartition("/")[0]
            if parent:
                safe_fs.mkdirs_beneath(rootfd, parent)
            try:
                if content_b64:
                    content = base64.b64decode(content_b64)
                    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
                    try:
                        fd = safe_fs.open_beneath(rootfd, partial_rel, flags, 0o644)
                    except safe_fs.SymlinkRefused:
                        # A link planted at the staging name: it goes (its
                        # target stays), the chunks land in a fresh file.
                        safe_fs.unlink_beneath(rootfd, partial_rel, missing_ok=True)
                        fd = safe_fs.open_beneath(rootfd, partial_rel, flags | os.O_EXCL, 0o644)
                    with os.fdopen(fd, "ab") as f:
                        f.write(content)
                        f.flush()
                        os.fsync(f.fileno())
                if final_chunk:
                    with contextlib.suppress(FileNotFoundError):
                        safe_fs.rename_beneath(rootfd, partial_rel, rel, replace=True)
            except OSError:
                # A failed chunk wedges the whole chunked transfer; drop the
                # accumulated .partial rather than leak it (same reasoning as above).
                with contextlib.suppress(OSError):
                    safe_fs.unlink_beneath(rootfd, partial_rel, missing_ok=True)
                raise


# The hashes of the platform's own trees.
HASHES = file_hash.HashCache()


def _hash_listed(root, rel: str, key: Path, st: os.stat_result, *,
                 max_size: int | None) -> tuple[str, os.stat_result]:
    """The hash of the regular file a walk listed at ``rel`` beneath ``root``
    (``HashCache.listed``): opened with no link followed and never waiting
    (``safe_fs``: an ``OSError`` for a link, a pipe, a vanished file, over
    ``max_size``)."""
    return HASHES.listed(key, st, lambda: safe_fs.open_regular_for_read(root, rel, max_size=max_size))

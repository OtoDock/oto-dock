"""The workspace file tree: one walk beneath the agent's folder, no link followed, scoped
at depth 1 to what the caller may see, then filtered by role."""

import json
import os
import stat
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path

from fastapi import HTTPException

import config
from api.agents.file_access import (
    FileRole,
    _check_engine_state,
    _check_file_role,
    _check_oauth_protected,
    _sees_config,
)
from core import layout
from services.infra import safe_fs

SKIP_DIRS = {"__pycache__", "venv", "node_modules"}


def _dir_node(name: str, rel: str, mtime: float, children: list[dict]) -> dict:
    return {
        "name": name,
        "type": "dir",
        "path": rel,
        "size": 0,
        "modified": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
        "children": children,
    }


def _file_node(name: str, rel: str, size: int, mtime: float) -> dict:
    return {
        "name": name,
        "type": "file",
        "path": rel,
        "size": size,
        "modified": datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat(),
        "children": [],
    }


def _build_tree(directory: Path, base: Path, depth: int, max_depth: int, *,
                keep: Callable[[str, int, bool], bool] | None = None,
                link_stat: Callable[[str], os.stat_result | None] | None = None,
                ) -> list[dict]:
    """Recursively build a directory tree structure (one ``stat`` per entry,
    no symlink followed).

    Excludes:
      * Hidden entries (`.foo`)
      * `SKIP_DIRS` (node_modules, venv, etc.)
      * **The folder names earlier releases gave OAuth token copies**
        (``mcp_registry.get_protected_credentials_subpaths()``). Filtered
        for EVERY role (including admin) because raw OAuth tokens have
        no UX value in the file tree — the OAuth connect/disconnect UI
        is the intended management surface.
      * Entries ``keep(rel, depth, is_dir)`` refuses: the scoped walk
        decides at depth 1 what the caller may see before descending.
      * Symlinks, unless ``link_stat(rel)`` returns the stat of a regular
        file the caller may read: the link is then listed as that file.
    """
    if depth > max_depth:
        return []

    base_rel = "" if directory == base else directory.relative_to(base).as_posix()
    # Each level is opened beneath ``base`` with no link followed (a folder
    # replaced by a link since its parent was listed lists nothing), and its
    # entries are read from that handle.
    try:
        dirfd = safe_fs.open_dir_beneath(base, base_rel)
    except OSError:
        return []
    try:
        return _tree_level(dirfd, directory, base, base_rel, depth, max_depth, keep, link_stat)
    finally:
        os.close(dirfd)


def _tree_level(dirfd: int, directory: Path, base: Path, base_rel: str, depth: int, max_depth: int,
                keep: Callable[[str, int, bool], bool] | None,
                link_stat: Callable[[str], os.stat_result | None] | None) -> list[dict]:
    """One level of :func:`_build_tree`, listed from ``dirfd``."""
    try:
        with os.scandir(dirfd) as it:
            entries = list(it)
    except OSError:
        return []

    from services.mcp import mcp_registry
    protected_subpaths = mcp_registry.get_protected_credentials_subpaths()

    def _rel(name: str) -> str:
        return f"{base_rel}/{name}" if base_rel else name

    # Separate dirs and files, filter hidden and skip dirs
    dirs: list[tuple[str, str, os.stat_result]] = []
    files: list[tuple[str, str, os.stat_result]] = []
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            if entry.is_symlink():
                if link_stat is None:
                    continue
                st = link_stat(_rel(entry.name))
                if st is None:
                    continue
                files.append((entry.name, _rel(entry.name), st))
                continue
            if entry.is_dir(follow_symlinks=False):
                if entry.name in SKIP_DIRS:
                    continue
                if entry.name in protected_subpaths:
                    continue
                if keep is not None and not keep(_rel(entry.name), depth, True):
                    continue
                dirs.append((entry.name, _rel(entry.name), entry.stat(follow_symlinks=False)))
            elif entry.is_file(follow_symlinks=False):
                if keep is not None and not keep(_rel(entry.name), depth, False):
                    continue
                files.append((entry.name, _rel(entry.name), entry.stat(follow_symlinks=False)))
        except OSError:
            continue

    # Sort alphabetically
    dirs.sort(key=lambda t: t[0])
    files.sort(key=lambda t: t[0])

    result = []

    # Dirs first
    for name, rel, st in dirs:
        result.append(_dir_node(
            name, rel, st.st_mtime,
            _build_tree(directory / name, base, depth + 1, max_depth,
                        keep=keep, link_stat=link_stat),
        ))

    # Then files
    for name, rel, st in files:
        result.append(_file_node(name, rel, st.st_size, st.st_mtime))

    return result


def _build_tree_scoped(name: str, role: FileRole, username: str, *,
                       full: bool = False) -> list[dict]:
    """The tree ``GET /v1/agents/{name}/files`` returns: the walk decides at
    depth 1 what the caller may see (`_filter_tree`'s rule) and never enters
    other users' folders, ``config`` for a non-owner or the platform-only
    trees, so its cost follows the caller's view, not the agent's size.
    ``full`` (an API-key caller) keeps every tree but the platform-only ones.
    ``_filter_tree`` still runs last as the safety net."""
    from core.remote.file_sync import is_platform_only_tree
    agent_dir = config.get_agent_dir(name)
    owner_tier = _sees_config(role)
    own_users = layout.user_rel(username) if username else ""

    def keep(rel: str, depth: int, is_dir: bool) -> bool:
        if depth == 1:
            if is_platform_only_tree(rel):
                return False
            if full:
                return True
            if rel in (layout.WORKSPACE, layout.KNOWLEDGE):
                return True
            if rel == layout.CONFIG:
                return owner_tier
            if rel == layout.USERS:
                return is_dir and bool(own_users)
            return False
        if depth == 2 and not full and rel.startswith(layout.USERS + "/"):
            return is_dir and rel == own_users
        return True

    def link_stat(rel: str) -> os.stat_result | None:
        # A link is listed only where its target is a regular file inside
        # this agent's tree that the caller may read (the read route opens
        # the target through the same resolved-path check); anything else,
        # a directory included, stays out of the listing.
        try:
            canonical = safe_fs.canonical_rel(config.AGENTS_DIR, f"{name}/{rel}")
        except OSError:
            return None
        first, _, agent_rel = canonical.partition("/")
        if first != name or not agent_rel or is_platform_only_tree(agent_rel):
            return None
        try:
            if full:
                _check_oauth_protected(agent_rel)
                _check_engine_state(agent_rel)
            else:
                _check_file_role(agent_rel, role, writing=False, username=username)
        except HTTPException:
            return None
        try:
            st = safe_fs.lstat_beneath(config.AGENTS_DIR, canonical)
        except OSError:
            return None
        return st if stat.S_ISREG(st.st_mode) else None

    tree = _build_tree(agent_dir, agent_dir, depth=1, max_depth=20,
                       keep=keep, link_stat=link_stat)
    tree = [e for e in tree if not is_platform_only_tree(e.get("path") or "")]
    if not full:
        tree = _filter_tree(tree, role, username=username)
    return tree


def _tree_json(name: str, role: FileRole, username: str, full: bool) -> bytes:
    tree = _build_tree_scoped(name, role, username, full=full)
    return json.dumps({"tree": tree}, ensure_ascii=False,
                      separators=(",", ":")).encode("utf-8")


def _filter_tree(nodes: list[dict], role: FileRole, username: str = "") -> list[dict]:
    """Filter file tree based on role permissions (3-tier model).

    - Viewer: sees knowledge/, workspace/, own users/{username}/.
      Can WRITE only own users/{username}/.
    - Editor: sees knowledge/, workspace/, own users/{username}/.
      Can WRITE workspace + own users/{username}/; knowledge is read-only.
    - Manager (= owner): all four subtrees including config/, full RW.
    - Admin: owner-tier view — config/ visible, users/ filtered to their
      OWN folder like everyone else. Other users' personal dirs are
      private-by-default even from admins in the browsing UI; targeted
      admin cross-user path access (recover-bin restores) stays available
      via _check_file_role.

    `/config/` is OWNER-only (admin + manager) — editor + viewer don't
    see it at all (no tree entry, no read, no write). Config shapes
    agent behavior — owner curation, not workspace collaboration.
    """
    result = []
    # Owner-tier (manager + admin) sees config too. Editor + viewer
    # omit it entirely.
    owner_tier = _sees_config(role)
    for node in nodes:
        if node["type"] == "dir" and node["name"] == layout.USERS and node.get("children"):
            # Show users/ but filter to own username only
            filtered = node.copy()
            filtered["children"] = [
                c for c in node["children"]
                if c["type"] == "dir" and c["name"] == username
            ] if username else []
            if filtered["children"]:
                result.append(filtered)
        elif node["name"] == layout.CONFIG:
            if owner_tier:
                result.append(node)
            # else: hidden from editor + viewer
        elif node["name"] in (layout.WORKSPACE, layout.KNOWLEDGE):
            # All non-admin user roles see these two top-level subtrees.
            # Write access is decided per-role in _check_file_role.
            result.append(node)
    return result

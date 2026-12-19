"""Who may do what to a path in an agent's folder: a no-user session's grant, the role,
OAuth and engine-state gates, the path guards and the resolution a files route trusts, and
the sentences a refused file operation answers with."""

import errno
import logging
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from fastapi import HTTPException

import config
from auth import roles
from auth.path_policy import PRESS_NONE, _path_under
from auth.providers import PrincipalKind, UserContext
from core import agent_folder, layout
from services.infra import safe_fs
from services.infra.path_confinement import (
    PATH_MAX_CHARS,
    PATH_TOO_LONG,
    PathOutsideRoot,
    normalize_rel_path,
    resolve_under,
)
from storage import database as task_store
from storage.pg import run_db

logger = logging.getLogger("otodock.agents")


@dataclass(frozen=True)
class _SessionGrant:
    """What a no-user session (an agent-scope task, a trigger, a delegate
    worker, a meeting, a check's judge) reaches through the files API: the
    tree its sandbox mounts (``core/sandbox/sandbox.py``, the no-user
    branch), judged with its live context. ``workspace/`` and ``knowledge/``
    are read; ``workspace/`` is written at the workspace tier, ``knowledge/``
    only with the manager-provenance grant (``knowledge_rw``); ``config/`` is
    read and, at the owner tier, written only when the context shows it; no
    person's folder; a read-only context (a judge) writes nothing; an app
    button's press that reaches no folder of the agent reaches nothing."""

    session_id: str
    role: str
    config_visible: bool
    knowledge_rw: bool
    read_only: bool
    no_folders: bool = False

    @classmethod
    def of(cls, session_id: str, ctx) -> "_SessionGrant":
        return cls(
            session_id=session_id, role=str(ctx.role or ""),
            config_visible=bool(ctx.effective_config_visible),
            knowledge_rw=bool(getattr(ctx, "knowledge_rw", False)),
            read_only=getattr(ctx, "read_only", False) is True,
            no_folders=getattr(ctx, "press_reach", "") == PRESS_NONE,
        )

    def check(self, path: str, *, writing: bool) -> None:
        def under(scope: str) -> bool:
            return path == scope or path.startswith(scope + "/")
        if self.no_folders:
            raise HTTPException(status_code=403, detail="This button's call reaches none of the agent's files")
        if under(layout.CONFIG):
            if not self.config_visible:
                raise HTTPException(status_code=403, detail="This session does not see the agent's config")
            if writing and not roles.can_manage(self.role):
                raise HTTPException(status_code=403, detail="This session cannot change the agent's config")
        elif under(layout.KNOWLEDGE):
            if writing and not self.knowledge_rw:
                raise HTTPException(status_code=403, detail="This session cannot change the agent's knowledge")
        elif under(layout.WORKSPACE):
            if writing and not roles.can_write_workspace(self.role):
                raise HTTPException(status_code=403, detail="This session cannot write the workspace")
        else:
            raise HTTPException(status_code=403, detail="Access denied: path outside allowed scope")
        if writing and self.read_only:
            raise HTTPException(status_code=403, detail="This session writes no files")


#: The role a files call is judged at: a person's role on the agent, or a
#: no-user session's grant.
FileRole = str | _SessionGrant


def _grant_of_session(session_id: str) -> _SessionGrant:
    """The grant of a no-user session, from its live context; 403 when the
    session has none (gone, or closing: the context goes before the token
    stops being taken)."""
    from core.session.session_state import get_session_security
    ctx = get_session_security(session_id) if session_id else None
    if ctx is None:
        raise HTTPException(status_code=403, detail="This session has no files access")
    return _SessionGrant.of(session_id, ctx)


def _session_grant(u: UserContext) -> _SessionGrant | None:
    """``u``'s grant when it is a no-user session, else None (a person is
    judged at their role, the master key keeps the admin tier)."""
    return _grant_of_session(u.session_id or "") if u.is_no_user_session else None


def _sees_config(role: FileRole) -> bool:
    """Whether ``config/`` is in the caller's view: the owner tier, or a
    session whose context shows it."""
    if isinstance(role, _SessionGrant):
        return role.config_visible
    return roles.can_manage(role)


def _check_path_traversal(resolved: Path, agent_dir: Path) -> None:
    """Raise 403 if the resolved path escapes the agent directory."""
    if not _path_under(resolved, agent_dir):
        raise HTTPException(
            status_code=403, detail=_OUTSIDE
        )


_OUTSIDE = "That path is outside this agent's files."


_GONE = "That file or folder no longer exists."


_TAKEN = "Something with that name already exists."


_QUOTA_FULL = "This folder reached its storage limit. An admin can raise it in Setup, System Settings."


_DISK_FULL = "The server's disk is full."


_IN_USE = "The file is in use. Try again in a moment."


_BUSY = "The server is busy. Try again in a moment."


_NOT_ALLOWED = "OtoDock is not allowed to read or change this file."


# What a person reads for a filesystem error, by its class; the OS's own
# text carries server paths and goes to the log only.
_FS_ERRNO_SENTENCES = {
    errno.ENOENT: _GONE,
    errno.EEXIST: _TAKEN,
    errno.ENOTDIR: "A file is in the way of that folder.",
    errno.EISDIR: "A folder is in the way of that file.",
    errno.EACCES: _NOT_ALLOWED,
    errno.EPERM: _NOT_ALLOWED,
    errno.EROFS: "These files cannot be changed.",
    errno.EDQUOT: _QUOTA_FULL,
    errno.ENOSPC: _DISK_FULL,
    errno.ENAMETOOLONG: "The name is too long.",
    errno.ENOTEMPTY: "The folder is not empty.",
    errno.EBUSY: _IN_USE,
    errno.ETXTBSY: _IN_USE,
    errno.EMFILE: _BUSY,
    errno.ENFILE: _BUSY,
    errno.EIO: "The disk could not be read or written.",
}


def _fs_error_reason(e: OSError | shutil.Error) -> str:
    """The sentence a person reads for a failed file operation."""
    if isinstance(e, OSError) and e.errno in _FS_ERRNO_SENTENCES:
        return _FS_ERRNO_SENTENCES[e.errno]
    return "Could not change the file. The server log has the details."


def _check_oauth_protected(*paths: str) -> None:
    """Refuse the request if ANY of the supplied paths names a folder
    earlier releases gave OAuth token copies
    (``mcp_registry.get_protected_credentials_subpaths``), or lies under a
    ``.credentials`` folder (``knowledge/.credentials``,
    ``users/<u>/.credentials``), which every session's sandbox masks
    whatever is left in it.

    Fires for EVERY role (even admin) because the OAuth connect/disconnect
    UI is the intended management surface; raw token JSON has no UX value
    and exposing it via the file API enables exfiltration.

    Accepts agent-relative paths (``workspace/google-tokens/x.json``,
    ``users/alice/google-tokens/y.json``) — splits on '/' to inspect
    each segment. Empty paths and the agent root are no-ops.

    Raises ``HTTPException(403)`` on a match.
    """
    from services import path_roles
    for p in paths:
        if not p:
            continue
        if (layout.CREDENTIALS_DIR in p.split("/")
                or path_roles.is_protected_credentials_path(p)):
            raise HTTPException(
                status_code=403,
                detail=(
                    "OAuth credentials are protected. "
                    "Manage accounts in User Settings, Integrations."
                ),
            )


def _check_engine_state(path: str) -> None:
    """403 for a scope-root ``.claude``/``.codex`` path, EVERY principal: the
    engines' state there (the subscription login, the MCP config carrying a
    session token, the hook scripts every session of that scope runs) is
    platform-written and never served or written through the files API."""
    from services import path_roles
    if path_roles.in_session_state_dir(path):
        raise HTTPException(status_code=403, detail="Access denied: engine state is not accessible")


def _check_git_part(path: str) -> None:
    """403 for a write beneath a ``.git`` part, EVERY principal: no server
    writer creates or writes into a repository's own folder. A read stays."""
    from services import path_roles
    if path_roles.git_part(path):
        raise HTTPException(status_code=403, detail=path_roles.GIT_PART_REFUSED)


def _check_file_role(path: str, role: FileRole, writing: bool = False, username: str = "") -> None:
    """Enforce role-based file access restrictions (3-tier model).

    Read access:
      - Viewer / Editor: knowledge/, workspace/, own users/{username}/.
        NO access to config/ — it's owner-only.
      - Manager: knowledge/, workspace/, config/, own users/{username}/.
      - Admin: full access (other users too).

    Write access:
      - Viewer: own users/{username}/ only.
      - Editor: own users/{username}/ + workspace/.
      - Manager: own users/{username}/ + workspace/ + config/ + knowledge/.
      - Admin: full access.

    OAuth credential dirs (manifest-driven, see
    ``mcp_registry.get_protected_credentials_subpaths``) are checked
    FIRST and rejected for every role (including admin) — raw token JSON
    is not surfaceable via the file API.
    """
    # OAuth credentials gate — universal (even admin). Must come before
    # the admin shortcut below.
    _check_oauth_protected(path)
    _check_engine_state(path)
    if writing:
        _check_git_part(path)

    if isinstance(role, _SessionGrant):
        role.check(path, writing=writing)
        return
    if roles.is_admin(role):
        return

    def _in_scope(p: str, scope: str) -> bool:
        return p == scope or p.startswith(scope + "/")

    # Determine which scopes this role is allowed to READ from.
    # Viewer + editor can read workspace + knowledge + own user dir;
    # manager can additionally read /config/. Config is owner-only.
    own_user_scope = layout.user_rel(username) if username else ""
    owner_tier = roles.can_manage(role)  # admin already returned above
    read_allowed = (
        (own_user_scope and _in_scope(path, own_user_scope))
        or _in_scope(path, layout.KNOWLEDGE)
        or _in_scope(path, layout.WORKSPACE)
        or (owner_tier and _in_scope(path, layout.CONFIG))
    )
    if not read_allowed:
        if _in_scope(path, layout.CONFIG):
            raise HTTPException(
                status_code=403,
                detail="Agent config is owner-only and not accessible to editors or viewers",
            )
        raise HTTPException(status_code=403, detail="Access denied: path outside allowed scope")

    if not writing:
        return

    # Write tier checks: a role the table does not know writes as a viewer.
    if not roles.can_write_workspace(role):
        if not own_user_scope or not _in_scope(path, own_user_scope):
            raise HTTPException(
                status_code=403,
                detail="Viewers can write only to their own user directory",
            )
    elif not roles.can_manage(role):
        # Editor / contributor can write own user dir + workspace/. Knowledge
        # is owner-curated.
        if (
            (own_user_scope and _in_scope(path, own_user_scope))
            or _in_scope(path, layout.WORKSPACE)
        ):
            return
        raise HTTPException(
            status_code=403,
            detail="Only a manager of this agent can change its knowledge.",
        )
    else:
        # Manager / admin (the owner tier): own user dir + workspace/ + config/ + knowledge/.
        if (
            (own_user_scope and _in_scope(path, own_user_scope))
            or _in_scope(path, layout.CONFIG)
            or _in_scope(path, layout.KNOWLEDGE)
            or _in_scope(path, layout.WORKSPACE)
        ):
            return
        raise HTTPException(status_code=403, detail="Access denied: path outside allowed scope")


def safe_agent_path(
    agent_dir: Path, name: str, raw_path: str, user: UserContext, *, writing: bool = False,
    username: str | None = None, app_identity: bool = False,
) -> tuple[Path, str]:
    """Resolve a user-supplied agent-relative path to a safe absolute Path and
    authorize the RESOLVED location against the caller's role.

    Canonicalize first (reject NUL / '.' / '..', then follow symlinks via
    ``resolve()``), confine to the agent tree, and only THEN run the role check
    — on the post-resolution agent-relative path. Authorizing the resolved path
    (not the raw one) is what defeats both ``..`` traversal and a symlink that
    escapes the caller's scope (e.g. ``workspace/link -> ../config``): the role
    check sees the real target, not the scope the caller named. OAuth credential
    dirs are denied for every principal.

    A real user (dashboard cookie / USER_SESSION) is gated by its per-agent
    role; a no-user session (AGENT_SESSION) by its grant (``_SessionGrant``:
    the tree its sandbox mounts); the master key keeps full access, and so
    does the app identity (``app_identity``, the catalog's own call: the
    app's declared prefixes are its gate). Returns ``(resolved_path,
    username)`` — username is "" for non-user principals.
    ``username`` skips the store lookup (a caller that fetched it on the DB
    lane, ``_username_of``, passes it).

    The answer is the canonical location; a caller opens it beneath
    ``AGENTS_DIR`` through ``safe_fs`` with the rel ``_agent_rel`` builds
    (``canonical_rel`` then the strict open), never by name.

    Raises HTTPException(400/403) on a bad or out-of-scope path.
    """
    if "\x00" in raw_path:
        raise HTTPException(status_code=400, detail="Invalid path")
    norm = _normalize_path(raw_path)  # rejects empty / '.' / '..' segments
    agent_root = agent_folder.agent_root(name)
    try:
        resolved = resolve_under(agent_root / norm, agent_root)
    except PathOutsideRoot as exc:
        raise HTTPException(status_code=403, detail=_OUTSIDE) from exc
    rel = resolved.relative_to(agent_root).as_posix()
    _check_oauth_protected(rel)  # OAuth token dirs are off-limits to EVERY principal
    _check_engine_state(rel)
    # The platform-only siblings of the workspace (release copies, chat
    # snapshots, external callers' trees) are served by their own routes and
    # never through the files API, admins included.
    from core.remote.file_sync import is_platform_only_tree
    if is_platform_only_tree(rel):
        raise HTTPException(status_code=403, detail="Access denied: path outside allowed scope")
    if writing:
        # Knowledge-library mirrors gate on the attachment's writable flag,
        # for EVERY principal (incl. admin + agent sessions): mirror content
        # is projector-owned, and a read-only mirror is edited at its SOURCE.
        _check_library_mirror_write(rel, name)
    uname = ""
    if user.acting_sub is not None:
        uname = (task_store.get_username_by_sub(user.sub) or "") if username is None else username
        _check_file_role(rel, user.acting_role(name), writing=writing, username=uname)
    elif not app_identity and (grant := _session_grant(user)) is not None:
        _check_file_role(rel, grant, writing=writing)
    return resolved, uname


def _check_library_mirror_write(rel: str, agent: str) -> None:
    """403 for writes into ``knowledge/shared/`` unless the target lies
    inside an RW-attached library SUBTREE (segment-wise — libraries are
    per-subtree). The bare ``shared/`` namespace, the slug level, and any
    path outside every attached subtree are reserved (projector-owned)."""
    parts = rel.split("/")
    if len(parts) < 2 or parts[0] != layout.KNOWLEDGE or parts[1] != "shared":
        return
    if len(parts) == 2:
        raise HTTPException(
            status_code=403,
            detail="knowledge/shared/ is reserved for shared knowledge "
                   "library mirrors",
        )
    src, sub_rel = parts[2], "/".join(parts[3:])
    from storage.knowledge import db_knowledge_libraries
    att = db_knowledge_libraries.attachment_covering(src, agent, sub_rel)
    if att is None or not att["writable"]:
        raise HTTPException(
            status_code=403,
            detail=f"This is a read-only copy of a shared library. Change it "
                   f"on the agent {src}, where the library comes from.",
        )


def _dashboard_writer(u, username: str | None = None) -> str | None:
    """The username slug to record as ``file_author`` for a dashboard write, or
    None for an API-key / agent-scope write (no human identity). ``username``
    is the value ``_username_of`` fetched off the loop."""
    if getattr(u, "is_api_key", False):
        return None
    if username is not None:
        return username or None
    from storage import database as task_store
    return task_store.get_username_by_sub(u.sub) or None


def _acts_as_person(u: UserContext) -> bool:
    """Whether a file operation is judged at a person's role: a cookie, or a
    session token that names a person. The master key keeps the admin tier
    with no person; a no-user session is judged by its grant."""
    return not u.is_api_key or u.kind in (PrincipalKind.USER_SESSION, PrincipalKind.API_KEY)


def _op_role(u: UserContext, name: str) -> FileRole:
    """The role a move, copy or zip is judged at: a person's role on the
    agent, a no-user session's grant, the master key's admin tier."""
    if _acts_as_person(u):
        return u.acting_role(name)
    return _session_grant(u) or roles.ADMIN


async def _username_of(u: UserContext) -> str:
    """The caller's username slug, read on the DB lane (the one store hop the
    write routes need; ``""`` for a principal with no person)."""
    if u.acting_sub is None:
        return ""
    return await run_db(task_store.get_username_by_sub, u.sub) or ""


def _agent_rel(name: str, resolved: Path, agent_dir: Path) -> str:
    """The rel the helpers open beneath ``AGENTS_DIR`` for ``safe_agent_path``'s
    answer: the agent's own NAME, then the answer below the agent root's
    realpath. The first component is the name, never the realpath's first
    segment, so an agent folder swapped for a link is refused at the open."""
    sub = resolved.relative_to(agent_folder.agent_root(name)).as_posix()
    return name if sub in ("", ".") else f"{name}/{sub}"


def _sub_of(name: str, agents_rel: str) -> str:
    """The agent-relative form of a ``_agent_rel`` answer (the API's path shape)."""
    return agents_rel[len(name) + 1:] if agents_rel != name else ""


def _fs_refusal(exc: OSError, name: str, op: str) -> HTTPException:
    """The HTTP answer for a filesystem step (``op``) that failed beneath the
    root: a refusal of the helpers (a link met on the way, an escape) is the
    same 403 the string check gives; a missing path 404; a name in use 409 (a
    file standing where a directory of the path should be included); a full
    folder or disk 507; anything else a 500 worded by its class, the cause
    to the log."""
    if isinstance(exc, safe_fs.SafeFsError):
        return HTTPException(status_code=403, detail=_OUTSIDE)
    if isinstance(exc, FileNotFoundError):
        return HTTPException(status_code=404, detail=_GONE)
    if isinstance(exc, FileExistsError):
        return HTTPException(status_code=409, detail=_TAKEN)
    if isinstance(exc, NotADirectoryError):
        return HTTPException(status_code=409, detail="A file is in the way of that folder.")
    if isinstance(exc, IsADirectoryError):
        return HTTPException(status_code=409, detail="A folder is in the way of that file.")
    if exc.errno in (errno.EDQUOT, errno.ENOSPC):
        return HTTPException(status_code=507, detail=_fs_error_reason(exc))
    logger.warning("%s in agent %s failed: %s", op, name, exc)
    return HTTPException(status_code=500, detail=_fs_error_reason(exc))


def _scope_root(path: str) -> str:
    """Return the top-level scope segment of an agent-relative path.

    Used to enforce that recursive operations don't cross scope boundaries
    (e.g. a manager recursive-deleting `users/` would otherwise wipe every
    user's dir). Scopes: `config`, `workspace`, `users/<username>`.
    """
    parts = path.strip("/").split("/")
    if not parts or not parts[0]:
        return ""
    if parts[0] == layout.USERS:
        return layout.user_rel(parts[1]) if len(parts) > 1 else layout.USERS
    return parts[0]


def _candidate_names(name: str):
    """``name``, then ``stem_1``, ``stem_2``, ... up to 99: the destination
    names a move, a copy or a restore tries in order, each reserved with an
    exclusive create or rename (never probed for). Mirrors
    ``api.media.uploads``' conflict suffixes."""
    yield name
    stem, ext = os.path.splitext(name)
    for i in range(1, 100):
        yield f"{stem}_{i}{ext}"


def _under_scope(sub: str, scope: str) -> bool:
    return bool(scope) and (sub == scope or sub.startswith(scope + "/"))


def _assert_no_symlink_escape(agents_rel: str, scope_rel: str) -> None:
    """Walk the subtree at ``agents_rel`` (beneath ``AGENTS_DIR``) and raise
    403 when a link inside it resolves outside ``scope_rel`` (both forms are
    ``<agent>/...``). The walk never follows a link; regular entries are not
    resolved (the root is already the resolved answer), only the links are,
    once each. A file source needs no walk. Pure filesystem, no DB, no auth."""
    agents_real = os.path.realpath(config.AGENTS_DIR)
    scope_real = os.path.realpath(os.path.join(agents_real, scope_rel))
    try:
        st = safe_fs.lstat_beneath(config.AGENTS_DIR, agents_rel)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=_GONE) from exc
    except OSError as exc:
        raise HTTPException(status_code=403, detail=_OUTSIDE) from exc
    if not stat.S_ISDIR(st.st_mode):
        return

    def _unreadable(err: OSError) -> None:
        raise HTTPException(status_code=400, detail="Cannot resolve a path in the subtree")

    for step in safe_fs.walk_beneath(config.AGENTS_DIR, agents_rel, onerror=_unreadable):
        for lname in step.symlinks:
            try:
                target = os.readlink(lname, dir_fd=step.dirfd)
            except OSError as exc:
                raise HTTPException(status_code=400, detail="Cannot resolve a path in the subtree") from exc
            landed = os.path.realpath(os.path.join(agents_real, step.rel, target))
            if landed != scope_real and not landed.startswith(scope_real + os.sep):
                raise HTTPException(
                    status_code=403,
                    detail="Subtree contains a symlink escaping the scope",
                )


def _normalize_path(p: str) -> str:
    """Strip leading/trailing slashes; reject a path past ``PATH_MAX_CHARS``
    before anything reads it, then empty / `.` / `..` segments and a NUL
    (``path_confinement.normalize_rel_path``)."""
    if len(p) > PATH_MAX_CHARS:
        raise HTTPException(status_code=400, detail=PATH_TOO_LONG)
    if not p.strip("/"):
        raise HTTPException(status_code=400, detail="Empty path")
    try:
        return normalize_rel_path(p)
    except PathOutsideRoot as exc:
        raise HTTPException(status_code=400, detail=f"Invalid path: {p}") from exc


def _resolve_user_session_info(u: UserContext, agent: str) -> tuple[str, str]:
    """Return (role, username) for the calling session, used by file-role checks."""
    from storage import database as task_store
    role = u.acting_role(agent)
    username = task_store.get_username_by_sub(u.sub) or ""
    return role, username


def _check_resolved_role(resolved: Path, agent_dir: Path, role: FileRole, *, writing: bool,
                         username: str) -> None:
    """``_check_file_role`` on the agent-relative form of a resolved path
    (the traversal check already confined it to the agent tree)."""
    rel = resolved.relative_to(agent_dir).as_posix()
    if rel in ("", "."):
        raise HTTPException(status_code=403, detail="Access denied: path outside allowed scope")
    _check_file_role(rel, role, writing=writing, username=username)


def _check_path_count(paths: list[str], limit: int, act: str) -> None:
    """Refuse a list of more paths than one ``act`` (a download, a move, a
    copy) takes, counted as sent, before anything reads a path: what follows
    reads every path, and a download's fold compares each with every other.
    A limit of 0 or less is no cap."""
    if limit > 0 and len(paths) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"This {act} has {len(paths)} files and folders, and one {act} takes at most {limit}.",
        )


def _validate_op_paths(
    src_paths: list[str],
    dest_dir: str,
    *,
    agent_dir: Path,
    role: FileRole,
    username: str,
    writing_on_source: bool,
) -> tuple[list[tuple[str, Path]], Path]:
    """Validate src_paths + dest_dir for a move/copy op.

    Cross-scope ops are explicitly allowed by the API contract — each source
    is validated against its own role-scope, dest against its own. Returns
    the normalized + resolved sources alongside the resolved dest Path so
    the caller can pass them to `_assert_no_symlink_escape`.
    """
    if not src_paths:
        raise HTTPException(status_code=400, detail="Pick at least one file or folder.")
    _check_path_count(src_paths, config.FILE_OP_MAX_PATHS, "move" if writing_on_source else "copy")

    # Destination first — exists, is a dir, writable for the role.
    dest_norm = _normalize_path(dest_dir)
    _check_file_role(dest_norm, role, writing=True, username=username)
    dest_resolved = (agent_dir / dest_norm).resolve()
    _check_path_traversal(dest_resolved, agent_dir)
    # The write lands where the path RESOLVES: a symlinked destination
    # (``workspace/ctx -> ../config/context``) is judged as its target.
    _check_resolved_role(dest_resolved, agent_dir, role, writing=True, username=username)
    if not dest_resolved.exists():
        raise HTTPException(status_code=404, detail=f"Destination not found: {dest_dir}")
    if not dest_resolved.is_dir():
        raise HTTPException(status_code=400, detail="Destination must be a directory")

    # Each source: normalize, role check (read for copy, write for move via flag),
    # resolve, traversal check, exists, no-loop (dest not inside source).
    resolved: list[tuple[str, Path]] = []
    for raw in src_paths:
        norm = _normalize_path(raw)
        _check_file_role(norm, role, writing=writing_on_source, username=username)
        _check_git_part(f"{dest_norm}/{norm.rsplit('/', 1)[-1]}")
        src_resolved = (agent_dir / norm).resolve()
        _check_path_traversal(src_resolved, agent_dir)
        _check_resolved_role(src_resolved, agent_dir, role, writing=writing_on_source,
                             username=username)
        if not src_resolved.exists():
            raise HTTPException(status_code=404, detail=f"Source not found: {raw}")
        # Loop guard: dest must not equal or be inside any source.
        if dest_resolved == src_resolved or dest_resolved.is_relative_to(src_resolved):
            raise HTTPException(
                status_code=400,
                detail=f"Destination is inside source path: {raw}",
            )
        resolved.append((norm, src_resolved))

    return resolved, dest_resolved

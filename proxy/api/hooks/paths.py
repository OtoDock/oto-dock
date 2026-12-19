"""Sandbox path resolution for hooks: the resolve-path and resolve-tool-arg-paths
routes and the helpers that turn a hook's path form into a host path
(``_classify_and_pull``, ``_sandbox_to_host``, ``_session_scope_root``).

One of the pieces of the hook callback API assembled by ``api/hooks/hooks.py``
(its docstring holds the path-form contract). Routes register on this module's
``router``; the facade includes it.
"""

import asyncio
import logging
import os
import re
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

import config
from api.sessions.sessions import verify_session_match_async
from auth import check_call, check_paths, roles
from auth.path_policy import (
    SecurityContext,
    check_host_path_access,
)
from core import check_pool, layout
from core.session.session_state import (
    get_session_security,
)
from services.infra import safe_fs

if TYPE_CHECKING:
    from services.path_policy_v2 import PathResolution

logger = logging.getLogger("otodock")
router = APIRouter()


# ---------------------------------------------------------------------------
# Sandbox path resolution — used by Docker MCPs (file-tools, etc.)
# ---------------------------------------------------------------------------

#: A hook request's path field: the longest path any of the three systems
#: opens. A longer one is refused before any judging.
PathText = Annotated[str, Field(max_length=check_call.PATH_FIELD_MAX_CHARS)]


class ResolvePathRequest(BaseModel):
    session_id: str
    path: PathText
    # True when the caller resolves a WRITE target (output/save path). Write
    # targets tolerate a missing file: on remote sessions the pull miss
    # resolves to the platform creation path instead of falling through to
    # the lexical translator (or 404 for satellite-host paths).
    writing: bool = False


@router.post("/v1/hooks/resolve-path")
async def resolve_path(req: ResolvePathRequest, authorization: str | None = Header(None)):
    """Translate a Docker MCP path arg to a host-absolute path.

    Docker MCPs (file-tools, camoufox) call this to resolve paths that
    agents send from inside their bwrap sandbox AND
    absolute satellite-host paths the LLM may pass on remote-paired
    sessions.

    Returns ``{host_path, agents_relative}`` so Docker MCPs that mount
    ``agents/`` as ``/agents/`` resolve correctly:

      * Sandbox-virtual paths (``/users/...``, ``/workspace/...``,
        ``/knowledge/...``, ``/config/...``):
          - Local session → translated to ``AGENTS_DIR/{agent}/...``.
          - Remote session → lazy-pulled from satellite into a
            per-session platform cache at ``AGENTS_DIR/.remote-host-cache/``.
            The hook returns the cache path; subsequent writes flush
            back via ``/v1/hooks/file-written``.
      * Satellite-host absolute paths (remote only):
          - Policy-gated via ``path_policy_v2`` (home-only / full-FS
            per ``remote_machines.allow_full_fs``).
          - Lazy-pulled into ``AGENTS_DIR/.remote-host-cache/`` with a
            metadata sidecar so write-back targets the original
            absolute path on the satellite.
    """
    await verify_session_match_async(authorization, req.session_id, accept_callback=True)

    ctx = get_session_security(req.session_id)
    if not ctx:
        raise HTTPException(status_code=404, detail="Session not found")

    raw = req.path
    agent_dir = config.AGENTS_DIR / ctx.agent

    # The path's whole judging crosses as one question (``auth/check_paths``):
    # the first look for a model-echoed display path of this agent (a read
    # alone), else the resolution, then the role check. A display path the
    # look finds is judged where it lands, by the role matrix on the final
    # host path, never by the re-anchoring role check of a resolution.
    judged = await check_pool.read(req.session_id, check_call.Call(
        question=check_call.PATH, context=ctx,
        items=(check_paths.item(raw, writing=req.writing, first_look=check_paths.AGENT_LOOK),),
    ))
    result = judged.results[0]
    if result.get("direct") and not req.writing:
        return _answer(await _judged_or_403(req.session_id, ctx, result["direct"], writing=False), ctx)
    if not result["role_allowed"]:
        raise HTTPException(status_code=403, detail=result.get("role_reason") or "access denied")
    resolution = check_paths.resolution_of(result)

    from core.remote import remote_file_flow
    from services import path_policy_v2 as _v2
    is_remote = remote_file_flow.is_remote_session(req.session_id)
    policy_ctx = _v2.context_from_security(ctx)

    # Diagnostic: pinpoint why a satellite-host path (e.g. a Desktop
    # file) does/doesn't take the lazy-pull branch. Shows is_remote + policy
    # verdict + path_ref kind + home_dir/full_fs so a repro is decisive.
    logger.info(
        "resolve-path: path=%r (%d characters) is_remote=%s allowed=%s ref_kind=%s "
        "home_dir=%r full_fs=%s err=%r",
        raw[:200], len(raw), is_remote, resolution.allowed,
        getattr(resolution.path_ref, "kind", None),
        getattr(policy_ctx, "home_dir", ""),
        getattr(policy_ctx, "allow_full_fs", None),
        resolution.error,
    )

    # Satellite-host paths (remote only) → policy-gate + lazy-pull into
    # the dedicated host-cache so the Docker MCP can read.
    if (
        is_remote
        and resolution.allowed
        and resolution.path_ref is not None
        and resolution.path_ref.kind == "satellite_host"
    ):
        cached = await remote_file_flow.pull_through_host_path(
            req.session_id, resolution.access_path,
        )
        if cached is None:
            if req.writing:
                # A write target that doesn't exist yet: there is no cache
                # file to hand back, and creating NEW files at arbitrary
                # satellite-host paths isn't supported for Docker MCPs —
                # only in-place edits of existing files push back.
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "cannot create a new file outside the synced agent "
                        f"tree on the satellite: {resolution.access_path} — "
                        "write into the workspace instead"
                    ),
                )
            raise HTTPException(
                status_code=404,
                detail=f"file not reachable on satellite: {resolution.access_path}",
            )
        # The cache lives under AGENTS_DIR/.remote-host-cache/ so the
        # Docker MCP's /agents mount resolves it. Returning the
        # agents-relative form lets file-tools' existing
        # `MOUNT_AGENTS_DIR + agents_rel` logic work unchanged — no
        # MCP-side code change needed for satellite-host paths.
        return _answer(await _judged_or_403(req.session_id, ctx, cached, writing=req.writing), ctx)

    # ANY policy denial → 403 with the resolver's reason. This must precede both
    # the remote pull-through and the local _sandbox_to_host translate below: a
    # rejected sandbox-virtual path (OAuth creds, .claude/.codex config, .ssh)
    # carries path_ref=None so enforce_agent_tree_rbac can't catch it — without
    # this it would fall through and hand the caller the protected file. Mirrors
    # resolve-tool-arg-paths, which never resolves a denied item.
    if not resolution.allowed:
        raise HTTPException(status_code=403, detail=resolution.error or "access denied")

    # Remote-session branch: file lives on the satellite. Lazy-pull into
    # the per-session platform cache and return the cache path so the
    # Docker MCP reads it locally. Cache lives under AGENTS_DIR/.remote-host-cache/
    # so the existing /agents mount inside the Docker MCP resolves it
    # without extra mounts.
    if is_remote:
        # Prefer the resolver's agent-tree slug. A satellite-host-absolute path
        # that sits inside the synced tree folds back to agent_tree with
        # path_ref.value = the slug (e.g. users/<u>/workspace/foo.docx); using
        # the raw path here would hand pull_through the whole
        # "C:/Users/.../foo.docx" string as the agent-relative key and miss the
        # file (the in-tree-absolute "file not found" bug). For a sandbox-virtual
        # raw, path_ref.value == raw.lstrip("/") — identical behavior.
        if (
            resolution.allowed
            and resolution.path_ref is not None
            and resolution.path_ref.kind == "agent_tree"
        ):
            rel = resolution.path_ref.value
        else:
            rel = raw.lstrip("/")
        held: list[str] = []
        clash: list[tuple[str, bool | str]] = []
        cached = await remote_file_flow.pull_through(req.session_id, rel, held=held, clash=clash)
        if clash and req.writing:
            # The machine changed the file too: a write here would edit a copy
            # that change has not met, and its push could not go there.
            raise HTTPException(status_code=409, detail=remote_file_flow.clash_reason(raw, clash[0][1]))
        if held and req.writing:
            # A write here would edit the platform copy and the push after it
            # would overwrite the machine's, for a path the session's own
            # writes never bring back.
            raise HTTPException(
                status_code=403,
                detail=f"{raw} cannot be written from this session: its role may not "
                       "write that folder",
            )
        if cached is not None and cached.is_file():
            return _answer(await _judged_or_403(req.session_id, ctx, cached, writing=req.writing), ctx)
        if held:
            # The machine's copy is never read for a path the session may
            # not write back, and the platform has none: the lexical
            # translator below would only name the same missing file.
            raise HTTPException(status_code=404, detail=remote_file_flow.held_reason(raw))
        # WRITE target that doesn't exist on the satellite yet (new output
        # file): resolve to the platform creation path — the Docker MCP
        # writes there and /v1/hooks/file-written pushes it back. Without
        # this, a fresh output_path fell through to the lexical translator
        # below, which mangles satellite-absolute forms. The pull above ran
        # first on purpose: an EXISTING file must be re-materialized so a
        # read-modify-write tool edits the satellite's current bytes.
        if (
            req.writing
            and resolution.allowed
            and resolution.path_ref is not None
            and resolution.path_ref.kind == "agent_tree"
        ):
            from core.remote.file_sync import is_canonical_rel_path
            if is_canonical_rel_path(rel):
                return _answer(await _judged_or_403(req.session_id, ctx, agent_dir / rel, writing=True), ctx)

    # Translate sandbox-internal paths to host paths (local sessions) and
    # judge the TRANSLATION where it lands: _sandbox_to_host is purely
    # lexical (an expansion of /.claude only becomes protected after
    # translation), and it sends a role below the workspace tier to its own
    # folder, which the policy verdict above never saw. A path whose text
    # leaves the agents tree (/screenshots) keeps its lexical answer: the
    # Docker MCP confines it itself.
    host_path = _sandbox_to_host(raw, ctx, agent_dir)
    if not _names_agents_tree(host_path):
        return _answer(host_path, ctx)
    answer, why = await _judge_in_thread(req.session_id, ctx, host_path, writing=req.writing)
    if answer is None:
        raise HTTPException(status_code=403, detail=why)
    return _answer(str(answer), ctx)


def _asked_name(raw: str) -> str:
    """The last part of a path as the session asked for it (a Windows path
    from a paired computer included): the name a download or a preview
    shows, never the name of the place a link led to. A last part of dots
    names no file: "" (the callers then show the file's own name)."""
    name = raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
    return name if name.strip(".") else ""


def machine_origin(session_id: str, resolution: "PathResolution | None") -> tuple[str, str | None]:
    """``(origin_path, machine_id)`` a ``media_tokens`` row records for a
    file ``_classify_and_pull`` answered: the file's place on the paired
    computer when it is the computer's own (its copy sits in the session's
    host cache, which the session's close removes, so ``serve_media``
    fetches it again from there), and the machine the session runs on.
    ``("", None)`` for a session on the platform."""
    from core.remote import remote_file_flow
    ref = resolution.path_ref if resolution is not None else None
    origin = ref.value if ref is not None and ref.kind == "satellite_host" else ""
    info = remote_file_flow._get_remote_session_info(session_id)
    return origin, getattr(info, "machine_id", None)


def _names_agents_tree(host_path: str) -> bool:
    """Whether the TEXT of ``host_path`` lies in the agents tree."""
    agents = str(config.AGENTS_DIR).rstrip("/")
    return host_path == agents or host_path.startswith(agents + "/")


_OUTSIDE = "Access denied: that path is outside this agent's files."
_WRITES_NO_FILES = "This session writes no files"


def _writes_no_files(session_id: str, ctx: SecurityContext) -> bool:
    """Whether the session writes no files at all (a check's judge): the
    files routes' own grant reads the session's read-only mark, and the
    hooks ask that grant."""
    from api.agents.files import _SessionGrant
    return _SessionGrant.of(session_id, ctx).read_only


def _judge(session_id: str, ctx: SecurityContext, host: str | os.PathLike[str], *,
           writing: bool) -> tuple[Path | None, str]:
    """``(answer, "")`` when this session may use the place ``host`` names,
    else ``(None, why)``. The place is the kernel's answer (every link
    followed, ``..`` folded after them), judged there: in the session's own
    agent by the role matrix (``check_host_path_access`` takes the resolved
    path), in the session's own host cache as allowed, anywhere else
    refused. The answer is that place beneath ``AGENTS_DIR`` as configured,
    with no link left in it: the caller opens it through ``safe_fs`` and
    never resolves it again, so a link put in after this judgement is
    refused at the open instead of followed (``safe_fs.canonical_rel``'s
    rule). A session that writes no files (``_writes_no_files``) is refused
    every write, and every session a write beneath a ``.git`` part
    (``path_roles.git_part``): a Docker tool that writes for a session
    passes here. Blocking (a realpath)."""
    from services import path_roles
    if writing and _writes_no_files(session_id, ctx):
        return None, _WRITES_NO_FILES
    try:
        real = os.path.realpath(host)
        rel = safe_fs.rel_under(real, config.AGENTS_DIR)
    except (OSError, ValueError):
        return None, _OUTSIDE
    if writing and path_roles.git_part(rel):
        return None, path_roles.GIT_PART_REFUSED
    if rel == ctx.agent or rel.startswith(ctx.agent + "/"):
        acc = check_host_path_access(Path(real), ctx, writing=writing)
        if not acc.allowed:
            return None, acc.reason or "access denied"
    elif not in_own_host_cache(session_id, rel):
        return None, _OUTSIDE
    return config.AGENTS_DIR / rel, ""


#: Why ``heard_file`` names no file: the session may not read the place, the
#: place lies under an engine's own folder, or it holds no regular file.
PLACE_UNREAD, PLACE_ENGINE, PLACE_NO_FILE = "unread", "engine", "no file"


def heard_file(session_id: str, ctx: SecurityContext, path: str) -> tuple[Path | None, str]:
    """The regular file a tool may hand the session's model as sound:
    ``(file, "")``, else ``(None, why)``. ``path`` is the agents-relative
    name resolve-path answered, with or without its leading slash. Judged as
    resolve-path judges a read (``_judge``: the kernel's place, links
    followed and ``..`` folded, the role matrix in the session's own agent,
    the session's own host cache as it stands), so it reaches what the
    session may read, which is wider than the workspace a person's
    recording comes from. Never under an engine's own folder
    (``path_roles.in_session_state_dir``: a scope root's ``.claude`` or
    ``.codex`` and everything below, any letter case), where conversations
    and sign-ins lie: the program's guard for a person's recording refuses
    the same (``codex_session._sound_items``). A regular file only, read
    without following a link. Blocking (a realpath, a stat).

    It judges where the name leads now and hands back no path. So the
    asking tool reads the very name it asks about, the one resolve-path
    answered, beneath the agents folder, follows no link at any part of it,
    reads nothing when that open fails (``safe_fs``'s rule), and opens
    nothing after the answer. Video Tools reads it before it asks, so a file
    put at that name between its read and its ask is judged while the
    earlier one is heard."""
    from services import path_roles
    answer, _why = _judge(session_id, ctx, config.AGENTS_DIR / path.lstrip("/"), writing=False)
    if answer is None:
        return None, PLACE_UNREAD
    rel = safe_fs.rel_under(answer, config.AGENTS_DIR)
    if rel.startswith(ctx.agent + "/") and path_roles.in_session_state_dir(rel[len(ctx.agent) + 1:]):
        return None, PLACE_ENGINE
    try:
        regular = stat.S_ISREG(os.lstat(answer).st_mode)
    except OSError:
        regular = False
    return (answer, "") if regular else (None, PLACE_NO_FILE)


def in_own_host_cache(session_id: str, rel: str) -> bool:
    """Whether ``rel`` (beneath ``AGENTS_DIR``) lies in this session's own
    lazy-pull host cache, read as TEXT: the cache folder's own realpath is
    never consulted, so a link at it cannot make another tree its cache.
    ``rel`` comes from a realpath, so it never holds a dot segment."""
    from services.media.media_pipeline import HOST_CACHE_SEGMENT
    if not session_id or "/" in session_id:
        return False
    root = f"{HOST_CACHE_SEGMENT}/{session_id}"
    return rel == root or rel.startswith(root + "/")


async def _judge_in_thread(session_id: str, ctx: SecurityContext, host: str | os.PathLike[str], *,
                           writing: bool) -> tuple[Path | None, str]:
    """``_judge`` off the server's loop, as every coroutine asks it: its
    cost follows the path's length, which a hook's request holds at
    ``check_call.PATH_FIELD_MAX_CHARS``."""
    return await asyncio.to_thread(_judge, session_id, ctx, host, writing=writing)


async def _judged_or_403(session_id: str, ctx: SecurityContext, host: str | os.PathLike[str], *,
                         writing: bool) -> str:
    """``_judge``'s answer as text, or the 403 that carries its reason."""
    answer, why = await _judge_in_thread(session_id, ctx, host, writing=writing)
    if answer is None:
        raise HTTPException(status_code=403, detail=why)
    return str(answer)


def _answer(host_path: str, ctx) -> dict:
    """The hook's answer: the host path, its agents-relative form and the
    agent whose folder it sits in (the session's own, or the host-cache
    pseudo-agent for a satellite-host pull), which the consumer confines
    its writes to. Judged on the host path the hook itself joined, never
    on the caller's string."""
    from core.remote import remote_file_flow
    agent = (
        ".remote-host-cache" if remote_file_flow.is_host_cache_path(host_path)
        else ctx.agent
    )
    return {
        "host_path": host_path,
        "agents_relative": _to_agents_relative(host_path),
        "agent": agent,
    }


# (removed: _looks_sandbox_virtual — the resolve-path policy-reject branch now
# 403s on ANY denied resolution, so its sandbox-virtual carve-out is obsolete.)


def _session_scope_root(ctx: SecurityContext, agent_dir: Path) -> Path:
    """The session's own workspace on the host — the default save dir and
    the anchor for relative paths: an external caller's tree, else the MOUNT
    user's workspace, else the shared one."""
    from core.session.external_identity import caller_home_of
    caller_home = caller_home_of(ctx)
    if caller_home:
        return Path(caller_home) / layout.WORKSPACE
    return layout.workspace_dir(agent_dir, ctx.mount_username)


_SLASH_RUN_RE = re.compile(r"/{2,}")


def _sandbox_to_host(sandbox_path: str, ctx: SecurityContext, agent_dir: Path) -> str:
    """Map a sandbox-internal path to a host-absolute path.

    Every per-user expansion keys on ``ctx.mount_username`` — the MOUNT
    identity ("" for agent-scope mounts, including Shared-only human chats,
    whose ``ctx.username`` stays set for attribution). Keying on the raw
    username misdirected Shared-only sessions' paths into per-user dirs
    that their mode doesn't even mount.

    A run of slashes is collapsed first: the ``Path`` joins below slice the
    root off (``p[11:]``), and ``pathlib`` restarts a join at an absolute
    component — ``/workspace//etc/passwd`` mapped to ``/etc/passwd`` while
    the policy verdict before it had judged the collapsed form."""
    p = _SLASH_RUN_RE.sub("/", sandbox_path)

    # External caller with a private tree (SecurityContext.external_home):
    # /caller, /.claude, /.codex and /context ARE that tree, and a viewer's
    # /workspace redirects there too (the same asymmetry as the user viewer
    # below). RBAC re-gates every result (check_host_path_access), so an
    # editor/manager caller's /workspace still lands in the shared one.
    # A wrap-up's /caller is the tree of the person it writes up; the rest of
    # its paths are the agent's (read only, by the policy).
    from core.session.external_identity import caller_home_of, external_home_of
    caller_home = caller_home_of(ctx)
    if caller_home and (p == "/caller" or p.startswith("/caller/")):
        rest = p[len("/caller"):].lstrip("/")
        return str(Path(caller_home) / rest) if rest else caller_home
    ext_home = external_home_of(ctx)
    if ext_home:
        home = Path(ext_home)
        if p.startswith("/.claude/") or p == "/.claude":
            return str(home / ".claude" / p[9:])
        if p.startswith("/.codex/") or p == "/.codex":
            return str(home / ".codex" / p[8:])
        if p.startswith("/context/") or p == "/context":
            return str(home / layout.CONTEXT / p[9:])
        if layout.under(p, layout.V_WORKSPACE):
            # An outside person is below the workspace tier: /workspace
            # names their own folder (the asymmetry of the user viewer below).
            return str(home / layout.WORKSPACE / p[11:])

    # /.claude/ → session's .claude/ dir
    if p.startswith("/.claude/") or p == "/.claude":
        if ctx.mount_username:
            return str(layout.user_dir(agent_dir, ctx.mount_username) / ".claude" / p[9:])
        return str(agent_dir / layout.WORKSPACE / ".claude" / p[9:])

    # Viewer redirect: below the workspace tier, Docker MCPs that say
    # `/workspace/foo` mean THEIR personal workspace (matches their
    # `OTO_WORKSPACE_DIR = /users/{u}/workspace` for stdio MCPs). The
    # viewer's bwrap mount ALSO exposes the shared `/workspace` RO (expanded
    # viewer reads), so stdio Read sees shared content, but Docker MCPs see
    # per-user — this is the intentional asymmetry: writes via Docker MCPs
    # land in the user's own dir, not the shared workspace.
    if not roles.can_write_workspace(ctx.role) and ctx.mount_username:
        if layout.under(p, layout.V_WORKSPACE):
            return str(layout.workspace_dir(agent_dir, ctx.mount_username) / p[11:])
        if p.startswith("/context/") or p == "/context":
            return str(layout.context_dir(agent_dir, ctx.mount_username) / p[9:])

    # Editor / Manager / Admin: /workspace/ → shared workspace.
    # /config/ is owner-only — editor's bwrap doesn't mount it
    # and path_policy denies their reads. If a Docker MCP somehow sends
    # /config for an editor session, the host path resolves but the file
    # is owner-curated; documented residual (Docker MCPs bypass bwrap +
    # path_policy hook — same gap as `satellite has no bwrap`).
    if layout.under(p, layout.V_CONFIG):
        return str(agent_dir / layout.CONFIG / p[8:])
    if layout.under(p, layout.V_WORKSPACE):
        return str(agent_dir / layout.WORKSPACE / p[11:])

    # /users/{username}/ → users/{username}/ (a bare ``/users`` takes the
    # fallback below, as it always did)
    if p.startswith(layout.V_USERS + "/"):
        return str(agent_dir / p[1:])  # strip leading /

    # /context/ for viewer (already handled above, but safety)
    if p.startswith("/context/") or p == "/context":
        if ctx.mount_username:
            return str(layout.context_dir(agent_dir, ctx.mount_username) / p[9:])

    # NOTE: the legacy "/includes/<sub-agent>/" cross-agent translation was
    # removed. No component produced it, and it let a session map ANY agent's
    # tree (cross-agent / cross-user file + OAuth-token read). If cross-agent
    # include is reintroduced, it MUST validate <sub-agent> against the session
    # agent's delegation targets and re-impose the per-user RBAC.

    # /screenshots/ → passthrough (MCP mount)
    if p.startswith("/screenshots"):
        return p

    # Fallback: treat as relative to agent dir
    return str(agent_dir / p.lstrip("/"))


def _to_agents_relative(host_path: str) -> str:
    """Convert host-absolute path to agents-dir-relative (for Docker MCP /agents/ mount).

    Robust against trailing-slash variants of ``AGENTS_DIR``
    (previously a trailing slash would silently strip the leading
    ``/`` from the relative form).
    """
    agents_dir = str(config.AGENTS_DIR).rstrip("/")
    if host_path == agents_dir:
        return ""
    if host_path.startswith(agents_dir + "/"):
        return host_path[len(agents_dir):]  # keeps leading "/"
    return host_path


# ---------------------------------------------------------------------------
# Batched path resolution — used by the satellite stdio
# interceptor (one batched call per stdio MCP tools/call request).
# ---------------------------------------------------------------------------


class ResolveToolArgItem(BaseModel):
    value: PathText
    write: bool = False
    json_path: PathText = ""
    realpath_verify: bool = False
    # The declaration's own folder for a relative value ("" = the session's).
    relative_anchor: PathText = ""


class ResolveToolArgPathsRequest(BaseModel):
    session_id: str
    tool: str = ""  # echoed back for diagnostics; never used for resolution
    items: list[ResolveToolArgItem] = Field(max_length=check_call.BATCH_MAX_ITEMS)


@router.post("/v1/hooks/resolve-tool-arg-paths")
async def resolve_tool_arg_paths(
    req: ResolveToolArgPathsRequest,
    authorization: str | None = Header(None),
):
    """Batched policy + path resolution for stdio MCP tool-call args.

    The satellite's stdio interceptor calls this once per
    ``tools/call`` JSON-RPC message regardless of how many path args
    are declared. Input order is preserved in the response so the
    interceptor can re-stitch values back into the JSON tree.

    Always returns 200 with structured per-item ``allowed``/``error``
    fields — the interceptor synthesizes a JSON-RPC tool-error to the
    LLM when any item is rejected. A request past the batch's count or a
    value past a path's length is refused whole with a 422.
    """
    await verify_session_match_async(authorization, req.session_id)

    ctx = get_session_security(req.session_id)
    if not ctx:
        raise HTTPException(status_code=404, detail="Session not found")

    # Each item's resolution and, for an admitted one, its role check cross
    # as one question: path_policy_v2 admits any in-tree path incl.
    # /users/OTHER, and the role check re-imposes the cross-user and role
    # rules per item (honouring its write flag).
    judged = await check_pool.read(req.session_id, check_call.Call(
        question=check_call.PATHS, context=ctx,
        items=tuple(
            check_paths.item(item.value, writing=item.write, json_path=item.json_path,
                             realpath_verify=item.realpath_verify, relative_anchor=item.relative_anchor)
            for item in req.items
        ),
    ))

    out: list[dict] = []
    for result in judged.results:
        r = check_paths.resolution_of(result)
        allowed, error = r.allowed, r.error
        if allowed and not result["role_allowed"]:
            allowed, error = False, (result.get("role_reason") or "access denied")
        path_ref = (
            {"kind": r.path_ref.kind, "value": r.path_ref.value}
            if r.path_ref is not None else None
        )
        out.append({
            "access_path":      r.access_path,
            "allowed":          allowed,
            "error":            error,
            "path_ref":         path_ref,
            "is_remote_pull":   r.is_remote_pull,
            "is_remote_push":   r.is_remote_push,
            "sandbox_relative": r.sandbox_relative,
        })
    return {"items": out, "tool": req.tool}


def _resolve_hook_path(session_id: str, raw_path: str) -> Path:
    """Resolve a path from an MCP hook callback to a host-absolute path.

    Accepts three input forms (see top-of-file path-form contract):
      1. **Real host-absolute path** (legacy stdio / direct callers): returned
         unchanged if the file exists.
      2. **Agents-relative** (canonical for Docker MCPs post-v2):
         ``personal-assistant/users/<u>/workspace/foo.docx`` →
         ``${AGENTS_DIR}/personal-assistant/users/<u>/workspace/foo.docx``.
      3. **Sandbox-virtual** (canonical for stdio MCPs with ``OTO_*`` env):
         ``/users/<u>/workspace/foo.docx`` → translated via the session's
         ``SecurityContext`` (same rules as ``/v1/hooks/resolve-path``).

    For non-sandboxed sessions form 1 typically wins. For sandboxed local
    sessions, forms 2 and 3 both reach the right file — agents-relative is
    cheaper (no security-context lookup) and is what file-tools posts.

    **Remote sessions**: use ``_classify_and_pull`` from async FastAPI
    handlers — this sync function cannot await the WS file pull, so it only
    handles local translation.
    """
    host = Path(raw_path)
    if host.is_file():
        return host  # form 1

    # Form 2: agents-relative (no leading "/"). Cheap O(1) check before
    # falling through to the sandbox-virtual translator.
    if raw_path and not raw_path.startswith("/"):
        candidate = config.AGENTS_DIR / raw_path
        if candidate.is_file():
            return candidate

    # Form 3: sandbox-virtual — translate via session SecurityContext
    ctx = get_session_security(session_id)
    if ctx:
        agent_dir = config.AGENTS_DIR / ctx.agent
        resolved = Path(_sandbox_to_host(raw_path, ctx, agent_dir))
        if resolved.is_file():
            return resolved

    return host  # return original — caller will raise 404


def _local_place(session_id: str, ctx: SecurityContext, raw_path: str, writing: bool) -> Path | None:
    """The answer of ``_classify_and_pull`` for a session on the platform's
    own machine: the hook path's host form (``_resolve_hook_path``), judged
    where it lands, a regular file. The local form-2 resolver skips the
    security context, so the landing judge is what stops a session reading
    another user's file through the display, preview, media and temp-image
    hooks. A text no system opens (a name past its length, a NUL) names no
    file. Blocking (stats and a realpath)."""
    try:
        host = _resolve_hook_path(session_id, raw_path)
    except (OSError, ValueError):
        return None
    answer, _why = _judge(session_id, ctx, host, writing=writing)
    return answer if answer is not None and answer.is_file() else None


async def _classify_and_pull(
    session_id: str, raw_path: str, *, writing: bool = False,
) -> tuple["Path | None", "PathResolution | None"]:
    """Resolve an LLM-supplied path to an existing proxy-local file.

    Remote sessions: classify via ``path_policy_v2`` — the same gate the
    Docker-MCP ``resolve-path`` hook uses — and route by ``path_ref.kind``:
      * ``agent_tree`` → ``pull_through`` (synced workspace; resolves by the
        platform path regardless of the satellite's OS username).
      * ``satellite_host`` → ``pull_through_host_path`` (lazy pull of a
        Desktop/Downloads file into the proxy cache).
    The resolver folds a satellite-absolute path that sits inside the synced
    tree back to ``agent_tree`` — both the per-user layout
    (``{sat_agents_dir}/{slug}/users/<u>/workspace/foo.png``) and the
    shared-only layout (``{sat_agents_dir}/{slug}/workspace/foo.png``, no
    ``users/<u>`` segment) — and applies the credential/`.ssh`/`.env`
    denylist + home-vs-full-FS policy.

    Local sessions: delegate to the sync ``_resolve_hook_path`` (bwrap + the
    stdio interceptor already gate local paths).

    Returns ``(host_path | None, resolution | None)``. ``host_path`` exists on
    the proxy; ``None`` means unresolved. On a policy denial the returned
    ``resolution`` carries ``.error`` for the caller to surface verbatim.
    """
    from core.remote import remote_file_flow
    ctx = get_session_security(session_id)
    if ctx is None:
        return None, None

    # Every answer below is judged where it lands and handed back as that
    # place (``_judge``): the consumers open it strictly and never resolve
    # it again. Truly outside AGENTS_DIR is refused there: on the local
    # branch the interceptor's resolve-tool-arg-paths gate is NOT wired (it's
    # remote-only), so a form-1 host path that ``_resolve_hook_path``
    # accepted verbatim (``Path(raw).is_file()``) would otherwise be served
    # straight from the proxy host. The session's OWN lazy-pull host cache
    # (a Desktop/Downloads file the resolve-path hook already policy-gated
    # and pulled) is allowed; another session's cache stays denied.
    if not remote_file_flow.is_remote_session(session_id):
        return await asyncio.to_thread(_local_place, session_id, ctx, raw_path, writing), None

    # Docker MCPs (file-tools) post an ALREADY-RESOLVED agents-relative path —
    # the exact form the resolve-path hook handed back: "<agent>/users/.../f.docx"
    # for a synced workspace file, or ".remote-host-cache/<hash>/f.docx" for a
    # lazy-pulled satellite-host file (e.g. a Desktop doc). Both already exist
    # on the proxy under AGENTS_DIR and were RBAC-gated at resolve-path time.
    # The first look finds them there and the landing judge takes them as
    # they are: re-classifying as an LLM path would mis-anchor the
    # (slash-less) relative path to /workspace and try to pull a proxy-only
    # cache path FROM the satellite → None → 400 on document-preview.
    # Anything else is resolved, then given the role check: path_policy_v2
    # admits any in-tree path incl. /users/OTHER, and the role check
    # re-imposes the cross-user and role rules (satellite-host paths are
    # already home/full-FS-gated).
    judged = await check_pool.read(session_id, check_call.Call(
        question=check_call.PATH, context=ctx,
        items=(check_paths.item(raw_path, writing=writing, first_look=check_paths.AGENTS_LOOK),),
    ))
    result = judged.results[0]
    if result.get("direct"):
        answer, _why = await _judge_in_thread(session_id, ctx, result["direct"], writing=writing)
        return answer, None
    resolution = check_paths.resolution_of(result)
    if not resolution.allowed or resolution.path_ref is None:
        return None, resolution
    if not result["role_allowed"]:
        import dataclasses
        return None, dataclasses.replace(
            resolution, allowed=False, error=result.get("role_reason") or "access denied",
        )

    ref = resolution.path_ref
    held: list[str] = []
    clash: list[tuple[str, bool | str]] = []
    if ref.kind == "satellite_host":
        pulled = await remote_file_flow.pull_through_host_path(session_id, ref.value)
    else:  # agent_tree
        pulled = await remote_file_flow.pull_through(session_id, ref.value, held=held, clash=clash)
    if clash and writing:
        import dataclasses
        return None, dataclasses.replace(
            resolution, allowed=False, error=remote_file_flow.clash_reason(raw_path, clash[0][1]),
        )
    if pulled is not None and pulled.is_file():
        # Judged once more where the pull's answer lands, after the path
        # lock's wait: the role check above read the path before it.
        answer, why = await _judge_in_thread(session_id, ctx, pulled, writing=writing)
        if answer is None:
            import dataclasses
            return None, dataclasses.replace(resolution, allowed=False, error=why)
        return answer, resolution
    if held:
        import dataclasses
        return None, dataclasses.replace(
            resolution, allowed=False, error=remote_file_flow.held_reason(raw_path),
        )
    return None, resolution

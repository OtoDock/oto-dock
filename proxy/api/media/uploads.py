"""File Upload REST API.

Provides a multipart upload endpoint for files of any type, plus the chunked
sibling endpoints (init → PUT chunks → complete) that let browsers move files
of any size through CDN/gateway request-body caps. Files are saved to the
agent's per-user workspace directory.

Every landing write goes through ``safe_fs`` rooted at the agents tree (a
planted link at the landing name is never written through: the final name
is reserved by a no-replace rename), and every disk commit (the writes, the
fsync, the rename or the cross-device copy) runs on the file-commit executor
(``core/file_commit``), never on the event loop. Staging is per user and
capped (open uploads, staged bytes), every write is refused below a
free-disk floor, and stale staging is reaped off the request path.
"""

import asyncio
import contextlib
import errno
import json
import logging
import os
import re
import secrets
import threading
import time
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File as FileParam,
    Form,
    HTTPException,
    Request,
    UploadFile,
)
from pydantic import BaseModel

import config
from auth import rate_limiter
from auth.providers import (
    UserContext,
    get_current_user,
    require_agent_access,
    require_auth,
    require_user,
)
from core import agent_folder, file_commit, layout
from services.infra import safe_fs
from services.infra.path_confinement import join_under
from services.media.upload_staging import _occupancy, _open_metas, _user_staging_dirname
from storage import database as task_store
from storage.agents import agent_store
from storage.files.disk_floor import leaves_floor as _free_disk_ok
from storage.pg import run_db

logger = logging.getLogger("otodock.uploads")
# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])

# The per-file cap is the UNIVERSAL config.MAX_UPLOAD_SIZE_BYTES
# (OTODOCK_MAX_FILE_MB, default 2 GB), and a one-request upload also stops at
# config.UPLOAD_ONE_REQUEST_MAX_BYTES: both read live in the endpoints so
# tests and per-install overrides apply without an import-order dance.

# Audio/video extensions (still used for labels/routing decisions elsewhere).
# Kept in sync with the frontend AUDIO_EXTENSIONS/VIDEO_EXTENSIONS in
# dashboard/src/lib/fileTypes.ts.
MEDIA_EXTENSIONS = {
    # audio
    ".mp3", ".m4a", ".aac", ".wav", ".ogg", ".oga", ".opus", ".flac",
    # video
    ".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi",
}

# There is deliberately NO extension allowlist: agents work in full dev
# environments, so any file a user has is a legitimate upload (.psd, .gcode,
# .dwg, source trees, extensionless Makefiles…). Safe because uploads are
# inert data here — the platform never executes them, agents can already
# write arbitrary bytes into the same workspace themselves, and every serving
# route forces non-inert types (html/svg/xml/…) to ``Content-Disposition:
# attachment`` + ``nosniff`` so nothing uploaded can render as a same-origin
# document (see ``api/agents/file_io.py`` / ``api/media/media.py`` — any NEW
# raw-serving route must keep that inline-allowlist rule).

FILE_TYPE_LABELS = {
    ".pdf": "PDF document",
    ".docx": "Word document",
    ".xlsx": "Excel spreadsheet",
    ".pptx": "PowerPoint presentation",
    ".csv": "CSV data",
    ".json": "JSON data",
    ".txt": "Text file",
    ".md": "Markdown document",
    ".xml": "XML document",
    ".yaml": "YAML configuration",
    ".yml": "YAML configuration",
    ".html": "HTML document",
    ".zip": "ZIP archive",
    ".mp3": "MP3 audio",
    ".m4a": "M4A audio",
    ".aac": "AAC audio",
    ".wav": "WAV audio",
    ".ogg": "OGG audio",
    ".oga": "OGG audio",
    ".opus": "Opus audio",
    ".flac": "FLAC audio",
    ".mp4": "MP4 video",
    ".m4v": "MP4 video",
    ".mov": "QuickTime video",
    ".webm": "WebM video",
    ".mkv": "Matroska video",
    ".avi": "AVI video",
    ".jpg": "JPEG image",
    ".jpeg": "JPEG image",
    ".png": "PNG image",
    ".gif": "GIF image",
    ".webp": "WebP image",
    ".bmp": "BMP image",
    ".tiff": "TIFF image",
    ".tif": "TIFF image",
    ".svg": "SVG image",
}

_TEMP_STEM_BYTES = 120
# Request-body pieces are gathered into batches of about this size before a
# write; write(2) blocks under dirty-page throttling on a slow disk, so no
# write runs on the loop.
_WRITE_BATCH_BYTES = 1024 * 1024
# Free-name candidates tried for one landing name (``name``, ``name_1``, …).
_MAX_NAME_TRIES = 100
# Landing names are measured in encoded bytes (NAME_MAX is 255 bytes, and a
# multibyte name cut by characters still overflows it): the stem and the
# folder name leave room for a ``_99`` suffix, the extension is a short tail.
_NAME_MAX_BYTES = 200
_EXT_MAX_BYTES = 16
_COMPONENT_MAX_BYTES = 255
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
# A lone UTF-16 surrogate (a name from a Windows machine can carry one): no
# UTF-8 file system holds it.
_SURROGATES = re.compile(r"[\ud800-\udfff]")
_NAME_TOO_LONG = "A file or folder name is too long for the file system: shorten it"


def one_request_too_large() -> str:
    """What a one-request upload over its bound reads, from this route and
    from the middleware alike (``middleware._BodyCap``): how a file that
    size travels (in pieces), else the file limit when that is the bound."""
    mb = 1024 * 1024
    if config.UPLOAD_ONE_REQUEST_MAX_BYTES < config.MAX_UPLOAD_SIZE_BYTES:
        return (f"One request carries at most {config.UPLOAD_ONE_REQUEST_MAX_BYTES // mb} MB. "
                "Send this file in pieces: POST /v1/upload/chunked/init, then each piece.")
    return f"This file is too large. The limit is {config.MAX_UPLOAD_SIZE_BYTES // mb} MB."


def _one_request_refusal() -> HTTPException:
    return HTTPException(status_code=413, detail=one_request_too_large())


def _cut_utf8(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` UTF-8 bytes on a character boundary."""
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore")


def _name_too_long(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and exc.errno == errno.ENAMETOOLONG


def _sanitize_filename(name: str) -> str:
    """Sanitize a filename for safe filesystem storage."""
    # Strip path separators
    name = name.replace("/", "_").replace("\\", "_")
    # Replace unsafe chars (keep alphanumeric, dot, hyphen, underscore, space)
    name = re.sub(r"[^\w.\- ]", "_", name)
    # Collapse multiple underscores/spaces
    name = re.sub(r"[_ ]{2,}", "_", name).strip("_ ")
    # Limit length by bytes (preserve a short extension; a longer one is
    # part of the stem)
    stem, ext = Path(name).stem, Path(name).suffix
    if len(ext.encode("utf-8")) > _EXT_MAX_BYTES:
        stem, ext = name, ""
    stem = _cut_utf8(stem, _NAME_MAX_BYTES)
    return f"{stem}{ext}" if stem else f"file{ext}"


def _folder_name(name: str) -> str:
    """The name a reserved folder takes: separators become ``_``, control
    characters go, leading dots and spaces are stripped (a hidden folder
    never syncs to a machine) and so are trailing spaces, cut to 200 bytes.
    Every other character stays (``My Folder (2)`` is kept as typed). 400
    when nothing is left."""
    name = _CONTROL_CHARS.sub("", name.replace("/", "_").replace("\\", "_"))
    name = _SURROGATES.sub("", name)
    # Leading dots go, so no dot name (``.``, ``..``) can be left.
    name = _cut_utf8(re.sub(r"^[\s.]+", "", name).rstrip(), _NAME_MAX_BYTES).rstrip()
    if not name:
        raise HTTPException(status_code=400, detail="The folder needs a name")
    return name


def _check_target_dir(target_dir: str) -> None:
    """400 for a target dir no file system takes: a control character, or a
    component over NAME_MAX bytes (it would fail deep in the landing write)."""
    if _CONTROL_CHARS.search(target_dir) or _SURROGATES.search(target_dir):
        raise HTTPException(status_code=400, detail="The folder path has a character no file system takes")
    if any(len(part.encode("utf-8")) > _COMPONENT_MAX_BYTES for part in target_dir.split("/")):
        raise HTTPException(status_code=400, detail=_NAME_TOO_LONG)


def _resolve_upload_destination(
    user: UserContext, agent: str, target_dir: str, safe_name: str, chat_id: str = "",
) -> tuple[Path, Path]:
    """Authorize + resolve the landing directory for an upload.

    The FULL chain the single-shot route has always run — agent existence,
    agent-scoped vs per-user landing, the workspace-tier gate for agent-scoped
    targets, the role check — shared by the single-shot route, the folder
    reservation and the chunked init/complete endpoints so they can never
    drift. Chunked callers run it TWICE by design: at init (fail before any
    bytes move) and at complete (the caller's role may have changed since
    init). It reads the DB, so callers run it on ``run_db``; the landing dir
    itself is created by the file-commit thread through ``safe_fs``.

    Every branch names its landing folder as written and the files API's own
    owner, ``safe_agent_path``, authorizes the folder where it RESOLVES: the
    file lands in that folder under a name created there exclusively, never
    where a name inside it resolves. The new name is judged as text by the
    same API's rules a name carries (credentials, engine state, the
    platform's own folders, library mirrors). The answer is the authorized
    folder; the landing write opens it beneath
    ``AGENTS_DIR`` with no link followed, so a link put in after this check
    refuses the write instead of moving it.

    Returns ``(upload_dir, agent_root)``.
    """
    if target_dir:
        _check_target_dir(target_dir)
    if not agent_store.agent_exists(agent):
        raise HTTPException(status_code=400, detail=f"Unknown agent: {agent}")

    # Shared-only agents (incl. service agents like the phone caller) mount the
    # agent scope even for human chats, and so does a chat the agent works in
    # as itself (``chat_id``): uploads go in the shared agent workspace, not a
    # per-user dir. See core/session/visibility.py.
    from core.session.visibility import lands_in_agents_folder
    is_agent_scoped = lands_in_agents_folder(agent, chat_id)

    # Resolve username (only required for user-scoped uploads — agent-scoped
    # writes go under `<agent_dir>/workspace/`).
    username = task_store.get_username_by_sub(user.sub) or ""
    if not is_agent_scoped and not username:
        raise HTTPException(status_code=400, detail="User has no username configured")

    agent_dir = config.get_agent_dir(agent)
    if target_dir:
        landing = str(Path(target_dir))
    elif is_agent_scoped:
        # Agent-scoped chat upload — a shared-workspace write, so the
        # workspace tier (contributor and up). Path policy
        # (`auth/path_policy._check_write_path`) confirms `/workspace/` is
        # writable for agent-scoped sessions, but the API caller is a real
        # user — gate on their per-agent role to keep viewers from posting
        # into the shared workspace via Shared-only chats.
        if not user.can_write_workspace(agent):
            raise HTTPException(
                status_code=403,
                detail="Contributor role or above is required to upload "
                       "to the shared workspace",
            )
        landing = f"{layout.WORKSPACE}/uploads/files"
    else:
        # Default chat-upload destination — dedicated subfolder under the
        # user's workspace to keep the root tidy. Workspace-page uploads
        # pass an explicit `target_dir` and bypass this default. Mirrors
        # the workspace-tidiness pattern used by image-gen-mcp
        # (`generated-assets/`) and the WS chat-photo path
        # (`uploads/photos/`).
        landing = f"{layout.user_rel(username)}/{layout.WORKSPACE}/uploads/files"

    from api.agents.files import (
        _check_engine_state,
        _check_git_part,
        _check_library_mirror_write,
        _check_oauth_protected,
        safe_agent_path,
    )
    from core.remote.file_sync import is_platform_only_tree
    upload_dir, _uname = safe_agent_path(agent_dir, agent, landing, user, writing=True)
    agent_root = agent_folder.agent_root(agent)
    folder_rel = upload_dir.relative_to(agent_root).as_posix()
    # The new name, as text: the rules a name carries on its own (it is
    # created there, never resolved).
    name_rel = safe_name if folder_rel == "." else f"{folder_rel}/{safe_name}"
    _check_oauth_protected(name_rel)
    _check_engine_state(name_rel)
    _check_git_part(name_rel)
    if is_platform_only_tree(name_rel):
        raise HTTPException(status_code=403, detail="Access denied: path outside allowed scope")
    _check_library_mirror_write(name_rel, agent)
    return upload_dir, agent_root


# ---------------------------------------------------------------------------
# The landing write, shared by both routes: safe_fs under AGENTS_DIR, on the
# file-commit executor
# ---------------------------------------------------------------------------


def _landing_rel(upload_dir: Path, agent: str) -> str:
    """The landing dir as a rel beneath ``AGENTS_DIR``: the agent's own name,
    then the folder below its real folder (the files API's ``_agent_rel``),
    never the first part of where the folder resolves, so an agent folder
    swapped for a link is refused at the open. A ``SafeFsError`` is the
    caller's 403."""
    from api.agents.files import _agent_rel
    try:
        return _agent_rel(agent, upload_dir, config.get_agent_dir(agent))
    except ValueError:
        raise safe_fs.EscapeRefused(errno.EXDEV, "the landing folder is outside the agent's folder",
                                    str(upload_dir)) from None


def _rel_to_agent_path(landed_rel: str) -> str:
    """``<agent>/users/...`` → ``users/...`` (the path the API answers)."""
    return landed_rel.split("/", 1)[1] if "/" in landed_rel else ""


def _insufficient_storage() -> HTTPException:
    return HTTPException(
        status_code=507,
        detail="Not enough free disk space on the platform for this upload",
    )


def _write_batch(f, data: bytes) -> None:
    f.write(data)


def _flush_fsync_close(f) -> None:
    try:
        f.flush()
        os.fsync(f.fileno())
    finally:
        f.close()


def _free_name_candidates(name: str):
    stem, ext = Path(name).stem, Path(name).suffix
    yield name
    for i in range(1, _MAX_NAME_TRIES):
        yield f"{stem}_{i}{ext}"


def _rename_to_free_name(src_root, src_rel: str, landing_rel: str, name: str) -> str:
    """Land ``src_rel`` under its free name in the landing dir by renaming
    onto each candidate with NOREPLACE: an existing name (a file, a planted
    link) moves on to the next, so the name is reserved, never probed.
    Returns the landed rel beneath ``AGENTS_DIR``. An ``OSError(EXDEV)``
    (another filesystem) propagates untouched for the caller's copy path."""
    for candidate in _free_name_candidates(name):
        dst_rel = f"{landing_rel}/{candidate}" if landing_rel else candidate
        try:
            safe_fs.rename_beneath(
                src_root, src_rel, dst_rel, dst_root=config.AGENTS_DIR, replace=False,
            )
            return dst_rel
        except FileExistsError:
            continue
    raise HTTPException(status_code=409, detail="Too many files with this name")


def _temp_stem(name: str) -> str:
    """The landing name cut to fit a temp name under NAME_MAX, by encoded
    bytes: a multibyte name cut by characters can still overflow the limit."""
    return os.fsencode(name)[:_TEMP_STEM_BYTES].decode("utf-8", "ignore")


def _path_refused(agent: str) -> HTTPException:
    """The answer to a landing the safe file helpers refused: the agent's
    folder that is a link says so, anything else is outside the folder."""
    from core import agent_folder
    if agent_folder.is_link(agent):
        return HTTPException(status_code=409, detail=agent_folder.LINKED_FOLDER)
    return HTTPException(status_code=403, detail="Path outside agent directory")


def _open_landing_temp(landing_rel: str, name: str, incoming: int):
    """Create the landing dir and a fresh ``.partial`` temp inside it
    (exclusive, never through a link); refuse below the free-disk floor.
    Returns ``(file, temp rel)``. Runs on the file-commit executor."""
    safe_fs.mkdirs_beneath(config.AGENTS_DIR, landing_rel)
    if not _free_disk_ok(config.AGENTS_DIR, incoming):
        raise _insufficient_storage()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    for _ in range(8):
        # `.partial`: the sync manifest skips it and retention reaps an orphan.
        tmp_rel = f"{landing_rel}/.{_temp_stem(name)}.{secrets.token_hex(6)}.partial"
        try:
            fd = safe_fs.open_beneath(config.AGENTS_DIR, tmp_rel, flags, 0o644)
        except FileExistsError:
            continue
        return os.fdopen(fd, "wb"), tmp_rel
    raise OSError(errno.EEXIST, "no free temp name in the landing dir")


def _discard_landing_temp(f, tmp_rel: str) -> None:
    with contextlib.suppress(Exception):
        f.close()
    with contextlib.suppress(OSError):
        safe_fs.unlink_beneath(config.AGENTS_DIR, tmp_rel, missing_ok=True)


def _commit_single_shot(f, tmp_rel: str, landing_rel: str, name: str) -> str:
    """Flush, fsync, close, then reserve the final name. Executor-side."""
    _flush_fsync_close(f)
    return _rename_to_free_name(config.AGENTS_DIR, tmp_rel, landing_rel, name)


@router.post("/v1/upload")
async def upload_file(
    request: Request,
    file: UploadFile = FileParam(...),
    agent: str = Form(...),
    target_dir: str = Form(""),
    chat_id: str = Form(""),
    user: UserContext | None = Depends(get_current_user),
):
    """Upload a binary file to an agent directory.

    Args:
        file: The file to upload (multipart).
        agent: Agent name.
        target_dir: Optional relative path within agent dir (e.g. "config/context").
                    If empty, defaults to users/{username}/workspace/.
                    Validated via role-based _check_file_role.
        chat_id: The chat a chat attachment is for: it lands where that chat's
                 session reads it.
    """
    user = require_auth(user)
    require_agent_access(user, agent)

    original_name = file.filename or "unnamed"
    ext = Path(original_name).suffix.lower()

    # The file limit (OTODOCK_MAX_FILE_MB), and what one request carries
    # whole: a bigger file travels in pieces.
    size_cap = min(config.MAX_UPLOAD_SIZE_BYTES, config.UPLOAD_ONE_REQUEST_MAX_BYTES)

    # Sanitize filename
    safe_name = _sanitize_filename(original_name)
    if not safe_name:
        safe_name = f"file{ext}"

    upload_dir, agent_dir = await run_db(
        _resolve_upload_destination, user, agent, target_dir, safe_name, chat_id,
    )

    # Quick size check via Content-Length header
    content_length = request.headers.get("content-length")
    if content_length and int(content_length) > size_cap + 1024:  # small margin for form fields
        raise _one_request_refusal()
    declared = int(content_length) if content_length and content_length.isdigit() else 0

    try:
        landing_rel = _landing_rel(upload_dir, agent)
    except safe_fs.SafeFsError as exc:
        raise _path_refused(agent) from exc

    # Stream into a `.partial` temp beside the landing name, then reserve the
    # name with a no-replace rename: a big upload has a long failure window,
    # a torn final file must never be visible, and the temp is sync-invisible
    # by its suffix. Every disk step runs on the file-commit executor. A
    # confinement refusal after the destination resolved (a component
    # swapped for a link meanwhile) is the same 403 the chunked routes give.
    try:
        f, tmp_rel = await file_commit.run(_open_landing_temp, landing_rel, safe_name, declared)
    except safe_fs.SafeFsError as exc:
        raise _path_refused(agent) from exc
    except OSError as e:
        if _name_too_long(e):
            raise HTTPException(status_code=400, detail=_NAME_TOO_LONG) from e
        logger.exception("Upload failed: %s", e)
        raise HTTPException(status_code=500, detail="Upload failed") from e
    total_bytes = 0
    landed_rel: str | None = None
    try:
        batch = bytearray()
        while True:
            chunk = await file.read(65536)
            if not chunk:
                break
            total_bytes += len(chunk)
            if total_bytes > size_cap:
                raise _one_request_refusal()
            batch += chunk
            if len(batch) >= _WRITE_BATCH_BYTES:
                await file_commit.run(_write_batch, f, bytes(batch))
                batch = bytearray()
        if batch:
            await file_commit.run(_write_batch, f, bytes(batch))
        landed_rel = await file_commit.run(
            _commit_single_shot, f, tmp_rel, landing_rel, safe_name,
        )
    except HTTPException:
        raise
    except safe_fs.SafeFsError as exc:
        raise _path_refused(agent) from exc
    except Exception as e:
        if _name_too_long(e):
            raise HTTPException(status_code=400, detail=_NAME_TOO_LONG) from e
        logger.exception("Upload failed: %s", e)
        raise HTTPException(status_code=500, detail="Upload failed") from e
    finally:
        if landed_rel is None:
            # Any exit without a landed file (a cap, a disk error, a client
            # that went away) leaves no temp behind.
            _discard_landing_temp(f, tmp_rel)

    target = config.AGENTS_DIR / landed_rel
    rel_path = _rel_to_agent_path(landed_rel)
    logger.info("File uploaded: %s (%s bytes) by user=%s...", rel_path, total_bytes, user.sub[:16])

    # If any active session for this agent runs on a remote satellite, push
    # the upload over so the agent CLI can see it — in the BACKGROUND, so
    # the response (and the dashboard's workspace listing, which reads the
    # platform dir) doesn't stall for the length of a WAN transfer. A prompt
    # referencing the file waits for the push: the remote turn dispatch
    # barriers on in-flight pushes (``core/remote/upload_inflight``), and at a
    # bound the turn goes on and the agent and the chat are told.
    # Best-effort like the old synchronous push — on failure the periodic
    # fingerprint sweep / next session-start sync reconciles.
    #
    # transfer_id is minted HERE so the response and the phase-2 progress
    # events (transfer registry, Feature E) share one id — the uploading tab
    # links its local phase-1 item to the server-side machine rows by it.
    import uuid as _uuid
    transfer_id = str(_uuid.uuid4())
    pushed = _schedule_upload_push(
        agent, rel_path, target,
        transfer_id=transfer_id, origin_user_sub=user.sub,
    )
    await _announce_landed(agent, rel_path)

    return {
        "path": rel_path,
        "filename": target.name,
        "size": total_bytes,
        "transfer_id": transfer_id,
        # False → no connected machine will receive this upload; the client
        # completes its progress item at upload end instead of waiting for
        # phase-2 events that will never come.
        "remote_push": pushed,
    }


async def _announce_landed(agent_slug: str, rel_path: str) -> None:
    """The open workspace views refresh on a landed upload (a file or a
    reserved folder): the uploader's own, so a folder attached in chat shows
    in the tree without a Refresh, and a teammate's on a shared agent. The
    uploader is never excluded; best effort, queued, never raises."""
    from services.notifications import notification_manager
    await notification_manager.broadcast_file_updated(agent_slug, rel_path, source="disk")


def _schedule_upload_push(
    agent_slug: str, rel_path: str, host_path: Path, *,
    transfer_id: str | None = None, origin_user_sub: str = "",
) -> bool:
    """Background ``_push_upload_to_active_remote_sessions`` for a fresh
    upload, registered with the turn-start barrier
    (``core/remote/upload_inflight``). Never raises, never blocks. Returns
    True iff a push was actually scheduled (fan-out candidates exist).

    The cheap in-memory candidate gate runs HERE (synchronously), so an
    upload no connected machine may receive schedules nothing at all.
    """
    try:
        from services.remote import workspace_fanout
        if not workspace_fanout.has_fanout_candidates(
            agent_slug, rel_path, include_idle=True,
        ):
            return False
        from core.remote import upload_inflight

        async def _push() -> None:
            try:
                await _push_upload_to_active_remote_sessions(
                    agent_slug, rel_path, host_path,
                    transfer_id=transfer_id, origin_user_sub=origin_user_sub,
                )
            except Exception:
                logger.exception(
                    "Failed to push upload to remote sessions: %s", rel_path,
                )

        upload_inflight.track(agent_slug, _push())
        return True
    except Exception:
        logger.exception("Failed to schedule upload push: %s", rel_path)
        return False


async def _push_upload_to_active_remote_sessions(
    agent_slug: str, rel_path: str, host_path: "Path", *,
    transfer_id: str | None = None, origin_user_sub: str = "",
) -> None:
    """Push a freshly-uploaded file to active remote sessions of this agent, via
    the isolation-aware fan-out.

    Routes through ``services/remote/workspace_fanout`` so per-user / per-role isolation
    applies: an upload under ``users/{alice}/`` only reaches machines whose active
    session may actually see it — not every machine running the agent (fixes the
    historical "push to every machine" leak). No-op when no allowed remote
    session is active.

    Callers split by how they wait:
      * ``/v1/upload`` runs this in the BACKGROUND via ``_schedule_upload_push``
        (the remote turn dispatch barriers on it — ``core/remote/upload_inflight``);
      * the ws/dashboard "Take Photo / Upload Photo" path and the hook-side
        artifact writes (``api/hooks/hooks.py``) await it, which hands the file to
        each machine's lane. They run inside a message send / agent turn, where
        the file must be on the machine before the very next step reads it: the
        turn's barrier and the tunnel's wait for the asking machine see to that.
    """
    from services.remote import workspace_fanout
    if not workspace_fanout.has_fanout_candidates(agent_slug, rel_path, include_idle=True):
        return
    # Pass the PATH — push_file streams from disk, so a 1GB upload fanning out
    # to N machines never holds the file in memory.
    await workspace_fanout.fan_out_write(
        agent_slug, rel_path, host_path, include_idle=True,
        transfer_kind="upload", transfer_id=transfer_id,
        origin_user_sub=origin_user_sub,
    )


# ---------------------------------------------------------------------------
# Chunked uploads (edge-cap-proof): init → PUT chunks → complete
#
# Browsers slice files bigger than one chunk into N sequential raw-body PUTs,
# so a CDN/gateway request-body cap (Cloudflare ~100MB, nginx
# client_max_body_size) never sees the whole file, and a network blip retries
# one chunk instead of restarting a 300MB upload. Staging lives in
# config.UPLOAD_STAGING_DIR, a proxy-private SIBLING of the agents dir,
# one subdirectory per user (a hash of the sub). On bare metal that is the
# same filesystem as the agents tree (the finalize is a rename); in Docker
# the agents dir is a NAMED VOLUME and the staging dir sits in the container
# overlay, so the finalize copies once into the landing dir and renames from
# there. Either way staging sits outside every agent tree, so in-flight
# staging is invisible to sync manifests, agent shells, and the `*.partial`
# retention reaper that patrols AGENTS_DIR. State is disk-first (a meta json
# beside the staging file): status/resume survive a proxy restart with no
# in-memory registry to invalidate.
#
# Bounds: a user holds at most UPLOAD_MAX_OPEN open uploads and
# UPLOAD_STAGING_USER_MB of actually staged bytes (429), the platform at most
# UPLOAD_MAX_OPEN_TOTAL open uploads (503), and no chunk lands below the
# free-disk floor (507). Stale staging is reaped at boot and every ten
# minutes, never on a request.
# ---------------------------------------------------------------------------

# Staging pairs idle beyond this are swept. Meta mtime bumps on every
# received chunk, so only genuinely abandoned uploads age out.
_STAGING_TTL_S = 24 * 3600
# A pair of the caller's own with no chunk in this long gives up its slot when
# the caller is at a per-user cap (the shipped client releases staging on an
# abort or a failure it sees, but a closed tab or a reload leaves the pair,
# which would otherwise hold the slot for the TTL).
_IDLE_EVICT_S = 600
_SWEEP_EVERY_S = 600

# Serializes the staging write + meta update per upload id, and the whole
# complete. The shipped client PUTs strictly sequentially; the lock is
# insurance against a misbehaving caller racing two PUTs into a
# read-modify-write meta loss, and it makes a duplicate complete find the
# staging gone instead of copying twice.
_chunk_locks: dict[str, asyncio.Lock] = {}
# The admission at init (count, check, create) is one critical section in
# the file-commit thread: two inits of one user cannot both pass a cap.
_admission_lock = threading.Lock()


class ChunkedInitRequest(BaseModel):
    agent: str
    filename: str
    size: int
    target_dir: str = ""
    chat_id: str = ""


# token_urlsafe(16) → 22 chars of [A-Za-z0-9_-]; anything else in the path
# param is hostile (upload_id feeds filesystem paths — this regex is the
# traversal guard, not just tidiness; the joins restate it in barrier shape).
_UPLOAD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _staging_paths(upload_id: str, sub: str) -> tuple[Path, Path]:
    if not _UPLOAD_ID_RE.match(upload_id):
        raise HTTPException(status_code=404, detail="Unknown upload id")
    d = join_under(config.UPLOAD_STAGING_DIR, _user_staging_dirname(sub))
    return join_under(d, f"{upload_id}.partial"), join_under(d, f"{upload_id}.json")


def _staging_root() -> Path:
    """The safe_fs root the staging tree hangs from: staging is a subtree of
    the platform data dir, never a root of its own."""
    return config.UPLOAD_STAGING_DIR.parent


def _read_chunk_meta(upload_id: str, sub: str) -> tuple[dict, Path, Path, int | None]:
    """``(meta, staging, meta path, staged size)`` of an in-flight chunked
    upload; the staged size is None when the staging file is gone. 404 for
    an unknown id (or a swept meta). Runs on the file-commit executor."""
    staging, meta_path = _staging_paths(upload_id, sub)
    try:
        meta = json.loads(meta_path.read_text())
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="Unknown upload id") from exc
    try:
        staged: int | None = staging.stat().st_size
    except FileNotFoundError:
        staged = None
    return meta, staging, meta_path, staged


async def _load_chunk_meta(
    upload_id: str, user: UserContext,
) -> tuple[dict, Path, Path, int | None]:
    """``_read_chunk_meta`` off the loop, then owner- and access-checked.

    403 when the caller isn't the user who ran init. Re-runs the agent-access
    check: access may have been revoked mid-upload.
    """
    meta, staging, meta_path, staged = await file_commit.run(
        _read_chunk_meta, upload_id, user.sub,
    )
    if meta.get("sub") != user.sub:
        raise HTTPException(status_code=403, detail="Not your upload")
    require_agent_access(user, meta.get("agent", ""))
    return meta, staging, meta_path, staged


def _save_chunk_meta_atomic(meta_path: Path, meta: dict) -> None:
    # Temp + os.replace: a crash mid-write must never corrupt the resume state.
    tmp = meta_path.with_name(meta_path.name + ".tmp")
    tmp.write_text(json.dumps(meta))
    os.replace(tmp, meta_path)


def _remove_pair(staging: Path, meta_path: Path) -> None:
    """Remove an upload's staging file, then its meta. Executor-side."""
    staging.unlink(missing_ok=True)
    meta_path.unlink(missing_ok=True)


def _evict_idle(
    opened: list[tuple[Path, dict, float]], evicted: list[str],
) -> list[tuple[Path, dict, float]]:
    """Remove the oldest of the caller's pairs that received no chunk in the
    idle window and append its id to ``evicted``; returns the list without
    it (unchanged when none is idle). Called under the admission lock."""
    cutoff = time.time() - _IDLE_EVICT_S
    idle = sorted((m for m in opened if m[2] < cutoff), key=lambda m: m[2])
    if not idle:
        return opened
    meta_path, _meta, _mtime = idle[0]
    _remove_pair(meta_path.with_suffix(".partial"), meta_path)
    evicted.append(meta_path.stem)
    return [m for m in opened if m[0] != meta_path]


def _count_open_total(root: Path) -> int:
    n = 0
    try:
        for d in root.iterdir():
            if not d.is_dir():
                continue
            try:
                n += sum(1 for p in d.iterdir() if p.suffix == ".json")
            except OSError:
                continue
    except OSError:
        return 0
    return n


def _admit_and_stage(sub: str, upload_id: str, meta: dict, evicted: list[str]) -> None:
    """Open one chunked upload for ``sub`` (file-commit thread, under the
    admission lock): the staging root and the user dir exist, the free-disk
    floor holds, the per-user caps hold (an idle pair of the caller's is
    evicted first), the global cap holds, and the pair is created. The id
    of an evicted pair is appended to ``evicted`` before any refusal, so the
    caller releases its lock whether the admission passes or not."""
    incoming = int(meta["size"])
    with _admission_lock:
        root = config.UPLOAD_STAGING_DIR
        user_dir = root / _user_staging_dirname(sub)
        user_dir.mkdir(parents=True, exist_ok=True)
        if not _free_disk_ok(root, incoming):
            raise _insufficient_storage()

        opened = _open_metas(user_dir)
        max_open = config.UPLOAD_MAX_OPEN
        if max_open > 0 and len(opened) >= max_open:
            opened = _evict_idle(opened, evicted)
            if len(opened) >= max_open:
                raise HTTPException(
                    status_code=429,
                    detail=f"You already have {max_open} uploads open. Finish or cancel one first. "
                           "An admin sets the limit with OTODOCK_UPLOAD_MAX_OPEN.",
                    headers={"Retry-After": "60"},
                )
        max_mb = config.UPLOAD_STAGING_USER_MB
        if max_mb > 0:
            cap = max_mb * 1024 * 1024
            if sum(_occupancy(m) for _p, m, _t in opened) + incoming > cap:
                opened = _evict_idle(opened, evicted)
                if sum(_occupancy(m) for _p, m, _t in opened) + incoming > cap:
                    raise _staging_full(max_mb)
        max_total = config.UPLOAD_MAX_OPEN_TOTAL
        if max_total > 0 and _count_open_total(root) >= max_total:
            raise HTTPException(
                status_code=503,
                detail="The platform is handling too many uploads at once: try again shortly",
                headers={"Retry-After": "30"},
            )

        staging, meta_path = _staging_paths(upload_id, sub)
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        os.close(fd)
        _save_chunk_meta_atomic(meta_path, meta)


def sweep_stale_staging() -> list[str]:
    """Reap abandoned staging (a thread, never a request): a pair idle past
    the TTL, a pair that received no chunk within ``UPLOAD_FIRST_CHUNK_S``,
    an orphan ``.partial``/``.tmp`` past the TTL; the flat root (pre-upgrade
    leftovers) and every user dir. Returns the swept upload ids so the
    caller can release their locks."""
    swept: list[str] = []
    root = config.UPLOAD_STAGING_DIR
    if not root.is_dir():
        return swept
    now = time.time()
    ttl_cutoff = now - _STAGING_TTL_S
    first_chunk_cutoff = now - config.UPLOAD_FIRST_CHUNK_S

    def _reap_dir(d: Path) -> None:
        try:
            entries = [p for p in d.iterdir() if not p.is_dir()]
        except OSError:
            return
        metas = {p.stem for p in entries if p.suffix == ".json"}
        for p in entries:
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if p.suffix == ".json":
                stale = mtime < ttl_cutoff
                if not stale and mtime < first_chunk_cutoff:
                    try:
                        stale = not json.loads(p.read_text()).get("received")
                    except (OSError, ValueError):
                        stale = True
                if stale:
                    # Under the admission lock: a chunk commit never saves
                    # a meta between the two removals.
                    with _admission_lock:
                        _remove_pair(p.with_suffix(".partial"), p)
                    swept.append(p.stem)
            elif p.suffix in (".partial", ".tmp") and mtime < ttl_cutoff:
                if Path(p.stem).stem not in metas and p.stem not in metas:
                    p.unlink(missing_ok=True)

    try:
        _reap_dir(root)
        for d in root.iterdir():
            if d.is_dir():
                _reap_dir(d)
    except Exception:
        logger.exception("stale chunked-upload staging sweep failed")
    return swept


def release_swept_locks(upload_ids: list[str]) -> None:
    """Drop the chunk locks of swept or evicted uploads; a held lock stays
    for its holder, whose PUT answers 410 and drops it."""
    for uid in upload_ids:
        lock = _chunk_locks.get(uid)
        if lock is not None and not lock.locked():
            _chunk_locks.pop(uid, None)


async def staging_sweep_loop() -> None:
    """Reap stale staging at boot and then every ten minutes (started from
    the lifespan; the sweep itself runs on the file-commit executor)."""
    try:
        swept = await file_commit.run(sweep_stale_staging)
        release_swept_locks(swept)
        logger.info("upload staging sweep: %d stale upload(s) reaped at boot", len(swept))
    except Exception:
        logger.exception("upload staging sweep failed at boot")
    while True:
        await asyncio.sleep(_SWEEP_EVERY_S)
        try:
            swept = await file_commit.run(sweep_stale_staging)
            release_swept_locks(swept)
            if swept:
                logger.info("upload staging sweep: %d stale upload(s) reaped", len(swept))
        except Exception:
            logger.exception("upload staging sweep failed")


class UploadFolderRequest(BaseModel):
    agent: str
    name: str
    # The folder it goes in, agent-relative; empty is the chat's landing dir.
    target_dir: str = ""
    chat_id: str = ""


def _reserve_folder(landing_rel: str, name: str) -> str:
    """Create ``name`` (else ``name_1``, ``name_2``…) beneath the landing dir,
    each candidate by an exclusive mkdir, so a taken name is never merged
    into. Returns the folder's rel beneath ``AGENTS_DIR``. Executor-side."""
    safe_fs.mkdirs_beneath(config.AGENTS_DIR, landing_rel)
    for i in range(_MAX_NAME_TRIES):
        rel = f"{landing_rel}/{name if i == 0 else f'{name}_{i}'}"
        try:
            safe_fs.mkdirs_beneath(config.AGENTS_DIR, rel, exist_ok=False)
            return rel
        except FileExistsError:
            continue
    raise HTTPException(status_code=409, detail="Too many folders with this name")


@router.post("/v1/upload/folder")
async def reserve_upload_folder(
    body: UploadFolderRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """A fresh folder for a folder upload, named after it: in the chat's own
    landing dir (``uploads/files``) for a folder attached in chat, in
    ``target_dir`` for one dropped or picked in the workspace (the same
    role check as a file written there). The caller then uploads the
    folder's files into it through ``/v1/upload`` with an explicit
    ``target_dir``, which role-checks every file. Returns the folder's
    agent-relative path."""
    user = require_auth(user)
    require_agent_access(user, body.agent)
    name = _folder_name(body.name)
    upload_dir, _agent_root = await run_db(
        _resolve_upload_destination, user, body.agent, body.target_dir, name, body.chat_id,
    )
    try:
        landing_rel = _landing_rel(upload_dir, body.agent)
        rel = await file_commit.run(_reserve_folder, landing_rel, name)
    except safe_fs.SafeFsError as exc:
        raise _path_refused(body.agent) from exc
    except OSError as e:
        if _name_too_long(e):
            raise HTTPException(status_code=400, detail=_NAME_TOO_LONG) from e
        logger.exception("Folder reservation failed: %s", e)
        raise HTTPException(status_code=500, detail="The folder could not be created") from e
    created = rel.rsplit("/", 1)[-1]
    if body.target_dir and created != name:
        # The role check judged ``name``; the folder made may be ``name_N``
        # (``users/alice`` taken → ``users/alice_1``): judge that one too,
        # and take back an empty folder the caller may not write.
        try:
            await run_db(_check_reserved, user, body.agent, body.target_dir, created)
        except HTTPException:
            await file_commit.run(safe_fs.rmtree_beneath, config.AGENTS_DIR, rel, missing_ok=True)
            raise
    await _announce_landed(body.agent, _rel_to_agent_path(rel))
    return {"path": _rel_to_agent_path(rel), "name": created}


def _check_reserved(user: UserContext, agent: str, target_dir: str, created: str) -> None:
    """The role check of a file written in the folder a reservation made
    (``HTTPException`` 403 when refused). Store reads: run it on ``run_db``."""
    from api.agents.agents import safe_agent_path
    safe_agent_path(config.get_agent_dir(agent), agent, f"{target_dir}/{created}/x", user, writing=True)


@router.post("/v1/upload/chunked/init")
async def chunked_upload_init(
    body: ChunkedInitRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Open a chunked upload: validate cap + destination, admit, create staging.

    The server DICTATES the chunk size (clients slice strictly by the
    returned value — a negotiated size would invite silent offset
    corruption). The destination is validated NOW so an unauthorized or
    over-cap upload fails in one tiny round-trip, but the landing dir is not
    created yet — an aborted upload must not leave an empty dir behind.
    """
    user = require_auth(user)
    require_agent_access(user, body.agent)

    size_cap = config.MAX_UPLOAD_SIZE_BYTES
    cap_mb = size_cap // (1024 * 1024)
    if body.size <= 0:
        raise HTTPException(status_code=400, detail="Invalid file size")
    if body.size > size_cap:
        raise HTTPException(status_code=413, detail=f"This file is too large. The limit is {cap_mb} MB.")

    safe_name = _sanitize_filename(body.filename or "unnamed")
    if not safe_name:
        safe_name = "file"
    await run_db(
        _resolve_upload_destination, user, body.agent, body.target_dir, safe_name, body.chat_id,
    )

    allowed, retry_after = rate_limiter.hit("upload_init", user.sub)
    if not allowed:
        raise HTTPException(
            status_code=429, detail="Too many uploads started: try again later",
            headers={"Retry-After": str(max(1, retry_after))},
        )

    upload_id = secrets.token_urlsafe(16)
    chunk_size = config.UPLOAD_CHUNK_BYTES
    meta = {
        "sub": user.sub,
        "agent": body.agent,
        "target_dir": body.target_dir,
        "chat_id": body.chat_id,
        "filename": safe_name,
        "size": body.size,
        "chunk_size": chunk_size,
        "received": [],
    }
    evicted: list[str] = []
    try:
        await file_commit.run(_admit_and_stage, user.sub, upload_id, meta, evicted)
    finally:
        release_swept_locks(evicted)
    return {"upload_id": upload_id, "chunk_size": chunk_size}


@router.get("/v1/upload/chunked/{upload_id}")
async def chunked_upload_status(
    upload_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Received-chunk indexes — what makes a blip a resume, not a restart."""
    user = require_auth(user)
    meta, _staging, _meta_path, _staged = await _load_chunk_meta(upload_id, user)
    return {
        "received": sorted(meta.get("received", [])),
        "chunk_size": meta["chunk_size"],
        "size": meta["size"],
    }


def _staging_full(max_mb: int) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail=f"This file and your unfinished uploads would pass your limit of {max_mb} MB. Finish or cancel one first. "
               "An admin sets the limit with OTODOCK_UPLOAD_STAGING_USER_MB.",
        headers={"Retry-After": "60"},
    )


def _open_chunk_target(staging: Path, offset: int, incoming: int, grows: bool):
    """Open the staging file at the chunk's offset; refuse below the floor,
    and a new piece that takes the person's staged uploads over their bound
    (``UPLOAD_STAGING_USER_MB``): the open asks it of the declared size with
    what the uploads hold then, so each piece asks it again. Executor-side."""
    if not _free_disk_ok(config.UPLOAD_STAGING_DIR, incoming):
        raise _insufficient_storage()
    max_mb = config.UPLOAD_STAGING_USER_MB
    if grows and max_mb > 0:
        with _admission_lock:
            held = sum(_occupancy(m) for _p, m, _t in _open_metas(staging.parent))
        if held + incoming > max_mb * 1024 * 1024:
            raise _staging_full(max_mb)
    fd = os.open(staging, os.O_RDWR | os.O_NOFOLLOW)
    f = os.fdopen(fd, "r+b")
    f.seek(offset)
    return f


def _commit_chunk(f, staging: Path, meta_path: Path, meta: dict) -> None:
    """Flush, fsync, close, then record the chunk. Executor-side. A 2xx is a
    durability promise the client's resume logic relies on.

    The meta is saved under the admission lock, and only while the staging
    file exists: an eviction or a sweep removes the pair under the same
    lock, so a chunk that lands after it never re-creates the meta of a
    removed upload (``FileNotFoundError``, the caller's 410)."""
    _flush_fsync_close(f)
    with _admission_lock:
        if not staging.exists():
            raise FileNotFoundError(errno.ENOENT, "upload staging removed", str(staging))
        _save_chunk_meta_atomic(meta_path, meta)


async def _gone(upload_id: str, meta_path: Path) -> HTTPException:
    # Meta survived but staging was swept (TTL) or evicted: unrecoverable.
    await file_commit.run(meta_path.unlink, missing_ok=True)
    _chunk_locks.pop(upload_id, None)
    return HTTPException(
        status_code=410, detail="Upload staging expired: restart the upload",
    )


@router.put("/v1/upload/chunked/{upload_id}/{index}")
async def chunked_upload_chunk(
    upload_id: str,
    index: int,
    request: Request,
    user: UserContext | None = Depends(get_current_user),
):
    """Receive one raw-body chunk at its offset. Idempotent per index.

    The body is read via ``request.stream()`` with an in-loop cumulative cap:
    the global body-size middleware is Content-Length-only, so a
    Transfer-Encoding: chunked request would slip past it unmetered. Every
    index must arrive at EXACTLY its expected size — offsets are
    ``index * chunk_size`` and a short/long chunk would corrupt the assembly
    silently. Per-chunk fsync is deliberately stronger than the single-shot
    route's one-fsync-per-file: a 2xx here is a durability promise the
    client's resume logic relies on.
    """
    user = require_auth(user)
    meta, staging, meta_path, staged = await _load_chunk_meta(upload_id, user)
    if staged is None:
        raise await _gone(upload_id, meta_path)

    size = int(meta["size"])
    chunk_size = int(meta["chunk_size"])
    n_chunks = (size + chunk_size - 1) // chunk_size
    if index < 0 or index >= n_chunks:
        raise HTTPException(status_code=400, detail="Chunk index out of range")
    expected = min(chunk_size, size - index * chunk_size)

    # The lock is minted after the checks above; an upload whose first PUT
    # fails, or that is gone by the time the lock is held, gives it back
    # below. The meta is read again under the lock: a sibling chunk's commit
    # between the check and this write would otherwise be dropped from
    # ``received`` by this writer's stale copy.
    had_chunks = bool(meta.get("received"))
    lock = _chunk_locks.setdefault(upload_id, asyncio.Lock())
    async with lock:
        received = 0
        f = None
        try:
            meta, staging, meta_path, _staged = await _load_chunk_meta(upload_id, user)
            f = await file_commit.run(_open_chunk_target, staging, index * chunk_size, expected,
                                      index not in meta["received"])
            batch = bytearray()
            async for part in request.stream():
                if not part:
                    continue
                received += len(part)
                if received > expected:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Part {index} of the upload is larger than {expected} bytes. Send the file again.",
                    )
                batch += part
                if len(batch) >= _WRITE_BATCH_BYTES:
                    await file_commit.run(_write_batch, f, bytes(batch))
                    batch = bytearray()
            if batch:
                await file_commit.run(_write_batch, f, bytes(batch))
            if received != expected:
                raise HTTPException(
                    status_code=400,
                    detail=f"Part {index} of the upload has {received} bytes, not {expected}. Send the file again.",
                )
            if index not in meta["received"]:
                meta["received"] = sorted([*meta["received"], index])
            await file_commit.run(_commit_chunk, f, staging, meta_path, meta)
            f = None
        except HTTPException as exc:
            if not had_chunks or exc.status_code == 404:
                _chunk_locks.pop(upload_id, None)
            raise
        except FileNotFoundError as err:
            # The pair was evicted or swept while this chunk was in flight.
            raise await _gone(upload_id, meta_path) from err
        except Exception as e:
            logger.exception("Chunk write failed (%s/%s): %s", upload_id, index, e)
            if not had_chunks:
                _chunk_locks.pop(upload_id, None)
            raise HTTPException(status_code=500, detail="Chunk write failed") from e
        finally:
            if f is not None:
                with contextlib.suppress(Exception):
                    f.close()
    return {"received": len(meta["received"]), "total": n_chunks}


def _finalize_staged_file(
    staging: Path, landing_rel: str, name: str, upload_id: str, size: int,
    meta_path: Path,
) -> str:
    """Land the assembled staging file under its free name, atomically, and
    drop its meta. Executor-side. Returns the landed rel beneath AGENTS_DIR.

    Fast path: a no-replace rename (staging is a sibling of the agents dir
    on a bare-metal install). Across filesystems (Docker: the agents dir is
    a named volume and staging sits in the container overlay, so the rename
    raises EXDEV) the file is copied ONCE into a ``.partial`` temp beside
    the landing name and the same rename loop runs within the agent tree, so
    the destination is still never observable half-written and a planted
    link at the landing name is never written through.
    """
    staging_root = _staging_root()
    staging_rel = safe_fs.rel_under(staging, staging_root)
    safe_fs.mkdirs_beneath(config.AGENTS_DIR, landing_rel)
    try:
        landed = _rename_to_free_name(staging_root, staging_rel, landing_rel, name)
    except OSError as exc:
        if exc.errno != errno.EXDEV or isinstance(exc, safe_fs.SafeFsError):
            raise
        if not _free_disk_ok(config.AGENTS_DIR, size):
            raise _insufficient_storage() from exc
        tmp_rel = f"{landing_rel}/.{_temp_stem(name)}.{upload_id}.partial"
        safe_fs.copy_file_beneath(
            staging_root, staging_rel, config.AGENTS_DIR, tmp_rel,
            mode=0o644, exclusive=True, fsync=True,
        )
        try:
            landed = _rename_to_free_name(config.AGENTS_DIR, tmp_rel, landing_rel, name)
        except BaseException:
            with contextlib.suppress(OSError):
                safe_fs.unlink_beneath(config.AGENTS_DIR, tmp_rel, missing_ok=True)
            raise
        with contextlib.suppress(OSError):
            safe_fs.unlink_beneath(staging_root, staging_rel, missing_ok=True)
    meta_path.unlink(missing_ok=True)
    return landed


@router.post("/v1/upload/chunked/{upload_id}/complete")
async def chunked_upload_complete(
    upload_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Assemble-finish: verify, authorize AGAIN, land atomically.

    Re-runs the full destination chain: the caller's role may have changed
    since init, and the conflict-free final name is reserved at the moment
    the file actually lands. Holds the upload's lock for the whole complete
    (a duplicate finds the staging gone and answers 404). Returns the exact
    same shape as ``POST /v1/upload`` so callers can't tell the paths apart.
    """
    user = require_auth(user)
    await _load_chunk_meta(upload_id, user)
    lock = _chunk_locks.setdefault(upload_id, asyncio.Lock())
    async with lock:
        try:
            meta, staging, meta_path, actual = await _load_chunk_meta(upload_id, user)
        except HTTPException as exc:
            if exc.status_code == 404:
                _chunk_locks.pop(upload_id, None)
            raise
        if actual is None:
            raise await _gone(upload_id, meta_path)

        size = int(meta["size"])
        chunk_size = int(meta["chunk_size"])
        n_chunks = (size + chunk_size - 1) // chunk_size
        if len(meta.get("received", [])) != n_chunks:
            missing = n_chunks - len(meta.get("received", []))
            raise HTTPException(
                status_code=409, detail=f"The upload is not complete. Parts missing: {missing}. Send the file again.",
            )
        if actual != size:
            # Should be unreachable given the exact per-chunk size checks; a
            # mismatch means torn staging: drop it so the client restarts clean.
            await file_commit.run(_remove_pair, staging, meta_path)
            _chunk_locks.pop(upload_id, None)
            raise HTTPException(
                status_code=409, detail="Assembled size mismatch: restart the upload",
            )
        # The cap may have been LOWERED between init and complete: re-check.
        size_cap = config.MAX_UPLOAD_SIZE_BYTES
        if size > size_cap:
            raise HTTPException(
                status_code=413,
                detail=f"This file is too large. The limit is {size_cap // (1024 * 1024)} MB.",
            )

        upload_dir, _agent_dir = await run_db(
            _resolve_upload_destination, user, meta["agent"], meta.get("target_dir", ""),
            meta["filename"], meta.get("chat_id", ""),
        )
        try:
            landing_rel = _landing_rel(upload_dir, meta["agent"])
        except safe_fs.SafeFsError as err:
            raise _path_refused(meta["agent"]) from err
        try:
            landed_rel = await file_commit.run(
                _finalize_staged_file, staging, landing_rel, meta["filename"],
                upload_id, size, meta_path,
            )
        except HTTPException:
            raise
        except safe_fs.SafeFsError as err:
            raise _path_refused(meta["agent"]) from err
        except OSError as e:
            if _name_too_long(e):
                raise HTTPException(status_code=400, detail=_NAME_TOO_LONG) from e
            logger.exception("Chunked upload finalize failed (%s): %s", upload_id, e)
            raise HTTPException(status_code=500, detail="Upload failed") from e
        _chunk_locks.pop(upload_id, None)

    target = config.AGENTS_DIR / landed_rel
    rel_path = _rel_to_agent_path(landed_rel)
    logger.info(
        "File uploaded (chunked, %s chunks): %s "
        "(%s bytes) by user=%s...", n_chunks, rel_path, actual, user.sub[:16]
    )

    import uuid as _uuid
    transfer_id = str(_uuid.uuid4())
    pushed = _schedule_upload_push(
        meta["agent"], rel_path, target,
        transfer_id=transfer_id, origin_user_sub=user.sub,
    )
    await _announce_landed(meta["agent"], rel_path)
    return {
        "path": rel_path,
        "filename": target.name,
        "size": actual,
        "transfer_id": transfer_id,
        "remote_push": pushed,
    }


@router.delete("/v1/upload/chunked/{upload_id}")
async def chunked_upload_abort(
    upload_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Abort cleanup (idempotent: a repeated DELETE after a sweep is fine).
    Takes the upload's lock, so a DELETE during a complete waits for the
    landing and then finds nothing to remove."""
    user = require_auth(user)
    # A malformed id answers 404 before a lock is minted for it.
    _staging_paths(upload_id, user.sub)
    lock = _chunk_locks.setdefault(upload_id, asyncio.Lock())
    async with lock:
        try:
            meta, staging, meta_path, _staged = await file_commit.run(
                _read_chunk_meta, upload_id, user.sub,
            )
        except HTTPException:
            _chunk_locks.pop(upload_id, None)
            return {"ok": True}  # already gone
        if meta.get("sub") != user.sub:
            raise HTTPException(status_code=403, detail="Not your upload")
        await file_commit.run(_remove_pair, staging, meta_path)
        _chunk_locks.pop(upload_id, None)
    return {"ok": True}

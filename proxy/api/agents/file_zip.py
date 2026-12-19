"""Zip downloads of agent files: the byte and entry budget, the archive built off the loop
from no-follow descriptors, its streamed response and the signed link a download carries."""

import asyncio
import base64
import errno
import json
import logging
import os
import shutil
import tempfile
import time
import zipfile
import zlib
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, cast

from fastapi import HTTPException
from fastapi.responses import FileResponse

import config
from api.agents._common import _get_agent_dir
from api.agents.file_access import (
    _OUTSIDE,
    FileRole,
    _check_file_role,
    _check_path_count,
    _check_path_traversal,
    _check_resolved_role,
    _normalize_path,
    _SessionGrant,
)
from api.agents.file_slots import _slot
from api.media.media import FdFileResponse
from auth import tokens
from middleware import body_cap
from services.infra import safe_fs
from services.infra.path_confinement import PATH_MAX_CHARS

logger = logging.getLogger("otodock.agents")


class _ZipBudget:
    """What one archive may take: bytes and entries from the caps, counted
    while the walk runs (the walk is the only pass)."""

    def __init__(self) -> None:
        self.max_bytes = config.ZIP_MAX_INPUT_MB * 1024 * 1024
        self.max_entries = config.ZIP_MAX_ENTRIES
        self.bytes = 0
        self.entries = 0
        self.skipped = 0

    @property
    def left(self) -> int | None:
        return None if self.max_bytes <= 0 else max(0, self.max_bytes - self.bytes)

    def too_big(self) -> HTTPException:
        return HTTPException(
            status_code=413,
            detail=f"The selection is larger than {config.ZIP_MAX_INPUT_MB} MB. "
                   "Download fewer folders at once.",
        )

    def add_entry(self) -> None:
        self.entries += 1
        if self.max_entries > 0 and self.entries > self.max_entries:
            raise HTTPException(
                status_code=413,
                detail=f"The selection has more than {self.max_entries} files. "
                       "Download fewer folders at once.",
            )

    def add_bytes(self, n: int) -> None:
        self.bytes += n
        if self.max_bytes > 0 and self.bytes > self.max_bytes:
            raise self.too_big()


def _zip_add_regular_file(zf: zipfile.ZipFile, dirfd: int, name: str, arcname: str,
                          budget: _ZipBudget) -> bool:
    """Add ``name`` (a path below ``dirfd``) to the archive from a descriptor
    opened with no symlink followed: the file the listing saw is the file
    copied. A link, a FIFO or a file that vanished is skipped (counted),
    never followed. Returns whether an entry was written."""
    try:
        fd, st = safe_fs.open_regular_for_read(dirfd, name)
    except (safe_fs.SafeFsError, FileNotFoundError):
        budget.skipped += 1
        return False
    try:
        budget.add_entry()
        date_time = time.localtime(st.st_mtime)[:6]
        if date_time[0] < 1980:
            date_time = (1980, 1, 1, 0, 0, 0)
        zi = zipfile.ZipInfo(arcname, date_time=date_time)
        zi.compress_type = zipfile.ZIP_DEFLATED
        zi.compress_level = 1
        zi.external_attr = (st.st_mode & 0xFFFF) << 16
        with os.fdopen(fd, "rb") as src:
            fd = -1
            with zf.open(zi, "w", force_zip64=st.st_size >= 0x7FFFFFFF) as dst:
                try:
                    # A zip member's writer: copy_fd only writes to it.
                    copied = safe_fs.copy_fd(src, cast("BinaryIO", dst), max_size=budget.left)
                except safe_fs.FileTooLarge as exc:
                    raise budget.too_big() from exc
        budget.add_bytes(copied)
        return True
    finally:
        if fd >= 0:
            os.close(fd)


def _zip_sources(paths: list[str]) -> list[str]:
    """The selection, normalized, without duplicates and without a path that
    sits inside another selected one."""
    _check_path_count(paths, config.ZIP_MAX_PATHS, "download")
    norms: list[str] = []
    for raw in paths:
        norm = _normalize_path(raw)
        if norm not in norms:
            norms.append(norm)
    return [p for p in norms if not any(p.startswith(q + "/") for q in norms if q != p)]


def _check_zip_link_paths(name: str, paths: list[str], role: FileRole, username: str) -> None:
    """Each path of a zip link, checked before the link is made; the download
    checks them again when it runs."""
    _check_path_count(paths, config.ZIP_MAX_PATHS, "download")
    agent_dir = _get_agent_dir(name)
    for raw in paths:
        norm = _normalize_path(raw)
        _check_file_role(norm, role, writing=False, username=username)
        _check_path_traversal((agent_dir / norm).resolve(), agent_dir)


def _zip_tmp_dir() -> Path:
    """A proxy-owned place for the unnamed archive file (never the agent
    tree): under the sessions dir, which no sandbox mounts."""
    d = Path(config.SESSIONS_DIR) / "zip-tmp"
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _build_zip_file(name: str, sources: list[str], role: FileRole, username: str,
                    ) -> tuple[int, os.stat_result, str]:
    """Validate the sources and write the archive into an unnamed temp file,
    in one descriptor-based pass. Returns ``(fd, stat, zip name)``; the
    caller owns ``fd``. Blocking: run it in a thread."""
    agent_dir = _get_agent_dir(name)
    resolved_sources: list[tuple[str, str, Path]] = []
    for norm in sources:
        _check_file_role(norm, role, writing=False, username=username)
        src_resolved = (agent_dir / norm).resolve()
        _check_path_traversal(src_resolved, agent_dir)
        if not src_resolved.exists():
            raise HTTPException(status_code=404, detail=f"{norm} no longer exists.")
        # The walk opens the RESOLVED path, so the role is checked there too:
        # a link in workspace/ to another user's folder is judged as that
        # folder (as move and copy judge theirs).
        _check_resolved_role(src_resolved, agent_dir, role, writing=False, username=username)
        try:
            src_rel = safe_fs.rel_under(src_resolved, agent_dir)
        except OSError as cause:
            raise HTTPException(status_code=403, detail=_OUTSIDE) from cause
        if not src_rel:
            raise HTTPException(status_code=400, detail=f"Invalid scope for path: {norm}")
        resolved_sources.append((norm, src_rel, src_resolved))

    tmp_dir = _zip_tmp_dir()
    if config.MIN_FREE_DISK_MB > 0 and \
            shutil.disk_usage(tmp_dir).free < config.MIN_FREE_DISK_MB * 1024 * 1024:
        raise HTTPException(status_code=507, detail="There is not enough space to prepare the download.")

    from services import path_roles
    budget = _ZipBudget()

    def _gated(agent_rel: str) -> bool:
        # The per-path gates hold inside the tree too: a zip of workspace/
        # must not carry its engine state or tokens.
        return (path_roles.in_session_state_dir(agent_rel)
                or path_roles.is_protected_credentials_path(agent_rel))

    def _unreadable(err: OSError) -> None:
        raise HTTPException(
            status_code=400,
            detail=f"The folder {err.filename} cannot be read. Fix its permissions, "
                   "or leave it out of the download.",
        )

    tmp = tempfile.TemporaryFile(dir=tmp_dir)
    try:
        used_arcnames: set[str] = set()
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zf, \
                safe_fs.open_root(config.AGENTS_DIR, name) as agent_fd:
            for _norm, src_rel, src_resolved in resolved_sources:
                base = src_resolved.name
                unique_base = base
                i = 1
                while unique_base in used_arcnames:
                    stem = Path(base).stem
                    suffix = Path(base).suffix
                    unique_base = f"{stem}_{i}{suffix}"
                    i += 1
                used_arcnames.add(unique_base)
                if not src_resolved.is_dir():
                    _zip_add_regular_file(zf, agent_fd, src_rel, unique_base, budget)
                    continue
                zf.writestr(zipfile.ZipInfo(unique_base + "/"), b"")
                prefix = len(src_rel) + 1
                for step in safe_fs.walk_beneath(agent_fd, src_rel, onerror=_unreadable):
                    step.dirs[:] = [d for d in step.dirs if not _gated(step.path(d))]
                    for d in step.dirs:
                        zf.writestr(zipfile.ZipInfo(f"{unique_base}/{step.path(d)[prefix:]}/"), b"")
                    for f in step.files:
                        agent_rel = step.path(f)
                        if _gated(agent_rel):
                            continue
                        _zip_add_regular_file(
                            zf, step.dirfd, f, f"{unique_base}/{agent_rel[prefix:]}", budget,
                        )
                    budget.skipped += len(step.symlinks) + len(step.other)
        tmp.flush()
        fd = os.dup(tmp.fileno())
        st = os.fstat(fd)
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT):
            raise HTTPException(status_code=507, detail="There is not enough space to prepare the download.") from exc
        raise
    finally:
        tmp.close()
    if budget.skipped:
        logger.info("zip for %s left out %d links or special files", name, budget.skipped)

    if len(resolved_sources) == 1:
        zip_name = f"{Path(resolved_sources[0][2].name).stem or 'archive'}.zip"
    else:
        ts = datetime.now().strftime("%Y%m%d-%H%M")
        zip_name = f"workspace-files-{ts}.zip"
    return fd, st, zip_name


# One archive in flight per requester; the build slots are `_slot("zip")`.
_zip_inflight: set[str] = set()


async def _build_zip_response(
    name: str,
    paths: list[str],
    role: FileRole,
    username: str,
    user_key: str,
) -> FileResponse:
    """Validate paths + build the zip archive off the loop + return a file
    response streamed from the archive's descriptor.

    Shared by `POST /v1/agents/{name}/zip` (browser path) and
    `GET /v1/agents/{name}/zip-download` (Android-friendly token flow).
    All path-traversal / role / symlink checks happen here.
    """
    if not paths:
        raise HTTPException(status_code=400, detail="Pick at least one file or folder.")
    sources = await asyncio.to_thread(_zip_sources, paths)
    if user_key in _zip_inflight:
        raise HTTPException(status_code=429, detail="A zip is already being prepared for you.")
    _zip_inflight.add(user_key)
    try:
        async with _slot("zip", config.ZIP_MAX_CONCURRENT, 30.0,
                         "The server is busy preparing other downloads. Try again in a moment."):
            fd, st, zip_name = await asyncio.to_thread(
                _build_zip_file, name, sources, role, username,
            )
    finally:
        _zip_inflight.discard(user_key)
    try:
        return FdFileResponse(fd, st, media_type="application/zip", filename=zip_name)
    except BaseException:
        os.close(fd)
        raise


ZIP_TOKEN_PURPOSE = "zip_download"

#: The claim of a zip link's token that carries its paths: their JSON under
#: zlib, in base64. Unpacked, the paths of one large selection make a link
#: longer than the address door.
_PACKED_PATHS = "packed_paths"

ZIP_LINK_TOO_LONG = ("The names in this download are too long for one link. "
                     "Select the folder that holds them, or fewer files and folders.")


def _packed_paths_max() -> int:
    """The most a link's packed paths unpack to, from the checks the link
    passed when it was made: ``ZIP_MAX_PATHS`` paths of ``PATH_MAX_CHARS``
    characters, each character at most six bytes of JSON (a control
    character's ``\\u001f``), with its quotes and its comma, in brackets.
    With no count, the body cap the link's request had, from its owner,
    which never reads 0 as no cap (zlib would)."""
    if config.ZIP_MAX_PATHS <= 0:
        return body_cap("POST", "/v1/agents/_/zip-url")[0]
    return config.ZIP_MAX_PATHS * (6 * PATH_MAX_CHARS + 3) + 2


def _pack_paths(paths: list[str]) -> str:
    data = json.dumps(paths, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "surrogatepass")
    return base64.urlsafe_b64encode(zlib.compress(data, 9)).decode("ascii")


def _zip_link_paths(claims: dict[str, Any]) -> list[str]:
    """The paths of a zip link whose signature already holds, unpacked under
    ``_packed_paths_max``: a token this server signed is still never trusted
    for its size. Anything else is an invalid link (403)."""
    invalid = HTTPException(status_code=403, detail="Invalid download token")
    packed = claims.get(_PACKED_PATHS)
    if not isinstance(packed, str):
        raise invalid
    try:
        inflate = zlib.decompressobj()
        data = inflate.decompress(base64.b64decode(packed, altchars=b"-_", validate=True), _packed_paths_max())
        if not inflate.eof or inflate.unconsumed_tail or inflate.unused_data:
            raise invalid
        paths = json.loads(data.decode("utf-8", "surrogatepass"))
    except (ValueError, RecursionError, zlib.error) as exc:
        raise invalid from exc
    if (not isinstance(paths, list) or not all(isinstance(p, str) for p in paths)
            or 0 < config.ZIP_MAX_PATHS < len(paths)):
        raise invalid
    return paths


def _create_zip_token(
    agent: str,
    paths: list[str],
    user_sub: str,
    role: FileRole,
    username: str,
) -> str:
    """Mint a short-lived JWT carrying the validated paths, packed, and the
    user context, for the GET /zip-download link. The link carries the
    token in its address, so its length grows with the paths: the route
    that makes it refuses one past the address door. A no-user session's
    token names the session: the download judges it by its grant again.
    """
    payload = {
        "purpose": ZIP_TOKEN_PURPOSE,
        "agent": agent,
        _PACKED_PATHS: _pack_paths(paths),
        "user_sub": user_sub,
        "role": "" if isinstance(role, _SessionGrant) else role,
        "username": username,
    }
    if isinstance(role, _SessionGrant):
        payload["session"] = role.session_id
    # 2-minute TTL — plenty for click → fetch.
    return tokens.mint(tokens.ZIP_DOWNLOAD, payload, ttl_s=120)

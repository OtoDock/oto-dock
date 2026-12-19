"""Agent workspace file operations.

File-tree listing, read/write/create/mkdir, delete/rename/move/copy,
zip + zip-url downloads, and the recover-bin (soft-delete) endpoints,
with the role/OAuth path-permission helpers they share (``file_access``,
``file_io``, ``file_tree``, ``file_zip``, ``file_slots``, re-exported
here). Attaches to the shared package router."""

import asyncio
import logging
import os
import shutil
from datetime import datetime
from pathlib import Path

from fastapi import Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel

import config
from api.agents._common import _get_agent_dir
from api.agents._router import router
from auth.providers import (
    UserContext,
    get_current_user,
    require_agent_access,
    require_auth,
    session_bound_to,
)
from storage import database as task_store
from storage.pg import run_db

# A session token acts only on the agent it was started for; every
# files route carries the binding (a cookie, the master key and an agent's
# own session are unchanged).
_BOUND = [Depends(session_bound_to("name"))]
from api.agents.file_access import (  # noqa: F401
    _GONE,
    FileRole,
    _acts_as_person,
    _agent_rel,
    _check_engine_state,
    _check_file_role,
    _check_git_part,
    _check_library_mirror_write,
    _check_oauth_protected,
    _check_path_traversal,
    _dashboard_writer,
    _fs_error_reason,
    _fs_refusal,
    _grant_of_session,
    _normalize_path,
    _op_role,
    _resolve_user_session_info,
    _scope_root,
    _session_grant,
    _SessionGrant,
    _sub_of,
    _under_scope,
    _username_of,
    _validate_op_paths,
    safe_agent_path,
)
from api.agents.file_io import (  # noqa: F401
    IMAGE_MIME,
    TEXT_EXTENSIONS,
    _copy_budget,
    _copy_one_sync,
    _delete_kind_sync,
    _delete_tree_sync,
    _mkdir_sync,
    _move_one_sync,
    _read_agent_file_sync,
    _rename_sync,
    _restore_entry_sync,
    _restore_write_sync,
    _rmdir_empty_sync,
    _write_sync,
)
from api.agents.file_slots import (
    _file_ops_slot,
    _slot,
)
from api.agents.file_tree import (  # noqa: F401
    SKIP_DIRS,
    _build_tree,
    _build_tree_scoped,
    _filter_tree,
    _tree_json,
)
from api.agents.file_zip import (  # noqa: F401
    ZIP_LINK_TOO_LONG,
    ZIP_TOKEN_PURPOSE,
    _build_zip_response,
    _check_zip_link_paths,
    _create_zip_token,
    _zip_add_regular_file,
    _zip_link_paths,
    _zip_tmp_dir,
    _ZipBudget,
)
from auth import roles, tokens
from auth.request_path import has_traversal
from core import layout
from core.remote.sync.steps import whole
from middleware import _PATH_MAX_CHARS as _ADDRESS_MAX_CHARS

# The write / delete bookkeeping every platform writer shares (tombstones,
# authorship, library projection, satellite fan-out, recover-bin capture)
# lives in services/infra/file_bookkeeping — the Direct-LLM builtin file
# tools run the same sequence through the same module.
from services.infra import file_bookkeeping

logger = logging.getLogger("otodock.agents")


# Minimal valid blank Office templates (zip-based, <2KB each)
_BLANK_TEMPLATES: dict[str, bytes] = {}


def _init_blank_templates():
    import io
    import zipfile
    def _zip(files: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as z:
            for name, content in files.items():
                z.writestr(name, content)
        return buf.getvalue()

    _BLANK_TEMPLATES['.docx'] = _zip({
        '[Content_Types].xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        '_rels/.rels': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
        'word/document.xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t></w:t></w:r></w:p></w:body></w:document>',
    })
    _BLANK_TEMPLATES['.xlsx'] = _zip({
        '[Content_Types].xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        '_rels/.rels': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        'xl/workbook.xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        'xl/_rels/workbook.xml.rels': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        'xl/worksheets/sheet1.xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData/></worksheet>',
    })
    _BLANK_TEMPLATES['.pptx'] = _zip({
        '[Content_Types].xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/ppt/presentation.xml" ContentType="application/vnd.openxmlformats-officedocument.presentationml.presentation.main+xml"/></Types>',
        '_rels/.rels': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="ppt/presentation.xml"/></Relationships>',
        'ppt/presentation.xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><p:sldSz cx="12192000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>',
    })


_init_blank_templates()


class WriteFileRequest(BaseModel):
    content: str


class MkdirRequest(BaseModel):
    path: str


class DeleteRequest(BaseModel):
    path: str
    recursive: bool = False


class RenameRequest(BaseModel):
    old_path: str
    new_path: str


class MovePathsRequest(BaseModel):
    src_paths: list[str]
    dest_dir: str


class CopyPathsRequest(BaseModel):
    src_paths: list[str]
    dest_dir: str


class ZipPathsRequest(BaseModel):
    paths: list[str]


class RecoverRestoreRequest(BaseModel):
    entry_ids: list[str]


class CreateFileRequest(BaseModel):
    path: str
    file_type: str = ""  # extension like ".docx", ".xlsx", ".pptx" — if empty, creates text file


@router.get("/v1/agents/{name}/files", dependencies=_BOUND)
async def list_agent_files(name: str, user: UserContext | None = Depends(get_current_user)):
    """Return a recursive directory tree of the agent's folder."""
    u = require_auth(user)
    require_agent_access(u, name)

    _get_agent_dir(name)
    # max_depth=20 covers virtually every real workspace tree. The previous
    # cap of 5 caused two visible bugs once the workspace UI grew to support
    # cut/copy/paste and drag-to-move: pasting a folder into a path already
    # at depth 4+ left its contents past the cap, so the frontend showed an
    # empty folder while the disk had files — leading to "Directory is not
    # empty" 400s on subsequent delete attempts. If perf ever becomes a
    # concern we should switch to lazy per-folder fetches instead of
    # eagerly shipping a tree this deep.
    username = ""
    role: FileRole = _session_grant(u) or u.acting_role(name)
    if _acts_as_person(u):
        username = await run_db(task_store.get_username_by_sub, u.sub) or ""
    # The walk, the filter and the JSON encoding all run in one thread; at
    # most two walks run at once (a workspace panel refetches on every
    # file_updated event, and a burst of them must not hold the executor).
    async with _slot("tree", 2, 30.0, "the server is busy listing files, try again in a moment"):
        body = await asyncio.to_thread(
            _tree_json, name, role, username, u.is_service,
        )
    return Response(body, media_type="application/json")


@router.get("/v1/agents/{name}/files/{path:path}", dependencies=_BOUND)
async def read_agent_file(
    name: str,
    path: str,
    download: bool = False,
    user: UserContext | None = Depends(get_current_user),
):
    """Read a file from the agent's directory. Use ?download=true for binary download."""
    u = require_auth(user)
    require_agent_access(u, name)
    agent_dir = _get_agent_dir(name)
    file_path, _ = safe_agent_path(agent_dir, name, path, u, writing=False,
                                   username=await _username_of(u))
    # The resolved path is the one authorized; it is opened beneath the
    # agents root with no symlink followed, so the file checked is the file
    # served, and everything from the open to the JSON runs off the loop.
    rel = _agent_rel(name, file_path, agent_dir)
    return await asyncio.to_thread(_read_agent_file_sync, rel, file_path.name, download)


@router.get("/v1/agents/{name}/recover-bin", dependencies=_BOUND)
async def list_recover_bin(
    name: str,
    user: UserContext | None = Depends(get_current_user),
):
    """List the recoverable files for this agent that the caller may restore.

    Scope is server-enforced: everyone sees their own ``users/<slug>/``
    entries; editors additionally see shared ``workspace/`` entries; managers
    and admins additionally see ``knowledge/`` / ``config/`` entries. Nobody —
    admins included — sees another user's personal files. Entries expire
    after 7 days.
    """
    u = require_auth(user)
    require_agent_access(u, name)
    from storage.files import recover_bin_store
    entries = await asyncio.to_thread(
        recover_bin_store.list_for,
        name, u.sub, u.can_write_workspace(name), u.can_manage_agent(name), u.is_admin,
    )
    return {"entries": [
        {
            "entry_id": e["entry_id"],
            "rel_path": e["rel_path"],
            "original_name": e["original_name"],
            "reason": e["reason"],
            "scope": e["scope"],
            "size": e["size"],
            "binned_at": e["binned_at"],
        }
        for e in entries
    ]}


@router.post("/v1/agents/{name}/recover-bin/restore", dependencies=_BOUND)
async def restore_recover_bin(
    name: str,
    req: RecoverRestoreRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Restore selected recover-bin entries to their original paths.

    Each entry's scope is RE-checked server-side (own user file; editor tier
    for shared workspace; manager/admin for knowledge + config — personal
    files are owner-only, even for admins) — the client's selection is never
    trusted. A
    restored file goes back to its exact original path; if something now
    occupies that path it is written alongside as ``name (recovered).ext``
    (NEVER overwritten, so concurrent work is preserved: the name is reserved
    with an exclusive write, never probed). Restored files re-sync to any
    satellites. Returns the restored / renamed / denied breakdown.
    """
    u = require_auth(user)
    require_agent_access(u, name)
    from storage.files import recover_bin_store

    is_edit = u.can_write_workspace(name)
    is_mgr = u.can_manage_agent(name)
    username = await _username_of(u)
    restored: list[dict] = []
    renamed: list[dict] = []
    denied: list[str] = []

    for entry_id in req.entry_ids:
        entry = await asyncio.to_thread(recover_bin_store.get, entry_id)
        if entry is None or entry.get("agent_slug") != name:
            denied.append(entry_id)
            continue
        # Server-enforced tier re-check — never trust the client's selection.
        if not recover_bin_store.can_restore(
            entry, u.sub, is_edit, is_mgr, u.is_admin,
        ):
            denied.append(entry_id)
            continue
        rel_path = entry["rel_path"]
        # A binned pre-1.4 persona restores under the current filename so it
        # is actually read again (readers prefer agent.md; a bare prompt.md
        # would sit ignored next to the live persona).
        if rel_path == "config/prompt.md":
            rel_path = "config/agent.md"
        # The entry's own path is the authorized destination, written at that
        # NAME beneath the agents root with no link followed: resolving it
        # first would let a link inside the caller's tree carry the bytes
        # into a scope the entry was never checked against.
        if has_traversal(rel_path) or "//" in rel_path:
            denied.append(entry_id)
            continue

        # Knowledge-library mirrors gate on the attachment's writable flag,
        # exactly like every other platform write does at the path-resolve
        # chokepoint. Restore wrote to the filesystem directly and skipped
        # it, so a manager could restore INTO a read-only mirror — content
        # the projector owns and heals away on its next sweep. Denied per
        # entry rather than aborting: one ineligible file must not sink the
        # rest of the selection.
        try:
            _check_library_mirror_write(rel_path, name)
        except HTTPException:
            denied.append(entry_id)
            continue

        # Written out a chunk at a time from the entry's descriptor, to its end:
        # the descriptor is opened and closed by the thread that reads it.
        try:
            async with _file_ops_slot():
                final_rel = await whole(asyncio.to_thread(_restore_entry_sync, name, rel_path, entry))
        except HTTPException:
            denied.append(entry_id)
            continue
        if final_rel is None:
            denied.append(entry_id)  # bytes already reaped / lost
            continue
        if final_rel != rel_path:
            renamed.append({
                "entry_id": entry_id,
                "original": rel_path,
                "restored_as": final_rel,
            })

        # Publish it the way EVERY other platform write is published. Doing
        # its own fan-out call meant a restore skipped the rest of
        # record_platform_write: the delete tombstone stayed, so an idle
        # satellite would re-apply the delete and undo the restore; the
        # author was never recorded; and a restore into an RW library mirror
        # never reached the source, so the next reconcile healed it away.
        # This also picks up include_idle, which the bare call lacked.
        try:
            await file_bookkeeping.push_file_write(
                name, final_rel, config.AGENTS_DIR / name / final_rel,
                writer=_dashboard_writer(u, username))
        except Exception:
            logger.exception("recover-bin restore publish failed for %s", final_rel)

        await asyncio.to_thread(recover_bin_store.delete, entry_id)
        restored.append({"entry_id": entry_id, "rel_path": final_rel})

    return {"restored": restored, "renamed": renamed, "denied": denied}


@router.post("/v1/agents/{name}/recover-bin/discard", dependencies=_BOUND)
async def discard_recover_bin(
    name: str,
    req: RecoverRestoreRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Permanently drop selected recover-bin entries WITHOUT restoring them.

    Same per-entry scope re-check as restore (own user file, or manager for a
    shared file, or admin) — a user can only discard what they could restore.
    The captured bytes + row are removed. Returns {discarded, denied}.
    """
    u = require_auth(user)
    require_agent_access(u, name)
    from storage.files import recover_bin_store

    is_edit = u.can_write_workspace(name)
    is_mgr = u.can_manage_agent(name)
    discarded: list[str] = []
    denied: list[str] = []
    for entry_id in req.entry_ids:
        entry = await asyncio.to_thread(recover_bin_store.get, entry_id)
        if entry is None or entry.get("agent_slug") != name:
            denied.append(entry_id)
            continue
        if not recover_bin_store.can_restore(
            entry, u.sub, is_edit, is_mgr, u.is_admin,
        ):
            denied.append(entry_id)
            continue
        await asyncio.to_thread(recover_bin_store.delete, entry_id)
        discarded.append(entry_id)
    return {"discarded": discarded, "denied": denied}


@router.put("/v1/agents/{name}/files/{path:path}", dependencies=_BOUND)
async def write_agent_file(
    name: str,
    path: str,
    req: WriteFileRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Write content to a file in the agent's directory."""
    u = require_auth(user)
    require_agent_access(u, name)
    agent_dir = _get_agent_dir(name)
    uname = await _username_of(u)
    file_path, _ = safe_agent_path(agent_dir, name, path, u, writing=True, username=uname)
    agents_rel = _agent_rel(name, file_path, agent_dir)
    sub = _sub_of(name, agents_rel)
    # The agent's own folder is no file to write, as it is none to delete.
    if not sub:
        raise HTTPException(status_code=403, detail="Cannot write to the agent root directory")
    async with _file_ops_slot():
        await asyncio.to_thread(
            _write_sync, name, agents_rel, req.content.encode("utf-8"), exclusive=False,
        )
    logger.info("Wrote file: %s", agents_rel)
    await file_bookkeeping.push_file_write(
        name, sub, config.AGENTS_DIR / agents_rel, writer=uname or None,
    )
    return {"status": "saved", "path": sub}


@router.post("/v1/agents/{name}/create-file", dependencies=_BOUND)
async def create_agent_file(
    name: str,
    req: CreateFileRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Create a new file. Text types get empty content; Office types get blank templates."""
    u = require_auth(user)
    require_agent_access(u, name)
    agent_dir = _get_agent_dir(name)
    uname = await _username_of(u)
    file_path, _ = safe_agent_path(agent_dir, name, req.path, u, writing=True, username=uname)
    agents_rel = _agent_rel(name, file_path, agent_dir)
    sub = _sub_of(name, agents_rel)

    ext = req.file_type or file_path.suffix.lower()
    template = _BLANK_TEMPLATES.get(ext) or b""
    async with _file_ops_slot():
        await asyncio.to_thread(_write_sync, name, agents_rel, template, exclusive=True)

    logger.info("Created file: %s", agents_rel)
    await file_bookkeeping.push_file_write(
        name, sub, config.AGENTS_DIR / agents_rel, writer=_dashboard_writer(u, uname),
    )
    return {"status": "created", "path": sub}


@router.post("/v1/agents/{name}/mkdir", dependencies=_BOUND)
async def create_agent_directory(
    name: str,
    req: MkdirRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Create a directory inside the agent's folder."""
    u = require_auth(user)
    require_agent_access(u, name)
    agent_dir = _get_agent_dir(name)
    dir_path, _ = safe_agent_path(agent_dir, name, req.path, u, writing=True,
                                  username=await _username_of(u))
    agents_rel = _agent_rel(name, dir_path, agent_dir)
    async with _file_ops_slot():
        await asyncio.to_thread(_mkdir_sync, name, agents_rel)
    logger.info("Created directory: %s", agents_rel)
    return {"status": "created", "path": _sub_of(name, agents_rel)}


async def _push_deletes(name: str, tombstoned: list[str], kept: dict[str, str] | None = None) -> None:
    """A folder deleted, renamed or moved: each file it held leaves the machines
    by its own delete, which expects that file's copy there, and the copy its
    delete put into the Recover bin (``kept``, by path). A delete of the
    folder's path would remove no file, or one edited there by name."""
    for crel in tombstoned:
        await file_bookkeeping.push_file_delete(name, crel, kept=(kept or {}).get(crel, ""))


@router.post("/v1/agents/{name}/delete", dependencies=_BOUND)
async def delete_agent_path(
    name: str,
    req: DeleteRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Delete a file or directory from the agent's folder.

    With `recursive=true`, removes a non-empty directory and its contents
    after validating that everything stays within one scope (no symlink
    escapes, no cross-scope wipes). Without it, only files and empty dirs
    are removed.
    """
    u = require_auth(user)
    require_agent_access(u, name)
    agent_dir = _get_agent_dir(name)
    target, _ = safe_agent_path(agent_dir, name, req.path, u, writing=True,
                                username=await _username_of(u))
    agents_rel = _agent_rel(name, target, agent_dir)
    sub = _sub_of(name, agents_rel)

    # Prevent deleting the agent root itself
    if not sub:
        raise HTTPException(status_code=403, detail="Cannot delete agent root directory")

    async with _file_ops_slot():
        kind = await asyncio.to_thread(_delete_kind_sync, agents_rel)

        if kind == "file":
            # Recover-bin capture + unlink + tombstone + fan-out: the ONE platform
            # delete sequence (shared with the Direct-LLM Delete tool). Files above
            # the bin cap are not captured (Windows-Recycle-Bin-style); the
            # dashboard warns "cannot be undone" from the flag.
            try:
                bin_skipped = await file_bookkeeping.delete_platform_file(
                    name, agent_dir, config.AGENTS_DIR / agents_rel,
                )
            except OSError as exc:
                raise _fs_refusal(exc, name, "delete") from exc
            return {
                "status": "deleted", "path": req.path, "type": "file",
                "recover_bin_skipped": bin_skipped,
            }

        if kind != "dir":
            raise HTTPException(status_code=404, detail=_GONE)

        if not req.recursive:
            # No file was in it: nothing goes to a machine.
            await asyncio.to_thread(_rmdir_empty_sync, name, agents_rel)
            logger.info("Deleted empty directory: %s", agents_rel)
            return {"status": "deleted", "path": req.path, "type": "dir"}

        # Recursive delete: never permit wiping a whole scope root
        # (`config/`, `workspace/`, `users/`, `users/<username>/`), judged on
        # the path as named AND on the answer (a link named in one scope that
        # lands in another is refused, as the walk refuses a link inside).
        scope = _scope_root(req.path)
        if not scope or req.path.strip("/") in {scope, layout.USERS}:
            raise HTTPException(
                status_code=403,
                detail="Cannot recursively delete a scope root",
            )
        if sub in {scope, layout.USERS} or not _under_scope(sub, scope):
            raise HTTPException(
                status_code=403,
                detail="Subtree contains a symlink escaping the scope",
            )

        # The escape walk, the recover-bin captures (best-effort; voluntary
        # delete → no notification), the per-file tombstones and the removal
        # run in one thread; the projections and the push follow on the loop.
        kept: dict[str, str] = {}
        bin_skipped_count, tombstoned = await asyncio.to_thread(
            _delete_tree_sync, name, agents_rel, scope, kept,
        )
    for crel in tombstoned:
        file_bookkeeping.schedule_library_projection(name, crel, deleted=True)
    logger.info("Recursively deleted directory: %s", agents_rel)
    await _push_deletes(name, tombstoned, kept)
    return {
        "status": "deleted", "path": req.path, "type": "dir",
        "recursive": True, "recover_bin_skipped": bin_skipped_count,
    }


@router.post("/v1/agents/{name}/rename", dependencies=_BOUND)
async def rename_agent_path(
    name: str,
    req: RenameRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Rename a file or directory within the same parent folder.

    Same-parent only — moves between folders are not allowed here; that
    would let a user shuffle a path across scope boundaries. Use future
    move/copy endpoints for that.
    """
    u = require_auth(user)
    require_agent_access(u, name)

    old_norm = req.old_path.strip("/")
    new_norm = req.new_path.strip("/")
    if not old_norm or not new_norm:
        raise HTTPException(status_code=400, detail="Empty path")

    old_parent = os.path.dirname(old_norm)
    new_parent = os.path.dirname(new_norm)
    if old_parent != new_parent:
        raise HTTPException(
            status_code=400,
            detail="Rename must keep the same parent directory",
        )
    new_name = os.path.basename(new_norm)
    if not new_name or new_name in (".", "..") or "/" in new_name or "\\" in new_name:
        raise HTTPException(status_code=400, detail="Invalid new name")

    # Authorize + resolve each side against its POST-resolution path (role is
    # checked on the resolved location, defeating symlink scope-escape).
    agent_dir = _get_agent_dir(name)
    uname = await _username_of(u)
    old_path, _ = safe_agent_path(agent_dir, name, old_norm, u, writing=True, username=uname)
    new_path, _ = safe_agent_path(agent_dir, name, new_norm, u, writing=True, username=uname)
    old_rel = _agent_rel(name, old_path, agent_dir)
    new_rel = _agent_rel(name, new_path, agent_dir)
    old_sub, new_sub = _sub_of(name, old_rel), _sub_of(name, new_rel)
    scope = _scope_root(old_norm)
    if not scope or not _under_scope(old_sub, scope) or not _under_scope(new_sub, scope):
        raise HTTPException(status_code=403, detail="Subtree contains a symlink escaping the scope")

    async with _file_ops_slot():
        tombstoned = await asyncio.to_thread(_rename_sync, name, old_rel, new_rel, scope)
    for crel in tombstoned:
        file_bookkeeping.schedule_library_projection(name, crel, deleted=True)
    logger.info("Renamed: %s -> %s", old_rel, new_rel)
    # Mirror to active remote sessions: drop the old files; publish the new one(s).
    await _push_deletes(name, tombstoned)
    await file_bookkeeping.push_tree_write(
        name, config.AGENTS_DIR / new_rel, agent_dir, writer=_dashboard_writer(u, uname),
    )
    return {
        "status": "renamed",
        "old_path": old_sub,
        "new_path": new_sub,
    }


@router.post("/v1/agents/{name}/move", dependencies=_BOUND)
async def move_agent_paths(
    name: str,
    req: MovePathsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Move (cut+paste) one or more files/directories into `dest_dir`.

    Cross-scope moves are allowed when the user has write access on BOTH
    sides (e.g. a manager moving from `users/<u>/workspace/` into
    `workspace/`). The endpoint validates each source for write access
    because move = delete-after-write on the source's scope. Per-item
    failures are returned in `failed[]`; partial success returns 200.
    """
    u = require_auth(user)
    require_agent_access(u, name)
    username = await _username_of(u)
    # _validate_op_paths → _check_file_role enforces per-tier write rules
    # on every source + dest path.
    role = _op_role(u, name)

    agent_dir = _get_agent_dir(name)
    sources, dest_resolved = await asyncio.to_thread(
        _validate_op_paths, req.src_paths, req.dest_dir,
        agent_dir=agent_dir, role=role, username=username, writing_on_source=True,
    )
    dest_rel = _agent_rel(name, dest_resolved, agent_dir)

    moved: list[dict] = []
    failed: list[dict] = []
    writer = _dashboard_writer(u, username)
    for src_norm, src_resolved in sources:
        try:
            src_rel = _agent_rel(name, src_resolved, agent_dir)
            src_sub = _sub_of(name, src_rel)
            src_scope = _scope_root(src_norm)
            if not src_scope:
                raise HTTPException(status_code=400, detail=f"Invalid source scope: {src_norm}")
            if src_sub == src_scope or not _under_scope(src_sub, src_scope):
                raise HTTPException(
                    status_code=403, detail="Subtree contains a symlink escaping the scope",
                )

            # No-op when the source already sits in the dest directory:
            # cut+paste-into-same-folder shouldn't create `_1` copies.
            if src_rel.rpartition("/")[0] == dest_rel:
                moved.append({"src": src_norm, "dest": src_sub, "noop": True})
                continue

            async with _file_ops_slot():
                target_rel, tombstoned = await asyncio.to_thread(
                    _move_one_sync, name, src_rel, dest_rel, src_scope,
                )
            for crel in tombstoned:
                file_bookkeeping.schedule_library_projection(name, crel, deleted=True)
            logger.info("Moved: %s -> %s", src_rel, target_rel)
            # Mirror to active remote sessions: drop the old subtree's files,
            # push the new one (recursively for directories) so the satellite
            # updates immediately rather than waiting for the next manifest sync.
            await _push_deletes(name, tombstoned)
            await file_bookkeeping.push_tree_write(
                name, config.AGENTS_DIR / target_rel, agent_dir, writer=writer,
            )
            moved.append({"src": src_norm, "dest": _sub_of(name, target_rel)})
        except HTTPException as e:
            failed.append({"src": src_norm, "reason": e.detail})
        except (OSError, shutil.Error) as e:
            logger.warning("Move failed for %s: %s", src_norm, e)
            failed.append({"src": src_norm, "reason": _fs_error_reason(e)})

    return {"moved": moved, "failed": failed}


@router.post("/v1/agents/{name}/copy", dependencies=_BOUND)
async def copy_agent_paths(
    name: str,
    req: CopyPathsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Copy one or more files/directories into `dest_dir`.

    Cross-scope copies are allowed when the destination is writable for the
    user. Source needs only read access. Symlinks inside source subtrees
    that point outside the source's scope are rejected so copies cannot
    smuggle data across scope boundaries, and a whole scope root is never a
    source. The sources share one budget of entries and bytes
    (``COPY_MAX_ENTRIES``, ``COPY_MAX_INPUT_MB``): a source past what is
    left fails and the ones after it still run. Name collisions in
    `dest_dir` are auto-suffixed (`foo.md` → `foo_1.md`).
    """
    u = require_auth(user)
    require_agent_access(u, name)
    username = await _username_of(u)
    # _validate_op_paths → _check_file_role enforces per-tier write rules
    # on the dest dir (sources need read perms only).
    role = _op_role(u, name)

    agent_dir = _get_agent_dir(name)
    sources, dest_resolved = await asyncio.to_thread(
        _validate_op_paths, req.src_paths, req.dest_dir,
        agent_dir=agent_dir, role=role, username=username, writing_on_source=False,
    )
    dest_rel = _agent_rel(name, dest_resolved, agent_dir)

    copied: list[dict] = []
    failed: list[dict] = []
    writer = _dashboard_writer(u, username)
    budget = _copy_budget()
    for src_norm, src_resolved in sources:
        try:
            src_rel = _agent_rel(name, src_resolved, agent_dir)
            src_sub = _sub_of(name, src_rel)
            src_scope = _scope_root(src_norm)
            if not src_scope:
                raise HTTPException(status_code=400, detail=f"Invalid source scope: {src_norm}")
            # Never a whole scope root (`config/`, `workspace/`, `knowledge/`,
            # `users/`, `users/<username>/`), judged on the path as named AND
            # on the answer (a link landing on a scope root), as recursive
            # delete judges it.
            if src_norm in {src_scope, layout.USERS} or \
                    src_sub in {_scope_root(src_sub), layout.USERS}:
                raise HTTPException(status_code=403, detail="Cannot copy a whole scope root")
            if not _under_scope(src_sub, src_scope):
                raise HTTPException(
                    status_code=403, detail="Subtree contains a symlink escaping the scope",
                )
            async with _file_ops_slot():
                target_rel = await asyncio.to_thread(
                    _copy_one_sync, name, src_rel, dest_rel, src_scope, budget,
                )
            logger.info("Copied: %s -> %s", src_rel, target_rel)
            # Mirror to active remote sessions: push the new file/subtree so the
            # satellite sees the copy immediately, not only at the next sync.
            # (Copy keeps the source — no tombstone.)
            await file_bookkeeping.push_tree_write(
                name, config.AGENTS_DIR / target_rel, agent_dir, writer=writer,
            )
            copied.append({"src": src_norm, "dest": _sub_of(name, target_rel)})
        except HTTPException as e:
            failed.append({"src": src_norm, "reason": e.detail})
        except (OSError, shutil.Error) as e:
            logger.warning("Copy failed for %s: %s", src_norm, e)
            failed.append({"src": src_norm, "reason": _fs_error_reason(e)})

    return {"copied": copied, "failed": failed}


@router.post("/v1/agents/{name}/zip", dependencies=_BOUND)
async def zip_agent_paths(
    name: str,
    req: ZipPathsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Build a zip archive of the requested files/directories and stream it.

    Read-only operation — `require_write` is NOT applied so viewers can
    download their own files. Each path is validated against the user's
    read scope. The archive is built off the loop into an unnamed temp
    file, bounded by `ZIP_MAX_INPUT_MB` / `ZIP_MAX_ENTRIES` (413) and
    `ZIP_MAX_CONCURRENT` builds at once, and streamed from its descriptor.

    The browser path uses this POST endpoint to receive the zip directly as
    a blob. Capacitor/Android can't download blob: URLs (DownloadManager
    only accepts http/https), so the dashboard uses `POST /zip-url` +
    `GET /zip-download` instead — same validation + builder, just split so
    DownloadManager has a real http URL to hit.
    """
    u = require_auth(user)
    require_agent_access(u, name)
    if _acts_as_person(u):
        role, username = await run_db(_resolve_user_session_info, u, name)
    else:
        role, username = _op_role(u, name), ""

    return await _build_zip_response(name, req.paths, role, username, u.sub)


@router.post("/v1/agents/{name}/zip-url", dependencies=_BOUND)
async def request_zip_url(
    name: str,
    req: ZipPathsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Validate paths + mint a short-lived signed download URL.

    The dashboard POSTs paths here, then navigates the user to the returned
    URL via an `<a>` click. Android's DownloadManager (which can't handle
    blob URLs from the POST flow) hits the URL as a normal GET and writes
    the response to Downloads. Browser users also work — the GET endpoint
    sets Content-Disposition so the browser triggers a download.
    """
    u = require_auth(user)
    require_agent_access(u, name)
    if _acts_as_person(u):
        role, username = await run_db(_resolve_user_session_info, u, name)
    else:
        role, username = _op_role(u, name), ""

    if not req.paths:
        raise HTTPException(status_code=400, detail="Pick at least one file or folder.")

    # Pre-validate paths so the user gets immediate feedback on bad input
    # instead of a download that 403s 2 minutes later. We don't keep the
    # resolved Path objects — `_build_zip_response` re-validates at fire time
    # (paths could be deleted between mint and click).
    await asyncio.to_thread(_check_zip_link_paths, name, req.paths, role, username)

    import urllib.parse as _urlparse
    token = await asyncio.to_thread(_create_zip_token, name, req.paths, u.sub, role, username)
    filename = (
        f"{Path(req.paths[0]).name}.zip" if len(req.paths) == 1
        else f"workspace-files-{datetime.now().strftime('%Y%m%d-%H%M')}.zip"
    )
    path, query = f"/v1/agents/{name}/zip-download", f"t={token}&fn={_urlparse.quote(filename)}"
    # Counted as the middleware counts an address: a longer link would be
    # refused when the download starts, with no word of what to do.
    if len(path) + len(query) > _ADDRESS_MAX_CHARS:
        raise HTTPException(status_code=413, detail=ZIP_LINK_TOO_LONG)
    return {"download_url": f"{path}?{query}", "filename": filename}


@router.get("/v1/agents/{name}/zip-download")
async def zip_download(
    name: str,
    t: str,
    fn: str | None = None,
):
    """Validate the token from `/zip-url` and stream the zip.

    No session/cookie auth needed — the JWT signature is proof. Bound to
    the agent name in the URL path AND in the token so a token minted for
    agent A can't be used against agent B.
    """
    try:
        claims = tokens.decode(t, tokens.ZIP_DOWNLOAD)
    except tokens.TokenExpired as exc:
        raise HTTPException(status_code=410, detail="Download link expired") from exc
    except tokens.TokenInvalid as exc:
        raise HTTPException(status_code=403, detail="Invalid download token") from exc

    if claims.get("agent") != name:
        raise HTTPException(status_code=403, detail="Token / agent mismatch")

    paths = await asyncio.to_thread(_zip_link_paths, claims)
    session = claims.get("session")
    role: FileRole = (_grant_of_session(session) if isinstance(session, str) and session
                      else claims.get("role") or roles.VIEWER)
    username = claims.get("username") or ""
    # `fn` is informational for the client; the real filename comes from
    # _build_zip_response via Content-Disposition.
    _ = fn
    user_key = claims.get("user_sub") or f"{claims.get('role') or roles.VIEWER}:{username}"
    return await _build_zip_response(name, paths, role, username, user_key)

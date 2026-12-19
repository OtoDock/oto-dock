"""WOPI (Web Application Open Platform Interface) endpoints for Collabora Online.

Collabora uses WOPI to fetch/save files from the proxy. The dashboard requests
WOPI URLs to embed Collabora iframes for live document preview and editing.

Security: Every WOPI call is authenticated via a short-lived JWT access_token
that is scoped to a specific file, user, agent, and permission level.
"""

import asyncio
import logging
import os
import urllib.parse
from pathlib import Path

from fastapi import Depends, HTTPException, Query
from pydantic import BaseModel

import config
from api.media.wopi_access import (  # noqa: F401
    _CHAT_RULE,
    _FILE_RULE,
    _HOLDER_TTL_S,
    _HOLDERS_MAX,
    _NO_PERSON_SUBS,
    _SNAPSHOT_RULE,
    _WOPI_LOCKS_MAX,
    _WOPI_TOKEN_TTL,
    _chat_for_mint,
    _documents,
    _get_lock,
    _holders,
    _Kept,
    _no_person,
    _on_offboard,
    _open_wopi_regular,
    _person_holds_now,
    _remove_lock,
    _rule_of,
    _set_lock,
    _standing_now,
    _Unreadable,
    _wake_editors,
    _wopi_claims,
    _wopi_locks,
    _wopi_path_of,
    chat_document_permissions,
    create_wopi_token,
    document_standing,
    ended_pass,
    exit_save_reaches_route,
    file_permissions,
    forget_agent,
    forget_person,
    is_exit_save,
    live_permissions,
    person_holds,
    person_standing,
    read_root,
    register_offboarding,
    request_wopi_token,
    router,
    validate_wopi_token,
    within_one_save,
)
from api.media.wopi_bases import (  # noqa: F401
    _GENERATION_RE,
    _HASH_MAX_BYTES,
    _PAST_CAP,
    _REFUSAL_LOG_EVERY_S,
    _SNAPSHOT_NS,
    _STABLE_TIMES_MAX,
    _Answer,
    _answer_seconds,
    _bad_timestamp_warned,
    _conflict,
    _doc_base,
    _doc_bases,
    _hash_cap,
    _last_modified,
    _note_doc_base,
    _note_saved_base,
    _refusal_news,
    _refusals_logged,
    _sha256_fd,
    _stable_last_modified,
    _stable_times,
    _stable_times_lock,
    _warn_bad_timestamp,
    decode_file_id,
    decode_wopi_id,
    encode_file_id,
    encode_wopi_id,
    persist,
    prime,
    snapshot_rel_path,
)
from api.media.wopi_files import (  # noqa: F401
    _current_answer,
    _file_info,
    _host_cache_write,
    _open_for_get,
    _post_message_origin,
    _put_file_answer,
    _refresh_version,
    _saved_answer,
    wopi_check_file_info,
    wopi_get_file,
    wopi_lock_operations,
    wopi_put_file,
)
from auth import token_holder
from auth.path_policy import _path_under
from auth.providers import UserContext, get_current_user, require_auth
from core import layout
from services.infra import safe_fs
from services.infra.path_confinement import (
    PATH_MAX_CHARS,
    PATH_TOO_LONG,
    PathOutsideRoot,
    resolve_under,
)
from services.media.media_pipeline import HOST_CACHE_SEGMENT
from storage.pg import run_db

logger = logging.getLogger("otodock")

token_holder.on_forget(forget_person)


def build_cool_url(file_id: str) -> str:
    """The Collabora host page URL for a file (its ``WOPISrc`` and the UI
    options), shared by the dashboard endpoints and the document-preview
    hook. The WOPI token is never on it: the dashboard posts
    ``access_token`` and ``access_token_ttl`` into the frame as a form
    (Collabora's host page shape), so no access log, history entry or
    referrer carries the token."""
    wopi_src = urllib.parse.quote(
        f"{config.WOPI_BASE_URL.rstrip('/')}/wopi/files/{file_id}",
        safe="",
    )
    return (
        f"{config.COLLABORA_URL}/browser/dist/cool.html"
        f"?WOPISrc={wopi_src}"
        f"&closebutton=0&homebutton=0"
        f"&ui_defaults=UIMode%3Dcompact%3BTextSidebar%3Dfalse"
        f"%3BSpreadsheetSidebar%3Dfalse%3BPresentationSidebar%3Dfalse"
    )


def cool_frame(file_id: str, token: str, token_ttl: int) -> dict:
    """What the dashboard needs to open the editor: the host page URL and
    the token it posts there."""
    return {"wopi_url": build_cool_url(file_id), "access_token": token,
            "access_token_ttl": token_ttl}


class WopiUrlRequest(BaseModel):
    file_path: str  # relative to agent dir, e.g. "users/alice/workspace/report.docx" or "workspace/report.docx"
    agent: str
    edit: bool = False
    # "Open the new version": a new document when the file no longer holds
    # the bytes its document was built from (``_fresh_generation``).
    fresh: bool = False


@router.post("/v1/documents/wopi-url")
async def generate_wopi_url(
    req: WopiUrlRequest,
    user: UserContext = Depends(get_current_user),
):
    """Generate a Collabora iframe URL for the dashboard."""
    require_auth(user)

    if not config.COLLABORA_URL:
        # Fail loud: an empty COLLABORA_URL would emit a relative iframe src
        # (`/browser/dist/cool.html?...`), which the SPA catch-all happily
        # returns as the dashboard's index.html — the user sees the platform
        # home page inside the iframe with no error to explain it. Raising
        # 503 here makes the misconfig visible to operators.
        raise HTTPException(
            status_code=503,
            detail="Documents cannot be previewed until an admin sets COLLABORA_URL in config.env and restarts OtoDock.",
        )

    if not user.can_access_agent(req.agent):
        raise HTTPException(status_code=403, detail="No access to agent")
    if len(req.file_path) > PATH_MAX_CHARS:
        raise HTTPException(status_code=400, detail=PATH_TOO_LONG)

    rel_path, permissions = await run_db(_workspace_mint, req, user)
    permissions, over = await asyncio.to_thread(within_one_save, permissions, rel_path)
    file_id = encode_file_id(rel_path)
    # The document of the file's newest push when one was noted, so the
    # workspace tab, the path chips and the chat panes share it (a Collabora
    # save in one is already in the others). ``file_id`` stays the bare id.
    from api.hooks import preview as preview_hook
    generation = preview_hook.pushed_generation(file_id)
    if req.fresh:
        generation = await _fresh_generation(file_id, rel_path, generation)
    token, token_ttl = create_wopi_token(
        rel_path, user.sub, user.name, permissions, req.agent, generation=generation,
        sign_in=_sign_in_of(user),
    )
    return {**cool_frame(encode_wopi_id(rel_path, generation), token, token_ttl),
            "file_id": file_id, "permissions": permissions, **_read_only_over(over)}


def _workspace_mint(req: WopiUrlRequest, user: UserContext) -> tuple[str, str]:
    """``(rel beneath AGENTS_DIR, permissions)`` of a workspace document
    mint: the confinement, the file probe, the read-scope gate and the write
    decision. Filesystem and store reads: run it through ``run_db``; its
    ``HTTPException`` reaches the client unchanged."""
    # Resolve full path. The agent name is a request field too — an admin
    # passes can_access_agent for any string — so confine it to the agents
    # tree before the file path is confined to the agent.
    try:
        agent_root = Path(os.path.realpath(config.get_agent_dir(req.agent)))
        full_path = resolve_under(agent_root / req.file_path, agent_root)
    except PathOutsideRoot as exc:
        raise HTTPException(status_code=403, detail="Path must be within agent workspace or users directory") from exc
    agent_rel = full_path.relative_to(agent_root).as_posix()

    # Security: must be within agent workspace or users directory
    if layout.head_of(agent_rel) not in (layout.WORKSPACE, layout.USERS):
        raise HTTPException(status_code=403, detail="Path must be within agent workspace or users directory")

    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    # Authorized like READING the file, on the RESOLVED path. ``req.edit``
    # is a request, not authority.
    permissions = file_permissions(user, req.agent, agent_rel)

    # Relative path from AGENTS_DIR (for file_id): the agent's own name
    # first, never where its folder resolves.
    try:
        rel_path = safe_fs.rel_under(full_path, config.AGENTS_DIR)
    except OSError:
        rel_path = ""
    if rel_path.split("/", 1)[0] != req.agent:
        raise HTTPException(status_code=403, detail="This agent's folder was moved, so its documents cannot open here.")
    return rel_path, "edit" if req.edit and permissions == "edit" else "view"


class WopiRenewRequest(BaseModel):
    access_token: str


@router.post("/v1/documents/wopi-renew")
async def renew_wopi_pass(
    req: WopiRenewRequest,
    user: UserContext = Depends(get_current_user),
):
    """A new pass for the document a frame holds, from the pass it holds:
    before that pass ends (Collabora's ``App_TokenExpiring``), after
    (``App_TokenExpired``), and for a pass a push made, before its first load.
    It asks what every WOPI call of that pass asks (``document_standing``: the
    chat or the file now, at the person's role now), never the preview row
    or the version's copy a new mint asks for, and reads the old pass up to a
    day past its end (``ended_pass``). It never grants more than that pass
    held: a pass for "edit" the person may now only read is refused, and a
    pass for "view" stays "view". The new pass opens the same document, so a
    pass that names no document generation, which opens none, is not renewed.
    For a document over one save the answer names the bound when the person
    may edit it (``within_one_save``)."""
    u = require_auth(user)
    if not config.COLLABORA_URL:
        raise HTTPException(status_code=503, detail="Documents cannot be previewed until an admin sets COLLABORA_URL.")
    claims = ended_pass(req.access_token)
    if (claims is None or claims.get("user_sub") != u.sub or not claims.get("file_path")
            or type(claims.get("generation")) is not int):
        raise HTTPException(status_code=403, detail="This document cannot be opened with this pass.")
    may = await document_standing(claims)
    if may is None:
        raise HTTPException(status_code=503, detail="The document's access could not be read. Try again.")
    held = "edit" if claims.get("permissions") == "edit" else "view"
    if not may or (held == "edit" and may != "edit"):
        raise HTTPException(status_code=403, detail="You can no longer save changes to this document here.")
    # A document over one save opens to read only at its load, whatever the
    # pass (CheckFileInfo). A pass that names a sign-in belongs to a document
    # opened with it and keeps its word, so the save its file's growth
    # refuses is kept as any refused save is. A push's pass names none and
    # is traded before its first load, so the size judges it as a mint.
    lowered, over = await asyncio.to_thread(within_one_save, may, str(claims["file_path"]))
    if over and not claims.get("sid"):
        held = lowered
    token, token_ttl = create_wopi_token(
        str(claims["file_path"]), u.sub, u.name, held, str(claims.get("agent") or ""),
        display_name=str(claims.get("display_name") or ""), chat_id=str(claims.get("chat_id") or ""),
        generation=claims["generation"], sign_in=_sign_in_of(u),
    )
    return {"access_token": token, "access_token_ttl": token_ttl, "permissions": held,
            **_read_only_over(over)}


def _read_only_over(over: int | None) -> dict:
    """The answer's field for a document that opens to read only because it
    is over what one save carries (``within_one_save``): the bound, which
    the pane names."""
    return {"read_only_over": over} if over else {}


async def _fresh_generation(file_id: str, rel_path: str, generation: int) -> int:
    """The document generation "Open the new version" opens: ``generation``
    while the file still holds the bytes its document was built from (read
    from the store after a restart), else a new one, noted as a write's is
    (``preview.note_next_generation``), so the editor loads the file as it is
    now instead of joining the document that holds the person's edits."""
    from api.hooks import preview as preview_hook
    digest = await asyncio.to_thread(preview_hook.file_digest, config.AGENTS_DIR / rel_path)
    await prime(encode_wopi_id(rel_path, generation))
    if digest and preview_hook.unchanged_since_push(file_id, rel_path, digest):
        return generation
    return preview_hook.note_next_generation(file_id, digest)


def _sign_in_of(u: UserContext) -> tuple[str, int] | None:
    """The ``(id, issue time)`` of the sign-in a request came from, None for
    one that came from none (an API key, the master key)."""
    return (u.sign_in_id, u.sign_in_iat) if u.sign_in_id else None


@router.get("/v1/documents/snapshot-wopi-url")
async def generate_snapshot_wopi_url(
    chat_id: str = Query(...),
    snapshot_id: str = Query(...),
    user: UserContext = Depends(get_current_user),
):
    """Mint a VIEW-only Collabora URL for a version-pinned preview snapshot.

    Called by the document pane for each load of a version, never
    persisted. Access is gated on the requester's CHAT access (the snapshot
    belongs to the chat's preview history, not to any workspace path), and
    the snapshot must still be referenced by a non-dismissed preview event.
    404 (pruned/unknown snapshot) returns the pane to the live file with a
    note."""
    u = require_auth(user)

    if not config.COLLABORA_URL:
        raise HTTPException(
            status_code=503,
            detail="Documents cannot be previewed until an admin sets COLLABORA_URL.",
        )

    chat, event, owner = await run_db(snapshot_document, u, chat_id, snapshot_id)
    rel_path = snapshot_rel_path(owner, snapshot_id)
    token, token_ttl = create_wopi_token(
        rel_path, u.sub, u.name, "view", chat.get("agent") or "",
        display_name=event.get("filename") or "document", sign_in=_sign_in_of(u),
    )
    file_id = encode_file_id(rel_path)
    return cool_frame(file_id, token, token_ttl)


def _page_chat_ids(chat_id: str) -> list[str]:
    """The chats whose rows a chat's page shows, oldest round first: the
    chat itself and, for a task run's chat, the chats of the other runs on
    its session (each round of a multi-turn run has its own ``task-`` chat,
    and the page shows them all, as the resume reads them). The page's own
    chat passed the gate; its rounds ride it. Store reads."""
    from core.session import session_kind
    if not session_kind.is_task_chat_id(chat_id):
        return [chat_id]
    from storage import database as task_store
    run = task_store.get_run(session_kind.run_id_of_chat(chat_id))
    if not run or not run.get("session_id"):
        return [chat_id]
    runs = task_store.list_runs(limit=50, session_id=run["session_id"])
    runs.sort(key=lambda r: r.get("started_at") or "")
    out: list[str] = []
    for r in runs:
        cid = r.get("chat_id")
        if cid and cid not in out:
            out.append(cid)
    if chat_id not in out:
        out.append(chat_id)
    return out


def snapshot_document(u: UserContext, chat_id: str, snapshot_id: str) -> tuple[dict, dict, str]:
    """``(chat, preview event, the event's chat id)`` of a snapshot mint: the
    chat gate, the live event that references the snapshot in any chat the
    page shows and the snapshot file's presence under that chat. Store reads
    and a path probe: run it through ``run_db``; its ``HTTPException``
    reaches the client unchanged."""
    chat = _chat_for_mint(u, chat_id)
    from services.media import preview_snapshots
    from storage import database as task_store
    for owner in _page_chat_ids(chat_id):
        event = task_store.get_preview_event_by_snapshot(owner, snapshot_id)
        if event is None:
            continue
        if preview_snapshots.snapshot_path(owner, snapshot_id) is None:
            break
        return chat, event, owner
    raise HTTPException(status_code=404, detail="Snapshot not found")


@router.get("/v1/documents/preview-wopi-url")
async def generate_preview_wopi_url(
    chat_id: str = Query(...),
    file_id: str = Query(...),
    fresh: bool = Query(False),
    user: UserContext = Depends(get_current_user),
):
    """Mint a token for the live file in a chat's document pane.

    A stored preview row carries no token, so the pane calls this for each
    load of the live file unless a push of it under 15 minutes old is in
    memory; the returned URL is never persisted. Access
    mirrors snapshot-wopi-url: the requester's CHAT access plus a live
    (non-dismissed) preview event for this file_id. Write capability is
    recomputed for the REQUESTER — same rules as the push-time mint: workspace
    files go through the agent-tree write matrix; a host-cache mirror (a file
    on the remote machine's own disk) is editable only within the chat's own
    session, by that session's person with a write-capable role
    (``live_permissions``). 404 tells the pane to use a pushed token naming
    the requester when it has one, else that the file is gone."""
    u = require_auth(user)

    if not config.COLLABORA_URL:
        raise HTTPException(
            status_code=503,
            detail="Documents cannot be previewed until an admin sets COLLABORA_URL.",
        )

    rel_path, permissions, agent, owner, row_generation = await run_db(
        _preview_mint, u, chat_id, file_id)
    permissions, over = await asyncio.to_thread(within_one_save, permissions, rel_path)
    from api.hooks import preview as preview_hook
    generation = preview_hook.mint_generation(file_id, row_generation)
    if fresh:
        generation = await _fresh_generation(file_id, rel_path, generation)
    # The frame opens the document of the file's newest push, and the token
    # that document alone.
    token, token_ttl = create_wopi_token(rel_path, u.sub, u.name, permissions, agent,
                                         chat_id=owner, generation=generation, sign_in=_sign_in_of(u))
    return {**cool_frame(encode_wopi_id(rel_path, generation), token, token_ttl),
            "permissions": permissions, **_read_only_over(over)}


def _preview_mint(u: UserContext, chat_id: str, file_id: str) -> tuple[str, str, str, str, int]:
    """``(rel beneath AGENTS_DIR, permissions, agent claim, chat claim, the
    newest push generation)`` of a live preview mint: the chat gate, the
    live event in a chat the page shows (the chat claim is the newest round
    holding one, where a save refreshes the file's newest version), the
    path confinement and file probe, and the requester's write decision.
    The generation is the document generation the newest row's push opened
    (its stored URL's WOPISrc, else its push time): the route prefers the
    one the hook noted (``preview.mint_generation``, on the loop). Store
    reads and path probes: run it through ``run_db``; its ``HTTPException``
    reaches the client unchanged."""
    chat, owner, event, rel_path, _full_path = live_document(u, chat_id, file_id)
    generation = _row_document_generation(event)

    agent = chat.get("agent") or ""
    # A meeting participant's preview sits in the participant's tree: the
    # claim names the tree the path is in (the role is still the requester's
    # on that agent), so the token says what it covers.
    _first = rel_path.partition("/")[0]
    if _first != agent and _first != HOST_CACHE_SEGMENT and config.is_safe_agent_name(_first):
        agent = _first
    return rel_path, chat_document_permissions(u, chat, agent, rel_path), agent, owner, generation


def live_document(u: UserContext, chat_id: str, file_id: str) -> tuple[dict, str, dict, str, Path]:
    """``(chat, the event's chat id, the live preview event, rel beneath
    AGENTS_DIR, its resolved path)`` of a file the chat's pane holds: the
    chat gate, the newest live event of ``file_id`` in a chat the page
    shows, the path confined beneath ``AGENTS_DIR`` and a regular file.
    The live mint and the pane's downloads ask the same proof. Store reads
    and path probes: run it through ``run_db``; its ``HTTPException``
    reaches the client unchanged."""
    chat = _chat_for_mint(u, chat_id)
    from storage import database as task_store
    owner, event = None, None
    for c in reversed(_page_chat_ids(chat_id)):
        event = task_store.get_preview_event_by_file(c, file_id)
        if event is not None:
            owner = c
            break
    if owner is None or event is None:
        raise HTTPException(status_code=404, detail="Preview not found")
    try:
        rel_path = decode_file_id(file_id)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=404, detail="Preview not found") from exc
    # Preview events only ever reference agent-tree files; the snapshot
    # namespace has its own endpoint (with snapshot-specific display naming).
    if rel_path.startswith(_SNAPSHOT_NS + "/"):
        raise HTTPException(status_code=404, detail="Preview not found")
    full_path = (config.AGENTS_DIR / rel_path).resolve()
    if not _path_under(full_path, config.AGENTS_DIR.resolve()):
        raise HTTPException(status_code=403, detail="Path traversal blocked")
    if not full_path.is_file():
        raise HTTPException(status_code=404, detail="Preview not found")
    return chat, owner, event, rel_path, full_path


def _row_document_generation(event: dict) -> int:
    """The document generation a stored push opened: the one its URL's
    WOPISrc carries, else its push time (a row from before 1.7.1)."""
    try:
        src = urllib.parse.parse_qs(urllib.parse.urlparse(event.get("wopi_url") or "").query)
        return decode_wopi_id(src["WOPISrc"][0].rsplit("/", 1)[-1])[1] or int(event.get("generation") or 0)
    except (KeyError, IndexError, ValueError):
        return int(event.get("generation") or 0)


@router.get("/v1/documents/chat-documents")
async def list_chat_documents(
    chat_id: str = Query(...),
    user: UserContext = Depends(get_current_user),
):
    """The documents pushed into a chat, for its document pane: each file
    with its newest push's name and download link, and its versions newest
    first (``version`` = the push's 1-based position among the file's
    pushes, ``turn`` = the person's messages up to it, ``generation`` = the
    push time in ms, ``available`` = the version's copy still exists), and
    ``downloads``, the conversions the pane's menu offers for it
    (``document_downloads.targets_for``). Gated like the mints: the requester's chat access. No WOPI URL and no
    token: the pane mints those per file and per version."""
    u = require_auth(user)
    return {"documents": await run_db(_chat_documents, u, chat_id)}


def _chat_documents(u: UserContext, chat_id: str) -> list[dict]:
    """The listing of ``list_chat_documents``. Store reads and snapshot
    stats: run it through ``run_db``; its ``HTTPException`` reaches the
    client unchanged."""
    _chat_for_mint(u, chat_id)
    from api.media.document_downloads import targets_for
    from services.media import preview_snapshots
    from storage import database as task_store
    by_file: dict[str, dict] = {}
    for row in task_store.get_chat_preview_listing_rows(_page_chat_ids(chat_id)):
        data = row["data"]
        file_id = data.get("file_id") or ""
        if not file_id:
            continue
        doc = by_file.setdefault(file_id, {"file_id": file_id, "versions": []})
        doc["filename"] = data.get("filename") or ""
        doc["download_url"] = data.get("download_url") or ""
        doc["downloads"] = list(targets_for(doc["filename"]))
        doc["generation"] = row["generation"]
        snapshot_id = data.get("snapshot_id") or ""
        doc["versions"].append({
            "snapshot_id": snapshot_id,
            "message_id": row["id"],
            "version": len(doc["versions"]) + 1,
            "generation": row["generation"],
            "turn": row["turn"],
            "available": bool(snapshot_id)
            and preview_snapshots.snapshot_path(row["chat_id"], snapshot_id) is not None,
        })
    for doc in by_file.values():
        doc["versions"].reverse()
    return sorted(by_file.values(), key=lambda d: d["generation"], reverse=True)

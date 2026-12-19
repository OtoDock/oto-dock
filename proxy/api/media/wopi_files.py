"""The WOPI routes Collabora calls for an open document: CheckFileInfo,
GetFile, PutFile with its save check, and the locks (``api.media.wopi``)."""

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import time
import urllib.parse
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse

import config
from api.media import wopi_proof
from api.media.media import FdFileResponse
from api.media.wopi_access import (
    _get_lock,
    _open_wopi_regular,
    _remove_lock,
    _set_lock,
    _Unreadable,
    _wopi_claims,
    _wopi_path_of,
    ended_pass,
    is_exit_save,
    over_one_save,
    request_wopi_token,
    router,
    validate_wopi_token,
)
from api.media.wopi_bases import (
    _PAST_CAP,
    _SNAPSHOT_NS,
    _Answer,
    _built_from,
    _conflict,
    _doc_base,
    _note_doc_base,
    _note_saved_base,
    _sha256_fd,
    _stable_last_modified,
    encode_file_id,
    persist,
    prime,
)
from services.infra import safe_fs
from services.infra.path_confinement import PathOutsideRoot, normalize_rel_path
from services.media.media_pipeline import HOST_CACHE_SEGMENT
from storage.pg import run_db

logger = logging.getLogger("otodock")


def _post_message_origin() -> str:
    """Origin Collabora targets when posting status (e.g. ``Doc_ModifiedStatus``)
    to the embedding dashboard frame — the WOPI ``PostMessageOrigin`` field.

    Returns the ``scheme://host[:port]`` of the dashboard's public URL so the
    dashboard can read the doc's modified state for the reload dirty-guard.
    Falls back to ``"*"`` only if ``DASHBOARD_PUBLIC_URL`` is unconfigured."""
    raw = (getattr(config, "DASHBOARD_PUBLIC_URL", "") or "").strip()
    if raw:
        with contextlib.suppress(ValueError):
            p = urllib.parse.urlparse(raw)
            if p.scheme and p.netloc:
                return f"{p.scheme}://{p.netloc}"
    return "*"


def _current_answer(file_id: str, claims: dict) -> _Answer | None:
    """The answer, stat and hash of the file a token names as it is now,
    None when it is gone; ``_Unreadable`` when it is there but could not be
    read. Blocking: a worker-thread call."""
    try:
        fd, st, _name = _open_wopi_regular(file_id, claims, unreadable=_Unreadable)
    except HTTPException:
        return None
    try:
        text, digest = _stable_last_modified(file_id, fd, st)
        return text, st, digest
    finally:
        os.close(fd)


def _saved_answer(file_id: str, claims: dict) -> _Answer | None:
    """The file's answer after a save, None when it cannot be read.
    Blocking: a worker-thread call."""
    try:
        return _current_answer(file_id, claims)
    except _Unreadable:
        return None


def _put_file_answer(saved: _Answer | None) -> Response:
    """PutFile's 200 carries the saved file's ``LastModifiedTime`` (without
    it Collabora logs a warning on every save), the text CheckFileInfo
    answers for the same bytes. A file gone between the write and the stat
    answers a plain 200, the save already happened (Collabora then stops
    sending the timestamp for that session)."""
    if saved is None:
        return Response(status_code=200)
    return JSONResponse({"LastModifiedTime": saved[0]})


def _refresh_version(claims: dict, file_id: str, body: bytes, digest: str | None,
                     saved: _Answer | None, before: _Answer | None) -> None:
    """After a save that passed the check with a token from a chat's
    document pane: queue the refresh of the file's newest version in that
    chat (``preview_snapshots.refresh_newest``) on the chat's writer lane,
    after the turn rows already queued there. A save that names no time
    (the caller passes no ``before``) refreshes nothing, so the agent's
    delivery stays its version; so does a save another write replaced
    before the stat."""
    chat_id = claims.get("chat_id") or ""
    if not chat_id or before is None or saved is None or saved[1].st_size != len(body):
        return
    if digest is not None and saved[2] is not None and saved[2] != digest:
        return
    import functools

    from core.events import chat_writer, stream_pump
    from services.media import preview_snapshots
    chat_writer.submit(chat_id, functools.partial(
        preview_snapshots.refresh_newest, chat_id, file_id,
        stream_pump.pending_preview_snapshot(chat_id, file_id), body,
        saved[1].st_mtime_ns, (before[1].st_size, before[1].st_mtime_ns, before[2]),
    ), label="preview_version_refresh")


def _file_info(file_id: str, claims: dict) -> tuple[os.stat_result, str, str]:
    """``(stat, name, LastModifiedTime)`` for CheckFileInfo, from the checked
    descriptor. Blocking: a worker-thread call."""
    fd, st, name = _open_wopi_regular(file_id, claims)
    try:
        return st, name, _stable_last_modified(file_id, fd, st)[0]
    finally:
        os.close(fd)


def _open_for_get(file_id: str, claims: dict) -> tuple[int, os.stat_result]:
    """The checked descriptor GetFile streams, with the bytes it holds noted
    as the document's base (hashed from the same descriptor, so a write
    landing meanwhile is not mistaken for them). Blocking: a worker-thread
    call."""
    fd, st, _name = _open_wopi_regular(file_id, claims)
    try:
        digest = _stable_last_modified(file_id, fd, st)[1]
        _note_doc_base(file_id, digest if digest is not None else _PAST_CAP, (st.st_size, st.st_mtime_ns))
    except BaseException:
        os.close(fd)
        raise
    return fd, st


@router.get("/wopi/files/{file_id}")
async def wopi_check_file_info(
    request: Request,
    file_id: str,
    access_token: str = Query(""),
):
    """WOPI CheckFileInfo — returns file metadata for Collabora."""
    claims = await _wopi_claims(request, access_token)
    _wopi_path_of(file_id, claims)
    await prime(file_id)
    try:
        st, name, last_modified = await asyncio.to_thread(_file_info, file_id, claims)
    finally:
        await persist(file_id, str(claims.get("agent") or ""))

    can_write = claims.get("permissions") == "edit" and not over_one_save(st.st_size)

    return {
        # Snapshot tokens carry display_name (opaque on-disk id, no
        # extension) — Collabora picks its renderer from this extension.
        "BaseFileName": claims.get("display_name") or name,
        "Size": st.st_size,
        "OwnerId": claims.get("user_sub", ""),
        "UserId": claims.get("user_sub", ""),
        "UserFriendlyName": claims.get("user_name", "User"),
        "UserCanWrite": can_write,
        "UserCanNotWriteRelative": True,
        "SupportsLocks": True,
        "SupportsUpdate": can_write,
        "LastModifiedTime": last_modified,
        # Co-edit presence: show co-editors' names/cursors and their
        # join/leave messages so two users editing the same doc see each other.
        "HideUserList": "false",
        "DisableInactiveMessages": "false",
        "HidePrintOption": True,
        # Enable Collabora→host postMessage so the dashboard can read the doc's
        # modified state and only auto-reload on an external change when there
        # are no unsaved edits (dirty-guard).
        "PostMessageOrigin": _post_message_origin(),
    }


@router.get("/wopi/files/{file_id}/contents")
async def wopi_get_file(
    request: Request,
    file_id: str,
    access_token: str = Query(""),
):
    """WOPI GetFile — returns raw file bytes."""
    claims = await _wopi_claims(request, access_token)
    _wopi_path_of(file_id, claims)
    await prime(file_id)
    try:
        fd, st = await asyncio.to_thread(_open_for_get, file_id, claims)
    finally:
        await persist(file_id, str(claims.get("agent") or ""))
    _new_sitting(file_id)
    # Streamed from the checked descriptor: Collabora re-fetches on every
    # retry, and holding a large document (a 536MB preview, once) fully in
    # proxy memory per fetch is what a range-capable FileResponse exists to
    # avoid.
    try:
        return FdFileResponse(
            fd, st,
            media_type="application/octet-stream",
            headers={"X-WOPI-ItemVersion": str(int(st.st_mtime))},
        )
    except BaseException:
        os.close(fd)
        raise


@router.post("/wopi/files/{file_id}/contents")
async def wopi_put_file(
    request: Request,
    file_id: str,
    access_token: str = Query(""),
):
    """WOPI PutFile: saves file from Collabora (user editing).

    The signed ``file_path`` is the binding (the mint resolved and authorized
    it): it must name an agent tree file (``<agent>/<canonical rel>``) or a
    host-cache mirror (``.remote-host-cache/<session>/<digest>/<name>``), and
    every write below opens that rel beneath ``AGENTS_DIR`` through
    ``safe_fs`` in a worker thread, no component followed; a token whose path
    fits neither shape is refused, never written. The document's base and
    answered time are read from the store first when memory has none, and
    what the save changed of them is written there after."""
    closing = is_exit_save(request)
    try:
        claims = await _wopi_claims(request, access_token)
    except HTTPException:
        if closing:
            await _keep_unsaved(request, file_id, access_token, closing=True)
        raise
    _wopi_path_of(file_id, claims)
    await prime(file_id)
    try:
        answer = await _put_file(request, file_id, claims)
    except Exception:
        if closing:
            await _keep_unsaved(request, file_id, access_token, closing=True)
        raise
    finally:
        await persist(file_id, str(claims.get("agent") or ""))
    refused = _refused_as_changed(answer)
    kept = False
    if refused or (closing and not 200 <= answer.status_code < 300):
        kept = await _keep_unsaved(request, file_id, access_token, closing=closing)
    if refused and not closing:
        await _tell_refused(file_id, claims, getattr(request.state, "refused_why", "changed"), kept)
    elif answer.status_code == 200:
        await _tell_saved(file_id, claims)
    return answer


@dataclass
class _Run:
    """One person's refused saves of one document, from the first refusal until
    a save lands or the document closes: the hash of the version the bin holds
    of it, the entry this run kept it in (empty when the bin held those bytes
    already), and what the person was told last, and when. The editor's fetch
    of the file ends the first two (``_new_sitting``)."""
    kept_hash: str = ""
    entry_id: str = ""
    told: tuple[str, bool] | None = None
    told_at: float = 0.0


# Per (document, person): a view retries its refused save every few seconds
# while its dialog is open.
_runs: OrderedDict[tuple[str, str], _Run] = OrderedDict()
_RUNS_MAX = 4096
_TELL_AGAIN_S = 60.0


def _new_sitting(file_id: str) -> None:
    """The editor loaded the document anew from the file (Discard, a reopened
    tab): the copy each person's run kept stays in the bin, and a version
    refused from now on is kept beside it. What each person was told stays, so
    a save that lands still takes the bar away, and a refusal is told at once."""
    for (doc, _sub), run in _runs.items():
        if doc == file_id:
            run.kept_hash, run.entry_id, run.told_at = "", "", 0.0


def _run(file_id: str, sub: str) -> _Run:
    run = _runs.get((file_id, sub))
    if run is None:
        run = _runs[(file_id, sub)] = _Run()
    _runs.move_to_end((file_id, sub))
    while len(_runs) > _RUNS_MAX:
        _runs.popitem(last=False)
    return run


async def _tell_refused(file_id: str, claims: dict, why: str, kept: bool) -> None:
    """The person whose open editor's save was refused learns it on their own
    pages (``document_refused``): why, and whether the bin holds that version.
    Told again when either changes, else at most once a minute: the pane's bar
    says it and offers the new version."""
    sub = str(claims.get("user_sub") or "")
    if not sub:
        return
    run = _run(file_id, sub)
    now = time.monotonic()
    if run.told == (why, kept) and now - run.told_at < _TELL_AGAIN_S:
        return
    run.told, run.told_at = (why, kept), now
    rel = _wopi_path_of(file_id, claims)
    agent_slug, _, tree_rel = rel.partition("/")
    from services.notifications import file_updates
    await file_updates.tell_refused_save(
        sub, file_id=encode_file_id(rel), wopi_id=file_id, why=why, kept=kept,
        agent_slug="" if agent_slug == HOST_CACHE_SEGMENT else agent_slug,
        rel_path="" if agent_slug == HOST_CACHE_SEGMENT else tree_rel,
    )


async def _tell_saved(file_id: str, claims: dict) -> None:
    """A save of a document landed: its person's run of refusals ends, and
    when they were told of one (the editor's Overwrite landed),
    ``document_refused`` with ``why`` "saved" takes the pane's bar away. The
    copy the run kept stays in the bin."""
    sub = str(claims.get("user_sub") or "")
    run = _runs.pop((file_id, sub), None)
    if run is None or run.told is None:
        return
    rel = _wopi_path_of(file_id, claims)
    agent_slug, _, tree_rel = rel.partition("/")
    from services.notifications import file_updates
    await file_updates.tell_refused_save(
        sub, file_id=encode_file_id(rel), wopi_id=file_id, why="saved",
        agent_slug="" if agent_slug == HOST_CACHE_SEGMENT else agent_slug,
        rel_path="" if agent_slug == HOST_CACHE_SEGMENT else tree_rel,
    )


# A keep of the computer's version that left no room: the save is refused.
_NO_ROOM = object()


async def _keep_replaced_host_copy(rel: str, base: str | None, claims: dict, held: object) -> object:
    """The editor's Overwrite of a document on a computer: the hash of the
    version the push must expect, the cache's bytes now, kept in the Recover
    bin under the person's own folder first when they are not the document's
    ``base`` (or none is known); None for no cache file; ``_NO_ROOM`` when the
    bin did not keep them, or no person's folder can."""
    from core import layout
    from core.remote.sync import keep, told
    from storage import database as _db
    try:
        cached = await asyncio.to_thread(_cache_hash, rel)
    except OSError:
        return None
    if cached is None or cached == base:
        return cached
    username = await run_db(_db.get_username_by_sub, str(claims.get("user_sub") or "")) or ""
    name = rel.rsplit("/", 1)[-1]
    if not username:
        # Only a person's own folder may hold another computer's version.
        logger.info("WOPI PutFile refused: %s, no folder of its person keeps the computer's version", name)
        return _NO_ROOM
    copy = await keep.keep_host_save(str(claims.get("agent") or ""),
                                     f"{layout.USERS}/{username}/{layout.WORKSPACE}/{name}", rel,
                                     notice=told.notice(told.OVERWRITTEN, "platform", username, ""),
                                     held=held)  # type: ignore[arg-type]  # a keep.Held, typed loosely here
    if not copy.may_replace:
        logger.info("WOPI PutFile refused: %s, the Recover bin did not keep the computer's version (%s)",
                    name, copy.kept.value)
        return _NO_ROOM
    return cached


def _cache_hash(rel: str) -> str | None:
    """The sha256 of the host cache's file at ``rel`` (no link followed),
    None when there is none. Blocking: a worker-thread call."""
    try:
        fd, _st = safe_fs.open_regular_for_read(config.AGENTS_DIR, rel)
    except FileNotFoundError:
        return None
    try:
        return _sha256_fd(fd)
    finally:
        os.close(fd)


def _refused_as_changed(answer: Response) -> bool:
    """A save answered Collabora's "changed in storage" (409, 1010)."""
    if answer.status_code != 409 or not getattr(answer, "body", b""):
        return False
    try:
        return json.loads(bytes(answer.body)).get("COOLStatusCode") == 1010
    except (ValueError, AttributeError):
        return False


async def _keep_unsaved(request: Request, file_id: str, access_token: str, *, closing: bool) -> bool:
    """A save no one can answer, kept: the closing view's last save that was
    not answered 2xx, or a save refused as changed while the editor is open.
    Its bytes go to the Recover bin under the pass's own person's folder,
    ``Not saved/<name>``, making room as that person's own work does, and the
    person is told (``told.NOT_SAVED``). Bytes equal to the version this
    document's run kept last keep nothing more (Collabora retries a refused
    save). A newer version takes the older one's place, once it is in the bin:
    a run holds one copy. Only for a pass the platform signed for "edit", at
    most a day past its end, from the platform's Collabora (its proof, checked
    before any byte is read; without one, the switch's unsigned call, only
    while the pass is good), for a person with a username: anything else keeps
    nothing. True when the bin holds these bytes."""
    from core import layout
    from core.remote.remote_file_flow import NOT_SAVED_FOLDER
    from core.remote.sync import keep, told
    from storage import database as _db
    token = request_wopi_token(request, access_token)
    claims = ended_pass(token)
    if claims is None or claims.get("permissions") != "edit":
        return False
    sub, agent = str(claims.get("user_sub") or ""), str(claims.get("agent") or "")
    try:
        rel = _wopi_path_of(file_id, claims)
    except HTTPException:
        return False
    if not sub or rel.startswith(_SNAPSHOT_NS + "/") or not config.is_safe_agent_name(agent):
        return False
    if getattr(request.state, "wopi_proven", None) != token:
        proof = wopi_proof.read_headers(request)
        if proof is None and validate_wopi_token(token) is None:
            return False
        try:
            await wopi_proof.check(request, token, proof)
        except HTTPException:
            return False
    username = await run_db(_db.get_username_by_sub, sub)
    if not username:
        return False
    try:
        body = await request.body()
    except Exception:  # noqa: BLE001  # a body that did not arrive whole keeps nothing
        return False
    digest = await asyncio.to_thread(lambda: hashlib.sha256(body).hexdigest())
    run = _runs.get((file_id, sub))
    held = run is not None and run.kept_hash == digest
    if not held:
        name = rel.rsplit("/", 1)[-1]
        copy = await keep.keep_bytes(
            agent, f"{layout.USERS}/{username}/{layout.WORKSPACE}/{NOT_SAVED_FOLDER}/{name}", body, "conflict",
            notice=told.notice(told.NOT_SAVED, "platform", username, ""), room=keep.Room.EVICT,
        )
        logger.info("WOPI PutFile: %s was not saved, kept in the Recover bin: %s", name, copy.kept.value)
        held = copy.kept in (keep.Kept.KEPT, keep.Kept.ALREADY)
        if held:
            run = _run(file_id, sub)
            older, run.kept_hash = run.entry_id, digest
            run.entry_id = str((copy.entry or {}).get("entry_id") or "")
            if older and older != run.entry_id:
                await keep.let_go(older)
    if closing:
        _runs.pop((file_id, sub), None)
    return held


async def _put_file(request: Request, file_id: str, claims: dict) -> Response:
    """``wopi_put_file`` past its pass and its document's prime."""
    rel = _wopi_path_of(file_id, claims)
    # The lock, the answered time and the document's base are this
    # document's (the raw id, one per generation). The version a save
    # refreshes is the chat's file (the bare id).
    bare_id = encode_file_id(rel)

    if claims.get("permissions") != "edit":
        raise HTTPException(status_code=403, detail="Write permission required")
    # Snapshots are immutable history; tokens for them are minted view-only,
    # but refuse writes on the namespace itself as defence in depth.
    if rel.startswith(_SNAPSHOT_NS + "/"):
        raise HTTPException(status_code=403, detail="Snapshots are read-only")
    agent_slug, _, tree_rel = rel.partition("/")
    try:
        if not tree_rel or normalize_rel_path(tree_rel) != tree_rel:
            raise PathOutsideRoot(rel)
        if agent_slug != HOST_CACHE_SEGMENT and not config.is_safe_agent_name(agent_slug):
            raise PathOutsideRoot(rel)
    except PathOutsideRoot as err:
        raise HTTPException(status_code=403, detail="Token/file mismatch") from err

    # Check lock (if locked by someone else, reject)
    lock_header = request.headers.get("X-WOPI-Lock", "")
    current_lock = _get_lock(file_id)
    if current_lock and lock_header != current_lock:
        return Response(
            status_code=409,
            headers={"X-WOPI-Lock": current_lock},
        )

    body = await request.body()
    name = rel.rsplit("/", 1)[-1]
    # Collabora sends back the LastModifiedTime it saw last; a forced
    # overwrite after a refusal comes without it and saves as before.
    timestamp = request.headers.get("X-COOL-WOPI-Timestamp")

    before: _Answer | None = None
    if agent_slug == HOST_CACHE_SEGMENT:
        # The save expects the bytes this document was built from on the
        # computer, hashed at any size: none known (a restart, an eviction)
        # and nothing tells the copy there from an edit made since, so it is
        # refused as changed.
        request.state.refused_why = "computer"
        base = _doc_base(file_id)
        if timestamp is None:
            # The editor's Overwrite (or a session that lost its times): the
            # version the cache holds (the computer's, which a refusal pulled)
            # is kept first when it is not the bytes this document was built
            # from, or none are known, and the push expects exactly it. The
            # copy stands only once the push replaced that version there.
            from core.remote.sync import keep
            async with keep.Held() as held:
                expect = await _keep_replaced_host_copy(rel, base, claims, held)
                if expect is _NO_ROOM:
                    request.state.refused_why = "no_room"
                    return JSONResponse({"COOLStatusCode": 1010}, status_code=409)
                answer = await _save_host_copy(request, file_id, claims, rel, body, name, timestamp,
                                               expect if isinstance(expect, str) else base, before)
                if answer.status_code == 200:
                    held.gone()
                return answer
        return await _save_host_copy(request, file_id, claims, rel, body, name, timestamp, base, before)


    # Persist + propagate. ``propagate_write`` does the authoritative
    # atomic write to the platform agent tree under the global
    # per-(agent, rel_path) lock, so a concurrent satellite / file-tools write
    # can't interleave, and fans the platform copy out to every machine
    # running a live session of this agent after the save has answered (a
    # stalled machine must not hold Collabora's upload).
    # Collabora already live-merged concurrent human editors, so ``body`` IS the
    # merged result → no conflict capture (see propagate_write). agent_slug +
    # agent-tree rel come from the token's AGENTS_DIR-relative file_path
    # ("<agent>/workspace/..." or "<agent>/users/{u}/...").
    from services.remote import workspace_fanout
    from storage import database as _db
    _sub = claims.get("user_sub", "")
    _writer = await run_db(_db.get_username_by_sub, _sub) if _sub else None
    refusal: list[Response] = []
    request.state.refused_why = "changed"

    # The comparison runs inside propagate_write's path lock, the lock every
    # platform write of the file takes: a write in flight lands before it,
    # and one queued during it lands after this save (never between the check
    # and the write). A save that names no time (the editor's Overwrite)
    # replaces bytes its document was not built from only once they are kept
    # in the Recover bin, under the same lock.
    async def _save_check() -> bool:
        nonlocal before
        try:
            before = await asyncio.to_thread(_current_answer, file_id, claims)
        except _Unreadable:
            return True  # not comparable: the save goes on (logged above)
        if timestamp is None:
            if before is None or _built_from(file_id, before):
                return True
            from core.remote.sync import told
            copy = await keep.keep_platform_copy(
                agent_slug, tree_rel, "conflict", held=overwritten,
                notice=told.notice(told.OVERWRITTEN, "platform", _writer or "", ""))
            if copy.may_replace:
                return True
            logger.info("WOPI PutFile refused: %s, the Recover bin did not keep the version it replaces (%s)",
                        name, copy.kept.value)
            request.state.refused_why = "no_room"
            refusal.append(JSONResponse({"COOLStatusCode": 1010}, status_code=409))
            return False
        refused = _conflict(file_id, timestamp, before, request, rel)
        if refused is not None:
            refusal.append(refused)
            return False
        return True
    precheck: Callable[[], Awaitable[bool]] = _save_check
    from core.remote.sync import keep
    # The version an Overwrite replaces stands in the bin once the save wrote.
    async with keep.Held() as overwritten:
        if await workspace_fanout.propagate_write(
            agent_slug, tree_rel, body, exclude_machine_id=None, writer=_writer,
            precheck=precheck,
        ):
            overwritten.gone()
    if refusal:
        return refusal[0]
    digest = await asyncio.to_thread(_note_saved_base, file_id, body)
    # Tell OTHER users' dashboards the file changed so an open
    # preview / workspace tree refreshes. source="collabora": a peer with the
    # SAME doc open in Collabora is already live-merged (won't force-reload);
    # a non-Collabora view still refreshes. Exclude the saving person (the
    # token's user_sub; a push of a turn with no person carries no token
    # since 1.9.0).
    from services.notifications import notification_manager
    await notification_manager.broadcast_file_updated(
        agent_slug, tree_rel, source="collabora",
        exclude_user_sub=claims.get("user_sub", "") or "",
    )
    logger.info(
        "WOPI PutFile: %s (%d bytes) by %s",
        name, len(body), claims.get("user_name"),
    )

    saved = await asyncio.to_thread(_saved_answer, file_id, claims)
    _note_past_cap_stat(file_id, digest, saved)
    _refresh_version(claims, bare_id, body, digest, saved, before if timestamp is not None else None)
    return _put_file_answer(saved)


async def _save_host_copy(request: Request, file_id: str, claims: dict, rel: str, body: bytes, name: str,
                          timestamp: str | None, base: str | None, before: _Answer | None) -> Response:
    """A save of a document on a computer: the cache written, then pushed back
    to the computer expecting ``base`` (the bytes the document was built from,
    or the computer's version the editor's Overwrite replaces)."""
    from core.remote import remote_file_flow
    session_id = rel.split("/")[1]
    bare_id = encode_file_id(rel)
    if base is None:
        logger.info("WOPI PutFile refused: %s, its document's own bytes are not known", name)
        request.state.refused_why = "unknown"
        # Discard opens the computer's version: the cache takes it first.
        await remote_file_flow.refresh_host_cache(session_id, str(config.AGENTS_DIR / rel))
        return JSONResponse({"COOLStatusCode": 1010}, status_code=409)
    if timestamp is not None:
        # Compared with the cache copy the save replaces; an edit made
        # on the machine since the last pull is not seen here.
        try:
            before = await asyncio.to_thread(_current_answer, file_id, claims)
        except _Unreadable:
            pass  # not comparable: the save goes on (logged above)
        else:
            refused = _conflict(file_id, timestamp, before, request, rel)
            if refused is not None:
                return refused
    # Host-cache doc: the platform copy is a MIRROR of a file on the
    # session's own machine (Desktop/Downloads pulled through the lazy
    # cache). Persist the cache copy atomically, then push the bytes back
    # to the REAL file via the pull's record of (machine, abs_path) — the
    # satellite's host write policy is the authoritative gate there. If
    # the machine refuses or is offline, FAIL the save (Collabora shows
    # a save error) instead of letting cache and reality silently
    # diverge. Never routed through propagate_write: host files have no
    # agent-tree fan-out.
    try:
        prev = await asyncio.to_thread(_host_cache_write, rel, body)
    except OSError as exc:
        logger.warning("WOPI PutFile (host-cache) refused for %s: %s", rel, type(exc).__name__)
        raise HTTPException(status_code=403, detail="Token/file mismatch") from exc
    answer: dict = {}
    ok = await remote_file_flow.push_back_host_path(
        session_id, str(config.AGENTS_DIR / rel), pane=True, base=f"sha256:{base}", refused_out=answer)
    if not ok:
        # The cache MIRRORS the machine — a failed push must not leave
        # diverged bytes that later reads would serve as truth. Restore
        # the pre-save content (best-effort, reading nothing: the body is
        # what it replaces) and fail the save.
        if prev is not None:
            with contextlib.suppress(OSError):
                await asyncio.to_thread(safe_fs.atomic_write_beneath, config.AGENTS_DIR, rel, prev)
        if answer.get("changed"):
            # The computer's copy changed since the document was opened:
            # Collabora's own "changed in storage" dialog, whose Discard
            # opens the computer's version, so the cache takes it first.
            logger.info("WOPI PutFile refused for %s: %s", name, remote_file_flow.HOST_SAVE_REFUSED)
            await remote_file_flow.refresh_host_cache(session_id, str(config.AGENTS_DIR / rel))
            return JSONResponse({"COOLStatusCode": 1010}, status_code=409)
        raise HTTPException(
            status_code=500,
            detail="Could not write the file back to the remote machine "
                   "(offline or refused) — the save was not applied there.",
        )
    logger.info(
        "WOPI PutFile (host-cache → machine): %s (%d bytes) by %s",
        name, len(body), claims.get("user_name"),
    )
    digest = await asyncio.to_thread(_note_saved_base, file_id, body)
    saved = await asyncio.to_thread(_saved_answer, file_id, claims)
    _note_past_cap_stat(file_id, digest, saved)
    _refresh_version(claims, bare_id, body, digest, saved, before if timestamp is not None else None)
    return _put_file_answer(saved)


def _note_past_cap_stat(file_id: str, digest: str | None, saved: _Answer | None) -> None:
    """A landed save past the hash cap: its base is judged by the saved file's
    size and mtime, read after the save."""
    if digest is None and saved is not None:
        _note_doc_base(file_id, _PAST_CAP, (saved[1].st_size, saved[1].st_mtime_ns))


def _host_cache_write(rel: str, body: bytes) -> bytes | None:
    """Replace the host-cache mirror at ``rel`` beneath ``AGENTS_DIR`` (no
    component followed) and return the bytes it held, None for a new file.
    A link at the name or a mirror over what one request carries (the save's
    own bound) refuses the save (an ``OSError`` of the helpers). Blocking: a
    worker-thread call."""
    try:
        prev = safe_fs.read_bytes_beneath(config.AGENTS_DIR, rel, max_size=config.UPLOAD_ONE_REQUEST_MAX_BYTES)
    except FileNotFoundError:
        prev = None
    safe_fs.atomic_write_beneath(config.AGENTS_DIR, rel, body)
    return prev


@router.post("/wopi/files/{file_id}")
async def wopi_lock_operations(
    request: Request,
    file_id: str,
    access_token: str = Query(""),
):
    """WOPI Lock/Unlock/RefreshLock operations.

    The lock table is keyed by the raw ``file_id`` (one lock per generation
    of a file, like Collabora's documents) and no file is opened: the check
    is the token and the path the id names (an id that does not decode, or
    that names another path, is 403 as on the read routes)."""
    override = request.headers.get("X-WOPI-Override", "").upper()
    claims = await _wopi_claims(request, access_token, releasing=override == "UNLOCK")
    _wopi_path_of(file_id, claims)

    lock_id = request.headers.get("X-WOPI-Lock", "")
    old_lock = request.headers.get("X-WOPI-OldLock", "")

    # Mutating lock ops require edit capability — a view-only session must
    # not be able to place/steal a lock and 409 the real editor's saves.
    # An unlock reads the token's own word (``releasing`` above): the person
    # who may no longer write still gives back the lock their editor took.
    # GET_LOCK stays readable with any valid token.
    if override in ("LOCK", "UNLOCK", "REFRESH_LOCK") and claims.get("permissions") != "edit":
        raise HTTPException(status_code=403, detail="Write permission required")

    current = _get_lock(file_id)

    if override == "LOCK":
        if old_lock:
            # Unlock and relock
            if current and current != old_lock:
                return Response(status_code=409, headers={"X-WOPI-Lock": current or ""})
            _set_lock(file_id, lock_id)
        elif current:
            if current == lock_id:
                # RefreshLock
                _set_lock(file_id, lock_id)
            else:
                return Response(status_code=409, headers={"X-WOPI-Lock": current})
        else:
            _set_lock(file_id, lock_id)
        return Response(status_code=200)

    elif override == "UNLOCK":
        if not current or current != lock_id:
            return Response(status_code=409, headers={"X-WOPI-Lock": current or ""})
        _remove_lock(file_id, lock_id)
        return Response(status_code=200)

    elif override == "REFRESH_LOCK":
        if not current or current != lock_id:
            return Response(status_code=409, headers={"X-WOPI-Lock": current or ""})
        _set_lock(file_id, lock_id)
        return Response(status_code=200)

    elif override == "GET_LOCK":
        return Response(status_code=200, headers={"X-WOPI-Lock": current or ""})

    return Response(status_code=501)

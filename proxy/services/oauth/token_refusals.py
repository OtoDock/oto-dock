"""An MCP server's refusal of the token the credential gateway added.

A token that cannot be renewed (a personal access token, an OAuth App token
with no expiry, a vendor that issues no refresh token) and that its vendor
ended leaves nothing to mark the account: no refresh fails, no notice comes.
The gateway route (``api/mcp/gateway.py``) sees the vendor's verdict as the
MCP server's 401, and tells this module:

* ``refused`` on a 401 to a POST, for a token-file credential the proxy adds
  to a vendor's server (never a static value, never a sidecar's, whose 401
  may be its own; never a challenge that asks for more scope). Per token
  file and MCP, in memory, the refusals are counted as events: a refusal
  from a session not counted yet, or from a counted one ten minutes after
  its last counted refusal, so one client's retries are one event. The
  first event of a token the worker can renew asks it for one renewal out
  of turn (``oauth_refresh_worker.renew_now``); a token it cannot renew, or
  the token a renewal issued within the hour, is marked at the second event
  (at the first when its expiry has passed): ``extra.refused_by[<manifest>]``
  in the file (``credential_resolver.REFUSED_BY``). The card then says
  "Reconnect needed" and new sessions leave that MCP out; a session that
  holds it keeps calling.
* The session's chat says it once (``_tell``): one line names the tool and
  who can fix it (``Prepared.refused``, chosen where the credential was
  built), never an account. A static key's at its first refusal, a token's
  once no renewal out of turn won (``_tell_waiting``): a renewed token needs
  no reconnect. A challenge that asks for more scope is no refused key and
  says nothing. A session whose chat row is written after its first
  request is looked up again for a minute; one with no chat says nothing.
* ``served`` on a 2xx answer to a POST: an answer to a method the refusals
  carried ends the count, and an answer to a method the mark recorded clears
  the mark. An answered tool call does both whatever they recorded: new
  sessions are refused at ``initialize``, which a running session never sends
  again.

A reconnect writes a fresh file, without the mark. Counts older than a day
start again; the mark is compared with the file by a digest of the token,
never the token itself. The log names the MCP and the session, never the
account.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from core import background
from core.credentials import mcp_gateway

if TYPE_CHECKING:
    from core.credentials.mcp_gateway import Prepared, TokenRef

logger = logging.getLogger("otodock.mcp-gateway")

# One session's refusals count as one event unless this far apart.
_SAME_SESSION_GAP_S = 600
# A count older than this starts again.
_WINDOW_S = 24 * 3600
# The token a renewal out of turn issued carries the count over this long.
_RENEWED_CARRY_S = 3600
_EVENTS_TO_MARK = 2
_TABLE_MAX = 256
_INSUFFICIENT_SCOPE = "insufficient_scope"
_TOOL_CALL = "tools/call"
_OWNER = "token-refusals"
# A session whose chat row names it only after its first request (a
# pre-warmed one) is looked up again this often, this many times.
_CHAT_POLL_S = 3.0
_CHAT_TRIES = 20
_TOLD_MAX = 1024

# Seam for tests (patch this, not the global clock).
_monotonic = time.monotonic


@dataclass
class _Entry:
    digest: str
    first_at: float
    events: int = 0
    sessions: dict[str, float] = field(default_factory=dict)
    methods: set[str] = field(default_factory=set)
    last_session: str = ""
    # The sessions whose chat is told once no renewal won (``_tell_waiting``):
    # each with the tool's name and its sentence alone, never the request.
    lines: dict[str, tuple[str, str]] = field(default_factory=dict)


_Key = tuple[str, str, str]
_entries: dict[_Key, _Entry] = {}
_settling: set[_Key] = set()
_clearing: set[_Key] = set()
# When a renewal out of turn won, per key: a fact of the file and the MCP, so
# it outlives the entry of the token it replaced.
_renewed_at: dict[_Key, float] = {}
# ``(session, manifest)`` whose chat was told, and those being told now.
_told: dict[tuple[str, str], None] = {}
_telling: set[tuple[str, str]] = set()


def forget() -> None:
    """Drop every count (tests)."""
    _entries.clear()
    _settling.clear()
    _clearing.clear()
    _renewed_at.clear()
    _told.clear()
    _telling.clear()


def forget_session(session_id: str) -> None:
    """The broker purged ``session_id`` (``mcp_gateway.add_purge_hook``): its
    chat may be told again by a session that reuses the id."""
    for told in [t for t in _told if t[0] == session_id]:
        _told.pop(told, None)


def _key(prepared: Prepared) -> _Key | None:
    ref = prepared.token_ref
    if ref is None or prepared.proxy_local or not prepared.manifest or not prepared.digest:
        return None
    return (ref.token_dir, ref.account_label, prepared.manifest)


def _prune(now: float) -> None:
    if len(_entries) + len(_renewed_at) < _TABLE_MAX:
        return
    for key in [k for k, e in _entries.items() if now - e.first_at > _WINDOW_S and k not in _settling]:
        _entries.pop(key, None)
    for key in [k for k, at in _renewed_at.items() if now - at > _RENEWED_CARRY_S]:
        _renewed_at.pop(key, None)


def _renewed_lately(key: _Key, now: float) -> bool:
    at = _renewed_at.get(key)
    return at is not None and now - at <= _RENEWED_CARRY_S


def _drop(key: _Key, entry: _Entry) -> None:
    if _entries.get(key) is entry:
        _entries.pop(key, None)


def refused(prepared: Prepared, *, session_id: str, method: str, body: bytes, challenge: str) -> None:
    """The MCP server answered a forward of ``prepared`` with a 401. Cheap
    and never blocking: the chat's line and the file work run in spawned
    tasks."""
    if method != "POST" or _asks_more_scope(challenge):
        return
    key, ref = _key(prepared), prepared.token_ref
    if key is None or ref is None or prepared.marked:
        # A static key, a token marked already, a credential the count does
        # not follow: no renewal will answer it, so the chat is told now.
        _tell(session_id, prepared.manifest, prepared.refused)
        return
    now = _monotonic()
    entry = _entries.get(key)
    if entry is not None and now - entry.first_at > _WINDOW_S:
        entry = None
    if entry is not None and entry.digest != prepared.digest:
        if _renewed_lately(key, now):
            entry.digest = prepared.digest
        else:
            entry = None
    if entry is None:
        _prune(now)
        entry = _entries[key] = _Entry(digest=prepared.digest, first_at=now)
    if prepared.refused:
        entry.lines.setdefault(session_id, (prepared.manifest, prepared.refused))
    entry.methods.update(mcp_gateway.request_methods(body))
    last = entry.sessions.get(session_id)
    if last is not None and now - last < _SAME_SESSION_GAP_S:
        return
    entry.sessions[session_id] = now
    entry.last_session = session_id
    entry.events += 1
    if key not in _settling:
        _settling.add(key)
        background.spawn(_settle(key, ref, prepared.manifest),
                         name="settle", owner=_OWNER)


def served(prepared: Prepared, body: bytes) -> None:
    """The MCP server answered a POST forward of ``prepared`` with a 2xx."""
    key = _key(prepared)
    if key is None or prepared.token_ref is None:
        return
    entry = _entries.get(key)
    if entry is None and not prepared.marked:
        return
    methods = set(mcp_gateway.request_methods(body))
    tool_call = _TOOL_CALL in methods
    if entry is not None and (entry.digest != prepared.digest or entry.methods & methods or tool_call):
        _drop(key, entry)
    if prepared.marked and (tool_call or set(prepared.marked) & methods) and key not in _clearing:
        _clearing.add(key)
        background.spawn(_clear(key, prepared.token_ref, prepared.manifest, prepared.digest),
                         name="clear", owner=_OWNER)


def _token_path(ref: TokenRef) -> Path | None:
    from services.oauth import oauth_account_store
    try:
        return oauth_account_store.account_token_path(Path(ref.token_dir), ref.account_label)
    except ValueError:
        return None


def _expired(raw: dict) -> bool:
    from services.oauth import oauth_account_store
    expiry = oauth_account_store._parse_expiry(str(raw.get("expires_at") or ""))
    return expiry is not None and expiry <= datetime.now(timezone.utc)


async def _settle(key: _Key, ref: TokenRef, manifest_name: str) -> None:
    """Act on the count of ``key`` until no event lands meanwhile (a new
    entry, started by a rewritten file while this one ran, included)."""
    try:
        while True:
            entry = _entries.get(key)
            if entry is None:
                return
            seen = entry.events
            await _settle_once(key, entry, ref, manifest_name)
            after = _entries.get(key)
            if after is None or (after is entry and after.events == seen):
                return
    finally:
        _settling.discard(key)


def _still_refusable(ref: TokenRef, manifest_name: str, digest: str) -> dict | None:
    """The token file while it still holds the refused token, carries no
    mark for the MCP and has no other reason it cannot serve (a refresh
    failure the worker recorded meanwhile); else None. Blocking (the file,
    and the origin check may read the store)."""
    from services.mcp import mcp_registry
    from services.oauth import credential_resolver, oauth_account_store
    raw = oauth_account_store.read_account_token(Path(ref.token_dir), ref.account_label)
    if not raw or mcp_gateway.token_digest(raw, ref) != digest:
        return None
    if credential_resolver.marked_methods(raw, manifest_name):
        return None
    manifest = mcp_registry.get_manifest(manifest_name)
    if manifest is not None and credential_resolver.account_unusable_reason(raw, manifest, refused=False):
        return None
    return raw


async def _settle_once(key: _Key, entry: _Entry, ref: TokenRef, manifest_name: str) -> None:
    from services.oauth import (
        credential_resolver,
        oauth_account_store,
        oauth_refresh_worker,
    )

    path = _token_path(ref)
    digest = entry.digest
    raw = await asyncio.to_thread(_still_refusable, ref, manifest_name, digest) if path else None
    if path is None or raw is None:
        # A late refusal of the token a renewal just replaced: the count
        # stands, and the renewed token's refusal is its next event.
        if not _renewed_lately(key, _monotonic()):
            _drop(key, entry)
        return

    def still(r: dict) -> bool:
        return mcp_gateway.token_digest(r, ref) == digest

    if oauth_refresh_worker.renewable(raw) and not _renewed_lately(key, _monotonic()):
        outcome = await oauth_refresh_worker.renew_now(path, still=still)
        if outcome == oauth_refresh_worker.RENEWED:
            _renewed_at[key] = _monotonic()
            return
        if outcome != oauth_refresh_worker.NOT_RENEWABLE:
            if outcome == oauth_refresh_worker.GAVE_UP:
                _tell_waiting(entry)
            return
    _tell_waiting(entry)
    if entry.events < _EVENTS_TO_MARK and not _expired(raw):
        return
    methods = sorted(entry.methods) or [_TOOL_CALL]
    at = oauth_account_store.now_iso()

    def change(r: dict) -> dict | None:
        if not still(r) or credential_resolver.marked_methods(r, manifest_name):
            return None
        extra = r.get("extra")
        extra = dict(extra) if isinstance(extra, dict) else {}
        marks = extra.get(credential_resolver.REFUSED_BY)
        marks = dict(marks) if isinstance(marks, dict) else {}
        marks[manifest_name] = {"at": at, "methods": methods}
        extra[credential_resolver.REFUSED_BY] = marks
        return {**r, "extra": extra}

    if await oauth_refresh_worker.rewrite(path, change):
        logger.info("mcp-gateway: the server of mcp %r refused the token again (session %s): "
                    "the account needs a reconnect", manifest_name, entry.last_session[:8])
        _drop(key, entry)


async def _clear(key: _Key, ref: TokenRef, manifest_name: str, digest: str) -> None:
    """Take ``manifest_name``'s mark off the file while it still holds the
    token that was answered."""
    from services.oauth import credential_resolver, oauth_refresh_worker
    try:
        path = _token_path(ref)
        if path is None:
            return

        def change(r: dict) -> dict | None:
            if mcp_gateway.token_digest(r, ref) != digest:
                return None
            extra = r.get("extra")
            marks = extra.get(credential_resolver.REFUSED_BY) if isinstance(extra, dict) else None
            if not isinstance(extra, dict) or not isinstance(marks, dict) or manifest_name not in marks:
                return None
            left = {k: v for k, v in marks.items() if k != manifest_name}
            extra = dict(extra)
            if left:
                extra[credential_resolver.REFUSED_BY] = left
            else:
                extra.pop(credential_resolver.REFUSED_BY, None)
            return {**r, "extra": extra}

        if await oauth_refresh_worker.rewrite(path, change):
            logger.info("mcp-gateway: the server of mcp %r answered the token again: the "
                        "reconnect mark is cleared", manifest_name)
    finally:
        _clearing.discard(key)


def _asks_more_scope(challenge: str) -> bool:
    return _INSUFFICIENT_SCOPE in (challenge or "").lower()


def answer(prepared: Prepared, challenge: str) -> str:
    """The sentence the engine reads for a 401: the credential's own, which
    names the tool and who can fix it, except where the server asks for
    more scope, which no new key or reconnect of this one answers."""
    if _asks_more_scope(challenge) or not prepared.refused:
        return mcp_gateway._REFUSAL_VENDOR_401
    return prepared.refused


def _tell_waiting(entry: _Entry) -> None:
    """No renewal won: each session the refusal waited for is told."""
    lines, entry.lines = entry.lines, {}
    for session_id, (manifest, sentence) in lines.items():
        _tell(session_id, manifest, sentence)


def _tell(session_id: str, manifest: str, sentence: str) -> None:
    """The session's chat, once per tool: the line that names the tool and
    who can fix it. Nothing for a credential with no sentence of its own."""
    if not session_id or not sentence or not manifest:
        return
    told = (session_id, manifest)
    if told in _told or told in _telling:
        return
    _telling.add(told)
    background.spawn(_say(told, sentence), name="tell", owner=_OWNER)


async def _say(told: tuple[str, str], sentence: str) -> None:
    """Write the line into the session's chat, persisted and sent to its open
    tabs, as the files-late line is (``core/remote/upload_inflight``). Marked
    as told only once written. Never raises."""
    import functools
    import json

    from core.events import chat_writer
    from core.session.session_state import broadcast_chat_frame
    from storage import database as task_store
    from storage.pg import run_db
    from ws import wire_events as wire
    session_id, manifest = told
    try:
        chat_id = ""
        for attempt in range(_CHAT_TRIES):
            chat = await run_db(task_store.get_chat_by_session, session_id)
            chat_id = str((chat or {}).get("id") or "")
            if chat_id:
                break
            if attempt + 1 < _CHAT_TRIES:
                await asyncio.sleep(_CHAT_POLL_S)
        if not chat_id:
            logger.info("mcp-gateway: %s refused the credential of session %s, which has no chat",
                        manifest, session_id[:8])
            return
        block = {"type": wire.SYSTEM, "subtype": wire.SUBTYPE_TOOL_REFUSED, "message": sentence}
        await chat_writer.submit(chat_id, functools.partial(
            task_store.add_chat_message, chat_id, "event", "",
            event_type=wire.SYSTEM, event_data=json.dumps(block)), label="tool_refused")
        broadcast_chat_frame(chat_id, {**block, "chat_id": chat_id})
        _told[told] = None
        while len(_told) > _TOLD_MAX:
            _told.pop(next(iter(_told)))
    except Exception:  # noqa: BLE001  # the line spans the store and the writer: the session goes on
        logger.warning("mcp-gateway: the refused line of session %s was not written", session_id[:8],
                       exc_info=True)
    finally:
        _telling.discard(told)

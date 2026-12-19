"""The WOPI pass and who may use it: the token, the judge of every WOPI
call (the person now, their access to the document now), the reads beneath
a pass's root, the locks, and the rules each mint asks (``api.media.wopi``)."""

import asyncio
import contextlib
import logging
import os
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

import psycopg
from fastapi import APIRouter, HTTPException, Request

import config
from api.media import wopi_proof
from api.media.wopi_bases import _SNAPSHOT_NS, decode_wopi_id, encode_wopi_id
from auth import roles, tokens
from auth.providers import UserContext
from services.infra import safe_fs
from services.media.media_pipeline import HOST_CACHE_SEGMENT

logger = logging.getLogger("otodock")

router = APIRouter(tags=["wopi"])


_WOPI_TOKEN_TTL = 14400  # 4 hours


def create_wopi_token(
    file_path: str,
    user_sub: str,
    user_name: str,
    permissions: str,
    agent: str,
    display_name: str = "",
    chat_id: str = "",
    generation: int = 0,
    sign_in: tuple[str, int] | None = None,
    ttl: int | None = None,
) -> tuple[str, int]:
    """Create a JWT WOPI access token. Returns (token, expiry_ms).

    ``display_name`` overrides CheckFileInfo's BaseFileName — snapshot files
    are stored under opaque extension-less ids, and Collabora picks its
    renderer from the BaseFileName extension, so snapshot tokens must carry
    the original filename. ``chat_id`` names the chat whose document pane
    the token opens the file in: a save with it refreshes the file's newest
    version there. ``generation`` is the document generation of the WOPI id
    the token is minted for (0 for the bare id): the token opens that
    document and no other (``_wopi_path_of``). ``sign_in`` is the ``(id,
    issue time)`` of the sign-in the mint came from: every call of the pass
    asks that sign-in (``_person_holds_now``). ``ttl`` shortens a pass made
    with no sign-in (a push's)."""
    now = int(time.time())
    exp = now + (_WOPI_TOKEN_TTL if ttl is None else ttl)
    payload = {
        # The 1.8 discriminator, kept in the payload: a token signed before
        # 1.9 is told from the platform's other kinds by it
        # (``auth/tokens.WOPI``'s legacy claim).
        "purpose": "wopi",
        "file_path": file_path,
        "generation": generation,
        "user_sub": user_sub,
        "user_name": user_name,
        "permissions": permissions,  # "view" or "edit"
        "agent": agent,
        "iat": now,
        "exp": exp,
    }
    if display_name:
        payload["display_name"] = display_name
    if chat_id:
        payload["chat_id"] = chat_id
    if sign_in is not None and sign_in[0]:
        payload["sid"], payload["sid_iat"] = sign_in[0], int(sign_in[1])
    token = tokens.mint(tokens.WOPI, payload)
    return token, exp * 1000  # expiry in milliseconds for Collabora


# A pass that ended this long ago is still read for what it may keep and renew:
# a page asleep overnight comes back to its document.
_ENDED_PASS_S = 24 * 3600


def ended_pass(token: str) -> dict | None:
    """The claims of a WOPI pass the platform signed, read without its expiry
    and at most ``_ENDED_PASS_S`` past it; None otherwise. Its readers: the
    keep of a save no one can answer, the middleware's door for the editor's
    last save, the renewal."""
    expiry_read_below = False
    claims = tokens.verify(token, tokens.WOPI, verify_exp=expiry_read_below)
    exp = (claims or {}).get("exp")
    if not claims or not isinstance(exp, (int, float)) or time.time() > exp + _ENDED_PASS_S:
        return None
    return claims


def is_exit_save(request: Request) -> bool:
    """Collabora's own save of a document whose last view closed."""
    return request.headers.get("X-COOL-WOPI-IsExitSave", "").lower() == "true"


def exit_save_reaches_route(request: Request, path: str, token: str) -> bool:
    """The editor's last save of a document, with a pass that has ended: it
    reaches the save route, which keeps what it may (``ended_pass``)."""
    return (request.method == "POST" and path.startswith("/wopi/files/") and path.endswith("/contents")
            and is_exit_save(request) and ended_pass(token) is not None)


def validate_wopi_token(token: str) -> dict | None:
    """Validate and decode a WOPI access token. Returns claims or None."""
    return tokens.verify(token, tokens.WOPI)


def _wopi_path_of(file_id: str, claims: dict) -> str:
    """The path a WOPI id names, when the token may open it: the id decodes,
    its path is the token's ``file_path`` and its generation the token's.
    403 "Token/file mismatch" otherwise, before any table is touched, so a
    token opens exactly its own document and cannot make Collabora open new
    ones of its file by varying the suffix. A token with no generation
    claim opens nothing."""
    try:
        rel_path, generation = decode_wopi_id(file_id)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Token/file mismatch") from exc
    if claims.get("file_path") != rel_path:
        raise HTTPException(status_code=403, detail="Token/file mismatch")
    if claims.get("generation") != generation:
        raise HTTPException(status_code=403, detail="Token/file mismatch")
    # Collabora keys a document by the id's text: another spelling of the
    # same path and generation (leading zeros, base64's unused trailing
    # bits) would be another document. Every id the platform hands out
    # comes from the encoder.
    if encode_wopi_id(rel_path, generation) != file_id:
        raise HTTPException(status_code=403, detail="Token/file mismatch")
    return rel_path


def request_wopi_token(request: Request, access_token: str = "") -> str:
    """The WOPI token of a request: the ``Authorization: Bearer`` header
    (Collabora sends it on every WOPI call beside the ``access_token`` query
    parameter, and alone for an editor frame posted with ``access_header``),
    else the ``access_token`` query parameter."""
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return access_token


class _Kept:
    """Store answers read on the fast lane, kept ``_HOLDER_TTL_S`` and shared
    by the requests that ask meanwhile (a cold editor load sends dozens). A
    store failure answers None and is not kept. A read in flight when any
    ``forget`` lands keeps nothing (it may predate the change). Loop-only."""

    def __init__(self, what: str) -> None:
        self.what = what
        self.answers: OrderedDict[tuple, tuple[object, float]] = OrderedDict()
        self.reads: dict[tuple, asyncio.Task] = {}
        self.generation = 0
        self.failure_logged = 0.0

    async def ask(self, key: tuple, read: Callable[..., object], *args: object) -> object | None:
        hit = self.answers.get(key)
        if hit is not None and hit[1] >= time.monotonic():
            return hit[0]
        task = self.reads.get(key)
        if task is None:
            task = asyncio.get_running_loop().create_task(self._read(key, read, args))
            self.reads[key] = task
        return await asyncio.shield(task)

    async def _read(self, key: tuple, read: Callable[..., object], args: tuple) -> object | None:
        from storage.pg import run_db_fast
        generation = self.generation
        try:
            answer = await run_db_fast(read, *args)
        except psycopg.Error as exc:
            now = time.monotonic()
            if now - self.failure_logged >= 60.0:
                self.failure_logged = now
                logger.warning("WOPI: %s could not be read (%s)", self.what, type(exc).__name__)
            return None
        finally:
            if self.reads.get(key) is asyncio.current_task():  # else a fresh read after a forget
                self.reads.pop(key, None)
        if self.generation == generation:
            self.answers[key] = (answer, time.monotonic() + _HOLDER_TTL_S)
            self.answers.move_to_end(key)
            while len(self.answers) > _HOLDERS_MAX:
                self.answers.popitem(last=False)
        return answer

    def forget(self, match: Callable[[tuple], bool]) -> None:
        self.generation += 1
        for key in [k for k in self.answers if match(k)]:
            self.answers.pop(key, None)
        for key in [k for k in self.reads if match(k)]:
            self.reads.pop(key, None)


# The person a WOPI token or the editor relay's cookie names, judged on the
# HTTP routes' own rules (``auth.providers``): the users row, the credential
# timeline (the token epoch an admin's sign out everywhere moves, the row
# re-created) on the token's issue time, and the forced password change and
# 2FA enrolment, and the sign-in a pass came from. One store read per
# (person, issue time, sign-in) per ``_HOLDER_TTL_S``
# at most. Every answer expires: the forced change can clear with the same
# cookie.
_HOLDER_TTL_S = 10.0


_HOLDERS_MAX = 4096


_holders = _Kept("the person behind a token")


# ``document_standing``'s answers, per (person, agent claim, path, chat claim).
_documents = _Kept("a person's access to a document")


# The subs of the principals that are no person: the agent's own token
# (minted before 1.9.0 for a push of a turn with no person; nothing mints
# it now) and the master key's, a no-user session's, a render principal's. Judged as no person only when no users row bears
# the sub (an identity provider's raw sub could spell one of them).
_NO_PERSON_SUBS = frozenset({"agent", "api-key"})


def _no_person(sub: str) -> bool:
    from auth.providers import SESSION_SUB_PREFIX
    from auth.render_principal import SUB_PREFIX as RENDER_SUB_PREFIX
    return sub in _NO_PERSON_SUBS or sub.startswith((SESSION_SUB_PREFIX, RENDER_SUB_PREFIX))


def _person_holds_now(sub: str, iat: int, sid: str = "", sid_iat: int = 0) -> bool:
    """Store reads: call it on the DB executor. ``sid``: the sign-in the
    pass came from, which must still be current (``sign_in_current``)."""
    from auth.providers import auth_gate, session_cookie_current, sign_in_current
    from storage import database as task_store
    user = task_store.get_user(sub)
    if not user:
        return _no_person(sub)
    if sid and not sign_in_current(user, sid, sid_iat):
        return False
    return session_cookie_current(user, {"iat": iat}) and not auth_gate(user)


def forget_person(sub: str) -> None:
    """Drop ``sub``'s kept answers (standing and documents) and wake their
    open editor sockets. Called by ``token_holder.forget`` at every epoch
    move and by the offboarding event (``register_offboarding``). Loop-only."""
    _holders.forget(lambda key: key[0] == sub)
    _documents.forget(lambda key: key[0] == sub)
    _wake_editors(sub)


def forget_agent(agent: str) -> None:
    """Drop a deleted agent's document answers, wake every editor socket."""
    _documents.forget(lambda key: key[1] == agent or key[2].startswith(agent + "/"))
    _wake_editors(None)


def _wake_editors(sub: str | None) -> None:
    from api.media import collabora_proxy
    collabora_proxy.wake_sockets(sub)


async def _on_offboard(event) -> None:
    forget_person(event.sub)


def register_offboarding() -> None:
    """Subscribe to the offboarding event, first in the chain (lifespan)."""
    from services.agents import offboarding
    offboarding.subscribe("documents", _on_offboard, priority=1)


async def person_standing(sub: str, iat, sign_in: tuple[object, object] | None = None) -> bool | None:
    """Whether the person ``sub`` names may still use a credential issued at
    ``iat`` (from the sign-in ``sign_in`` names, when it names one): True,
    False, or None when the store could not be read (not kept). A sub with
    no users row is a person who is gone, unless it is a principal that is
    no person (``_no_person``)."""
    if not sub or not isinstance(iat, int):
        return False
    sid, sid_iat = sign_in if sign_in is not None else ("", 0)
    if sid:
        if not isinstance(sid, str) or not isinstance(sid_iat, int):
            return False
        answer = await _holders.ask((sub, iat, sid), _person_holds_now, sub, iat, sid, sid_iat)
    else:
        answer = await _holders.ask((sub, iat, ""), _person_holds_now, sub, iat)
    return None if answer is None else bool(answer)


async def person_holds(sub: str, iat, sign_in: tuple[object, object] | None = None) -> bool:
    """``person_standing``, a store that could not be read refusing."""
    return await person_standing(sub, iat, sign_in) is True


_FILE_RULE, _CHAT_RULE, _SNAPSHOT_RULE = "file", "chat", "snapshot"


def _rule_of(claims: dict) -> str:
    """The mint that made a token: a version's path is in the snapshot
    namespace, a chat's document (pane, push) names its chat, a workspace
    file neither. 1.9.1 mints alike, so its tokens are judged as new ones."""
    if str(claims.get("file_path") or "").startswith(_SNAPSHOT_NS + "/"):
        return _SNAPSHOT_RULE
    return _CHAT_RULE if claims.get("chat_id") else _FILE_RULE


def _standing_now(sub: str, agent: str, file_path: str, chat_id: str) -> str:
    """``document_standing``'s store reads: the person now, judged through
    the function the token's mint calls. DB executor."""
    from auth.providers import user_context_for_sub
    u = user_context_for_sub(sub)
    if u is None:
        return "edit" if _no_person(sub) else ""
    rule = _rule_of({"file_path": file_path, "chat_id": chat_id})
    try:
        if rule == _SNAPSHOT_RULE:
            _chat_for_mint(u, file_path.split("/")[1])
            return "view"
        if rule == _CHAT_RULE:
            return chat_document_permissions(u, _chat_for_mint(u, chat_id), agent, file_path)
        first, _, agent_rel = file_path.partition("/")
        if first != agent or not agent_rel:
            return ""
        return file_permissions(u, agent, agent_rel)
    except HTTPException:
        return ""


async def document_standing(claims: dict) -> str | None:
    """What the person a WOPI token names may do with its document now, by
    the rule that made the token at their role now: "edit", "view", "" for
    nothing, None when the store could not be read. A principal that is no
    person (``_no_person``) keeps its token's word."""
    sub = claims.get("user_sub") or ""
    if not sub:
        return ""
    key = (sub, str(claims.get("agent") or ""), str(claims.get("file_path") or ""),
           str(claims.get("chat_id") or ""))
    answer = await _documents.ask(key, _standing_now, *key)
    return answer if isinstance(answer, str) else None


async def _wopi_claims(request: Request, access_token: str, *, releasing: bool = False) -> dict:
    """The claims of the request's WOPI token: signed by the platform's
    Collabora (``wopi_proof``: a token copied from its log opens nothing),
    valid, its person holding (``person_holds``, Collabora's exit save too)
    and allowed the document now (``document_standing``: a person who may
    only read gets ``permissions`` "view", the routes' read-only answers).
    401 otherwise, 503 while Collabora's key cannot be read. ``releasing``
    (an unlock) skips the last step: giving a lock back takes nothing. The
    costly steps come last (the signature may read Collabora's discovery)."""
    proof = wopi_proof.read_headers(request)
    token = request_wopi_token(request, access_token)
    claims = validate_wopi_token(token)
    if not claims:
        raise HTTPException(status_code=401, detail="Invalid or expired WOPI token")
    await wopi_proof.check(request, token, proof)
    request.state.wopi_proven = token
    if not await person_holds(claims.get("user_sub") or "", claims.get("iat"),
                              (claims.get("sid"), claims.get("sid_iat"))):
        raise HTTPException(status_code=401, detail="Invalid or expired WOPI token")
    if releasing:
        return claims
    may = await document_standing(claims)
    if not may:
        raise HTTPException(status_code=401, detail="Invalid or expired WOPI token")
    if may == "view" and claims.get("permissions") == "edit":
        return {**claims, "permissions": "view"}
    return claims


class _Unreadable(Exception):
    """The file a save check reads is there but could not be read."""


def _open_wopi_regular(file_id: str, claims: dict, *,
                       unreadable: type[Exception] | None = None) -> tuple[int, os.stat_result, str]:
    """``(fd, stat, name)`` of the regular file a token names, for the read
    routes. The signed ``file_path`` is the binding: it is the path the mint
    resolved and authorized, and it is opened beneath its root through
    ``safe_fs`` with no symlink followed, so a file swapped for a link after
    the mint is "not found" whatever it points at (the person's standing on
    it now is ``_wopi_claims``'s, by the mint's own rule). Blocking:
    run it in a thread. The caller closes the descriptor. ``unreadable``,
    when given, is raised instead of the 404 for a file that is there but
    could not be opened (the save check fails open on it)."""
    rel_path = _wopi_path_of(file_id, claims)
    root, rel = read_root(rel_path)
    try:
        fd, st = safe_fs.open_regular_for_read(root, rel)
    except FileNotFoundError as err:
        raise HTTPException(status_code=404, detail="File not found") from err
    except OSError as exc:
        logger.warning("WOPI read refused for %s: %s", rel_path, type(exc).__name__)
        if unreadable is not None:
            raise unreadable(type(exc).__name__) from exc
        raise HTTPException(status_code=404, detail="File not found") from exc
    return fd, st, rel.rsplit("/", 1)[-1]


def read_root(rel_path: str) -> tuple[Path, str]:
    """``(root, rel)`` a pane file's path is opened beneath: the snapshot
    namespace under ``PREVIEW_SNAPSHOT_DIR`` (strict ids), anything else
    under ``AGENTS_DIR`` when its first segment is an agent's name or the
    host-cache segment. 404 otherwise. Shared by the WOPI reads and the
    pane's downloads (``document_downloads``)."""
    if rel_path.startswith(_SNAPSHOT_NS + "/"):
        from services.media import preview_snapshots
        parts = rel_path.split("/")
        if len(parts) != 3 or not all(preview_snapshots._valid_id(x) for x in parts[1:]):
            raise HTTPException(status_code=404, detail="Snapshot not found")
        return config.PREVIEW_SNAPSHOT_DIR, f"{parts[1]}/{parts[2]}"
    first, _, rest = rel_path.partition("/")
    if not rest or (first != HOST_CACHE_SEGMENT and not config.is_safe_agent_name(first)):
        raise HTTPException(status_code=404, detail="File not found")
    return config.AGENTS_DIR, rel_path


_wopi_locks: dict[str, dict] = {}  # file_id → {"lock_id": str, "expires": float}


# Raw ids: one lock per generation of a file, so the table is bounded (the
# expired entries go first, then the oldest).
_WOPI_LOCKS_MAX = 4096


def _get_lock(file_id: str) -> str | None:
    """Get current lock for a file, or None if unlocked/expired."""
    info = _wopi_locks.get(file_id)
    if not info:
        return None
    if time.time() > info["expires"]:
        _wopi_locks.pop(file_id, None)
        return None
    return info["lock_id"]


def _set_lock(file_id: str, lock_id: str):
    now = time.time()
    _wopi_locks[file_id] = {"lock_id": lock_id, "expires": now + _WOPI_TOKEN_TTL}
    if len(_wopi_locks) > _WOPI_LOCKS_MAX:
        for key in [k for k, v in _wopi_locks.items() if v["expires"] <= now]:
            del _wopi_locks[key]
        while len(_wopi_locks) > _WOPI_LOCKS_MAX:
            del _wopi_locks[next(iter(_wopi_locks))]


def _remove_lock(file_id: str, lock_id: str) -> bool:
    current = _get_lock(file_id)
    if current == lock_id:
        _wopi_locks.pop(file_id, None)
        return True
    return False


def file_permissions(u: UserContext, agent: str, agent_rel: str) -> str:
    """What ``u`` may do with ``agent_rel`` (canonical, in ``agent``'s
    folder), the workspace mint's rule: "edit" or "view", 403 when they may
    not read it. Read as the file API reads (``_check_file_role``), written
    as the write-back guard writes (``can_write_back``). A caller acting as
    no person (master key, no-user session) may do both, but write beneath a
    ``.git`` part. DB executor."""
    if not u.can_access_agent(agent):
        raise HTTPException(status_code=403, detail="No access to agent")
    from services import path_roles
    if u.acting_sub is None:
        # No writer writes beneath a repository's own folder, whoever asks.
        return "view" if path_roles.git_part(agent_rel) else "edit"
    from api.agents.agents import _check_file_role
    from core.remote.file_sync import can_write_back, library_mirror_source
    from storage import database as _db
    role = u.acting_role(agent)
    username = _db.get_username_by_sub(u.sub) or ""
    _check_file_role(agent_rel, role, writing=False, username=username)
    writable = None
    if library_mirror_source(agent_rel) is not None:
        from storage.knowledge import db_knowledge_libraries
        writable = db_knowledge_libraries.writable_pairs_for(agent)
    return "edit" if can_write_back(agent_rel, role, username, writable_libraries=writable, by_person=True) else "view"


def over_one_save(size: int) -> bool:
    """A document larger than one request may carry
    (``config.UPLOAD_ONE_REQUEST_MAX_BYTES``): each save sends it whole, so
    no save of it can land."""
    return size > config.UPLOAD_ONE_REQUEST_MAX_BYTES


def within_one_save(permissions: str, rel_path: str) -> tuple[str, int | None]:
    """What a pass for ``rel_path`` (beneath ``AGENTS_DIR``) may do, and the
    bound when it opens to read only because its file is over one save
    (``over_one_save``): every mint asks it, so nobody types what cannot be
    saved, and the renewal for the bound it names (a pass that names a
    sign-in keeps its word there). A file whose size cannot be read keeps
    ``permissions`` (the open's own checks answer). Filesystem read."""
    if permissions != "edit":
        return permissions, None
    try:
        size = os.stat(config.AGENTS_DIR / rel_path).st_size
    except OSError:
        return permissions, None
    if over_one_save(size):
        return "view", config.UPLOAD_ONE_REQUEST_MAX_BYTES
    return permissions, None


def _chat_for_mint(u: UserContext, chat_id: str) -> dict:
    """The chat a chat-gated mint serves, 404 when unknown and 403 when the
    requester may not open it. Store reads: called from the mints' ``run_db``
    helpers."""
    from storage import database as task_store
    chat = task_store.get_chat(chat_id)
    if not chat:
        raise HTTPException(status_code=404, detail="Chat not found")
    from core.session.visibility import can_access_chat
    if not can_access_chat(u, chat):
        raise HTTPException(status_code=403, detail="Access denied")
    return chat


def chat_document_permissions(u: UserContext, chat: dict, agent: str, rel_path: str) -> str:
    """What ``u`` may do with ``rel_path`` (beneath ``AGENTS_DIR``) in
    ``chat``'s pane, ``agent`` the tree it is in: ``live_permissions`` at
    their role there, after the chat's own rule (``_chat_for_mint``). The
    chat session's own host cache is named as the hooks' gate names it (by
    the folder's name, never its realpath). DB executor."""
    from storage import database as _db
    session_id = chat.get("session_id") or ""
    host_cache = False
    if session_id:
        from api.hooks import paths
        with contextlib.suppress(OSError):
            host_cache = paths.in_own_host_cache(
                session_id, safe_fs.rel_under((config.AGENTS_DIR / rel_path).resolve(), config.AGENTS_DIR))
    person = ""
    if host_cache:
        from core.session.session_state import get_session_security
        sec = get_session_security(session_id)
        person = (getattr(sec, "username", "") or "") if sec is not None else ""
    return live_permissions(
        rel_path.partition("/")[2], u.acting_role(agent), _db.get_username_by_sub(u.sub) or "",
        agent, host_cache=host_cache, session_person=person,
    )


def live_permissions(tree_rel: str, role: str, username: str, agent: str, *,
                     host_cache: bool, session_person: str = "") -> str:
    """``"edit"`` or ``"view"``: what one person's token for a chat's live
    document allows (the pane's mint and the push's token for the one
    person the push reaches). A host-cache mirror (a file on the session's own
    machine) is editable only by the session's own person
    (``session_person``, the session's authenticated username) with a
    write-capable role, PutFile pushing the bytes back to the real file,
    where the satellite's own host write policy is the next gate: anyone
    else who can open the chat (an agent-scope run's chat opens to every
    user of the agent) views it. An agent-tree file follows the agent-tree
    write matrix. Store reads: call it on the DB executor."""
    if host_cache:
        own = bool(username) and username == session_person
        return "edit" if own and roles.can_write_workspace(role) else "view"
    from core.remote.file_sync import can_write_back, library_mirror_source
    writable = None
    if library_mirror_source(tree_rel) is not None:
        from storage.knowledge import db_knowledge_libraries
        writable = db_knowledge_libraries.writable_pairs_for(agent)
    return "edit" if can_write_back(tree_rel, role, username, writable_libraries=writable, by_person=True) else "view"

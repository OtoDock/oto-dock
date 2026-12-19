"""An app's media link, served: ``GET /v1/apps/{id}/client/media?t=<secret>``.

A page in an app's frame shows a workspace video, audio file or picture
through this address. The frame cannot send a cookie, so the route reads
none: the secret names a link the viewer's own signed-in page was given
(``catalog``'s ``files.media``), and that is all it proves. What may be
answered is decided again at EVERY request, by the functions that decided
the mint:

1. the link's lease still runs (``media_links.find``), no store read;
2. where the browser says what is asking (``Sec-Fetch-Dest``), only a
   video, an audio or an image element is answered: never a tab, a frame
   or a script's own request; and one range at most, as an element asks;
3. the bounds, before any work: requests per viewer and app, the requests
   of the whole platform that wait for their answer to start, answers in
   flight per viewer and app (a request past them waits in line for a
   moment), gates at once for the whole platform;
4. on a worker thread, the person (still there, their sign-in still good
   since the link's last lease, no password gate), the route's gates of a
   platform method (``apps.method_gate``: the app visible to them, the
   method declared and approved, the floor), a dormant app, then
   ``catalog.page_media`` (a member, the declared folder, their own file
   role, an inert kind by name and bytes, the file opened with no link
   followed), and the file is still the one the link was made for.

Any refusal is the same 404. The answer streams the descriptor step 4
opened (``FdFileResponse``: ranges, ``If-Range``, HEAD), and an answer that
runs long is judged again every few seconds and ends where it is refused.
It also ends when its reader went away: a browser that seeks drops the
range it was reading, and the answer must not read on to the end of the
file with one of the viewer's places.

The path sits under ``client/``: a login gateway already lets an app's
cookie-less files through there, and the secret is
the ``t`` parameter the log queue removes from every line.

A link's visitor is shown a copy of the app's own media at the link's own
address, ``/s/{token}/app-media?t=<secret>`` (``serve_visit``, registered
on the link's router): the same steps, with the link's own gate in place of
the person's (``external.link_serves`` through the token, the secret made
for that link, its password as the secret's claim carried it, the serving
release's media road, the copy the record lists). Each route answers only
its own secrets. A link's visitors without an app session share one
viewer, so their requests and places are counted per link and client
address, and one link holds a bounded number of answers whatever the
address.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import os
import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from api.media.media import FdFileResponse
from auth import token_holder
from auth.providers import UserContext, get_current_user, require_human
from services.apps import call_rate, catalog, media_links
from storage import database as task_store
from storage.apps import db_apps

logger = logging.getLogger("otodock.apps")

# An answer the platform ended itself in the middle (a removed copy, a link
# that ended) leaves the web server's own ERROR line for an answer that ends
# short. That line is dropped for these answers alone: the mark is set in
# the request's own task, the task the server logs the line from (every
# layer between them is plain ASGI, ``middleware.py``). Every other answer
# that ends short keeps its ERROR line.
_WITHDRAWN: contextvars.ContextVar[bool] = contextvars.ContextVar("app_media_withdrawn", default=False)
_INCOMPLETE = "ASGI callable returned without completing response."


class _WithdrawnAnswer(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not (_WITHDRAWN.get() and record.getMessage() == _INCOMPLETE)


logging.getLogger("uvicorn.error").addFilter(_WithdrawnAnswer())
router = APIRouter()

# Requests on one viewer's links of one app: a scrubbed timeline asks often.
REQUESTS_PER_S = 40.0
REQUEST_BURST = 240.0
# Answers one viewer may have in flight on one app. A browser asks a host
# for six files at a time, but a reverse proxy that speaks HTTP/2 to it
# passes a page's requests on all at once: the ones past the bound wait in
# line this long, this many of them, and are told to come back after that.
IN_FLIGHT_PER_VIEWER = 16
IN_FLIGHT_WAIT_S = 2.0
WAITING_PER_VIEWER = 64
# Answers one link's visitors may have in flight together, from every address.
IN_FLIGHT_PER_LINK = 32
# Requests of the whole platform whose answer has not started: they wait for
# a place or for the gate, and each holds its connection. The same share of
# the server's own bound as the line of platform calls.
WAITING_PLATFORM = call_rate.line_bound()
# The gate does store reads and file work on the default thread pool: this
# many at once for the whole platform, the rest wait.
GATES_AT_ONCE = 8
# An answer that still streams is judged again this often.
RECHECK_S = 5.0
# What a media element says it is. A document, a frame, an embed, a script
# and a page's own fetch each say something else, or (not a browser) nothing.
_ELEMENT_DESTS = frozenset({"video", "audio", "image"})
# A document of the app's own media is only ever saved: a navigation or a
# download, from the install's own pages or an address typed in.
_DOCUMENT_DESTS = frozenset({"document", "empty"})
_DOCUMENT_SITES = frozenset({"same-origin", "none"})

# On every answer the route starts, the refusals and Starlette's own 400 and
# 416 included. The type is the kind table's, never the file's; the policy
# runs nothing and frames nothing; a navigation downloads. The file is
# readable by the page that shows it (a canvas), which is what the page's
# declaration already allows for a text file; the wildcard trusts no origin,
# the secret alone is the right, and no request here carries a credential.
_ROUTE_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"content-security-policy", b"default-src 'none'; sandbox; frame-ancestors 'none'"),
    (b"cache-control", b"private, no-store"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-accel-buffering", b"no"),
    (b"access-control-allow-origin", b"*"),
    (b"cross-origin-resource-policy", b"cross-origin"),
)
_HEADERS = {k.decode(): v.decode() for k, v in _ROUTE_HEADERS}
# A document's answer names no origin and no other site's page may read it.
_DOCUMENT_ROUTE_HEADERS: tuple[tuple[bytes, bytes], ...] = tuple(
    h for h in _ROUTE_HEADERS if h[0] not in (b"access-control-allow-origin", b"cross-origin-resource-policy")
) + ((b"cross-origin-resource-policy", b"same-origin"),)
_DOCUMENT_HEADERS = {k.decode(): v.decode() for k, v in _DOCUMENT_ROUTE_HEADERS}

_gates = call_rate.Gate(GATES_AT_ONCE)
_places: dict[tuple[str, ...], call_rate.Gate] = {}   # (app, viewer) or a visitor's, dropped when idle
_per_link: dict[str, int] = {}                          # a link's answers in flight
_waiting = 0

# A person whose sign-ins ended in this process loses their links at once
# (a change made by another process is caught by the gate's own read).
token_holder.on_forget(media_links.drop_person)


def _refused(status: int = 404, **extra: str) -> HTTPException:
    return HTTPException(status_code=status, detail="Not found" if status == 404 else "Too fast",
                         headers={**_HEADERS, **extra})


def _who(link: media_links.Link) -> str:
    """The viewer as a log line names them: a member, or a visitor's link."""
    return f"link:{link.share_id}" if link.share_id else link.sub


def _place_of(link: media_links.Link, client: str = "") -> tuple[str, ...]:
    """Whose places and rate a request counts on: a member's on the app, a
    link's visitor's per link and client address."""
    return ("link", link.share_id, client) if link.share_id else (link.app_id, link.sub)


async def _enter(link: media_links.Link, key: tuple[str, ...] | None = None) -> bool:
    """One of the viewer's places among the answers in flight, at once or
    after a short wait in line; False when the line is full, the wait ran
    out or the visitor's link holds its most."""
    key = key or _place_of(link)
    gate = _places.get(key)
    if gate is None:
        gate = _places[key] = call_rate.Gate(IN_FLIGHT_PER_VIEWER)
    entered = False
    try:
        if len(gate.waiters) >= WAITING_PER_VIEWER:
            return False
        try:
            async with asyncio.timeout(IN_FLIGHT_WAIT_S):
                await gate.enter()
        except TimeoutError:
            return False
        entered = True
        if link.share_id and _per_link.get(link.share_id, 0) >= IN_FLIGHT_PER_LINK:
            gate.leave()
            entered = False
            return False
    finally:
        # A wait that ends as a place is handed over gives the place on,
        # which can leave the gate with nobody: it goes then.
        if not entered and gate.idle and _places.get(key) is gate:
            del _places[key]
    if link.share_id:
        _per_link[link.share_id] = _per_link.get(link.share_id, 0) + 1
    media_links.enter(link)
    return True


def _leave(link: media_links.Link, key: tuple[str, ...] | None = None) -> None:
    media_links.leave(link)
    if link.share_id:
        left = _per_link.get(link.share_id, 0) - 1
        if left > 0:
            _per_link[link.share_id] = left
        else:
            _per_link.pop(link.share_id, None)
    key = key or _place_of(link)
    gate = _places.get(key)
    if gate is not None:
        gate.leave()
        if gate.idle:
            del _places[key]


def _judge(link: media_links.Link) -> media_links.MediaFile | None:
    """Step 4, on a worker thread: the opened file, or None for any
    refusal (the caller says nothing about which). A visitor's secret
    (one made for a link) is refused here whole: its address is the link's
    own (``external``)."""
    from auth.providers import auth_gate, session_cookie_current, user_context_for_sub
    if link.share_id:
        return None
    person = task_store.get_user(link.sub)
    if not person or not session_cookie_current(person, {"iat": link.judged_at}) or auth_gate(person):
        return None
    user = user_context_for_sub(link.sub)
    if user is None:
        return None
    if link.source == media_links.APP:
        return _judge_copy(link, user)
    return _judge_file(link, user)


def _member_row(app_id: str, user, method: str, args: dict) -> dict:
    """The route's gates of the platform method an address was made by, at
    the member's own standing on the app now. Raises ``PermissionError``."""
    from api.apps.apps import method_gate
    try:
        row, _role, _args = method_gate(app_id, user, method, args)
    except HTTPException as e:
        raise PermissionError(str(e.detail)) from e
    # An admin passes the access rule of a personal app whose owner lost
    # the agent; nobody is answered a file of a dormant app without a cookie.
    if db_apps.app_row_dormant(row):
        raise PermissionError("not available")
    return row


def _member_copy(app_id: str, user, name: str) -> media_links.MediaFile:
    """A copy of the app's own media for a member, at the mint and at every
    request: ``media.link``'s entry at their floor on the app as they stand
    now, an app that is not dormant, then the copy the record lists.
    Raises ``PermissionError`` or ``ValueError``."""
    from services.apps import app_media_store
    return app_media_store.open_copy(_member_row(app_id, user, catalog.MEDIA_LINK_METHOD, {"name": name}), name)


def _visitor_copy(found: tuple[dict, dict] | None, app_id: str, share_id: str, tag: str,
                  name: str) -> media_links.MediaFile:
    """A copy of the app's own media for a link's visitor, at the mint and
    at every request: the link serves (``found``, from
    ``external.link_serves``) and is the one named, the password the claim
    carried is the one in force, the serving release names media, and the
    record lists the copy. Raises ``PermissionError`` or ``ValueError``."""
    from api.sharing import external
    from services.apps import app_media_store, outside_reach
    if found is None:
        raise PermissionError("not available")
    share, row = found
    if share["id"] != share_id or row.get("id") != app_id:
        raise PermissionError("not available")
    if external.password_tag(share) != tag or outside_reach.admit(row, outside_reach.MEDIA):
        raise PermissionError("not available")
    return app_media_store.open_copy(row, name)


def _judge_copy(link: media_links.Link, user) -> media_links.MediaFile | None:
    try:
        media = _member_copy(link.app_id, user, link.rel)
    except (ValueError, PermissionError):
        return None
    if media.kind != link.kind:
        os.close(media.fd)
        return None
    return media


def _judge_file(link: media_links.Link, user) -> media_links.MediaFile | None:
    """A workspace file a member's page asked for with ``files.media``."""
    from api.agents import files as files_api
    try:
        row = _member_row(link.app_id, user, catalog.MEDIA_METHOD, {"path": link.path})
    except PermissionError:
        return None
    try:
        media = catalog.page_media(row.get("agent") or "", row, user, link.path,
                                   files_api.safe_agent_path)
    except (ValueError, PermissionError):
        return None
    if media.rel != link.rel or media.kind != link.kind:
        os.close(media.fd)   # the name now leads to another file than the link was made for
        return None
    return media


def _judge_visit(link: media_links.Link, token: str) -> media_links.MediaFile | None:
    """Step 4 for a link's visitor, on a worker thread: the link serves, the
    secret was made for it under its password in force, the serving release
    names media, and the record lists the copy."""
    from api.sharing import external
    try:
        media = _visitor_copy(external.load_live_link(token), link.app_id, link.share_id, link.password_tag,
                              link.rel)
    except (ValueError, PermissionError):
        return None
    if media.kind != link.kind:
        os.close(media.fd)
        return None
    return media


async def _judged(link: media_links.Link, token: str = "") -> media_links.MediaFile | None:
    await _gates.enter()
    try:
        if link.share_id:
            return await asyncio.to_thread(_judge_visit, link, token)
        return await asyncio.to_thread(_judge, link)
    finally:
        _gates.leave()


class _Withdrawn(Exception):
    """The gate refused an answer that was already streaming."""


class _ReaderGone(Exception):
    """The reader of an answer went away."""


def _with_route_headers(headers: list, route: tuple[tuple[bytes, bytes], ...] = _ROUTE_HEADERS) -> list:
    have = {bytes(name).lower() for name, _value in headers}
    return list(headers) + [h for h in route if h[0] not in have]


class JudgedFileResponse(FdFileResponse):
    """``FdFileResponse`` for a media link. Every start it sends carries the
    route's headers (Starlette answers a bad range itself), and an answer
    that still streams after ``RECHECK_S`` is judged again before its next
    chunk: on a refusal nothing more is sent and the server closes the
    connection. A file that shrank under the read ends the same way. So
    does an answer whose reader went away: the server's ``send`` says
    nothing about that and the file response would read its range to the
    end, so the request's own channel is watched for the disconnect. The
    response owns the link's place among the answers in flight."""

    def __init__(self, fd: int, stat_result: os.stat_result, *, link: media_links.Link,
                 token: str = "", place: tuple[str, ...] | None = None,
                 route: tuple[tuple[bytes, bytes], ...] = _ROUTE_HEADERS, **kwargs) -> None:
        self._link = link
        self._token = token
        self._place = place
        self._route = route
        super().__init__(fd, stat_result, **kwargs)

    async def __call__(self, scope, receive, send) -> None:
        checked = time.monotonic()
        link = self._link
        gone = False

        async def watch() -> None:
            nonlocal gone
            # The request has no body: after its one message comes the
            # disconnect. Anything else ends the watch, it is never a loop.
            for _ in range(2):
                if (await receive())["type"] == "http.disconnect":
                    gone = True
                    return

        async def judged_send(message) -> None:
            nonlocal checked
            if message["type"] == "http.response.start":
                message = {**message, "headers": _with_route_headers(message.get("headers") or [], self._route)}
            elif gone:
                raise _ReaderGone
            elif time.monotonic() - checked >= RECHECK_S:
                checked = time.monotonic()
                again = await _judged(link, self._token)
                if again is None:
                    raise _Withdrawn
                os.close(again.fd)
            await send(message)

        watcher = asyncio.ensure_future(watch())
        try:
            await super().__call__(scope, receive, judged_send)
        except _ReaderGone:
            pass
        except _Withdrawn:
            # The answer keeps the length it declared and the server closes
            # the connection: the reader never takes it for a whole file.
            _WITHDRAWN.set(True)
            logger.info("media link ended in the middle of an answer: app=%s viewer=%s",
                        link.app_id, _who(link))
        except RuntimeError as exc:
            # The server's word for a body shorter than the length the start
            # declared: the file shrank while it was read.
            if "Content-Length" not in str(exc):
                raise
            logger.info("media file changed under an answer: app=%s viewer=%s", link.app_id, _who(link))
        finally:
            watcher.cancel()
            _leave(link, self._place)


def _address(link: media_links.Link, lease: int, media: media_links.MediaFile) -> dict:
    return {"name": link.rel, "url": link.address(media.stat), "expires_in": lease, "kind": media.kind,
            "mime": media.mime, "size": media.stat.st_size}


def _member_link(app_id: str, sub: str, iat: int, name: str) -> dict:
    """``media.link`` for a member whose claim the server forwards: the
    person and their sign-in as at the claim, then ``_member_copy``."""
    from auth.providers import auth_gate, session_cookie_current, user_context_for_sub
    person = task_store.get_user(sub)
    if not person or not session_cookie_current(person, {"iat": iat}) or auth_gate(person):
        raise PermissionError("the viewer is unknown")
    user = user_context_for_sub(sub)
    if user is None:
        raise PermissionError("the viewer is unknown")
    media = _member_copy(app_id, user, name)
    os.close(media.fd)
    try:
        link, lease = media_links.issue_app(app_id, name, media.kind, viewer_key=sub, judged_at=iat)
    except media_links.TableFull as exc:
        raise ValueError("too many files are open at once, try again in a moment") from exc
    return _address(link, lease, media)


def _visitor_link(app_id: str, claims: dict, viewer: str, name: str) -> dict:
    """``media.link`` for a link's visitor whose claim the server forwards:
    no floor and no manifest of the row, the link and the serving release's
    list are the whole rule (``_visitor_copy``). The address is relative to
    the link's own."""
    from api.sharing import external
    from storage.sharing import share_store
    share_id = str(claims.get("grant") or "")
    share = share_store.get_share(share_id) if share_id else None
    tag = str(claims.get("ph") or "")
    media = _visitor_copy(external.link_serves(share) if share else None, app_id, share_id, tag, name)
    os.close(media.fd)
    try:
        link, lease = media_links.issue_app(app_id, name, media.kind, viewer_key=viewer,
                                            judged_at=int(claims.get("iat") or 0), share_id=share_id,
                                            password_tag=tag)
    except media_links.TableFull as exc:
        raise ValueError("too many files are open at once, try again in a moment") from exc
    return _address(link, lease, media)


def _claim_kind(claims: dict | None) -> str:
    """What a claim the app's server forwarded is, for the log: a link's
    visitor, the platform's render of the page, a placed agent's viewer, a
    member, or none. Never a member's for a claim that is no member's."""
    if not claims:
        return "none"
    if claims.get("external"):
        return "visitor"
    if claims.get("render"):
        return "render"
    if claims.get("placement"):
        return "placement"
    return "member"


async def server_media_call(request: Request, row: dict, caller, method: str) -> JSONResponse:
    """``media.link`` and ``media.list``: the app's live server alone (its
    launch token, never the preview's, a step's or a session's), one branch
    of the platform route read before its refusal of a link's claim.
    ``media.list`` reads the app's own names, kinds, sizes and titles.
    ``media.link`` makes an address for the viewer whose claim the server
    forwards, a member or a link's visitor, never for no one. The call is
    paced on that viewer's reserve once the claim is verified, so a refused
    claim takes nothing; a visitor's reserve is their app session's, else
    their link's, never the app's."""
    import json

    from api.apps import app_proxy
    from api.apps.apps import _catalog_entry
    from services.apps import app_media_store, app_supervisor, app_tokens
    if caller.basis != "app" or caller.instance != app_supervisor.LIVE:
        raise app_proxy._refuse(403, "only the app's live server asks for its media")
    try:
        doc = json.loads(await app_proxy._read_body(request) or b"{}")
    except ValueError as exc:
        raise app_proxy._refuse(400, "a JSON body is required") from exc
    args = doc.get("args") if isinstance(doc, dict) else None
    name = str((args or {}).get("name") or "") if isinstance(args, dict) else ""
    forwarded = request.headers.get("x-otodock-viewer", "")
    if method in ("media.list", "media.remove"):
        try:
            _catalog_entry(row, None, method=method, unattended=True)
        except HTTPException as e:
            raise app_proxy._refuse(e.status_code, str(e.detail)) from e
        if method == "media.list":
            work = lambda: {"media": app_media_store.list_media(row)}
        else:
            # Whatever request the server is answering: the log says which kind.
            claims = app_tokens.verify(forwarded, row["id"], app_tokens.PURPOSE_VIEWER) if forwarded else None
            answering = _claim_kind(claims)
            work = lambda: app_media_store.remove(row, name, by="app", answering=answering)
    else:
        claims = app_tokens.verify(forwarded, row["id"], app_tokens.PURPOSE_VIEWER) if forwarded else None
        if not claims or claims.get("render") or claims.get("placement"):
            raise app_proxy._refuse(403, "an address is made for the viewer whose claim the server forwards")
        if claims.get("external"):
            work = lambda: _visitor_link(row["id"], claims, actor, name)
        else:
            sub = str(claims.get("sub") or "")
            if not sub:
                raise app_proxy._refuse(403, "an address is made for the viewer whose claim the server forwards")
            work = lambda: _member_link(row["id"], sub, int(claims.get("iat") or 0), name)
    # Whose reserve: the platform route's own rule, read once the claim is
    # verified, so a refused claim takes nothing. A visitor's key is also
    # their viewer's key in the link table.
    # A removal is the app's own act: its own reserve, never a forwarded
    # viewer's.
    actor = caller.actor if method == "media.remove" else app_proxy._platform_actor(request.headers, row, caller)
    try:
        call_rate.platform_call(row["id"], actor, method)
    except call_rate.TooFast as e:
        raise app_proxy._refuse_with_retry(429, "too many requests", e.retry_after_s) from e

    def _run() -> dict:
        try:
            return {"ok": True, "result": work()}
        except (ValueError, PermissionError) as e:
            return {"ok": False, "reason": str(e)}

    async with call_rate.slot(row["id"], actor):
        out = await asyncio.to_thread(_run)
    return JSONResponse(out, headers=dict(app_proxy._CORS))


@router.post("/v1/apps/{app_id}/media/clear")
async def clear_app_media(app_id: str, user: UserContext | None = Depends(get_current_user)):
    """The card's "Remove all media": the app's media folder whole, with its
    record and every address. An admin's, a manager's of the agent or a
    personal app's owner's, at the keyboard: the one way out of a record
    that cannot be read, and of the copies that keep the app under the
    manager rule."""
    from api.apps.apps import _visible_row
    from services.apps import app_media_store, outside_reach
    u = require_human(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if not await asyncio.to_thread(outside_reach.decides, u, row):
        raise HTTPException(status_code=403, detail="A manager of this agent removes the app's media.")
    await asyncio.to_thread(app_media_store.remove_all, row)
    logger.info("app media removed whole: app=%s by=%s", row.get("slug"), u.sub)
    return {"status": "ok"}


@router.options("/v1/apps/{app_id}/client/media")
async def preflight_app_media(app_id: str) -> Response:
    """No media element should ask first; one that does is told yes."""
    return Response(status_code=204, headers={
        **_HEADERS, "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
        "Access-Control-Allow-Headers": "range", "Access-Control-Max-Age": "600",
    })


@router.api_route("/v1/apps/{app_id}/client/media", methods=["GET", "HEAD"])
async def serve_app_media(app_id: str, request: Request, t: str = ""):
    """One file through its media link (the module's head has the rules)."""
    link = media_links.find(t, app_id) if t else None
    if link is None or link.share_id:
        raise _refused()
    return await _serve(request, link)


async def serve_visit(token: str, request: Request, t: str, client: str):
    """A copy of the app's own media for a link's visitor, at the link's
    own address (``external``'s route): only a secret made for a link."""
    link = media_links.find_shared(t) if t else None
    if link is None:
        raise _refused()
    return await _serve(request, link, token, client)


async def _serve(request: Request, link: media_links.Link, token: str = "", client: str = ""):
    app_id = link.app_id
    place = _place_of(link, client)
    dest = request.headers.get("sec-fetch-dest")
    site = request.headers.get("sec-fetch-site")
    document = link.kind == media_links.DOCUMENT
    if dest is not None and dest.strip().lower() not in (_DOCUMENT_DESTS if document else _ELEMENT_DESTS):
        raise _refused()
    if document and site is not None and site.strip().lower() not in _DOCUMENT_SITES:
        raise _refused()
    # No media element asks for more than one range. Several are answered in
    # parts, each a seek and a read, all under one of the viewer's places.
    if "," in request.headers.get("range", ""):
        raise _refused()
    if not call_rate.take(f"{app_id}|media|{'|'.join(place)}", REQUESTS_PER_S, REQUEST_BURST):
        raise _refused(429, **{"Retry-After": "1"})
    global _waiting
    if _waiting >= WAITING_PLATFORM:
        raise _refused(429, **{"Retry-After": "1"})
    _waiting += 1
    try:
        if not await _enter(link, place):
            raise _refused(429, **{"Retry-After": "1"})
        handed_over = False
        try:
            media = await _judged(link, token)
            if media is None:
                logger.info("media link refused: app=%s viewer=%s file=%s", app_id, _who(link),
                            link.rel.rsplit("/", 1)[-1])
                raise _refused()
            if document:
                # Saved under the copy's own title, as a stream of bytes:
                # some browsers show a PDF that comes as a PDF in their own
                # viewer, at this address.
                response = JudgedFileResponse(media.fd, media.stat, link=link, token=token, place=place,
                                              route=_DOCUMENT_ROUTE_HEADERS, media_type=media_links.OCTET,
                                              filename=media.title or media.rel, headers=dict(_DOCUMENT_HEADERS))
            else:
                response = JudgedFileResponse(media.fd, media.stat, link=link, token=token, place=place,
                                              media_type=media.mime, filename=media.rel.rsplit("/", 1)[-1],
                                              headers=dict(_HEADERS))
            handed_over = True
            return response
        finally:
            if not handed_over:
                _leave(link, place)
    finally:
        _waiting -= 1

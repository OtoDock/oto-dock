"""HTTP middleware: one pure-ASGI layer, registered by ``register_middlewares(app)``.

Every HTTP request passes one ``PlatformHttpMiddleware``, which judges in
this order, outermost first: the sliding session refresh, the cache rule and
the security headers on the way out, the 500 guard with timing, the render,
external-session and service-key confinements, the origin check, the API
key's gate (``auth/api_keys.py``), then the request body cap
and the body deadline of a request without a valid credential. It is one
pure-ASGI layer, never a stack of ``BaseHTTPMiddleware`` wrappers: each of
those builds a task group and a memory stream per request and per streamed
chunk, on the loop. ``app.install_db_unavailable_guards`` is registered after it and
stays outermost. WebSocket and lifespan scopes pass straight through.
"""

import asyncio
import json
import logging
import re
import time

import psycopg
from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import Request, cookie_parser
from starlette.responses import JSONResponse, Response

import config
from auth.request_path import has_traversal

logger = logging.getLogger("otodock")


# Paths whose unhandled exceptions are logged with their timing and answered
# with a JSON 500 (the dashboard and task APIs).
_LOGGED_PREFIXES = ("/dashboard", "/v1/tasks", "/v1/schedules", "/v1/triggers",
                    "/v1/agents", "/v1/admin", "/v1/chats", "/auth/")

_KB = 1024
_MB = 1024 * 1024


# --- the request body caps ---------------------------------------------------
#
# The cap is chosen from the path (``/auth/``, the webhook receivers, the
# per-route caps below, else the default), then narrowed to
# ``MAX_UNAUTH_BODY_BYTES`` for a request that carries no platform credential.
# It counts the streamed bytes, so a chunked body with no Content-Length is
# capped like any other. A tier set to 0 falls back to what one request may
# carry (``_one_request_cap``), never to the file limit: those bodies are read
# whole. Nothing exceeds the backstop ``MAX_REQUEST_BODY_BYTES``.

def _backstop() -> int:
    return config.MAX_REQUEST_BODY_BYTES


def _one_request_cap() -> int:
    # A body read whole (``config.UPLOAD_ONE_REQUEST_MAX_BYTES``) plus its framing.
    return config.UPLOAD_ONE_REQUEST_MAX_BYTES + 64 * _KB


def _mcp_gateway_cap() -> int:
    from core.credentials.mcp_gateway import MAX_BODY_BYTES
    return MAX_BODY_BYTES


# The one route a tool's fetch token proves a credential on: the stand-in's
# report, which carries what the tool's program answered.
_TOOL_REPORT_ROUTE = "/v1/hooks/tool-start"


def _tool_report_cap() -> int:
    # Four times what ``keep`` stores: the report also carries the program's
    # labels and its raw handshake, and the stand-in's own bound is the same.
    from services.mcp.tool_listing import MAX_LISTING_BYTES
    return 4 * MAX_LISTING_BYTES


def _file_save_cap() -> int:
    # The editor saves, as JSON, a file it opened inline, so the body is
    # bounded by INLINE_TEXT_MAX_BYTES; escaping a control character takes
    # six bytes. 0 = no inline limit: the body is still read whole.
    inline = config.INLINE_TEXT_MAX_BYTES
    return 6 * inline + 64 * _KB if inline > 0 else _one_request_cap()


# The routes that take large bodies, each with its own bound (the route's own
# limit plus framing): only these reach past the default, since a credentialed
# caller may send up to the cap into memory or a JSON parse on the loop. The
# app import, release and seed hooks take a path, not the bytes.
# The one-request upload: its over-size answer is the route's own sentence.
_ONE_REQUEST_UPLOAD = re.compile(r"^/v1/upload$")
_ROUTE_CAPS = (
    # multipart, spooled to disk by the parser; the dashboard sends up to
    # 32 MB in one request
    ("POST", _ONE_REQUEST_UPLOAD, _one_request_cap),
    ("PUT", re.compile(r"^/v1/upload/chunked/[A-Za-z0-9_-]+/[0-9]+$"),
     lambda: config.UPLOAD_CHUNK_BYTES + 64 * _KB),
    # the zip installs' own 100 MB cap (``api/mcp/mcps.py``); the multipart
    # is parsed before the admin check
    ("POST", re.compile(r"^/v1/admin/(mcps|skills)/install$"), lambda: 101 * _MB),
    # multipart spooled to disk; its own cap is an admin setting
    ("POST", re.compile(r"^/v1/audio/transcribe$"), _one_request_cap),
    # base64 images in JSON, parsed on the loop
    ("POST", re.compile(r"^/v1/hooks/images$"), lambda: 64 * _MB),
    # a kept tool result's pictures and blobs (the hook script sends at most
    # 40 MB of base64; ``services/mcp/result_files.py``)
    ("POST", re.compile(r"^/v1/hooks/tool-result$"), lambda: 64 * _MB),
    # WOPI PutFile / PutRelativeFile, read into memory: the token is checked
    # before the read
    ("POST", re.compile(r"^/wopi/files/[^/]+(/contents)?$"), _one_request_cap),
    # Collabora's insert-file upload, held in memory and forwarded
    ("POST", re.compile(r"^/collabora/.+"), lambda: 100 * _MB),
    ("PUT", re.compile(r"^/v1/agents/[^/]+/files/.+$"), _file_save_cap),
    # a browser's CSP violation report, with or without the session cookie
    ("POST", re.compile(r"^/v1/csp-report$"), lambda: 64 * _KB),
    # an MCP client's request through the credential gateway, under the
    # gateway's own cap (``api/mcp/gateway.py``)
    ("POST", re.compile(r"^/v1/mcp-gateway/[^/]+/"), _mcp_gateway_cap),
    # a tool stand-in's report with its program's answers (``api/hooks/
    # tool_start.py``), proven by the tool's own fetch token
    ("POST", re.compile(r"^/v1/hooks/tool-start$"), _tool_report_cap),
)
# Routes authenticated by their own app or link tokens: the unauthenticated
# tier does not apply. These read the body themselves after their token
# check, under the app proxy's own 1 MB cap.
_OWN_TOKEN_ROUTES = (
    re.compile(r"^/v1/apps/[^/]+/(api|platform|egress|bindings)/"),
    re.compile(r"^/v1/apps/[^/]+/(push|state|events)$"),
    re.compile(r"^/s/[^/]+/api/"),
)
# The action routes (an app's launch token or a step claim, a share link)
# parse a small JSON body before their own token check: 1 MB for anyone.
_ACTION_ROUTES = (
    re.compile(r"^/v1/apps/[^/]+/actions/"),
    re.compile(r"^/s/[^/]+/actions/"),
)
_ACTION_CAP = 1 * _MB


def _tier(value: int) -> int:
    return min(value if value > 0 else _one_request_cap(), _backstop())


def body_cap(method: str, path: str) -> tuple[int, bool]:
    """The body cap for ``method path`` (the routed path) and whether the
    unauthenticated tier may narrow it."""
    if path.startswith("/auth/"):
        return _tier(config.MAX_AUTH_BODY_BYTES), True
    if path.startswith("/v1/webhooks/"):
        return _tier(config.MAX_WEBHOOK_BODY_BYTES), False
    for m, rx, cap in _ROUTE_CAPS:
        if method == m and rx.match(path):
            return min(cap(), _backstop()), True
    if any(rx.match(path) for rx in _ACTION_ROUTES):
        return min(_ACTION_CAP, _backstop()), False
    return _tier(config.MAX_JSON_BODY_BYTES), not any(rx.match(path) for rx in _OWN_TOKEN_ROUTES)


def credential_state(request: Request, cookies: dict, path: str) -> str:
    """``valid`` when the request carries a platform credential that verifies
    without the database, ``invalid`` when it presents one that does not,
    else ``none``. Pinned to the validators, not to the signature (the same
    secret signs the 2FA step, reset, invite and link tokens): a dashboard
    session cookie, the master key or a session token as the bearer, and on
    WOPI and Collabora paths a WOPI token (the bearer, else ``access_token``:
    Collabora sends both, and the header alone for an editor frame posted
    with ``access_header``). A WOPI call (``/wopi/``) lifts the cap only
    when it carries Collabora's three proof headers (their presence: the
    route verifies them) or the install accepts unsigned calls
    (``WOPI_ACCEPT_UNSIGNED``): a token copied from a log, sent alone, never
    reaches past the unauthenticated tier. The editor relay (``/collabora/``)
    is the browser's: it carries no proof headers. A tool's fetch token
    whose session is live proves one on the stand-in's report alone
    (``_TOOL_REPORT_ROUTE``), the exact path: its program's answers run past
    the unauthenticated tier."""
    from auth.external_endpoints import callback_token_claims, session_token_claims
    from auth.service_endpoints import extract_master_key
    if request.scope.get("otodock.api_key"):
        return "valid"  # verified by ``auth/api_keys.gate`` before the body
    presented = request.headers.get("authorization", "") != ""
    if (extract_master_key(request) is not None or session_token_claims(request) is not None
            or callback_token_claims(request) is not None):
        return "valid"
    if path == _TOOL_REPORT_ROUTE:
        scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer" and bearer:
            # Its session still holds the tool's bundle (an in-memory read,
            # no database), as the routes check it: a token copied out of a
            # session that ended proves nothing.
            from core.credentials.mcp_broker import live_token
            if not isinstance(live_token(bearer.strip()), int):
                return "valid"
    from auth.providers import session_cookie_name
    session = cookies.get(session_cookie_name())
    if session:
        presented = True
        from auth.providers import validate_session_jwt
        if validate_session_jwt(session) is not None:
            return "valid"
    if path.startswith(("/wopi/", "/collabora/")):
        from api.media.wopi import request_wopi_token
        token = request_wopi_token(request, request.query_params.get("access_token", ""))
        if token:
            presented = True
            from api.media.wopi import exit_save_reaches_route, validate_wopi_token
            from api.media.wopi_proof import _PROOF_HEADERS
            signed = not path.startswith("/wopi/") or config.WOPI_ACCEPT_UNSIGNED is True or all(
                request.headers.get(h) for h in _PROOF_HEADERS)
            if signed and (validate_wopi_token(token) is not None
                           or exit_save_reaches_route(request, path, token)):
                return "valid"
    return "invalid" if presented else "none"


# --- the confinements --------------------------------------------------------


def routed_path(request: Request) -> str:
    """The path the router matches (``scope["path"]``) with a decoded ``?``
    or ``#`` put back in its encoded form. ``request.url.path`` re-parses
    the decoded path and cuts it at either, so an allowlist judging it saw
    a shorter path than the one routed (``/v1/phone/calls/report%3F/answer``
    read as the allowed ``/v1/phone/calls/report``)."""
    return scope_routed_path(request.scope)


def scope_routed_path(scope) -> str:
    """``routed_path`` read straight from an ASGI scope."""
    path = scope.get("path") or ""
    return path.replace("?", "%3F").replace("#", "%23")


def _service_key_refusal(request: Request) -> Response | None:
    """The master ``PROXY_API_KEY`` reaches only its service-to-service
    allowlist (``auth/service_endpoints.py``): 403 elsewhere, so a leaked
    key cannot drive arbitrary user or admin routes."""
    from auth.service_endpoints import extract_master_key, is_service_endpoint_allowed
    if extract_master_key(request) is None:
        return None
    if is_service_endpoint_allowed(request.method, routed_path(request)):
        return None
    logger.warning("Master key blocked from non-S2S endpoint: %s %s",
                   request.method, request.url.path)
    return JSONResponse({"detail": "This endpoint is not available to the service key"},
                        status_code=403)


# The (sid, reason) pairs already logged, so a dead token retried by a hook
# ladder or an MCP client logs once.
_REFUSED_LOGGED: set[tuple[str, str]] = set()
_REFUSED_LOGGED_CAP = 512


def _log_session_refusal(request: Request, sid: str, reason: str) -> None:
    key = (sid, reason)
    if key in _REFUSED_LOGGED:
        return
    if len(_REFUSED_LOGGED) >= _REFUSED_LOGGED_CAP:
        _REFUSED_LOGGED.clear()
    _REFUSED_LOGGED.add(key)
    logger.info("Session token refused (%s): %s %s sid=%s",
                reason, request.method, request.url.path, sid[:8])


# --- where a session's tokens are accepted ------------------------------------
#
# A session's processes reach the proxy on the internal listener: the
# sandbox's forward lands there and so does a paired machine's tunnel
# (``auth/lan_check``). The public listener is where browsers, reverse
# proxies and every outside address arrive, and a container on the Docker
# network arrives there too, from a local address, so neither the address nor
# a forwarded header can tell a Docker tool from an outsider. A session's
# token is therefore accepted on the internal listener only, and there on
# the routes the platform's tools and hooks call (``SESSION_ROUTES``) and no
# other (decision 4). A Docker tool calls back with a token of its own kind
# (``TOOL_CALLBACK``), good for the six tool callbacks on either listener.
# The pattern below is matched whole (``fullmatch``): the router's own
# pattern ends in ``$``, which also matches before a final newline, so a
# path ending in ``%0A`` reaches the same handler and must be judged as that
# route.
#
# The routes that hand a session its credentials on a token of another kind
# (git's command-line token, a tool program's fetch token), and a tool's
# saved answers and its start on its fetch token: their callers run inside
# the session or behind a machine's tunnel.
_SESSION_CREDENTIAL_ROUTES = re.compile(
    r"/v1/hooks/(cli-credential|mcp-credentials|tool-listing|tool-start)\n?")
SESSION_OUTSIDE_DETAIL = "A session's token works only from inside its session"
_OUTSIDE = "outside"
_OFF_LIST = "off-list"
_LIMIT = "limit"
# Said once per process when the rule is off (no internal listener).
_listener_off_warned = False


def off_session_listener(scope) -> bool:
    """Whether a request or a socket arrived anywhere but the internal
    listener, while one is bound. Read from the listener the connection came
    in on, never from an address or a header. With no internal listener (a
    test client, a bare ``uvicorn app:app``) sandboxes and tunnels use the
    main port themselves, and nothing is off it: the rule is off, and the
    log says so once. Every supported start binds one (``python app.py``:
    the service unit and the image)."""
    global _listener_off_warned
    from auth import lan_check
    if not config.INTERNAL_LISTENER_PORT:
        if not _listener_off_warned:
            _listener_off_warned = True
            logger.warning(
                "No internal listener is bound: a session's token is accepted on the main "
                "port from any address. Start the proxy with `python app.py`, which binds one.")
        return False
    return not lan_check.resolve(scope).internal


def _session_refusal(request: Request) -> Response | None:
    """A session token as the bearer is accepted only while its session is
    live, and never when it was minted for an earlier life of the same
    session id (``session_state.session_token_refusal``, decision 8):
    401 before any database read, on both listeners. On the public listener
    it reaches nothing, and the three routes that hand a session its
    credentials answer on the internal one alone (``off_session_listener``,
    decision 4). A token carrying an ``ext`` claim and no real user (an
    external caller) then reaches only ``auth/external_endpoints.py``'s
    allowlist, the wrap-up after a conversation (its registered context says
    so) only its own, and every session token the routes the platform's
    tools and hooks call (``SESSION_ROUTES``): off that list, 403 with one
    sentence. An app button's press confined below its identity
    (``press_reach``) reaches only its tool's file routes
    (``is_press_endpoint_allowed``). On a first-party tool's route the session's tool limits hold
    as on the tool call (``ROUTE_TOOLS``, ``session_route_refusal``): 403
    with the limit's sentence. A Docker tool's callback token is judged for
    liveness the same way and reaches a POST to the six tool callbacks on
    either listener."""
    from auth.external_endpoints import (
        CALLBACK_OUTSIDE_DETAIL,
        EXTERNAL_BLOCKED_DETAIL,
        PERSON_ROUTES_DETAIL,
        PRESS_BLOCKED_DETAIL,
        SESSION_DEAD_DETAIL,
        SESSION_ROUTE_DETAIL,
        WRAPUP_BLOCKED_DETAIL,
        callback_token_claims,
        is_callback_endpoint_allowed,
        is_external_endpoint_allowed,
        is_person_route,
        is_press_endpoint_allowed,
        is_session_endpoint_allowed,
        is_wrapup_endpoint_allowed,
        session_route_refusal,
        session_token_claims,
    )
    from core.session.session_state import get_session_security, session_token_refusal
    claims = session_token_claims(request)
    if not claims:
        callback = callback_token_claims(request)
        if callback is not None:
            sid = callback.get("sid") or ""
            sid = sid if isinstance(sid, str) else ""
            reason = session_token_refusal(callback)
            if reason:
                _log_session_refusal(request, sid, reason)
                return JSONResponse({"detail": SESSION_DEAD_DETAIL}, status_code=401)
            if not is_callback_endpoint_allowed(request.method, routed_path(request)):
                _log_session_refusal(request, sid, _OFF_LIST)
                return JSONResponse({"detail": CALLBACK_OUTSIDE_DETAIL}, status_code=401)
            return None
        if (_SESSION_CREDENTIAL_ROUTES.fullmatch(routed_path(request))
                and off_session_listener(request.scope)):
            _log_session_refusal(request, "", _OUTSIDE)
            return JSONResponse({"detail": SESSION_OUTSIDE_DETAIL}, status_code=401)
        return None
    sid = claims.get("sid") or ""
    sid = sid if isinstance(sid, str) else ""
    reason = session_token_refusal(claims)
    if reason:
        _log_session_refusal(request, sid, reason)
        return JSONResponse({"detail": SESSION_DEAD_DETAIL}, status_code=401)
    if off_session_listener(request.scope):
        _log_session_refusal(request, sid, _OUTSIDE)
        return JSONResponse({"detail": SESSION_OUTSIDE_DETAIL}, status_code=401)
    if claims.get("ext") and not claims.get("user_sub"):
        ctx = get_session_security(sid) if sid else None
        if not is_external_endpoint_allowed(request.method, routed_path(request), ctx):
            logger.warning("External session blocked from endpoint: %s %s sid=%s",
                           request.method, request.url.path, sid[:8])
            return JSONResponse({"detail": EXTERNAL_BLOCKED_DETAIL}, status_code=403)
    elif not claims.get("user_sub"):
        # The wrap-up after a conversation, a person or not: confined by its
        # registered context, never by a claim it may lack.
        ctx = get_session_security(sid) if sid else None
        if (getattr(ctx, "wrapup", "") or claims.get("subj")) and not is_wrapup_endpoint_allowed(
                request.method, routed_path(request)):
            logger.warning("Wrap-up session blocked from endpoint: %s %s sid=%s",
                           request.method, request.url.path, sid[:8])
            return JSONResponse({"detail": WRAPUP_BLOCKED_DETAIL}, status_code=403)
    # An app button's press below its identity, a person or not: confined by
    # its registered context to its tool's file routes.
    press_ctx = get_session_security(sid) if sid else None
    if getattr(press_ctx, "press_reach", "") and not is_press_endpoint_allowed(
            request.method, routed_path(request)):
        _log_session_refusal(request, sid, f"press:{request.method} {routed_path(request)}")
        return JSONResponse({"detail": PRESS_BLOCKED_DETAIL}, status_code=403)
    agent = claims.get("agent")
    if not is_session_endpoint_allowed(request.method, routed_path(request),
                                       agent if isinstance(agent, str) else ""):
        _log_session_refusal(request, sid, f"{_OFF_LIST}:{request.method} {routed_path(request)}")
        detail = (PERSON_ROUTES_DETAIL if is_person_route(request.method, routed_path(request))
                  else SESSION_ROUTE_DETAIL)
        return JSONResponse({"detail": detail}, status_code=403)
    sentence = session_route_refusal(request.method, routed_path(request),
                                     get_session_security(sid) if sid else None)
    if sentence:
        _log_session_refusal(request, sid, f"{_LIMIT}:{request.method} {routed_path(request)}")
        return JSONResponse({"detail": sentence}, status_code=403)
    return None


def _render_refusal(request: Request) -> Response | None:
    """The platform's own headless render (``auth/render_principal.py``)
    reaches the app it was minted for and the shell that shows it, nothing
    else. Judged on the render cookie alone, when no session cookie and no
    bearer ride with it (those principals are judged as themselves), and
    answered with 403, never 401: the dashboard turns a 401 into a page
    redirect, which would end the render."""
    from auth import render_principal as rp
    token = request.cookies.get(rp.COOKIE_NAME)
    from auth.providers import session_cookie_name
    if not token or request.cookies.get(session_cookie_name()) or request.headers.get("authorization"):
        return None
    path = routed_path(request)
    if not path.startswith(rp._JUDGED_PREFIXES):
        return None
    claims = rp.verify(token)
    if claims is None or not rp.is_allowed(request.method, path, str(claims.get("app") or "")):
        return JSONResponse({"detail": rp.BLOCKED_DETAIL}, status_code=403)
    return None


# --- the response side -------------------------------------------------------

# Connection-level database failures, answered 503 by the outermost guard.
# The same predicate as ``app._db_unavailable`` (a test keeps the two in
# step): the 500 guard re-raises these and keeps every other error its own.
_DB_DOWN_SQLSTATES = frozenset({"57P01", "57P02", "57P03", "53300"})


def db_unavailable(exc: BaseException) -> bool:
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    if not isinstance(exc, psycopg.OperationalError):
        return False
    state = exc.sqlstate
    return state is None or state.startswith("08") or state in _DB_DOWN_SQLSTATES


# The dashboard's script policy, report-only while its reports are read
# (``/v1/csp-report``): the built shell has no inline script, the only
# script from elsewhere is Turnstile's on the login page, and the wake-word
# engine compiles WebAssembly.
SHELL_SCRIPT_POLICY = (
    "script-src 'self' 'wasm-unsafe-eval' https://challenges.cloudflare.com; "
    "object-src 'none'; base-uri 'self'; report-uri /v1/csp-report"
)
# HTML served under these is not the dashboard's shell: the API (the OAuth
# and account pop-ups carry inline scripts), the link pages and the editor
# keep their own policies or none.
_NOT_SHELL = ("/v1/", "/s/", "/collabora/", "/wopi/", "/ui-kit/", "/setup.html")


def _security_headers(headers: MutableHeaders, path: str) -> None:
    """``nosniff`` + ``Referrer-Policy`` on everything; HSTS only when the
    deployment is HTTPS (``COOKIE_SECURE``). Framing is denied everywhere
    except ``/collabora/*`` (the dashboard embeds the editor in an iframe).
    The dashboard's shell (an HTML document with no policy of its own)
    carries the script policy, report-only. ``setdefault``: a handler's own
    choice (a file response's nosniff) wins."""
    own_policy = "content-security-policy" in headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("Referrer-Policy", "same-origin")
    if config.COOKIE_SECURE:
        headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if not path.startswith("/collabora/"):
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    if (not own_policy and not path.startswith(_NOT_SHELL)
            and headers.get("content-type", "").startswith("text/html")):
        headers.setdefault("Content-Security-Policy-Report-Only", SHELL_SCRIPT_POLICY)


# --- the cache rule ------------------------------------------------------------
#
# Every answer says who may keep it, and this layer is the one that says it.
# An answer that is not one of the platform's own files leaves with a bare
# ``private``: no cache that serves more than one person (a CDN, a company's
# reverse proxy) may keep it. A handler may be stricter, or name a life in
# the reader's own browser (``max-age``). No route is named here: a new one
# is covered as it is.

# The platform's own published files, by the address each folder is served
# at (``app.py``: the two mounts and the pages route's kit branch). Nothing
# else of the route table answers below them, and only a file answered there
# is one: a miss is an error like any other.
_OWN_FILES = ("/assets/", "/kws-assets/", "/ui-kit/")
_FILE_STATUSES = frozenset({200, 206, 304})

# What goes out where the handler names no life. With a validator the
# reader's own browser may hold the bytes and asks before each use; without
# one a kept copy could never be asked about.
_ASK_FIRST = "private, no-cache"
_KEEP_NOTHING = "private, no-store"
_VALIDATORS = frozenset({"etag", "last-modified"})

# The words a handler's own rule may keep beside ``private``. Any other one
# (a shared cache's life, a quoted form, a word unknown here) is left out.
_KNOWN_WORD = re.compile(r"no-store|no-cache|must-revalidate|immutable|no-transform|max-age=[0-9]+")
_LIFE = "max-age="
# About the body on its way, never about who may keep it, so it stays beside
# the default too (an event stream says it).
_AS_SENT = "no-transform"

# Fields a shared cache reads ahead of ``Cache-Control`` or in its place
# (with every ``*-Cache-Control``, the form addressed to one kind of cache).
# Only an answer relayed from a server of somebody else carries one.
_OTHER_CACHE_FIELDS = frozenset({"expires", "surrogate-control", "edge-control", "x-accel-expires"})


def _is_own_file(path: str, status: int) -> bool:
    return (status in _FILE_STATUSES and path.startswith(_OWN_FILES)
            and not has_traversal(path))


def _cache_rule(words: list[str], status: int, validated: bool, sets_cookie: bool) -> str:
    """The ``Cache-Control`` of an answer whose handler said ``words`` (every
    line of it, split on commas, lower-cased). ``private`` always leads, so
    a fragment of a quoted form that reads like a word can only shape what
    the reader's own browser does. An error is kept by nobody unless its
    handler gave the reader a life by name (``private``). An answer that
    sets a cookie is kept by nobody, whoever set it and whatever it said."""
    kept = list(dict.fromkeys(w for w in words if _KNOWN_WORD.fullmatch(w)))
    life = (not sets_cookie and any(w.startswith(_LIFE) for w in kept)
            and (status < 400 or "private" in words))
    if life or "no-store" in kept:
        return ", ".join(["private", *kept])
    held = not sets_cookie and (status == 304 or (validated and status < 400))
    rule = _ASK_FIRST if held else _KEEP_NOTHING
    return f"{rule}, {_AS_SENT}" if _AS_SENT in kept else rule


def _cache_stamped(raw, path: str, status: int) -> tuple[list[tuple[bytes, bytes]], str]:
    """The headers of an answer with the rule on them (one line, whatever the
    handler sent) and without the fields that would speak over it, and the
    rule. ``""`` for one of the platform's own files, whose handler's word
    stands."""
    headers = list(raw)
    if _is_own_file(path, status):
        return headers, ""
    words: list[str] = []
    rest: list[tuple[bytes, bytes]] = []
    validated = sets_cookie = False
    for name, value in headers:
        key = name.decode("latin-1").lower()
        if key == "cache-control":
            words += [w.strip().lower() for w in value.decode("latin-1").split(",")]
        elif key not in _OTHER_CACHE_FIELDS and not key.endswith("-cache-control"):
            validated = validated or key in _VALIDATORS
            sets_cookie = sets_cookie or key == "set-cookie"
            rest.append((name, value))
    rule = _cache_rule(words, status, validated, sets_cookie)
    return [*rest, (b"cache-control", rule.encode("latin-1"))], rule


def stamped(response: Response, path: str) -> Response:
    """An answer made outside this middleware, with what every answer that
    passes it carries: the cache rule and the security headers."""
    response.raw_headers, _ = _cache_stamped(response.raw_headers, path, response.status_code)
    _security_headers(response.headers, path)
    return response


async def _server_error(request: Request, _exc: Exception) -> Response:
    """The 500 of an exception nothing answered. Starlette's outermost layer
    sends it, outside this middleware, so it is stamped here; that layer
    raises on and the server logs the traceback. No side effect: it is also
    built when an answer had started, and then not sent."""
    return stamped(JSONResponse({"detail": "Internal Server Error"}, status_code=500),
                   request.scope.get("path") or "")


# --- the origin check on cookie writes ---------------------------------------

_UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# WOPI is Collabora's server calling with its token; the link pages hold
# their own same-origin check; a CSP report needs no session.
_ORIGIN_EXEMPT = ("/wopi/", "/s/", "/v1/csp-report")
_DEFAULT_PORTS = {"http": "80", "https": "443", "ws": "80", "wss": "443"}


def _host_key(netloc: str, scheme: str = "") -> str:
    """``host[:port]`` lowercased with a default port dropped (the scheme's,
    or either for a ``Host`` header, which carries none)."""
    netloc = netloc.strip().lower()
    host, sep, port = netloc.rpartition(":")
    if sep and port.isdigit():
        default = _DEFAULT_PORTS.get(scheme)
        if port == default or (not scheme and port in ("80", "443")):
            return host
    return netloc


def _origin_matches(request: Request, origin: str) -> bool:
    """The rule the dashboard socket applies (``ws/dashboard``), with ports:
    the origin's host is the request's own ``Host``, the public URL's, or
    the ``X-Forwarded-Host`` a trusted hop sent."""
    from urllib.parse import urlsplit

    from auth.lan_check import trusted_forwarded_host
    if not origin or origin == "null":
        return False
    try:
        parts = urlsplit(origin)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False
    want = _host_key(parts.netloc, parts.scheme)
    candidates = [request.headers.get("host", ""), trusted_forwarded_host(request.scope)]
    if config.DASHBOARD_PUBLIC_URL:
        pub = urlsplit(config.DASHBOARD_PUBLIC_URL)
        candidates.append(_host_key(pub.netloc, pub.scheme))
    return any(c and _host_key(c) == want for c in candidates)


def _origin_refusal(request: Request) -> Response | None:
    """A state-changing request the dashboard session cookie authenticates
    (no bearer beside it) that names an origin other than this install's
    is refused: SameSite=Lax alone let a same-site page write. No Origin
    (a non-browser client) passes; bearer callers never meet this. Only a
    ``Bearer`` credential counts: a browser sends an edge's cached Basic or
    Negotiate header by itself, and the cookie still authenticates."""
    from auth.providers import session_cookie_name
    if request.method not in _UNSAFE_METHODS or not request.cookies.get(session_cookie_name()):
        return None
    if request.headers.get("authorization", "")[:7].lower() == "bearer ":
        return None
    if routed_path(request).startswith(_ORIGIN_EXEMPT):
        return None
    origin = request.headers.get("origin")
    if origin is None or _origin_matches(request, origin):
        return None
    logger.warning("Cross-site request refused: %s %s from origin %s",
                   request.method, request.url.path, origin[:120])
    return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)


# The session lifetime setting, read strictly (a failure raises, where
# ``config.get_jwt_expiry_hours`` falls back to the default) and kept a
# minute: the refresh runs for every request past a cookie's half-life.
_EXPIRY_TTL_S = 60.0
_REFRESH_READ_TIMEOUT_S = 1.0
_expiry_cache: tuple[int, float] = (0, 0.0)


def _read_expiry_hours() -> int:
    from storage import database as task_store
    value = task_store.get_platform_setting("jwt_expiry_hours")
    return int(value) if value else config.JWT_EXPIRY_HOURS


async def _expiry_hours() -> int:
    global _expiry_cache
    hours, until = _expiry_cache
    now = time.monotonic()
    if until > now:
        return hours
    from storage.pg import run_db_fast
    hours = await asyncio.wait_for(run_db_fast(_read_expiry_hours), _REFRESH_READ_TIMEOUT_S)
    _expiry_cache = (hours, now + _EXPIRY_TTL_S)
    return hours


async def _refresh_session_cookie(scope, headers: MutableHeaders, cookie: str) -> None:
    """Sliding session: re-issue the ``session`` cookie once it is past the
    halfway point of its lifetime, so an actively-used session never
    expires: the configured duration is a max-INACTIVITY window rather than
    a hard cap from login.

    It rides only on an answer nobody may keep (``_Exchange.forward``: the
    cache rule says ``no-store``), and never on a 304, which speaks of a copy
    its reader holds. Skipped for share pages (``/s/``: a link opened in a
    signed-in browser stays a link), a response whose handler set or deleted
    ``session`` itself (login, 2FA, SSO, and logout's delete: a logged-out
    session is never resurrected), an invalid or expired cookie, one still in
    the first half of its life, a deleted user's, and one whose sign-in or
    person's timeline ended it (this also runs on 401s, so it must never
    launder a dead cookie into a fresh one). Re-mint preserves identity from
    the decoded token; authz is unaffected because ``get_current_user``
    resolves role and identity from the DB live.
    """
    if (scope.get("path") or "").startswith("/s/"):
        return
    from auth.providers import (
        apply_session_cookie,
        create_session_jwt,
        session_cookie_current,
        session_cookie_name,
        validate_session_jwt,
    )
    if any(v.startswith(session_cookie_name() + "=") for v in headers.getlist("set-cookie")):
        return
    from auth.session_revocation import session_cookie_id
    payload = validate_session_jwt(cookie)
    if not payload:
        return
    iat, exp, now = payload.get("iat"), payload.get("exp"), int(time.time())
    if (isinstance(iat, int) and isinstance(exp, int) and exp > iat
            and (now - iat) < (exp - iat) / 2):
        return
    # The route resolved this exact cookie: it passed the credential
    # timeline there, no second read. The re-mint carries the instant of that
    # check as its ``iat``, so a token epoch or a sign-in floor moved while
    # the request ran (a "sign out everywhere", "everywhere else") refuses the
    # new cookie too.
    state = scope.get("state") or {}
    checked_at = state.get("otodock_session_cookie_checked_at")
    if state.get("otodock_session_cookie") != cookie or not isinstance(checked_at, int):
        from storage import database as task_store
        from storage.pg import run_db_fast
        checked_at = int(time.time())
        user = await asyncio.wait_for(run_db_fast(task_store.get_user, payload.get("sub", "")),
                                      _REFRESH_READ_TIMEOUT_S)
        if not user or not session_cookie_current(user, payload):
            return
    hours = await _expiry_hours()
    # The same sign-in id: a logout revokes the whole lineage of one sign-in.
    token = create_session_jwt(
        payload["sub"], payload.get("email", ""), payload.get("name", ""),
        payload.get("role", "member"),
        auth_provider=payload.get("auth_provider", "local"), expiry_hours=hours,
        jti=session_cookie_id(payload), issued_at=checked_at,
    )
    carrier = Response()
    apply_session_cookie(carrier, token, expiry_hours=hours)
    for key, value in carrier.raw_headers:
        if key == b"set-cookie":
            headers.append("set-cookie", value.decode("latin-1"))


# --- the middleware ------------------------------------------------------------

# The ASGI scope type of a plain HTTP request (WebSocket and lifespan scopes
# pass straight through).
_HTTP_SCOPE = "http"
_TOO_LARGE = b'{"detail":"Request body too large"}'
_BODY_TIMEOUT = b'{"detail":"Request body timeout"}'
_UNAUTHENTICATED = b'{"detail":"Authentication required"}'
_SERVER_ERROR = b'{"detail":"Internal Server Error"}'
#: No page, file or route of the platform has a longer address, its query
#: counted: a longer one is refused before routing, so no route reads it. The
#: longest are the office editor's download and the WOPI routes, whose address
#: holds the file's id and its token, each carrying the file's path: about
#: 22,000 characters for the deepest file a system holds, in folders named in
#: Greek (the rows in test_ui_kit_serving). The editor itself opens no such
#: file: its WebSocket carries the path as well, this door never reads a
#: WebSocket, and the WebSocket library refuses an opening line past 8,192
#: bytes, about 1,400 bytes of a path in Greek letters.
_PATH_MAX_CHARS = 32 * 1024
_PATH_TOO_LONG = b'{"detail":"This address is too long."}'

# The body deadline of a request with no valid credential: the longest wait
# for one body chunk, and for the whole body from the first read. uvicorn
# waits for body bytes with no bound and the header deadline ends at the
# headers, so without it a body sent a byte at a time holds its connection
# (and a place in ``limit_concurrency``) for as long as the sender likes.
# The credential is tested only when a wait runs out: a signed-in upload on
# a slow link is never timed.
_BODY_GAP_S = 10.0
_BODY_WHOLE_S = 30.0
# The webhook receivers bound their own read (``api/events/webhooks.py``)
# and answer a slow body in their own shape.
_SELF_TIMED_PREFIXES = ("/v1/webhooks/",)


def _times_body(path: str) -> bool:
    """Whether the middleware bounds the body read of ``path`` in time."""
    return not path.startswith(_SELF_TIMED_PREFIXES)


class _Exchange:
    """One request's state across the wrapped ``receive`` and ``send``."""

    __slots__ = ("scope", "send", "cookie", "started", "status", "answered", "cut", "body_open")

    def __init__(self, scope, send, cookie: str):
        self.scope = scope
        self.send = send
        self.cookie = cookie
        self.started = False
        self.status = 0
        self.answered = False   # the middleware answered itself: the app's messages are dropped
        self.cut = False        # the body cap or the body deadline cut the request
        # The request carries a body the app has not read to its end: an
        # answer that starts now closes the connection, or uvicorn would
        # go on reading the rest with no deadline.
        self.body_open = False

    async def forward(self, message, *, own: bool = False) -> None:
        if message["type"] == "http.response.start":
            self.started = True
            self.status = message["status"]
            path = self.scope.get("path") or ""
            message["headers"], rule = _cache_stamped(message.get("headers") or (), path, self.status)
            headers = MutableHeaders(scope=message)
            _security_headers(headers, path)
            if self.body_open and "connection" not in headers:
                headers["connection"] = "close"
            if self.cookie and not own and "no-store" in rule and self.status != 304:
                try:
                    await _refresh_session_cookie(self.scope, headers, self.cookie)
                except Exception:  # noqa: BLE001  # the route's answer goes out whatever the cookie refresh met
                    # The route's answer goes out as it is (a database
                    # outage, a timeout, shutdown).
                    logger.debug("session refresh skipped", exc_info=True)
        await self.send(message)

    async def app_send(self, message) -> None:
        if not self.answered:
            await self.forward(message)

    async def answer(self, status: int, body: bytes, *, close: bool = False) -> None:
        """The middleware's own JSON answer; the app's later messages are
        dropped. ``close``: uvicorn otherwise keeps the connection and
        drains the rest of a refused body with no timeout."""
        self.answered = True
        headers = [(b"content-type", b"application/json"),
                   (b"content-length", str(len(body)).encode())]
        if close:
            headers.append((b"connection", b"close"))
        await self.forward({"type": "http.response.start", "status": status, "headers": headers},
                           own=True)
        await self.forward({"type": "http.response.body", "body": body}, own=True)


class _BodyCap:
    """The request's body cap: the path's tier, provisionally narrowed to
    the unauthenticated tier until a credential is proven (checked at most
    once, and only when the body would pass the narrow cap or a body read
    outlasts the body deadline).

    A webhook route instead lifts its own cap once it has checked its
    sender (``lift`` reads what the route set, ``api/events/webhook_body``):
    a declared length is judged against the most any webhook route may
    lift to (``ceiling``), and the streamed bytes against what this one
    lifted to by the time they arrive."""

    __slots__ = ("cap", "full", "check", "credential", "received", "lift", "ceiling", "too_large")

    def __init__(self, cap: int, full: int, check, *, lift=None, ceiling: int = 0,
                 too_large: bytes = _TOO_LARGE):
        self.cap = cap
        self.full = full
        self.check = check
        self.credential = ""
        self.received = 0
        self.lift = lift
        self.ceiling = ceiling
        self.too_large = too_large

    def proven(self) -> bool:
        """Whether the request carries a valid credential; a proven one
        lifts the narrow cap."""
        if not self.credential:
            self.credential = self.check()
            if self.credential == "valid":
                self.cap = self.full
        return self.credential == "valid"

    def exceeded(self, size: int) -> bool:
        if size <= self.cap:
            return False
        if self.lift is not None:
            self.cap = max(self.cap, self.lift())
            return size > self.cap
        if self.cap < self.full:
            self.proven()
        return size > self.cap

    def declared_exceeded(self, size: int) -> bool:
        """The early judgement of a declared length, before the route ran."""
        if self.lift is not None:
            return size > self.ceiling
        return self.exceeded(size)

    def refusal(self) -> tuple[int, bytes]:
        # A presented credential that does not verify (an expired cookie on
        # an upload) is a sign-in problem, not a size problem.
        if self.credential == "invalid":
            return 401, _UNAUTHENTICATED
        # The route's own sentence when its full cap refused; a body over the
        # unauthenticated tier is refused for size alone.
        return 413, self.too_large if self.cap >= self.full else _TOO_LARGE


class _BodyDeadline:
    """The body deadline of one request (``_BODY_GAP_S``, ``_BODY_WHOLE_S``):
    armed until the body is complete, a wait runs out or the request proves
    a credential."""

    __slots__ = ("timed", "due")

    def __init__(self, timed: bool):
        self.timed = timed
        self.due = 0.0

    def wait_s(self) -> float:
        """The longest the next body read may wait; the whole-body clock
        starts at the first read."""
        now = asyncio.get_running_loop().time()
        if not self.due:
            self.due = now + _BODY_WHOLE_S
        return min(_BODY_GAP_S, max(self.due - now, 0.0))


class PlatformHttpMiddleware:
    """The platform's HTTP middleware (see the module docstring)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != _HTTP_SCOPE:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        raw_cookie = headers.get("cookie")
        cookies = cookie_parser(raw_cookie) if raw_cookie else {}
        from auth.providers import session_cookie_name
        x = _Exchange(scope, send, cookies.get(session_cookie_name(), ""))
        path = scope.get("path") or ""
        # The address is the path and its query: a route that takes query
        # values reads all of it, and the HTTP server bounds neither. The
        # query is counted as it came, never decoded here.
        if len(path) + len(scope.get("query_string") or b"") > _PATH_MAX_CHARS:
            await x.answer(414, _PATH_TOO_LONG, close=True)
            return
        logged = path.startswith(_LOGGED_PREFIXES)
        started_at = time.monotonic() if logged else 0.0
        try:
            await self._handle(scope, receive, x, headers, cookies)
        except Exception as exc:
            if x.cut:
                # The app saw the disconnect that followed the cut.
                logger.debug("request body cut: %s after the cut on %s", type(exc).__name__, path)
                return
            if not logged or x.started or db_unavailable(exc):
                raise
            client = scope.get("client")
            logger.exception("DASH %s %s → 500 EXCEPTION (%.3fs) from %s: %s",
                             scope.get("method"), path, time.monotonic() - started_at,
                             client[0] if client else "?", exc)
            await x.answer(500, _SERVER_ERROR)
            return
        if logged and logger.isEnabledFor(logging.DEBUG):
            client = scope.get("client")
            logger.debug("DASH %s %s → %s (%.3fs) from %s", scope.get("method"), path,
                         x.status, time.monotonic() - started_at, client[0] if client else "?")

    async def _handle(self, scope, receive, x: _Exchange, headers: Headers, cookies: dict):
        request = Request(scope)
        for judge in (_render_refusal, _session_refusal, _service_key_refusal, _origin_refusal):
            refusal = judge(request)
            if refusal is not None:
                x.answered = True
                await refusal(scope, receive, lambda m: x.forward(m, own=True))
                return
        # A person's key and the public routes (``auth/api_keys.py``): judged
        # and verified before the body is read.
        from auth import api_keys
        refusal = await api_keys.gate(request)
        if refusal is not None:
            x.answered = True
            await refusal(scope, receive, lambda m: x.forward(m, own=True))
            return

        routed = scope_routed_path(scope)
        full, narrowable = body_cap(scope.get("method", ""), routed)
        unauth = config.MAX_UNAUTH_BODY_BYTES
        lift, ceiling = None, 0
        if routed.startswith("/v1/webhooks/"):
            from api.events import webhook_body
            ceiling = min(_backstop(), max(full, webhook_body.ceiling()))
            lift = lambda: min(ceiling, scope.get(webhook_body.SCOPE_KEY) or 0)
        too_large = _TOO_LARGE
        if scope.get("method") == "POST" and _ONE_REQUEST_UPLOAD.match(routed):
            from api.media.uploads import one_request_too_large
            too_large = json.dumps({"detail": one_request_too_large()}).encode()
        cap = _BodyCap(
            min(unauth, full) if narrowable and unauth > 0 else full, full,
            lambda: credential_state(request, cookies, routed),
            lift=lift, ceiling=ceiling, too_large=too_large,
        )

        declared = headers.get("content-length")
        if declared is not None:
            try:
                size = int(declared)
            except ValueError:
                size = -1
            if cap.declared_exceeded(size):
                await x.answer(*cap.refusal(), close=True)
                return
            x.body_open = size != 0
        else:
            x.body_open = "chunked" in (headers.get("transfer-encoding") or "").lower()

        deadline = _BodyDeadline(_times_body(routed))

        async def timed_receive():
            if not deadline.timed:
                return await receive()
            try:
                async with asyncio.timeout(deadline.wait_s()):
                    return await receive()
            except TimeoutError:
                deadline.timed = False
                if cap.proven():
                    return await receive()
                x.cut = True
                if not x.started:
                    await x.answer(408, _BODY_TIMEOUT, close=True)
                return {"type": "http.disconnect"}

        async def capped_receive():
            if x.cut:
                return {"type": "http.disconnect"}
            message = await timed_receive()
            if message["type"] != "http.request" or not message.get("more_body", False):
                # The body is complete: a later read waits for the
                # disconnect, which is never timed.
                deadline.timed = False
                x.body_open = False
            if message["type"] == "http.request":
                cap.received += len(message.get("body", b""))
                if cap.exceeded(cap.received):
                    x.cut = True
                    scope["otodock.body_cut"] = True
                    if not x.started:
                        await x.answer(*cap.refusal(), close=True)
                    return {"type": "http.disconnect"}
            return message

        await self.app(scope, capped_receive, x.app_send)


def register_middlewares(app):
    """Attach the platform middleware and the stamped 500.
    ``app.install_db_unavailable_guards`` runs after this and stays outermost."""
    app.add_middleware(PlatformHttpMiddleware)
    app.add_exception_handler(Exception, _server_error)

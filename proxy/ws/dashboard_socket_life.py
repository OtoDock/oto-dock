"""The edges of a dashboard socket's life, beside its connection class: who may open and
keep one (the handshake's Origin rule and close codes, the revalidation of an open
socket on demand and on offboarding) and what its close rescues from the notify queue
(the server kicks kept, the undrained delegate results' wakes stored again)."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

import psycopg
from fastapi import WebSocket

from core.events.input_queue import _connections_by_user
from core.events.stream_pump import store_chat_wake
from storage import database as task_store
from ws import wire_events as wire

logger = logging.getLogger("otodock")


def revalidate_user(user_sub: str) -> int:
    """Run the throttled revalidation of every open socket of ``user_sub``
    now instead of at its next tick. Returns how many sockets were woken."""
    conns = list(_connections_by_user.get(user_sub, ()))
    for conn in conns:
        conn._last_authz_check = 0.0
        conn._recheck_wake.set()
    return len(conns)


async def _on_offboard(event) -> None:
    revalidate_user(event.sub)


def register_offboarding() -> None:
    """Subscribe the sockets to the offboarding event (called by the lifespan)."""
    from services.agents import offboarding
    offboarding.subscribe("dashboard-sockets", _on_offboard, priority=15)


def _park_delegate_result(item: dict, kept: dict | None = None) -> bool:
    """Store again the wake of an undrained ``task_result_prompt`` (its
    handler never ran; its row is the send's transaction's): the record it
    was claimed from goes back as it was (``put_back``), else a wake for the
    one the result is for (``kept``: ``store_chat_wake``'s ``person``, ``by``
    and ``role``; nobody when not given) (close-rescue). Synchronous store
    work: run via ``run_db``."""
    _cid = item.get("chat_id") or ""
    record = item.get("record")
    if isinstance(record, dict):
        return bool(task_store.put_back(_cid, [record]))
    return store_chat_wake(_cid, item.get("result_prompt") or "", **(kept or {}))


async def _extract_server_kicks(
        queue: asyncio.Queue, *,
        kept_for: Callable[[dict], Awaitable[dict]] | None = None) -> list[dict]:
    """Drain a dying connection's notify queue, keeping only `_server_kick`
    items (the close-rescue path). A kick is a freshly-spawned chat's durable FIRST TURN:
    it waits in the per-connection queue while the viewed chat's turn occupies
    the main loop, and the queue dies with the connection — a refresh or
    network blip mid-turn silently dropped it ("my first message never got
    answered").

    An undrained `task_result_prompt` is NOT re-derivable state — it is the
    one-shot carrier of a delegate result's wake routed via this socket. Its
    record goes back on its chat (else a wake for whom ``kept_for`` names:
    the one the result is for, its creator and role, ``_wake_for``; nobody
    when not given), so the next warmup/turn replays it. Everything
    else in the queue is live-push-only state that a reconnect re-derives; it
    is dropped exactly as a dead queue always did.

    The queue drain itself is synchronous (one atomic step on the loop, see
    the close path's comment); only the parking writes await the DB executor.
    """
    from storage.pg import run_db
    kicks: list[dict] = []
    to_park: list[dict] = []
    while True:
        try:
            item = queue.get_nowait()
        except asyncio.QueueEmpty:
            break
        if not isinstance(item, dict):
            continue
        if item.get("type") == wire.NOTIFY_SERVER_KICK:
            kicks.append(item)
        elif item.get("type") == wire.NOTIFY_TASK_RESULT_PROMPT:
            if item.get("chat_id") and item.get("result_prompt"):
                to_park.append(item)
    for item in to_park:
        _cid = item.get("chat_id") or ""
        try:
            kept = await kept_for(item) if kept_for is not None else None
            stored = await run_db(_park_delegate_result, item, kept)
            logger.info(
                "WS dashboard close-rescue: delegate result for "
                "chat=%s %s",
                _cid[:8], 'parked as wake' if stored else 'NOT parked'
            )
        except (psycopg.Error, ValueError):
            logger.warning(
                "WS dashboard close-rescue: failed to park delegate "
                "result for chat=%s", _cid[:8], exc_info=True,
            )
    return kicks


# The close codes of the handshake: 4001 no valid session, 4003 a foreign
# Origin (both before accept, so a browser sees a failed handshake), 4403 a
# session held by the forced password change or 2FA enrolment (after accept,
# so the dashboard reads the code and moves the tab to that screen). The
# periodic revalidation of an open socket closes with 4001 and 4403 too.
WS_CLOSE_SESSION = 4001


WS_CLOSE_ORIGIN = 4003


WS_CLOSE_GATE = 4403


_ORIGIN_WARN_EVERY_S = 60.0


_ORIGIN_WARN_MAX = 256


_origin_warned: dict[str, float] = {}


def _dashboard_origin_ok(websocket: WebSocket) -> bool:
    """The Origin rule of the cookie-authenticated socket: a client that
    sends no Origin carries no ambient cookie (not a
    browser page) and passes; ``null`` or an empty value never; otherwise the
    origin must be the request's own, the ``DASHBOARD_PUBLIC_URL`` origin, or
    name the host the request was sent to (a page cannot set ``Host`` on a
    WebSocket handshake): LAN addresses, the Android app, installs with no
    public URL."""
    from urllib.parse import urlsplit

    import config
    from api.media.ui import request_origin

    origin = websocket.headers.get("origin")
    if origin is None:
        return True
    o = origin.strip().lower()
    if not o or o == "null":
        return False
    if o == request_origin(websocket).lower():
        return True
    public = (config.DASHBOARD_PUBLIC_URL or "").strip().rstrip("/")
    if public:
        p = urlsplit(public)
        if p.scheme and p.netloc and o == f"{p.scheme}://{p.netloc}".lower():
            return True
    host = (websocket.headers.get("host") or "").strip().lower()
    try:
        return bool(host) and urlsplit(o).netloc == host
    except ValueError:
        return False


def _warn_refused_origin(websocket: WebSocket) -> None:
    origin = (websocket.headers.get("origin") or "")[:200]
    now = time.monotonic()
    if now - _origin_warned.get(origin, 0.0) < _ORIGIN_WARN_EVERY_S:
        return
    if len(_origin_warned) >= _ORIGIN_WARN_MAX:
        _origin_warned.clear()
    _origin_warned[origin] = now
    logger.warning(
        "Dashboard socket refused for Origin %r (Host %r): the page is not on this "
        "platform's address. If this is your own dashboard, keep the Host header at "
        "the reverse proxy or set DASHBOARD_PUBLIC_URL to the address people use.",
        origin, (websocket.headers.get("host") or "")[:200])

"""How long a session counts as alive: the liveness tables a session token is judged by (held,
starting, closing, the token's floor) and the idle timeout the reapers close a session after,
read once per tick and cached. Whether a token is refused (``session_token_refusal``) stays in
``session_state`` beside the reloaded state it reads."""

import logging
import time

import psycopg

import config
from core.session import session_closing

logger = logging.getLogger("otodock")


# ---------------------------------------------------------------------------
# The reapers' two settings: one read per tick, off the loop, cached
# ---------------------------------------------------------------------------

_IDLE_TIMEOUT_TTL_S = 60.0


_STOCK_GET_IDLE_TIMEOUT = config.get_idle_timeout
_STOCK_GET_SESSION_TIMEOUT = config.get_session_timeout


# A setting's (getter, value, monotonic time), by its name: the getter is kept
# so a replaced config getter (tests) never sees a value cached for another.
_setting_cache: dict[str, tuple] = {}


def _read_strict(key: str, fallback: int) -> int:
    """A platform setting without its getter's error fallback: a database
    error raises, so it is never cached as the setting."""
    from storage import database as _db
    val = _db.get_platform_setting(key)
    try:
        return int(val) if val else fallback
    except (TypeError, ValueError):
        return fallback


async def _cached_setting(name: str, getter, stock, key: str, fallback: int) -> int:
    """``getter``'s value, read on the DB executor and cached for
    ``_IDLE_TIMEOUT_TTL_S``. A failed read serves the last good value
    (``fallback`` when there is none yet) and is not cached."""
    hit = _setting_cache.get(name)
    now = time.monotonic()
    if hit is not None and hit[0] is getter and now - hit[2] < _IDLE_TIMEOUT_TTL_S:
        return hit[1]
    from storage.pg import run_db
    try:
        value = await (run_db(_read_strict, key, fallback) if getter is stock else run_db(getter))
    except psycopg.Error:
        logger.warning("%s read failed; using the last known value", name, exc_info=True)
        if hit is not None and hit[0] is getter:
            return hit[1]
        return fallback
    _setting_cache[name] = (getter, value, now)
    return value


async def cached_idle_timeout() -> int:
    """The unified idle timeout for a reaper tick, read on the DB executor
    and cached for ``_IDLE_TIMEOUT_TTL_S``. A failed read serves the last good
    value (the env fallback when there is none yet) and is not cached."""
    return await _cached_setting("idle timeout", config.get_idle_timeout, _STOCK_GET_IDLE_TIMEOUT,
                                 "session_idle_timeout", config.PERSISTENT_SESSION_TIMEOUT)


async def cached_turn_ceiling() -> int:
    """The per-turn ceiling (``config.get_session_timeout``), read and cached
    as the idle timeout is: the terminal reaper reads it once a pass."""
    return await _cached_setting("turn ceiling", config.get_session_timeout, _STOCK_GET_SESSION_TIMEOUT,
                                 "session_timeout", config.CLAUDE_TIMEOUT)


def turn_ceiling_now() -> int:
    """The turn ceiling the last pass read, with no read of its own:
    ``config.CLAUDE_TIMEOUT`` before any pass filled it, so never 0 then. A
    changed setting is seen one pass late."""
    hit = _setting_cache.get("turn ceiling")
    return hit[1] if hit is not None and hit[0] is config.get_session_timeout else config.CLAUDE_TIMEOUT


# ---------------------------------------------------------------------------
# Session liveness: the one authority a session token is judged by
# ---------------------------------------------------------------------------
#
# A session token is accepted only while its session is live, and a token
# minted for an earlier life of the same session id is refused
# (``middleware.py``, the app proxy, the tunnel, the phone relay, the
# principal resolver all ask here). Live means: a layer registry, the
# interactive registry or the headless exec pool holds the id (held), or the
# id is starting or closing inside its window. The tables are per process
# and never persisted: after a restart a session is live again only once a
# layer holds it (a satellite's report marks its sessions starting for the
# re-adoption window).

# The window a session stays live after its registry pop: at least the
# close's own waits (10 s local, 15 s remote), so the Stop hook and a last
# MCP call of a closing session resolve.
CLOSING_WINDOW_S = 30.0


# The mark of a session re-adopted from a satellite's report after a restart
# stands this long at most. A start in flight is its own word
# (``session_closing.starting``).
READOPT_MARK_TTL_S = 180.0


_SWEEP_EVERY_S = 60.0


_starting: dict[str, float] = {}       # session_id -> monotonic deadline


_closing: dict[str, float] = {}        # session_id -> monotonic deadline


_headless_live: set[str] = set()       # the headless exec pool's sids


_session_token_floor: dict[str, int] = {}   # session_id -> the iat floor (epoch s)


_next_sweep = 0.0


# The one clock the tables read (a test advances it).
_now = time.monotonic


def mark_starting(session_id: str, ttl_s: float) -> None:
    """The session is starting: live for ``ttl_s`` seconds or until
    :func:`clear_starting`. Marked again to extend a long start."""
    if session_id:
        _starting[session_id] = _now() + ttl_s


def clear_starting(session_id: str) -> None:
    _starting.pop(session_id, None)


def marked_starting(session_id: str) -> bool:
    """A mark of :func:`mark_starting` stands for the id."""
    return _in_window(_starting, session_id, _now())


def is_starting(session_id: str) -> bool:
    """A layer is starting this session right now, or its machine's report
    is awaited (:func:`mark_starting`)."""
    return session_closing.start_in_flight(session_id) or marked_starting(session_id)


def mark_closing(session_id: str, ttl_s: float | None = None) -> None:
    """The session's registry entry was just popped: live for the closing
    window so the hooks and MCP calls of its last moments resolve."""
    if session_id:
        _closing[session_id] = _now() + (CLOSING_WINDOW_S if ttl_s is None else ttl_s)


def mark_headless_live(session_id: str) -> None:
    if session_id:
        _headless_live.add(session_id)


def clear_headless_live(session_id: str) -> None:
    _headless_live.discard(session_id)


def session_is_held(session_id: str) -> bool:
    """A layer registry, the interactive registry or the headless exec pool
    holds the id: a process (or its record) exists for it."""
    if not session_id:
        return False
    if session_id in _headless_live:
        return True
    from core.session import interactive_session
    if interactive_session.get(session_id) is not None:
        return True
    from core.session.session_manager import find_layer_for_session
    return find_layer_for_session(session_id) is not None


def _in_window(table: dict[str, float], session_id: str, now: float) -> bool:
    deadline = table.get(session_id)
    if deadline is None:
        return False
    if deadline < now:
        table.pop(session_id, None)
        return False
    return True


def _sweep_liveness(now: float) -> None:
    """Drop marks past their deadline and the floors of sessions nothing
    holds or marks; once a minute, from a liveness read."""
    global _next_sweep
    if now < _next_sweep:
        return
    _next_sweep = now + _SWEEP_EVERY_S
    for table in (_starting, _closing):
        for sid in [s for s, deadline in table.items() if deadline < now]:
            table.pop(sid, None)
    for sid in [s for s in _session_token_floor
                if s not in _starting and s not in _closing
                and not session_closing.start_in_flight(s) and not session_is_held(s)]:
        _session_token_floor.pop(sid, None)


def session_is_live(session_id: str) -> bool:
    """True while the session is held, or starting or closing inside its
    window."""
    if not session_id:
        return False
    now = _now()
    _sweep_liveness(now)
    return (
        session_is_held(session_id)
        or is_starting(session_id)
        or _in_window(_closing, session_id, now)
    )


def reset_liveness_for_tests() -> None:
    _starting.clear()
    _closing.clear()
    _headless_live.clear()
    _session_token_floor.clear()

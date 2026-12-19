"""The sign-in denylist: logout is this device only.

A dashboard session cookie is a JWT that lives to its expiry (and the
sliding refresh re-mints it while used), so deleting the cookie alone left
a copy valid. Every cookie carries the id of its SIGN-IN (``jti``, kept by
every re-mint of that sign-in); a logout revokes that id, and every reader
of the cookie (``auth.providers.validate_session_jwt``) refuses it from then
on, while the person's other devices stay signed in. Revoked ids are kept
in memory for the cookie's remaining life and in ``revoked_session_ids`` so
they survive a restart. A cookie minted before cookies carried ``jti``
takes a legacy id derived from its subject and issue time: every re-mint of
that sign-in shares it too.

A per-person floor ends every other sign-in of a person at once ("Sign out
everywhere else"): every cookie issued in an earlier second is refused but
the kept sign-in's. It is read where the denylist is, so a session's pass,
an API key and a document token never meet it. The floor lives in two
``users`` columns and here; the person's token epoch (``users.token_epoch_at``,
``auth.providers``) is what an admin's "sign out everywhere" moves.
"""

from __future__ import annotations

import logging
import threading
import time

logger = logging.getLogger("otodock.auth")

_revoked: dict[str, float] = {}    # sign-in id -> expiry (epoch seconds)
_floors: dict[str, tuple[int, str]] = {}   # person -> (floor, whole seconds; the kept sign-in id)
_lock = threading.Lock()           # read on the loop and on executor threads
_next_sweep = 0.0
_SWEEP_EVERY_S = 3600.0
# A revoked id is kept at least this long: a copy of the sign-in re-minted
# under a longer cookie lifetime than today's (an admin shortened it) must
# not outlive its revocation.
MIN_RETENTION_S = 30 * 86400.0


def session_cookie_id(payload: dict) -> str:
    """The sign-in id a cookie carries, or the legacy id of a cookie minted
    before cookies carried one (its subject and issue time: the re-mints of
    one sign-in share it, and so do two sign-ins of one person in the same
    second, the safe direction)."""
    jti = payload.get("jti")
    if isinstance(jti, str) and jti:
        return jti
    return f"legacy:{payload.get('sub') or ''}@{payload.get('iat') or 0}"


def _sweep(now: float) -> None:
    global _next_sweep
    if now < _next_sweep:
        return
    _next_sweep = now + _SWEEP_EVERY_S
    for cookie_id in [c for c, until in _revoked.items() if until < now]:
        _revoked.pop(cookie_id, None)


def refused(payload: dict) -> bool:
    """Whether this cookie's sign-in was ended: its id on the denylist, or
    its issue time before its person's floor while it is not the kept
    sign-in. Every reader of the cookie asks it through
    ``auth.providers.validate_session_jwt``."""
    cookie_id = session_cookie_id(payload)
    if is_revoked(cookie_id):
        return True
    return below_floor(str(payload.get("sub") or ""), cookie_id, payload.get("iat"))


def below_floor(sub: str, cookie_id: str, iat: object) -> bool:
    """A sign-in issued in an earlier second than its person's floor, and
    not the one the floor keeps. Whole seconds, as the token epoch: a
    cookie issued in the floor's own second passes."""
    with _lock:
        floor = _floors.get(sub)
    if floor is None:
        return False
    at, keep = floor
    if keep and cookie_id == keep:
        return False
    return not isinstance(iat, int) or iat < at


def set_floor(sub: str, at: int, keep: str) -> None:
    """Put the person's floor in force at once; the caller writes its row."""
    with _lock:
        _floors[sub] = (int(at), keep or "")


def is_revoked(cookie_id: str) -> bool:
    now = time.time()
    with _lock:
        _sweep(now)
        until = _revoked.get(cookie_id)
        return until is not None and until >= now


def revoke(payload: dict, *, lifetime_s: float) -> str:
    """Revoke the sign-in ``payload`` belongs to, in memory at once; the
    caller writes its row (``api/auth/sign_ins.end_sign_in``) off the loop. ``lifetime_s`` is
    the cookie lifetime: a re-mint of the same sign-in may outlive the
    presented cookie's ``exp`` by up to that much (``MIN_RETENTION_S`` at
    least, for a copy minted under a longer lifetime). Returns the id."""
    cookie_id = session_cookie_id(payload)
    now = time.time()
    exp = payload.get("exp")
    expires_at = max(float(exp) if isinstance(exp, (int, float)) else now,
                     now + max(lifetime_s, MIN_RETENTION_S))
    with _lock:
        _revoked[cookie_id] = expires_at
    return cookie_id


def denied_until(cookie_id: str) -> float:
    """Until when a denied id is kept (0 when it is not denied): the row the
    caller writes keeps it as long."""
    with _lock:
        return _revoked.get(cookie_id, 0.0)


def load() -> None:
    """Reload the denylist and the floors at boot, after the schema is in
    place (synchronous: call it on the DB executor). Expired rows are
    dropped."""
    from storage.identity import db_session_revocations, db_sign_ins
    now = time.time()
    rows = db_session_revocations.load_live(now)
    floors = db_sign_ins.floors()
    with _lock:
        for cookie_id, expires_at in rows:
            _revoked[cookie_id] = expires_at
        for sub, at, keep in floors:
            _floors[sub] = (at, keep)
    if rows:
        logger.info("Reloaded %d revoked sign-in(s)", len(rows))
    if floors:
        logger.info("Reloaded %d sign-in floor(s)", len(floors))


# A sign-in's row is written at most this often (``api/auth/sign_ins``):
# "last used" is at most this old.
TOUCH_EVERY_S = 300.0
_TOUCH_MAX = 20_000
_touched: dict[str, float] = {}    # sign-in id -> when its row was last written


def touch_due(cookie_id: str, now: float | None = None) -> bool:
    """Whether the sign-in's row is due a write, marking it written now when
    it is. Bounded: the map is cleared when full (a few rows written early)."""
    now = time.monotonic() if now is None else now
    with _lock:
        last = _touched.get(cookie_id)
        if last is not None and now - last < TOUCH_EVERY_S:
            return False
        if len(_touched) >= _TOUCH_MAX:
            _touched.clear()
        _touched[cookie_id] = now
        return True


def reset_for_tests() -> None:
    global _next_sweep
    with _lock:
        _revoked.clear()
        _floors.clear()
        _touched.clear()
        _next_sweep = 0.0

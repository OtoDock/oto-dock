"""Where a person is signed in: one row per sign-in (``sign_ins``).

A row is made at a sign-in's first use and touched again at most every few
minutes (``api/auth/sign_ins.record_use``); it goes when its sign-in ends or
lapses. The device is a label from a closed set of words: no address and no
part of the request's header is kept. The person's sign-in floor (two
``users`` columns) is read and written here too.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from storage.pg import get_conn

# The user agent is cut before it is matched: a label is a closed set of words,
# so a long header costs nothing and nothing of it is kept.
_UA_MAX = 512

_APP_ANDROID = "OtoDock app on Android"
_APP_IPHONE = "OtoDock app on iPhone"
_APP_IPAD = "OtoDock app on iPad"
_APP_MAC = "OtoDock app on Mac"
A_BROWSER = "A browser"
# The platform setting that holds the instant of 2.1's first start (the epoch
# step's done mark, ``storage/identity/schema.py``): the list says for one
# cookie lifetime after it that a sign-in made before may be missing.
SINCE_SETTING = "sign_ins_since"
A_PROGRAM = "A program"

# In order: the first match names the browser (Edge and Opera carry
# "Chrome", Chrome carries "Safari").
_BROWSERS: tuple[tuple[str, str], ...] = (
    (r"\bEdg(?:e|A|iOS)?/", "Edge"),
    (r"\bOPR/|\bOpera\b", "Opera"),
    (r"\bSamsungBrowser/", "Samsung Internet"),
    (r"\bFirefox/|\bFxiOS/", "Firefox"),
    (r"\bChrome/|\bCriOS/", "Chrome"),
    (r"\bVersion/[\d.]+.*\bSafari/", "Safari"),
)
_SYSTEMS: tuple[tuple[str, str], ...] = (
    (r"\biPad\b", "iPad"),
    (r"\biPhone\b|\biPod\b", "iPhone"),
    (r"\bAndroid\b", "Android"),
    (r"\bCrOS\b", "ChromeOS"),
    (r"\bWindows\b", "Windows"),
    (r"\bMacintosh\b|\bMac OS X\b", "Mac"),
    (r"\bLinux\b|\bX11\b", "Linux"),
)


def device_label(user_agent: str) -> str:
    """The words a person reads for a sign-in's device: "Chrome on
    Windows", "OtoDock app on Android", or "A browser" / "A program" when
    the header names nothing known. A hint: it decides nothing."""
    ua = (user_agent or "")[:_UA_MAX]
    if re.search(r"\bAndroid\b", ua) and "; wv)" in ua:
        return _APP_ANDROID
    # An Apple web view (the iOS app, also run on a Mac) carries no Safari
    # token; Safari itself and every other browser on Apple systems do.
    if "AppleWebKit/" in ua and "Safari/" not in ua:
        if re.search(r"\biPad\b", ua):
            return _APP_IPAD
        if re.search(r"\b(?:iPhone|iPod)\b", ua):
            return _APP_IPHONE
        if re.search(r"\bMacintosh\b", ua):
            return _APP_MAC
    browser = next((name for pattern, name in _BROWSERS if re.search(pattern, ua)), "")
    system = next((name for pattern, name in _SYSTEMS if re.search(pattern, ua)), "")
    if browser and system:
        return f"{browser} on {system}"
    if browser or system or "Mozilla/" in ua:
        return A_BROWSER
    return A_PROGRAM


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def touch(sub: str, sign_in_id: str, iat: int, exp: int, user_agent: str) -> bool:
    """Record a use of the sign-in ``sign_in_id``: its row made at its first
    use (its device labelled then, once), its last use, and the issue time
    and expiry of the newest cookie of it seen. True when the row is new.
    A person deleted meanwhile has no row to hang it on: nothing is written."""
    now = _now_iso()
    with get_conn() as conn:
        row = conn.execute(
            "INSERT INTO sign_ins (id, user_sub, device, created_at, last_used_at, iat, exp) "
            "SELECT %s, %s, %s, %s, %s, %s, %s WHERE EXISTS (SELECT 1 FROM users WHERE sub = %s) "
            "ON CONFLICT (id) DO UPDATE SET last_used_at = EXCLUDED.last_used_at, "
            "iat = GREATEST(sign_ins.iat, EXCLUDED.iat), exp = GREATEST(sign_ins.exp, EXCLUDED.exp) "
            "WHERE sign_ins.user_sub = EXCLUDED.user_sub "
            "RETURNING (xmax = 0) AS inserted",
            (sign_in_id, sub, device_label(user_agent), now, now, int(iat), int(exp), sub),
        ).fetchone()
        conn.commit()
    return bool(row and row["inserted"])


def rows_of(sub: str) -> list[dict]:
    """The person's sign-in rows, newest use first."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT id, user_sub, device, created_at, last_used_at, iat, exp FROM sign_ins "
            "WHERE user_sub = %s ORDER BY last_used_at DESC, id",
            (sub,),
        ).fetchall()
    return [dict(r) for r in rows]


def delete(sub: str, sign_in_ids: list[str]) -> int:
    """Remove these rows of the person (a row of another person is never
    named by a list of the person's own)."""
    if not sign_in_ids:
        return 0
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM sign_ins WHERE user_sub = %s AND id = ANY(%s)", (sub, list(sign_in_ids)))
        conn.commit()
    return cur.rowcount


def floors() -> list[tuple[str, int, str]]:
    """Every person's sign-in floor: (sub, floor in whole seconds, kept id)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT sub, sign_in_floor_at, sign_in_floor_keep FROM users "
            "WHERE sign_in_floor_at IS NOT NULL"
        ).fetchall()
    return [(r["sub"], int(r["sign_in_floor_at"]), r["sign_in_floor_keep"] or "") for r in rows]


def end_one(sub: str, sign_in_id: str, denied_until: float) -> None:
    """One sign-in ended, in one transaction: its id on the denylist, its
    row, and the push registrations it made."""
    from storage.automation import notification_store
    from storage.identity import db_session_revocations
    with get_conn() as conn:
        db_session_revocations.add(sign_in_id, sub, denied_until, conn=conn)
        conn.execute("DELETE FROM sign_ins WHERE user_sub = %s AND id = %s", (sub, sign_in_id))
        notification_store.delete_push_subscriptions_of(sub, sign_in_ids=[sign_in_id], conn=conn)
        conn.commit()


def end_others(sub: str, floor_at: int, keep: str, denied: list[tuple[str, float]]) -> None:
    """Every sign-in of the person but ``keep`` ended, in one transaction: the
    floor, the listed ones on the denylist, their rows, and every push
    registration but the kept sign-in's."""
    from storage.automation import notification_store
    from storage.identity import db_session_revocations
    with get_conn() as conn:
        conn.execute("UPDATE users SET sign_in_floor_at = %s, sign_in_floor_keep = %s WHERE sub = %s",
                     (int(floor_at), keep or None, sub))
        for sign_in_id, until in denied:
            db_session_revocations.add(sign_in_id, sub, until, conn=conn)
        conn.execute("DELETE FROM sign_ins WHERE user_sub = %s AND id <> %s", (sub, keep or ""))
        notification_store.delete_push_subscriptions_of(sub, keep_sign_in=keep or "", conn=conn)
        conn.commit()


def end_all(sub: str, *, unless_since: float | None = None) -> bool:
    """Every sign-in, session pass and API key of the person ended, in one
    transaction: the token epoch moved to now, every row and every push
    registration gone. ``unless_since`` (seconds) asks whether an earlier
    ask already landed: when the stored epoch is at or after it, nothing
    moves and the answer is False. A caller's instant never becomes an
    epoch: an epoch is the server's own now."""
    from storage.automation import notification_store
    from storage.identity import db_users
    with get_conn() as conn:
        row = conn.execute("SELECT token_epoch_at FROM users WHERE sub = %s FOR UPDATE",
                           (sub,)).fetchone()
        if row is None:
            conn.rollback()
            return False
        if unless_since is not None and _at_or_after(row["token_epoch_at"], unless_since):
            conn.rollback()
            return False
        db_users.bump_token_epoch(sub, conn=conn)
        conn.execute("DELETE FROM sign_ins WHERE user_sub = %s", (sub,))
        notification_store.delete_push_subscriptions_of(sub, conn=conn)
        conn.commit()
    return True


def _at_or_after(stamp: str | None, instant: float) -> bool:
    """A stored epoch (ISO text) compared as a time."""
    if not stamp:
        return False
    try:
        return datetime.fromisoformat(stamp).timestamp() >= instant
    except (TypeError, ValueError):
        return False

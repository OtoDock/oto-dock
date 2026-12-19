"""Where a person is signed in, what each sign-out event ends, and the routes
that list and end a person's sign-ins.

A sign-in is one browser or app signed in to the dashboard. Its row is made at
its first use (``record_use``) and is live while its cookie would pass
(``auth.providers.sign_in_current``) and could still be unexpired. The admin's
"sign out everywhere" and a lowered platform role move the person's token epoch
(``end_every_sign_in``). Attaches to the shared core-auth router."""

import asyncio
import hashlib
import logging
import time
from datetime import datetime

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse

import config
from api.auth._router import router
from auth import session_revocation, token_holder
from auth.providers import (
    UserContext,
    clear_session_cookie,
    get_current_user,
    mask_email,
    require_human,
)
from core.background import spawn
from services.agents import offboarding_sessions
from storage import database as task_store
from storage.identity import db_sign_ins
from storage.pg import run_db

logger = logging.getLogger("otodock")

# A row's last use is written at most every few minutes, so a sign-in used
# within this margin may look older than it is.
_TOUCH_MARGIN_S = 300


def row_ref(sign_in_id: str) -> str:
    """The name a row has on the wire: a sign-in's id is never shown (a
    legacy id holds its person's sub)."""
    return hashlib.sha256(sign_in_id.encode()).hexdigest()[:16]


def _row_live(user: dict, row: dict, lifetime_s: int, now: float) -> bool:
    """A row whose sign-in a cookie could still be presented for: its
    sign-in passes the cookie's rule, and the newest cookie seen, or one
    re-minted at its last use, is unexpired."""
    from auth.providers import sign_in_current
    if not sign_in_current(user, row["id"], int(row["iat"])):
        return False
    last_used = datetime.fromisoformat(row["last_used_at"]).timestamp()
    return max(int(row["exp"]), last_used + lifetime_s) + _TOUCH_MARGIN_S > now


def live_rows(sub: str) -> list[dict]:
    """The person's live sign-in rows, newest use first; the dead ones are
    deleted as they are read. Synchronous: on the DB executor."""
    user = task_store.get_user(sub)
    if not user:
        return []
    from auth import license
    if license.seat_locked(user):
        # Kept for the seat's return: the rank reads their last use.
        return []
    lifetime_s = config.get_jwt_expiry_hours() * 3600
    now = time.time()
    rows = db_sign_ins.rows_of(sub)
    live = [r for r in rows if _row_live(user, r, lifetime_s, now)]
    dead = [r["id"] for r in rows if r["id"] not in {x["id"] for x in live}]
    if dead:
        db_sign_ins.delete(sub, dead)
    return live


async def record_use(sub: str, sign_in_id: str, payload: dict, user_agent: str) -> None:
    """A sign-in was used: its row is made or touched, and a new row sweeps
    the person's dead ones, so a person who never opens the list keeps
    none. Best effort: a failure is logged and the request never waits."""
    def _job() -> None:
        if db_sign_ins.touch(sub, sign_in_id, int(payload["iat"]), int(payload["exp"]), user_agent):
            live_rows(sub)
    try:
        await run_db(_job)
    except Exception:  # noqa: BLE001  # the list's write never fails a request
        logger.debug("A sign-in's use was not recorded", exc_info=True)


def list_for(sub: str, current_id: str) -> dict:
    """The person's sign-ins as the list shows them. Synchronous: on the DB
    executor."""
    rows = [{"id": row_ref(r["id"]), "device": r["device"], "last_used_at": r["last_used_at"],
             "current": bool(current_id) and r["id"] == current_id}
            for r in live_rows(sub)]
    return {"sign_ins": rows}


NOT_SAVED = "The sign-out was not saved. Try again."
# A row's end that was not saved is held in memory until a restart: the person
# finishes it with the act whose write is the floor or the epoch.
NOT_SAVED_ROW = "The sign-out was not saved. Press Sign out everywhere else."
NOT_SAVED_ROW_ADMIN = "The sign-out was not saved. Press Sign Out Everywhere."
# A password form's sign-out runs before the password is set.
NOT_SAVED_PASSWORD = "The sign-out was not saved. Your password is unchanged. Try again."
NOT_SAVED_PASSWORD_ADMIN = "The sign-out was not saved. The user's password is unchanged. Try again."
ENDED = "This browser or app was already signed out."


def _signed_in(user: UserContext | None) -> UserContext:
    """A person signed in to the dashboard: a person at the keyboard
    (``require_human``) whose request carries its own sign-in, so no bearer,
    no render and no master key reaches a route that lists or ends
    sign-ins."""
    u = require_human(user)
    if not u.sign_in_id:
        raise HTTPException(status_code=403, detail="This needs a person who is signed in, not an API key.")
    return u


async def _target(u: UserContext, sub: str) -> dict:
    """The person an admin acts on: an admin signed in, a person who exists,
    and never the owner unless the admin is the owner. What an admin may not
    end, they do not list."""
    if not u.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    target = await asyncio.to_thread(task_store.get_user, sub)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if target.get("is_owner") and not u.is_owner:
        raise HTTPException(status_code=403, detail="Cannot sign out the owner")
    return target


async def _find_row(sub: str, ref: str) -> dict:
    """The row of ``sub`` named ``ref``: only that person's rows are read, so
    a ref of another person's sign-in is not found."""
    for row in await run_db(live_rows, sub):
        if row_ref(row["id"]) == ref:
            return row
    raise HTTPException(status_code=404, detail=ENDED)


async def _end_one_or_503(sub: str, row: dict, not_saved: str) -> None:
    try:
        await end_sign_in(sub, row["id"], exp=row["exp"])
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("A sign-out was not saved")
        raise HTTPException(status_code=503, detail=not_saved) from exc


@router.get("/v1/users/me/sign-ins")
async def my_sign_ins(request: Request, user: UserContext | None = Depends(get_current_user)):
    """Where the person is signed in. The sign-in asking is in it from its
    first look (its row's write is otherwise a job of its own)."""
    u = _signed_in(user)
    user_agent = request.headers.get("user-agent", "")

    def _job() -> dict:
        lifetime_s = config.get_jwt_expiry_hours() * 3600
        db_sign_ins.touch(u.sub, u.sign_in_id, u.sign_in_iat, u.sign_in_iat + lifetime_s, user_agent)
        return list_for(u.sub, u.sign_in_id)
    return await run_db(_job)


@router.post("/v1/users/me/sign-ins/{ref}/sign-out")
async def sign_out_one_of_mine(ref: str, user: UserContext | None = Depends(get_current_user)):
    """Sign one of the person's own browsers or apps out. The one this
    request comes from is signed out as a logout is."""
    u = _signed_in(user)
    row = await _find_row(u.sub, ref)
    await _end_one_or_503(u.sub, row, NOT_SAVED_ROW)
    response = JSONResponse(content={"status": "ok"})
    if row["id"] == u.sign_in_id:
        clear_session_cookie(response)
    return response


@router.post("/v1/users/me/sign-out-others")
async def sign_out_my_others(user: UserContext | None = Depends(get_current_user)):
    """Sign every other browser and app of the person out; this one stays,
    and no API key, session pass or running chat ends."""
    u = _signed_in(user)
    try:
        ended = await end_other_sign_ins(u.sub, u.sign_in_id)
    except Exception as exc:
        logger.exception("Signing the other devices out was not saved")
        raise HTTPException(status_code=503, detail=NOT_SAVED) from exc
    return {"status": "ok", "ended": ended}


@router.get("/v1/admin/users/{sub}/sign-ins")
async def a_persons_sign_ins(sub: str, user: UserContext | None = Depends(get_current_user)):
    """Where a person is signed in, read by an admin."""
    u = _signed_in(user)
    await _target(u, sub)
    return await run_db(list_for, sub, "")


@router.post("/v1/admin/users/{sub}/sign-ins/{ref}/sign-out")
async def sign_out_one_of_theirs(sub: str, ref: str,
                                 user: UserContext | None = Depends(get_current_user)):
    """An admin signs one browser or app of a person out; the person's other
    sign-ins, keys and running chats go on."""
    u = _signed_in(user)
    target = await _target(u, sub)
    row = await _find_row(sub, ref)
    await _end_one_or_503(sub, row, NOT_SAVED_ROW_ADMIN)
    logger.info("Admin %s signed one device of %s out", mask_email(u.email),
                mask_email(target["email"]))
    return {"status": "ok"}


async def end_sign_in(sub: str, sign_in_id: str, *, exp: object = None) -> None:
    """Sign one sign-in out: its id on the denylist at once, then in one
    write its denylist row, its row and the push registrations it made;
    its dashboard sockets, its editor's socket and its voice conversation
    are judged again now. Nothing else of the person ends. Raises when the
    write failed (the denylist holds in memory until a restart)."""
    hours = await run_db(config.get_jwt_expiry_hours)
    session_revocation.revoke({"jti": sign_in_id, "exp": exp}, lifetime_s=hours * 3600)
    await run_db(db_sign_ins.end_one, sub, sign_in_id, session_revocation.denied_until(sign_in_id))
    await _judge_again(sub)


async def end_other_sign_ins(sub: str, keep: str) -> int:
    """Sign every other sign-in of the person out and keep ``keep`` ("" for
    a reset by email or by an admin: none kept): the floor refuses every
    cookie issued in an earlier second, the listed ones go on the denylist
    too (a re-mint in the floor's own second keeps its id), their rows and
    every push registration but the kept sign-in's go, and the person's
    sockets, editors and voice conversations are judged again. No epoch
    moves: no session's pass, API key or running chat ends. Raises when the
    write failed (the floor holds in memory until a restart). Returns how
    many listed sign-ins ended."""
    hours = await run_db(config.get_jwt_expiry_hours)
    listed = [r for r in await run_db(db_sign_ins.rows_of, sub) if r["id"] != keep]
    # The floor's second is read where it is put in force, with no await
    # between: a cookie renewed while the rows were read is ended too.
    at = int(time.time())
    session_revocation.set_floor(sub, at, keep)
    denied = []
    for row in listed:
        session_revocation.revoke({"jti": row["id"], "exp": row["exp"]}, lifetime_s=hours * 3600)
        denied.append((row["id"], session_revocation.denied_until(row["id"])))
    await run_db(db_sign_ins.end_others, sub, at, keep, denied)
    await _judge_again(sub)
    return len(listed)


async def end_every_sign_in(sub: str, username: str, reason: str, *,
                            unless_since: float | None = None) -> bool:
    """Move the person's token epoch and act on it at once: every cookie,
    agent session token and API key made before it is refused (the holder
    cache forgets the person, so no cached pass outlives the move), their
    listed sign-ins and push registrations go (each device registers again
    at its next launch), their open sockets, editors and voice
    conversations are judged again now, and their warm chats close in a job
    of their own (the next message starts them again with fresh tokens),
    which no caller waits for. A cookie minted after the move, in the same
    second or later, passes. ``unless_since``: an earlier ask landed when
    the epoch is at or after it, and then nothing moves. True when the
    epoch moved."""
    if not await asyncio.to_thread(db_sign_ins.end_all, sub, unless_since=unless_since):
        return False
    await end_live(sub, username, reason)
    return True


async def end_live(sub: str, username: str, reason: str) -> None:
    """The live half of a sign-out, after the store refuses the person's
    tokens: the holder cache forgets the person, their open sockets, editors
    and voice conversations are judged again now, and their warm chats close
    in a job of their own. A seat lock calls it alone: it ends nothing in
    the store."""
    token_holder.forget(sub)
    await _judge_again(sub)
    spawn(offboarding_sessions.close_person_sessions(sub, username, reason),
          name="close sessions", owner="sign-ins")


async def _judge_again(sub: str) -> None:
    """The person's open sockets judge their sign-in again now: the
    dashboard's, the editor's and the voice conversation's."""
    from api.media import wopi
    from ws import dashboard as dashboard_ws, duplex
    dashboard_ws.revalidate_user(sub)
    wopi.forget_person(sub)
    await duplex.recheck_person(sub)


@router.post("/v1/admin/users/{sub}/sign-out-everywhere")
async def admin_sign_out_everywhere(
    sub: str,
    user: UserContext | None = Depends(get_current_user),
):
    """End every sign-in and every agent session token of a person: their
    token epoch moves, so the cookies and tokens minted before it are
    refused everywhere, their warm chats close (the next message starts
    them again with fresh tokens) and their open dashboard sockets close
    at once. A person's decision on the Users page, never a bearer's; an
    admin may sign themselves out everywhere too."""
    u = _signed_in(user)
    target = await _target(u, sub)
    await end_every_sign_in(sub, target.get("username") or "", "signed_out")
    logger.info("Admin %s signed %s out everywhere", mask_email(u.email), mask_email(target['email']))
    return {"status": "ok"}

"""The cloud's licence push: on a hosted install, OtoDock's controller sends
the licence to ``POST /v1/admin/license`` with a key of its own
(``OTODOCK_LICENSE_PUSH_TOKEN``) and reads the licence in force with
``GET /v1/admin/license``. A self-hosted install answers both as before.

The key is a bearer no session, tool, person or admin holds: the sandbox's
environment is built from a fixed list, and no route answers a setting's
value. The routes are on the main listener, where the controller arrives. A
call whose socket peer is a trusted hop (the install's edge, a reverse
proxy) or, in a container, the Docker gateway is refused before the key is
read, whatever forwarding headers it carries, and so is a call on the
internal listener; wrong keys are counted per peer. What protects a licence is, in order,
OtoDock's signature, this install's id in it, a number above the one in
force, its expiry, and the key: a stolen key alone changes nothing.

Every push and every seat pass run under one lock (``seat_lock.LOCK``), so of
two pushes at once the second reads the first's number.
"""

from __future__ import annotations

import hmac
import logging

from fastapi import HTTPException, Request

import config
from auth import lan_check, license as L, rate_limiter
from storage.pg import run_db

logger = logging.getLogger("otodock")

PUSH_BUCKET = "license_push"

THROUGH_A_HOP = "A licence is not taken through a proxy or from a session."
WRONG_KEY = "The licence push key is missing or wrong."
TOO_MANY = "Too many wrong keys from this address. Try again later."
NOT_SIGNED = "This licence is not signed by OtoDock."
NOT_CLOUD = "This licence is not a cloud licence."
OTHER_INSTALL = "This licence is for another install."
EXPIRED = "This licence has expired."
OLDER = "A newer licence is in force."
SAME_NUMBER = "This licence has the same number as the one in force."

APPLY_FAILED = "The licence is stored. Applying it failed. Send it again."


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    return header[7:].strip() if header[:7].lower() == "bearer " else ""


def presented(request: Request) -> bool:
    """Whether the request carries a bearer: on a hosted install the paste
    route then judges a push, never the person behind a cookie."""
    return bool(_bearer(request))


def _authorize(request: Request) -> None:
    """Where the call came from (the socket's peer: a forwarded address names
    nobody here), then the key. Raises."""
    address = lan_check.resolve(request.scope)
    if address.internal or lan_check.address_is_shared(address.peer):
        raise HTTPException(status_code=403, detail=THROUGH_A_HOP)
    allowed, retry = rate_limiter.check_rate_limit(PUSH_BUCKET, address.peer)
    if not allowed:
        raise HTTPException(status_code=429, detail=TOO_MANY, headers={"Retry-After": str(retry)})
    key, given = config.LICENSE_PUSH_TOKEN, _bearer(request)
    if not (key and given and hmac.compare_digest(
            given.encode("utf-8", "surrogatepass"), key.encode("utf-8", "surrogatepass"))):
        rate_limiter.record_attempt(PUSH_BUCKET, address.peer)
        logger.warning("A licence push with a wrong key was refused (from %s)", address.peer)
        raise HTTPException(status_code=401, detail=WRONG_KEY)


def _state(lic: L.LicenseInfo) -> dict:
    from services.billing import relay_client
    return {"install_id": relay_client.get_install_id(), "sequence": lic.sequence, "plan": lic.plan,
            "user_limit": lic.max_users, "agent_limit": lic.agent_limit,
            "expiry_date": lic.expiry_date}


def _refused(detail: str) -> HTTPException:
    return HTTPException(status_code=409, detail=detail)


def _judge_and_store(token: str) -> dict:
    """The checks in order, each refusal before any write; then the store.
    On the DB executor, under the push lock."""
    from services.billing import relay_client
    if not token or not L.verify_license_token(token):
        raise _refused(NOT_SIGNED)
    lic = L.read_cloud_licence(token)
    if lic is None:
        raise _refused(NOT_CLOUD)
    if lic.install_id != relay_client.get_install_id():
        raise _refused(OTHER_INSTALL)
    expiry = L._parse_iso(lic.expiry_date)
    if expiry is None or expiry <= L._effective_now():
        raise _refused(EXPIRED)
    in_force = L._cloud_license()
    if lic.sequence < in_force.sequence:
        raise _refused(OLDER)
    if lic.sequence == in_force.sequence:
        if token != L.get_license_key().strip():
            raise _refused(SAME_NUMBER)
        return {"status": "in force", **_state(in_force)}
    L.set_license_key(token)
    logger.info("A cloud licence was pushed: plan %s, number %d", lic.plan, lic.sequence)
    return {"status": "stored", **_state(lic)}


async def push(request: Request, token: str) -> dict:
    """A push on a hosted install: the answer is the licence in force and what
    the seat pass left. The pass runs after a stored licence and after the
    licence in force sent again, so a push whose pass failed is finished by
    sending it again (503 until then)."""
    from api.auth import seat_lock
    _authorize(request)
    async with seat_lock.LOCK:
        answer = await run_db(_judge_and_store, (token or "").strip())
        try:
            await seat_lock.reconcile()
        except Exception as exc:
            logger.exception("A pushed licence is stored and its seat pass failed")
            raise HTTPException(status_code=503, detail=APPLY_FAILED) from exc
        return {**answer, **await run_db(seat_lock.state)}


async def read(request: Request) -> dict:
    """The licence in force (the controller reads the install's id there
    before the first licence, and the number after a restore)."""
    from api.auth import seat_lock
    _authorize(request)

    def _job() -> dict:
        return {**_state(L._cloud_license()), **seat_lock.state()}
    return await run_db(_job)

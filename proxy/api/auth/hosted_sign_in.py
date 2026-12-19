"""Signing in on a hosted install (``config.OTODOCK_CLOUD``): OtoDock's
account service vouches for each single sign-on with claims in the verified
ID token, and the install has no setup page. A self-hosted install never
reads these claims.

The claims are the platform's contract, and the account service follows it:

- ``otodock_membership``: ``{"install_id": <this install's id>, "role":
  "admin" | "creator" | "member", "owner": true | false}``, read at every
  sign-in with an OtoDock account. The role counts where a sign-in makes
  the account alone, in the one write that makes it: an account the install
  holds keeps the role its admins gave it, and one removed while a sign-in
  ran is made anew with the claim's role. ``owner``
  names the one account that may sign in while the install has no account,
  and it becomes the owner.
- ``amr`` (RFC 8176), read when the install asks for two factors
  (``require_2fa``): one of ``hwk`` or ``swk`` (a passkey), ``otp`` (an
  authenticator app) or ``mfa``. A password with an email code (``pwd``,
  ``email``) is refused. The account service sends ``otp`` for an
  authenticator app alone, and ``mfa`` only when a passkey or an
  authenticator app was one of the factors.

Every check runs before the users row is written. An account made by single
sign-on signs in that way alone: its passkey and the app's exchange are the
account service's (``refuse_another_method``). A person invited by email
signs in with a password, as on any install.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from fastapi import HTTPException
from psycopg.errors import LockNotAvailable

import config
from auth import license as L
from auth.providers import mask_email
from auth.providers.base import AuthResult
from storage import database as task_store
from storage.pg import run_db

logger = logging.getLogger("otodock")

MEMBERSHIP_CLAIM = "otodock_membership"
ROLES = frozenset({"admin", "creator", "member"})
SECOND_FACTORS = frozenset({"hwk", "swk", "otp", "mfa"})

NOT_A_MEMBER = "Your account is not a member of this OtoDock. Ask its owner to invite you."
OWNER_EXISTS = "This OtoDock already has its owner."
OWNER_FIRST = "The owner of this OtoDock signs in first."
SECOND_FACTOR = ("This OtoDock asks for a passkey or an authenticator app. Add one to your "
                 "OtoDock account, then sign in again.")
OTODOCK_ACCOUNT = "Sign in with your OtoDock account."


def membership(claims: dict, install_id: str) -> dict | None:
    """The membership claim when it names this install with a known role:
    ``{"role", "owner"}``, else None."""
    claim = claims.get(MEMBERSHIP_CLAIM)
    if not isinstance(claim, dict) or not install_id or claim.get("install_id") != install_id:
        return None
    role, owner = claim.get("role"), claim.get("owner", False)
    if not isinstance(role, str) or role not in ROLES or not isinstance(owner, bool):
        return None
    return {"role": role, "owner": owner}


def second_factor(claims: dict) -> bool:
    """Whether the sign-in used a passkey or an authenticator app (``amr``)."""
    amr = claims.get("amr")
    return isinstance(amr, list) and any(isinstance(v, str) and v in SECOND_FACTORS for v in amr)


@dataclass(frozen=True)
class Admitted:
    """What the callback writes: the role a new account is made with (the
    claim's, or admin for the owner; an account the install holds keeps its
    own, ``upsert_user(keep_role=True)``), the account as the install holds
    it (None for a new member), and whether this sign-in made the owner."""
    role: str
    existing: dict | None
    made_owner: bool


def _refused(detail: str, result: AuthResult, why: str) -> HTTPException:
    logger.warning("Hosted sign-in refused for %s: %s", mask_email(result.email), why)
    return HTTPException(status_code=403, detail=detail)


def _facts() -> tuple[str, bool]:
    from services.billing import relay_client
    return relay_client.get_install_id(), task_store.get_platform_setting("require_2fa") == "1"


async def admit(result: AuthResult, existing: dict | None) -> Admitted:
    """Judge one single sign-on on a hosted install; raises 403 with the
    person's sentence. Writes nothing but the owner's row, on an install
    with no account."""
    claims = result.id_claims or {}
    install_id, two_factors = await run_db(_facts)
    member = membership(claims, install_id)
    if member is None:
        raise _refused(NOT_A_MEMBER, result, "no membership of this install")
    if two_factors and not second_factor(claims):
        raise _refused(SECOND_FACTOR, result, "no passkey or authenticator app")
    if existing:
        # Before the callback's write, which stamps the sign-in the rank reads.
        if L.seat_locked(existing):
            raise _refused(L.NO_SEAT, result, "no seat on the plan")
        return Admitted(member["role"], existing, False)
    if not member["owner"]:
        if await run_db(task_store.count_users) == 0:
            raise _refused(OWNER_FIRST, result, "the owner has not signed in yet")
        return Admitted(member["role"], None, False)
    try:
        sub = await run_db(task_store.create_first_owner, result.email,
                           result.display_name or result.name, None, sub=result.sub,
                           auth_provider=result.auth_provider, name=result.name)
    except LockNotAvailable as exc:
        raise HTTPException(status_code=503, detail="Busy. Try again in a few seconds.",
                            headers={"Retry-After": "5"}) from exc
    row = await run_db(task_store.get_user, result.sub)
    if sub is None:
        # The same owner signing in twice at once finds the row the first made.
        if row and row.get("is_owner"):
            return Admitted("admin", row, False)
        raise _refused(OWNER_EXISTS, result, "an owner claim on an install that has accounts")
    logger.info("Hosted sign-in: %s is the owner", mask_email(result.email))
    return Admitted("admin", row, True)


def refuse_at_sign_in(user_row: dict, auth_provider: str) -> None:
    """On a hosted install a person with no seat on the plan does not sign
    in, and an account made by single sign-on signs in that way alone (its
    passkeys live at the account service); raises 403."""
    if not config.OTODOCK_CLOUD:
        return
    if L.seat_locked(user_row):
        raise HTTPException(status_code=403, detail=L.NO_SEAT)
    made = str(user_row.get("auth_provider") or "")
    if made.startswith("oidc:") and not auth_provider.startswith("oidc:"):
        raise HTTPException(status_code=403, detail=OTODOCK_ACCOUNT)

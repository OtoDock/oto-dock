"""API key generation, hashing, and verification.

Key format: ``otok_<base64-32>`` where the prefix part (first 12 chars after
``otok_``) is stored plaintext for UI display + DB index. The full key is
bcrypt-hashed at rest. Plaintext is returned ONCE on creation.

Used by the webhook trigger fire endpoints, by the key principal of the
public routes (``auth/api_keys.py``) and by the key CRUD endpoints. Master
``PROXY_API_KEY`` is REJECTED here — it never authenticates a key route
(security boundary between internal ops and external callers).

This module reads the storage layer (``storage.identity.api_key_store``) and adds:

  - cryptographically random key generation
  - bcrypt password hashing
  - prefix-then-hash lookup pattern
  - scope+owner cross-check on verification
  - ``last_used_at`` async update (best-effort, doesn't block fire path)
"""

import asyncio
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

import bcrypt
import psycopg

import config
from core.background import spawn
from storage.automation import notification_store
from storage.identity import api_key_store

logger = logging.getLogger("otodock.api-keys")


# Public prefix on raw keys — makes them grep-able in code dumps and
# scannable by secret detectors (think `git secrets`, GitGuardian).
KEY_PUBLIC_PREFIX = "otok_"

# How many chars after "otok_" we store + index for display. 12 chars of
# base64 = ~72 bits of entropy = effectively zero collision probability.
KEY_INDEX_PREFIX_LEN = 12


# The permission scopes of a user_api_keys row: ``triggers`` fires the
# person's webhooks; the rest reach the public routes
# (``auth/api_key_endpoints.py``).
ALL_USER_PERMISSIONS = ["triggers", "chat", "tasks", "files", "notifications"]
ENABLED_USER_PERMISSIONS_V1 = set(ALL_USER_PERMISSIONS)
# Minting a key with any of these, or one that runs without asking, takes
# the password or the second step again (``auth.confirm.confirm_human``).
CONFIRMED_USER_PERMISSIONS = frozenset(ALL_USER_PERMISSIONS) - {"triggers"}
# A new key's lifetime, in days.
KEY_MAX_DAYS = 365
# A task's run has nobody to ask, so ``tasks`` goes only with a key made to
# run without asking: refused at the mint, checked again on the task routes.
TASKS_PERMISSION = "tasks"
TASKS_NEED_UNASKED = ("The tasks permission needs a key that may run without asking. "
                      "A task runs with nobody to ask.")

# The two kinds of key (``user_api_keys``, ``agent_api_keys``).
KEY_KIND_USER = "user"
KEY_KIND_AGENT = "agent"

# The platform setting that switches every key off for the install ("1").
KEYS_OFF_SETTING = "api_keys_off"
_KEYS_OFF_TTL_S = 5.0
_keys_off_cache: tuple[bool, float] = (False, 0.0)


# Permissions valid for agent_api_keys — same v1 scope.
ALL_AGENT_PERMISSIONS = ["triggers"]
ENABLED_AGENT_PERMISSIONS_V1 = {"triggers"}


# =====================================================================
# Key generation
# =====================================================================


def _generate_raw_key() -> tuple[str, str]:
    """Mint a new ``otok_<random32>`` key.

    Returns ``(raw_key, prefix)``. The raw key is shown to the user once and
    never stored. The prefix (12 chars after ``otok_``) is stored plaintext
    in the DB for indexed lookup + UI display.
    """
    # 32 bytes of entropy → 43 base64 chars (urlsafe, no padding).
    body = secrets.token_urlsafe(32)
    raw = f"{KEY_PUBLIC_PREFIX}{body}"
    prefix = body[:KEY_INDEX_PREFIX_LEN]
    return raw, prefix


def _hash_key(raw_key: str) -> str:
    """bcrypt-hash a raw key. Cost factor 12 is plenty for this use case."""
    return bcrypt.hashpw(raw_key.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("ascii")


def _check_key(raw_key: str, hashed: str) -> bool:
    """Constant-time bcrypt compare. False on any error (bad hash format etc.)."""
    try:
        return bcrypt.checkpw(raw_key.encode("utf-8"), hashed.encode("utf-8"))
    except (ValueError, TypeError):
        return False


# =====================================================================
# Permission validation
# =====================================================================


def validate_user_permissions(perms: list[str]) -> list[str]:
    """Validate + canonicalise user-key permissions.

    Drops unknown values, deduplicates. Empty list is valid (key is useless
    until at least one permission is added). Raises ValueError if any
    requested permission isn't enabled in v1.
    """
    seen = set()
    out: list[str] = []
    for p in perms:
        if not isinstance(p, str):
            continue
        p = p.strip()
        if not p or p in seen:
            continue
        if p not in ALL_USER_PERMISSIONS:
            raise ValueError(f"Unknown user permission: {p!r}")
        if p not in ENABLED_USER_PERMISSIONS_V1:
            raise ValueError(
                f"The permission {p!r} cannot be given yet. A key can have: "
                f"{sorted(ENABLED_USER_PERMISSIONS_V1)}"
            )
        seen.add(p)
        out.append(p)
    return out


def validate_agent_permissions(perms: list[str]) -> list[str]:
    seen = set()
    out: list[str] = []
    for p in perms:
        if not isinstance(p, str):
            continue
        p = p.strip()
        if not p or p in seen:
            continue
        if p not in ALL_AGENT_PERMISSIONS:
            raise ValueError(f"Unknown agent permission: {p!r}")
        if p not in ENABLED_AGENT_PERMISSIONS_V1:
            raise ValueError(
                f"The permission {p!r} cannot be given yet. A key can have: "
                f"{sorted(ENABLED_AGENT_PERMISSIONS_V1)}"
            )
        seen.add(p)
        out.append(p)
    return out


# =====================================================================
# Creation
# =====================================================================


def create_agent_key(
    *, agent: str, name: str, permissions: list[str], created_by: str,
) -> tuple[dict, str]:
    """Mint a new agent API key. Returns ``(row_dict, raw_key)``.

    The raw_key MUST be shown to the user once and never persisted. The row
    contains the prefix (for display) + hashed key.
    """
    perms = validate_agent_permissions(permissions or ["triggers"])
    if not perms:
        raise ValueError("At least one permission required")
    if not name or not name.strip():
        raise ValueError("Key name required")
    raw_key, prefix = _generate_raw_key()
    key_hash = _hash_key(raw_key)
    row = api_key_store.create_agent_api_key(
        agent=agent, name=name.strip(),
        key_hash=key_hash, prefix=prefix,
        permissions=perms, created_by=created_by,
    )
    logger.info("Minted agent_api_key id=%s agent=%s by=%s", row['id'][:8], agent, created_by[:8])
    return row, raw_key


def create_user_key(
    *, user_sub: str, name: str, permissions: list[str], expires_in_days: int,
    agents: list[str] | None = None, run_without_asking: bool = False,
) -> tuple[dict, str]:
    perms = validate_user_permissions(permissions or ["triggers"])
    if not perms:
        raise ValueError("Choose at least one permission.")
    if not name or not name.strip():
        raise ValueError("Give the key a name.")
    if not 1 <= int(expires_in_days) <= KEY_MAX_DAYS:
        raise ValueError(f"A key lasts from 1 to {KEY_MAX_DAYS} days.")
    if TASKS_PERMISSION in perms and not run_without_asking:
        raise ValueError(TASKS_NEED_UNASKED)
    expires_at = (datetime.now(timezone.utc) + timedelta(days=int(expires_in_days))).isoformat()
    raw_key, prefix = _generate_raw_key()
    key_hash = _hash_key(raw_key)
    row = api_key_store.create_user_api_key(
        user_sub=user_sub, name=name.strip(),
        key_hash=key_hash, prefix=prefix,
        permissions=perms, agents=sorted(set(agents or [])), expires_at=expires_at,
        run_without_asking=bool(run_without_asking),
    )
    logger.info("Minted user_api_key id=%s user=%s scopes=%s agents=%s days=%s",
                row['id'][:8], user_sub[:8], ",".join(perms), len(agents or []), expires_in_days)
    return row, raw_key


# =====================================================================
# A key's standing: the install switch, the expiry, the person's sign-in
# =====================================================================


def keys_switched_off() -> bool:
    """Whether an admin switched keys off for the install. Synchronous; the
    answer is kept a few seconds."""
    global _keys_off_cache
    now = time.monotonic()
    if _keys_off_cache[1] > now:
        return _keys_off_cache[0]
    from storage import database as task_store
    off = task_store.get_platform_setting(KEYS_OFF_SETTING) == "1"
    _keys_off_cache = (off, now + _KEYS_OFF_TTL_S)
    return off


def clear_keys_off_cache() -> None:
    global _keys_off_cache
    _keys_off_cache = (False, 0.0)


def _iso(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_pre_2_0(row: dict) -> bool:
    """A user key minted before keys had an expiry: no expiry, and only an
    act after the update that moves its person's token epoch ends it."""
    return not row.get("expires_at")


SIGNED_OUT_EVERYWHERE = "This key ended when its account was signed out everywhere."

def _signed_out_since_update(user: dict) -> bool:
    """The person's token epoch moved after 2.1's first start (its stamp,
    the epoch step's done mark): an admin's "Sign out everywhere", the
    command line's or a lowered platform role. The epoch step of that start
    dates every epoch it writes before its own stamp, so the update itself
    ends no key made before 2.0. The stamp is read only for a person with
    an epoch."""
    epoch = _iso(user.get("token_epoch_at"))
    if epoch is None:
        return False
    from storage import database as task_store
    from storage.identity import db_sign_ins
    stamp = _iso(task_store.get_platform_setting(db_sign_ins.SINCE_SETTING))
    return stamp is not None and epoch > stamp


def key_row_refusal(row: dict, kind: str = KEY_KIND_USER, user: dict | None = None) -> str:
    """Why this key may not be used now ("" when it may): revoked, switched
    off for the install, expired, or its person is gone or was signed out
    everywhere since the key was made (a password change ends no key). A
    key made before 2.0 ends only at a sign-out everywhere after the update.
    ``user`` is the person's row, read by the caller. Synchronous."""
    if row.get("revoked_at"):
        return "This key was revoked."
    if keys_switched_off():
        return "API keys are switched off on this platform."
    if kind != KEY_KIND_USER:
        return ""
    expires = _iso(row.get("expires_at"))
    if expires is not None and expires <= datetime.now(timezone.utc):
        return "This key has expired."
    from auth import license
    if user and license.seat_locked(user):
        return license.NO_SEAT_KEY
    if is_pre_2_0(row):
        return SIGNED_OUT_EVERYWHERE if user and _signed_out_since_update(user) else ""
    if not user:
        return "This key's account is gone."
    created = _iso(row.get("created_at"))
    from auth.providers import session_cookie_current
    if created is None or not session_cookie_current(user, {"iat": int(created.timestamp())}):
        return SIGNED_OUT_EVERYWHERE
    return ""



# =====================================================================
# Verification
# =====================================================================


class KeyMismatch(Exception):
    """Raised when bearer auth fails verification.

    ``code`` is one of:
      - ``"format"``    — token doesn't start with otok_ / wrong length
      - ``"master"``    — token is the master PROXY_API_KEY (rejected here)
      - ``"unknown"``:  no live key under the prefix matches (none stored,
                          revoked, or a bcrypt mismatch: one code, so a guesser
                          learns nothing from which of the three it was)
      - ``"scope"``     — key found but scope/owner doesn't match the URL
      - ``"permission"``— key valid but lacks the required permission scope
      - ``"standing"``  — revoked meanwhile, switched off, expired, or its
                          person's sign-in ended (``key_row_refusal``)
    """

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


def _strip_bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    if not authorization.lower().startswith("bearer "):
        return None
    token = authorization.split(" ", 1)[1].strip()
    return token or None


def verify_bearer_for_agent(
    authorization: str | None,
    *,
    agent: str,
    required_permission: str = "triggers",
) -> dict:
    """Verify a Bearer token for an agent-scoped webhook URL.

    Raises KeyMismatch on any failure. Returns the matching agent_api_keys
    row on success.

    Master PROXY_API_KEY is explicitly rejected here — webhook surface is
    least-privilege only.
    """
    token = _strip_bearer(authorization)
    if not token:
        raise KeyMismatch("format", "Bearer token required")
    if config.is_master_key(token):
        raise KeyMismatch("master", "Master key not accepted on webhook endpoints")
    if not token.startswith(KEY_PUBLIC_PREFIX):
        raise KeyMismatch("format", f"Key must start with {KEY_PUBLIC_PREFIX}")
    body = token[len(KEY_PUBLIC_PREFIX):]
    if len(body) < KEY_INDEX_PREFIX_LEN:
        raise KeyMismatch("format", "Key too short")
    prefix = body[:KEY_INDEX_PREFIX_LEN]

    candidates = api_key_store.get_agent_keys_by_prefix(prefix)
    matched: dict | None = None
    for row in candidates:
        if _check_key(token, row["key_hash"]):
            matched = row
            break
    if matched is None:
        raise KeyMismatch("unknown", "Invalid key")

    # Scope + owner cross-check: agent key must be for this exact agent.
    if matched.get("agent") != agent:
        raise KeyMismatch("scope", "Key does not authorize this agent")

    if not api_key_store.has_permission(matched, required_permission):
        raise KeyMismatch(
            "permission",
            f"Key lacks {required_permission!r} permission",
        )
    if key_row_refusal(matched, KEY_KIND_AGENT):
        raise KeyMismatch("standing", "Key may not be used now")

    # last_used_at update is best-effort; never block the fire path on it.
    _schedule_last_used_update("agent", matched["id"])
    return matched


def verify_bearer_for_user(
    authorization: str | None,
    *,
    username: str,
    required_permission: str = "triggers",
) -> dict:
    """Verify a Bearer token for a user-scoped webhook URL.

    The URL contains a username; we resolve it to the user_sub and require
    the key's user_sub matches.
    """
    token = _strip_bearer(authorization)
    if not token:
        raise KeyMismatch("format", "Bearer token required")
    if config.is_master_key(token):
        raise KeyMismatch("master", "Master key not accepted on webhook endpoints")
    if not token.startswith(KEY_PUBLIC_PREFIX):
        raise KeyMismatch("format", f"Key must start with {KEY_PUBLIC_PREFIX}")
    body = token[len(KEY_PUBLIC_PREFIX):]
    if len(body) < KEY_INDEX_PREFIX_LEN:
        raise KeyMismatch("format", "Key too short")
    prefix = body[:KEY_INDEX_PREFIX_LEN]

    # A segment may name one user by username and another by display name
    # (addresses written before 2026-09-19 carry the display name): the key
    # decides which of them the address means.
    target_subs = notification_store.resolve_username_candidates(username)
    if not target_subs:
        # User not found → reject with scope mismatch (don't leak user existence).
        raise KeyMismatch("scope", "Key does not authorize this user")

    candidates = api_key_store.get_user_keys_by_prefix(prefix)
    matched: dict | None = None
    for row in candidates:
        if _check_key(token, row["key_hash"]):
            matched = row
            break
    if matched is None:
        raise KeyMismatch("unknown", "Invalid key")

    if matched.get("user_sub") not in target_subs:
        raise KeyMismatch("scope", "Key does not authorize this user")

    if not api_key_store.has_permission(matched, required_permission):
        raise KeyMismatch(
            "permission",
            f"Key lacks {required_permission!r} permission",
        )
    from storage import database as task_store
    if key_row_refusal(matched, KEY_KIND_USER, task_store.get_user(matched["user_sub"])):
        raise KeyMismatch("standing", "Key may not be used now")

    _schedule_last_used_update("user", matched["id"])
    return matched


# =====================================================================
# Async last_used_at update (fire-and-forget)
# =====================================================================


def _schedule_last_used_update(kind: str, key_id: str) -> None:
    """Update last_used_at without blocking the request.

    If we're inside an asyncio loop, use asyncio.to_thread; otherwise just
    do it inline (test contexts).
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        if kind == "agent":
            api_key_store.update_agent_key_last_used(key_id)
        else:
            api_key_store.update_user_key_last_used(key_id)
        return

    async def _do():
        try:
            if kind == "agent":
                await asyncio.to_thread(api_key_store.update_agent_key_last_used, key_id)
            else:
                await asyncio.to_thread(api_key_store.update_user_key_last_used, key_id)
        except psycopg.Error as e:
            logger.warning("Failed to update last_used_at for %s key %s: %s", kind, key_id[:8], e)

    spawn(_do(), name="touch_last_used", owner="api_key_manager")


# =====================================================================
# Revocation
# =====================================================================


def revoke_agent_key(key_id: str) -> bool:
    return api_key_store.revoke_agent_api_key(key_id)


def revoke_user_key(key_id: str) -> bool:
    return api_key_store.revoke_user_api_key(key_id)

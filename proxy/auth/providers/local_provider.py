"""Local email + password authentication provider."""

import asyncio
import logging
import time

from auth.password import HashBusy, dummy_verify_async, verify_password_async
from auth.providers.base import AuthProvider, AuthResult
from auth.rate_limiter import (
    TARPIT_FORGET_S,
    check_account_tarpit,
    release_device_attempt,
    shadow_check_and_count,
    trusted_device_for,
)
from auth.totp import create_2fa_session_token
from storage import database as db
from storage.pg import run_db

logger = logging.getLogger("otodock")

_INVALID = "Invalid email or password"
SHARED_EMAIL = ("Two accounts use this email and this password. "
                "Ask an admin to reset the password of one of them.")


class _AccountLocks:
    """One ``asyncio.Lock`` per account around the tarpit check and the
    failure count, so concurrent guesses against one account each see the
    others' counts. Bound to the running loop (rebuilt when it changes: the
    test suite runs several loops); idle locks are dropped past the cap."""

    _MAX = 1024

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.locks: dict[str, asyncio.Lock] = {}

    def get(self, sub: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self.loop is not loop:
            self.loop, self.locks = loop, {}
        lock = self.locks.get(sub)
        if lock is None:
            if len(self.locks) >= self._MAX:
                for key in [k for k, v in self.locks.items() if not v.locked()]:
                    del self.locks[key]
            lock = self.locks[sub] = asyncio.Lock()
        return lock


_account_locks = _AccountLocks()
# An account the tarpit refused, until its delay lapses: a flood against it
# is answered from memory, not with a database read per request.
_tarpitted_until: dict[str, float] = {}


def _check_and_count(sub: str) -> tuple[bool, float]:
    """The tarpit check and, when it lets the attempt through, one failure
    counted BEFORE the password is checked (a right password clears it)."""
    ok, wait = check_account_tarpit(sub)
    if ok:
        db.record_failed_login(sub, forget_s=TARPIT_FORGET_S)
    return ok, wait


def _locked(wait_secs: float) -> AuthResult:
    return AuthResult(
        success=False,
        error=f"Too many failed attempts. Please wait {max(1, int(wait_secs))} seconds.",
        error_code="account_locked",
    )


async def _gate(user: dict, device: dict | None) -> tuple[AuthResult | None, str]:
    """The account's slow-down before its password is checked: the refusal,
    or None and the trusted device that vouched (then the device's own
    count stands for the account's)."""
    sub = user["sub"]
    device_key = trusted_device_for(device, user)
    if device_key:
        return None, device_key
    until = _tarpitted_until.get(sub, 0.0)
    now = time.monotonic()
    if until > now:
        return _locked(until - now), ""
    async with _account_locks.get(sub):
        ok, wait_secs = await run_db(_check_and_count, sub)
    if not ok:
        _tarpitted_until[sub] = time.monotonic() + wait_secs
        return _locked(wait_secs), ""
    _tarpitted_until.pop(sub, None)
    return None, ""


async def _give_back(user: dict, device_key: str) -> None:
    """The failure counted at the gate, given back: no password was wrong
    for this account."""
    if device_key:
        release_device_attempt(device_key)
    else:
        await run_db(db.undo_failed_login, user["sub"])


async def _cleared(user: dict, device_key: str) -> None:
    """The right password: the account's count is cleared."""
    if device_key:
        release_device_attempt(device_key)
    else:
        await run_db(db.clear_failed_logins, user["sub"])
    _tarpitted_until.pop(user["sub"], None)


def _signed_in(user: dict) -> AuthResult:
    sub = user["sub"]
    changed = user.get("password_changed_at") or ""
    if user.get("totp_enabled"):
        return AuthResult(success=True, requires_2fa=True,
                          totp_session_token=create_2fa_session_token(sub, changed),
                          sub=sub, auth_provider="local", password_changed_at=changed)
    return AuthResult(
        success=True,
        sub=sub,
        email=user["email"],
        name=user["name"],
        display_name=user.get("display_name", ""),
        role=user["role"],
        auth_provider="local",
        must_change_password=bool(user.get("must_change_password")),
        password_changed_at=changed,
    )


class LocalAuthProvider(AuthProvider):
    """Email + password authentication with optional TOTP 2FA."""

    async def authenticate(self, request_data: dict, *, device: dict | None = None) -> AuthResult:
        """Authenticate a local user.

        request_data: {"email": str, "password": str}. ``device``: the claims
        of the browser's trusted-device token, when it carries one
        (``rate_limiter.device_token_claims``). The password accounts with
        the email decide: none is a miss, one is today's sign-in, and of two
        or more the password picks the one it fits.
        """
        email = request_data.get("email", "").strip().lower()
        password = request_data.get("password", "")

        if not email or not password:
            return AuthResult(success=False, error="Email and password are required",
                              error_code="invalid_credentials")

        users = await run_db(db.users_with_email, email, password_accounts=True)
        if not users:
            # No password account has this email (none, a single sign-on
            # account, an account with no password yet). It meets the
            # slow-down an account meets, then a throwaway hash, so its
            # answers and their time match a password account's.
            ok, wait_secs = shadow_check_and_count(email)
            if not ok:
                return _locked(wait_secs)
            await dummy_verify_async()
            return AuthResult(success=False, error=_INVALID, error_code="invalid_credentials")
        if len(users) > 1:
            return await self._one_of(users, password, device)

        user = users[0]
        refused, device_key = await _gate(user, device)
        if refused is not None:
            return refused
        try:
            right = await verify_password_async(password, user["password_hash"])
        except HashBusy:
            # No password was checked: the attempt counted above is given back.
            await _give_back(user, device_key)
            raise
        # The failure result carries ``sub``, and ONLY a password account's
        # does, so the miss path never touches another auth-provider's row.
        if not right:
            return AuthResult(success=False, error=_INVALID,
                              error_code="invalid_credentials", sub=user["sub"])
        await _cleared(user, device_key)
        return _signed_in(user)

    async def _one_of(self, users: list[dict], password: str, device: dict | None) -> AuthResult:
        """Two or more password accounts share the email: each one's
        slow-down is checked, and the password is compared with each, one
        after another through the hash gate. It fits one: that account signs
        in. It fits several: refused, the person goes to an admin. It fits
        none: a failure counted on each."""
        gated: list[tuple[dict, str]] = []
        for user in users:
            refused, device_key = await _gate(user, device)
            if refused is not None:
                for passed, key in gated:
                    await _give_back(passed, key)
                return refused
            gated.append((user, device_key))
        fits: list[tuple[dict, str]] = []
        try:
            for user, device_key in gated:
                if await verify_password_async(password, user["password_hash"]):
                    fits.append((user, device_key))
        except HashBusy:
            for user, device_key in gated:
                await _give_back(user, device_key)
            raise
        if not fits:
            return AuthResult(success=False, error=_INVALID, error_code="invalid_credentials")
        for user, device_key in gated:
            if all(user is not f for f, _ in fits):
                await _give_back(user, device_key)
        if len(fits) > 1:
            for user, device_key in fits:
                await _cleared(user, device_key)
            return AuthResult(success=False, error=SHARED_EMAIL, error_code="email_shared")
        user, device_key = fits[0]
        await _cleared(user, device_key)
        return _signed_in(user)

    def get_login_url(self, **_) -> None:
        """Local auth uses a form, no redirect URL."""
        return None

    def get_logout_url(self, post_redirect: str | None = None) -> None:
        """Local logout just clears the session cookie."""
        return None

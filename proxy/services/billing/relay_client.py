"""Client seam to the OtoDock commercial relay (``api.otodock.io``).

LOCKED ARCHITECTURE. OtoDock's hosted OAuth ``client_secret`` and
vendor API keys live **only in the relay** — never in any install, self-hosted
*or* OtoDock-cloud. Every hosted operation routes through here; the relay holds
the secret, performs the privileged call, and returns only the user's own
tokens / data. This is the single chokepoint to the relay — nothing else in the
app talks to ``api.otodock.io`` directly.

Until this install is connected (not ``OTODOCK_AIR_GAPPED``) **and**
``OTODOCK_RELAY_BASE`` is set, every network method raises
:class:`RelayNotConfigured` so the API layer surfaces a clean "Hosted via
OtoDock isn't available yet" message. Every relay call goes through
``pinned_http`` on ``control_plane``: it never dials this machine's loopback
or link-local address (a base the environment's proxy carries keeps the
plain client).

RELAY ACCESS ≠ PAID LICENSE. Being connected (not ``OTODOCK_AIR_GAPPED``) and
NOT holding an ``offline_term`` key means "this install may talk to the relay."
Hosted OAuth is FREE for every TIER (community→enterprise) — near-zero cost; the
relay only brokers the handshake/refresh, API calls go user→vendor with the
user's own token. The one exception is the offline MODE: an ``offline_term``
(hand-issued enterprise / air-gapped) license gets NO relay at all — hosted OAuth
and ``api_key_relay`` are disabled (see :func:`relay_offered` /
:func:`license_allows_relay`). ``api_key_relay`` is additionally credit-gated.
The paid seat tier is the separate signed ``license_key`` (``auth/license.py``),
enforced LOCALLY and independent of the relay.

Two-level gating:
  * :func:`is_available` — connected (:func:`relay_offered`) AND a relay base is
    configured. The runtime (``mcp_registry`` env injection, refresh worker)
    checks this and falls back to clean sentinels when False.
  * ``hosted_oauth_active`` — gates on :func:`relay_offered` alone, so a
    connected-but-relay-unbuilt install still ROUTES a hosted connect into this
    seam and gets the explicit "not available yet" error (rather than silently
    falling back to self-managed and demanding an app credential it shouldn't).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import hmac
import json
import logging
import ssl
import threading
import time
from typing import TYPE_CHECKING, Any

import psycopg

import config
from storage.pg import get_conn, run_db

if TYPE_CHECKING:
    from collections.abc import Callable

    import httpx

logger = logging.getLogger("otodock.relay-client")


class RelayNotConfigured(RuntimeError):
    """A hosted operation was attempted but the relay isn't available yet.

    Either the install is ``OTODOCK_AIR_GAPPED`` or ``OTODOCK_RELAY_BASE`` is
    unset (the relay service is not built yet).
    """


class RelayError(RuntimeError):
    """The relay rejected a request. ``code`` is the relay's machine-readable
    reason (e.g. ``license_invalid`` / ``seat_exceeded`` / ``no_credit``)."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(message or code)


# Relay rejection codes → clear admin/user-facing messages. When the
# relay returns one of these, callers surface the mapped text instead of a raw
# 4xx so the operator knows exactly what to fix.
RELAY_ERROR_MESSAGES = {
    "license_invalid": (
        "This OtoDock license is not valid or has expired. "
        "An admin can check it in Setup, OtoDock."
    ),
    "seat_exceeded": (
        "This plan has reached its user limit. "
        "An admin can check the plan in Setup, OtoDock."
    ),
    "no_credit": (
        "The OtoDock credits are used up. "
        "An admin can check them in Setup, OtoDock."
    ),
    "not_connected": (
        "This install is not connected to an OtoDock account. "
        "An admin can connect it in Setup, OtoDock."
    ),
    "token_install_mismatch": (
        "This install's OtoDock connection no longer works. "
        "An admin can connect it again in Setup, OtoDock."
    ),
    "link_revoked": (
        "This install was disconnected from its OtoDock account. "
        "An admin can connect it again in Setup, OtoDock."
    ),
    "model_not_allowed": (
        "OtoDock does not host this model. "
        "Pick a hosted model, or use your own API key for it."
    ),
    "relay_busy": "OtoDock is busy right now. Try again in a minute.",
    "activation_limit_reached": (
        "This license is already active on another install. "
        "Deactivate it there first, or use Move license."
    ),
    "invalid_grant": (
        "The service no longer accepts this account. "
        "Connect the account again in User Settings, Integrations."
    ),
    "events_provider_unsupported": (
        "OtoDock cannot deliver this service's events yet. "
        "Set up its webhook in the service's own console instead."
    ),
    "bad_events_url": (
        "OtoDock could not use this install's events address. "
        "DASHBOARD_PUBLIC_URL must be a public https address."
    ),
    "events_host_changed": (
        "OtoDock sends this install's events to the address it first used. "
        "If the install moved, ask OtoDock support to reset it."
    ),
    "provider_not_app": (
        "OtoDock's GitHub App is not available right now. Try again in a minute."
    ),
    "bad_signature": (
        "OtoDock could not confirm that this install sent the request. "
        "Check this machine's clock first. It must be within five minutes of the real time. "
        "If it is, ask OtoDock support to reset this install's events. "
        "Events resume within an hour after that."
    ),
    "events_reset_needed": (
        "OtoDock can no longer confirm events for this install. "
        "Ask OtoDock support to reset them. Events resume within an hour after the reset."
    ),
    "rate_limited": (
        "OtoDock is busy with this install's requests. Try again in a minute."
    ),
}

# A refusal whose code has no sentence of its own.
_UNKNOWN_REFUSAL = "OtoDock could not do this right now. Try again later."

# What a connect's callback page says for the codes the relay sends back to
# this install (beside the service's own ``error``, passed through) and for
# the person declining on the service's page; any other code is shown as is.
CALLBACK_ERROR_MESSAGES = {
    "provider_disabled": "This way to sign in is not available right now. Try again later.",
    "exchange_failed": "The sign-in did not finish. Try again.",
    "no_code": "The sign-in did not finish. Try again.",
    "access_denied": "The sign-in was cancelled. Connect again to retry.",
}

# The relay's refusal of a call over one of its per-minute limits.
RATE_LIMITED = "rate_limited"


# A refusal the relay marks ``"reason": "switched_off"`` beside its code: a model or a
# service OtoDock switched off for a while, by the code it comes with.
RELAY_PAUSED_MESSAGES = {
    "model_not_allowed": (
        "OtoDock has paused this model for a while. "
        "Try again later, or pick another hosted model."
    ),
    "vendor_disabled": (
        "OtoDock has paused this service for a while. "
        "Try again later, or use your own API key."
    ),
}


def relay_error_message(code: str, default: str = "") -> str:
    """Map a relay rejection code to a user-facing message."""
    message = RELAY_ERROR_MESSAGES.get(code) if isinstance(code, str) else None
    if message:
        return message
    logger.warning("The OtoDock relay refused with a code that has no sentence: %r", code)
    return default or _UNKNOWN_REFUSAL


def relay_refusal_message(refusal: Any, default: str, *, endpoint_url: str | None) -> str:
    """The sentence for a provider call the relay refused, ``default`` for any
    other failure. The one reading of a passthrough's refusal: the Direct LLM
    chat's error and the titles' last attempt both take it.

    ``refusal`` is what the caller holds: the error the provider's SDK raised,
    an adapter's error that chains it, or the answer's body. ``endpoint_url`` is
    the base the call went to: one outside ``OTODOCK_RELAY_BASE`` keeps
    ``default``, since another server's ``detail`` is not the relay's code. The
    relay refuses with its code as the body's ``detail``. ``"reason":
    "switched_off"`` beside it marks a model or a service OtoDock paused for a
    while, which says so. Any other code reads as :func:`relay_error_message`,
    and a body with no code (a vendor's own error passed through carries
    ``error``) keeps ``default``."""
    base = (config.OTODOCK_RELAY_BASE or "").rstrip("/")
    if not base or not (endpoint_url or "").startswith(base + "/"):
        return default
    body = refusal if isinstance(refusal, dict) else _error_body(refusal)
    if not isinstance(body, dict) or not isinstance(body.get("detail"), str):
        return default
    code = body["detail"]
    if body.get("reason") == "switched_off" and code in RELAY_PAUSED_MESSAGES:
        return RELAY_PAUSED_MESSAGES[code]
    return relay_error_message(code, default)


def _error_body(error: Any) -> dict | None:
    """The answer's body an SDK's error carries (``.body``), on the error
    itself or on the one it chains: the adapters raise their own error
    ``from`` the SDK's."""
    for err in (error, getattr(error, "__cause__", None)):
        body = getattr(err, "body", None)
        if isinstance(body, dict):
            return body
    return None


# Where the install stores the relay's per-install event forward secret
# (infra_credentials bundle slug + key). Synthetic slug — never collides with
# manifest-driven credential bundles and stays invisible to the manifest-
# driven admin credentials UI.
EVENTS_FORWARD_SECRET_SLUG = "otodock-relay"
EVENTS_FORWARD_SECRET_KEY = "EVENTS_FORWARD_SECRET"

# The per-install OtoDock account-connect token lives in the SAME synthetic bundle
# under a distinct key. It authenticates the install to its OtoDock account for the
# API/credit relay (mint + credits) — established by a paid license's activation
# (auto-link) or the browser connect handshake. Distinct from the OAuth-vendor
# tokens in services/oauth/oauth_account_store.py.
ACCOUNT_TOKEN_KEY = "account_token"


def get_account_token() -> str:
    """The per-install OtoDock account-connect token, or '' if not connected."""
    from storage.identity import credential_store

    return (credential_store.get_infra_credentials(EVENTS_FORWARD_SECRET_SLUG) or {}).get(
        ACCOUNT_TOKEN_KEY, "",
    )


def store_account_token(token: str) -> None:
    """Persist the account-connect token (per-key upsert — leaves the event-forward
    secret in the shared bundle untouched)."""
    from storage.identity import credential_store

    credential_store.set_infra_credentials(
        EVENTS_FORWARD_SECRET_SLUG, {ACCOUNT_TOKEN_KEY: token},
    )


def clear_account_token() -> None:
    """Drop ONLY the account-connect token (not the whole otodock-relay bundle)."""
    from storage.identity import credential_store

    credential_store.delete_infra_credential_key(
        EVENTS_FORWARD_SECRET_SLUG, ACCOUNT_TOKEN_KEY,
    )


def is_connected() -> bool:
    """True iff this install holds an OtoDock account-connect token (the API/credit
    relay needs it to resolve the billed account)."""
    return bool(get_account_token())


def license_allows_relay() -> bool:
    """False iff an OFFLINE (``offline_term``) license key is installed.

    Offline licenses get NO relay at all — no hosted OAuth, no ``api_key_relay``,
    no hosted Direct-LLM. An offline / air-gapped enterprise self-manages every
    credential. No key (community) and ``subscription`` / ``lifetime`` keys all
    permit the relay: hosted OAuth stays free for every TIER, the restriction is
    on the offline MODE only, and the mode is signed so a config flag can't
    re-enable it.

    Reads the raw signed key and verifies it directly via
    ``auth.license.validate_license_key`` (which performs NO relay call) — NOT
    ``get_current_license``, which would recurse back through ``is_available``.
    Fail-open: a missing/unverifiable key (incl. the placeholder-key era) or any
    DB hiccup is treated as community → relay permitted (the relay re-verifies
    the license server-side and rejects an ``offline_term`` key there too).
    """
    try:
        import auth.license as L

        key = L.get_license_key()
        if not key:
            return True
        lic = L.validate_license_key(key)
        if lic is None:
            return True
        # `lifetime` overrides the mode; only a non-lifetime offline_term blocks.
        return lic.lifetime or lic.license_mode != "offline_term"
    except (ImportError, psycopg.Error):
        return True


def relay_offered() -> bool:
    """True iff this install talks to OtoDock at all (relay + license server).

    Two gates, both required:

    * **Connectivity** — ``OTODOCK_AIR_GAPPED`` is a no-outbound switch;
      ``OTODOCK_CLOUD`` always forces connectivity (the control plane manages it).
    * **License mode** — an ``offline_term`` license gets NO relay
      (:func:`license_allows_relay`). Offline = self-managed only; the signed
      ``license_mode`` decides this, so a config flag can't re-enable it.

    An ``offline_term`` install therefore makes zero outbound to OtoDock (it
    never phones home for the license either), so the dashboard ``air_gapped``
    flag (``not relay_offered()``) correctly hides every hosted feature.
    """
    if not ((not config.OTODOCK_AIR_GAPPED) or config.OTODOCK_CLOUD):
        return False
    return license_allows_relay()


def is_available() -> bool:
    """True iff this install talks to OtoDock AND a relay base is configured."""
    return bool(relay_offered() and config.OTODOCK_RELAY_BASE)


_NOT_CONFIGURED = "Hosted features are not available on this install yet."


def _require_relay() -> None:
    if not is_available():
        raise RelayNotConfigured(_NOT_CONFIGURED)


def api_relay_enabled() -> bool:
    """The admin's master 'use OtoDock hosted relay' toggle (opt-in, default off).

    Gates the 'Hosted by OtoDock' system MCP instances + the hosted Direct-LLM
    providers. A managed (cloud) install can force it via ``OTODOCK_FORCED_SETTINGS``.
    """
    from storage import database as db

    return db.get_platform_setting("otodock_api_relay_enabled") == "1"


def system_relay_active() -> bool:
    """True iff the hosted relay is usable AND turned on AND connected:
    :func:`relay_offered` AND the master toggle AND an ``account_token``.

    Requiring the token (not just the toggle) avoids orphaned system instances when
    the toggle is force-on (cloud) but the install never connected. This is the gate
    for system MCP instance creation + hosted Direct-LLM availability.
    """
    return relay_offered() and api_relay_enabled() and is_connected()


# ---------------------------------------------------------------------------
# Install identity — every relay call carries these so the relay can
# enforce license / seat / credit server-side.
# ---------------------------------------------------------------------------

def get_install_id() -> str:
    """Stable per-install identifier, generated once and persisted.

    Sent (with the license) on every relay call so the relay can tie usage +
    enforcement to this install. Not a secret — it's an opaque correlation id.
    """
    import uuid

    from storage import database as db

    iid = db.get_platform_setting("install_id")
    if iid:
        return iid
    iid = uuid.uuid4().hex
    # A new install's first relay calls race on threads: the first commit
    # names the install and every caller answers it, because a licence binds
    # to the id its activation sent (an empty row counts as absent).
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO platform_settings (key, value) VALUES (%s, %s) "
            "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value "
            "WHERE platform_settings.value=''",
            ("install_id", iid),
        )
        conn.commit()
    return db.get_platform_setting("install_id") or iid


def _relay_identity() -> dict:
    """Identity payload of the license-bound relay requests: the install id + the
    signed license key (the relay verifies the license and enforces its seat cap).
    The API and credit relay takes :func:`_link_identity` instead."""
    import auth.license as L

    return {
        "install_id": get_install_id(),
        "license": L.get_license_key(),
    }


def _link_identity() -> dict:
    """Identity for the API/credit relay (mint + credits): install id + the
    per-install ``account_token`` — NO license (the relay resolves the billed
    account from the install_link). Distinct from :func:`_relay_identity` (license-
    based), used by license activate/check, OAuth, push, and events."""
    return {"install_id": get_install_id(), "account_token": get_account_token()}


def _link_identity_if_connected() -> dict | None:
    """``_link_identity``, None with no account to bill."""
    return _link_identity() if is_connected() else None


def _gated_identity(read: Callable[[], Any]) -> Any:
    """The head of an async relay call, one ``run_db`` job: the gate, then
    what the call sends. Both resolve as this module's globals at the call,
    never from the ``relay_identity`` cache: a patch of either name holds."""
    _require_relay()
    return read()


def _disconnect_body() -> dict | None:
    """What the relay's revoke of the link sends, None when there is nothing
    to revoke there (no token, or no relay)."""
    token = get_account_token()
    if token and is_available():
        return {"install_id": get_install_id(), "account_token": token}
    return None


# The identity a push sends, cached so a fan-out reads the store once, off
# the loop.
_IDENTITY_TTL_S = 60.0


class _RelayIdentity:
    """``is_available()`` and ``_relay_identity()`` from one cache per
    process: refreshed on ``run_db`` once older than the TTL, single-flighted
    per loop (the pushes of a fan-out that miss together share one job; a
    job that raises caches nothing), and reset by every licence write. The
    generation keeps a reset honest: a refresh that started before it stores
    nothing, and a caller that arrives after it starts a fresh refresh
    instead of joining the one in flight."""

    def __init__(self) -> None:
        self.value: tuple[bool, dict] | None = None
        self.at = 0.0
        self.generation = 0
        self.loop: asyncio.AbstractEventLoop | None = None
        self.flight: asyncio.Future | None = None
        self.flight_generation = -1

    def reset(self) -> None:
        self.value = None
        self.generation += 1

    async def get(self) -> tuple[bool, dict]:
        if self.value is not None and time.monotonic() - self.at < _IDENTITY_TTL_S:
            return self.value
        loop = asyncio.get_running_loop()
        if self.loop is not loop:
            self.loop, self.flight = loop, None
        if self.flight is None or self.flight_generation != self.generation:
            self.flight = loop.create_task(self._refresh())
            self.flight_generation = self.generation
            self.flight.add_done_callback(self._landed)
        return await asyncio.shield(self.flight)

    def _landed(self, task) -> None:
        if self.flight is task:
            self.flight = None

    async def _refresh(self) -> tuple[bool, dict]:
        from storage.pg import run_db

        generation = self.generation
        value = await run_db(_read_identity)
        if generation == self.generation:
            self.value, self.at = value, time.monotonic()
        return value


def _read_identity() -> tuple[bool, dict]:
    """The relay's availability and, when available, the identity a call
    sends (the store reads; a ``run_db`` job)."""
    available = is_available()
    return available, (_relay_identity() if available else {})


_identity = _RelayIdentity()


async def relay_identity() -> tuple[bool, dict]:
    """Whether the relay is available for this install and the identity a
    push sends, from the cache (``_RelayIdentity``)."""
    return await _identity.get()


def reset_identity_cache() -> None:
    """A licence write (``auth.license.set_license_key``): the next push
    reads afresh. The account token is not part of the identity a push
    sends, so its writes need no reset."""
    _identity.reset()


# ---------------------------------------------------------------------------
# License activation + liveness — subscription keys bind once + check in.
# Each attaches _relay_identity() and POSTs to the commercial license server
# (``OTODOCK_RELAY_BASE`` = ``api.otodock.io``). The oauth_* / mint_session_token
# methods further below call the same relay base.
# ---------------------------------------------------------------------------

# License calls are tiny + infrequent (one-time activate, weekly check); a short
# timeout keeps the worker responsive and lets callers fail-open on a slow relay.
_RELAY_TIMEOUT_SECONDS = 15.0


class _RelayLoopState:
    """One HTTP client per loop (the test suite runs several), built under a
    lock so concurrent first calls share it."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.client_lock: asyncio.Lock | None = None
        self.client = None

    def current(self) -> _RelayLoopState:
        loop = asyncio.get_running_loop()
        if self.loop is not loop:
            self.loop = loop
            self.client_lock = asyncio.Lock()
            self.client = None
        return self


_relay_state = _RelayLoopState()
_ssl_context: ssl.SSLContext | None = None


def reset_relay_client_state() -> None:
    """Drop the per-loop client (tests)."""
    global _relay_state
    _relay_state = _RelayLoopState()


def _build_ssl_context() -> ssl.SSLContext:
    import certifi
    return ssl.create_default_context(cafile=certifi.where())


async def _relay_http_client():
    """The SSL context is what makes a client construction cost several
    milliseconds on the loop: built once, in a thread, shared by every call
    on the loop. The client connects only to addresses outside this
    machine's own address space, resolved at the dial (``pinned_http``):
    a relay on the same machine is reached through its LAN address or a
    container name, never through loopback."""
    from services.infra import pinned_http

    global _ssl_context
    state = _relay_state.current()
    if state.client is None:
        async with state.client_lock:
            if state.client is None:
                if _ssl_context is None:
                    _ssl_context = await asyncio.to_thread(_build_ssl_context)
                state.client = pinned_http.checked_client(
                    config.OTODOCK_RELAY_BASE, pinned_http.control_plane,
                    verify=_ssl_context, timeout=_RELAY_TIMEOUT_SECONDS)
    return state.client


def _refusal_code(resp: httpx.Response) -> str:
    """A 4xx answer's machine code: its ``detail`` when that is a string. A
    validation error's ``detail`` is a list, read as ``http_<status>``."""
    code: Any = ""
    with contextlib.suppress(Exception):
        code = (resp.json() or {}).get("detail", "")
    return code if isinstance(code, str) and code else f"http_{resp.status_code}"


def install_signature(secret: str, timestamp: str, body: bytes) -> str:
    """The install's own signature over a request it sends the relay: the
    forward's scheme in reverse, ``v0=HMAC-SHA256(secret, "v0:{ts}:{body}")``."""
    return "v0=" + hmac.new(
        secret.encode(), f"v0:{timestamp}:".encode() + body, hashlib.sha256,
    ).hexdigest()


async def _relay_post(path: str, payload: dict, *, sign_with: str = "") -> dict:
    """POST ``payload`` to ``{OTODOCK_RELAY_BASE}{path}`` → parsed JSON.

    A 4xx ``{"detail": "<code>"}`` becomes ``RelayError(code)`` — the relay's
    stable machine codes (see :data:`RELAY_ERROR_MESSAGES`), a deterministic
    rejection the caller acts on (e.g. ``activation_limit_reached``). 5xx /
    network / timeout raise (httpx errors) so callers FAIL-OPEN rather than
    downgrade a paying customer on a transient outage. :func:`_require_relay`
    must gate the call first (guarantees a configured base).

    ``sign_with``: the event forward secret. The body is serialised once and
    signed over its exact bytes (``X-OtoDock-Install-Signature`` beside
    ``X-OtoDock-Install-Timestamp``), which the relay checks within 300 s.
    """
    base = config.OTODOCK_RELAY_BASE.rstrip("/")
    client = await _relay_http_client()
    if sign_with:
        body = json.dumps(payload, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        resp = await client.post(f"{base}{path}", content=body, headers={
            "Content-Type": "application/json",
            "X-OtoDock-Install-Timestamp": timestamp,
            "X-OtoDock-Install-Signature": install_signature(sign_with, timestamp, body),
        })
    else:
        resp = await client.post(f"{base}{path}", json=payload)
    if 400 <= resp.status_code < 500:
        raise RelayError(_refusal_code(resp))
    resp.raise_for_status()  # 5xx → httpx.HTTPStatusError → caller fails open
    return resp.json()


async def activate_license(license_key: str) -> str:
    """Bind ``license_key`` to this install (subscription / lifetime keys).

    The relay binds ``key → install_id`` enforcing the key's ``activation_limit``
    (stops one key powering unlimited installs) and returns a **relay-signed**
    activation receipt — same Ed25519 key + ``<payload>.<sig>`` envelope as a
    license key — which ``auth/license`` caches and later verifies offline (must
    bind to this key + install_id). Returns the receipt token string — its signed
    payload carries the **current** ``license_key`` (the relay resolves a superseded
    key it was called with), so the worker can adopt a re-issued key from it. A maxed
    key raises ``RelayError("activation_limit_reached")``.
    """
    identity = await run_db(_gated_identity, _relay_identity)
    data = await _relay_post("/v1/licenses/activate", identity)
    # The relay auto-links this install to the license's account for the API/credit
    # relay and returns a per-install account_token ONCE — store it so a paid admin
    # is connected without the browser handshake. (Using hosted credits still needs
    # the admin to flip the master 'OtoDock hosted relay' toggle.)
    token = data.get("account_token") or ""
    if token:
        # The relay answers this token once: a cancel cannot drop its write.
        await asyncio.shield(run_db(store_account_token, token))
    return data.get("receipt", "")


async def license_check(license_key: str) -> dict:
    """Periodic liveness check for an activated subscription key.

    Sends ``_relay_identity()``; the relay returns a status (``active`` /
    ``past_due`` / ``canceled`` — payment-grace/dunning is a server concern) plus
    the **current** signed ``license`` key and a fresh ``receipt`` over it. When the
    relay has re-issued the key (expiry refresh / plan change) the returned
    ``license`` differs from the install's stored key, so the worker **adopts** it
    (+ the receipt) — no re-paste. Returns ``{"status", "license", "receipt"}``.
    **Fail-open** at the call site — an unreachable relay must never downgrade a
    paying customer (the client's unreachable-grace window handles outages).
    """
    identity = await run_db(_gated_identity, _relay_identity)
    data = await _relay_post("/v1/licenses/check", identity)
    return {
        "status": data.get("status", ""),
        "license": data.get("license", ""),
        "receipt": data.get("receipt", ""),
    }


async def deactivate_license(license_key: str) -> None:
    """Release this install's binding for ``license_key`` (admin "Move license",
    or on key change/clear). Frees an ``activation_limit`` slot so the key can be
    activated on another install. Best-effort — both callers wrap this in
    ``try/except``, so a relay rejection / outage is non-fatal.
    """
    identity = await run_db(_gated_identity, _relay_identity)
    await _relay_post("/v1/licenses/deactivate", identity)


async def relay_credits(user_sub: str) -> dict:
    """Fetch the calling user's account credit balance from the relay.

    Returns the OSS ``GET /v1/user/credits`` shape (``balance_usd`` /
    ``balance_eur_approx`` / ``low_threshold`` / ``recent_transactions``). Gated by
    :func:`is_available`; the caller (``api/billing/billing.py``) falls back to the
    zero-balance stub when the relay isn't configured or errors.
    """
    identity = await run_db(_gated_identity, _link_identity_if_connected)
    if identity is None:
        # Not connected → no account to bill; return the zero-balance stub rather
        # than a doomed relay call (the caller shows zero / hides credits).
        return {"balance_usd": 0.0, "balance_eur_approx": 0.0,
                "low_threshold": 0.0, "recent_transactions": []}
    return await _relay_post(
        "/v1/relay/credits", {**identity, "user_sub": user_sub or ""},
    )


# ---------------------------------------------------------------------------
# Push relay — native mobile push (FCM, Android + iOS) brokered by the relay.
# The relay holds OtoDock's FCM service account; the install ships only the
# Firebase *client* config. Web Push (VAPID) stays LOCAL (push_sender).
# ---------------------------------------------------------------------------

async def push_send(*, platform: str, device_token: str, payload: dict) -> dict:
    """Send a native mobile push through the relay (FCM — Android + iOS).

    The relay injects OtoDock's FCM service account (a server secret that never
    ships in any install) and forwards the data-only message. Push is free for
    every tier; an ``offline_term`` / air-gapped install is relay-excluded
    (``_require_relay`` / the relay's offline gate). Raises ``RelayError`` on a
    relay rejection — notably ``token_invalid`` (the device token is no longer
    registered → the caller drops the subscription). **Web Push stays local and
    never routes here.** The availability and the identity come from the
    cache (``relay_identity``): a fan-out reads the store once, off the loop.
    """
    available, identity = await relay_identity()
    if not available:
        raise RelayNotConfigured(_NOT_CONFIGURED)
    return await _relay_post("/v1/push/send", {
        **identity,
        "platform": platform,
        "device_token": device_token,
        "payload": payload or {},
    })


# ---------------------------------------------------------------------------
# Hosted-relay flag helper (manifest-driven, flow-aware)
# ---------------------------------------------------------------------------

def hosted_oauth_active(mcp_name: str, manifest, flow: str = "") -> bool:
    """True iff this MCP's OAuth should route through the relay for ``flow``.

    Replaces the deleted ``resolve_app_cred_slug`` — there is no local
    platform credential slug anymore; hosted OAuth is "route through the
    relay" or nothing.

    Flow-aware: per-flow ``app_credential_variants`` (e.g. Zoom S2S
    ``client_credentials``) are NEVER hosted — only the default user-OAuth
    auth-code flow is. Reads the admin's ``_hosted_service_mode`` override,
    else the manifest ``oauth_app.default_mode``. Gates on :func:`relay_offered`
    (NOT :func:`is_available`) so a connected install whose relay isn't live yet
    still routes here and surfaces the explicit "not available" error.
    """
    from storage.mcp import mcp_store

    oa = manifest.hosted.oauth_app if manifest.hosted else None
    if not (oa and oa.available):
        return False
    oauth_block = manifest.credentials.oauth or {}
    variants = oauth_block.get("app_credential_variants") or {}
    if flow and flow in variants:
        return False
    mode = (
        mcp_store.get_mcp_config_value(mcp_name, "_hosted_service_mode")
        or oa.default_mode
    )
    return mode == "hosted" and relay_offered()


# ---------------------------------------------------------------------------
# Hosted OAuth (relay holds OtoDock's client_secret).
# The relay is the OAuth redirect target and does the code→token exchange with
# OtoDock's client_secret; these post the install identity + per-call args and
# parse the relay's response (a TokenSet for exchange/refresh).
# ---------------------------------------------------------------------------

def _tokenset_from(data: dict):
    """Build the vendor-neutral TokenSet from the relay's JSON response."""
    from auth.oauth_providers.base import TokenSet

    return TokenSet(
        access_token=data.get("access_token", ""),
        refresh_token=data.get("refresh_token", "") or "",
        # Absent expires_in = never expires; 0 is the never-expires sentinel.
        expires_in=int(data.get("expires_in") or 0),
        scope=data.get("scope", "") or "",
        token_type=data.get("token_type", "Bearer") or "Bearer",
        raw=data.get("raw") or {},
    )


_app_info_cache: dict[str, tuple[dict | RelayError, float]] = {}
_app_info_lock = threading.Lock()
_APP_INFO_TTL_S = 60.0


def _relay_post_sync(path: str, payload: dict, *, timeout: float = _RELAY_TIMEOUT_SECONDS) -> dict:
    """``_relay_post`` for a synchronous caller (a config build in a thread),
    on the pinned sync client as ``mint_session_token`` uses. ``timeout``
    is the client's wait for each step of the call (connect, send, read)."""
    from services.infra import pinned_http

    base = config.OTODOCK_RELAY_BASE.rstrip("/")
    with pinned_http.checked_sync_client(
            base, pinned_http.control_plane, timeout=timeout) as client:
        resp = client.post(f"{base}{path}", json=payload)
    if 400 <= resp.status_code < 500:
        raise RelayError(_refusal_code(resp))
    resp.raise_for_status()
    return resp.json()


def oauth_app_info(provider_id: str) -> dict:
    """What OtoDock's hosted app for ``provider_id`` is: ``{slug, name,
    app_id, kind}`` (a GitHub App's listings filter on the app id).
    Synchronous, cached a minute per provider; raises
    ``RelayNotConfigured`` when the relay is not available and ``RelayError``
    on a refusal."""
    _require_relay()
    now = time.monotonic()
    with _app_info_lock:
        hit = _app_info_cache.get(provider_id)
        if hit and hit[1] > now:
            if isinstance(hit[0], RelayError):
                raise hit[0]
            return dict(hit[0])
    try:
        data = _relay_post_sync("/v1/oauth/app-info", {**_relay_identity(), "provider_id": provider_id})
    except RelayError as exc:
        # A refusal (a relay without the route answers 404) holds for the
        # TTL too: a connect never pays the round trip twice a minute.
        with _app_info_lock:
            _app_info_cache[provider_id] = (exc, now + _APP_INFO_TTL_S)
        raise
    info = {k: data.get(k, "") for k in ("slug", "name", "app_id", "kind")}
    with _app_info_lock:
        _app_info_cache[provider_id] = (info, now + _APP_INFO_TTL_S)
    return dict(info)


def _forget_app_info(provider_id: str, exc: RelayError) -> None:
    """A refusal saying the relay stopped offering its app: the answer
    cached up to a minute ago still offers it, so the next integrations
    list asks again instead of putting the app first."""
    if exc.code == "provider_not_app":
        with _app_info_lock:
            _app_info_cache.pop(provider_id, None)


def hosted_app_kind(provider_id: str) -> str:
    """The kind of OtoDock's hosted app for ``provider_id``
    (``storage/identity/oauth_app_kinds.py``): the OAuth App until the
    relay says otherwise, or when it cannot be asked."""
    import httpx

    from storage.identity import oauth_app_kinds
    try:
        kind = str(oauth_app_info(provider_id).get("kind") or "")
    except (RelayNotConfigured, RelayError, httpx.HTTPError, OSError, ValueError):
        return oauth_app_kinds.KIND_OAUTH_APP
    return kind if kind in oauth_app_kinds.KINDS else oauth_app_kinds.KIND_OAUTH_APP


def oauth_app_install_url(*, provider_id: str, state: str, install_callback: str, user_sub: str = "") -> str:
    """GitHub's install page of OtoDock's hosted GitHub App: the relay
    records ``state`` with ``install_callback`` (this install's setup URL),
    and GitHub's return reaches it through the relay's setup URL, once.
    Synchronous (a caller on the loop runs it in a thread); ``RelayError`` on
    a refusal (``provider_not_app``, ``bad_callback``, ``state_reused``,
    ``rate_limited``)."""
    _require_relay()
    try:
        data = _relay_post_sync("/v1/oauth/app-install-url", {
            **_relay_identity(), "provider_id": provider_id, "state": state,
            "install_callback": install_callback, "user_sub": user_sub,
        })
    except RelayError as exc:
        _forget_app_info(provider_id, exc)
        raise
    return str(data.get("url") or "")


def oauth_app_relist(*, provider_id: str, access_token: str) -> None:
    """Ask the relay to re-read which installations of OtoDock's hosted
    GitHub App this token's person owns (the relay forwards their events by
    it). Synchronous; ``RelayError`` on a refusal (``token_invalid`` for
    anything but a GitHub App user token, ``rate_limited``)."""
    _require_relay()
    _relay_post_sync("/v1/oauth/app-relist", {
        **_relay_identity(), "provider_id": provider_id, "access_token": access_token,
    })


# A session's build waits this long for each step of a narrowed-token call.
SCOPED_TIMEOUT_SECONDS = 5.0


def oauth_app_scoped_token(
    *, provider_id: str, access_token: str, target_id: int,
    repositories: list[str], permissions: dict[str, str],
) -> dict:
    """A user token of OtoDock's hosted GitHub App that GitHub narrows to
    ``repositories`` of the installation account ``target_id``, made from
    ``access_token`` (the account's own user token, never a narrowed one)
    with ``permissions``: ``{access_token, expires_at}``, ``expires_at`` as
    GitHub wrote it. Synchronous, waits ``SCOPED_TIMEOUT_SECONDS``;
    ``RelayError`` on a refusal, an httpx error when the relay does not
    answer, ``ValueError`` on an answer of another shape."""
    _require_relay()
    data = _relay_post_sync("/v1/oauth/app-scoped-token", {
        **_relay_identity(), "provider_id": provider_id, "access_token": access_token,
        "target_id": target_id, "repositories": list(repositories), "permissions": dict(permissions),
    }, timeout=SCOPED_TIMEOUT_SECONDS)
    token = data.get("access_token") if isinstance(data, dict) else None
    expires_at = data.get("expires_at") if isinstance(data, dict) else None
    if not (isinstance(token, str) and token and isinstance(expires_at, str) and expires_at):
        raise ValueError("the relay's narrowed token answer has another shape")
    return {"access_token": token, "expires_at": expires_at}


def oauth_app_scoped_end(*, provider_id: str, access_token: str) -> bool:
    """Ask the relay to end one narrowed token at GitHub: True when GitHub
    then refuses it. Synchronous, waits ``SCOPED_TIMEOUT_SECONDS``;
    ``RelayError`` on a refusal, an httpx error when the relay does not
    answer."""
    _require_relay()
    data = _relay_post_sync("/v1/oauth/app-scoped-end", {
        **_relay_identity(), "provider_id": provider_id, "access_token": access_token,
    }, timeout=SCOPED_TIMEOUT_SECONDS)
    return isinstance(data, dict) and data.get("ended") is True


async def oauth_authorize_url(
    *, provider_id: str, scopes: list[str], state: str, install_callback: str,
    user_sub: str = "", app_kind: str = "",
) -> str:
    """Return the vendor consent URL for a hosted OAuth connect.

    The relay builds the vendor authorize URL with OtoDock's ``client_id`` and
    the *relay's* redirect URI, remembering ``state → install_callback``. After
    the user consents the relay does the code→token exchange server-side and
    bounces a one-time handle back to ``install_callback`` (redeemed by
    :func:`oauth_exchange`).

    ``user_sub`` (the connecting user) lets the relay enforce the license's seat
    cap: a new over-cap user is refused with
    ``RelayError("seat_exceeded")``. ``app_kind`` names which of the
    provider's apps signs the person in (GitHub's GitHub App or OAuth App);
    empty lets the relay choose by the scopes, and a GitHub App it no longer
    offers is refused with ``RelayError("provider_not_app")``.
    """
    identity = await run_db(_gated_identity, _relay_identity)
    try:
        data = await _relay_post("/v1/oauth/authorize-url", {
            **identity,
            "provider_id": provider_id,
            "scopes": scopes,
            "state": state,
            "install_callback": install_callback,
            "user_sub": user_sub,
            "app_kind": app_kind,
        })
    except RelayError as exc:
        _forget_app_info(provider_id, exc)
        raise
    return data.get("url", "")


async def oauth_exchange(
    *, provider_id: str, code: str, redirect_uri: str, code_verifier: str | None,
):
    """Redeem the relay handle (``code``) for the user's tokens. Returns a
    ``TokenSet`` whose ``.raw`` carries ``{"via_relay": True}`` (the marker lands
    in the token file's ``extra`` so refreshes route back through the relay; no
    ``client_secret`` is ever persisted)."""
    identity = await run_db(_gated_identity, _relay_identity)
    data = await _relay_post("/v1/oauth/exchange", {
        **identity, "provider_id": provider_id, "code": code,
    })
    return _tokenset_from(data)


async def oauth_refresh(*, provider_id: str, refresh_token: str):
    """Refresh a hosted token via the relay (relay holds the secret). Returns a
    ``TokenSet`` with ``.raw`` preserving ``{"via_relay": True}``."""
    identity = await run_db(_gated_identity, _relay_identity)
    data = await _relay_post("/v1/oauth/refresh", {
        **identity, "provider_id": provider_id,
        "refresh_token": refresh_token,
    })
    return _tokenset_from(data)


async def oauth_revoke(*, provider_id: str, token: str) -> None:
    """Revoke a hosted token at the vendor via the relay (relay holds the
    secret). Best-effort — callers wrap this in try/except and proceed with local
    cleanup regardless."""
    identity = await run_db(_gated_identity, _relay_identity)
    await _relay_post("/v1/oauth/revoke", {
        **identity, "provider_id": provider_id, "token": token,
    })


async def events_register(
    *, provider_id: str, events_url: str, enabled: bool = True,
    rotate_secret: bool = False, kinds: list[str] | None = None,
    sign_with: str = "",
) -> dict:
    """Register/enable (or disable) hosted event forwarding for this install.

    The relay forwards vendor events for the (workspace, user) bindings it
    observed at OAuth exchange to ``events_url``, re-signed with the install's
    forward secret. The response's ``forward_secret`` is non-null when the
    relay minted one (a rotation, a first registration, the first enabling
    register after a staff reset): store it from any answer. ``kinds``: the
    event names the install wants for the provider (omitted = every kind,
    ``[]`` = the provider's always-forwarded kinds only). ``sign_with``: the
    stored forward secret; the relay refuses an unsigned change once the
    install has signed. Raises ``RelayError('events_provider_unsupported')``
    when the relay has no event support for the provider (callers fall back
    to the manifest's own mode).
    """
    identity = await run_db(_gated_identity, _relay_identity)
    payload: dict[str, Any] = {
        **identity,
        "provider_id": provider_id,
        "events_url": events_url,
        "enabled": enabled,
        "rotate_secret": rotate_secret,
    }
    if kinds is not None:
        payload["kinds"] = kinds
    return await _relay_post("/v1/events/register", payload, sign_with=sign_with)


async def events_unbind(
    *, provider_id: str, sign_with: str, scope_id: str = "", user_key: str = "",
) -> dict:
    """End this install's relay bindings for ``provider_id``: one exact
    ``(scope_id, user_key)`` pair, or the whole provider when neither is
    given (the GitHub App takes only that). Always signed with the forward
    secret. ``{ok, removed}``; an older relay answers
    ``RelayError('provider_unknown')``."""
    identity = await run_db(_gated_identity, _relay_identity)
    if not sign_with:
        raise ValueError("an unbind is signed with the forward secret")
    payload: dict[str, Any] = {**identity, "provider_id": provider_id}
    if scope_id:
        payload["scope_id"] = scope_id
    if user_key:
        payload["user_key"] = user_key
    return await _relay_post("/v1/events/unbind", payload, sign_with=sign_with)


# ---------------------------------------------------------------------------
# Account connect (API/credit relay) — bind this install to an OtoDock account.
# A license-less install authenticates via the browser handshake; a paid install
# auto-links at activation (see activate_license). The resulting per-install
# account_token is what mint/credits present.
# ---------------------------------------------------------------------------

async def account_connect_authorize_url(*, state: str, install_callback: str) -> dict:
    """Start the connect handshake. Returns ``{"url", "pairing_code"}`` — the
    install opens ``url`` in a browser and DISPLAYS ``pairing_code`` (the admin
    types it on the consent page, proving the connect started from their own
    install). Carries no license/account_token — this is how an unconnected install
    authenticates."""
    install_id = await run_db(_gated_identity, get_install_id)
    return await _relay_post("/v1/connect/authorize-url", {
        "install_id": install_id, "state": state,
        "install_callback": install_callback,
    })


async def account_connect_exchange(*, code: str) -> str:
    """Redeem the one-time connect handle for this install's ``account_token`` and
    persist it. Returns the token ('' on failure)."""
    install_id = await run_db(_gated_identity, get_install_id)
    data = await _relay_post("/v1/connect/exchange", {
        "install_id": install_id, "code": code,
    })
    token = data.get("account_token", "")
    if token:
        # The handle is one-time: a cancel cannot drop what it redeemed for.
        await asyncio.shield(run_db(store_account_token, token))
    return token


async def account_disconnect() -> None:
    """Disconnect this install from its OtoDock account: best-effort revoke the link
    at the relay (token-authed), then ALWAYS clear the local token (in ``finally``)
    so the install stops using the relay even if the relay is unreachable. Does NOT
    require the relay — a local disconnect must always succeed."""
    try:
        body = await run_db(_disconnect_body)
        if body:
            await _relay_post("/v1/connect/disconnect", body)
    except Exception:  # noqa: BLE001  # the relay's revoke may fail, the local token clears anyway
        logger.warning("relay link revoke failed; clearing local token anyway", exc_info=True)
    finally:
        # A cancel of the route cannot leave the token behind.
        await asyncio.shield(run_db(clear_account_token))


# ---------------------------------------------------------------------------
# Paid api_key_relay session token.
# ---------------------------------------------------------------------------

# A minted token is bound to (install_id, user_sub, account_token) and lives ~24h on
# the relay; cache it per (user_sub, account_token) and reuse for a window well under
# that so we don't mint on every (per-session) config build. Keyed on the
# account_token, so reconnecting / rotating it naturally invalidates the cache.
_SESSION_TOKEN_TTL_SECONDS = 12 * 3600
_session_token_cache: dict[tuple[str, str], tuple[str, float]] = {}
_session_token_lock = threading.Lock()


def mint_session_token(user_sub: str) -> str:
    """Mint a per-user relay token for paid ``api_key_relay`` MCP calls.

    Injected (with ``OTODOCK_RELAY_BASE``) into the MCP subprocess env so the MCP
    calls the relay instead of the vendor; the relay validates the token and the
    calling user's credit (it finds the account by the install's link, no license
    is sent), appends the vendor key, meters, and proxies.
    Per-USER (the session user) so metering debits the right balance. **Sync**
    (called from the sync config builder), so it uses a sync HTTP client + an
    in-process TTL cache.

    Any failure (relay rejection, network, no token) raises
    :class:`RelayNotConfigured` — the only exception the config builder catches —
    so the MCP gets a clean ``OTODOCK_RELAY_ERROR`` (a mapped message for known
    relay codes) instead of a crashed session build.
    """
    _require_relay()
    if not is_connected():
        raise RelayNotConfigured(relay_error_message("not_connected"))
    identity = _link_identity()
    cache_key = (user_sub or "", identity["account_token"])
    now = time.monotonic()
    with _session_token_lock:
        hit = _session_token_cache.get(cache_key)
        if hit and hit[1] > now:
            return hit[0]

    try:
        from services.infra import pinned_http

        base = config.OTODOCK_RELAY_BASE.rstrip("/")
        with pinned_http.checked_sync_client(
                base, pinned_http.control_plane, timeout=_RELAY_TIMEOUT_SECONDS) as client:
            resp = client.post(
                f"{base}/v1/relay/session/mint",
                json={**identity, "user_sub": user_sub or ""},
            )
        if 400 <= resp.status_code < 500:
            code = ""
            with contextlib.suppress(Exception):
                code = (resp.json() or {}).get("detail", "")
            raise RelayError(code or f"http_{resp.status_code}")
        resp.raise_for_status()
        token = (resp.json() or {}).get("token", "")
    except RelayError as e:
        raise RelayNotConfigured(relay_error_message(e.code)) from e
    except Exception as exc:
        raise RelayNotConfigured(
            "OtoDock hosted features are not answering. Try again in a minute."
        ) from exc
    if not token:
        raise RelayNotConfigured(
            "OtoDock hosted features did not answer properly. Try again in a minute."
        )

    with _session_token_lock:
        _session_token_cache[cache_key] = (token, now + _SESSION_TOKEN_TTL_SECONDS)
    return token

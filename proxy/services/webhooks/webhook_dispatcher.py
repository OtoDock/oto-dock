"""Inbound webhook receive flow.

Single entry-point from the public ``api/events/webhooks.py`` route. Owns:

* URL-verification handshake short-circuit
* Signature verification (per-vendor)
* Event-id dedup via an in-memory ring (10-minute TTL, single-replica)
* Payload normalization → ``NormalizedEvent``
* Fan-out: match the event against triggers WHERE subscription_id=row.id
  (one query per request), call ``trigger_manager.fire_trigger``
  concurrently per match
* ``record_event_received`` housekeeping on the subscription row

Returns a JSON dict the API layer wraps in a Response.

The loop rules of this module: every store call runs through ``run_db``
(the row, the secret and the manifest check as ONE executor job behind a
small gate, so a burst of unauthenticated requests is answered 503 instead
of filling the lane); a refused signature writes nothing per request (an
in-memory count, one ``last_error`` note per subscription per minute); the
body is parsed before verification only when it is small enough to be a
handshake, otherwise after the signature passes (the parse itself holds the
GIL wherever it runs, so only the route's body cap bounds it); the relay's
forward secret is a per-process cache.

Cross-replica dedup (Redis-backed) is on the deferred list — single proxy
for v1.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, cast

import psycopg

from auth import webhook_providers
from auth.webhook_providers.base import NormalizedEvent
from services.mcp import mcp_registry
from services.webhooks.event_normalizer import (
    match_event_filter,
    resolve_catalog_keys,
    vendor_event_key,
    walk_path,
)
from storage.automation import trigger_store, webhook_subscription_store
from storage.mcp import mcp_store
from storage.pg import run_db

logger = logging.getLogger("otodock.webhook-dispatcher")

# The pre-auth executor job (the row, the manifest check, the secret): this
# many in flight, this many waiting, the rest answered 503 at once.
_PREAUTH_CONCURRENCY = 4
_PREAUTH_MAX_WAITING = 64
_PREAUTH_RETRY_AFTER_S = 5
# A body up to this size may be a vendor handshake and is parsed before the
# signature check; anything larger is verified first.
_HANDSHAKE_MAX_BYTES = 16 * 1024
# The handshakes a vendor signs as it signs its events (Zoom's
# ``endpoint.url_validation``): answered only once the signature passed, since
# the answer is an HMAC with the subscription's secret over the sender's text.
_SIGNED_HANDSHAKES = frozenset({"zoom_endpoint_validation"})
# A refused signature is counted in memory; the row's last_error is written
# at most this often per subscription, with the count since the last note.
_SIGNATURE_NOTE_INTERVAL_S = 60.0
_SIGNATURE_FAILURES_MAX = 1024
# The relay's forward secret: served from memory this long; a refused forward
# signature re-reads it once the cached value is older than the retry window
# (a rotated secret takes effect within seconds, a flood costs one read).
_RELAY_SECRET_TTL_S = 60.0
_RELAY_SECRET_RETRY_S = 5.0

_JSON_CT = {"content-type": "application/json"}
_BUSY = (503, {"error": "busy"},
         {**_JSON_CT, "retry-after": str(_PREAUTH_RETRY_AFTER_S)})

# The relay's forward-signature contract — verified with the SAME generic
# HMAC verifier the vendor schemes use, just with this constant pseudo-block
# + the install's forward secret (infra_credentials['otodock-relay']). The
# vendor's own signature was verified relay-side before forwarding.
_RELAY_SIG_BLOCK = {
    "algorithm": "hmac-sha256",
    "header": "x-otodock-event-signature",
    "version_prefix": "v0=",
    "timestamp_header": "x-otodock-event-timestamp",
    "timestamp_format": "unix",
    "signed_payload_template": "v0:{timestamp}:{body}",
    "max_age_seconds": 300,
}


# Module-level dedup ring. Each entry is (event_key, monotonic_seen_at).
# ``event_key`` is f"{subscription_id}:{vendor_event_id}" so cross-subscription
# id collisions don't cause false-positive dedup. Bounded 1000 events;
# entries older than _DEDUP_TTL_SECONDS are evicted on each lookup.
_DEDUP_RING: deque[tuple[str, float]] = deque(maxlen=1000)
_DEDUP_LOCK = asyncio.Lock()
_DEDUP_TTL_SECONDS = 600  # 10 minutes


class _LoopBound:
    """The asyncio primitives of this module, bound to the running loop and
    rebuilt when it changes (several loops share the process in the test
    suite; a semaphore or lock with waiters is bound to the loop that
    created them)."""

    def __init__(self) -> None:
        self.loop: asyncio.AbstractEventLoop | None = None
        self.preauth: asyncio.Semaphore | None = None
        self.waiting = 0
        self.capture_lock: asyncio.Lock | None = None
        self.relay_lock: asyncio.Lock | None = None
        self.forwarded: dict[str, asyncio.Lock] = {}

    def current(self) -> _LoopBound:
        loop = asyncio.get_running_loop()
        if self.loop is not loop:
            self.loop = loop
            self.preauth = asyncio.Semaphore(_PREAUTH_CONCURRENCY)
            self.waiting = 0
            self.capture_lock = asyncio.Lock()
            self.relay_lock = asyncio.Lock()
            self.forwarded = {}
        return self


_bound = _LoopBound()


class _Busy(Exception):
    """The pre-auth gate is saturated."""


@contextlib.asynccontextmanager
async def _preauth_slot():
    """One of ``_PREAUTH_CONCURRENCY`` slots for the pre-auth executor job;
    raises ``_Busy`` instead of queueing once ``_PREAUTH_MAX_WAITING``
    requests already wait."""
    b = _bound.current()
    if b.waiting >= _PREAUTH_MAX_WAITING:
        raise _Busy()
    b.waiting += 1
    try:
        await b.preauth.acquire()
    finally:
        b.waiting -= 1
    try:
        yield
    finally:
        b.preauth.release()


# subscription id -> (refusals since the last note, monotonic time of it)
_signature_failures: dict[str, tuple[int, float]] = {}
# (forward secret, monotonic time it was read)
_relay_secret: tuple[str, float] | None = None


def forget_forward_secret() -> None:
    """A new forward secret was stored: the next forward reads it."""
    global _relay_secret
    _relay_secret = None


def reset_caches() -> None:
    """Forget the signature counters, the relay secret and the app secrets
    (tests)."""
    global _relay_secret
    _signature_failures.clear()
    _relay_secret = None
    _app_secrets.clear()


# ---------------------------------------------------------------------------
# Public entry-point
# ---------------------------------------------------------------------------

@dataclass
class ReceiveContext:
    """A subscription that may receive, with what its first step loaded."""

    row: dict
    manifest: Any
    signing_secret: str

    @property
    def webhooks_block(self) -> dict:
        creds = self.manifest.credentials if self.manifest is not None else None
        return (creds.webhooks or {}) if creds else {}


def _receive_refusal(row: dict | None, provider_id: str):
    if not row:
        return (404, {"error": "subscription not found"}, _JSON_CT)
    if row.get("provider_id") != provider_id:
        return (404, {"error": "provider mismatch"}, _JSON_CT)
    if row.get("status") == webhook_subscription_store.DISABLED:
        return (410, {"error": "subscription disabled"}, _JSON_CT)
    if row.get("status") not in webhook_subscription_store.RECEIVING:
        return (410, {"error": f"subscription status={row.get('status')!r}"}, _JSON_CT)
    return None


async def load_receive_context(
    provider_id: str, subscription_id: str,
) -> tuple[ReceiveContext | None, tuple | None]:
    """Step 1 of a receive, run before the body is read so the route can
    pick its cap from it: the row, its manifest and signing secret in one
    executor job behind the pre-auth gate. Returns the context, or the
    early answer (busy, unknown, disabled) instead."""
    try:
        async with _preauth_slot():
            row, manifest, signing_secret = await run_db(
                _load_receive_context, subscription_id)
    except _Busy:
        return None, _BUSY
    refusal = _receive_refusal(row, provider_id)
    if refusal is not None:
        return None, refusal
    return ReceiveContext(row, manifest, signing_secret), None


async def dispatch_webhook(
    *,
    provider_id: str,
    subscription_id: str,
    raw_body: bytes,
    headers: dict[str, str],
    query_params: dict[str, str],
    http_method: str = "POST",
    context: ReceiveContext | None = None,
) -> tuple[int, dict | str, dict[str, str]]:
    """End-to-end webhook receive.

    Returns ``(status_code, body, response_headers)``:
      * On URL-verification handshake: provider-specific body + content-type
      * On normal event: ``{"status": "ok"|"duplicate"|"no_triggers"|"verify_failed",
        "fired": N, "errors": [...]}``
      * Returns 410 for status='disabled'; 404 for unknown subscription_id.

    Always returns 200 once signature passes (vendors retry on non-200; we
    don't want trigger-fire errors to cause infinite retries). Answers 503
    with ``Retry-After`` when the pre-auth gate is saturated.
    """
    # 1. Load subscription row, manifest and signing secret: one executor
    # job (the receive route has usually loaded it before the body).
    if context is None:
        context, refusal = await load_receive_context(provider_id, subscription_id)
        if refusal is not None:
            return refusal
        context = cast("ReceiveContext", context)  # no refusal: a context
    row, manifest, signing_secret = context.row, context.manifest, context.signing_secret

    # 2. Resolve manifest + provider implementation.
    if manifest is None:
        return (500, {"error": "manifest not found"}, {"content-type": "application/json"})
    # A switched-off MCP's subscriptions stay (a switch is undone) and
    # receive nothing; 200, so no vendor retries or disables the hook.
    state = await run_db(mcp_store.get_mcp_state, str(row.get("mcp_name") or ""))
    if state is not None and state.get("enabled") is False:
        return (200, {"status": "ignored", "reason": "mcp_off", "fired": 0}, _JSON_CT)
    webhooks_block = (manifest.credentials.webhooks or {}) if manifest.credentials else {}
    if not webhooks_block.get("available", False):
        return (500, {"error": "MCP no longer declares webhook receiver support"},
                {"content-type": "application/json"})
    try:
        provider = webhook_providers.get_provider(provider_id)
    except KeyError as e:
        logger.warning("unknown webhook provider %s: %s", provider_id, e)
        return (500, {"error": f"unknown provider {provider_id}"},
                {"content-type": "application/json"})

    # Lowercase headers for case-insensitive lookups downstream.
    headers_lc = {k.lower(): v for k, v in (headers or {}).items()}

    # 3. URL-verification handshake: runs BEFORE signature verification,
    # but only for a body small enough to be one (a GET carries its token in
    # the query string and has no body worth parsing). A larger body is
    # verified first and parsed afterwards, and a handshake the vendor signs
    # (``_SIGNED_HANDSHAKES``) is answered once its signature passed.
    parsed_body: Any = None
    uv_block = webhooks_block.get("url_verification") or {"kind": "none"}
    signed_handshake = uv_block.get("kind") in _SIGNED_HANDSHAKES
    if http_method == "GET" or len(raw_body) <= _HANDSHAKE_MAX_BYTES:
        parsed_body = {} if http_method == "GET" else _safe_parse_json(raw_body)
        if uv_block.get("kind") == "verification_token_capture":
            # Notion-class: the vendor's one-time UNSIGNED token POST carries
            # the permanent signing secret in-band, so it is dispatcher-owned (it
            # writes the row), so it never reaches the provider's handshake
            # handler.
            capture = await _handle_token_capture(
                subscription_id=subscription_id, uv_block=uv_block,
                parsed_body=parsed_body, signing_secret=signing_secret,
            )
            if capture is not None:
                return capture
        elif not (signed_handshake and http_method != "GET"):
            handshake = await _handshake(provider, parsed_body, query_params, uv_block,
                                         signing_secret, provider_id, subscription_id)
            if handshake is not None:
                return handshake

    # 4. Signature verification (skip for MS Graph GET validation handshake
    # which arrives before any signed payload — already handled above).
    if http_method == "GET":
        # GET that didn't trigger a handshake = nothing to do.
        return (200, {"status": "ok"}, {"content-type": "application/json"})

    sig_block = webhooks_block.get("signature") or {}
    verify = await _verified(
        provider, raw_body=raw_body, headers=headers_lc,
        signing_secret=signing_secret, manifest_sig_block=sig_block,
    )
    if not verify.ok:
        await _note_signature_failure(row, verify.reason)
        return (401, {"error": "signature verification failed", "reason": verify.reason},
                {"content-type": "application/json"})
    if signed_handshake and parsed_body is not None:
        handshake = await _handshake(provider, parsed_body, query_params, uv_block,
                                     signing_secret, provider_id, subscription_id)
        if handshake is not None:
            return handshake
    if parsed_body is None:
        parsed_body = await _parse_body(raw_body)

    # 5-8. Normalize → canonicalize → gate → dedup → match → fire → aggregate.
    # Shared with the relay-forwarded ingest (which verifies the relay's
    # forward signature instead of the vendor's, then fans IN here).
    response = await _process_subscription_events(
        row=row,
        provider=provider,
        webhooks_block=webhooks_block,
        parsed_body=parsed_body,
        headers_lc=headers_lc,
    )
    return (200, response, {"content-type": "application/json"})


async def _handshake(provider: Any, parsed_body: Any, query_params: dict[str, str] | None,
                     uv_block: dict, signing_secret: str, provider_id: str,
                     subscription_id: str) -> tuple[int, Any, dict[str, str]] | None:
    """The provider's answer to a vendor's URL-verification handshake, None
    for a request that is none (or a handler that raised)."""
    try:
        handshake = await provider.handle_url_verification(
            request_body=parsed_body if isinstance(parsed_body, dict) else {},
            query_params=query_params or {},
            manifest_uv_block=uv_block,
            signing_secret=signing_secret,
        )
    except Exception as e:
        logger.exception("url verification handler raised for provider=%s sub=%s: %s",
                         provider_id, subscription_id, e)
        return None
    if handshake is None:
        return None
    status, body, resp_headers = handshake
    return (status, body, resp_headers)


# ---------------------------------------------------------------------------
# The app webhook (a GitHub App's one hook, the app-level secret)
# ---------------------------------------------------------------------------

# The app secret per provider from memory while younger than a minute, read
# again at once after a refused signature (a rotation): an unauthenticated
# flood never costs a job in the shared pre-auth gate.
_APP_SECRET_TTL_S = 60.0
_APP_SECRET_RETRY_S = 5.0
_app_secrets: dict[str, tuple[str, float]] = {}
_APP_DEDUP_PREFIX = "app:"
# A forwarded lifecycle event re-lists every account it touches with its own
# token. The relay waits ten seconds for an answer: past this many the
# delivery is answered and the re-list finishes behind it.
_FORWARDED_ANSWER_S = 8.0


@dataclass
class AppReceiveContext:
    """What the app route loads before the body: the manifest, its
    ``app_webhook`` block and the app secret."""

    manifest: Any
    webhooks_block: dict
    signing_secret: str


def _read_app_secret(manifest: Any, webhooks_block: dict) -> str:
    """The app-level webhook secret from the admin's bundle, only while the
    bundle's kind is a GitHub App (any other kind has no app webhook)."""
    from storage.identity import credential_store, oauth_app_kinds
    oauth = (manifest.credentials.oauth or {}) if manifest and manifest.credentials else {}
    bundle = str(oauth.get("app_credential") or "")
    key = str((webhooks_block.get("app_webhook") or {}).get("secret_credential_key") or "")
    if not bundle or not key:
        return ""
    creds = credential_store.get_infra_credentials(bundle) or {}
    if oauth_app_kinds.active_kind(oauth, creds) != oauth_app_kinds.KIND_GITHUB_APP:
        return ""
    return str(creds.get(key) or "")


async def _app_secret(provider_id: str, manifest: Any, webhooks_block: dict, *, max_age_s: float) -> str:
    hit = _app_secrets.get(provider_id)
    if hit is not None and time.monotonic() - hit[1] < max_age_s:
        return hit[0]
    async with cast("asyncio.Lock", _bound.current().relay_lock):  # current() sets it
        hit = _app_secrets.get(provider_id)
        if hit is not None and time.monotonic() - hit[1] < max_age_s:
            return hit[0]
        try:
            async with _preauth_slot():
                value = await run_db(_read_app_secret, manifest, webhooks_block)
        except _Busy:
            return hit[0] if hit is not None else ""
        _app_secrets[provider_id] = (value, time.monotonic())
        return value


async def load_app_receive_context(provider_id: str) -> tuple[AppReceiveContext | None, tuple | None]:
    """Step 1 of an app receive, before the body: the manifest with an
    ``app_webhook`` block for the provider and the app secret (404 before
    the body when there is no block, another kind, or no secret)."""
    manifest, webhooks_block = _manifest_for_webhook_provider(provider_id)
    if manifest is None or not webhooks_block.get("app_webhook"):
        return None, (404, {"error": "no app webhook for this provider"}, _JSON_CT)
    secret = await _app_secret(provider_id, manifest, webhooks_block, max_age_s=_APP_SECRET_TTL_S)
    if not secret:
        return None, (404, {"error": "no app webhook secret is set"}, _JSON_CT)
    return AppReceiveContext(manifest, webhooks_block, secret), None


async def dispatch_app_webhook(
    *,
    provider_id: str,
    raw_body: bytes,
    headers: dict[str, str],
    context: AppReceiveContext,
) -> tuple[int, dict, dict[str, str]]:
    """Receive a delivery of the app's own webhook: the signature against
    the app secret (401 on a mismatch, a rotation re-read once), the parse,
    the delivery id through the dedup ring, the installation lifecycle
    (every account that holds the installation learns of the change), then
    every subscription on that installation runs the standard pipeline."""
    try:
        provider = webhook_providers.get_provider(provider_id)
    except KeyError:
        return (500, {"error": f"unknown provider {provider_id}"}, _JSON_CT)
    headers_lc = {k.lower(): v for k, v in (headers or {}).items()}
    sig_block = context.webhooks_block.get("signature") or {}
    verify = await _verified(
        provider, raw_body=raw_body, headers=headers_lc,
        signing_secret=context.signing_secret, manifest_sig_block=sig_block,
    )
    if not verify.ok:
        fresh = await _app_secret(provider_id, context.manifest, context.webhooks_block,
                                  max_age_s=_APP_SECRET_RETRY_S)
        if fresh and fresh != context.signing_secret:
            verify = await _verified(
                provider, raw_body=raw_body, headers=headers_lc,
                signing_secret=fresh, manifest_sig_block=sig_block,
            )
    if not verify.ok:
        return (401, {"error": "signature verification failed", "reason": verify.reason}, _JSON_CT)
    parsed_body = await _parse_body(raw_body)
    body = parsed_body if isinstance(parsed_body, dict) else {}
    delivery_id = provider.extract_event_id(body=body, headers=headers_lc, manifest_block=context.webhooks_block)
    if delivery_id and await _is_duplicate(_APP_DEDUP_PREFIX + provider_id, delivery_id):
        return (200, {"status": "duplicate", "fired": 0}, _JSON_CT)
    try:
        return await _dispatch_installation_event(
            provider_id=provider_id, provider=provider, manifest=context.manifest,
            webhooks_block=context.webhooks_block, body=body, headers_lc=headers_lc,
            confirm=True, delivery_mode="vendor",
        )
    except Exception:
        # The same delivery sent again is processed, as on the relay's path.
        if delivery_id:
            await _forget_delivery(_APP_DEDUP_PREFIX + provider_id, delivery_id)
        raise


async def _dispatch_installation_event(
    *, provider_id: str, provider: Any, manifest: Any, webhooks_block: dict, body: dict,
    headers_lc: dict[str, str], confirm: bool, delivery_mode: str,
) -> tuple[int, dict, dict[str, str]]:
    """The lifecycle, then the subscriptions on the installation (vendor
    rows for the app route, relay rows for the forwarded path)."""
    from services.oauth import github_app_lifecycle
    from storage.identity import oauth_app_kinds
    app_hook = webhooks_block.get("app_webhook") or {}
    installation_id = str(walk_path(body=body, headers=headers_lc,
                                    path=str(app_hook.get("installation_id_path") or "")) or "")
    event_type = str(headers_lc.get("x-github-event") or "")
    if confirm:
        # A plain thread, not the bulk store lane: the confirmations call GitHub.
        detached: list[tuple[str, str]] = []
        await asyncio.to_thread(functools.partial(
            github_app_lifecycle.apply, provider_id, manifest, event_type, body,
            installation_id=installation_id, confirm=True, detached=detached,
        ))
        if detached:
            # The rows go within the answer's window; closing the chats on them
            # can outlast GitHub's wait, and goes on behind the answer.
            from core import background
            await asyncio.wait({background.spawn(
                _take_out_detached(detached, installation_id),
                name=f"detached-{installation_id}", owner="github-app")}, timeout=_FORWARDED_ANSWER_S)
    else:
        from core import background
        task = background.spawn(
            _forwarded_lifecycle(provider_id, manifest, event_type, body, installation_id),
            name=f"forwarded-{installation_id or 'authorization'}", owner="github-app",
        )
        await asyncio.wait({task}, timeout=_FORWARDED_ANSWER_S)
        failed = task.exception() if task.done() and not task.cancelled() else None
        if failed is not None:
            # Failed within the answer's window: the caller forgets the
            # delivery and answers 500, so the relay's retry runs it. A
            # re-list still running past the window keeps its answer.
            raise failed
    if not installation_id:
        return (200, {"status": "ignored", "reason": "no_installation"}, _JSON_CT)
    rows = [
        r for r in await run_db(
            webhook_subscription_store.list_subscriptions,
            provider_id=provider_id, vendor_target=installation_id,
            target_kind=oauth_app_kinds.INSTALLATION_TARGET_KIND, delivery_mode=delivery_mode,
        )
        if r.get("status") in webhook_subscription_store.RECEIVING
    ]
    rows = await _receiving_rows(rows)
    if not rows:
        return (200, {"status": "ignored", "reason": "unknown_installation", "fired": 0}, _JSON_CT)
    standing = await asyncio.to_thread(_installation_rows_standing, rows, installation_id)
    total_fired = 0
    results: list[dict[str, Any]] = []
    for row, why in zip(rows, standing, strict=True):
        if why:
            logger.info("installation %s: subscription %s skipped (%s)", installation_id, row["id"], why)
            results.append({"subscription_id": row["id"], "fired": 0, "skipped": why})
            continue
        resp = await _process_subscription_events(
            row=row, provider=provider, webhooks_block=webhooks_block,
            parsed_body=body, headers_lc=headers_lc,
        )
        total_fired += int(resp.get("fired", 0))
        results.append({"subscription_id": row["id"], **resp})
    return (200, {"status": "ok", "fired": total_fired, "results": results}, _JSON_CT)


async def _forwarded_lifecycle(
    provider_id: str, manifest: Any, event_type: str, body: dict, installation_id: str,
) -> None:
    """One forwarded delivery's lifecycle, after the ones before it on the
    same installation: an older listing never lands over a newer one."""
    from services.oauth import github_app_lifecycle
    lock = _bound.current().forwarded.setdefault(installation_id or "authorization", asyncio.Lock())
    async with lock:
        detached: list[tuple[str, str]] = []
        await asyncio.to_thread(functools.partial(
            github_app_lifecycle.apply, provider_id, manifest, event_type, body,
            installation_id=installation_id, confirm=False, detached=detached,
        ))
        await _take_out_detached(detached, installation_id)


async def _take_out_detached(detached: list[tuple[str, str]], installation_id: str) -> None:
    """The rows of agents' own sets that acted as an installation deleted at
    GitHub, taken out through the one remover (a chat that chose one is
    closed and told). Never raises: the lifecycle is applied, and a retry of
    the delivery would find nothing left to tell."""
    from services.remote import chat_reload
    for mcp_name, agent in detached:
        try:
            await chat_reload.remove_service_account(mcp_name, agent, installation_id=installation_id)
        except Exception:  # one agent's set must not stop the others
            logger.exception("installation %s: the account of %s on %s was not taken out",
                             installation_id, mcp_name, agent)


def _installation_rows_standing(rows: list[dict], installation_id: str) -> list[str]:
    """Why each installation subscription may not receive now, ``""`` when
    it may: its subscriber must still own the installation (the account's
    meta as the last listing left it), and a service row's account must
    still be one of the agent's, standing and covering that very
    installation (``subscription_manager.service_row_covers``). The standing
    was checked once at the create; a Refresh since does not touch the row."""
    from services.webhooks import subscription_manager
    from storage.identity import oauth_app_kinds
    out: list[str] = []
    for row in rows:
        scope = str(row.get("scope") or "user")
        agent = row.get("agent") or None
        mcp_name = str(row.get("mcp_name") or "")
        label = str(row.get("account_label") or "")
        meta = subscription_manager._account_meta(
            scope=scope, owner=str(row.get("owner") or ""), agent=agent, mcp_name=mcp_name,
            account_label=label,
        )
        if scope == "service" and not subscription_manager.service_row_covers(
                mcp_name, agent or "", label, installation_id):
            out.append("not covered by the agent's account")
            continue
        out.append(oauth_app_kinds.installation_standing(meta, installation_id)
                   or _account_serves(scope, str(row.get("owner") or ""), agent, mcp_name, label))
    return out


# Why an installation subscription skipped an event whose account can no
# longer serve a session (its token ended for good).
ACCOUNT_CANNOT_SERVE = "the account can no longer serve"


def _account_serves(scope: str, owner: str, agent: str | None, mcp_name: str, label: str) -> str:
    """``""`` when the account a subscription acts as can still serve a
    session, else why not: a person's account and an agent's account bound
    as itself need a token that serves; an installation row is the
    installation's token, which the owner's standing above holds."""
    from services.oauth import github_apps
    from services.webhooks import subscription_manager
    owner_sub = owner
    if scope == "service":
        ref = subscription_manager.service_account(mcp_name, agent or "", label)
        if ref is None:
            return "not covered by the agent's account"
        if ref.installation_id:
            return ""
        owner_sub = ref.owner_sub
    return "" if github_apps.account_user_token(owner_sub, mcp_name, label) else ACCOUNT_CANNOT_SERVE


# What the receiver tells the relay it did with a forward
# (``X-OtoDock-Event-Outcome``, a closed set the relay logs).
OUTCOME_HEADER = "x-otodock-event-outcome"
OUTCOME_FIRED = "fired"
OUTCOME_NO_SUBSCRIPTION = "no_subscription"
OUTCOME_NOT_SELECTED = "not_selected"
OUTCOME_GONE = "gone"
# A forward that finds the provider gone re-reads it under the relay
# registration lock (a create holds it while its row is ``creating``), this
# long at most.
_GONE_LOCK_WAIT_S = 5.0


def _with_outcome(status: int, body: dict, outcome: str) -> tuple[int, dict, dict[str, str]]:
    return status, body, {**_JSON_CT, OUTCOME_HEADER: outcome}


def _outcome_of(results: list[dict], fired: int) -> str:
    """``fired`` when an action fired (or the event repeated one that did),
    else ``not_selected``: a subscription of the scope saw the event and
    neither its events nor its triggers selected it."""
    if fired > 0 or any(r.get("status") == "duplicate" for r in results):
        return OUTCOME_FIRED
    return OUTCOME_NOT_SELECTED


def _mcp_on(states: dict[str, bool], row: dict) -> bool:
    """A subscription receives while its MCP is installed and switched on
    (no state row reads as on)."""
    name = str(row.get("mcp_name") or "")
    return mcp_registry.get_manifest(name) is not None and states.get(name, True) is not False


async def _receiving_rows(rows: list[dict]) -> list[dict]:
    if not rows:
        return rows
    states = await run_db(mcp_store.get_all_mcp_states)
    return [r for r in rows if _mcp_on(states, r)]


async def _gone_or_unmatched(
    provider_id: str, headers_lc: dict[str, str], secret: str, body: dict,
) -> tuple[int, dict, dict[str, str]]:
    """No subscription here takes the forward. When nothing on this install
    takes the provider at all (``relay_events.provider_gone``), a 410 with
    the gone mark: the relay switches its endpoint for the provider off (it
    comes back at the next register). Else 200 ``no_subscription``. Gone is
    said only when certain: re-read under the registration lock, any doubt
    reads as not gone."""
    from services.webhooks import relay_events
    try:
        gone = await asyncio.to_thread(relay_events.provider_gone, provider_id)
        if gone:
            lock = relay_events.registration_lock()
            await asyncio.wait_for(lock.acquire(), timeout=_GONE_LOCK_WAIT_S)
            try:
                gone = await asyncio.to_thread(relay_events.provider_gone, provider_id)
            finally:
                lock.release()
    except Exception as e:  # noqa: BLE001  # an unsure answer must never switch the provider off
        logger.info("relay forward for %s: the gone check failed (%s), answered as unmatched", provider_id, e)
        gone = False
    if not gone:
        return _with_outcome(200, body, OUTCOME_NO_SUBSCRIPTION)
    timestamp = headers_lc.get("x-otodock-event-timestamp", "")
    logger.info("relay forward for %s: nothing here takes it, answered gone", provider_id)
    return 410, {"status": "gone"}, {
        **_JSON_CT, OUTCOME_HEADER: OUTCOME_GONE,
        "x-otodock-event-gone-signature": relay_events.gone_mark(secret, provider_id, timestamp),
    }


async def dispatch_relay_webhook(
    *,
    provider_id: str,
    raw_body: bytes,
    headers: dict[str, str],
) -> tuple[int, dict, dict[str, str]]:
    """Receive a relay-FORWARDED vendor event (hosted event delivery).

    The OtoDock relay verified the vendor's signature upstream and re-signed
    the VERBATIM body with this install's forward secret. Flow:

      1. Verify the forward signature (constant ``_RELAY_SIG_BLOCK`` + the
         secret in ``infra_credentials['otodock-relay']``) before anything
         else: only the relay holds that secret.
      2. Resolve the manifest declaring ``provider_id``.
      3. Extract the workspace id via the manifest's ``workspace_id_path``.
      4. Fan IN: every relay-delivered subscription whose ``vendor_target``
         equals the workspace id (the defense against a relay mis-route) and
         whose MCP is installed and on runs the standard pipeline.
      5. Nothing ran: ``_gone_or_unmatched`` (a signed 410 when nothing on
         this install takes the provider).

    Every 200 carries ``X-OtoDock-Event-Outcome`` (``fired``,
    ``not_selected``, ``no_subscription``); 401 only on signature failure
    (the relay drops hard-4xx forwards without retrying).
    """
    json_ct = {"content-type": "application/json"}

    headers_lc = {k.lower(): v for k, v in (headers or {}).items()}
    hinted = headers_lc.get("x-otodock-event-provider", provider_id)
    if hinted != provider_id:
        return (400, {"error": "provider header mismatch"}, json_ct)

    from auth.webhook_providers.generic import GenericWebhookProvider

    relay = GenericWebhookProvider(provider_id="relay")
    forward_secret = await _forward_secret(max_age_s=_RELAY_SECRET_TTL_S)
    verify = await _verified(
        relay, raw_body=raw_body, headers=headers_lc, signing_secret=forward_secret,
        manifest_sig_block=_RELAY_SIG_BLOCK,
    )
    if not verify.ok:
        # The relay may have rotated the secret: one re-read per retry
        # window, then the same check again.
        fresh = await _forward_secret(max_age_s=_RELAY_SECRET_RETRY_S)
        if fresh != forward_secret:
            forward_secret = fresh
            verify = await _verified(
                relay, raw_body=raw_body, headers=headers_lc, signing_secret=fresh,
                manifest_sig_block=_RELAY_SIG_BLOCK,
            )
    if not verify.ok:
        return (401, {"error": "forward signature verification failed",
                      "reason": verify.reason}, json_ct)

    manifest, webhooks_block = _manifest_for_webhook_provider(provider_id)
    workspace_id_path = webhooks_block.get("workspace_id_path", "") if webhooks_block else ""
    app_hook = (webhooks_block.get("app_webhook") or {}) if webhooks_block else {}
    if manifest is None or (not workspace_id_path and not app_hook):
        return await _gone_or_unmatched(
            provider_id, headers_lc, forward_secret,
            {"status": "ignored", "reason": "provider is not relay-capable on this install"})

    parsed_body = await _parse_body(raw_body)
    if app_hook and not workspace_id_path:
        # The relay forwards the app's deliveries (signed by GitHub, not
        # confirmed: the lifecycle re-lists), routed by the installation,
        # once per delivery.
        try:
            provider = webhook_providers.get_provider(provider_id)
        except KeyError:
            return (500, {"error": f"unknown provider {provider_id}"}, json_ct)
        body = parsed_body if isinstance(parsed_body, dict) else {}
        delivery_id = provider.extract_event_id(body=body, headers=headers_lc, manifest_block=webhooks_block)
        ring = _APP_DEDUP_PREFIX + "relay:" + provider_id
        if delivery_id and await _is_duplicate(ring, delivery_id):
            return (200, {"status": "duplicate", "fired": 0}, json_ct)
        try:
            status, answer, out_headers = await _dispatch_installation_event(
                provider_id=provider_id, provider=provider, manifest=manifest,
                webhooks_block=webhooks_block, body=body,
                headers_lc=headers_lc, confirm=False, delivery_mode="relay",
            )
        except Exception:
            # The relay retries a failed forward: it must not read as a repeat.
            if delivery_id:
                await _forget_delivery(ring, delivery_id)
            raise
        if status == 200 and answer.get("status") == "ignored":
            return await _gone_or_unmatched(provider_id, headers_lc, forward_secret, answer)
        if status == 200:
            ran = [r for r in answer.get("results") or [] if not r.get("skipped")]
            if not ran:
                return _with_outcome(200, answer, OUTCOME_NO_SUBSCRIPTION)
            return _with_outcome(200, answer, _outcome_of(ran, int(answer.get("fired") or 0)))
        return status, answer, out_headers
    workspace_id = walk_path(
        body=parsed_body, headers=headers_lc, path=workspace_id_path,
    )
    if not workspace_id:
        return await _gone_or_unmatched(
            provider_id, headers_lc, forward_secret, {"status": "ignored", "reason": "no_workspace_id"})

    rows = await _receiving_rows([
        r for r in await run_db(
            webhook_subscription_store.list_subscriptions,
            provider_id=provider_id, vendor_target=workspace_id,
            delivery_mode="relay",
        )
        if r.get("status") in webhook_subscription_store.DELIVERING
    ])
    if not rows:
        return await _gone_or_unmatched(
            provider_id, headers_lc, forward_secret, {"status": "no_subscriptions", "fired": 0})

    try:
        provider = webhook_providers.get_provider(provider_id)
    except KeyError:
        return (500, {"error": f"unknown provider {provider_id}"}, json_ct)

    total_fired = 0
    results: list[dict[str, Any]] = []
    for row in rows:
        resp = await _process_subscription_events(
            row=row, provider=provider, webhooks_block=webhooks_block,
            parsed_body=parsed_body, headers_lc=headers_lc,
        )
        total_fired += int(resp.get("fired", 0))
        results.append({"subscription_id": row["id"], **resp})
    return _with_outcome(200, {"status": "ok", "fired": total_fired, "results": results},
                         _outcome_of(results, total_fired))


def _manifest_for_webhook_provider(provider_id: str):
    """First loaded manifest declaring ``provider_id`` in an available
    webhooks block → (manifest, webhooks_block) or (None, {})."""
    for manifest in mcp_registry.get_all_manifests().values():
        webhooks = manifest.credentials.webhooks if manifest.credentials else None
        if not webhooks or not webhooks.get("available", False):
            continue
        if webhooks.get("provider_id") != provider_id:
            continue
        return manifest, webhooks
    return None, {}


def event_source(provider_id: str, subscription_id: str, event_type: str) -> str:
    """The run source a vendor's event writes: the subscription it came
    through, which ``subscription_of_source`` reads back."""
    return f"webhook:{provider_id}/{subscription_id}/{event_type}"


def subscription_of_source(source: str, trigger_type: str) -> tuple[str, str] | None:
    """``(provider_id, subscription_id)`` of a source ``event_source`` wrote
    on a run a trigger's fire started (``trigger_type``, the run row's own
    record of what started it); None for every other source (a key's call,
    a test fire, a schedule) and for a run anything else started, whatever
    its source reads."""
    from services.scheduler import task_kinds
    if trigger_type != task_kinds.TRIGGER_TRIGGER:
        return None
    kind, _, rest = (source or "").partition(":")
    provider, _, rest = rest.partition("/")
    subscription, slash, _event = rest.partition("/")
    return (provider, subscription) if kind == "webhook" and provider and subscription and slash else None


async def _process_subscription_events(
    *,
    row: dict,
    provider: Any,
    webhooks_block: dict,
    parsed_body: Any,
    headers_lc: dict[str, str],
) -> dict[str, Any]:
    """Steps 5-8 of the receive flow for ONE subscription, after the
    transport-level checks (row status, manifest, vendor/relay signature)
    have passed. Returns the JSON response body (always served as 200 —
    vendors retry on non-2xx and trigger-fire errors must not loop them)."""
    subscription_id = row["id"]
    provider_id = row.get("provider_id", "")

    # 5. Normalize payload into a list of events (batched vendors yield N>1,
    # single-event vendors yield a 1-element list via the ABC default).
    try:
        events = provider.normalize_payload_batch(
            body=parsed_body if isinstance(parsed_body, dict) else {},
            headers=headers_lc,
            manifest_block=webhooks_block,
        )
    except Exception as e:
        logger.exception(
            "normalize_payload_batch raised for provider=%s sub=%s: %s",
            provider_id, subscription_id, e,
        )
        events = []

    if not events:
        # Empty batch (vendor sent value=[] or normalize raised) — record
        # the receipt but don't fan out.
        try:
            await run_db(webhook_subscription_store.record_event_received, subscription_id)
        except psycopg.Error as ex:
            logger.warning(
                "record_event_received failed for sub=%s: %s",
                subscription_id, ex,
            )
        return {"status": "no_events", "fired": 0}

    # Subscription gate input: the events the user actually selected.
    selected_events = row.get("selected_events")
    if isinstance(selected_events, str):
        try:
            selected_events = json.loads(selected_events or "[]")
        except json.JSONDecodeError:
            selected_events = []
    if not isinstance(selected_events, list):
        selected_events = []

    # 6. Per-event loop: canonicalize, gate, dedup, match triggers, fire.
    per_event_results: list[dict[str, Any]] = []
    total_fired = 0
    all_errors: list[str] = []
    duplicate_count = 0
    no_trigger_count = 0
    ignored_count = 0
    body_dict = parsed_body if isinstance(parsed_body, dict) else {}
    event_catalog = webhooks_block.get("event_catalog") or []
    # The subscription's enabled triggers, read once per request, on the
    # first event that passes the gate and the dedup (a batch of nothing but
    # repeats costs no query).
    trigger_rows: list[dict] | None = None
    # The GitHub reach each trigger's run would carry, read once a delivery.
    reaches: dict[str, Any] = {}
    for event in events:
        # Canonicalize the event type to its catalog key (slack: raw
        # "message" + channel_type=channel → "message.channels") so BOTH the
        # subscription gate and trigger event_filters work in catalog
        # vocabulary. First match wins; no match keeps the raw type.
        keys = resolve_catalog_keys(
            body=body_dict, headers=headers_lc,
            raw_event_type=event.event_type, event_catalog=event_catalog,
        )
        if keys:
            event.event_type = keys[0]

        # Gate: events outside the subscription's selection are
        # acknowledged but ignored — BEFORE dedup so the ring stays clean.
        if selected_events and event.event_type not in selected_events:
            ignored_count += 1
            logger.info(
                "webhook gate: sub=%s ignored event_type=%r (selected=%s)",
                subscription_id, event.event_type, selected_events,
            )
            per_event_results.append({
                "event_type": event.event_type,
                "status": "ignored",
                "fired": 0,
            })
            continue

        if event.vendor_event_id:
            if await _is_duplicate(subscription_id, event.vendor_event_id):
                duplicate_count += 1
                per_event_results.append({
                    "event_type": event.event_type,
                    "event_id": event.vendor_event_id,
                    "status": "duplicate",
                    "fired": 0,
                })
                continue

        # The event is recorded: work that fails from here forgets it, so the
        # sender's next try is processed, not answered as a repeat.
        try:
            if trigger_rows is None:
                trigger_rows = await run_db(
                    trigger_store.list_triggers,
                    enabled_only=True, subscription_id=subscription_id,
                )
            matching_triggers = _matching_triggers(trigger_rows, event)
            held = await _held_to_reach(row, matching_triggers, event, reaches)
            if matching_triggers and not held:
                ignored_count += 1
                logger.info(
                    "webhook list: sub=%s ignored event_type=%r of %r (outside the repository list)",
                    subscription_id, event.event_type, (event.target or {}).get("id") or "",
                )
                per_event_results.append({
                    "event_type": event.event_type,
                    "status": "ignored",
                    "reason": "outside the list",
                    "fired": 0,
                })
                continue
            matching_triggers = held
            if not matching_triggers:
                no_trigger_count += 1
                per_event_results.append({
                    "event_type": event.event_type,
                    "status": "no_triggers",
                    "fired": 0,
                })
                continue

            # Enrichment — manifest-driven ID→name lookups, run ONLY
            # for events that will actually fire (no vendor calls for ignored /
            # untriggered events). Fail-open: raw IDs still fire fine.
            from services.webhooks import event_enrichment
            await event_enrichment.enrich_event(
                event, row=row, webhooks_block=webhooks_block,
            )

            fired, errors = await _fan_out_fire(
                triggers=matching_triggers,
                body=body_dict,
                event=event,
                trigger_source=event_source(provider_id, subscription_id, event.event_type),
                # One key per vendor event across every subscription that sees it
                # (a repository hook and its organization's, two accounts, relay
                # fan-in): the action it wakes runs once.
                event_id=vendor_event_key(provider_id, event.global_event_id),
            )
            total_fired += fired
            all_errors.extend(errors)
            # What neither fired nor failed was a duplicate: another
            # subscription's delivery of the same event woke the action first.
            dupes = len(matching_triggers) - fired - len(errors)
            all_dupes = dupes > 0 and not fired and not errors
            duplicate_count += int(all_dupes)
            per_event_results.append({
                "event_type": event.event_type,
                "status": "duplicate" if all_dupes else "ok",
                "fired": fired,
                **({"duplicates": dupes} if dupes > 0 else {}),
                **({"errors": errors} if errors else {}),
            })
        except Exception:
            if event.vendor_event_id:
                await _forget_delivery(subscription_id, event.vendor_event_id)
            raise

    # 7. Record receive housekeeping (best-effort, once per inbound request).
    try:
        await run_db(webhook_subscription_store.record_event_received, subscription_id)
    except psycopg.Error as e:
        logger.warning(
            "record_event_received failed for sub=%s: %s", subscription_id, e,
        )

    # 8. Aggregate response. Single-event call sites get the legacy shape
    # (top-level event_type). Batched call sites also see per-event detail
    # in the ``events`` array.
    if total_fired > 0:
        top_status: str = "ok"
    elif duplicate_count == len(events):
        top_status = "duplicate"
    elif no_trigger_count == len(events):
        top_status = "no_triggers"
    elif ignored_count == len(events):
        top_status = "ignored"
    else:
        top_status = "ok"
    response: dict[str, Any] = {
        "status": top_status,
        "fired": total_fired,
        "event_type": events[0].event_type if len(events) == 1 else "",
    }
    if len(events) > 1:
        response["events"] = per_event_results
    if all_errors:
        response["errors"] = all_errors
    return response


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

# An HMAC over a body this large is worth a thread hop; below it the hop
# costs more loop time than the digest (the receive caps bound the body).
_VERIFY_OFF_LOOP_BYTES = 256 * 1024
# A body this large is parsed in a worker thread (a 25 MB delivery).
_PARSE_OFF_LOOP_BYTES = 1024 * 1024


async def _verified(provider, *, raw_body: bytes, **kw):
    """The provider's signature check, in a worker thread once the body is
    large enough for the digest to show on the loop."""
    if len(raw_body) > _VERIFY_OFF_LOOP_BYTES:
        return await asyncio.to_thread(provider.verify_signature, raw_body=raw_body, **kw)
    return provider.verify_signature(raw_body=raw_body, **kw)


async def _parse_body(raw: bytes) -> Any:
    """``_safe_parse_json``, in a worker thread for a large body."""
    if len(raw) > _PARSE_OFF_LOOP_BYTES:
        return await asyncio.to_thread(_safe_parse_json, raw)
    return _safe_parse_json(raw)


def _safe_parse_json(raw: bytes) -> Any:
    """Parse JSON body. Returns empty dict on parse failure (vendors
    occasionally send empty body for handshakes)."""
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except (ValueError, json.JSONDecodeError):
        return {}


def _sample_context(subscription_id: str) -> tuple[dict | None, dict]:
    """A subscription's row and its manifest's webhook block, for a test
    fire's sample. Synchronous."""
    row = webhook_subscription_store.get_subscription(subscription_id)
    if not row:
        return None, {}
    manifest = mcp_registry.get_manifest(row.get("mcp_name") or "")
    return row, ((manifest.credentials.webhooks or {}) if manifest and manifest.credentials else {})


async def sample_event(trigger_row: dict, body: dict) -> NormalizedEvent | None:
    """A test fire's sample body as a vendor's delivery of it reaches a
    trigger of a vendor subscription: through the provider's normalizer
    and the catalog's keys. None for a trigger of no subscription, or one
    whose subscription, provider or event the sample does not name."""
    subscription_id = trigger_row.get("subscription_id") or ""
    if not subscription_id:
        return None
    row, webhooks_block = await run_db(_sample_context, subscription_id)
    if row is None:
        return None
    try:
        provider = webhook_providers.get_provider(row.get("provider_id") or "")
        events = provider.normalize_payload_batch(body=body, headers={}, manifest_block=webhooks_block)
    except Exception:  # noqa: BLE001  # a sample the normalizer cannot read fires as it was sent
        logger.info("test fire: the sample is no event of %s", row.get("provider_id"), exc_info=True)
        return None
    if not events:
        return None
    event = events[0]
    keys = resolve_catalog_keys(body=body, headers={}, raw_event_type=event.event_type,
                                event_catalog=webhooks_block.get("event_catalog") or [])
    if keys:
        event.event_type = keys[0]
    return event


def _load_receive_context(subscription_id: str) -> tuple[dict | None, Any, str]:
    """The pre-auth store work of one request, run as ONE executor job: the
    row, its manifest, and (only for a row that can receive under a manifest
    that still declares a receiver) the signing secret. The decisions stay
    with the caller, in the same order as before."""
    row = webhook_subscription_store.get_subscription(subscription_id)
    if not row:
        return None, None, ""
    manifest = mcp_registry.get_manifest(row["mcp_name"])
    webhooks_block = (manifest.credentials.webhooks or {}) if manifest and manifest.credentials else {}
    secret = ""
    if (row.get("status") in webhook_subscription_store.RECEIVING
            and webhooks_block.get("available", False)):
        secret = _resolve_signing_secret(webhooks_block=webhooks_block, row=row)
    return row, manifest, secret


async def note_body_refusal(row: dict, cap: int) -> None:
    """A delivery over its cap, shown on the subscription like a refused
    signature (the vendor rarely retries one)."""
    await _note_refusal(row, f"body over {cap // (1024 * 1024)} MB refused")


async def _note_signature_failure(row: dict, reason: str) -> None:
    await _note_refusal(row, f"signature: {reason}")


async def _note_refusal(row: dict, what: str) -> None:
    """Count a refused delivery (a signature, a body over its cap); write
    the row's ``last_error`` at most once
    per ``_SIGNATURE_NOTE_INTERVAL_S`` per subscription, with the refusals
    since the previous note. A row still ``creating`` takes no note (its
    first deliveries may arrive before the vendor confirms)."""
    if row.get("status") == webhook_subscription_store.CREATING:
        return
    sid = row["id"]
    now = time.monotonic()
    count, last = _signature_failures.get(sid, (0, None))
    count += 1
    if last is not None and now - last < _SIGNATURE_NOTE_INTERVAL_S:
        _signature_failures[sid] = (count, last)
        return
    if sid not in _signature_failures and len(_signature_failures) >= _SIGNATURE_FAILURES_MAX:
        oldest = min(_signature_failures, key=lambda k: _signature_failures[k][1])
        del _signature_failures[oldest]
    _signature_failures[sid] = (0, now)
    try:
        await run_db(webhook_subscription_store.note_last_error,
                     sid, f"{what} ({count} refused)")
    except psycopg.Error:
        logger.warning("refusal note failed for sub=%s", sid, exc_info=True)


def _read_forward_secret() -> str:
    from services.billing import relay_client
    from storage.identity import credential_store
    return (
        credential_store.get_infra_credentials(
            relay_client.EVENTS_FORWARD_SECRET_SLUG) or {}
    ).get(relay_client.EVENTS_FORWARD_SECRET_KEY, "")


async def _forward_secret(*, max_age_s: float) -> str:
    """The relay's forward secret, from memory while younger than
    ``max_age_s`` (an empty value too: an install with no relay pays no
    read), else read once through the executor under a lock."""
    global _relay_secret
    hit = _relay_secret
    if hit is not None and time.monotonic() - hit[1] < max_age_s:
        return hit[0]
    async with cast("asyncio.Lock", _bound.current().relay_lock):  # current() sets it
        hit = _relay_secret
        if hit is not None and time.monotonic() - hit[1] < max_age_s:
            return hit[0]
        value = await run_db(_read_forward_secret)
        _relay_secret = (value, time.monotonic())
        return value


async def _handle_token_capture(
    *, subscription_id: str, uv_block: dict, parsed_body: Any,
    signing_secret: str,
) -> tuple[int, dict, dict[str, str]] | None:
    """In-band verification-token capture (``url_verification.kind:
    "verification_token_capture"``, Notion-class vendors).

    The vendor's one-time, UNSIGNED setup POST carries the permanent signing
    secret in its body — first-writer: store it only while the row holds no
    secret (a configured secret is never overwritten by an unsigned request),
    then ACK. Re-deliveries ACK without storing. The admin reveals the
    captured token via the existing per-subscription signing-secret endpoint
    to complete the vendor's Verify dialog. The token itself is NEVER logged.

    Returns None when the body isn't a token POST (normal events fall through
    to signature verification).
    """
    if not isinstance(parsed_body, dict):
        return None
    field = uv_block.get("request_field") or ""
    token = parsed_body.get(field) if field else None
    if not isinstance(token, str) or not token:
        return None
    if not signing_secret:
        # The check and the write are two executor hops now, so two setup
        # POSTs at once are serialized and the second sees the first's secret.
        async with cast("asyncio.Lock", _bound.current().capture_lock):  # current() sets it
            current = await run_db(
                webhook_subscription_store.get_signing_secret, subscription_id)
            if not current:
                await run_db(
                    webhook_subscription_store.update_signing_secret, subscription_id, token)
                logger.info(
                    "webhook verification token captured for subscription %s: reveal "
                    "it on the subscription card to verify at the vendor",
                    subscription_id,
                )
    response_field = uv_block.get("response_field") or "ok"
    content_type = uv_block.get("response_content_type") or "application/json"
    return (200, {response_field: True}, {"content-type": content_type})


def _resolve_signing_secret(*, webhooks_block: dict, row: dict) -> str:
    """Resolve the signing secret per the manifest's per-subscription-vs-platform
    flag.

    Per-subscription: read from ``webhook_subscriptions.signing_secret_enc``
    via the store (decrypted).

    Platform-wide: read from ``infra_credentials`` using
    ``signature.secret_credential_key``. The admin app-credentials form
    stores under the manifest's ``credentials.oauth.app_credential`` slug
    (e.g. ``slack-oauth-app``) — read that bundle first, falling back to
    the MCP name for manifests without an oauth block.
    """
    sig_block = webhooks_block.get("signature", {})
    if sig_block.get("per_subscription_secret", False):
        secret = webhook_subscription_store.get_signing_secret(row["id"])
        return secret or ""
    key = sig_block.get("secret_credential_key", "")
    if not key:
        return ""
    from services.mcp import mcp_registry
    from storage.identity import credential_store
    manifest = mcp_registry.get_manifest(row["mcp_name"])
    oauth_block = (manifest.credentials.oauth or {}) if manifest else {}
    for slug in (oauth_block.get("app_credential", ""), row["mcp_name"]):
        if not slug:
            continue
        creds = credential_store.get_infra_credentials(slug) or {}
        if creds.get(key):
            return creds[key]
    return ""


async def _is_duplicate(subscription_id: str, event_id: str) -> bool:
    """Check + record event_id in the dedup ring."""
    key = f"{subscription_id}:{event_id}"
    now = time.monotonic()
    async with _DEDUP_LOCK:
        # Evict stale entries opportunistically (TTL prune).
        while _DEDUP_RING and (now - _DEDUP_RING[0][1]) > _DEDUP_TTL_SECONDS:
            _DEDUP_RING.popleft()
        for k, _ts in _DEDUP_RING:
            if k == key:
                return True
        _DEDUP_RING.append((key, now))
        return False


async def _forget_delivery(subscription_id: str, event_id: str) -> None:
    """Drop a recorded delivery whose processing failed (``_is_duplicate``
    records before the work runs)."""
    key = f"{subscription_id}:{event_id}"
    async with _DEDUP_LOCK:
        kept = [(k, ts) for k, ts in _DEDUP_RING if k != key]
        _DEDUP_RING.clear()
        _DEDUP_RING.extend(kept)


async def _held_to_reach(row: dict, triggers: list[dict], event: NormalizedEvent,
                         reaches: dict[str, Any]) -> list[dict]:
    """The triggers an event may fire under the GitHub reaches of each one's
    agent (``subscription_manager.trigger_reaches``, ``event_in_reach``),
    read once an agent for a delivery."""
    from services.webhooks import subscription_manager
    out: list[dict] = []
    for trigger in triggers:
        key = str(trigger.get("agent") or "")
        if key not in reaches:
            reaches[key] = await run_db(subscription_manager.trigger_reaches, row, trigger)
        if all(subscription_manager.event_in_reach(reach, event) for reach in reaches[key]):
            out.append(trigger)
    return out


def _matching_triggers(rows: list[dict], event: NormalizedEvent) -> list[dict]:
    """The subscription's enabled triggers (already read for this request)
    whose event_filter matches the event."""
    matches: list[dict] = []
    for row in rows:
        event_filter = row.get("event_filter")
        # Tolerate JSONB returning as str or already-dict.
        if isinstance(event_filter, str):
            try:
                event_filter = json.loads(event_filter or "{}")
            except json.JSONDecodeError:
                event_filter = {}
        if not isinstance(event_filter, dict):
            event_filter = {}
        if match_event_filter(event=event, event_filter=event_filter):
            matches.append(row)
    return matches


_DUPLICATE = "duplicate"


async def _fan_out_fire(
    *,
    triggers: list[dict],
    body: dict,
    event: NormalizedEvent,
    trigger_source: str,
    event_id: str = "",
) -> tuple[int, list[str]]:
    """Fire all matching triggers concurrently. Returns (fired_count,
    errors); a fire whose only action was a duplicate of this event (the
    same ``event_id`` already woke that action) counts in neither."""
    # Lazy import to avoid circular: trigger_manager imports scheduler which
    # imports a lot.
    from services.scheduler import trigger_manager

    async def fire_one(trigger_row: dict) -> str | None:
        try:
            res = await trigger_manager.fire_trigger(
                trigger_row, body,
                trigger_source=trigger_source,
                vendor_event=event,
                event_id=event_id,
            )
            return _DUPLICATE if (res or {}).get("actions") == [_DUPLICATE] else None
        except Exception as e:  # noqa: BLE001  # a trigger's failure becomes its result line, the others still fire
            return f"trigger {trigger_row.get('id')}: {type(e).__name__}: {e}"

    results = await asyncio.gather(
        *[fire_one(t) for t in triggers],
        return_exceptions=False,
    )
    errors = [r for r in results if r and r != _DUPLICATE]
    fired = sum(1 for r in results if r is None)
    return (fired, errors)

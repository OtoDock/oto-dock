"""Vendor-webhook subscription orchestration.

Owns the create / delete / renew flow that talks to the vendor's webhook
API. Pure storage lives in ``storage/automation/webhook_subscription_store.py``;
this module wires storage to:

* OAuth token resolution (``oauth_account_store._read_oauth_token``)
* Manifest template substitution (``_render_template``)
* httpx calls to vendor APIs

Cleanup hooks (``cleanup_user_subscriptions`` etc.) wrap storage rows in
best-effort vendor DELETE — orphan-tolerant when the vendor rejects.

The dispatcher (``services.webhooks.webhook_dispatcher``) is the receive side and
doesn't go through this module — it reads subscription rows directly and
calls ``record_event_received`` after fan-out.
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
import psycopg

import config
from auth import github_reach
from core.session.visibility import SCOPE_AGENT, SCOPE_USER
from services.mcp import mcp_registry
from services.oauth import credential_resolver
from services.oauth.oauth_account_store import (
    MCP_AUTHORIZATION_FLOW,
    _read_oauth_token,
    account_token_path,
    get_token_dir,
)
from services.webhooks import relay_events, vendor_http
from services.webhooks.webhook_template import (
    _TOKEN_RE,
    _build_substitutions,
    _substitute_string,
    _substitute_value,
    _walk_dot_path,
)
from storage import database as task_store
from storage.automation import webhook_subscription_store
from storage.identity import oauth_app_kinds
from storage.pg import run_db

logger = logging.getLogger("otodock.subscription-manager")


class SubscriptionError(Exception):
    """Base for subscription orchestration errors. Carries an HTTP-ish
    ``status`` so the API layer can map cleanly."""

    def __init__(self, message: str, *, status: int = 500, detail: Any = None):
        super().__init__(message)
        self.status = status
        self.detail = detail


class SubscriptionPermissionError(SubscriptionError):
    def __init__(self, message: str, detail: Any = None):
        super().__init__(message, status=403, detail=detail)


class SubscriptionScopeError(SubscriptionError):
    """Raised when the bound OAuth account lacks one or more required scopes."""

    def __init__(self, message: str, *, required_scopes: list[str], detail: Any = None):
        super().__init__(message, status=400, detail=detail)
        self.required_scopes = required_scopes


class VendorAPIError(SubscriptionError):
    """Raised when the vendor's webhook API returns a non-expected status.

    Surfaces as 422 (not 502): Cloudflare-class edges replace origin
    502/504 bodies with their own branded HTML error page, which would
    hide the vendor's actual rejection from the dashboard. 422 carries
    the vendor_status/vendor_body detail through untouched.
    """

    def __init__(self, message: str, *, vendor_status: int, vendor_body: str = ""):
        super().__init__(message, status=422, detail={"vendor_status": vendor_status,
                                                       "vendor_body": vendor_body[:500]})
        self.vendor_status = vendor_status
        self.vendor_body = vendor_body


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _prepare_create(
    *,
    webhooks_block: dict,
    user_sub: str,
    scope: str,
    agent: str | None,
    mcp_name: str,
    account_label: str,
    vendor_target: str,
    selected_events: list[str],
    caller_is_admin: bool,
    target_kind: str,
) -> tuple[str, str, dict, str]:
    """A create's checks and the reads they make, one ``run_db`` job before the
    row exists (a ``SubscriptionError`` crosses it). Returns the target as it
    will be stored, the target kind, its entry and the effective registration
    mode."""
    provider_id = webhooks_block.get("provider_id", "")
    catalog = webhooks_block.get("event_catalog", [])

    # A service-scope subscription registers with one account of the agent's
    # own set: every later step opens that account's lender's token dir at
    # its label (scopes, extra, target tokens, effective mode). There is no
    # platform service-account fallback.
    if scope == "service":
        if not agent:
            raise SubscriptionError(
                "service-scope subscription requires an agent", status=400,
            )
        if service_account(mcp_name, agent, account_label) is None:
            raise SubscriptionError(not_in_the_set(mcp_name, account_label), status=400)

    # An installation of a GitHub-App account as the target: the app's own
    # webhook delivers, nothing is registered at the vendor, the app's
    # permissions decide (no scope check). An older client that sends no
    # kind for such an account means this one.
    account_meta = _account_meta(scope=scope, owner=user_sub, agent=agent, mcp_name=mcp_name,
                                 account_label=account_label)
    if not target_kind and webhooks_block.get("app_webhook") and oauth_app_kinds.is_github_app_meta(account_meta):
        target_kind = oauth_app_kinds.INSTALLATION_TARGET_KIND
    installation_target = target_kind == oauth_app_kinds.INSTALLATION_TARGET_KIND
    if installation_target:
        if not webhooks_block.get("app_webhook"):
            raise SubscriptionError("this MCP has no app webhook", status=400)
        standing = oauth_app_kinds.installation_standing(account_meta, vendor_target)
        if standing:
            raise SubscriptionError(
                f"installation {vendor_target!r} cannot be subscribed to: "
                f"{_installation_sentence(standing, account_meta)}", status=400,
            )
        if scope == "service" and not service_row_covers(mcp_name, agent or "", account_label, vendor_target):
            raise SubscriptionError(
                f"This account of the agent does not cover installation {vendor_target}.",
                status=400,
            )

    # 1. Validate selected_events are in catalog.
    catalog_keys = {entry["key"] for entry in catalog}
    invalid = [e for e in (selected_events or []) if e not in catalog_keys]
    if invalid:
        raise SubscriptionError(
            f"unknown event keys: {invalid}. The keys it knows: {sorted(catalog_keys)}",
            status=400,
        )
    if not selected_events:
        raise SubscriptionError(
            "selected_events must be a non-empty list", status=400,
        )

    # 1b. Per-event gating flags (general manifest concept):
    #   * admin_only — workspace-wide event streams (a personal subscription
    #     would tap the whole company). Requires an ADMIN creating a
    #     SERVICE-scope subscription (service rows resolve credentials from
    #     the platform `_service` store, which holds only admin-created
    #     accounts — see api/mcp/credentials.py / credential_resolver).
    #   * delivery: "bot" — the event only reaches bot-install credentials
    #     (xoxb class); the bot-install OAuth flow isn't supported yet, so
    #     until an account carries extra.token_kind == "bot" this refuses
    #     with a clear message.
    by_key = {e.get("key"): e for e in catalog if isinstance(e, dict)}
    gated = [by_key.get(evk) or {} for evk in selected_events]
    for evk, entry in zip(selected_events, gated, strict=False):
        if entry.get("admin_only") and not (caller_is_admin and scope == "service"):
            raise SubscriptionPermissionError(
                f"event {evk!r} is for admins: an admin must create it as an "
                "agent subscription on a platform service account",
            )
    if any(e.get("delivery", "user") == "bot" for e in gated):
        bot_extra = _resolve_account_extra(
            provider_id=provider_id, scope=scope,
            owner=user_sub, agent=agent, mcp_name=mcp_name,
            account_label=account_label,
        )
        if bot_extra.get("token_kind") != "bot":
            bot_keys = [k for k, e in zip(selected_events, gated, strict=False)
                        if e.get("delivery", "user") == "bot"]
            raise SubscriptionError(
                f"events {bot_keys} go to the company's bot, so they need the "
                "bot's install credential. This account cannot install the bot "
                "yet",
                status=400,
            )

    # 2. Cross-check required_scopes against the bound account. Skipped
    # for PATs (granted_scopes returns None — we trust the user's PAT
    # scope selection; the vendor surfaces the real permission problem
    # via 403 on the subscribe call if scopes are insufficient) and for an
    # installation target (the app's permissions, not the token's scopes).
    kind_entry = {} if installation_target else resolve_target_kind(webhooks_block, target_kind)
    required_scopes = _gather_required_scopes(selected_events, catalog)
    required_scopes |= {
        s for s in kind_entry.get("required_scopes") or [] if isinstance(s, str) and s
    }
    granted_scopes = None if installation_target else _read_granted_scopes(
        scope=scope, owner=user_sub, agent=agent,
        provider_id=provider_id, mcp_name=mcp_name, account_label=account_label,
    )
    if granted_scopes is not None:
        missing = sorted(set(required_scopes) - granted_scopes)
        if missing:
            raise SubscriptionScopeError(
                f"OAuth account is missing required scopes: {missing}",
                required_scopes=missing,
                detail={"granted": sorted(granted_scopes),
                        "needed": sorted(required_scopes)},
            )

    # Normalize common vendor_target sloppiness. GitHub repo URLs often get
    # pasted with `.git` suffix (clone URL form); GitHub's API needs the
    # plain `owner/repo` shape. Strip transparently per-provider.
    if provider_id == "github" and vendor_target.endswith(".git"):
        vendor_target = vendor_target[:-4]

    # Resolve ``${account.extra.*}`` tokens in vendor_target BEFORE row insert.
    # MS Graph's resource path needs the bound user's GUID (object_id claim);
    # the manifest's static_list options carry that as a template token. We
    # store the resolved string so downstream code (delete, renew, dispatcher
    # debugging) doesn't have to re-resolve at every step.
    if "${" in vendor_target:
        account_extra = _resolve_account_extra(
            provider_id=provider_id, scope=scope,
            owner=user_sub, agent=agent, mcp_name=mcp_name,
            account_label=account_label,
        )
        # Use a tiny inline substitution rather than _build_substitutions
        # (no row exists yet at this point). Only the account.extra.*
        # namespace is in scope for vendor_target tokens.
        def _vt_repl(m: re.Match) -> str:
            key = m.group(1)
            if key.startswith("account.extra."):
                sub_key = key[len("account.extra."):]
                val = account_extra.get(sub_key, "")
                return str(val) if not isinstance(val, (dict, list)) else json.dumps(val)
            # Unknown tokens render empty — vendor's API call will surface
            # the resulting invalid path as a proper error.
            return ""
        vendor_target = _TOKEN_RE.sub(_vt_repl, vendor_target)

    # With target kinds the API is the check that must refuse a repository
    # string sent as an organization (the modal's regex is advisory). A
    # manifest without kinds keeps the client-side check alone: MS Graph's
    # `${account.extra.*}` targets never matched a pattern here.
    if kind_entry and (webhooks_block.get("vendor_target_spec") or {}).get("target_kinds"):
        pattern = kind_entry.get("validation_regex") or ""
        if pattern and not re.search(pattern, vendor_target):
            raise SubscriptionError(
                f"{kind_entry.get('label') or 'target'}: {vendor_target!r} does not "
                f"look like {kind_entry.get('placeholder') or 'the expected form'}",
                status=400,
            )

    # Effective registration mode: hosted installs with a relay-capable
    # manifest + a relay-exchanged account deliver events VIA the relay
    # (zero vendor-console steps).
    effective_mode = _effective_registration_mode(
        webhooks_block=webhooks_block, scope=scope,
        owner=user_sub, agent=agent, mcp_name=mcp_name,
        account_label=account_label, target_kind=target_kind,
    )
    if effective_mode == "relay" and not config.DASHBOARD_PUBLIC_URL:
        raise SubscriptionError(
            "DASHBOARD_PUBLIC_URL must be set for events through the hosted "
            "relay, which needs an address it can reach to forward them",
            status=400,
        )
    return vendor_target, target_kind, kind_entry, effective_mode


async def create_subscription(
    *,
    user_sub: str,
    scope: str,
    agent: str | None,
    mcp_name: str,
    account_label: str,
    vendor_target: str,
    selected_events: list[str],
    selected_subevents: dict[str, list[str]] | None = None,
    caller_is_admin: bool = False,
    target_kind: str = "",
) -> dict:
    """End-to-end subscription create.

    Flow:
      1. Load manifest, validate ``selected_events`` are in event_catalog,
         resolve the target kind (``vendor_target_spec.target_kinds``; the
         flat spec when the manifest declares none).
      2. Cross-check ``required_scopes`` — the events' plus the kind's —
         against bound OAuth account's granted scopes → raise
         ``SubscriptionScopeError`` if missing.
      3. Insert DB row with status='creating' + freshly-minted signing secret.
      4. Resolve OAuth token; render registration.create template.
      5. POST to vendor with 30s timeout.
      6. On success: UPDATE row to status='active', vendor_subscription_id,
         expires_at (when manifest declares lifetime_seconds).
      7. On vendor failure: UPDATE row to status='failed', last_error;
         raise ``VendorAPIError``.

    Returns the row dict (signing_secret_enc stripped). Raises one of the
    ``SubscriptionError`` subclasses on failure.
    """
    manifest = mcp_registry.get_manifest(mcp_name)
    if manifest is None:
        raise SubscriptionError(f"unknown MCP: {mcp_name}", status=404)
    webhooks_block = (manifest.credentials.webhooks or {}) if manifest.credentials else {}
    if not webhooks_block.get("available", False):
        raise SubscriptionError(
            f"MCP {mcp_name!r} does not declare webhook receiver support", status=400,
        )

    provider_id = webhooks_block.get("provider_id", "")

    vendor_target, target_kind, kind_entry, effective_mode = await run_db(
        _prepare_create,
        webhooks_block=webhooks_block, user_sub=user_sub, scope=scope, agent=agent,
        mcp_name=mcp_name, account_label=account_label, vendor_target=vendor_target,
        selected_events=selected_events, caller_is_admin=caller_is_admin,
        target_kind=target_kind,
    )
    installation_target = target_kind == oauth_app_kinds.INSTALLATION_TARGET_KIND
    reg_block = webhooks_block.get("registration", {})

    # 3. Generate signing secret + insert row. Per-vendor-secret model
    # routes via manifest.signature.per_subscription_secret. Relay rows
    # store "" — forwards verify against the install-global forward secret.
    sig_block = webhooks_block.get("signature", {})
    per_sub_secret = sig_block.get("per_subscription_secret", False)
    uv_kind = (webhooks_block.get("url_verification") or {}).get("kind", "none")
    if per_sub_secret and not installation_target and uv_kind != "verification_token_capture":
        vendor_secret = secrets.token_urlsafe(32)
    else:
        # Platform-wide secret lives in infra_credentials; the row stores
        # "" and the dispatcher resolves at verify time. Token-capture vendors
        # (Notion) DICTATE the secret — the row starts empty and the
        # dispatcher's capture fills it on the vendor's setup POST. An
        # installation target is verified with the app's own secret.
        vendor_secret = ""

    # Optional manifest-declared lifetime.
    lifetime_seconds = (webhooks_block.get("registration") or {}).get("lifetime_seconds")
    expires_at = None
    if lifetime_seconds:
        expires_at = (
            datetime.now(timezone.utc) + timedelta(seconds=int(lifetime_seconds))
        ).isoformat().replace("+00:00", "Z")

    row_args: dict[str, Any] = {
        "scope": scope,
        "owner": user_sub if scope == "user" else "",
        "agent": agent if scope == "service" else None,
        "mcp_name": mcp_name,
        "provider_id": provider_id,
        "account_label": account_label,
        "vendor_target": vendor_target,
        "selected_events": selected_events,
        "selected_subevents": selected_subevents or {},
        "created_by": user_sub,
        "expires_at": expires_at,
        "target_kind": target_kind,
    }
    row = None
    if effective_mode == "relay":
        row = await _create_relay_row(provider_id=provider_id, row_args=row_args)
        if row is None:
            # The relay has no event support for this provider (yet) — fall
            # back to the manifest's own mode.
            effective_mode = reg_block.get("mode", "manual")
    signing_secret = vendor_secret
    if row is None:
        row = await run_db(
            webhook_subscription_store.create_subscription,
            **row_args, signing_secret=signing_secret, delivery_mode="vendor",
        )

    if effective_mode == "relay" or effective_mode == oauth_app_kinds.REGISTRATION_MODE_APP:
        # Relay delivery, or the app's own webhook: no vendor call, the row
        # is ready to receive at once. Shielded: a cancel in the queue would
        # leave it ``creating`` for good, delivering nothing, and a retry a 409.
        await asyncio.shield(run_db(
            webhook_subscription_store.update_subscription_status,
            row["id"], webhook_subscription_store.ACTIVE, clear_last_error=True,
        ))
    elif effective_mode == "auto":
        try:
            vendor_id = await _vendor_create(
                row=row,
                webhooks_block=webhooks_block,
                signing_secret=signing_secret,
                selected_events=selected_events,
                selected_subevents=selected_subevents or {},
                scope=scope,
                owner=user_sub,
                agent=agent,
                expires_at_iso8601=expires_at or "",
            )
        except VendorAPIError as e:
            await run_db(
                webhook_subscription_store.update_subscription_status,
                row["id"], webhook_subscription_store.FAILED,
                last_error=f"vendor {e.vendor_status}: {e.vendor_body[:200]}",
            )
            # GitHub answers 404, not 403, when the token lacks the org
            # permission or the account is not an owner: bare, the message
            # reads like a typo in the name. The kind's help text is the
            # manifest author's own explanation of what the target needs.
            hint = str(kind_entry.get("help_text") or "").strip()
            if e.vendor_status in (403, 404) and hint:
                raise VendorAPIError(
                    f"{e} ({hint})", vendor_status=e.vendor_status, vendor_body=e.vendor_body,
                ) from e
            raise
        except Exception as e:
            await run_db(
                webhook_subscription_store.update_subscription_status,
                row["id"], webhook_subscription_store.FAILED, last_error=f"{type(e).__name__}: {e}",
            )
            # 500, not 502 — edge proxies (Cloudflare) replace origin 502
            # bodies with their own HTML page, hiding the message.
            raise SubscriptionError(
                f"unexpected error during vendor create: {e}",
                status=500,
            ) from e

        # The vendor holds a hook now: without its id a delete would answer
        # "no vendor-side state" for a hook that still posts, so a cancel
        # cannot drop this write.
        await asyncio.shield(run_db(
            webhook_subscription_store.update_subscription_status,
            row["id"], webhook_subscription_store.ACTIVE,
            vendor_subscription_id=vendor_id,
            clear_last_error=True,
        ))
    else:
        # Manual mode — no vendor API call (Slack/Zoom have no public
        # auto-register endpoint for v1). Flip to 'active' immediately so
        # the dispatcher accepts inbound events as soon as the admin pastes
        # the webhook URL into the vendor's app dashboard. We trust the
        # admin to complete the out-of-band step; the row reflecting
        # 'active' represents "ready to receive" rather than "vendor
        # confirmed". The dashboard SubscriptionsPanel surfaces the URL
        # (and the per-subscription secret if applicable) for paste.
        await run_db(
            webhook_subscription_store.update_subscription_status,
            row["id"], webhook_subscription_store.ACTIVE, clear_last_error=True,
        )

    return await run_db(webhook_subscription_store.get_subscription, row["id"]) or row


def resolve_effective_registration_mode(
    *, mcp_name: str, scope: str, owner: str, agent: str | None = None,
    account_label: str, target_kind: str = "",
) -> str:
    """The registration mode subscribe will actually use ('relay' | 'auto' |
    'manual' | the app's) — consumed by the catalog endpoint so the UI
    shows the right copy before the user subscribes."""
    manifest = mcp_registry.get_manifest(mcp_name)
    if manifest is None:
        return "manual"
    webhooks_block = (manifest.credentials.webhooks or {}) if manifest.credentials else {}
    return _effective_registration_mode(
        webhooks_block=webhooks_block, scope=scope, owner=owner,
        agent=agent, mcp_name=mcp_name, account_label=account_label, target_kind=target_kind,
    )


def _effective_registration_mode(
    *, webhooks_block: dict, scope: str, owner: str, agent: str | None,
    mcp_name: str, account_label: str, target_kind: str = "",
) -> str:
    """'relay' when ALL of: the OtoDock relay is configured, the manifest
    declares ``workspace_id_path`` (the fan-in key), and the bound account was
    relay-exchanged (``extra.via_relay`` — only relay-exchanged accounts have
    a routing binding on the relay). Self-managed accounts keep the
    manifest's own mode. An installation target takes the app's own webhook
    (the relay's forward of it for a hosted account); the manifest's
    repository and organization kinds are never switched by it."""
    manifest_mode = (webhooks_block.get("registration") or {}).get("mode", "manual")
    if target_kind == oauth_app_kinds.INSTALLATION_TARGET_KIND:
        if not webhooks_block.get("app_webhook"):
            return manifest_mode
        hosted_mode: str = oauth_app_kinds.REGISTRATION_MODE_APP
        routing_path = "app_webhook"
    else:
        if not webhooks_block.get("workspace_id_path"):
            return manifest_mode
        hosted_mode = manifest_mode
        routing_path = "workspace_id_path"
    from services.billing import relay_client
    if not relay_client.is_available():
        return manifest_mode if routing_path == "workspace_id_path" else hosted_mode
    try:
        extra = _resolve_account_extra(
            provider_id=webhooks_block.get("provider_id", ""),
            scope=scope, owner=owner, agent=agent, mcp_name=mcp_name,
            account_label=account_label,
        )
    except (OSError, ValueError, psycopg.Error):
        return hosted_mode
    if not extra.get("via_relay"):
        return hosted_mode
    return "relay"


async def _create_relay_row(*, provider_id: str, row_args: dict[str, Any]) -> dict | None:
    """Insert a relay row as ``creating`` and register the relay endpoint
    with it, under the one registration lock: the kinds union sees the new
    row before it can receive, and a delete's switch-off running beside it
    sees the row. A refusal deletes the row again (None when the relay has
    no events for the provider: the caller falls back to the manifest's
    mode)."""
    from services.billing import relay_client
    async with relay_events.registration_lock():
        row = await asyncio.to_thread(functools.partial(
            webhook_subscription_store.create_subscription,
            **row_args, signing_secret="", delivery_mode="relay",
        ))
        try:
            await relay_events.sync_provider_locked(provider_id)
        except BaseException as e:
            await asyncio.to_thread(webhook_subscription_store.delete_subscription, row["id"])
            if isinstance(e, relay_client.RelayError) and e.code == "events_provider_unsupported":
                return None
            if isinstance(e, Exception):
                # The relay may have taken the register: narrow it back.
                relay_events.sync_provider_soon(provider_id)
            if isinstance(e, relay_client.RelayError):
                # 422, not 502 — edge proxies (Cloudflare) replace origin
                # 502 bodies with their own HTML page, hiding the message.
                raise SubscriptionError(relay_client.relay_error_message(e.code), status=422) from e
            if isinstance(e, Exception):
                raise SubscriptionError(f"relay events registration failed: {e}", status=502) from e
            raise
    return row


async def delete_subscription(*, subscription_id: str, token_owner_sub: str = "") -> tuple[bool, bool]:
    """Delete a subscription. Best-effort vendor DELETE first
    (``token_owner_sub``: as in ``cleanup_account_subscriptions``).

    Authorization happens at the API layer (_can_manage_subscription) —
    this function performs no actor checks.
    Returns ``(deleted, vendor_detached)``: whether the row went, and
    whether nothing is left registered at the vendor. A vendor failure is
    logged and does not block the DB delete (orphan-tolerant by design),
    but it is reported — a hook left behind keeps posting to a dead URL
    until a human removes it in the vendor's settings.
    Relay-delivered rows have no vendor-side registration; deleting one
    registers the provider's endpoint again in the background, narrowed to
    the kinds left, or switched off when nothing here uses the provider any
    more (``relay_events.provider_gone``).
    """
    row = await run_db(webhook_subscription_store.get_subscription, subscription_id)
    if not row:
        return False, True
    if row.get("delivery_mode") == "relay":
        deleted = await run_db(webhook_subscription_store.delete_subscription, subscription_id)
        if deleted:
            relay_events.sync_provider_soon(row.get("provider_id", ""))
        return deleted, True
    try:
        detached = await _vendor_delete(row, token_owner_sub=token_owner_sub) is not False
    except Exception as e:  # noqa: BLE001  # a vendor's delete raises whatever its client does, the row goes anyway
        detached = False
        logger.warning(
            "vendor delete failed for subscription %s (provider=%s): %s. "
            "Proceeding with DB delete (orphan-tolerant).",
            subscription_id, row.get("provider_id"), e,
        )
    return await run_db(webhook_subscription_store.delete_subscription, subscription_id), detached


async def renew_subscription(subscription_id: str) -> dict | None:
    """Force-renew a subscription via the vendor's renew API.

    Reads ``registration.renew`` block + ``lifetime_seconds`` from manifest.
    Updates ``expires_at`` on success; flips to ``renew_failed`` on vendor
    rejection.
    """
    row = await run_db(webhook_subscription_store.get_subscription, subscription_id)
    if not row:
        return None
    manifest = mcp_registry.get_manifest(row["mcp_name"])
    if manifest is None:
        return row
    webhooks_block = (manifest.credentials.webhooks or {}) if manifest.credentials else {}
    reg_block = webhooks_block.get("registration", {})
    renew_block = registration_call(webhooks_block, row.get("target_kind") or "", "renew")
    lifetime = reg_block.get("lifetime_seconds")
    if not renew_block or not lifetime:
        # Vendor doesn't support renewal — no-op.
        return row

    new_expires = (
        datetime.now(timezone.utc) + timedelta(seconds=int(lifetime))
    ).isoformat().replace("+00:00", "Z")

    try:
        token, account_extra = await run_db(
            _token_and_extra,
            provider_id=row["provider_id"],
            scope=row["scope"],
            owner=row["owner"] or "",
            agent=row.get("agent"),
            mcp_name=row["mcp_name"],
            account_label=row["account_label"],
        )
        await _call_vendor(
            call_block=renew_block,
            row=row,
            access_token=token,
            extra_subs={"expires_at_iso8601": new_expires},
            account_extra=account_extra,
        )
    except VendorAPIError as e:
        await run_db(
            webhook_subscription_store.update_subscription_status,
            subscription_id, webhook_subscription_store.RENEW_FAILED,
            last_error=f"vendor {e.vendor_status}: {e.vendor_body[:200]}",
        )
        raise
    except Exception as e:
        await run_db(
            webhook_subscription_store.update_subscription_status,
            subscription_id, webhook_subscription_store.RENEW_FAILED,
            last_error=f"{type(e).__name__}: {e}",
        )
        raise SubscriptionError(f"renew failed: {e}", status=502) from e

    await run_db(
        webhook_subscription_store.update_subscription_status,
        subscription_id, webhook_subscription_store.ACTIVE,
        expires_at=new_expires, clear_last_error=True,
    )
    return await run_db(webhook_subscription_store.get_subscription, subscription_id)


# ---------------------------------------------------------------------------
# Cleanup wrappers — called by user/agent/account-delete handlers
# ---------------------------------------------------------------------------

async def cleanup_user_subscriptions(user_sub: str) -> int:
    """Delete all user-scope subscriptions for a user. Returns count deleted."""
    rows = await run_db(webhook_subscription_store.cleanup_user_subscriptions, user_sub)
    return await _cleanup_rows(rows)


async def cleanup_agent_subscriptions(agent: str) -> int:
    rows = await run_db(webhook_subscription_store.cleanup_agent_subscriptions, agent)
    return await _cleanup_rows(rows)


async def cleanup_account_subscriptions(
    *, scope: str, owner: str, mcp_name: str, account_label: str,
    agent: str | None = None, token_owner_sub: str = "",
) -> int:
    """``token_owner_sub`` names the lender of a service binding that no
    longer stands (the offboarding subscriber): the vendor delete then reads
    the account's token through that person directly, where the binding
    lookup would answer nothing."""
    rows = await run_db(
        webhook_subscription_store.cleanup_account_subscriptions,
        scope=scope, owner=owner, mcp_name=mcp_name, account_label=account_label,
        agent=agent,
    )
    return await _cleanup_rows(rows, token_owner_sub=token_owner_sub)


async def cleanup_mcp_subscriptions(mcp_name: str) -> int:
    """Delete every subscription that names ``mcp_name`` (its uninstall):
    the vendor's registration first, while the manifest and the bound
    tokens still exist."""
    rows = await asyncio.to_thread(webhook_subscription_store.list_subscriptions, mcp_name=mcp_name)
    return await _cleanup_rows(rows)


async def _cleanup_rows(rows: list[dict], *, token_owner_sub: str = "") -> int:
    """Best-effort vendor DELETE + DB DELETE for each row, then one relay
    registration per provider whose relay rows went (narrowed, or switched
    off when the last went)."""
    count = 0
    relay_providers: set[str] = set()
    for row in rows:
        try:
            await _vendor_delete(row, token_owner_sub=token_owner_sub)
        except Exception as e:  # noqa: BLE001  # a vendor's delete raises whatever its client does, the row goes anyway
            logger.warning(
                "cleanup: vendor delete failed for subscription %s (provider=%s): %s",
                row["id"], row.get("provider_id"), e,
            )
        if await run_db(webhook_subscription_store.delete_subscription, row["id"]):
            count += 1
            if row.get("delivery_mode") == "relay":
                relay_providers.add(str(row.get("provider_id") or ""))
    for provider_id in sorted(relay_providers):
        relay_events.sync_provider_soon(provider_id)
    return count


# ---------------------------------------------------------------------------
# Internal: vendor calls + template substitution
# ---------------------------------------------------------------------------

async def _vendor_create(
    *,
    row: dict,
    webhooks_block: dict,
    signing_secret: str,
    selected_events: list[str],
    selected_subevents: dict[str, list[str]],
    scope: str,
    owner: str,
    agent: str | None,
    expires_at_iso8601: str = "",
) -> str:
    """Call vendor's create-webhook API. Returns captured vendor_subscription_id.

    Raises ``VendorAPIError`` when:
      * vendor returns an unexpected HTTP status (existing behavior in ``_call_vendor``)
      * manifest declares ``success_path`` and the path resolves to a falsy
        value in the response (GraphQL-style 200-on-user-error)
      * manifest declares ``response_id_path`` and the path resolves to
        empty (we'd silently store a row that can't be deleted later)
    """
    create_block = registration_call(webhooks_block, row.get("target_kind") or "", "create")
    if not create_block:
        raise SubscriptionError(
            "the tool's manifest.json sets registration.mode=auto but has no registration.create block",
            status=500,
        )
    token, account_extra = await run_db(
        _token_and_extra,
        provider_id=row["provider_id"],
        scope=scope,
        owner=owner,
        agent=agent,
        mcp_name=row["mcp_name"],
        account_label=row["account_label"],
    )
    # Per-event vendor-create overrides (catalog `vendor_create_fields`),
    # merged over the substituted body_template's top-level keys. Designed
    # for paired vendors where each subscription carries ONE event; with
    # multiple selected events, later catalog entries win on conflict.
    body_overrides: dict[str, Any] = {}
    for entry in webhooks_block.get("event_catalog") or []:
        if isinstance(entry, dict) and entry.get("key") in selected_events:
            vcf = entry.get("vendor_create_fields")
            if isinstance(vcf, dict):
                body_overrides.update(vcf)

    response_body = await _call_vendor(
        call_block=create_block,
        row=row,
        access_token=token,
        extra_subs={
            "selected_events": selected_events,
            "selected_subevents": selected_subevents,
            "subscription.signing_secret": signing_secret,
            # Manifests with registration.lifetime_seconds template the
            # vendor expiry (MS Graph expirationDateTime). Missing tokens
            # render as "" — which Graph rejects — so the create path must
            # provide this exactly like the renew path does.
            "expires_at_iso8601": expires_at_iso8601,
        },
        account_extra=account_extra,
        body_overrides=body_overrides,
    )
    # GraphQL-style 200-on-error guard. When manifest declares ``success_path``,
    # the vendor returns HTTP 200 even on user errors (Linear's webhookCreate
    # mutation puts the error in errors[] but the HTTP status is still 200).
    # The success_path is a dot-path into the response that MUST resolve to
    # a truthy value; otherwise we treat the response as a failure.
    success_path = create_block.get("success_path", "")
    if success_path:
        success_value = _walk_dot_path(response_body, success_path)
        if not success_value:
            raise VendorAPIError(
                f"vendor reported failure: success_path={success_path!r} resolved to {success_value!r}",
                vendor_status=200,
                vendor_body=json.dumps(response_body)[:500] if response_body else "",
            )
    response_id_path = create_block.get("response_id_path", "")
    if not response_id_path:
        return ""
    # Walk the path into the vendor's response. Empty result when the path
    # is declared = error (we'd otherwise silently store a row that has no
    # vendor_subscription_id to delete later).
    captured = _walk_dot_path(response_body, response_id_path)
    if not captured:
        raise VendorAPIError(
            f"vendor response missing required id at path {response_id_path!r}",
            vendor_status=200,
            vendor_body=json.dumps(response_body)[:500] if response_body else "",
        )
    return str(captured)


async def _vendor_delete(row: dict, *, token_owner_sub: str = "") -> bool:
    """Call vendor's delete-webhook API. Caller wraps in best-effort try/except.

    Returns whether nothing is left registered at the vendor: True after a
    successful call or when there was nothing to delete, False when the
    manifest is gone (the MCP was uninstalled) and the vendor still holds a
    registration nobody can address any more.
    """
    if row.get("delivery_mode") == "relay":
        # Relay-delivered rows registered nothing at the vendor — covers the
        # cleanup_* sweeps too.
        return True
    manifest = mcp_registry.get_manifest(row["mcp_name"])
    if manifest is None:
        return not row.get("vendor_subscription_id")
    webhooks_block = (manifest.credentials.webhooks or {}) if manifest.credentials else {}
    delete_block = registration_call(webhooks_block, row.get("target_kind") or "", "delete")
    if not delete_block:
        # Manifest declares no delete endpoint (vendor doesn't support it
        # OR uses manual mode). Nothing to do.
        return True
    if not row.get("vendor_subscription_id"):
        # Row was never confirmed by the vendor (status='creating' that
        # never flipped). No vendor-side state to delete.
        return True
    token, account_extra = await run_db(
        _token_and_extra,
        provider_id=row["provider_id"],
        scope=row["scope"],
        owner=row["owner"] or "",
        agent=row.get("agent"),
        mcp_name=row["mcp_name"],
        account_label=row["account_label"],
        token_owner_sub=token_owner_sub,
    )
    await _call_vendor(
        call_block=delete_block,
        row=row,
        access_token=token,
        extra_subs={},
        account_extra=account_extra,
    )
    return True


async def _call_vendor(
    *,
    call_block: dict,
    row: dict,
    access_token: str,
    extra_subs: dict[str, Any],
    account_extra: dict[str, Any] | None = None,
    body_overrides: dict[str, Any] | None = None,
) -> dict:
    """Render a registration.{create|delete|renew} block and execute it.

    Returns the parsed JSON response body (or empty dict on no-body responses).
    Raises ``VendorAPIError`` on unexpected status.

    ``account_extra`` is the bound OAuth account's token-file ``extra`` dict;
    flattened under ``account.extra.<key>`` for template substitution.
    ``body_overrides`` are merged over the substituted body's TOP-LEVEL keys
    (per-event catalog ``vendor_create_fields`` — e.g. MS Graph driveItem
    subscriptions accept only changeType="updated").
    """
    subs = _build_substitutions(
        row=row,
        access_token=access_token,
        extra=extra_subs,
        account_extra=account_extra,
    )
    method = call_block["method"].upper()
    try:
        url = vendor_http.url_from_template(call_block["url_template"], subs)
        await vendor_http.check_url(url)
    except vendor_http.VendorURLRefused as e:
        raise VendorAPIError(f"vendor call refused: {e}", vendor_status=0, vendor_body="") from e
    headers = {k: _substitute_string(v, subs) for k, v in (call_block.get("headers") or {}).items()}
    body_template = call_block.get("body_template")
    body_data = _substitute_value(body_template, subs) if body_template is not None else None
    if body_overrides and isinstance(body_data, dict):
        body_data = {**body_data, **body_overrides}
    expected = set(call_block.get("expected_status", [200]))

    async with vendor_http.client(url, timeout=30) as client:
        try:
            req = client.build_request(
                method, url,
                headers=headers,
                json=body_data if body_data is not None else None,
            )
            resp = await client.send(req)
        except httpx.HTTPError as e:
            raise VendorAPIError(
                f"network error calling vendor: {e}",
                vendor_status=0, vendor_body=str(e),
            ) from e
    if resp.status_code not in expected:
        raise VendorAPIError(
            f"the vendor answered {resp.status_code}, not one of {sorted(expected)}",
            vendor_status=resp.status_code,
            vendor_body=resp.text,
        )
    try:
        return resp.json() if resp.content else {}
    except json.JSONDecodeError:
        return {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _username_for(owner_sub: str) -> str:
    """Resolve a user_sub → filesystem username (used in token dir paths).

    Token files live at ``sessions/{provider}-tokens/{username}/{account}.json``
    where ``{username}`` is the filesystem-safe handle, NOT the user_sub
    (subs may be ``local:<uuid>`` or OIDC-issued strings unsafe for paths).
    Returns the resolved username or raises ``SubscriptionError`` — we can't
    proceed with a vendor API call if we can't find the OAuth token file.
    """
    if not owner_sub:
        raise SubscriptionError(
            "A personal subscription needs the person who owns it.", status=400,
        )
    username = task_store.get_username_by_sub(owner_sub)
    if not username:
        raise SubscriptionError(
            f"OtoDock could not find the username of {owner_sub!r}, who owns this subscription.", status=500,
        )
    return username


def service_account(mcp_name: str, agent: str, account_label: str) -> credential_resolver.AccountRef | None:
    """The account of the agent's own set a service subscription names by its
    label: that row while its lender still manages the agent, else None,
    never the set's default (``credential_resolver.pick_account`` with the
    label as the choice). Synchronous store reads."""
    if not account_label or not agent:
        return None
    return credential_resolver.pick_account(mcp_name, agent, account_choices={mcp_name: account_label})


def trigger_reaches(sub: dict, trigger: dict) -> tuple[github_reach.Reach | None, github_reach.Reach | None]:
    """The GitHub reaches an event must fall within to fire a trigger of
    this subscription, on the trigger's agent (``credential_resolver.
    binding_reach``, ``None`` where no list narrows). First the list of the
    account the event arrived through on that agent: the subscription's own
    account, a person's own entry for it (the set's default when the set
    does not hold it), or the agent's own row of that label for a service
    subscription. What the agent hears through an account is what it may
    reach through it. Then the list of the account the fired work would run
    as there: the identity its run resolves in
    (``account_context.credential_identity``, the agent's own on an agent
    whose people use its accounts), on that identity's default account,
    since a fired run is handed none. Each list that exists holds the event.
    Synchronous store reads."""
    from services.mcp import account_context
    mcp_name = str(sub.get("mcp_name") or "")
    choice = {mcp_name: str(sub.get("account_label") or "")}
    if str(sub.get("scope") or "user") == "service":
        agent, owner = str(sub.get("agent") or ""), None
        arrived = credential_resolver.binding_reach(
            mcp_name, agent, user_sub=None, task_scope=SCOPE_AGENT, account_choices=choice)
    else:
        agent, owner = str(trigger.get("agent") or ""), str(sub.get("owner") or "")
        arrived = credential_resolver.binding_reach(
            mcp_name, agent, user_sub=owner, task_scope=SCOPE_USER, account_choices=choice)
    runs_as = account_context.credential_identity(agent, owner, mount_scope=SCOPE_USER if owner else SCOPE_AGENT)
    return arrived, credential_resolver.binding_reach(
        mcp_name, agent, user_sub=runs_as.sub, task_scope=runs_as.scope)


def event_in_reach(reach: github_reach.Reach | None, event: Any) -> bool:
    """Whether an event may fire a trigger under that reach: without a list
    every event, with one only an event of a listed repository, never one
    that names none. Every action of a trigger is held alike (a task, an
    app's wake, a notification). Read only changes nothing: an event is a
    read."""
    if reach is None or not reach.repositories:
        return True
    name = github_reach.normalize(str((getattr(event, "target", None) or {}).get("id") or ""))
    return bool(name) and name in reach.repositories


def service_row_covers(mcp_name: str, agent: str, account_label: str, installation_id: str) -> bool:
    """Whether the agent's account of that label stands and covers the
    installation: the installation it acts as, or on an account acting as
    itself (hosted sign-in), any installation its owner owns. Synchronous."""
    from storage.identity import credential_store
    ref = service_account(mcp_name, agent, account_label)
    if ref is None:
        return False
    meta = {} if ref.installation_id else credential_store.get_account_meta(
        ref.owner_sub, mcp_name, account_label)
    return oauth_app_kinds.binding_covers(ref.installation_id, meta, installation_id)


def not_in_the_set(mcp_name: str, account_label: str) -> str:
    """The refusal of a service subscription on an account the agent does not hold."""
    tool = getattr(mcp_registry.get_manifest(mcp_name), "label", "") or mcp_name
    return f"{account_label or 'That account'} is not one of this agent's accounts for {tool}."


def _owner_username_for(
    *, scope: str, owner: str, agent: str | None, mcp_name: str, account_label: str,
    token_owner_sub: str = "",
) -> str:
    """Filesystem username whose token dir holds the subscription's account.

    User scope → the subscription owner. Service scope → the lender of the
    agent's account the subscription names (``service_account``), or the
    named lender's when the caller knows the row no longer stands. Raises
    when that account is not one of the agent's.
    """
    if scope == "service" and token_owner_sub:
        return _username_for(token_owner_sub)
    if scope == "service":
        ref = service_account(mcp_name, agent or "", account_label)
        if ref is None:
            raise SubscriptionError(not_in_the_set(mcp_name, account_label), status=400)
        return _username_for(ref.owner_sub)
    return _username_for(owner)


def _resolve_token_or_raise(
    *, provider_id: str, scope: str, owner: str, agent: str | None,
    mcp_name: str, account_label: str, token_owner_sub: str = "",
) -> str:
    """Resolve the bound OAuth account's access_token. Raises on miss."""
    username = _owner_username_for(
        scope=scope, owner=owner, agent=agent, mcp_name=mcp_name, account_label=account_label,
        token_owner_sub=token_owner_sub,
    )
    token_dir = get_token_dir(username=username, provider_id=provider_id)
    path = account_token_path(token_dir, account_label)
    if not path.exists():
        raise SubscriptionError(
            f"no OAuth token file for {provider_id}/{account_label}, owned "
            f"by {username!r}",
            status=400,
        )
    payload = _read_oauth_token(path)
    if not payload:
        raise SubscriptionError(
            f"OAuth token file is empty or unreadable for {provider_id}/{account_label}",
            status=400,
        )
    token = payload.get("access_token", "")
    if not token:
        raise SubscriptionError(
            f"The sign-in saved for {provider_id}/{account_label} holds no token. Connect the account again.",
            status=400,
        )
    # A token the MCP server's own authorization server issued is meant for
    # that server alone (RFC 8707): events need an account connected through
    # the relay or the vendor's app.
    extra = payload.get("extra") or {}
    if isinstance(extra, dict) and extra.get("flow") == MCP_AUTHORIZATION_FLOW:
        raise SubscriptionError(
            f"The {provider_id} account {account_label!r} signed in through the MCP "
            "server's own authorization server, so its token serves that server only. "
            "Events need an account connected through OtoDock or the vendor's app.",
            status=400,
        )
    return token


def _resolve_account_extra(
    *, provider_id: str, scope: str, owner: str, agent: str | None,
    mcp_name: str, account_label: str, token_owner_sub: str = "",
) -> dict:
    """Read the bound account's token-file ``extra`` block.

    Used to expose vendor-specific fields (Microsoft's ``object_id`` /
    ``tenant_id``, Slack's ``team_id`` / ``team_name``, Zoom's
    ``account_id``) to registration templates via the
    ``${account.extra.<key>}`` substitution namespace.

    Returns empty dict on miss — callers tolerate empty values rather
    than failing (the template will substitute "" and surface a vendor
    error on the API call if a critical field is empty).
    """
    try:
        username = _owner_username_for(
            scope=scope, owner=owner, agent=agent, mcp_name=mcp_name, account_label=account_label,
            token_owner_sub=token_owner_sub,
        )
        token_dir = get_token_dir(username=username, provider_id=provider_id)
        path = account_token_path(token_dir, account_label)
        if not path.exists():
            return {}
        payload = _read_oauth_token(path)
        if not payload:
            return {}
        extra = payload.get("extra")
        return extra if isinstance(extra, dict) else {}
    except (SubscriptionError, OSError, ValueError, psycopg.Error) as e:
        logger.warning(
            "could not read account.extra for %s/%s: %s",
            provider_id, account_label, e,
        )
        return {}


def _token_and_extra(**account: Any) -> tuple[str, dict]:
    """What one vendor call sends, one ``run_db`` job right before it: a
    token kept across another await may have been refreshed since."""
    return _resolve_token_or_raise(**account), _resolve_account_extra(**account)


def _read_granted_scopes(
    *,
    scope: str,
    owner: str,
    agent: str | None,
    provider_id: str,
    mcp_name: str,
    account_label: str,
) -> set[str] | None:
    """Read the bound account's granted scopes from the token file.

    Returns ``None`` when the scope set is unknowable (PAT flow — GitHub
    doesn't return the scopes a PAT was minted with at save time). The
    caller treats ``None`` as "trust the user's scope selection" and
    skips the missing-scope check; the vendor's own 401/403 on the
    subscribe call surfaces the real permission problem.

    Returns a (possibly empty) set when the scope set IS knowable but
    just happens to be empty (user genuinely connected with no scopes).
    """
    try:
        username = _owner_username_for(
            scope=scope, owner=owner, agent=agent, mcp_name=mcp_name, account_label=account_label,
        )
        token_dir = get_token_dir(username=username, provider_id=provider_id)
        path = account_token_path(token_dir, account_label)
        if not path.exists():
            return set()
        payload = _read_oauth_token(path)
        if not payload:
            return set()
        # PAT flow: scopes can't be enumerated from a saved PAT (GitHub
        # returns them only in the X-OAuth-Scopes header on a live
        # authenticated request — the OAuth engine doesn't fetch + persist
        # them today). Return None to signal "unknowable; skip the check".
        flow = (payload.get("extra") or {}).get("flow", "")
        if flow == "personal_access_token":
            return None
        scopes = payload.get("scopes", [])
        return {s for s in scopes if isinstance(s, str)}
    except (SubscriptionError, OSError, ValueError, psycopg.Error) as e:
        logger.warning("could not read granted scopes for %s/%s: %s",
                       provider_id, account_label, e)
        return set()


def _account_meta(*, scope: str, owner: str, agent: str | None, mcp_name: str, account_label: str) -> dict:
    """The bound account's vendor meta (``{}`` when none or unresolvable)."""
    from storage.identity import credential_store
    try:
        owner_sub = owner
        if scope == "service":
            ref = service_account(mcp_name, agent or "", account_label)
            if ref is None:
                return {}
            owner_sub = ref.owner_sub
        return credential_store.get_account_meta(owner_sub, mcp_name, account_label)
    except psycopg.Error:
        return {}


def _installation_sentence(standing: str, account_meta: dict) -> str:
    """Why an installation cannot be subscribed to, with the ones that can
    (a target that is no installation id at all, as an older client's
    ``owner/repo``, reads as a gone one)."""
    from services.oauth import github_apps
    owned = [
        f"{i.get('id')} ({i.get('account', '')}, {github_apps.reach_label(i)})"
        for i in oauth_app_kinds.installations_of(account_meta)
        if i.get("admin") and not i.get("suspended_at")
    ]
    choice = (
        f"pick one of the account's installations: {', '.join(owned)}" if owned
        else "install the app on GitHub first (the account owns no installation)"
    )
    return f"{credential_resolver.bind_wording(standing)}; {choice}"


def resolve_target_kind(webhooks_block: dict, key: str) -> dict:
    """The target-kind entry a subscription uses.

    A manifest without ``vendor_target_spec.target_kinds`` has one kind: the
    flat spec itself (and only the empty key names it). With kinds, the
    empty key is the first entry — every row created before kinds existed
    stores ``''`` and was registered the way the first kind registers. An
    installation target (a GitHub-App account's) is no vendor registration:
    its entry is empty.
    """
    if key == oauth_app_kinds.INSTALLATION_TARGET_KIND:
        return {}
    spec = webhooks_block.get("vendor_target_spec") or {}
    kinds = [k for k in spec.get("target_kinds") or [] if isinstance(k, dict)]
    if not kinds:
        if key:
            raise SubscriptionError(f"unknown target kind: {key!r}", status=400)
        return spec
    if not key:
        return kinds[0]
    for entry in kinds:
        if entry.get("key") == key:
            return entry
    raise SubscriptionError(f"unknown target kind: {key!r}", status=400)


def registration_call(webhooks_block: dict, target_kind: str, call: str) -> dict:
    """The ``registration.<call>`` block a target kind runs: the top-level
    block with the kind's own keys laid over it. A kind restates only what
    differs (GitHub's organization kind: the URL) and inherits the rest."""
    if target_kind == oauth_app_kinds.INSTALLATION_TARGET_KIND:
        return {}
    base = (webhooks_block.get("registration") or {}).get(call) or {}
    if not (webhooks_block.get("vendor_target_spec") or {}).get("target_kinds"):
        return base
    override = (resolve_target_kind(webhooks_block, target_kind).get("registration") or {}).get(call)
    if not isinstance(override, dict) or not override:
        return base
    return {**base, **override}


def _gather_required_scopes(
    selected_events: list[str], event_catalog: list[dict],
) -> set[str]:
    """Union of required_scopes across all selected event_catalog entries."""
    out: set[str] = set()
    by_key = {entry["key"]: entry for entry in event_catalog}
    for evk in selected_events:
        entry = by_key.get(evk)
        if not entry:
            continue
        for s in entry.get("required_scopes", []) or []:
            if isinstance(s, str) and s:
                out.add(s)
    return out



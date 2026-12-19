"""Webhook subscriptions REST API.

CRUD over ``webhook_subscriptions`` rows + vendor-target catalog lookup.
The receive surface lives in ``api/events/webhooks.py``; this module is the
*management* surface used by the dashboard's Subscribe-to-events modal,
admin pages, and the future MCP read-only list_subscriptions tool.

Permission model:
  * User-scope subscriptions: caller must == ``owner`` (subscription
    creator); admin can manage anyone's.
  * Service-scope subscriptions: caller must have manager role on the
    bound agent; admin can manage all. They are the agent's own work, so
    seeing one takes the editor tier on the agent
    (``UserContext.sees_agent_automations``).
  * ``X-On-Behalf-Of`` is rejected with 400 — subscriptions are user- or
    manager-driven, never agent-driven (no agent SHOULD be creating
    vendor-side state behind a human's back in v1).
"""

from __future__ import annotations

import contextlib
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, Query
from psycopg import errors as pg_errors
from pydantic import BaseModel, Field

import config
from auth.providers import UserContext, get_current_user, require_auth, require_user
from services.mcp import mcp_registry
from services.webhooks import subscription_manager
from storage import database as task_store
from storage.automation import trigger_store, webhook_subscription_store
from storage.identity import oauth_app_kinds
from storage.pg import run_db

logger = logging.getLogger("otodock.api.subscriptions")
# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])


# =====================================================================
# Pydantic models
# =====================================================================


class CreateSubscriptionRequest(BaseModel):
    scope: str  # 'user' | 'service'
    mcp_name: str
    account_label: str = Field(min_length=1)
    vendor_target: str
    selected_events: list[str]
    selected_subevents: dict[str, list[str]] | None = None
    agent: str | None = None  # required when scope='service'
    # A `vendor_target_spec.target_kinds` key; '' = the manifest's default kind.
    vendor_target_kind: str = ""


# =====================================================================
# Permission helpers
# =====================================================================


def _reject_on_behalf(on_behalf: str | None) -> None:
    if on_behalf:
        raise HTTPException(
            400,
            "Subscriptions cannot use X-On-Behalf-Of — they are user- or "
            "manager-driven (no agent should be creating vendor-side state).",
        )


def _can_manage_subscription(row: dict, user: UserContext) -> bool:
    if user.is_admin:
        return True
    if user.is_service:
        # The trusted master key (service-to-service) is admin-equivalent here.
        # A session token is NOT — it must resolve a real scope/owner below.
        return True
    scope = row.get("scope")
    if scope == "user":
        return row.get("owner") == user.sub
    if scope == "service":
        return user.can_manage_agent(row.get("agent", ""))
    return False


def _can_view_subscription(row: dict, user: UserContext) -> bool:
    if user.is_admin or user.is_service:
        return True
    scope = row.get("scope")
    if scope == "user":
        return row.get("owner") == user.sub
    if scope == "service":
        agent = row.get("agent", "")
        return bool(agent) and user.can_access_agent(agent) and user.sees_agent_automations(agent)
    return False


def _ensure_set_label(*, mcp_name: str, agent: str, account_label: str) -> None:
    """A service-scope request may only name one of the agent's own accounts
    whose lender still manages it (the create path's rule)."""
    if subscription_manager.service_account(mcp_name, agent, account_label) is None:
        raise HTTPException(400, subscription_manager.not_in_the_set(mcp_name, account_label))


def _enforce_create_permission(
    *, scope: str, agent: str | None, user: UserContext,
) -> str:
    """Return the resolved ``owner`` user_sub for the new row."""
    if scope == "user":
        if not user.sub:
            raise HTTPException(403, "User-scope subscriptions require a logged-in user")
        return user.sub
    if scope == "service":
        if not agent:
            raise HTTPException(
                400, "Service-scope subscriptions require an `agent` field"
            )
        if not user.can_manage_agent(agent):
            raise HTTPException(
                403,
                "Service-scope subscriptions require manager+ role on the agent",
            )
        # Visibility-mode gate (mirrors api/events/triggers.py + api/tasks/task_access.py): a
        # service-scope subscription runs in the agent's AGENT scope, so the
        # agent's mode must offer it. Personal-only agents (user-scope only)
        # cannot have agent-scope subscriptions; Shared-only / agent-default
        # agents can. Closes the orphan-subscription gap.
        from core.session.visibility import available_scopes_for
        from storage.agents import agent_store as _as
        _row = _as.get_agent(agent) or {}
        _avail = available_scopes_for(
            bool(_row.get("collaborative", True)), _row.get("default_scope") or "user",
        )
        if "agent" not in _avail:
            raise HTTPException(
                400,
                f"The agent {agent!r} does not take agent subscriptions. "
                f"Its scopes are {', '.join(_avail)}.",
            )
        return user.sub  # creator's sub stored in created_by; owner='' for service rows
    raise HTTPException(400, f"Invalid scope: {scope!r}")


# =====================================================================
# Routes
# =====================================================================


@router.post("/v1/subscriptions")
async def create_subscription(
    body: CreateSubscriptionRequest,
    user: UserContext | None = Depends(get_current_user),
    x_on_behalf_of: str | None = Header(default=None),
):
    """Create + auto-register a vendor webhook subscription."""
    u = require_auth(user)
    _reject_on_behalf(x_on_behalf_of)
    creator_sub = await run_db(
        _enforce_create_permission, scope=body.scope, agent=body.agent, user=u,
    )
    try:
        row = await subscription_manager.create_subscription(
            user_sub=creator_sub,
            scope=body.scope,
            agent=body.agent,
            mcp_name=body.mcp_name,
            account_label=body.account_label,
            vendor_target=body.vendor_target,
            selected_events=body.selected_events,
            selected_subevents=body.selected_subevents or {},
            # The trusted master key counts as admin; a session token (an
            # agent subprocess, incl. a phone caller's) never does.
            caller_is_admin=bool(u.is_admin or u.is_service),
            target_kind=body.vendor_target_kind or "",
        )
    except subscription_manager.SubscriptionScopeError as e:
        raise HTTPException(
            e.status,
            detail={
                "error": "missing_scopes",
                "message": str(e),
                "required": e.required_scopes,
                "action": "reconnect",
                **(e.detail or {}),
            },
        ) from e
    except subscription_manager.SubscriptionError as e:
        raise HTTPException(e.status, detail={"message": str(e), **(e.detail or {})}) from e
    except pg_errors.UniqueViolation as exc:
        # Service rows fill every column of the unique index, so re-submitting
        # a paired loop after a partial failure hits the index on the rows
        # that already exist. A clean 409 lets the client skip them.
        raise HTTPException(
            409,
            detail={
                "error": "exists",
                "message": "A subscription for this target already exists "
                           "for this account in this scope",
            },
        ) from exc
    return row


def _decorate_creators(rows: list[dict]) -> list[dict]:
    """Add ``created_by_name`` so a service row can say who subscribed the
    agent (a co-manager, not necessarily the bound account's owner)."""
    names: dict[str, str] = {}
    for r in rows:
        sub = r.get("created_by") or ""
        if sub and sub not in names:
            u = task_store.get_user(sub) or {}
            names[sub] = (
                u.get("display_name") or u.get("name") or u.get("username") or ""
            )
        r["created_by_name"] = names.get(sub, "")
    return rows


def _list_view(
    u: UserContext, *, scope: str | None, agent: str | None, mcp_name: str | None,
    provider_id: str | None, account_label: str | None,
) -> list[dict]:
    """The list route's reads, one ``run_db`` job."""
    # Keyed on is_service like /v1/tasks (H1/H2): a session JWT is
    # api-key-shaped but must get the user-view (own user-scope +
    # accessible-agent service-scope), never the full table.
    if u.is_admin or u.is_service:
        rows = webhook_subscription_store.list_subscriptions(
            scope=scope, agent=agent, mcp_name=mcp_name, provider_id=provider_id,
            account_label=account_label,
        )
    else:
        rows = webhook_subscription_store.list_subscriptions_for_user_view(
            user_sub=u.sub, agent=agent,
        )
        if scope:
            rows = [r for r in rows if r.get("scope") == scope]
        if mcp_name:
            rows = [r for r in rows if r.get("mcp_name") == mcp_name]
        if provider_id:
            rows = [r for r in rows if r.get("provider_id") == provider_id]
        if account_label is not None:
            rows = [r for r in rows if r.get("account_label") == account_label]
        # Seeing is not managing: an agent's own rows show from the editor
        # tier on it, where only a manager changes them.
        rows = [r for r in rows if _can_view_subscription(r, u)]
    return _decorate_mcp_state(_decorate_creators(rows))


@router.get("/v1/subscriptions")
async def list_subscriptions(
    scope: str | None = Query(default=None),
    agent: str | None = Query(default=None),
    mcp_name: str | None = Query(default=None),
    provider_id: str | None = Query(default=None),
    account_label: str | None = Query(default=None),
    user: UserContext | None = Depends(get_current_user),
):
    """List subscriptions visible to the caller.

    Filters: scope (user|service), agent, mcp_name, provider_id, account_label.
    Admin sees everything; non-admin sees own user-scope + the service-scope
    ones of the agents they hold the editor tier on.
    """
    u = require_auth(user)
    rows = await run_db(
        _list_view, u, scope=scope, agent=agent, mcp_name=mcp_name, provider_id=provider_id,
        account_label=account_label,
    )
    return {"subscriptions": rows}


def _decorate_mcp_state(rows: list[dict]) -> list[dict]:
    """Add ``mcp_state``: ``removed`` when no installed MCP has the row's
    name (a subscription left from before an uninstall deleted them),
    ``off`` when an admin switched the MCP off (its rows stay and receive
    nothing until it is on again), else ``on``."""
    if not rows:
        return rows
    from services.mcp import mcp_registry
    from storage.mcp import mcp_store
    states = mcp_store.get_all_mcp_states()
    for r in rows:
        name = str(r.get("mcp_name") or "")
        if mcp_registry.get_manifest(name) is None:
            r["mcp_state"] = "removed"
        elif states.get(name, True) is False:
            r["mcp_state"] = "off"
        else:
            r["mcp_state"] = "on"
    return rows


@router.get("/v1/subscriptions/{subscription_id}")
async def get_subscription(
    subscription_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)
    row = await run_db(webhook_subscription_store.get_subscription, subscription_id)
    if not row:
        raise HTTPException(404, "Subscription not found")
    if not _can_view_subscription(row, u):
        raise HTTPException(403, "Access denied")
    return row


def _check_deletable(subscription_id: str, u: UserContext, force: bool) -> None:
    """The delete route's reads and refusals, one ``run_db`` job."""
    row = webhook_subscription_store.get_subscription(subscription_id)
    if not row:
        raise HTTPException(404, "Subscription not found")
    if not _can_manage_subscription(row, u):
        raise HTTPException(403, "Access denied")
    if not force:
        linked = trigger_store.list_triggers(subscription_id=subscription_id)
        if linked:
            raise HTTPException(
                409,
                detail={
                    "error": "linked_triggers",
                    "message": (
                        f"Triggers still fire from this subscription, {len(linked)} in all. "
                        "Delete it anyway to leave them without a source."
                    ),
                    "triggers": [
                        {"id": t["id"], "name": t["name"], "scope": t["scope"]}
                        for t in linked
                    ],
                },
            )


@router.delete("/v1/subscriptions/{subscription_id}")
async def delete_subscription(
    subscription_id: str,
    force: bool = Query(default=False),
    user: UserContext | None = Depends(get_current_user),
    x_on_behalf_of: str | None = Header(default=None),
):
    """Delete a subscription. Triggers still linked to it make this a 409
    (the FK would detach them silently) unless ``force=true``; the cascades
    (account disconnect, agent delete, binding clear) keep the FK behaviour."""
    u = require_auth(user)
    _reject_on_behalf(x_on_behalf_of)
    await run_db(_check_deletable, subscription_id, u, force)
    deleted, vendor_detached = await subscription_manager.delete_subscription(
        subscription_id=subscription_id,
    )
    # vendor_detached=false: the row is gone but the vendor still holds the
    # registration — the panel tells the user to remove it by hand.
    return {"deleted": bool(deleted), "vendor_detached": bool(vendor_detached)}


@router.post("/v1/subscriptions/{subscription_id}/renew")
async def renew_subscription(
    subscription_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)
    row = await run_db(webhook_subscription_store.get_subscription, subscription_id)
    if not row:
        raise HTTPException(404, "Subscription not found")
    if not _can_manage_subscription(row, u):
        raise HTTPException(403, "Access denied")
    try:
        updated = await subscription_manager.renew_subscription(subscription_id)
    except subscription_manager.SubscriptionError as e:
        raise HTTPException(e.status, detail={"message": str(e), **(e.detail or {})}) from e
    return updated or {"error": "not_renewable"}


def _installation_target_spec(
    meta: dict, *, scope: str, agent: str | None, mcp_name: str, account_label: str,
) -> dict:
    from services.oauth import github_apps
    owned = [i for i in oauth_app_kinds.installations_of(meta) if i.get("admin") and not i.get("suspended_at")]
    help_text = "One subscription covers every repository the installation reaches, now and later."
    not_owned = "Install the app on GitHub first. You can subscribe only to an installation you own."
    if scope == "service":
        # The ones this account of the agent covers: the installation it acts
        # as, or on a hosted account (no installation identity) every owned one.
        owned = [i for i in owned
                 if subscription_manager.service_row_covers(mcp_name, agent or "", account_label, str(i.get("id")))]
        if not owned:
            help_text = (not_owned if oauth_app_kinds.is_hosted_app_meta(meta) else
                         "First add an installation as one of this agent's GitHub accounts in "
                         "Agent Settings, MCPs.")
    elif not owned:
        help_text = not_owned
    return {
        "kind": "static_list", "label": "Installation", "help_text": help_text,
        "static_options": [
            {"value": str(i.get("id")), "label": f"{i.get('account', '')} ({github_apps.reach_label(i)})"}
            for i in owned
        ],
    }


def _catalog_account_view(
    *, mcp_name: str, webhooks: dict, account_label: str | None, scope: str | None,
    agent: str | None, u: UserContext,
) -> tuple[str, dict, str, list[str] | None, str]:
    """The catalog's reads for the asked account, one ``run_db`` job: the
    effective mode, the target spec, the prefill, the granted scopes and the
    target kind (an ``HTTPException`` crosses it)."""
    effective_mode = (webhooks.get("registration", {}) or {}).get("mode", "manual")
    vendor_target_spec = webhooks.get("vendor_target_spec", {})
    vendor_target_prefill = ""
    granted_scopes: list[str] | None = None
    target_kind = ""
    if not account_label or scope not in ("user", "service"):
        return effective_mode, vendor_target_spec, vendor_target_prefill, granted_scopes, target_kind
    if scope == "service":
        _ensure_set_label(mcp_name=mcp_name, agent=agent or "", account_label=account_label)
    owner = (u.sub or "") if scope == "user" else ""
    # A GitHub-App account subscribes to one of its installations: the
    # app's own webhook delivers, so the target is a pick among the
    # owned ones (an agent's: the ones its binding covers).
    if webhooks.get("app_webhook"):
        meta = subscription_manager._account_meta(
            scope=scope, owner=owner, agent=agent, mcp_name=mcp_name, account_label=account_label,
        )
        if oauth_app_kinds.is_github_app_meta(meta):
            target_kind = oauth_app_kinds.INSTALLATION_TARGET_KIND
            vendor_target_spec = _installation_target_spec(
                meta, scope=scope, agent=agent, mcp_name=mcp_name, account_label=account_label)
    with contextlib.suppress(Exception):
        effective_mode = subscription_manager.resolve_effective_registration_mode(
            mcp_name=mcp_name, scope=scope, owner=owner, agent=agent,
            account_label=account_label, target_kind=target_kind,
        )
    # What the create-time check reads, so the modal's line and the
    # refusal agree; unknown for a token and for an installation. A
    # person's own (``owner`` is set on the user scope alone), or an
    # agent's, the bound owner's, for the agent's managers (only they
    # subscribe there).
    if not target_kind and (owner or u.can_manage_agent(agent or "")):
        granted = subscription_manager._read_granted_scopes(
            scope=scope, owner=owner, agent=agent, provider_id=webhooks.get("provider_id", ""),
            mcp_name=mcp_name, account_label=account_label,
        )
        granted_scopes = sorted(granted) if granted is not None else None
    extra_key = (webhooks.get("vendor_target_spec") or {}).get(
        "account_extra_key", "")
    if extra_key:
        try:
            extra = subscription_manager._resolve_account_extra(
                provider_id=webhooks.get("provider_id", ""), scope=scope,
                owner=owner, agent=agent, mcp_name=mcp_name,
                account_label=account_label,
            )
            vendor_target_prefill = str(extra.get(extra_key, "") or "")
        except (OSError, ValueError):
            vendor_target_prefill = ""
    return effective_mode, vendor_target_spec, vendor_target_prefill, granted_scopes, target_kind


@router.get("/v1/mcps/{mcp_name}/webhook-event-catalog")
async def get_event_catalog(
    mcp_name: str,
    account_label: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    agent: str | None = Query(default=None),
    user: UserContext | None = Depends(get_current_user),
):
    """Return the manifest's ``event_catalog`` for the Subscribe modal.

    ``admin_only`` entries are filtered server-side for non-admins (the
    modal needs no admin awareness); ``delivery`` rides through for a badge.
    With ``account_label`` + ``scope`` the response also carries the
    EFFECTIVE registration mode (relay / auto / manual — relay when hosted
    event delivery applies to that account) and a ``vendor_target_prefill``
    from the bound account's extra (``vendor_target_spec.account_extra_key``,
    slack: ``team_id``).
    """
    u = require_auth(user)
    manifest = mcp_registry.get_manifest(mcp_name)
    if not manifest:
        raise HTTPException(404, f"MCP not found: {mcp_name}")
    webhooks = (manifest.credentials.webhooks or {}) if manifest.credentials else {}
    if not webhooks.get("available", False):
        raise HTTPException(404, f"MCP {mcp_name!r} does not support webhooks")
    if scope == "service":
        # The account view below reads the lender's token file of one of the
        # agent's own accounts: only a manager of the agent, who alone
        # subscribes it, asks for one, and only for an account of its set.
        if not agent:
            raise HTTPException(400, "scope=service requires an `agent`")
        if not u.can_access_agent(agent):
            raise HTTPException(403, "Access denied")
        if account_label and not u.can_manage_agent(agent):
            raise HTTPException(403, "Only a manager of this agent can subscribe it to events.")
    catalog = webhooks.get("event_catalog", [])
    if not (u.is_admin or u.is_api_key):
        catalog = [e for e in catalog if not e.get("admin_only")]

    reg_block = webhooks.get("registration", {}) or {}
    effective_mode, vendor_target_spec, vendor_target_prefill, granted_scopes, target_kind = await run_db(
        _catalog_account_view,
        mcp_name=mcp_name, webhooks=webhooks, account_label=account_label, scope=scope, agent=agent, u=u,
    )

    return {
        "provider_id": webhooks.get("provider_id", ""),
        "event_catalog": catalog,
        "vendor_target_spec": vendor_target_spec,
        "webhook_base": (config.DASHBOARD_PUBLIC_URL or "").rstrip("/"),
        "registration": {
            "mode": effective_mode,
            "manual_instructions_url": reg_block.get(
                "manual_instructions_url", ""),
        },
        "per_subscription_secret": bool(
            (webhooks.get("signature") or {}).get(
                "per_subscription_secret", False)),
        "vendor_target_prefill": vendor_target_prefill,
        # What the asked account subscribes to: an installation for a
        # GitHub-App account, else the manifest's kinds (``""``).
        "target_kind": target_kind,
        # The account's recorded scopes (``None``: not known) and, for each
        # scope a service asks for, that service's label: the modal says
        # which one to tick when the events need more.
        "granted_scopes": granted_scopes,
        "scope_services": _scope_services(manifest),
    }


def _scope_services(manifest) -> dict[str, str]:
    services = ((manifest.credentials.oauth or {}) if manifest.credentials else {}).get("services") or []
    named: dict[str, str] = {}
    for service in services:
        for scope_name in service.get("scopes") or []:
            named.setdefault(str(scope_name), str(service.get("label") or service.get("key") or ""))
    return named


def _signing_secret_view(subscription_id: str, u: UserContext) -> dict:
    """The signing-secret route's reads and refusals, one ``run_db`` job."""
    row = webhook_subscription_store.get_subscription(subscription_id)
    if not row:
        raise HTTPException(404, "Subscription not found")
    if not _can_manage_subscription(row, u):
        raise HTTPException(403, "Access denied")
    manifest = mcp_registry.get_manifest(row["mcp_name"])
    webhooks = (
        (manifest.credentials.webhooks or {})
        if manifest and manifest.credentials else {}
    )
    if not (webhooks.get("signature") or {}).get("per_subscription_secret", False):
        raise HTTPException(404, "This vendor uses a platform-wide secret")
    secret = webhook_subscription_store.get_signing_secret(subscription_id)
    return {"signing_secret": secret or ""}


@router.get("/v1/subscriptions/{subscription_id}/signing-secret")
async def get_subscription_signing_secret(
    subscription_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Reveal the PER-SUBSCRIPTION signing secret (manual-mode vendors need
    it pasted into the vendor console next to the webhook URL). Manage-gated;
    404 for manifests using a platform-wide secret (nothing to reveal)."""
    u = require_auth(user)
    return await run_db(_signing_secret_view, subscription_id, u)

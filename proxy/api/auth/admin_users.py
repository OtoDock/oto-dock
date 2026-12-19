"""Admin user-management endpoints.

List/create/delete users, set their agents / role / local-only flag, and
admin password resets. Attaches to the shared core-auth router."""

import asyncio
import hashlib
import json
import logging
from typing import cast

from fastapi import Depends, HTTPException
from pydantic import BaseModel

import config
from api.auth._common import _build_user_response
from api.auth._router import router
from auth import roles as _roles, tokens
from auth.license import check_seat_limit, seat_limit_refusal
from auth.password import (
    HashBusy,
    check_password_strength_async,
    generate_temp_password,
    hash_password_async,
)
from auth.providers import UserContext, get_current_user, mask_email, require_admin
from services.agents import offboarding
from storage import database as task_store
from storage.agents import agent_store
from storage.identity import credential_store

logger = logging.getLogger("otodock")


async def _hash_or_503(plain: str) -> str:
    """The password hash, off the event loop (``auth.password``)."""
    try:
        return await hash_password_async(plain)
    except HashBusy as exc:
        raise HTTPException(status_code=503, detail="Busy. Try again in a few seconds.",
                            headers={"Retry-After": "5"}) from exc

# Invite links are signed tokens of their own kind (``auth/tokens.INVITE``),
# like the password-reset links. Single-use is enforced structurally: accept-invite only
# works while the account has no password, and accepting sets one.
_INVITE_TOKEN_TTL = 48 * 3600


def mint_invite_url(sub: str) -> str:
    """Mint a tokenized invite link for a passwordless local account.

    Relative when DASHBOARD_PUBLIC_URL is unset — the dashboard resolves it
    against its own origin for the copy-link flow."""
    token = tokens.mint(tokens.INVITE, {"sub": sub, "purpose": "invite"},
                        ttl_s=_INVITE_TOKEN_TTL)
    return f"{config.DASHBOARD_PUBLIC_URL}/accept-invite?token={token}"


class UpdateAgentsRequest(BaseModel):
    agents: list[str]
    agent_roles: dict[str, str] | None = None  # {agent: a member of _roles.AGENT_ROLES}


class UpdateRoleRequest(BaseModel):
    role: str


class CreateUserRequest(BaseModel):
    email: str
    display_name: str
    role: str
    password: str | None = None
    send_invite: bool = False


class ResetPasswordAdminRequest(BaseModel):
    # "Also sign them out of every browser and app": absent (no body, a
    # dashboard from before) is no.
    sign_out: bool = False


class SetLocalOnlyRequest(BaseModel):
    local_only: bool


@router.get("/v1/admin/users")
async def admin_list_users(user: UserContext | None = Depends(get_current_user)):
    """List all users with their agent assignments. Admin only."""
    require_admin(user)
    users = await asyncio.to_thread(task_store.list_users)
    # list_users is SELECT * — strip secret-bearing columns before the wire.
    # ``invite_pending`` = a local account still waiting on its invite link
    # (no password set yet), so the admin UI can badge it.
    for u in users:
        # Pop the hash UNCONDITIONALLY (before the short-circuit): a non-local
        # row skips the `and` operand, so folding the pop into the invite_pending
        # expression left password_hash on any future non-local row that
        # carried one. Compute the badge from the popped value.
        _ph = u.pop("password_hash", None)
        u["invite_pending"] = (
            (u.get("auth_provider") or "").startswith("local") and not _ph
        )
        for k in ("totp_secret_enc", "totp_recovery_enc", "totp_last_step",
                  "sign_in_floor_at", "sign_in_floor_keep"):
            u.pop(k, None)
        # A hosted install says who holds no seat on its plan.
        locked = u.pop("seat_locked_at", None)
        if config.OTODOCK_CLOUD:
            u["seat_locked"] = bool(locked)
    return {"users": users}


@router.put("/v1/admin/users/{sub}/agents")
async def admin_set_user_agents(
    sub: str,
    req: UpdateAgentsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Set agent assignments for a user. Admin only."""
    u = require_admin(user)

    def _load() -> tuple[dict | None, list[str], set[str]]:
        target = task_store.get_user(sub)
        if not target:
            return None, [], set()
        # Security: high-clearance agents only assignable to admins
        blocked = ([] if _roles.is_admin(target["role"])
                   else [a for a in req.agents if agent_store.is_admin_only(a)])
        return target, blocked, set(agent_store.get_agent_slugs())

    target, blocked, valid_agents = await asyncio.to_thread(_load)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if blocked:
        raise HTTPException(
            status_code=403,
            detail=f"Agents {blocked} require admin role",
        )

    # Validate agent names
    invalid = [a for a in req.agents if a not in valid_agents]
    if invalid:
        raise HTTPException(status_code=400, detail=f"Unknown agents: {invalid}")

    # Per-agent roles are independent of the platform role: a platform
    # member (who cannot create agents or reach admin surfaces) may still
    # be manager/editor of specific agents an admin assigns. The only
    # platform↔agent coupling is admin-only agents (checked above).
    roles = req.agent_roles or {}
    # Validate role values (editor added alongside manager/viewer).
    for a, r in roles.items():
        if r not in _roles.AGENT_ROLES:
            raise HTTPException(status_code=400, detail=f"The role {r} for {a} does not exist.")

    # A Shared-only agent takes the editor tier: no new or changed row below
    # it there (a row an older install holds passes while unchanged).
    from services.agents import shared_only_members
    requested = {a: roles.get(a, _roles.VIEWER) for a in req.agents}
    stored = await asyncio.to_thread(task_store.get_user_agent_roles, sub)
    refused = await asyncio.to_thread(shared_only_members.refused_assignments, requested, stored)
    if refused:
        raise HTTPException(status_code=400, detail=shared_only_members.refusal_message(refused))

    # Detect newly-added attachments BEFORE the DELETE+INSERT
    # pattern in set_user_agents wipes the existing rows. The diff lets us
    # fire on_user_added_to_agent only for genuine new attachments — not
    # for unchanged ones (which are technically re-inserted by the
    # implementation, but conceptually unchanged from the admin's view).
    existing_agents = set(await asyncio.to_thread(task_store.get_user_agents, sub))
    added_agents = set(req.agents) - existing_agents
    removed_agents = existing_agents - set(req.agents)

    change = await asyncio.to_thread(
        task_store.set_user_agents, sub, req.agents, u.sub, agent_roles=roles)
    logger.info("Admin %s set agents for %s: %s roles=%s", mask_email(u.email), sub, req.agents, roles)
    from services.notifications.notification_manager import invalidate_audience
    for added in added_agents:
        invalidate_audience(added)
    agent_losses = offboarding.losses(change.platform_role, change.before,
                                      change.platform_role, change.after)
    from services.agents import offboarding_bindings
    await offboarding_bindings.clear_at_demotion(sub, agent_losses)
    await offboarding.dispatch_losses(
        sub, agent_losses,
        u.sub, person=target, platform_before=change.platform_role,
        platform_after=change.platform_role,
    )

    # The member's template-seeded apps stop and hide with the membership;
    # a re-attach brings them back.
    for agent_slug in removed_agents:
        try:
            from services.community import template_app_seeder
            await template_app_seeder.on_user_removed(agent_slug, sub)
        except Exception:
            logger.exception("template apps of (%s, %s) not parked on removal", agent_slug, sub)

    if added_agents:
        from services.community import community_agent_installer
        for agent_slug in added_agents:
            try:
                await asyncio.to_thread(
                    community_agent_installer.on_user_added_to_agent,
                    agent_slug, sub, roles.get(agent_slug, "viewer"),
                )
            except Exception:
                logger.exception(
                    "on_user_added_to_agent failed for (%s, %s)", agent_slug, sub,
                )

    return {"status": "updated", "agents": req.agents, "agent_roles": roles}


class AddAgentRequest(BaseModel):
    role: str = "viewer"  # "manager" | "editor" | "viewer"


@router.post("/v1/admin/users/{sub}/agents/{agent}")
async def admin_add_user_agent(
    sub: str,
    agent: str,
    req: AddAgentRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Additively attach ONE agent to a user. Admin only.

    The PUT sibling above is full-set-replace — fine for the admin users
    page that edits the whole set, dangerous for one-click flows (a stale
    client set would clobber other assignments). This is the primitive
    behind the agents-map "add me" CTA: idempotent, touches nothing else,
    and fires the same on-add side effects (dirs/quota via add_user_agent,
    community seeding below).
    """
    u = require_admin(user)

    def _load() -> tuple[dict | None, bool, bool]:
        return (task_store.get_user(sub), agent_store.agent_exists(agent),
                agent_store.is_admin_only(agent))

    target, agent_exists, admin_only = await asyncio.to_thread(_load)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    if not agent_exists:
        raise HTTPException(status_code=404, detail="Agent not found")
    if req.role not in _roles.AGENT_ROLES:
        raise HTTPException(status_code=400, detail=f"The role {req.role} does not exist.")
    if not _roles.is_admin(target["role"]) and admin_only:
        raise HTTPException(
            status_code=403, detail=f"Agent '{agent}' requires admin role"
        )
    from services.agents import shared_only_members
    stored = await asyncio.to_thread(task_store.get_user_agent_roles, sub)
    if await asyncio.to_thread(shared_only_members.refused_assignments, {agent: req.role}, stored):
        raise HTTPException(status_code=400, detail=shared_only_members.refusal_message([agent]))

    inserted = await asyncio.to_thread(
        task_store.add_user_agent, sub, agent, req.role, u.sub
    )
    if inserted:
        logger.info(
            "Admin %s added agent %s (%s) to %s",
            mask_email(u.email), agent, req.role, sub
        )
        from services.notifications.notification_manager import invalidate_audience
        invalidate_audience(agent)
        from services.community import community_agent_installer
        try:
            await asyncio.to_thread(
                community_agent_installer.on_user_added_to_agent,
                agent, sub, req.role,
            )
        except Exception:
            logger.exception(
                "on_user_added_to_agent failed for (%s, %s)", agent, sub,
            )
    return {"status": "added" if inserted else "already_assigned", "agent": agent}


@router.put("/v1/admin/users/{sub}/role")
async def admin_update_role(
    sub: str,
    req: UpdateRoleRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Change a user's role. Admin only. Cannot change own role."""
    u = require_admin(user)
    if sub == u.sub:
        raise HTTPException(status_code=400, detail="Cannot change your own role")
    if req.role not in _roles.PLATFORM_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role: {req.role}")
    target = await asyncio.to_thread(task_store.get_user, sub)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    # Owner protection
    if target.get("is_owner"):
        raise HTTPException(status_code=403, detail="Cannot change the owner account's role")

    # Last admin protection
    if _roles.is_admin(target["role"]) and not _roles.is_admin(req.role):
        admin_count = await asyncio.to_thread(task_store.count_admins)
        if admin_count <= 1:
            raise HTTPException(status_code=400, detail="Cannot demote the last admin")

    rows_before = await asyncio.to_thread(task_store.get_user_agent_roles, sub)
    await asyncio.to_thread(task_store.update_user_role, sub, req.role)
    await apply_platform_role_change(sub, target, req.role, rows_before, u.sub)
    logger.info("Admin %s changed role for %s to %s", mask_email(u.email), sub, req.role)
    return {"status": "updated", "role": req.role}


# The admins' notice of two accounts with one email: a hash of what they were
# last told of, and the single sign-on accounts whose provider's email was
# kept back ({sub: that email}).
EMAIL_PAIRS_TOLD = "email_pairs_told"
EMAIL_KEPT_BACK = "email_kept_back"
EMAIL_PAIRS_TITLE = "Two accounts share an email"
_email_notice_lock = asyncio.Lock()


def _kept_back() -> dict[str, str]:
    try:
        kept = json.loads(task_store.get_platform_setting(EMAIL_KEPT_BACK) or "{}")
    except ValueError:
        return {}
    return kept if isinstance(kept, dict) else {}


def _email_notice() -> tuple[str, str]:
    """The notice's text and a mark of what it tells of: every email two
    accounts share, and every single sign-on account whose provider's email
    another account still uses (the entries that no longer hold are
    dropped). A changed name changes the text alone."""
    parts = []
    shared = task_store.shared_emails()
    if shared:
        parts.append(
            f"These emails are used by more than one account: {', '.join(shared)}. "
            "Check them in Admin, Users.")
    kept = _kept_back()
    holding = {}
    for sub, email in sorted(kept.items()):
        person = task_store.get_user(sub)
        if (not person or (person.get("email") or "").lower() == email.lower()
                or not task_store.email_taken_by_other(email, sub)):
            continue
        holding[sub] = email
        name = person.get("display_name") or person.get("name") or person.get("username") or sub
        parts.append(f"{name}'s identity provider now sends the email {email}, which "
                     f"another account here uses. {name} still signs in with the email "
                     "they had.")
    if holding != kept:
        task_store.set_platform_setting(EMAIL_KEPT_BACK, json.dumps(holding) if holding else "")
    told_of = json.dumps([shared, sorted(holding.items())]) if parts else ""
    return "\n\n".join(parts), hashlib.sha256(told_of.encode()).hexdigest() if told_of else ""


async def tell_admins_of_email_pairs() -> str | None:
    """At a start (``startup_jobs._boot_continue``) and when a single sign-on
    account's email is kept back: every admin is told of the emails two
    accounts share, once, and again when that changes. None when nothing is
    new to tell."""
    async with _email_notice_lock:
        body, mark = await asyncio.to_thread(_email_notice)
        told = await asyncio.to_thread(task_store.get_platform_setting, EMAIL_PAIRS_TOLD) or ""
        if mark == told:
            return None
        if body:
            from services.notifications import notification_manager
            await notification_manager.fire_notification(
                title=EMAIL_PAIRS_TITLE, body=body, severity="warning", scope="admin",
                source="platform", source_id="accounts/shared-email",
            )
        await asyncio.to_thread(task_store.set_platform_setting, EMAIL_PAIRS_TOLD, mark)
        return "the admins told of accounts that share an email" if body else None


async def email_kept_back(sub: str, email: str) -> None:
    """A single sign-on account keeps the email it had, since another
    account uses the one its provider now sends: the admins are told."""
    def _keep() -> None:
        kept = _kept_back()
        kept[sub] = email
        task_store.set_platform_setting(EMAIL_KEPT_BACK, json.dumps(kept))
    async with _email_notice_lock:
        await asyncio.to_thread(_keep)
    await tell_admins_of_email_pairs()


async def apply_platform_role_change(sub: str, person: dict, new_role: str,
                                     rows_before: dict, actor_sub: str) -> None:
    """What a platform role change means once the users row carries it, for
    the admin route and a login whose identity provider changed the role
    (``actor_sub=""``: no person made the change, the subscribers fall back to
    the owner). A lowered platform role ends every sign-in and agent session
    token of the person first (their token epoch moves, decision 16; a
    sign-in whose identity provider lowered it keeps the cookie it is being
    issued, minted after the move). Every admin stands in every agent's
    audience; below admin the admin-only agent rows go (the roles of the rows
    that stay are kept) and the person's subscriptions leave the shared
    platform pool; then the losses are dispatched to the offboarding
    subscribers."""
    before = cast("str", person.get("role"))
    if _roles.PLATFORM_RANK.get(new_role, -1) < _roles.PLATFORM_RANK.get(before, -1):
        from api.auth.sign_ins import end_every_sign_in
        await end_every_sign_in(sub, person.get("username") or "", "platform_role_lowered")
    if _roles.is_admin(new_role) != _roles.is_admin(before):
        from services.notifications.notification_manager import invalidate_audience
        invalidate_audience()

    # If downgrading from admin, remove high-clearance agent assignments and pull
    # the user's subscriptions out of the shared platform pool (a non-admin may not
    # contribute). The resolver's owner-is-admin JOIN already excludes them in real
    # time; this is the durable cleanup so the pool view and any later re-promotion
    # stay correct.
    if not _roles.is_admin(new_role):
        def _drop_admin_only() -> tuple[list[str], list[str]]:
            # The rows as they stand now, read in the job that writes them:
            # a snapshot from before the call would write back a row another
            # change removed or re-roled meanwhile.
            current_roles = task_store.get_user_agent_roles(sub)
            current = list(current_roles)
            safe = [a for a in current if not agent_store.is_admin_only(a)]
            if len(safe) != len(current):
                # Keep the roles on the agents that stay (without them every
                # row fell back to viewer).
                task_store.set_user_agents(
                    sub, safe, actor_sub,
                    agent_roles={a: current_roles[a] for a in safe})
            return current, safe

        current_agents, safe_agents = await asyncio.to_thread(_drop_admin_only)
        if len(safe_agents) != len(current_agents):
            logger.info("Removed high-clearance agents from %s after role change to %s", sub, new_role)
            from services.community import template_app_seeder
            for agent_slug in set(current_agents) - set(safe_agents):
                try:
                    await template_app_seeder.on_user_removed(agent_slug, sub)
                except Exception:
                    logger.exception("template apps of (%s, %s) not parked on demotion", agent_slug, sub)
        from storage.billing import subscription_store
        cleared = await asyncio.to_thread(subscription_store.clear_contribute_platform_for_owner, sub)
        if cleared:
            logger.info("Cleared platform-pool contribution on %s sub(s) for demoted user %s", cleared, sub)
            # Agent-scope sessions running on the demoted admin's pool subs are
            # now delisted: re-home them onto the remaining pool (scheduled
            # from the loop: the rebind is a loop task).
            from services.engines import subscription_pool
            subscription_pool.schedule_rebind("admin demotion")

    def _after() -> tuple[dict, list[str]]:
        return task_store.get_user_agent_roles(sub), agent_store.get_agent_slugs()

    rows_after, all_agents = await asyncio.to_thread(_after)
    agent_losses = offboarding.losses(before, rows_before, new_role, rows_after, all_agents)
    if actor_sub:
        # An admin's change clears inline; a sign-in the identity provider
        # demoted does not wait on vendor calls (the binding store already
        # refuses a lender who no longer manages; the subscriber clears).
        from services.agents import offboarding_bindings
        await offboarding_bindings.clear_at_demotion(sub, agent_losses)
    await offboarding.dispatch_losses(
        sub, agent_losses,
        actor_sub, person=person, platform_before=before, platform_after=new_role,
    )


@router.delete("/v1/admin/users/{sub}")
async def admin_delete_user(
    sub: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Delete a user. Admin only. Cannot delete self."""
    u = require_admin(user)
    if sub == u.sub:
        raise HTTPException(status_code=400, detail="Cannot delete yourself")
    # Owner protection
    target = await asyncio.to_thread(task_store.get_user, sub)
    if target and target.get("is_owner"):
        raise HTTPException(status_code=403, detail="Cannot delete the owner account")
    # Last admin protection
    if target and _roles.is_admin(target["role"]):
        admin_count = await asyncio.to_thread(task_store.count_admins)
        if admin_count <= 1:
            raise HTTPException(status_code=400, detail="Cannot delete the last admin")
    # The user's personal app servers stop BEFORE the rows cascade away,
    # and their release copies and databases go
    # with the rows.
    try:
        from services.apps import app_lifecycle
        await app_lifecycle.stop_user_apps(sub)
        await app_lifecycle.remove_user_app_dirs(sub)
    except Exception:
        logger.exception("App servers of user %s did not stop cleanly (continuing)", sub)
    # Best-effort vendor DELETE for all webhook subscriptions
    # this user owns. Must happen BEFORE the accounts are released below
    # (the vendor delete needs their tokens) and before
    # task_store.delete_user cascades the credential rows. Failures are
    # logged but don't block.
    try:
        from services.webhooks import subscription_manager
        await subscription_manager.cleanup_user_subscriptions(sub)
    except Exception:
        logger.exception(
            "Subscription cleanup raised for user %s (continuing with user delete)",
            sub,
        )
    # The bindings lending this person's accounts go while their token still
    # exists, so each binding's service-scope subscriptions are unregistered
    # at the vendor through the lender (the offboarding subscriber can only
    # sweep the rows once the token is gone); the owner cleanup below is the
    # safety net. Affected agents revert to their MCP's platform default at
    # next resolve.
    try:
        from services.agents import offboarding_bindings
        for row in await asyncio.to_thread(
                credential_store.list_service_agent_bindings_for_owner, sub):
            await offboarding_bindings.clear_binding(row, sub)
    except Exception:
        logger.exception(
            "Service-binding subscription cleanup raised for user %s "
            "(continuing with user delete)", sub,
        )
    try:
        await asyncio.to_thread(
            credential_store.cleanup_service_agent_bindings_for_owner, sub,
        )
    except Exception:
        logger.exception(
            "Service-agent-binding cleanup raised for user %s "
            "(continuing with user delete)", sub,
        )
    # The person's vendor accounts go with them: revoked at the vendor, their
    # token files deleted (the rows cascade, the files would stay and keep
    # being refreshed), their routes at the event relay ended. After the
    # subscription cleanups above, which call the vendors with these tokens.
    hosted_app_providers: set[str] = set()
    try:
        from services.oauth import account_release
        hosted_app_providers = await account_release.release_user_accounts(sub)
    except Exception:
        logger.exception(
            "Vendor account release raised for user %s (continuing with user delete)", sub,
        )
    # Revoke the user's API keys and user-scoped triggers. These tables carry
    # NO foreign key to users(sub), so delete_user does NOT cascade them —
    # without this an orphaned `otok_` key kept firing the user's surviving
    # triggers (and, being un-revocable once the user row is gone, deleting the
    # user was NOT the full revocation an operator expects). Best-effort:
    # a failure here must not block the user delete.
    try:
        from storage.automation import trigger_store
        from storage.identity import api_key_store
        n_keys = await asyncio.to_thread(api_key_store.cleanup_user_api_keys, sub)
        n_trig = await asyncio.to_thread(trigger_store.cleanup_user_triggers, sub)
        if n_keys or n_trig:
            logger.info("Revoked %d API key(s) + %d user trigger(s) for deleted "
                        "user %s", n_keys, n_trig, sub)
    except Exception:
        logger.exception(
            "API-key/trigger cleanup raised for user %s "
            "(continuing with user delete)", sub,
        )
    # The user's own usage caps: their pool cap row and their limit rows
    # (``user_self`` set by them, ``user_override`` set by an admin). Keyed by
    # sub with no FK, so a re-created account must not inherit them.
    try:
        from storage.billing import subscription_store
        await asyncio.to_thread(subscription_store.delete_pool_cap, "user", sub)
        for limit_type in ("user_self", "user_override"):
            await asyncio.to_thread(
                task_store.delete_usage_limits_for_target, limit_type, sub,
            )
    except Exception:
        logger.exception(
            "Usage cap cleanup raised for user %s (continuing with user delete)", sub,
        )
    # The user's chat snapshots (their shares cascade with the row; the
    # copies live in the agent trees under their own bucket).
    try:
        from services.sharing import chat_snapshot
        uname = await asyncio.to_thread(task_store.get_username_by_sub, sub) or ""
        await asyncio.to_thread(chat_snapshot.remove_user_snapshots, uname)
    except Exception:
        logger.exception(
            "Chat snapshot cleanup raised for user %s (continuing with user delete)", sub,
        )
    # What their sessions' tools answered (it can name an account's email).
    try:
        from services.mcp import tool_listing
        person = await asyncio.to_thread(task_store.get_username_by_sub, sub)
        if person:
            await asyncio.to_thread(tool_listing.forget, person=person)
    except Exception:
        logger.exception(
            "Saved tool answers cleanup raised for user %s (continuing with user delete)", sub,
        )
    rows_before = await asyncio.to_thread(task_store.get_user_agent_roles, sub)
    all_agents = await asyncio.to_thread(agent_store.get_agent_slugs)
    deleted = await asyncio.to_thread(task_store.delete_user, sub)
    if not deleted:
        raise HTTPException(status_code=404, detail="User not found")
    # The row's deletion refuses every cookie and agent session token of the
    # person (a token epoch on a gone row would change nothing); a pass the
    # holder cache already holds must not outlive it.
    from auth import token_holder
    token_holder.forget(sub)
    # A hosted GitHub-App account kept the relay forwarding on by itself.
    from services.webhooks import relay_events
    for provider_id in sorted(hosted_app_providers):
        relay_events.sync_provider_soon(provider_id)
    logger.info("Admin %s deleted user %s", mask_email(u.email), sub)
    await offboarding.dispatch_losses(
        sub, offboarding.losses(cast("dict", target)["role"], rows_before, None, {}, all_agents),
        u.sub, deleted=True, person=target, platform_before=cast("dict", target)["role"],
    )
    # After the removal's last write: the next person in the rule's order
    # takes the seat it freed (a hosted install).
    from api.auth import seat_lock
    await seat_lock.after_removal()
    return {"status": "deleted"}


@router.post("/v1/admin/users/{sub}/delete")
async def admin_delete_user_post(
    sub: str,
    user: UserContext | None = Depends(get_current_user),
):
    """POST-based delete -- avoids IPS rules that block HTTP DELETE."""
    return await admin_delete_user(sub, user)


@router.post("/v1/admin/users")
async def admin_create_user(
    req: CreateUserRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Create a new local user. Admin only."""
    u = require_admin(user)
    if req.role not in _roles.PLATFORM_ROLES:
        raise HTTPException(status_code=400, detail=f"Invalid role: {req.role}")

    # The seat limit (deployment-aware; a self-hosted licence past its end blocks new users).
    allowed, current, max_users = await asyncio.to_thread(check_seat_limit)
    if not allowed:
        raise HTTPException(status_code=402, detail=seat_limit_refusal(current, max_users))

    # Check email uniqueness
    if await asyncio.to_thread(task_store.users_with_email, req.email.strip().lower()):
        raise HTTPException(status_code=409, detail="A user with this email already exists")

    temp_password = None
    password_hash_val = ""
    must_change = False

    if req.password:
        # Admin sets a temporary password
        ok, msg, _ = await check_password_strength_async(req.password)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        password_hash_val = await _hash_or_503(req.password)
        must_change = True
        temp_password = req.password
    elif req.send_invite:
        # Fail BEFORE creating the user so a misconfigured install doesn't
        # leave an inert account behind.
        from services.notifications.smtp import is_smtp_configured
        if not await asyncio.to_thread(is_smtp_configured):
            raise HTTPException(status_code=400, detail="No mail server is set up, so the invite cannot be sent. Set one up in Setup, Security, under SMTP Email.")
        if not config.DASHBOARD_PUBLIC_URL:
            raise HTTPException(
                status_code=400,
                detail="The invite link needs this install's public address. Set DASHBOARD_PUBLIC_URL first.",
            )

    try:
        sub = await asyncio.to_thread(
            task_store.create_local_user,
            req.email.strip().lower(),
            req.display_name.strip(),
            req.display_name.strip(),
            req.role,
            password_hash_val,
            must_change_password=must_change,
        )
    except task_store.EmailInUse as exc:
        raise HTTPException(status_code=409, detail="A user with this email already exists") from exc

    # Auto-attach the new user to every agent whose admin enabled
    # the default-for-new-users toggle. Idempotent — repeat invocations
    # (e.g. via OIDC callback) short-circuit on users.default_agents_assigned.
    from services.community import default_agent_assigner
    await asyncio.to_thread(default_agent_assigner.assign_default_agents, sub)

    # No password → invite mode: the account is inert (login impossible) until
    # the invite is accepted at /auth/accept-invite. The link is returned ONCE
    # for copy-out, and emailed too when the admin asked for it.
    invite_url = None
    if not req.password:
        invite_url = mint_invite_url(sub)
        if req.send_invite:
            from services.notifications.smtp import send_invite_email
            await asyncio.to_thread(
                send_invite_email, req.email, invite_url, u.display_name or u.name,
            )

    def _created_user() -> dict:
        new_user = task_store.get_user(sub)
        return _build_user_response(new_user) if new_user else {}

    result: dict[str, object] = {"user": await asyncio.to_thread(_created_user)}
    if temp_password:
        result["temp_password"] = temp_password
    if invite_url:
        result["invite_url"] = invite_url
    if req.send_invite:
        result["invite_sent"] = True

    logger.info("Admin %s created user %s role=%s", mask_email(u.email), mask_email(req.email), req.role)
    return result


@router.post("/v1/admin/users/{sub}/reset-password")
async def admin_reset_password(
    sub: str,
    req: ResetPasswordAdminRequest | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """Reset a local user's password. Admin only. Returns temp password.
    Ends nothing by itself: every browser of the person meets the forced
    change. With ``sign_out`` every sign-in of theirs ends too."""
    u = require_admin(user)
    sign_out = req is not None and req.sign_out
    if sign_out:
        # It ends sign-ins: an admin signed in to the dashboard in this browser.
        from api.auth.sign_ins import _signed_in
        _signed_in(u)
    target = await asyncio.to_thread(task_store.get_user, sub)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    # Owner protection — parity with role-change / delete. Without it a
    # non-owner admin could reset the owner's password and (barring the
    # owner's 2FA) log in as the owner, crossing the owner-above-admin
    # boundary the rest of admin_users enforces. The owner resets their own
    # password via /v1/users/me/password.
    if target.get("is_owner") and not u.is_owner:
        raise HTTPException(status_code=403,
                            detail="Cannot reset the owner's password")
    if not (target.get("auth_provider", "").startswith("local")):
        raise HTTPException(status_code=400, detail="Cannot reset password for OIDC users")

    temp = generate_temp_password()
    pw_hash = await _hash_or_503(temp)
    if sign_out:
        # Before the password is set: a write that failed changes nothing,
        # and the admin presses Reset again.
        from api.auth.sign_ins import NOT_SAVED_PASSWORD_ADMIN, end_other_sign_ins
        try:
            await end_other_sign_ins(sub, "")
        except Exception as exc:
            logger.exception("Signing a person out at a reset was not saved")
            raise HTTPException(status_code=503, detail=NOT_SAVED_PASSWORD_ADMIN) from exc
    await asyncio.to_thread(task_store.set_user_password, sub, pw_hash)
    await asyncio.to_thread(task_store.update_user_auth_fields, sub, must_change_password=True)
    # The forced change now holds every browser of the person: the editor
    # relay's kept answers are dropped so it meets the gate at once.
    from auth import token_holder
    token_holder.forget(sub)
    logger.info("Admin %s reset password for %s", mask_email(u.email), mask_email(target['email']))
    return {"temp_password": temp}


@router.put("/v1/admin/users/{sub}/local-only")
async def admin_set_local_only(
    sub: str,
    req: SetLocalOnlyRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Toggle local-only network restriction for a user. Admin only."""
    u = require_admin(user)
    if req.local_only and config.OTODOCK_CLOUD:
        raise HTTPException(status_code=400,
                            detail="A hosted install has no local network to limit a sign-in to.")
    target = await asyncio.to_thread(task_store.get_user, sub)
    if not target:
        raise HTTPException(status_code=404, detail="User not found")
    await asyncio.to_thread(
        task_store.update_user_auth_fields, sub, local_only=bool(req.local_only),
    )
    logger.info("Admin %s set local_only=%s for %s", mask_email(u.email), req.local_only, mask_email(target['email']))
    return {"status": "updated", "local_only": req.local_only}

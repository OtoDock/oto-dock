"""Platform-settings, licensing, concurrency, and SMTP-test endpoints.

Admin-only configuration surface plus the user-paired-disable cascade.
Attaches to the shared core-auth router."""

import asyncio
import contextlib
import logging

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel

import config
from api.auth import _common, license_push
from api.auth._router import router
from auth import lan_check
from auth.license import get_current_license, get_license_key, set_license_key
from auth.providers import (
    UserContext,
    get_current_user,
    mask_email,
    require_admin,
    require_auth,
)
from core import placement
from core.background import spawn
from services.notebook import entries as notebook_entries
from storage import database as task_store
from storage.pg import run_db

logger = logging.getLogger("otodock")


class PlatformSettingsRequest(BaseModel):
    company_name: str | None = None
    platform_instructions: str | None = None
    platform_timezone: str | None = None
    session_timeout: str | None = None
    session_idle_timeout: str | None = None
    jwt_expiry_hours: str | None = None
    allow_user_paired_machines: bool | None = None
    remote_fallback_user_override: bool | None = None
    remote_fallback_agent_default: bool | None = None
    # Global interactive kill-switch (core/execution_mode.py). Default ON
    # (unset = enabled since R1.5): interactive is opt-out per installation.
    interactive_cli_enabled: bool | None = None
    # Session retention (services/infra/retention.py)
    session_retention_enabled: bool | None = None
    session_retention_days: str | None = None
    # The working-files window (services/infra/working_files.py)
    working_files_retention_enabled: bool | None = None
    working_files_retention_days: str | None = None
    # The archive of removed people (services/infra/retention.py)
    offboarded_retention_enabled: bool | None = None
    offboarded_retention_days: str | None = None
    # Automatic MCP updates (services/mcp/mcp_autoupdate.py)
    mcp_auto_update_enabled: bool | None = None
    # The community apps' weekly update (services/community/catalog_auto_update.py)
    community_apps_auto_update_enabled: bool | None = None
    # The weekly update of community skills (services/mcp/mcp_autoupdate.py)
    # and agents (services/community/agents_weekly.py): each its own switch.
    community_skills_auto_update_enabled: bool | None = None
    community_agents_auto_update_enabled: bool | None = None
    # Read each OAuth account's 5-hour / weekly usage from the vendor
    # (services/engines/subscription_windows.py). Default ON (unset = on).
    subscription_windows_enabled: bool | None = None
    # Storage quotas (services/infra/storage_quota.py) — MB / file-count; 0 = unlimited
    quota_shared_folder_mb: str | None = None
    quota_user_folder_mb: str | None = None
    quota_shared_folder_inodes: str | None = None
    quota_user_folder_inodes: str | None = None
    # SMTP
    smtp_host: str | None = None
    smtp_port: str | None = None
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    smtp_tls: str | None = None
    # Cloudflare Turnstile (login bot-protection)
    turnstile_site_key: str | None = None
    turnstile_secret_key: str | None = None
    # Password policy
    password_min_score: str | None = None
    password_min_length: str | None = None
    # Require a second factor (TOTP or passkey) for local-password accounts.
    # OIDC users are exempt — their IdP owns MFA.
    require_2fa: bool | None = None
    # Passkey sign-in mode: "passwordless" (primary sign-in button; UV-required
    # so always ≥2 factors) or "second_factor" (passkeys only at the 2FA step).
    passkey_login_mode: str | None = None
    # Sharing: external links at all, public (no-password)
    # links, the longest expiry a link may have (empty = no cap) and whether
    # members may browse the user directory when sharing internally.
    sharing_external_enabled: bool | None = None
    sharing_public_links_enabled: bool | None = None
    sharing_max_expiry_days: str | None = None
    user_directory_visible_to_members: bool | None = None
    # Shares to an agent (editor or above on it) and to a department (an
    # admin) can be turned off; new ones are then refused.
    sharing_to_agents_enabled: bool | None = None
    sharing_to_departments_enabled: bool | None = None
    # The company default: every new app starts with approval at every
    # release (``services/apps/release_hold.every_release_waits``).
    apps_every_release_waits: bool | None = None
    # The Notebook's share of every prompt, in bytes (services/notebook/entries.py); 0 loads
    # no entries.
    notebook_inline_bytes: str | None = None


class LicenseKeyRequest(BaseModel):
    license_key: str = ""


class ReleaseSeenRequest(BaseModel):
    version: str = ""


class SmtpTestRequest(BaseModel):
    host: str
    port: int
    user: str
    password: str
    from_addr: str
    tls: bool = True
    test_email: str = ""


async def _enforce_user_paired_disabled() -> None:
    """Cascade for the ``allow_user_paired_machines`` ON→OFF toggle.

    When the admin disables user-paired machines, we have to
    (a) close every live user-paired satellite WS (so sessions stop
    routing there), and (b) delete every ``user_remote_targets`` row that
    points at a user-paired machine (online or offline). Admin-paired
    machines are untouched. Re-enabling the toggle does NOT auto-restore
    deleted targets — users re-select per-agent in the UI.
    """
    try:
        from core.remote.satellite_connection import get_connection_manager
        from storage import remote_store as _rs
        cm = get_connection_manager()
        connected = list(cm.get_connected_machines())

        def _clear_targets() -> list[str]:
            """Drop the targets of every user-paired machine, live or
            offline; return the live ones to disconnect."""
            live: list[str] = []
            for machine_id in connected:
                machine = _rs.get_remote_machine(machine_id)
                if (not machine or placement.machine_is_admin_paired(machine)
                        or placement.machine_is_compute(machine)):
                    continue  # an admin's machine stays connected; a compute one is no person's
                try:
                    _rs.clear_user_remote_targets_for_machine(machine_id)
                except Exception:
                    logger.exception(
                        "failed to clear targets for %s", machine_id[:8],
                    )
                live.append(machine_id)
            # Offline user-paired machines — drop their targets too.
            for m in _rs.get_all_user_paired_machines():
                try:
                    _rs.clear_user_remote_targets_for_machine(m["id"])
                except Exception:
                    logger.exception(
                        "failed to clear targets for offline machine %s",
                        m["id"][:8],
                    )
            return live

        # Live user-paired satellites: close the WS with a clear close code,
        # deregister. The sockets and the registry are the loop's.
        for machine_id in await run_db(_clear_targets):
            conn = cm.get_connection(machine_id)
            if conn is not None:
                with contextlib.suppress(Exception):
                    await conn.ws.close(
                        code=4005, reason="feature_disabled_by_admin",
                    )
                await cm.deregister(machine_id)
    except Exception:
        logger.exception("user-paired-disabled cascade failed")


# On a hosted install OtoDock's service sets the licence: an admin's paste,
# release and re-check are refused there (the dashboard hides them too).
CLOUD_PLAN_SENTENCE = "On OtoDock cloud the plan changes on the OtoDock website."


def _refuse_on_the_cloud() -> None:
    if config.OTODOCK_CLOUD:
        raise HTTPException(status_code=403, detail=CLOUD_PLAN_SENTENCE)


def _license_now_iso() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


@router.get("/v1/admin/platform-settings")
async def get_platform_settings(user: UserContext | None = Depends(get_current_user)):
    """Get platform settings. Admin only."""
    require_admin(user)
    from core import execution_mode
    from services.billing import relay_client
    from services.infra import (
        retention as _retention,
        storage_quota,
        turnstile,
        working_files as _working_files,
    )
    settings = await asyncio.to_thread(task_store.get_all_platform_settings)
    license_info = await asyncio.to_thread(get_current_license)
    user_count = await asyncio.to_thread(task_store.count_users)

    # The license key and every relay answer read the store: one job.
    def _license_relay_job() -> dict:
        return {
            "has_license_key": bool(get_license_key()),
            "offered": relay_client.relay_offered(),
            "connected": relay_client.is_connected(),
            "enabled": relay_client.api_relay_enabled(),
            "active": relay_client.system_relay_active(),
            "available": relay_client.is_available(),
        }

    relay = await run_db(_license_relay_job)
    tcfg = turnstile.load_config(settings)
    return {
        "company_name": settings.get("company_name", ""),
        "platform_instructions": settings.get("platform_instructions", ""),
        "platform_timezone": settings.get("platform_timezone", "") or config.SCHEDULER_TIMEZONE,
        "session_timeout": settings.get("session_timeout", "") or str(config.CLAUDE_TIMEOUT),
        "session_idle_timeout": settings.get("session_idle_timeout", "") or str(config.PERSISTENT_SESSION_TIMEOUT),
        "jwt_expiry_hours": settings.get("jwt_expiry_hours", "") or str(config.JWT_EXPIRY_HOURS),
        # Concurrency is fully automatic (live-RAM admission, no admin limit knobs).
        # The live gauge is at GET /v1/admin/concurrency-stats.
        # Kill-switch for user-paired remote machines. Default ON
        # (empty/unset = "1" semantics, mirrors remote_fallback_user_override).
        "allow_user_paired_machines": settings.get("allow_user_paired_machines", "") != "0",
        # Remote-agent fallback policy (default: fall back to local on user-override
        # offline, hard-fail on agent-default offline)
        "remote_fallback_user_override": settings.get("remote_fallback_user_override", "") != "0",
        "remote_fallback_agent_default": settings.get("remote_fallback_agent_default", "") == "1",
        # Global interactive kill-switch (core/execution_mode.py). Default ON
        # (unset = enabled since R1.5) — effective_enabled keeps this view and
        # the resolver from drifting.
        "interactive_cli_enabled": execution_mode.effective_enabled(
            settings.get(execution_mode.KILL_SWITCH_KEY, ""),
        ),
        # Session retention (services/infra/retention.py). Default ON @ 60 days
        # (unset = "1" semantics); the days knob governs the aged chats, the
        # checks' verdicts and Claude Code's own clean-up — junk/orphan
        # cleanup always runs.
        "session_retention_enabled": settings.get("session_retention_enabled", "") != "0",
        # Each window as its sweep reads it.
        "session_retention_days": str(_retention.session_days_from(settings.get("session_retention_days", ""))),
        # The working-files window (unset = ON at 180 days).
        "working_files_retention_enabled": settings.get("working_files_retention_enabled", "") != "0",
        "working_files_retention_days": str(_working_files.days_from(
            settings.get("working_files_retention_days", ""), _working_files.DEFAULT_DAYS)),
        # Off and absent from the card unless an operator set it.
        "chat_rows_retention_days": _chat_rows_days_shown(settings.get("chat_rows_retention_days", "")),
        # The archive of removed people: its own toggle (unset = ON) and days
        # (default 180; 0 keeps the archives for ever).
        "offboarded_retention_enabled": settings.get("offboarded_retention_enabled", "") != "0",
        # The value the sweep uses (an unreadable stored one keeps every archive).
        "offboarded_retention_days": str(_retention_days_shown(settings.get("offboarded_retention_days", ""))),
        # Provider windows (services/engines/subscription_windows.py). Default
        # ON (unset = "1" semantics): the pool reads each OAuth account's
        # session and weekly usage from Claude and ChatGPT.
        "subscription_windows_enabled": settings.get("subscription_windows_enabled", "") != "0",
        # Automatic MCP updates (services/mcp/mcp_autoupdate.py). Default ON
        # (unset = "1" semantics); a weekly job applies available community-MCP
        # updates in a low-traffic window, deferring docker MCPs that are in use.
        # Failure-only admin notification + an inline run-history log.
        "mcp_auto_update_enabled": settings.get("mcp_auto_update_enabled", "") != "0",
        # The community apps' weekly update: default ON, a page alone.
        "community_apps_auto_update_enabled": settings.get("community_apps_auto_update_enabled", "") != "0",
        # The community skills' and agents' weekly update: default ON, each
        # read alone (the MCP switch turns no other kind off).
        "community_skills_auto_update_enabled": settings.get("community_skills_auto_update_enabled", "") != "0",
        "community_agents_auto_update_enabled": settings.get("community_agents_auto_update_enabled", "") != "0",
        # The apps' store review ask (api/auth/_common.py): default ON, 90 days,
        # no field of the PUT (an operator sets them in OTODOCK_FORCED_SETTINGS).
        "store_review_enabled": settings.get("store_review_enabled", "") != "0",
        "store_review_days": _common.store_review_days_from(settings.get("store_review_days", "")),
        # Storage quotas (services/infra/storage_quota.py). MB; the value shown is the
        # effective limit (built-in default when unset); "0" = unlimited. Inode
        # caps ship but default off (0). `storage_quotas_enforced` reflects the
        # kernel tier — when false the limits are measurement + warnings only.
        "quota_shared_folder_mb": settings.get("quota_shared_folder_mb", "") or str(config.QUOTA_SHARED_FOLDER_MB_DEFAULT),
        "quota_user_folder_mb": settings.get("quota_user_folder_mb", "") or str(config.QUOTA_USER_FOLDER_MB_DEFAULT),
        "quota_shared_folder_inodes": settings.get("quota_shared_folder_inodes", "") or str(config.QUOTA_SHARED_FOLDER_INODES_DEFAULT),
        "quota_user_folder_inodes": settings.get("quota_user_folder_inodes", "") or str(config.QUOTA_USER_FOLDER_INODES_DEFAULT),
        "storage_quotas_enforced": storage_quota.hard_enabled(),
        # Reverse-proxy misconfigurations seen in the last hour (the address
        # that sent forwarding headers without being a trusted proxy, or a
        # trusted proxy that appends no X-Forwarded-For), and the boot check
        # (an https public URL with no TRUSTED_PROXY in a container):
        # auth/lan_check.py.
        "forwarding_warnings": lan_check.forwarding_warnings(),
        # SMTP
        "smtp_host": settings.get("smtp_host", ""),
        "smtp_port": settings.get("smtp_port", "587"),
        "smtp_user": settings.get("smtp_user", ""),
        "smtp_from": settings.get("smtp_from", ""),
        "smtp_tls": settings.get("smtp_tls", "true"),
        "smtp_password_set": bool(settings.get("smtp_password_enc", "")),
        # Cloudflare Turnstile (login bot-protection). On OtoDock-managed installs the
        # keys come from env — never surface them; the UI shows only a "managed" badge.
        # turnstile_secret_key_set is keyed on the DECRYPTED secret so a decrypt failure
        # honestly reports "not set" instead of a false "configured".
        "turnstile_site_key": "" if tcfg.managed else tcfg.site_key,
        "turnstile_secret_key_set": False if tcfg.managed else bool(tcfg.secret_key),
        "turnstile_managed": tcfg.managed,
        # License — never return the raw key (it's stored
        # encrypted); the dashboard only needs to know one is on file.
        "has_license_key": relay["has_license_key"],
        "license_tier": license_info.tier,
        "license_max_users": license_info.max_users,
        "license_users_count": user_count,
        "license_status": license_info.status,            # valid|grace|expired|lifetime|unactivated|grace_unreachable|lapsed
        "license_valid_until": license_info.valid_until,  # ISO expiry, or ""
        "license_days_since_expiry": license_info.days_since_expiry,
        "license_lifetime": license_info.lifetime,
        "license_company_name": license_info.company_name,
        "license_mode": license_info.license_mode,                  # subscription|offline_term
        "license_activation_state": license_info.activation_state,  # none|activated
        "license_check_status": license_info.check_status,
        "license_last_check_at": settings.get("license_last_check_at", ""),
        "air_gapped": not relay["offered"],
        # Deployment axis — the UI adapts (cloud shows plan + usage; self-host
        # shows the license-key entry).
        "cloud": config.OTODOCK_CLOUD,
        # Operator-forced settings (managed installs) and, on a hosted
        # install, the ones OtoDock cloud manages — keys the admin can't
        # change. Their values above already reflect the forced overlay; the UI
        # locks/hides these. Empty on a normal self-host.
        "forced_keys": sorted(config.managed_keys()),
        # OtoDock account connection (API/credit relay) — the "OtoDock Connection"
        # admin card binds to this. connected = an account_token is stored (paid
        # auto-link OR browser handshake); enabled = the master toggle; active =
        # the effective state (relay usable AND enabled AND connected); forced =
        # operator-managed (cloud).
        "otodock_connection": {
            "connected": relay["connected"],
            "enabled": relay["enabled"],
            "active": relay["active"],
            "relay_available": relay["available"],
            "air_gapped": not relay["offered"],
            "forced": "otodock_api_relay_enabled" in config.forced_settings(),
        },
        # Password policy
        "password_min_score": settings.get("password_min_score", "3"),
        "password_min_length": settings.get("password_min_length", "8"),
        # Require-2FA policy for local accounts (default OFF). Enforced as
        # forced enrollment after login — never a silent lockout.
        "require_2fa": settings.get("require_2fa", "") == "1",
        "passkey_login_mode": settings.get("passkey_login_mode", "") or "passwordless",
        # Sharing. Default ON for the switches (unset = "1"
        # semantics); the expiry cap is empty when there is none.
        "sharing_external_enabled": settings.get("sharing_external_enabled", "") != "0",
        "sharing_public_links_enabled": settings.get("sharing_public_links_enabled", "") != "0",
        "sharing_max_expiry_days": settings.get("sharing_max_expiry_days", ""),
        "user_directory_visible_to_members": settings.get("user_directory_visible_to_members", "") != "0",
        "sharing_to_agents_enabled": settings.get("sharing_to_agents_enabled", "") != "0",
        "sharing_to_departments_enabled": settings.get("sharing_to_departments_enabled", "") != "0",
        # Off unless an admin turned it on.
        "apps_every_release_waits": settings.get("apps_every_release_waits", "") == "1",
        "notebook_inline_bytes": str(
            notebook_entries.parse_inline_bytes(settings.get(notebook_entries.INLINE_BYTES_SETTING))),
    }


async def _refuse_require_2fa_that_would_hold(u: UserContext) -> None:
    """Turning ``require_2fa`` on is refused while it would hold the admin who
    turns it on (a password account with no second factor): 409 before any
    setting of the request is written. Never a lockout: the
    refusal is the way to the enrolment screen. An SSO admin is never held."""
    from storage.identity import webauthn_store

    def _job() -> bool:
        if task_store.get_platform_setting("require_2fa") == "1":
            return False
        row = task_store.get_user(u.sub)
        if not row or str(row.get("auth_provider") or "").startswith("oidc:"):
            return False
        if row.get("totp_enabled"):
            return False
        from api.auth.webauthn import passkeys_enabled
        return not passkeys_enabled() or webauthn_store.count_credentials(u.sub) == 0

    if await run_db(_job):
        raise HTTPException(
            status_code=409,
            detail=("Set up two-step sign-in on your own account first, with an authenticator "
                    "app or a passkey. Turning this on now would hold you on the setup "
                    "screen."),
        )


def _chat_rows_days_shown(raw: str) -> str:
    """What the sweep makes of the chat-rows window: nothing when it deletes nothing."""
    from services.infra import history_retention
    return str(history_retention.days_from(raw) or "")


def _retention_days_shown(raw: str) -> int:
    from services.infra import retention as _retention
    return _retention.offboarded_days_from(raw)


def _validated_notebook_bytes(value: str | None) -> int | None:
    """The Notebook budget a PUT carries, refused before anything is
    written when it is not a whole number in range; None when absent."""
    if value is None:
        return None
    raw = str(value).strip()
    if not raw.isdecimal() or int(raw) > notebook_entries.INLINE_BYTES_MAX:
        raise HTTPException(
            400, "The Notebook's share of the prompt is a whole number of bytes "
                 f"from 0 to {notebook_entries.INLINE_BYTES_MAX:,}.")
    return int(raw)


def _validated_working_days(value: str | None) -> int | None:
    """The working-files window a PUT carries, refused before anything is
    written when outside the pass's range: a typed 0 means keep on the card
    below it, and must never become the shortest window."""
    if value is None:
        return None
    from services.infra import working_files as _working_files
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError):
        days = -1
    if not _working_files.MIN_DAYS <= days <= _working_files.MAX_DAYS:
        raise HTTPException(400, f"Enter a number of days from {_working_files.MIN_DAYS} to "
                                 f"{_working_files.MAX_DAYS}. To keep everything, turn this cleanup off.")
    return days


def _validated_session_days(value: str | None) -> int | None:
    """The session window a PUT carries, read by the sweep's own parser and
    refused before anything is written when it is no number: an empty field
    must never store the default over an admin's own number."""
    if value is None:
        return None
    from services.infra import retention as _retention
    try:
        int(str(value).strip())
    except (TypeError, ValueError):
        raise HTTPException(400, f"Enter a number of days, {_retention.MIN_DAYS} or more.") from None
    return _retention.session_days_from(value)


_QUOTA_KEYS = ("quota_shared_folder_mb", "quota_user_folder_mb",
               "quota_shared_folder_inodes", "quota_user_folder_inodes")


def _validated_quotas(req: PlatformSettingsRequest) -> dict[str, int]:
    """The storage limits a PUT carries, refused before anything is written
    when one is empty, no number or below 0: 0 is "no limit", which an
    empty field must never become."""
    out: dict[str, int] = {}
    for key in _QUOTA_KEYS:
        value = getattr(req, key)
        if value is None:
            continue
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            number = -1
        if number < 0:
            raise HTTPException(400, "Enter a whole number, or 0 for no limit.")
        out[key] = number
    return out


async def _save_working_files(enabled: bool | None, days: int | None) -> None:
    """The working-files toggle and window, already judged."""
    from services.infra import working_files as _working_files
    if enabled is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting, _working_files.ENABLED_KEY, "1" if enabled else "0")
    if days is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting, _working_files.DAYS_KEY, str(days))


async def _save_weekly_switches(req) -> None:
    """The weekly update's switches for community skills and agents, each
    stored as "1" or "0" when the request names it."""
    for key in ("community_skills_auto_update_enabled", "community_agents_auto_update_enabled"):
        value = getattr(req, key)
        if value is not None:
            await asyncio.to_thread(task_store.set_platform_setting, key, "1" if value else "0")


def _refuse_cloud_managed_fields(req: PlatformSettingsRequest) -> None:
    """On a hosted install, a request that sets a setting OtoDock cloud
    manages is refused whole, before anything is written."""
    if config.OTODOCK_CLOUD and any(
            getattr(req, key, None) is not None for key in config.CLOUD_MANAGED_KEYS):
        _common.refuse_cloud_managed()


@router.put("/v1/admin/platform-settings")
async def set_platform_settings(
    req: PlatformSettingsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Update platform settings. Admin only. On a hosted install a setting
    OtoDock cloud manages is refused before anything is written."""
    u = require_admin(user)
    _refuse_cloud_managed_fields(req)
    # A destructive setting is judged before anything is written: an
    # unreadable value is refused, never guessed ("-1" meant as "for ever"
    # must not become 180 days).
    archive_days = None
    if req.offboarded_retention_days is not None:
        from services.infra import retention as _retention
        try:
            archive_days = int(str(req.offboarded_retention_days).strip())
        except (TypeError, ValueError):
            archive_days = -1
        if not 0 <= archive_days <= _retention.OFFBOARDED_MAX_DAYS:
            raise HTTPException(
                400, f"Keep the archives of people who left for 0 to {_retention.OFFBOARDED_MAX_DAYS} "
                     "days, in whole days. 0 keeps them for ever.")
    working_days = _validated_working_days(req.working_files_retention_days)
    session_days = _validated_session_days(req.session_retention_days)
    quotas = _validated_quotas(req)
    notebook_bytes = _validated_notebook_bytes(req.notebook_inline_bytes)
    if req.require_2fa:
        await _refuse_require_2fa_that_would_hold(u)
    if req.company_name is not None:
        await asyncio.to_thread(task_store.set_platform_setting, "company_name", req.company_name)
    if req.platform_instructions is not None:
        await asyncio.to_thread(task_store.set_platform_setting, "platform_instructions", req.platform_instructions)
    if req.platform_timezone is not None:
        await asyncio.to_thread(task_store.set_platform_setting, "platform_timezone", req.platform_timezone)
        # Invalidate the cached timezone, then re-register all recurring jobs so
        # the new TZ takes effect immediately (event-driven — no polling job).
        config._tz_cache["tz"] = None
        from services.scheduler import scheduler
        await asyncio.to_thread(scheduler.apply_platform_timezone_change)
    if req.session_timeout is not None:
        await asyncio.to_thread(task_store.set_platform_setting, "session_timeout", req.session_timeout)
    if req.session_idle_timeout is not None:
        await asyncio.to_thread(task_store.set_platform_setting, "session_idle_timeout", req.session_idle_timeout)
    if req.jwt_expiry_hours is not None:
        await asyncio.to_thread(task_store.set_platform_setting, "jwt_expiry_hours", req.jwt_expiry_hours)
    # Concurrency is fully automatic (live-RAM admission in core/concurrency.py) —
    # there are no admin-tunable session/task limits to write here.
    if req.allow_user_paired_machines is not None:
        # Detect ON→OFF flip and fire the force-disconnect cascade.
        old = await asyncio.to_thread(
            task_store.get_platform_setting, "allow_user_paired_machines",
        )
        old_on = (old or "") != "0"  # default ON
        new_on = bool(req.allow_user_paired_machines)
        await asyncio.to_thread(
            task_store.set_platform_setting,
            "allow_user_paired_machines", "1" if new_on else "0",
        )
        if old_on and not new_on:
            # Schedule the cascade so we return the API call immediately.
            spawn(_enforce_user_paired_disabled(),
                  name="enforce_user_paired_disabled", owner="platform")
    if req.interactive_cli_enabled is not None:
        from core import execution_mode
        await asyncio.to_thread(
            task_store.set_platform_setting,
            execution_mode.KILL_SWITCH_KEY,
            "1" if req.interactive_cli_enabled else "0",
        )
    if req.subscription_windows_enabled is not None:
        from services.engines import subscription_windows
        await asyncio.to_thread(
            task_store.set_platform_setting,
            subscription_windows.SETTING_KEY,
            "1" if req.subscription_windows_enabled else "0",
        )
        subscription_windows.invalidate_setting_cache()
    for key in ("sharing_external_enabled", "sharing_public_links_enabled",
                "user_directory_visible_to_members", "sharing_to_agents_enabled",
                "sharing_to_departments_enabled", "apps_every_release_waits"):
        val = getattr(req, key)
        if val is not None:
            await asyncio.to_thread(task_store.set_platform_setting, key, "1" if val else "0")
    if req.sharing_max_expiry_days is not None:
        raw = req.sharing_max_expiry_days.strip()
        if raw and (not raw.isdigit() or not 1 <= int(raw) <= 3650):
            raise HTTPException(status_code=400,
                                detail="The longest a share may last is 1 to 3650 days, or empty for no limit.")
        await asyncio.to_thread(task_store.set_platform_setting, "sharing_max_expiry_days", raw)
    if req.remote_fallback_user_override is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting,
            "remote_fallback_user_override",
            "1" if req.remote_fallback_user_override else "0",
        )
    if req.remote_fallback_agent_default is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting,
            "remote_fallback_agent_default",
            "1" if req.remote_fallback_agent_default else "0",
        )
    if req.session_retention_enabled is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting,
            "session_retention_enabled",
            "1" if req.session_retention_enabled else "0",
        )
    await _save_working_files(req.working_files_retention_enabled, working_days)
    if archive_days is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting, "offboarded_retention_days", str(archive_days))
    if notebook_bytes is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting, notebook_entries.INLINE_BYTES_SETTING,
            str(notebook_bytes))
    if req.offboarded_retention_enabled is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting, "offboarded_retention_enabled",
            "1" if req.offboarded_retention_enabled else "0")
    if req.mcp_auto_update_enabled is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting,
            "mcp_auto_update_enabled",
            "1" if req.mcp_auto_update_enabled else "0",
        )
    if req.community_apps_auto_update_enabled is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting, "community_apps_auto_update_enabled",
            "1" if req.community_apps_auto_update_enabled else "0")
    await _save_weekly_switches(req)
    if session_days is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting,
            "session_retention_days", str(session_days),
        )
    # Storage quotas — non-negative integers; 0 = unlimited. On any change,
    # re-apply the limits to live XFS projects so a new cap takes effect at once
    # (kernel tier); the soft-tier monitor picks it up on its next sweep anyway.
    for _key, _limit in quotas.items():
        await asyncio.to_thread(task_store.set_platform_setting, _key, str(_limit))
    if quotas:
        from services.infra import quota_monitor, storage_quota
        spawn(asyncio.to_thread(storage_quota.reapply_all_limits),
              name="reapply_all_limits", owner="platform")
        # Re-evaluate thresholds on the next sweep (~60s) instead of waiting out
        # the monitor's throttle, so a limit change surfaces warnings promptly.
        quota_monitor.request_recheck()
    # SMTP settings
    from services.notifications.smtp import save_smtp_config as _save_smtp
    smtp_fields = {
        "smtp_host": req.smtp_host, "smtp_port": req.smtp_port,
        "smtp_user": req.smtp_user, "smtp_from": req.smtp_from,
        "smtp_tls": req.smtp_tls,
    }
    if any(v is not None for v in smtp_fields.values()) or req.smtp_password is not None:
        await asyncio.to_thread(
            _save_smtp,
            req.smtp_host or "", req.smtp_port or "587", req.smtp_user or "",
            req.smtp_password, req.smtp_from or "", req.smtp_tls or "true",
        )
    # Cloudflare Turnstile (secret stored encrypted; ignored when env-managed)
    if req.turnstile_site_key is not None or req.turnstile_secret_key is not None:
        from services.infra import turnstile
        await asyncio.to_thread(turnstile.save_keys, req.turnstile_site_key, req.turnstile_secret_key)
    # (License is set via POST /v1/admin/license — not here.)
    # Password policy
    if req.password_min_score is not None:
        await asyncio.to_thread(task_store.set_platform_setting, "password_min_score", req.password_min_score)
    if req.password_min_length is not None:
        await asyncio.to_thread(task_store.set_platform_setting, "password_min_length", req.password_min_length)
    if req.require_2fa is not None:
        await asyncio.to_thread(
            task_store.set_platform_setting,
            "require_2fa", "1" if req.require_2fa else "0",
        )
        # The gate's policy-off cache must not delay what was just turned on.
        from auth.providers import clear_auth_gate_caches
        clear_auth_gate_caches()
    if req.passkey_login_mode is not None:
        if req.passkey_login_mode not in ("passwordless", "second_factor"):
            raise HTTPException(status_code=400, detail="This way to sign in with a passkey is not known.")
        await asyncio.to_thread(
            task_store.set_platform_setting,
            "passkey_login_mode", req.passkey_login_mode,
        )
    logger.info("Admin %s updated platform settings", mask_email(u.email))
    return {"status": "updated"}


@router.post("/v1/admin/license")
async def set_license(
    req: LicenseKeyRequest,
    request: Request,
    user: UserContext | None = Depends(get_current_user),
):
    """Set (or clear) the platform license key + activate it. Admin only.

    Persists the key, then — for a ``subscription``/``lifetime`` key on a
    connected install — binds it to this install via the relay. A key
    change/clear releases the previous binding first. Returns the recomputed
    status + a message (e.g. activation_limit_reached guidance). The license is
    set ONLY here, not via the platform-settings PUT. On a hosted install an
    admin is refused, and OtoDock's controller pushes the licence here with
    its own key (``license_push``).
    """
    if config.OTODOCK_CLOUD and license_push.presented(request):
        return await license_push.push(request, req.license_key)
    u = require_admin(user)
    _refuse_on_the_cloud()
    from auth import license as L
    from services.billing import relay_client

    new_key = (req.license_key or "").strip()
    old_key = await asyncio.to_thread(get_license_key)

    if old_key and old_key != new_key:
        # Key changed/cleared → free the old binding + drop cached activation.
        try:
            await relay_client.deactivate_license(old_key)
        except Exception as exc:  # noqa: BLE001  # releasing the old key on the relay, the binding is cleared locally
            # Best-effort — relay may be unbuilt/unreachable; binding is cleared locally.
            logger.debug("License deactivation for the old key failed: %s", exc)
        for k in ("license_activation_receipt", "license_check_status",
                  "license_last_ok_at", "license_last_check_at"):
            await asyncio.to_thread(task_store.set_platform_setting, k, "")

    await asyncio.to_thread(set_license_key, new_key)

    message = ""
    if new_key:
        lic = await asyncio.to_thread(L.validate_license_key, new_key)
        if lic is None:
            message = "Invalid or unverifiable license key."
        elif (lic.lifetime or lic.license_mode == "subscription") and await run_db(relay_client.is_available):
            await asyncio.to_thread(task_store.set_platform_setting, "license_last_check_at", _license_now_iso())
            try:
                receipt = await relay_client.activate_license(new_key)
                if isinstance(receipt, str) and receipt:
                    await asyncio.to_thread(task_store.set_platform_setting, "license_activation_receipt", receipt)
                await asyncio.to_thread(task_store.set_platform_setting, "license_check_status", "active")
                await asyncio.to_thread(task_store.set_platform_setting, "license_last_ok_at", _license_now_iso())
            except relay_client.RelayError as e:
                message = relay_client.relay_error_message(e.code)
            except relay_client.RelayNotConfigured:
                message = "Saved. The license activates once OtoDock can be reached."
            except Exception:
                logger.exception("License activation failed")
                message = "Saved. Activation failed, and it will try again by itself."

    lic_now = await asyncio.to_thread(get_current_license)
    logger.info("Admin %s updated the platform license", mask_email(u.email))
    return {"message": message, "status": lic_now.status,
            "activation_state": lic_now.activation_state}


@router.get("/v1/admin/license")
async def get_license_in_force(request: Request):
    """The licence in force, for OtoDock's controller on a hosted install
    (``license_push.read``). A self-hosted install answers as for a route
    it does not have."""
    if not config.OTODOCK_CLOUD:
        raise HTTPException(status_code=404, detail="Not found")
    return await license_push.read(request)


@router.post("/v1/admin/license/deactivate")
async def deactivate_license_binding(
    user: UserContext | None = Depends(get_current_user),
):
    """Release this install's license binding ("Move license"). Admin only.

    Best-effort relay call + clears the cached activation; the key itself stays
    so the admin can re-activate here or move it to another install. Refused
    on a hosted install.
    """
    u = require_admin(user)
    _refuse_on_the_cloud()
    from services.billing import relay_client
    key = await asyncio.to_thread(get_license_key)
    if key:
        try:
            await relay_client.deactivate_license(key)
        except Exception as exc:  # noqa: BLE001  # releasing the binding on the relay, the cached activation clears
            # Best-effort — the cached activation is cleared regardless.
            logger.debug("License deactivation failed: %s", exc)
    for k in ("license_activation_receipt", "license_check_status",
              "license_last_ok_at", "license_last_check_at"):
        await asyncio.to_thread(task_store.set_platform_setting, k, "")
    lic_now = await asyncio.to_thread(get_current_license)
    logger.info("Admin %s deactivated the platform license binding", mask_email(u.email))
    return {"status": lic_now.status, "activation_state": lic_now.activation_state}


@router.post("/v1/admin/license/recheck")
async def recheck_license(
    user: UserContext | None = Depends(get_current_user),
):
    """Force an immediate liveness re-check (same path + lock as the worker).
    Refused on a hosted install."""
    require_admin(user)
    _refuse_on_the_cloud()
    from services.billing import license_check_worker
    try:
        await license_check_worker._do_check_under_lock(force=True)
    except Exception:
        logger.exception("Manual license re-check failed (fail-open)")
    lic_now = await asyncio.to_thread(get_current_license)
    return {"status": lic_now.status, "activation_state": lic_now.activation_state}


@router.get("/v1/admin/forwarding-warnings")
async def get_forwarding_warnings(user: UserContext | None = Depends(get_current_user)):
    """The reverse-proxy misconfigurations an admin should fix
    (``lan_check.forwarding_warnings``) for the dashboard's admin banner.
    On the OtoDock cloud the operator owns the edge: none."""
    require_admin(user)
    return {"warnings": [] if config.OTODOCK_CLOUD else lan_check.forwarding_warnings()}


@router.get("/v1/admin/concurrency-stats")
async def get_concurrency_stats(user: UserContext | None = Depends(get_current_user)):
    """Get live session concurrency counters. Admin only."""
    require_admin(user)
    from core.concurrency import get_stats
    return get_stats()


@router.post("/v1/admin/smtp/test")
async def admin_test_smtp(
    req: SmtpTestRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Test SMTP connection. Admin only; refused on a hosted install, where
    OtoDock cloud manages the mail server."""
    require_admin(user)
    _common.refuse_cloud_managed()
    from services.notifications.smtp import test_smtp_connection
    success, message = await asyncio.to_thread(
        test_smtp_connection, req.host, req.port, req.user,
        req.password, req.tls, req.test_email,
    )
    return {"success": success, "message": message}


# --- the release notice and the release dialog -------------------------------


@router.get("/v1/admin/release-notice")
async def get_release_notice(user: UserContext | None = Depends(get_current_user)):
    """The running version, the latest release the daily check found and
    whether it is newer, for the admin banner and the OtoDock tab."""
    require_admin(user)
    from services.infra import release_check
    return await run_db(release_check.notice)


@router.post("/v1/admin/release-check")
async def run_release_check(user: UserContext | None = Depends(get_current_user)):
    """Check now (a 60-second cooldown answers the stored state)."""
    require_admin(user)
    from services.infra import release_check
    return await release_check.check_now(force=True)


@router.get("/v1/users/me/release-card")
async def get_release_card(user: UserContext | None = Depends(get_current_user)):
    """Whether this person is eligible to be told the install changed release
    (the dialog's rule); the dashboard draws the cards from its bundled
    highlights file and decides a member's show by it."""
    u = require_auth(user)
    if u.is_api_key:
        raise HTTPException(403, "Dashboard only")
    from services.infra import release_notes
    return await run_db(release_notes.card_for_user, u.sub, u.role)


@router.post("/v1/users/me/release-card/seen")
async def mark_release_card_seen(
    req: ReleaseSeenRequest | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """The person has seen (or need not see) a version's dialog: the one it
    showed when it parses and is not newer than the running version (a dialog
    left open across an upgrade must not mark the new version seen), else the
    running version."""
    u = require_auth(user)
    if u.is_api_key:
        raise HTTPException(403, "Dashboard only")
    from storage.prefs import user_ui_prefs_store
    from storage.schema import parse_version
    running = config.PINNED_OTODOCK_VERSION
    shown = (req.version if req else "").strip()
    shown_v, running_v = parse_version(shown), parse_version(running)
    version = shown if shown_v is not None and running_v is not None and shown_v <= running_v else running
    await run_db(user_ui_prefs_store.mark_release_seen, u.sub, version)
    return {"status": "ok", "seen": version}

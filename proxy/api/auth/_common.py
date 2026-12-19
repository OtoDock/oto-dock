"""Shared helper for the core-auth API modules."""

from fastapi import HTTPException

import config
from storage import database as task_store

# A setting or an admin action OtoDock cloud manages on a hosted install.
CLOUD_MANAGED_SENTENCE = "OtoDock cloud manages this setting."


def refuse_cloud_managed() -> None:
    """403 on a hosted install: the action belongs to a setting OtoDock cloud
    manages (``config.CLOUD_MANAGED_KEYS``), hidden by the dashboard there."""
    if config.OTODOCK_CLOUD:
        raise HTTPException(status_code=403, detail=CLOUD_MANAGED_SENTENCE)

# The apps' store review ask: on unless an admin turns it off, and the days
# between the first ask and the second (the dashboard's hooks/storeReview).
STORE_REVIEW_DAYS_DEFAULT = 90
STORE_REVIEW_DAYS_MIN = 30
STORE_REVIEW_DAYS_MAX = 730


def store_review_days_from(raw: str | None) -> int:
    """The stored days between the two asks: the default when unset or
    unreadable, kept inside the range."""
    try:
        days = int(str(raw or "").strip())
    except ValueError:
        return STORE_REVIEW_DAYS_DEFAULT
    return min(max(days, STORE_REVIEW_DAYS_MIN), STORE_REVIEW_DAYS_MAX)


def build_feature_flags() -> dict:
    """User-facing feature flags, shipped on EVERY user payload.

    Must ride every response that the dashboard stores as its user object
    (local login, 2FA, passkey, OAuth callback, admin-create, /auth/me):
    the dashboard's gates fail open on a MISSING key (`!== false`), so a
    payload without flags un-hides staged features until the next /auth/me
    refetch — the Remote Machines tab appeared after a fresh login on
    builds that ship without the satellite source (1.3.0 public cut)."""
    from core import execution_mode
    from ws.satellite import satellite_source_available
    allow_user_paired = task_store.get_platform_setting(
        "allow_user_paired_machines",
    )
    import config
    return {
        "allow_user_paired_machines": (allow_user_paired or "") != "0",
        "remote_machines_available": satellite_source_available(),
        # Mirrors the global interactive kill-switch so the dashboard hides
        # the interactive-terminal toggles when sessions always run headless.
        "interactive_terminal_enabled": execution_mode.is_interactive_enabled(),
        # Operator-tunable size caps (OTODOCK_MAX_FILE_MB / RECOVER_BIN_MAX_MB)
        # so upload pickers and delete warnings reflect THIS install's limits;
        # the client falls back to the shipped defaults when absent.
        "upload_max_bytes": config.MAX_UPLOAD_SIZE_BYTES,
        "recover_bin_max_bytes": config.RECOVER_BIN_MAX_BYTES,
        # Whether and how often the apps ask for a store review (admin
        # settings, read by every person's dashboard).
        "store_review_enabled": task_store.get_platform_setting("store_review_enabled") != "0",
        "store_review_days": store_review_days_from(
            task_store.get_platform_setting("store_review_days"),
        ),
    }


def _build_user_response(user_row: dict, agents: list[str] | None = None,
                         agent_roles: dict | None = None) -> dict:
    """Build the standard user response dict."""
    sub = user_row["sub"]
    if agents is None:
        agents = task_store.get_user_agents(sub)
    if agent_roles is None:
        agent_roles = task_store.get_user_agent_roles(sub)
    default_agent = task_store.get_user_default_agent(sub) or ""
    return {
        "sub": sub,
        "email": user_row["email"],
        "name": user_row["name"],
        "role": user_row["role"],
        "agents": agents,
        "default_agent": default_agent,
        "display_name": user_row.get("display_name", ""),
        "agent_roles": agent_roles,
        "auth_provider": user_row.get("auth_provider", "local"),
        "totp_enabled": bool(user_row.get("totp_enabled")),
        "is_owner": bool(user_row.get("is_owner")),
        "must_change_password": bool(user_row.get("must_change_password")),
        "feature_flags": build_feature_flags(),
    }


def user_payload(user_row: dict) -> dict:
    """The user object every login answers with: ``_build_user_response``
    plus the forced password change and 2FA enrolment from the one gate rule
    (``auth.providers.auth_gate``), so the login, ``/auth/me``, the server's
    refusals and the dashboard socket can never disagree. Synchronous: call
    it on the DB executor."""
    from auth.providers import GATE_CHANGE_PASSWORD, GATE_ENROLL_2FA, auth_gate
    data = _build_user_response(user_row)
    gate = auth_gate(user_row)
    data["must_change_password"] = gate == GATE_CHANGE_PASSWORD
    data["must_enroll_2fa"] = gate == GATE_ENROLL_2FA
    return data

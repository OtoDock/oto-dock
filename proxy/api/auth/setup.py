"""Setup wizard endpoint — creates the first admin user on fresh install."""

import asyncio
import logging
from typing import cast

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from psycopg.errors import LockNotAvailable
from pydantic import BaseModel

import config as app_config
from auth.password import HashBusy, check_password_strength_async, hash_password_async
from auth.providers import apply_session_cookie, create_session_jwt
from storage import database as task_store

logger = logging.getLogger("otodock")
router = APIRouter()

_SETUP_DONE = "Setup already completed"
CLOUD_SETS_UP = "OtoDock cloud sets up this OtoDock."


class SetupRequest(BaseModel):
    email: str
    password: str
    display_name: str
    origin: str = ""  # window.location.origin — first-run DASHBOARD_PUBLIC_URL capture


async def finish_first_owner(sub: str) -> None:
    """The first owner's agents: the Personal Assistant from the catalog and
    the default agents. Run by the setup and, on a hosted install, by the
    owner's first sign-in (``hosted_sign_in``)."""
    # Auto-install the Personal Assistant from the community catalog as the
    # new owner's agent. Runs WITH the admin's identity + admin role so the
    # install pipeline's admin branch (services/community/community_agent_installer.py)
    # auto-installs/enables every required MCP inline — no admin-
    # approval requests, no permission prompts. The admin lands on the
    # dashboard with the assistant ready to chat.
    #
    # Network failure (offline / GitHub unreachable) is non-fatal: the admin
    # can install it manually via Browse Community Agents later.
    #
    # ``consent_all``: the platform's own default template is installed
    # with the consent a dialog would carry — the admin is creating the
    # platform and the template is the platform's choice, as bundling it
    # was; the owner-only rule
    # still applies to every copy.
    try:
        from services.community import community_agent_installer
        result = await community_agent_installer.install_from_catalog(
            template_slug="personal-assistant",
            target_slug="personal-assistant",
            installer_user_sub=sub,
            installer_role="admin",
            consent_all=True,
        )
        logger.info(
            "Setup wizard: Personal Assistant installed for new owner: %s",
            {k: v for k, v in result.items() if k != "agent"},
        )
    except Exception:
        logger.exception(
            "Setup wizard: Personal Assistant catalog install failed (non-fatal)"
        )

    # Walk the default-for-new-users agents and attach the new
    # admin as the manifest-declared role. PA-lite (just installed above)
    # declares ``role: viewer`` — but admin is already the manager via
    # _assign_installer_as_manager, so the ON CONFLICT branch keeps the
    # higher role. No-op if install failed: there are simply no defaults
    # to walk. Always marks the user default_agents_assigned=TRUE so future
    # OIDC re-logins skip the pass.
    from services.community import default_agent_assigner
    await asyncio.to_thread(default_agent_assigner.assign_default_agents, sub)


def _not_on_a_hosted_install() -> None:
    """OtoDock cloud makes a hosted install's owner at the owner's first
    sign-in: the setup is refused whatever the request carries."""
    if app_config.OTODOCK_CLOUD:
        raise HTTPException(status_code=403, detail=CLOUD_SETS_UP)


@router.post("/auth/setup", dependencies=[Depends(_not_on_a_hosted_install)])
async def setup_first_user(req: SetupRequest):
    """Create the first admin user. Only works when no users exist.

    This is the setup wizard endpoint — called once on fresh install.
    After the first user is created, this endpoint returns 403.
    """
    # Guard: only when no users exist (read again before the insert).
    user_count = await asyncio.to_thread(task_store.count_users)
    if user_count > 0:
        raise HTTPException(status_code=403, detail=_SETUP_DONE)

    email = req.email.strip().lower()
    if not email or "@" not in email:
        raise HTTPException(status_code=400, detail="Valid email required")

    display_name = req.display_name.strip()
    if not display_name:
        raise HTTPException(status_code=400, detail="Display name required")

    # Password strength check
    ok, msg, _ = await check_password_strength_async(req.password)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)

    try:
        pw_hash = await hash_password_async(req.password)
    except HashBusy as exc:
        raise HTTPException(status_code=503, detail="Busy. Try again in a few seconds.",
                            headers={"Retry-After": "5"}) from exc

    # The strength check and the hash ran for hundreds of milliseconds after
    # the first count: the store counts again and inserts in one locked
    # transaction, so two setups make one owner and a person who signed in
    # meanwhile (a first SSO login) ends the setup.
    try:
        sub = await asyncio.to_thread(task_store.create_first_owner, email, display_name, pw_hash)
    except LockNotAvailable as exc:
        raise HTTPException(status_code=503, detail="Busy. Try again in a few seconds.",
                            headers={"Retry-After": "5"}) from exc
    if sub is None:
        raise HTTPException(status_code=403, detail=_SETUP_DONE)

    user = await asyncio.to_thread(task_store.get_user, sub)
    if not user:
        raise HTTPException(status_code=500, detail="Failed to create user")

    await finish_first_owner(sub)

    # Re-fetch user data after agent install, and the session length the
    # cookie and its token both take (one settings read, off the loop).
    def _user_and_hours() -> tuple[dict | None, int]:
        return task_store.get_user(sub), app_config.get_jwt_expiry_hours()

    # The owner row this route created and read above (an owner is never deleted).
    user, hours = cast("tuple[dict, int]", await asyncio.to_thread(_user_and_hours))

    # Build response
    user_data = {
        "sub": sub, "email": email, "name": display_name,
        "role": "admin", "agents": user.get("agents", []),
        "default_agent": (user.get("agents") or [""])[0] if user.get("agents") else "",
        "display_name": display_name, "agent_roles": user.get("agent_roles", {}),
        "auth_provider": "local", "totp_enabled": False,
        "is_owner": True, "must_change_password": False,
    }

    # First-run DASHBOARD_PUBLIC_URL capture: the wizard runs on the TRUE
    # origin the admin browses from, and document preview (Collabora) only
    # works on the ONE configured origin. Never overwrites an explicit value.
    dashboard_url_captured = False
    if req.origin:
        try:
            dashboard_url_captured = await asyncio.to_thread(
                app_config.capture_dashboard_public_url, req.origin,
            )
            if dashboard_url_captured:
                logger.info(
                    "Setup wizard: captured DASHBOARD_PUBLIC_URL=%s",
                    req.origin.strip().rstrip("/"),
                )
        except Exception:
            logger.exception("Setup wizard: origin capture failed (non-fatal)")

    token = create_session_jwt(sub, email, display_name, "admin", auth_provider="local",
                               expiry_hours=hours)
    response = JSONResponse(content={
        "user": user_data,
        "dashboard_url_captured": dashboard_url_captured,
    })
    apply_session_cookie(response, token, expiry_hours=hours)
    logger.info("Setup wizard: created owner admin %s", email)
    return response

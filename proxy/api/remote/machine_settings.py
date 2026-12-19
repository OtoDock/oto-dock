"""A paired machine's settings, set by an admin or its owner: auto-update, full
filesystem access, all roles, the session ceiling, device grants and the browser (mode,
token, unattended, profile); and the push of a changed policy to the machine.
Routes on the remote machines router, registered where ``remote_machines`` imports them."""

import logging
import re

from fastapi import Depends, HTTPException

from api.remote.machine_requests import (
    AutoUpdateToggleRequest,
    SetAllowFullFsRequest,
    SetAllRolesRequest,
    SetBrowserModeRequest,
    SetBrowserProfileRequest,
    SetBrowserTokenRequest,
    SetBrowserUnattendedRequest,
    SetDeviceGrantsRequest,
    SetMaxSessionsRequest,
)
from api.remote.machine_rows import _refuse_compute_row
from api.remote.machines_router import router
from auth.providers import (
    UserContext,
    get_current_user,
    require_admin,
    require_human,
)
from core import placement
from services.remote import tools_ahead
from storage import remote_store
from storage.pg import run_db

logger = logging.getLogger("otodock.remote-machines")


def own_machine(machine_id: str, u: UserContext, *, platform: str) -> dict:
    """The machine ``machine_id`` when it is ``u``'s own: paired as a person's
    machine (its ``pairing_scope``) and registered by ``u``. The one check of
    every route a person uses to change or remove their own machine, an admin
    included: an admin reaches any other machine through the admin routes.
    ``platform`` is the route's sentence for a platform machine. Reads the
    store: call it inside a ``run_db`` job."""
    machine = remote_store.get_remote_machine(machine_id)
    if not machine:
        raise HTTPException(status_code=404, detail="Machine not found")
    _refuse_compute_row(machine)
    if machine.get("pairing_scope") != placement.PAIRING_USER:
        raise HTTPException(status_code=403, detail=platform)
    if machine["registered_by"] != u.sub:
        raise HTTPException(status_code=403, detail="Not your machine")
    return machine


@router.put("/v1/admin/remote-machines/{machine_id}/auto-update")
async def set_machine_auto_update(
    machine_id: str,
    body: AutoUpdateToggleRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Toggle the per-machine auto-update policy. When False, the proxy
    rejects version-mismatched satellites instead of pushing the new
    tarball — admin must click "Update now" to trigger the push.
    """
    require_admin(user)

    def _job() -> dict | None:
        machine = remote_store.get_remote_machine(machine_id)
        if machine:
            remote_store.set_auto_update_enabled(machine_id, body.enabled)
        return machine

    if not await run_db(_job):
        raise HTTPException(status_code=404, detail="Machine not found")
    return {"ok": True, "auto_update_enabled": body.enabled}


# --- per-machine allow_full_fs toggle ---

@router.put("/v1/admin/remote-machines/{machine_id}/allow-full-fs")
async def admin_set_allow_full_fs(
    machine_id: str,
    body: SetAllowFullFsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Toggle the per-machine filesystem-access policy (admin scope).

    When ``True``, the path framework admits any path the
    satellite-user's OS account can reach. When ``False``, only the
    agent tree plus the OS user's home directory are admitted.

    Admin can flip this on ANY machine (admin-paired AND user-paired)
    via the admin Remote Machines page. The user can flip it on their
    OWN machines via the user endpoint.

    Defense-in-depth: when the satellite is online, push a
    ``policy_update`` WS message so its local copy refreshes
    immediately. Without this the satellite would keep the stale
    policy until the next reconnect.
    """
    require_admin(user)

    def _job() -> dict | None:
        machine = remote_store.get_remote_machine(machine_id)
        if machine:
            remote_store.set_allow_full_fs(machine_id, body.enabled)
        return machine

    if not await run_db(_job):
        raise HTTPException(status_code=404, detail="Machine not found")
    await _push_policy_update(machine_id)
    return {"ok": True, "allow_full_fs": body.enabled}


# --- every role of an admin machine's agents (admin scope) ---

@router.put("/v1/admin/remote-machines/{machine_id}/all-roles")
async def admin_set_all_roles(
    machine_id: str,
    body: SetAllRolesRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Whether every role of the agents whose default place is this ADMIN
    machine runs there (``{enabled}``); off, a role below the owner tier runs
    in the platform's place, on its compute machines, and the sessions there
    that the guard now refuses stop at once
    (``machine_sessions.every_role_switched_off``). A personal machine is its
    owner's (403)."""
    u = require_admin(user)

    def _job() -> dict:
        machine = remote_store.get_remote_machine(machine_id)
        if not machine:
            raise HTTPException(status_code=404, detail="Machine not found")
        _refuse_compute_row(machine)
        if not placement.machine_is_admin_paired(machine):
            raise HTTPException(status_code=403, detail=(
                "This setting is for the machines an admin paired for the platform. "
                "A person's own computer runs only their chats."))
        remote_store.set_all_roles_run_here(machine_id, body.enabled)
        logger.info("Every role of its agents runs on %s: %s (by %s)", machine_id[:8],
                    "on" if body.enabled else "off", (u.sub or "")[:16])
        return {"ok": True, "all_roles_run_here": bool(body.enabled)}

    out = await run_db(_job)
    if not body.enabled:
        from services.remote import machine_sessions
        await machine_sessions.every_role_switched_off(machine_id)
    return out


# --- per-machine concurrent-session override (admin scope) ---

@router.put("/v1/admin/remote-machines/{machine_id}/max-sessions")
async def admin_set_max_sessions(
    machine_id: str,
    body: SetMaxSessionsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Set the proxy-side concurrent-session override for a satellite.

    ``max_sessions = None`` (empty input) clears the override so the
    satellite's own recommendation is used. The proxy soft pre-check
    (``machine_at_capacity``) honors this; the satellite hard-caps at its
    physical max on its own, so no push is needed.
    """
    require_admin(user)
    from storage.pg import run_db
    machine = await run_db(remote_store.get_remote_machine, machine_id)
    if not machine:
        raise HTTPException(status_code=404, detail="Machine not found")
    value = body.max_sessions
    if value is not None and value < 1:
        raise HTTPException(status_code=422, detail="The most sessions at once is 1 or more, or empty for no limit.")
    await run_db(remote_store.set_remote_machine_max_sessions, machine_id, value)
    # Refresh the per-connection cache the capacity pre-check reads (it never
    # touches the DB on the loop); a no-op for an offline machine, whose next
    # register() re-reads the row.
    from core.remote.satellite_connection import get_connection_manager
    get_connection_manager().note_max_sessions(machine_id, value)
    return {"ok": True, "max_sessions": value}


@router.put("/v1/users/me/remote-machines/{machine_id}/allow-full-fs")
async def user_set_allow_full_fs(
    machine_id: str,
    body: SetAllowFullFsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """User-scoped toggle. Owner-only — only the user who paired the
    machine can flip its filesystem-access policy. Admin-paired
    machines (the user is not the registering admin) reject with 403.
    """
    u = require_human(user)

    # The ownership gates sit between the read and the write, so they run
    # in the job; an HTTPException raised there reaches the client unchanged.
    def _job() -> None:
        own_machine(machine_id, u, platform=(
            "An admin paired this machine for the platform. Ask an admin to change "
            "this setting in Admin, Remote Machines."))
        remote_store.set_allow_full_fs(machine_id, body.enabled)

    await run_db(_job)
    await _push_policy_update(machine_id)
    return {"ok": True, "allow_full_fs": body.enabled}


# --- Per-machine device-control consent ---

def _validate_device_grants(grants: list[str]) -> list[str]:
    """Validate + normalize device-control grant keys against the canonical
    capability set (``computer`` / ``browser`` / ``app``). Raises 422 on an
    unknown key; returns the de-duplicated, sorted list."""
    from services.mcp import mcp_registry
    valid = mcp_registry.DEVICE_CAPABILITIES
    cleaned = sorted({str(g) for g in (grants or [])})
    invalid = [g for g in cleaned if g not in valid]
    if invalid:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown device capabilities: {invalid}. Valid: {sorted(valid)}",
        )
    return cleaned


@router.put("/v1/admin/remote-machines/{machine_id}/device-grants")
async def admin_set_device_grants(
    machine_id: str,
    body: SetDeviceGrantsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Set the per-machine device-control consent set (admin scope).

    ``grants`` lists the capabilities (``computer`` / ``browser`` / ``app``)
    device-local MCPs may use on this satellite; empty = block all. Device
    control is strictly more powerful than allow_full_fs (it can drive sudo
    prompts, a browser with saved cards), so it defaults closed and is granted
    only here or via the owner endpoint.

    Admin can set this on ANY machine (admin-paired AND user-paired). Pushes a
    ``policy_update`` so a connected satellite + warm sessions refresh live.
    """
    require_admin(user)

    def _job() -> list[str] | None:
        if not remote_store.get_remote_machine(machine_id):
            return None
        grants = _validate_device_grants(body.grants)
        remote_store.set_device_grants(machine_id, grants)
        return grants

    grants = await run_db(_job)
    if grants is None:
        raise HTTPException(status_code=404, detail="Machine not found")
    await _push_policy_update(machine_id)
    return {"ok": True, "device_grants": grants}


@router.put("/v1/users/me/remote-machines/{machine_id}/device-grants")
async def user_set_device_grants(
    machine_id: str,
    body: SetDeviceGrantsRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Owner-scoped device-control consent. Owner-only — only the user who
    paired the machine can grant device capabilities on it. Admin-paired
    machines reject with 403 (ask an admin). This is the consent gate that
    stops an admin reaching a user's PRIVATE laptop with device control.
    """
    u = require_human(user)

    def _job() -> list[str]:
        own_machine(machine_id, u, platform=(
            "An admin paired this machine for the platform. Ask an admin to set "
            "what agents may control on it, in Admin, Remote Machines."))
        grants = _validate_device_grants(body.grants)
        remote_store.set_device_grants(machine_id, grants)
        return grants

    grants = await run_db(_job)
    await _push_policy_update(machine_id)
    return {"ok": True, "device_grants": grants}


# --- Own-browser mode (browser-control) ---
#
# Per-machine opt-in that points the browser-control MCP at the machine
# user's signed-in browser (Playwright Extension) instead of the dedicated
# per-agent profile. Same consent register as the device grants: only the
# role that owns the machine's consent may flip it (owner for user-paired,
# admin for admin-paired — an admin never reaches a user's personal browser).
# Changes apply at the next session warmup; running sessions keep the
# browser they were built with.

_BROWSER_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,256}$")


_BROWSER_TOKEN_PREFIX = "PLAYWRIGHT_MCP_EXTENSION_TOKEN="


def _validate_browser_mode(mode: str) -> str:
    if mode not in remote_store.BROWSER_MODES:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown browser mode {mode!r}. Valid: {list(remote_store.BROWSER_MODES)}",
        )
    return mode


def _normalize_browser_token(raw: str) -> str:
    """The extension's copy button copies the whole ``NAME=value`` line and
    people paste it quoted — accept all of that and keep only the token
    (32 random bytes, base64url without padding → 43 chars)."""
    tok = (raw or "").strip().strip("'\"").strip()
    if tok.upper().startswith(_BROWSER_TOKEN_PREFIX):
        tok = tok[len(_BROWSER_TOKEN_PREFIX):].strip().strip("'\"")
    if not _BROWSER_TOKEN_RE.match(tok):
        raise HTTPException(
            status_code=422,
            detail=(
                "That does not look like a Playwright Extension token. Open the "
                "extension's page from its toolbar icon, copy the token and paste it here."
            ),
        )
    return tok


# The four helpers below read or write the store: routes call them inside a
# ``run_db`` job, never on the loop.
def _browser_machine_for_admin(machine_id: str, user: UserContext | None) -> dict:
    require_admin(user)
    machine = remote_store.get_remote_machine(machine_id)
    if not machine:
        raise HTTPException(status_code=404, detail="Machine not found")
    _refuse_compute_row(machine)
    if machine.get("pairing_scope") == placement.PAIRING_USER:
        raise HTTPException(
            status_code=403,
            detail=(
                "Only the owner of this machine can change its browser mode. "
                "They do it in User Settings, Remote Machines."
            ),
        )
    return machine


def _browser_machine_for_owner(machine_id: str, user: UserContext | None) -> dict:
    return own_machine(machine_id, require_human(user), platform=(
        "An admin paired this machine for the platform. Ask an admin to "
        "change its browser mode in Admin, Remote Machines."))


def _apply_browser_mode(machine: dict, mode: str) -> dict:
    mode = _validate_browser_mode(mode)
    granted = placement.parse_device_grants(machine.get("device_grants"))
    if mode == "own" and "browser" not in granted:
        raise HTTPException(
            status_code=422, detail="Grant browser control on this machine first.",
        )
    remote_store.set_browser_mode(machine["id"], mode)
    return {
        "ok": True,
        "browser_mode": mode,
        # The token survives a mode switch (store rule) — the flag reports
        # what is stored, whichever mode is now selected.
        "browser_extension_token_set": bool(machine.get("browser_extension_token_set")),
    }


def _apply_browser_token(machine: dict, token: str | None) -> dict:
    if token is None:
        remote_store.set_browser_extension_token(machine["id"], None)
        return {"ok": True, "browser_extension_token_set": False}
    if remote_store._parse_browser_mode(machine.get("browser_mode")) != "own":
        raise HTTPException(
            status_code=422, detail="Turn on \"Use my own browser\" first.",
        )
    remote_store.set_browser_extension_token(
        machine["id"], _normalize_browser_token(token),
    )
    return {"ok": True, "browser_extension_token_set": True}


def _apply_browser_unattended(machine: dict, enabled: bool) -> dict:
    """Whether unattended sessions (tasks, calls, meetings) get the saved
    own-browser token; off, a session a person drives still does."""
    if enabled and remote_store._parse_browser_mode(machine.get("browser_mode")) != "own":
        raise HTTPException(
            status_code=422, detail="Turn on \"Use my own browser\" first.",
        )
    remote_store.set_browser_unattended(machine["id"], enabled)
    return {"ok": True, "browser_unattended": bool(enabled)}


def _apply_browser_profile(machine: dict, raw: str) -> dict:
    """The machine's ``Browser profile``: trimmed, one line, at most
    ``BROWSER_PROFILE_MAX`` characters; a name needs ``own`` (a clear does
    not)."""
    profile = (raw or "").strip()
    if len(profile) > remote_store.BROWSER_PROFILE_MAX or any(ord(c) < 32 or ord(c) == 127 for c in profile):
        raise HTTPException(status_code=422, detail=(
            f"A profile name fits on one line, {remote_store.BROWSER_PROFILE_MAX} characters at most."))
    if profile and remote_store._parse_browser_mode(machine.get("browser_mode")) != "own":
        raise HTTPException(status_code=422, detail="Turn on \"Use my own browser\" first.")
    remote_store.set_browser_profile(machine["id"], profile)
    return {"ok": True, "browser_profile": profile}


@router.put("/v1/admin/remote-machines/{machine_id}/browser-profile")
async def admin_set_browser_profile(
    machine_id: str,
    body: SetBrowserProfileRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """The ``Browser profile`` of an ADMIN-paired machine (``{profile}``)."""
    def _job() -> dict:
        return _apply_browser_profile(_browser_machine_for_admin(machine_id, user), body.profile)

    return await run_db(_job)


@router.put("/v1/users/me/remote-machines/{machine_id}/browser-profile")
async def user_set_browser_profile(
    machine_id: str,
    body: SetBrowserProfileRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Owner-scoped twin of the admin route."""
    def _job() -> dict:
        return _apply_browser_profile(_browser_machine_for_owner(machine_id, user), body.profile)

    return await run_db(_job)


@router.put("/v1/admin/remote-machines/{machine_id}/browser-mode")
async def admin_set_browser_mode(
    machine_id: str,
    body: SetBrowserModeRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Set the browser-control mode of an ADMIN-paired machine. Body:
    ``{mode: "dedicated" | "own"}``; ``own`` needs the ``browser`` grant
    (422). The stored extension token survives a switch back to ``dedicated``;
    it is only delivered while the mode is ``own``. User-paired machines reject
    with 403 (the owner decides)."""
    def _job() -> dict:
        return _apply_browser_mode(_browser_machine_for_admin(machine_id, user), body.mode)

    return await run_db(_job)


@router.put("/v1/admin/remote-machines/{machine_id}/browser-token")
async def admin_set_browser_token(
    machine_id: str,
    body: SetBrowserTokenRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Store the Playwright Extension token of an ADMIN-paired machine in
    ``own`` mode (422 otherwise). The value is encrypted at rest and never
    returned; ``browser_extension_token_set`` on the machine row says whether
    one is stored."""
    def _job() -> dict:
        return _apply_browser_token(_browser_machine_for_admin(machine_id, user), body.token)

    return await run_db(_job)


@router.delete("/v1/admin/remote-machines/{machine_id}/browser-token")
async def admin_clear_browser_token(
    machine_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Forget the stored extension token — sessions go back to asking for a
    click in the browser."""
    def _job() -> dict:
        return _apply_browser_token(_browser_machine_for_admin(machine_id, user), None)

    return await run_db(_job)


@router.put("/v1/admin/remote-machines/{machine_id}/browser-unattended")
async def admin_set_browser_unattended(
    machine_id: str,
    body: SetBrowserUnattendedRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Let unattended sessions on an ADMIN-paired machine use its saved
    own-browser token (``{enabled}``; turning it on needs ``own`` mode)."""
    def _job() -> dict:
        return _apply_browser_unattended(_browser_machine_for_admin(machine_id, user), body.enabled)

    return await run_db(_job)


@router.put("/v1/users/me/remote-machines/{machine_id}/browser-unattended")
async def user_set_browser_unattended(
    machine_id: str,
    body: SetBrowserUnattendedRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Owner-scoped twin of the admin route."""
    def _job() -> dict:
        return _apply_browser_unattended(_browser_machine_for_owner(machine_id, user), body.enabled)

    return await run_db(_job)


@router.put("/v1/users/me/remote-machines/{machine_id}/browser-mode")
async def user_set_browser_mode(
    machine_id: str,
    body: SetBrowserModeRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Owner-scoped browser-control mode (user-paired machines only; 403 for
    admin-paired and for anyone but the pairing user). Same body + rules as
    the admin route."""
    def _job() -> dict:
        return _apply_browser_mode(_browser_machine_for_owner(machine_id, user), body.mode)

    return await run_db(_job)


@router.put("/v1/users/me/remote-machines/{machine_id}/browser-token")
async def user_set_browser_token(
    machine_id: str,
    body: SetBrowserTokenRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Owner-scoped: store the extension token of the caller's own machine."""
    def _job() -> dict:
        return _apply_browser_token(_browser_machine_for_owner(machine_id, user), body.token)

    return await run_db(_job)


@router.delete("/v1/users/me/remote-machines/{machine_id}/browser-token")
async def user_clear_browser_token(
    machine_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Owner-scoped: forget the stored extension token."""
    def _job() -> dict:
        return _apply_browser_token(_browser_machine_for_owner(machine_id, user), None)

    return await run_db(_job)


async def _push_policy_update(machine_id: str) -> None:
    """Notify a connected satellite + refresh warm sessions when this machine's
    policy (``allow_full_fs`` and/or ``device_grants``) changes. Reads the
    CURRENT persisted values, so callers just persist (``set_allow_full_fs`` /
    ``set_device_grants``) then call this with the machine_id. A device grant
    changes the machine's tools: install ahead runs again.

    The satellite caches policy locally for defense-in-depth re-checks; without
    this push the local copy stays stale until the next WS reconnect (where it
    lands via the ``policy`` field of ``auth_result``). Send failures are
    swallowed — the state IS persisted, so the next reconnect picks it up.

    Also refreshes the PROXY-side cached SecurityContext of every warm session
    targeting this machine — that cache is the primary gate (Read/Write/Edit/
    Bash/MCP, plus the device-control auto-approve), baked at warmup and
    otherwise stale until re-warm.

    Only the row read leaves the loop; the session-state refresh and the
    send stay on it.
    """
    machine = await run_db(remote_store.get_remote_machine, machine_id) or {}
    tools_ahead.after_assignment(machine_id)
    allow_full_fs = bool(machine.get("allow_full_fs") or False)
    device_grants = sorted(placement.parse_device_grants(machine.get("device_grants")))
    try:
        from core.session import session_state
        n_fs = session_state.refresh_target_allow_full_fs(machine_id, allow_full_fs)
        n_dg = session_state.refresh_target_device_grants(machine_id, set(device_grants))
        if n_fs or n_dg:
            logger.info(
                "policy applied live on %s (allow_full_fs→%d session(s), device_grants→%d)",
                machine_id[:8], n_fs, n_dg,
            )
    except Exception:
        logger.exception("proxy-side policy refresh failed (non-fatal)")
    try:
        from core.remote.satellite_connection import get_connection_manager
        cm = get_connection_manager()
        conn = cm.get_connection(machine_id) if hasattr(cm, "get_connection") else None
        if conn is None and machine_id in getattr(cm, "_connections", {}):
            conn = cm._connections[machine_id]
        if conn is None:
            return
        await conn.enqueue_send({
            "type": "policy_update",
            "policy": {
                "allow_full_fs": allow_full_fs,
                "device_grants": device_grants,
            },
        })
    except Exception:
        logger.exception(
            "Failed to push policy_update to %s (non-fatal)",
            machine_id[:8] if machine_id else "?",
        )

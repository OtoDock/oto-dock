"""MCP Server management REST API.

Admin endpoints for an MCP's instances, delete, version checks and updates, and the zip
installs of MCPs and skills. The list and controls are in ``mcp_controls``, an agent's MCPs,
SSH hosts and skills, and the SSH keys, in ``agent_mcps``.
"""

import asyncio
import logging
import stat
from typing import TYPE_CHECKING

from fastapi import Depends, File, HTTPException, UploadFile
from pydantic import BaseModel, ConfigDict, Field

import config
from api.mcp.agent_mcps import (  # noqa: F401
    AgentMcpRequest,
    SkillUpdateRequest,
    delete_ssh_key,
    get_agent_mcps,
    get_agent_skills,
    get_agent_ssh_hosts,
    list_ssh_keys,
    set_agent_mcps,
    update_agent_skill,
    upload_ssh_key,
)
from api.mcp.mcp_controls import (  # noqa: F401
    HostedServiceModeRequest,
    McpConfigRequest,
    NetworkAccessRequest,
    _apply_network_access,
    _icon_flags,
    _recreate_if_running,
    _warm_catalog_icons,
    disable_mcp,
    docker_restart,
    docker_start,
    docker_status,
    docker_stop,
    enable_mcp,
    get_mcp_config,
    list_mcps,
    router,
    set_hosted_service_mode,
    set_mcp_config,
    set_mcp_tool_filter,
    set_network_access,
)
from auth.providers import UserContext, get_current_user, require_admin
from services.infra.path_confinement import PathOutsideRoot, normalize_rel_path
from services.mcp import (
    docker_manager,
    mcp_manifest_types as _mt,
    mcp_registry,
    tool_listing,
)
from storage.mcp import mcp_store

if TYPE_CHECKING:
    from services.oauth.account_release import Released

logger = logging.getLogger("otodock.mcp-api")


# ---------------------------------------------------------------------------
# MCP Instance Management (generalized per-instance, per-agent config)
# ---------------------------------------------------------------------------


class McpInstanceRequest(BaseModel):
    instance_name: str
    field_values: dict[str, str] = {}
    agents: list[str] = []
    # When True, this instance authorizes ALL current and future agents (in
    # addition to any explicit names in `agents`). Used for shared resources
    # like a platform-wide Google Maps API key. Per the precedence rule in
    # mcp_store.get_instance_for_agent_env_delivery, explicit assignment in
    # `agents` still takes precedence at runtime — `assigned_to_all` is the
    # catch-all fallback.
    assigned_to_all: bool = False
    # 'self_managed' (inject field_values) | 'hosted' (route through
    # the OtoDock relay). Admin-created instances default to self_managed —
    # they bring their own key. `managed_by` is server-set (never client-set):
    # 'admin' for these, 'system' only for the startup auto-instance pass.
    hosted_mode: str = "self_managed"


@router.get("/v1/admin/mcps/{name}/instances")
async def list_mcp_instances(name: str, user: UserContext = Depends(get_current_user)):
    """List all instances for an MCP with field schema."""
    require_admin(user)
    manifest = mcp_registry.get_manifest(name)
    if not manifest or not manifest.instances:
        raise HTTPException(400, f"MCP '{name}' does not use instances")

    instances = await asyncio.to_thread(mcp_store.get_mcp_instances, name)

    # Strip secret field values from response (return configured status only),
    # and every field the manifest does not declare: one a newer version dropped
    # may hold a secret, and the form sends back what it was given.
    secret_keys = {f.key for f in manifest.instances.fields if f.secret}
    declared = {f.key for f in manifest.instances.fields}
    for inst in instances:
        inst["field_values"] = {
            k: v for k, v in (inst.get("field_values") or {}).items() if k in declared
        }
        configured_keys = []
        for k in secret_keys:
            if inst.get("field_values", {}).get(k):
                configured_keys.append(k)
                inst["field_values"][k] = ""
        if configured_keys:
            inst["configured_keys"] = configured_keys

    return {
        "instances": instances,
        "fields": [
            {
                "key": f.key, "label": f.label, "input_type": f.input_type,
                "default": f.default, "required": f.required, "secret": f.secret,
            }
            for f in manifest.instances.fields
        ],
        "delivery": manifest.instances.delivery,
        "max_instances": manifest.instances.max_instances,
    }


async def _retry_install_failed_for_instance(
    name: str, agents: list[str], assigned_to_all: bool, admin_sub: str,
) -> list[int]:
    """Auto-retry ``install_failed`` requests now authorized by a new instance.

    When admin saves an instance (create or update) that authorizes some
    agents — either by listing them in ``agents`` or via ``assigned_to_all``
    — sweep the request queue for ``install_failed`` rows on this MCP whose
    agent is now covered, and run ``approve_request`` inline for each. The
    install step is a no-op (manifest already exists) and
    ``_ensure_agent_authorized_for_instance_mcp`` now hits its
    ``already_authorized`` branch because admin just put the agent on the
    instance. The request flips ``install_failed → installing → installed``
    + the requester gets the standard "approved" notification.

    Returns the list of retried request IDs (empty if no matches).
    Failures are logged and swallowed so the parent instance-save still
    returns 200 — auto-retry is a UX nicety, not a hard contract.
    """
    from services.community import community_installer
    from storage.mcp import mcp_request_store

    failed = await asyncio.to_thread(
        mcp_request_store.list_install_failed_for_mcp, name,
    )
    if not failed:
        return []

    retried: list[int] = []
    for req in failed:
        if not (assigned_to_all or req["agent_slug"] in agents):
            continue
        try:
            await community_installer.approve_request(
                req["id"], admin_sub,
                admin_note=req.get("admin_note") or "Auto-retried after instance save.",
            )
            retried.append(req["id"])
        except Exception:
            logger.exception(
                "Auto-retry failed for request %s (mcp=%s agent=%s)",
                req["id"], name, req["agent_slug"],
            )
    return retried


async def _refresh_container_after_instance_change(name: str) -> bool:
    """Apply changed instance values to a running Docker container.

    Re-injects ``.env`` and force-recreates the container so new credentials
    take effect without a manual restart (compose leaves a running container
    untouched when only env changes). A stopped container is left stopped —
    the admin owns that state; the refreshed ``.env`` applies on next start.
    Best-effort: a refresh failure never fails the instance save.
    """
    manifest = mcp_registry.get_manifest(name)
    if not manifest or not _mt.is_container(manifest.server):
        return False
    state = await asyncio.to_thread(mcp_store.get_mcp_state, name)
    if not (state and state.get("enabled")):
        return False
    try:
        await asyncio.to_thread(docker_manager._inject_mcp_env, manifest)
        status = await asyncio.to_thread(
            docker_manager.get_container_status, manifest,
        )
        if status in docker_manager.PRESENT:
            await asyncio.to_thread(
                docker_manager.start_container, manifest, force_recreate=True,
            )
            return True
    except Exception:
        logger.exception("Post-save container refresh failed for %s", name)
    return False


@router.post("/v1/admin/mcps/{name}/instances")
async def create_mcp_instance(
    name: str, req: McpInstanceRequest,
    user: UserContext = Depends(get_current_user),
):
    """Create a new MCP instance.

    On success, sweeps the request queue and auto-retries any
    ``install_failed`` requests for this MCP whose agent is authorized
    by the new instance — eliminates the manual Retry click for the
    common "manager requests explicit-mode MCP → admin sees failure →
    admin creates instance → request stays failed until manual retry"
    flow.
    """
    require_admin(user)
    manifest = mcp_registry.get_manifest(name)
    if not manifest or not manifest.instances:
        raise HTTPException(400, f"MCP '{name}' does not use instances")

    # A create keeps the declared fields alone, as a save does.
    declared = {f.key for f in manifest.instances.fields}
    req.field_values = {k: v for k, v in req.field_values.items() if k in declared}

    instance_id = await asyncio.to_thread(
        mcp_store.upsert_mcp_instance, name,
        {
            "instance_name": req.instance_name,
            "field_values": req.field_values,
            "agents": req.agents,
            "assigned_to_all": req.assigned_to_all,
            "hosted_mode": req.hosted_mode,
            # managed_by is server-set: admin-created instances are 'admin'.
            # 'system' is reserved for the startup auto-instance pass.
            "managed_by": "admin",
        },
    )

    # Refresh BEFORE the retry sweep: if the container was already running
    # it restarts here with the new values, and the sweep's convergence sees
    # it running and leaves it alone — no double restart either way.
    refreshed = False
    if any(v for v in req.field_values.values()):
        refreshed = await _refresh_container_after_instance_change(name)

    retried = await _retry_install_failed_for_instance(
        name, req.agents, req.assigned_to_all, user.sub,
    )
    from services.remote import tools_ahead
    tools_ahead.after_tool_change(name, update=False)  # an instance makes it reachable
    if req.assigned_to_all or req.agents:
        tool_listing.credential_arrived(name, agents=() if req.assigned_to_all else tuple(req.agents))
    return {
        "status": "created", "id": instance_id,
        "retried_request_ids": retried, "container_refreshed": refreshed,
    }


@router.put("/v1/admin/mcps/{name}/instances/{instance_id}")
async def update_mcp_instance(
    name: str, instance_id: int, req: McpInstanceRequest,
    user: UserContext = Depends(get_current_user),
):
    """Update an MCP instance. Empty secret fields preserve existing values.

    Auto-retries any ``install_failed`` requests whose agent is now
    authorized — same hook as create. Useful when admin first creates a
    bare instance, then later adds an agent to it (this PUT triggers the
    retry just like the agent-on-create path does).
    """
    require_admin(user)
    manifest = mcp_registry.get_manifest(name)
    if not manifest or not manifest.instances:
        raise HTTPException(400, f"MCP '{name}' does not use instances")

    # Fetch the existing row once — used for secret preservation AND the
    # system-instance guard below.
    existing = await asyncio.to_thread(mcp_store.get_mcp_instances, name)
    existing_inst = next((i for i in existing if i["id"] == instance_id), None)

    # Guard: admin may rename/scope/delete a platform-managed ('system')
    # instance but NOT flip it to self_managed — it has no key to fall back
    # on. They create a separate self-managed instance instead.
    if (
        existing_inst
        and existing_inst.get("managed_by") == "system"
        and req.hosted_mode != "hosted"
    ):
        raise HTTPException(
            400,
            "Cannot convert a platform-managed instance to self-managed. "
            "Create a separate self-managed instance instead.",
        )

    # A save keeps the declared fields alone: one a newer manifest dropped goes.
    declared = {f.key for f in manifest.instances.fields}
    req.field_values = {k: v for k, v in req.field_values.items() if k in declared}

    # Preserve existing secret values when not provided
    secret_keys = {f.key for f in manifest.instances.fields if f.secret}
    if secret_keys and existing_inst:
        for k in secret_keys:
            if not req.field_values.get(k):
                req.field_values[k] = existing_inst["field_values"].get(k, "")

    # Update by primary key — NOT upsert. Previous version called
    # upsert_mcp_instance which keyed on (mcp_name, instance_name),
    # so renaming an instance silently INSERTed a fresh row and left
    # the original orphaned. update_mcp_instance_by_id targets the
    # ``{instance_id}`` in the URL directly.
    try:
        updated = await asyncio.to_thread(
            mcp_store.update_mcp_instance_by_id, instance_id, name,
            {
                "instance_name": req.instance_name,
                "field_values": req.field_values,
                "agents": req.agents,
                "assigned_to_all": req.assigned_to_all,
                "hosted_mode": req.hosted_mode,
            },
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not updated:
        raise HTTPException(
            404, f"Instance {instance_id} not found for MCP '{name}'",
        )

    # Restart only on a REAL value change (post secret-merge) — a blind
    # force-recreate on every save would kill in-flight tool calls for every
    # agent sharing the container. Rename/agents/assigned_to_all changes
    # don't touch delivered env and never trigger a restart.
    changed = existing_inst is not None and (
        req.field_values != existing_inst.get("field_values")
        or req.hosted_mode != existing_inst.get("hosted_mode")
    )
    refreshed = False
    if changed:
        refreshed = await _refresh_container_after_instance_change(name)

    retried = await _retry_install_failed_for_instance(
        name, req.agents, req.assigned_to_all, user.sub,
    )
    from services.remote import tools_ahead
    tools_ahead.after_tool_change(name, update=False)  # an instance makes it reachable
    if req.assigned_to_all or req.agents:
        tool_listing.credential_arrived(name, agents=() if req.assigned_to_all else tuple(req.agents))
    return {
        "status": "updated", "id": instance_id,
        "retried_request_ids": retried, "container_refreshed": refreshed,
    }


@router.delete("/v1/admin/mcps/{name}/instances/{instance_id}")
async def delete_mcp_instance(
    name: str, instance_id: int,
    user: UserContext = Depends(get_current_user),
):
    """Delete an MCP instance.

    Platform-managed ('system') instances — the auto-created "OtoDock Hosted"
    relay instances — are NOT deletable (there is no UI to recreate one once
    gone), so they're rejected here; admins rename/re-scope instead.
    Admin-created instances delete normally.
    """
    require_admin(user)
    sys_inst = await asyncio.to_thread(mcp_store.get_system_instance, name)
    if sys_inst and sys_inst.get("id") == instance_id:
        raise HTTPException(
            400,
            "This instance is Platform-managed, so it cannot be deleted. "
            "Rename it or choose its agents instead.",
        )
    await asyncio.to_thread(
        mcp_store.delete_mcp_instance_with_tombstone, instance_id,
    )
    return {"status": "deleted"}


# ---------------------------------------------------------------------------
# MCP Delete
# ---------------------------------------------------------------------------


@router.delete("/v1/admin/mcps/{name}")
async def delete_mcp(name: str, user: UserContext = Depends(get_current_user)):
    """Delete an MCP: ends the sign-ins people made through it and removes
    its DB data, credentials and folder. An admin at the keyboard only;
    holds the per-MCP install lock, so it waits for a running install,
    update or switch and removes the MCP after it (an interrupted switch's
    row goes with the rest). ``notes``: what the admin is told beside it
    (sign-ins the vendor did not confirm it ended, files that stayed)."""
    require_admin(user)
    from core.credentials import catalog_install_registry

    async with catalog_install_registry.lock_for(name):
        return await _delete_mcp_locked(name)


async def _delete_mcp_locked(name: str) -> dict:
    manifest = mcp_registry.get_manifest(name)
    if not manifest:
        raise HTTPException(404, f"MCP '{name}' not found")

    if manifest.category not in ("community", "skill"):
        raise HTTPException(
            400,
            "Only community MCPs and skill packages can be deleted. Core and "
            "custom MCPs ship with the platform.",
        )

    from services.oauth import account_release
    from services.webhooks import relay_events
    # A sign-in that lands from here until the rescan is not kept: the mark
    # stands while the accounts, the rows, the container and the folder go.
    with account_release.removing(name):
        relay_in_use, released, folder_left = await _remove_tool(manifest)
        # Re-scan manifests (a worker thread, under the registry's rescan lock)
        await mcp_registry.rescan()
    from services.remote import tools_ahead
    tools_ahead.after_uninstall()  # the compute machine's own copy goes too
    # Its hosted accounts went with the credentials: the relay endpoint of
    # each provider it named and the install used is registered again, off
    # when nothing is left. A provider nothing used is never registered.
    for provider_id in sorted(relay_events.manifest_providers(manifest) & relay_in_use):
        relay_events.sync_provider_soon(provider_id)

    return {"status": "deleted", "name": name, "notes": _removal_notes(released, folder_left)}


async def _remove_tool(manifest) -> "tuple[set[str], Released, str]":
    """Everything of an installed tool but its registry entry: the
    subscriptions, its people's sign-ins, the rows, the hosts, the update
    rows, the container and the folder. The providers the relay served it
    for, what the sign-ins' release found, and the folder when part of it
    stayed."""
    from core.remote import mcp_gateway_push
    from services.community import manifest_hosts
    from services.mcp import mcp_installer
    from services.oauth import account_release, github_apps
    from services.webhooks import relay_events, subscription_manager
    from storage.identity import credential_store
    from storage.mcp import mcp_update_state_store

    name = manifest.name
    # The subscriptions that name the MCP go first, the vendor's
    # registration before the row, while the manifest and the bound tokens
    # still exist: left behind, they keep receiving for an MCP nobody has.
    relay_in_use: set[str] = set()
    try:
        relay_in_use = set(await asyncio.to_thread(relay_events.providers_in_use))
        await subscription_manager.cleanup_mcp_subscriptions(name)
    except Exception:
        logger.exception("Subscription cleanup raised for MCP %s (continuing with the delete)", name)

    # The people's sign-ins end at the vendor and their token files go
    # while the rows still name them. Cut between the two, the removal done
    # again completes: such an account reads as needing a new sign-in.
    released = await account_release.release_tool_accounts(manifest)
    oauth_block = (manifest.credentials.oauth or {}) if manifest.credentials else {}
    provider_id = str(oauth_block.get("provider_id") or "")
    installations = sorted({str(b["installation_id"]) for b in await asyncio.to_thread(
        credential_store.list_service_agent_bindings, name) if b.get("installation_id")})

    # Remove all DB data (state, agent assignments, skills, config values).
    # Skill ids are bare identifiers — pass the manifest's ids so the
    # agent_skills rows go with the provider.
    await asyncio.to_thread(
        mcp_store.delete_mcp_all_data, name,
        [s.id for s in (manifest.skills or [])],
    )

    # Remove credentials (infra, service accounts, all user credentials)
    await asyncio.to_thread(credential_store.delete_all_mcp_credentials, name)
    # A paired machine holding one of its values stops in seconds, and the
    # installations' token files no other tool's row names go.
    mcp_gateway_push.tick_soon()
    for installation in installations:
        await asyncio.to_thread(github_apps.reap_if_orphan, provider_id, installation)
    await asyncio.to_thread(manifest_hosts.after_removal, name)

    # The last check's row and a pending or finished source change belong to
    # the install that is going away.
    await asyncio.to_thread(mcp_update_state_store.delete_mcp_rows, name)

    # Tear the Docker container + its named volumes down before removing the
    # folder — otherwise a delete orphans a running container and its data
    # volumes (the compose file lives in the folder we are about to remove, so
    # this must happen first).
    if _mt.is_container(manifest.server):
        await asyncio.to_thread(docker_manager.remove_container, manifest)

    # The whole folder, also a part a build left without permissions.
    folder_left = ""
    if manifest.mcp_dir.exists():
        try:
            await asyncio.to_thread(mcp_installer.remove_tree, manifest.mcp_dir)
        except OSError as e:
            folder_left = str(manifest.mcp_dir)
            logger.warning("Removing %s: some of its files stayed in %s (%s)", name, folder_left, e)
    return relay_in_use, released, folder_left


def _removal_notes(released: "Released", folder_left: str) -> list[str]:
    """What the admin is told beside a removal that went through."""
    notes = []
    if released.unconfirmed:
        n = released.unconfirmed
        notes.append(f"Its service did not confirm that {n} {'account was' if n == 1 else 'accounts were'} "
                     "signed out. Each person can remove OtoDock's access in their account at the service.")
    if folder_left:
        notes.append(f"Some of its files are still in {folder_left}.")
    return notes


# ---------------------------------------------------------------------------
# MCP Version Checking & Update
# ---------------------------------------------------------------------------

@router.get("/v1/admin/mcps/check-updates")
async def check_mcp_updates(user: UserContext = Depends(get_current_user)):
    """Check npm/pypi + the community catalog for newer MCP versions (admin).

    Detection lives in ``services/mcp/mcp_updater`` so the manual button and the
    weekly automatic-update job share one implementation. The check persists
    its results; the answer is the same shape ``update-state`` reads back.
    """
    require_admin(user)
    from services.mcp import mcp_updater
    state = await mcp_updater.detect_available_updates()
    return {**state, "auto_update_enabled": await asyncio.to_thread(mcp_updater.auto_update_enabled)}


@router.get("/v1/admin/mcps/update-state")
async def get_mcp_update_state(user: UserContext = Depends(get_current_user)):
    """The last update check as persisted (admin): its ordinary results, the
    pending source changes and the switched ones not yet dismissed, so the
    MCP Servers page shows them on load without a new check.
    ``{updates: {name: info}, checked, checked_at, auto_update_enabled}``;
    ``checked_at`` is empty when no check has run yet. ``running`` and
    ``finished`` are the update jobs (``mcp_updater.job_state``): the page
    polls while one runs."""
    require_admin(user)
    from services.community import mcp_source_swap
    from services.mcp import mcp_updater
    # The jobs first: a job is finished only after it dropped its offer, so
    # the read that follows never shows an end beside the offer it cleared.
    jobs = mcp_updater.job_state()
    state = await asyncio.to_thread(mcp_source_swap.build_update_state)
    return {**state, **jobs,
            "auto_update_enabled": await asyncio.to_thread(mcp_updater.auto_update_enabled)}


@router.post("/v1/admin/mcps/{name}/update", status_code=202)
async def update_mcp_version(name: str, user: UserContext = Depends(get_current_user)):
    """Start updating an MCP to its latest version (admin); answers at once.

    npm/pypi MCPs converge to the community catalog folder and install the latest
    version within the catalog ``version_constraint`` (also picks up integration
    manifest changes); Docker MCPs re-fetch from the catalog and pull (T2) /
    rebuild (T1) the image. The work is ``services/mcp/mcp_updater.update_one``
    (shared with the weekly automatic-update job) run as a job: its phase and
    its end read back from ``update-state``. 409 while an update of the MCP
    runs, 404 for an unknown MCP.
    """
    require_admin(user)
    from services.mcp import mcp_updater
    return mcp_updater.start_update(name)


class AcceptSourceRequest(BaseModel):
    """Exactly what the page showed: the old and the new source as the
    dialog displayed them (a repo URL, an image reference or a host) and the
    hash of the catalog manifest the card described."""
    model_config = ConfigDict(populate_by_name=True)
    from_url: str = Field(alias="from")
    to: str
    manifest_hash: str


@router.post("/v1/admin/mcps/{name}/accept-source")
async def accept_mcp_source(
    name: str, body: AcceptSourceRequest,
    user: UserContext = Depends(get_current_user),
):
    """Switch an installed community MCP to the catalog source its pending
    change names, keeping its rows, credentials, assignments and settings.
    An admin at the keyboard only (``require_admin``: no session token, no
    API key); the body must name exactly the pending pair and the catalog
    manifest the card showed. The work is
    ``services/community/mcp_source_swap.switch``, under the per-MCP install
    lock; it answers 409 when nothing is pending, the pair or the manifest
    differs, the catalog moved again since the check, or a switch is already
    running."""
    require_admin(user)
    from services.community import mcp_source_swap
    return await mcp_source_swap.switch(
        name, from_url=body.from_url, to_url=body.to, manifest_hash=body.manifest_hash,
        admin_sub=user.sub,
    )


@router.delete("/v1/admin/mcps/{name}/source-change")
async def dismiss_mcp_source_change(
    name: str, user: UserContext = Depends(get_current_user),
):
    """Dismiss the record of a finished switch (admin at the keyboard). A
    pending or running change is never dismissed (409)."""
    require_admin(user)
    from services.community import mcp_source_swap
    await mcp_source_swap.dismiss(name)
    return {"status": "dismissed", "name": name}


@router.get("/v1/admin/mcps/auto-update-log")
async def get_mcp_auto_update_log(user: UserContext = Depends(get_current_user)):
    """Recent automatic-update run history for the admin Setup card (admin).

    Returns the most recent per-MCP and per-skill result rows (the dashboard
    groups them by ``run_id``) plus the newest run of either kind — set even
    when a run found nothing to update, so the status line can show "last run
    … — up to date" — and ``history``, the update history of every kind
    (tools, skills, apps and agents) the card lists.
    """
    require_admin(user)
    from services.mcp import mcp_autoupdate
    from storage.mcp import mcp_autoupdate_store
    runs = await asyncio.to_thread(mcp_autoupdate_store.recent_runs, 50)
    last_run_at = await asyncio.to_thread(mcp_autoupdate.last_run_at)
    history = await asyncio.to_thread(mcp_autoupdate.history_lines)
    return {"runs": runs, "last_run_at": last_run_at, "history": history}


# ---------------------------------------------------------------------------
# MCP Install / Update (zip upload)
# ---------------------------------------------------------------------------

# Source-spec safety (leading-dash / shell-char rejection) + the recognised
# registry prefixes (npm/pypi/git+/docker) live in services/mcp/mcp_installer.py
# ``parse_source`` / ``_spec_is_safe`` — the single source of truth. An
# unrecognised prefix already parses to None there (not installed).
_MAX_UPLOAD_SIZE = 100 * 1024 * 1024  # 100MB


async def _extract_upload_zip(file: UploadFile, tmp):
    """Zip-hardening ladder shared by the MCP and skills install endpoints:
    size cap, .zip only, entry count, path traversal, total-declared-
    uncompressed bomb cap. Returns the extraction root under ``tmp``."""
    import zipfile

    content = await file.read()
    if len(content) > _MAX_UPLOAD_SIZE:
        raise HTTPException(400, f"This file is too large. The limit is {_MAX_UPLOAD_SIZE // 1024 // 1024} MB.")

    if not file.filename or not file.filename.endswith(".zip"):
        raise HTTPException(400, "Only .zip files are accepted")

    zip_path = tmp / "upload.zip"
    zip_path.write_bytes(content)
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            infos = zf.infolist()
            if len(infos) > 10000:
                raise HTTPException(400, "Zip has too many entries")
            # The total DECLARED uncompressed size is the real bomb guard: a
            # single huge member or many members both sum here and are capped.
            # (A per-entry compression-ratio heuristic is intentionally NOT
            # used — valid DEFLATE legitimately reaches ~1000:1 on repetitive
            # content, so it false-positives without catching anything the
            # total-size cap doesn't.)
            total_uncompressed = 0
            for info in infos:
                # An absolute name, a dot segment, a NUL or a symlink member
                # (which extractall would materialise) is refused.
                if info.filename.startswith("/") or stat.S_ISLNK(info.external_attr >> 16):
                    raise HTTPException(400, f"Invalid path in zip: {info.filename}")
                # A leading "./" is how some archivers (bsdtar, Windows'
                # tar -a) name every member; extractall drops it too.
                name = info.filename
                while name.startswith("./"):
                    name = name[2:]
                try:
                    if name not in ("", "."):
                        normalize_rel_path(name)
                except PathOutsideRoot as exc:
                    raise HTTPException(400, f"Invalid path in zip: {info.filename}") from exc
                total_uncompressed += info.file_size
                if total_uncompressed > config.MCP_ZIP_DECOMPRESSED_MAX:
                    raise HTTPException(400, "Zip expands to more than the allowed size")
            zf.extractall(tmp / "extracted")
    except zipfile.BadZipFile as exc:
        raise HTTPException(400, "Invalid zip file") from exc
    return tmp / "extracted"


def _zip_root_with(extracted, fname: str):
    """Root discovery: the extract root itself, or one level down (the zip
    contained a wrapping folder). None when ``fname`` is nowhere."""
    if (extracted / fname).is_file():
        return extracted
    for sd in sorted(extracted.iterdir()):
        if sd.is_dir() and (sd / fname).is_file():
            return sd
    return None


@router.post("/v1/admin/mcps/install")
async def install_mcp(
    file: UploadFile = File(...),
    user: UserContext = Depends(get_current_user),
):
    """Install or update an MCP from a zip upload.

    The zip must contain a folder with a manifest.json at the root (or
    directly a manifest.json + supporting files). The shared install pipeline
    in ``services.community.community_installer`` handles validation, copy, dependency
    install, rollback, and .env regeneration.
    """
    import json
    import shutil
    import tempfile
    from pathlib import Path

    from core.credentials import catalog_install_registry
    from services.community import community_installer

    require_admin(user)

    tmp = Path(tempfile.mkdtemp(prefix="mcp-install-"))
    try:
        extracted = await _extract_upload_zip(file, tmp)
        mcp_root = _zip_root_with(extracted, "manifest.json")
        if mcp_root is None:
            raise HTTPException(400, "The zip file holds no manifest.json.")

        # The per-MCP install lock the catalog paths hold, so an upload never
        # runs under an update, a switch or a delete of the same name. The
        # installer judges the manifest itself; an unreadable name is its
        # 400, taken under no lock.
        try:
            uploaded_name = json.loads((mcp_root / "manifest.json").read_text()).get("name")
        except (OSError, ValueError, AttributeError):
            uploaded_name = None
        if isinstance(uploaded_name, str) and uploaded_name:
            async with catalog_install_registry.lock_for(uploaded_name):
                result = await community_installer.install_from_extracted_folder(mcp_root)
        else:
            result = await community_installer.install_from_extracted_folder(mcp_root)
        # A tool replaced in place may carry new labels: listed again for the
        # Outside people picks (the route, not the installer, since the
        # source switch restarts a container after its install; a first
        # install has no agent to list through and lists nothing).
        tool_listing.schedule_after_install(str(result.get("name") or uploaded_name or ""))
        return result

    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@router.post("/v1/admin/skills/install")
async def install_skill_zip(
    file: UploadFile = File(...),
    user: UserContext = Depends(get_current_user),
):
    """Install or update a SKILL PACKAGE from a zip upload. Admin only.

    Accepts BOTH formats:
    - a platform skill package (``manifest.json`` at the root or one level
      down) → the standalone skills installer (which enforces
      ``category: "skill"`` — a non-skill manifest 400s here, and the MCP
      endpoint above keeps rejecting skill packages: no cross-holes);
    - a bare spec-standard skill folder (``SKILL.md`` at the root or one
      level down) — SKILL.md IS the manifest per the Agent Skills spec, so
      the package manifest is synthesized from its frontmatter.
    """
    import shutil
    import tempfile
    from pathlib import Path

    from services.community import skills_installer

    require_admin(user)

    tmp = Path(tempfile.mkdtemp(prefix="skill-install-"))
    try:
        extracted = await _extract_upload_zip(file, tmp)
        pkg_root = _zip_root_with(extracted, "manifest.json")
        if pkg_root is not None:
            return await skills_installer.install_skill_package_from_extracted(
                pkg_root)
        skill_root = _zip_root_with(extracted, "SKILL.md")
        if skill_root is None:
            raise HTTPException(
                400, "The zip file holds no manifest.json and no SKILL.md.")
        return await skills_installer.install_bare_skill_folder(skill_root)

    finally:
        shutil.rmtree(tmp, ignore_errors=True)

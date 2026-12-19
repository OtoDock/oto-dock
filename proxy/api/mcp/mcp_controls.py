"""The MCP Servers list and each MCP's controls: enable and disable, the tool filter,
its settings, hosting mode and network access, and its container's start, stop, restart
and status. Owns the router the MCP admin routes register on."""

import asyncio
import functools
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

import config
from api.mcp import mcp_containers as _containers
from auth.providers import UserContext, get_current_user, require_admin, require_user
from services.community import community_icons
from services.mcp import (
    docker_manager,
    mcp_egress,
    mcp_manifest_types as _mt,
    mcp_registry,
    mcp_session_filter,
)
from storage.mcp import mcp_store

logger = logging.getLogger("otodock.mcp-api")


router = APIRouter(dependencies=[Depends(require_user)])


_MANAGER_DETAIL = "Manager access required for this agent"


def _icon_flags(manifests, *, catalog: bool) -> dict[str, bool]:
    """``{name: the icon route answers an image}`` for the rows, by what the
    route reads and the caches alone: the installed folder's valid icon.png,
    else for a community row the catalog's when the viewer is one the route
    serves it to (``catalog``) and this process already knows it has one.
    A file read per MCP: call off the loop."""
    out: dict[str, bool] = {}
    for m in manifests:
        if not community_icons.valid_name(m.name):
            out[m.name] = False
        elif community_icons.installed_icon(m.name) is not None:
            out[m.name] = True
        else:
            out[m.name] = (catalog and m.category == "community"
                           and community_icons.catalog_icon_known(m.name))
    return out


def _warm_catalog_icons(manifests, flags: dict[str, bool], *, catalog: bool) -> None:
    """A community row the list could not give an icon may have one in the
    catalog once its registry is read: start that read for the next list."""
    if catalog and any(m.category == "community" and not flags.get(m.name) for m in manifests):
        community_icons.warm_registry()


def _capability_flags(manifests) -> dict[str, bool]:
    """``{name: required capability configured}`` for the rows (a provider
    read per MCP that declares one: call off the loop)."""
    return {m.name: mcp_registry.manifest_capability_available(m) for m in manifests}


# Core MCPs an admin MAY platform-disable: the parallelism features. Their
# backends gate on mcp_state (delegation spawns, meeting creation), so the
# toggle is a real kill-switch, not just a config hide. Everything else in
# core is load-bearing plumbing.
_PLATFORM_DISABLEABLE_CORE = frozenset({"meetings-mcp", "delegation-mcp"})


# ---------------------------------------------------------------------------
# List all MCPs (admin)
# ---------------------------------------------------------------------------

@router.get("/v1/admin/mcps")
async def list_mcps(user: UserContext = Depends(get_current_user)):
    """Return full MCP inventory for the admin dashboard."""
    require_admin(user)

    manifests = mcp_registry.get_all_manifests()
    states = await asyncio.to_thread(mcp_store.get_all_mcp_states)

    # "Enabled for" per MCP: the agents where the MCP is actually active —
    # visible (auto-mode, or explicit-mode admin-authorized) AND manager-enabled
    # AND platform-enabled. `get_agent_mcps_all_placements` is the canonical
    # configuration view (it applies the explicit-mode authorization filter a
    # raw agent_mcps read lacks). Only agents with at least one manager-enabled
    # MCP can have an active one, so iterate that set — its keys are exactly the
    # `agent_mcps.agent_name` identifiers the placement query joins on.
    def _enabled_agents_by_mcp() -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for agent_name in mcp_store.get_all_manager_enabled_mcps():
            for manifest in mcp_registry.get_agent_mcps_all_placements(agent_name):
                out.setdefault(manifest.name, []).append(agent_name)
        return out

    mcp_agents = await asyncio.to_thread(_enabled_agents_by_mcp)
    icon_flags = await asyncio.to_thread(
        functools.partial(_icon_flags, manifests.values(), catalog=True))
    _warm_catalog_icons(manifests.values(), icon_flags, catalog=True)
    capability_flags = await asyncio.to_thread(_capability_flags, manifests.values())

    # Docker status (async). Containerized installs: an image-less docker MCP
    # (core file-tools) runs as an OPERATOR-MANAGED compose sibling there — the
    # proxy never drives its lifecycle (startup_docker_mcps skips it; the
    # socket-proxy blocks builds), so probing the per-MCP compose project would
    # always answer "not_found". Mark those unmanaged instead of probing.
    from core.config import deployment as _deployment
    _in_t2 = _deployment.in_docker_compose()
    docker_unmanaged: set[str] = set()
    docker_statuses: dict[str, str] = {}
    docker_stale: set[str] = set()
    keep_running = await asyncio.to_thread(mcp_store.get_keep_running)
    memory = await asyncio.to_thread(_containers.memory_facts, manifests)
    for name, m in manifests.items():
        if not _mt.is_container(m.server):
            continue
        if _in_t2 and not (getattr(m.server, "image", "") or ""):
            docker_unmanaged.add(name)
            continue
        if states.get(name, False):
            status, images = await asyncio.to_thread(docker_manager.container_state, m)
            docker_statuses[name] = _containers.status_word(m, status)
            if status in docker_manager.PRESENT and docker_manager.image_stale(m, images):
                docker_stale.add(name)

    result = []
    for name, m in manifests.items():
        cred = mcp_registry.get_credential_schema(name)
        cred_type = cred.get("type", "none") if cred else "none"
        cred_label = cred.get("label") if cred and cred_type != "none" else None

        entry: dict[str, Any] = {
            "name": name,
            "label": m.label,
            "description": m.description,
            "version": m.version,
            "category": m.category,
            "author": getattr(m, "author", ""),
            "author_url": getattr(m, "author_url", ""),
            "icon": icon_flags.get(name, False),
            "runtime": m.server.runtime,
            "transport": m.server.transport,
            "source": m.server.source,
            "enabled": states.get(name, False),
            "can_disable": (m.category != "core"
                            or name in _PLATFORM_DISABLEABLE_CORE),
            "patched": m.patched,
            "patch_note": m.patch_note or "",
            "credential_type": cred_type,
            "credential_label": cred_label,
            "skills": [
                {"id": s.id, "description": s.description}
                for s in m.skills
            ],
            "config_fields": [
                {"key": f.key, "label": f.label, "input_type": f.input_type, "default": f.default,
                 "user_overridable": f.user_overridable, "description": f.description}
                for f in m.config
            ],
            "assignment_mode": m.assignment_mode,
            "capability_available": capability_flags.get(name, False),
            "agents": sorted(mcp_agents.get(name, [])),
        }

        # Skill packages: provenance badge — does the package bundle
        # executable scripts/ content? (Allowed since 2026-08-27; always
        # surfaced.)
        if m.category == "skill":
            from services.community.skills_installer import package_has_scripts
            entry["has_scripts"] = await asyncio.to_thread(
                package_has_scripts, m.mcp_dir,
            )

        # Instance config info (for MCPs with per-instance, per-agent config)
        if m.instances:
            entry["instances"] = {
                "delivery": m.instances.delivery,
                "fields": [
                    {
                        "key": f.key, "label": f.label, "input_type": f.input_type,
                        "default": f.default, "required": f.required, "secret": f.secret,
                    }
                    for f in m.instances.fields
                ],
                "max_instances": m.instances.max_instances,
            }

        # Config values from DB
        config_vals = await asyncio.to_thread(mcp_store.get_mcp_config_values, name)
        entry["config_values"] = config_vals

        # Internal-network access toggle (homelab MCPs declaring network_targets).
        # When on, the sandbox carves egress to the MCP's configured target host
        # Default from the manifest; admin override in _network_access.
        if m.network_targets:
            entry["has_network_targets"] = True
            entry["network_access"] = mcp_egress.network_access_of(m, config_vals)
        if m.network_exit:
            entry["has_network_exit"] = True
            entry["network_access"] = mcp_egress.network_access_of(m, config_vals)

        # Credential fields + configured status (for inline credential editing)
        if cred and cred_type == "infra":
            entry["credential_fields"] = cred.get("fields", [])
            from storage.identity import credential_store
            stored = await asyncio.to_thread(credential_store.get_infra_credentials, name)
            entry["credential_configured"] = bool(stored)
            entry["credential_configured_keys"] = list(stored.keys()) if stored else []
        elif cred and cred_type == "per_user":
            entry["credential_fields"] = cred.get("fields", [])
            entry["credential_configured"] = False
            entry["credential_configured_keys"] = []

            # App credential info for OAuth MCPs (e.g. google-oauth-app)
            app_cred_name = cred.get("app_credential", "")
            if app_cred_name and cred.get("app_credential_fields"):
                from storage.identity import credential_store
                stored = await asyncio.to_thread(
                    credential_store.get_infra_credentials, app_cred_name
                )
                entry["app_credential"] = app_cred_name
                entry["app_credential_fields"] = cred["app_credential_fields"]
                entry["app_credential_configured"] = bool(stored)
                entry["app_credential_configured_keys"] = list(stored.keys()) if stored else []
                if cred.get("app_kinds"):
                    # The kinds an admin may pick and the one the bundle is in.
                    from storage.identity import oauth_app_kinds
                    entry["app_kinds"] = cred["app_kinds"]
                    entry["app_credential_kind"] = oauth_app_kinds.active_kind(
                        m.credentials.oauth, stored,
                    )

            # Expose provider_id so the dashboard can render the right
            # callback URL (`/v1/oauth/{provider_id}/callback`) and
            # provider-specific helper text in the app-credentials form.
            # NB: cred["oauth"] is a bool flag; the real metadata lives
            # under cred["oauth_meta"] (set by get_credential_schema).
            oauth_meta = cred.get("oauth_meta") or {}
            if oauth_meta.get("provider_id"):
                entry["provider_id"] = oauth_meta["provider_id"]

        # Hosted-relay info — INDEPENDENT of credential type, so it
        # runs for EVERY MCP (incl. `type: "none"` ones like image-search /
        # image-gen, which were previously skipped because this lived inside the
        # `per_user` branch). `hosted.oauth_app` drives the per-MCP OAuth toggle;
        # `hosted.api_key_relay` is surfaced to the per-instance manager.
        hosted = cred.get("hosted") if cred else None
        if hosted:
            entry["hosted"] = hosted
            oauth_app = hosted.get("oauth_app")
            if oauth_app:
                entry["hosted_oauth_mode"] = config_vals.get(
                    "_hosted_service_mode",
                    oauth_app.get("default_mode", "hosted"),
                )

        # Docker status. Unmanaged (operator-owned compose sibling on a
        # containerized install): no status, and the dashboard hides the
        # pill + start/stop/restart controls — the proxy can't drive it.
        if _mt.is_container(m.server):
            if name in docker_unmanaged:
                entry["docker_managed"] = False
            else:
                entry["docker_status"] = docker_statuses.get(name, docker_manager.NOT_CHECKED)
                entry.update(_containers.row_facts(m, keep_running))
                entry.update(memory.get(name, {}))
                # The container still serves the image an update replaced (its
                # recreate did not happen): a Restart switches it.
                entry["docker_image_stale"] = name in docker_stale

        # Generic tool filter. Dashboard renders
        # the regex field when `tool_filter_supported` is true; greys it
        # out with tooltip otherwise. `tool_filter_arg_name` lets the UI
        # show "Will pass: --enabled-tools <regex>" as a preview.
        if m.tool_filter is not None:
            entry["tool_filter_supported"] = True
            entry["tool_filter_arg_name"] = m.tool_filter.arg_name
        else:
            entry["tool_filter_supported"] = False
            entry["tool_filter_arg_name"] = ""
        state_row = await asyncio.to_thread(mcp_store.get_mcp_state, name)
        entry["tool_filter_regex"] = (
            (state_row or {}).get("tool_filter_regex") or ""
        )

        result.append(entry)

    # Sort: core first, then custom, then community, alphabetical within each
    category_order = {"core": 0, "custom": 1, "community": 2}
    result.sort(key=lambda m: (category_order.get(m["category"], 3), m["label"]))

    # While the Docker tools share one network, the page shows the server's
    # sentence as a standing line ('' otherwise).
    from services.containers import tool_network
    return {"mcps": result, "tools_network_notice": tool_network.shared_notice()}


# ---------------------------------------------------------------------------
# Enable / Disable MCPs
# ---------------------------------------------------------------------------

@router.patch("/v1/admin/mcps/{name}/enable")
async def enable_mcp(name: str, user: UserContext = Depends(get_current_user)):
    require_admin(user)
    if not mcp_registry.get_manifest(name):
        raise HTTPException(404, f"MCP '{name}' not found")
    from core.credentials import catalog_install_registry
    from services.community import manifest_hosts
    async with catalog_install_registry.lock_for(name):
        await asyncio.to_thread(mcp_store.set_mcp_enabled, name, True)
        await asyncio.to_thread(manifest_hosts.after_enable, name)
    # Its relay subscriptions receive again: the relay forwards their kinds.
    from services.webhooks import relay_events
    relay_events.sync_providers_of_mcp_soon(name)
    from services.remote import tools_ahead
    tools_ahead.after_tool_change(name, update=False)  # the machines that may use it

    # Auto-start Docker container if applicable. Surface the result so the
    # admin UI can show a toast — previously this swallowed failures with a
    # log line and returned "enabled" regardless, leaving the admin confused
    # why their MCP wasn't actually serving traffic.
    m = mcp_registry.get_manifest(name)
    docker_status: str | None = None
    docker_error: str | None = None
    if m and _mt.is_container(m.server):
        ok = await asyncio.to_thread(docker_manager.start_container, m)
        docker_status = docker_manager.ENABLE_STARTED if ok else docker_manager.ENABLE_FAILED
        if not ok:
            docker_error = (
                "docker compose up -d exited non-zero. Likely cause: "
                "Docker daemon not running, image build failed, or port "
                "conflict. Check proxy logs for the compose output."
            )

    return {
        "status": "enabled",
        "name": name,
        "docker_status": docker_status,
        "docker_error": docker_error,
    }


@router.patch("/v1/admin/mcps/{name}/disable")
async def disable_mcp(name: str, user: UserContext = Depends(get_current_user)):
    require_admin(user)
    if not mcp_registry.get_manifest(name):
        raise HTTPException(404, f"MCP '{name}' not found")

    m = mcp_registry.get_manifest(name)
    if m and m.category == "core" and name not in _PLATFORM_DISABLEABLE_CORE:
        raise HTTPException(400, "Core MCPs cannot be disabled at the platform level")

    from core.credentials import catalog_install_registry
    from services.community import manifest_hosts
    async with catalog_install_registry.lock_for(name):
        await asyncio.to_thread(mcp_store.set_mcp_enabled, name, False)
        # The hosts its manifest allowed stop receiving a sign-in until it is
        # enabled again.
        await asyncio.to_thread(manifest_hosts.after_disable, name)
    # Its subscriptions stay (a switch is undone) but receive nothing: the
    # relay stops forwarding the kinds only they wanted.
    from services.webhooks import relay_events
    relay_events.sync_providers_of_mcp_soon(name)

    # Stop Docker container if applicable
    if m and _mt.is_container(m.server):
        await asyncio.to_thread(docker_manager.stop_container, m)

    return {"status": "disabled", "name": name}


# ---------------------------------------------------------------------------
# Tool filter
# ---------------------------------------------------------------------------

class _ToolFilterRequest(BaseModel):
    regex: str = ""


@router.put("/v1/admin/mcps/{name}/tool-filter")
async def set_mcp_tool_filter(
    name: str,
    body: _ToolFilterRequest,
    user: UserContext = Depends(get_current_user),
):
    """Update the per-MCP runtime tool filter regex.

    Empty string clears the filter. Rejects MCPs that don't declare
    ``tool_filter`` in their manifest (the runtime would silently ignore
    the regex — fail loudly instead so the admin doesn't think it's
    taking effect).

    Restarts the Docker container if applicable so the new flag takes
    effect immediately (the container's ENTRYPOINT reads
    ``$ENABLED_TOOLS_FLAG`` at startup, not per-request).
    """
    require_admin(user)
    m = mcp_registry.get_manifest(name)
    if m is None:
        raise HTTPException(404, f"MCP '{name}' not found")
    if m.tool_filter is None:
        raise HTTPException(
            400,
            f"The tool {name} cannot turn its functions on and off one by one.",
        )

    regex = (body.regex or "").strip()
    if regex and docker_manager.dotenv_quote(regex) is None:
        raise HTTPException(
            400,
            "The pattern cannot hold a line break or another control character. "
            "An odd run of backslashes cannot stand before a quote or at its end.",
        )
    await asyncio.to_thread(mcp_store.set_tool_filter_regex, name, regex)

    # Recreate the Docker container (if it exists) so the new filter takes
    # effect; a disabled or stopped MCP gets the new .env at its next start.
    # Stdio MCPs pick up the new value on their next session spawn — no
    # proxy-side restart needed.
    docker_restarted = False
    if _mt.is_container(m.server):
        docker_restarted = await asyncio.to_thread(docker_manager.restart_container, m)

    return {
        "status": "ok",
        "name": name,
        "tool_filter_regex": regex,
        "docker_restarted": docker_restarted,
    }


# ---------------------------------------------------------------------------
# MCP Config Values
# ---------------------------------------------------------------------------

class McpConfigRequest(BaseModel):
    values: dict[str, str]


@router.get("/v1/admin/mcps/{name}/config")
async def get_mcp_config(name: str, user: UserContext = Depends(get_current_user)):
    require_admin(user)
    if not mcp_registry.get_manifest(name):
        raise HTTPException(404, f"MCP '{name}' not found")
    values = await asyncio.to_thread(mcp_store.get_mcp_config_values, name)
    return {"name": name, "values": values}


@router.put("/v1/admin/mcps/{name}/config")
async def set_mcp_config(
    name: str, req: McpConfigRequest, user: UserContext = Depends(get_current_user)
):
    require_admin(user)
    manifest = mcp_registry.get_manifest(name)
    if not manifest:
        raise HTTPException(404, f"MCP '{name}' not found")
    values = dict(req.values)
    access = values.pop("_network_access", None)
    if access is not None:
        if access not in ("true", "false"):
            raise HTTPException(400, "_network_access must be \"true\" or \"false\".")
        await _apply_network_access(manifest, access == "true")
    if values:
        await asyncio.to_thread(mcp_store.set_mcp_config_values, name, values)
    return {"status": "saved", "name": name}


# ---------------------------------------------------------------------------
# Hosted Service Mode
# ---------------------------------------------------------------------------

class HostedServiceModeRequest(BaseModel):
    mode: str  # "self_managed" or "hosted"


@router.put("/v1/admin/mcps/{name}/hosted-service-mode")
async def set_hosted_service_mode(
    name: str, body: HostedServiceModeRequest,
    user: UserContext = Depends(get_current_user),
):
    """Set hosted OAuth mode for an MCP.

    hosted = route the OAuth exchange/refresh through the OtoDock relay
    (which holds OtoDock's client_secret); self_managed = admin provides
    their own OAuth app credentials. Applies only to MCPs declaring
    ``hosted.oauth_app``.
    """
    require_admin(user)
    manifest = mcp_registry.get_manifest(name)
    if not manifest or not (manifest.hosted and manifest.hosted.oauth_app):
        raise HTTPException(400, f"MCP '{name}' does not support hosted OAuth")
    if body.mode not in ("self_managed", "hosted"):
        raise HTTPException(400, "The sign-in is either Hosted or Self-managed.")
    await asyncio.to_thread(
        mcp_store.set_mcp_config_value, name, "_hosted_service_mode", body.mode
    )
    return {"status": "ok", "name": name, "mode": body.mode}


class NetworkAccessRequest(BaseModel):
    enabled: bool


@router.put("/v1/admin/mcps/{name}/network-access")
async def set_network_access(
    name: str, body: NetworkAccessRequest,
    user: UserContext = Depends(get_current_user),
):
    """Toggle internal-network access for an MCP that declares
    ``network_targets`` or ``network_exit``.

    When on, the agent sandbox carves egress to the MCP's configured target
    host(s); for a ``network_exit`` container (the platform browser) its own
    local network opens, and the container is recreated so the change holds
    (the pages it had open end). Rejects MCPs that declare neither (the
    toggle would have no effect — fail loud, like the tool-filter endpoint).
    Unavailable on hosted OtoDock (no operator LAN).
    """
    require_admin(user)
    manifest = mcp_registry.get_manifest(name)
    if manifest is None:
        raise HTTPException(404, f"MCP '{name}' not found")
    restarted = await _apply_network_access(manifest, body.enabled)
    return {"status": "ok", "name": name, "network_access": body.enabled,
            "restarted": restarted}


async def _apply_network_access(manifest, enabled: bool) -> bool:
    """The one path that stores ``_network_access`` (this route and the
    generic config route both): refused for an MCP that declares neither
    field and on hosted OtoDock. For the browser (``network_exit``) the
    store, the in-memory exit set and the recreate run under the MCP's
    install lock, so a second change meets the 409 instead of racing its
    compose run. Answers whether the container was recreated."""
    name = manifest.name
    if not (manifest.network_targets or manifest.network_exit):
        raise HTTPException(
            400, f"The tool {name} reaches no address on your network, so this "
            "setting does not apply to it.")
    if config.OTODOCK_CLOUD:
        raise HTTPException(
            400, "Internal-network access is unavailable on hosted OtoDock.")
    value = "true" if enabled else "false"
    if not manifest.network_exit:
        await asyncio.to_thread(mcp_store.set_mcp_config_value, name, "_network_access", value)
        return False
    from core.credentials import catalog_install_registry
    _wait_for_changes(name)
    # No await between the check and the lock: the check sees every holder.
    async with catalog_install_registry.lock_for(name):
        await asyncio.to_thread(mcp_store.set_mcp_config_value, name, "_network_access", value)
        mcp_session_filter.note_open_exit(name, enabled)
        return await _recreate_if_running(manifest)


async def _recreate_if_running(manifest) -> bool:
    """A running container picks up its new network exit by being
    recreated from the regenerated compose; a stopped one at its next
    start. Up is the test (still starting, or failing its health check,
    counts), not enabled: a disabled MCP's container left up keeps its old
    exit, and enabling it later recreates nothing.
    Best effort: a failure is logged, the setting stands."""
    if not _mt.is_container(manifest.server):
        return False
    try:
        if await asyncio.to_thread(docker_manager.get_container_status, manifest) not in docker_manager.PRESENT:
            return False
        return bool(await asyncio.to_thread(
            docker_manager.start_container, manifest, force_recreate=True))
    except Exception:  # the approval is stored either way
        logger.exception("Could not recreate %s after its network access changed", manifest.name)
        return False


# ---------------------------------------------------------------------------
# Docker Lifecycle
# ---------------------------------------------------------------------------

_UPDATE_RUNS = "An update of this MCP is running: wait for it to finish."


def _wait_for_changes(name: str, update_sentence: str = _UPDATE_RUNS) -> None:
    """Refuse a container control while an update or another change of the
    MCP (a source switch, an approved install) runs: two compose runs on one
    project collide, and the update's own start undoes a stop."""
    from core.credentials import catalog_install_registry
    from services.mcp import mcp_updater
    if mcp_updater.update_running(name):
        raise HTTPException(409, update_sentence)
    if catalog_install_registry.lock_for(name).locked():
        raise HTTPException(409, "Another change to this MCP is running: wait for it to finish.")


@router.post("/v1/admin/mcps/{name}/docker/start")
async def docker_start(name: str, user: UserContext = Depends(get_current_user)):
    require_admin(user)
    m = mcp_registry.get_manifest(name)
    if not m or not _mt.is_container(m.server):
        raise HTTPException(400, "Not a Docker MCP")
    _wait_for_changes(name)
    ok = await asyncio.to_thread(docker_manager.start_container, m)
    if not ok:
        raise HTTPException(500, "Failed to start container")
    return {"status": "started", "name": name}


@router.post("/v1/admin/mcps/{name}/docker/stop")
async def docker_stop(name: str, user: UserContext = Depends(get_current_user)):
    require_admin(user)
    m = mcp_registry.get_manifest(name)
    if not m or not _mt.is_container(m.server):
        raise HTTPException(400, "Not a Docker MCP")
    _wait_for_changes(name)
    # Asleep until its next use: a call wakes it (turning the MCP off
    # removes its container).
    from services.containers import door, lifecycle, state
    if not await asyncio.to_thread(lifecycle.sleep_container, m):
        raise HTTPException(500, "Failed to stop container")
    state.of(name).asleep = True
    door.forget_tool(name)
    return {"status": "stopped", "name": name}


@router.post("/v1/admin/mcps/{name}/docker/restart")
async def docker_restart(name: str, user: UserContext = Depends(get_current_user)):
    require_admin(user)
    m = mcp_registry.get_manifest(name)
    if not m or not _mt.is_container(m.server):
        raise HTTPException(400, "Not a Docker MCP")
    # The image an update names may still be on its way: a recreate now
    # fails on it ("No such image").
    _wait_for_changes(name, "An update is still downloading the image: wait for it to finish.")
    status = await asyncio.to_thread(docker_manager.get_container_status, m)
    if status not in docker_manager.PRESENT and status != docker_manager.STOPPED:
        raise HTTPException(409, "There is no container to restart: start it instead.")
    state = await asyncio.to_thread(mcp_store.get_mcp_state, name) or {}
    if not state.get("enabled"):
        raise HTTPException(409, "The MCP is disabled: enable it to run its container.")
    ok = await asyncio.to_thread(docker_manager.restart_container, m, start_exited=True)
    if not ok:
        from services.containers import state as tool_state
        # Compose's own last line says why; a missing image keeps the
        # sentence that says what to do.
        line = "" if tool_state.of(name).failed == tool_state.NO_IMAGE else tool_state.plain_cause(name)
        raise HTTPException(
            500,
            f"The container did not start again: {line}" if line else
            "Failed to restart the container. When an update just changed its "
            "image and that image is not on this server, run Update again.",
        )
    return {"status": "restarted", "name": name}


@router.get("/v1/admin/mcps/{name}/docker/status")
async def docker_status(name: str, user: UserContext = Depends(get_current_user)):
    require_admin(user)
    m = mcp_registry.get_manifest(name)
    if not m or not _mt.is_container(m.server):
        raise HTTPException(400, "Not a Docker MCP")
    status = await asyncio.to_thread(docker_manager.get_container_status, m)
    return {"name": name, "status": status}

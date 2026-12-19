"""What an agent is handed: its MCPs as its manager picks them, its SSH hosts and skills,
and the SSH keys the ssh-hosts MCP offers. Routes on the MCP admin router, registered
after the MCP controls."""

import asyncio
import functools
import logging

from fastapi import Depends, File, HTTPException, UploadFile
from pydantic import BaseModel

import config
from api._guards import require_manager
from api.mcp.mcp_controls import (
    _MANAGER_DETAIL,
    _icon_flags,
    _warm_catalog_icons,
    router,
)
from auth import roles
from auth.providers import UserContext, get_current_user, require_admin
from core import host_os
from services.mcp import mcp_registry, tool_envs
from storage.mcp import mcp_store

logger = logging.getLogger("otodock.mcp-api")


# ---------------------------------------------------------------------------
# Agent MCP Assignments
# ---------------------------------------------------------------------------

class AgentMcpRequest(BaseModel):
    mcps: list[str]


@router.get("/v1/agents/{name}/mcps")
async def get_agent_mcps(
    name: str,
    include_unauthorized: bool = False,
    user: UserContext = Depends(get_current_user),
):
    """List all MCPs visible to an agent with their manager-enabled state.

    Visibility = auto-mode MCPs (always available) + explicit-mode MCPs the admin
    has authorized via at least one instance (agent in instance.agents OR
    instance.assigned_to_all=True). Each row indicates whether the manager has
    currently enabled it for the agent. Both rows can be toggled by the manager;
    the only difference for `authorized_by="admin"` rows is the `via admin` UI
    hint shown next to them.

    With ``include_unauthorized=true`` the response ALSO carries
    platform-enabled explicit-mode MCPs that no instance authorizes for this
    agent yet, flagged ``authorized: false`` — the set a manager can request
    via the MCP-request queue but cannot self-enable. The default response is
    unchanged (every default row is implicitly ``authorized: true``); the
    dashboard MCPs tab keeps its exact shape.
    """
    require_manager(user, name, detail=_MANAGER_DETAIL)

    visible = await asyncio.to_thread(mcp_registry.get_visible_mcps_for_agent, name)
    # Standalone skill packages never surface as MCPs: the Skills tab is
    # their single control surface (GET/PATCH /v1/agents/{name}/skills).
    # This endpoint also feeds mcps-mcp's list_enabled_mcps — a tool-less
    # "MCP" row would confuse both humans and agents.
    visible = [m for m in visible if m.category != "skill"]
    enabled_set = set(
        await asyncio.to_thread(mcp_store.get_manager_enabled_mcps, name)
    )

    unauthorized = []
    if include_unauthorized:
        unauthorized = [
            m for m in await asyncio.to_thread(
                mcp_registry.get_unauthorized_explicit_mcps_for_agent, name,
            )
            if m.category != "skill"
        ]
    rows = [*visible, *unauthorized]
    catalog_icons = roles.is_creator_or_above(user.role)
    icon_flags = await asyncio.to_thread(
        functools.partial(_icon_flags, rows, catalog=catalog_icons))
    _warm_catalog_icons(rows, icon_flags, catalog=catalog_icons)

    def _row(m, *, authorized: bool) -> dict:
        cred = mcp_registry.get_credential_schema(m.name)
        return {
            "name": m.name,
            "label": m.label,
            "description": m.description,
            "category": m.category,
            "author": getattr(m, "author", ""),
            "author_url": getattr(m, "author_url", ""),
            "icon": icon_flags.get(m.name, False),
            "assignment_mode": m.assignment_mode,
            "credential_type": cred.get("type", "none") if cred else "none",
            # Lets the UI render the agent's accounts only where they apply:
            # probing the options endpoint for every row
            # painted a 400 per non-capable MCP in the console.
            "has_service_account": bool(cred.get("has_service_account")) if cred else False,
            "enabled": authorized and m.name in enabled_set,
            "authorized_by": "auto" if m.assignment_mode == "auto" else "admin",
            "authorized": authorized,
        }

    mcps = [_row(m, authorized=True) for m in visible]
    mcps.extend(_row(m, authorized=False) for m in unauthorized)

    # Sort: core category first, then alphabetical by label.
    mcps.sort(key=lambda x: (x["category"] != "core", x["label"]))

    return {"mcps": mcps}


@router.put("/v1/agents/{name}/mcps")
async def set_agent_mcps(
    name: str, req: AgentMcpRequest, user: UserContext = Depends(get_current_user)
):
    """Set the manager-enabled MCP set for an agent (replace all).

    Validates each name against the agent's current visibility set; any names
    not visible (e.g. admin revoked authorization between the UI fetch and this
    write) are rejected with 400 + a `not_visible` list so the frontend can
    re-fetch and surface an actionable error.

    Auth: any user with manage rights on this agent (admin OR per-agent manager).
    """
    require_manager(user, name, detail=_MANAGER_DETAIL)

    visible_manifests = await asyncio.to_thread(
        mcp_registry.get_visible_mcps_for_agent, name,
    )
    # Skill packages are managed via the Skills tab, never through this
    # replace-all endpoint: reject them in the payload (two control surfaces
    # would fight), and PRESERVE any already-assigned ones — the MCPs tab
    # and mcps-mcp's GET-then-PUT round-trip a skill-filtered list, so a
    # plain replace would silently wipe standalone skill enablement.
    skill_pkg_names = {m.name for m in visible_manifests if m.category == "skill"}
    in_payload = [n for n in req.mcps if n in skill_pkg_names]
    if in_payload:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "Skill packages are managed via the Skills tab",
                "skill_packages": in_payload,
            },
        )
    visible_names = {m.name for m in visible_manifests}
    not_visible = [n for n in req.mcps if n not in visible_names]
    if not_visible:
        raise HTTPException(
            status_code=400,
            detail={
                "error": "MCPs not visible to this agent",
                "not_visible": not_visible,
            },
        )
    prior = set(await asyncio.to_thread(mcp_store.get_manager_enabled_mcps, name))
    # A tool the registry's scan left out (``tool_envs``) is no one's to
    # list or save: its assignment stays for the boot that reads it again.
    preserved = sorted(prior & (skill_pkg_names | tool_envs.unreadable_names()))
    effective_mcps = list(req.mcps) + preserved

    # Audit log: managers enabling assigned_to_all-only instances. Helps admins
    # see who is consuming shared resources without a separate audit table.
    newly_enabled = set(effective_mcps) - prior
    if newly_enabled:
        for mcp_name in newly_enabled:
            m = mcp_registry.get_manifest(mcp_name)
            if not m or m.assignment_mode != "explicit":
                continue
            # Check whether the visibility came ONLY from assigned_to_all
            instances = await asyncio.to_thread(mcp_store.get_mcp_instances, mcp_name)
            has_explicit = any(name in inst["agents"] for inst in instances)
            has_catchall = any(inst["assigned_to_all"] for inst in instances)
            if not has_explicit and has_catchall:
                logger.info(
                    "manager %s enabled assigned_to_all MCP %s on agent %s",
                    user.sub, mcp_name, name,
                )

    await asyncio.to_thread(mcp_store.set_manager_enabled_mcps, name, effective_mcps)
    # A server enabled on the agent is listed in the background, so its
    # labels are known when a manager picks it for outside people.
    from services.mcp import tool_listing
    from services.remote import tools_ahead
    for mcp_name in sorted(newly_enabled - skill_pkg_names):
        tool_listing.schedule(name, mcp_name)
    if newly_enabled - skill_pkg_names or prior - set(effective_mcps):
        tools_ahead.after_enable(name)  # its machines install it now, or drop its failure

    # Auto-create skill rows for newly enabled MCPs (idempotent — preserves prior
    # state if a skill was customized then disabled then re-enabled).
    for mcp_name in effective_mcps:
        m = mcp_registry.get_manifest(mcp_name)
        if m:
            for skill in m.skills:
                await asyncio.to_thread(
                    mcp_store.ensure_agent_skill,
                    name, skill.id, True, skill.default_exclude_from,
                )

    return {"status": "saved", "agent": name, "mcps": effective_mcps}


def _require_session_editor_tier(user: UserContext, agent: str):
    """A session principal reads the agent's SSH hosts only when the session
    takes the keys (``session_config_dir.session_takes_ssh_keys``): its live
    context exists and is neither a check's judge (read-only) nor an external
    caller's; then a person is judged by their live acting role, an
    agent-scope session by its context's role. Returns that context."""
    from auth import roles
    from core.sandbox.session_config_dir import session_takes_ssh_keys
    from core.session.external_identity import is_external_ctx
    from core.session.session_state import get_session_security
    ctx = get_session_security(user.session_id or "")
    if (ctx is None or getattr(ctx, "read_only", False) is True
            or is_external_ctx(ctx)):
        raise HTTPException(403, "This session is not handed the agent's SSH hosts")
    if user.is_no_user_session:
        allowed = session_takes_ssh_keys(ctx)
    else:
        role = user.acting_role(agent)
        allowed = isinstance(role, str) and roles.can_edit(role)
    if not allowed:
        raise HTTPException(
            403, "The editor role or above on this agent is required to list SSH hosts")
    return ctx


@router.get("/v1/agents/{name}/ssh-hosts")
async def get_agent_ssh_hosts(
    name: str,
    target_os: str = "linux",
    user: UserContext = Depends(get_current_user),
):
    """The agent's authorized ssh-hosts instances, with ready-to-run commands.

    Backs the ssh-hosts MCP's ``list_ssh_hosts`` tool — the queryable twin of
    the SSH Hosts prompt block (static context fades in long sessions).
    Returns key NAMES only: no private key leaves the platform, which signs
    every login (``ssh_signer``). ``target_os`` gates the ControlMaster mux
    options in ``command`` (no unix-socket mux on Windows) and the program a
    Windows machine runs (``$OTO_SSH``) and the ``note`` the tool prints
    for it.

    Auth: the agent's OWN session JWT (the tool path) at the editor tier,
    the tier that holds the keys and the prompt block: the session's live
    SecurityContext must exist and be neither a check's judge nor an
    external caller's, then a person's session is judged by its acting role
    on the agent, an agent-scope session by its context's role; or manage
    rights on the agent (dashboard/debug callers).
    """
    sandboxed = False
    if user and user.is_session and user.agent == name:
        # The calling session's own placement, never a value the tool sends.
        sandboxed = _require_session_editor_tier(user, name).placement.isolates_with_bwrap
    else:
        require_manager(user, name, detail=_MANAGER_DETAIL)

    if mcp_registry.get_manifest("ssh-hosts") is None:
        raise HTTPException(404, "ssh-hosts MCP is not installed")
    agent_mcps = await asyncio.to_thread(mcp_registry.get_agent_mcps, name)
    if not any(m.name == "ssh-hosts" for m in agent_mcps):
        raise HTTPException(403, "ssh-hosts is not enabled for this agent")

    from services.mcp.dynamic_context import PIPE_AGENT_NOTE, format_ssh_host_command

    row = host_os.of(target_os)
    mux = bool(row is not None and row.posix)
    pipe_agent = bool(row is not None and not row.posix)
    instances = await asyncio.to_thread(
        mcp_store.get_mcp_instances_for_agent, "ssh-hosts", name,
    )
    hosts = []
    for inst in instances:
        fv = inst.get("field_values", {}) or {}
        command = format_ssh_host_command(fv, mux=mux, pipe_agent=pipe_agent, sandboxed=sandboxed)
        if command is None:
            continue
        host = (fv.get("host") or "").strip()
        hosts.append({
            "name": (fv.get("name") or "").strip() or host,
            "host": host,
            "port": str(fv.get("port") or "22").strip() or "22",
            "username": (fv.get("username") or "").strip(),
            "key_name": (fv.get("key_name") or "").strip(),
            "command": command,
        })
    if pipe_agent:
        return {"hosts": hosts, "note": PIPE_AGENT_NOTE}
    return {"hosts": hosts}


# ---------------------------------------------------------------------------
# Agent Skill Assignments
# ---------------------------------------------------------------------------

class SkillUpdateRequest(BaseModel):
    enabled: bool
    exclude_from: list[str] = []


@router.get("/v1/agents/{name}/skills")
async def get_agent_skills(name: str, user: UserContext = Depends(get_current_user)):
    """List skills for an agent with their state — the Skills tab's data source.

    Two sources, one list: skills bundled with ASSIGNED MCPs (configuration
    view — a device-local MCP's skills must be configurable with no target in
    context) plus skills from VISIBLE standalone skill packages
    (``category: "skill"``), including unassigned ones so the tab can offer
    enabling them (``assigned: false`` → PATCH enable auto-assigns the
    package). ``standalone`` + ``loading`` drive the tab's source label and
    loading-mode badge.
    """
    require_manager(user, name, detail=_MANAGER_DETAIL)

    def _job():
        return (
            mcp_store.get_agent_skills(name),
            mcp_registry.get_agent_mcps_all_placements(name),
            mcp_registry.get_visible_mcps_for_agent(name),
        )

    db_skills, assigned, visible = await asyncio.to_thread(_job)
    skill_map = {s["skill_id"]: s for s in db_skills}

    assigned_names = {m.name for m in assigned}
    visible_skill_pkgs = [
        m for m in visible
        if m.category == "skill" and m.name not in assigned_names
    ]

    from services.community.skills_installer import package_has_scripts

    result = []
    for m in list(assigned) + visible_skill_pkgs:
        pkg_assigned = m.name in assigned_names
        # Package-level provenance badge for STANDALONE packages only (an
        # MCP dir would false-flag on its own server code).
        pkg_has_scripts = (package_has_scripts(m.mcp_dir)
                           if m.category == "skill" else False)
        for skill_def in m.skills:
            db_entry = skill_map.get(skill_def.id)
            result.append({
                "id": skill_def.id,
                "mcp_name": m.name,
                "mcp_label": m.label,
                "description": skill_def.description,
                "standalone": m.category == "skill",
                "has_scripts": pkg_has_scripts,
                "loading": skill_def.loading,
                "assigned": pkg_assigned,
                # An unassigned package's skills are OFF regardless of rows.
                "enabled": (pkg_assigned
                            and (db_entry["enabled"] if db_entry else True)),
                "exclude_from": db_entry["exclude_from"] if db_entry else skill_def.default_exclude_from,
                "default_exclude_from": skill_def.default_exclude_from,
            })

    return {"skills": result}


@router.patch("/v1/agents/{name}/skills/{skill_id}")
async def update_agent_skill(
    name: str, skill_id: str, req: SkillUpdateRequest,
    user: UserContext = Depends(get_current_user),
):
    """Toggle a skill / edit its context exclusions.

    Manager-gated like MCP assignment (same trust tier — was admin-only when
    no UI existed). Enabling a skill whose provider is an UNASSIGNED
    standalone package auto-assigns the package (the Skills tab is the only
    control surface for skill packages; the MCPs replace-all PUT rejects and
    preserves them). Unknown skill ids 404 instead of writing blind rows.
    """
    require_manager(user, name, detail=_MANAGER_DETAIL)

    provider = mcp_registry.find_skill_provider(skill_id)
    if provider is None:
        raise HTTPException(status_code=404, detail=f"Unknown skill: {skill_id}")

    if req.enabled and provider.category == "skill":
        visible = await asyncio.to_thread(
            mcp_registry.get_visible_mcps_for_agent, name)
        if not any(m.name == provider.name for m in visible):
            raise HTTPException(
                status_code=400,
                detail=f"Skill package {provider.name} is not available to "
                       f"this agent",
            )
        enabled_pkgs = set(await asyncio.to_thread(
            mcp_store.get_manager_enabled_mcps, name))
        if provider.name not in enabled_pkgs:
            await asyncio.to_thread(mcp_store.add_agent_mcp, name, provider.name)

    await asyncio.to_thread(
        mcp_store.set_agent_skill, name, skill_id, req.enabled, req.exclude_from
    )
    return {"status": "saved", "agent": name, "skill_id": skill_id}


# ---------------------------------------------------------------------------
# SSH Key Management (file-based, used by ssh_key_select input type)
# ---------------------------------------------------------------------------

def _ssh_keys_dir():
    m = mcp_registry.get_manifest("ssh-hosts")
    if not m:
        return config.MCPS_DIR / "custom" / "ssh-hosts" / "keys"
    return m.mcp_dir / "keys"


@router.get("/v1/admin/ssh/keys")
async def list_ssh_keys(user: UserContext = Depends(get_current_user)):
    require_admin(user)
    keys_dir = _ssh_keys_dir()
    keys_dir.mkdir(parents=True, exist_ok=True)
    keys = []
    for f in sorted(keys_dir.iterdir()):
        if f.is_file() and not f.name.startswith("."):
            keys.append({"name": f.name, "size": f.stat().st_size})
    return {"keys": keys}


@router.post("/v1/admin/ssh/keys")
async def upload_ssh_key(
    file: UploadFile = File(...),
    user: UserContext = Depends(get_current_user),
):
    require_admin(user)
    if not file.filename:
        raise HTTPException(400, "No filename")
    # Sanitize filename
    import re
    safe_name = re.sub(r'[^a-zA-Z0-9._-]', '_', file.filename)
    keys_dir = _ssh_keys_dir()
    keys_dir.mkdir(parents=True, exist_ok=True)
    dest = keys_dir / safe_name
    content = await file.read()
    if len(content) > 64 * 1024:
        raise HTTPException(400, "The key file is too large. The limit is 64 KB.")
    dest.write_bytes(content)
    dest.chmod(0o600)
    return {"status": "uploaded", "name": safe_name}


@router.delete("/v1/admin/ssh/keys/{key_name}")
async def delete_ssh_key(key_name: str, user: UserContext = Depends(get_current_user)):
    require_admin(user)
    import re
    safe_name = re.sub(r'[^a-zA-Z0-9._-]', '_', key_name)
    key_path = _ssh_keys_dir() / safe_name
    if not key_path.is_file():
        raise HTTPException(404, "Key not found")
    key_path.unlink()
    return {"status": "deleted"}

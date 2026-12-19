"""The community catalog's apps on their own: the store's list, the install
preview against an agent, the install, and the removal of an app a manager
added alone (``services/community/catalog_apps.py``).

Every act on an agent is a manager's of that agent, a person at the dashboard
(an admin manages every agent): the install records a consent that approves
the app's copies with no card and places a copy on every member's apps."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import roles
from auth.providers import (
    UserContext,
    get_current_user,
    require_admin,
    require_human,
    require_user,
)
from services.community import catalog_apps, community_catalog, template_sig

logger = logging.getLogger("otodock.community-api")
router = APIRouter(dependencies=[Depends(require_user)])

READERS_ONLY = "Only a person who manages an agent sees the community's apps."


def _refused(exc: catalog_apps.CatalogAppRefused) -> HTTPException:
    return HTTPException(exc.status, exc.detail)


async def _registry(route: str) -> dict:
    from services.community import community_agents_catalog
    try:
        return await community_agents_catalog.fetch_registry()
    except Exception as exc:
        logger.warning("%s: could not load the community agents: %s", route, exc)
        raise HTTPException(502, community_catalog.load_refusal(
            "community agents", community_agents_catalog.REGISTRY_RAW_URL, exc)) from exc


def _scope_shown(u: UserContext, agent: str, entry: str) -> str:
    """The scope the store's dialog says. Its update form (the agent holds
    the entry as an app added alone) promises every member to a manager only
    while every address the download may come from is OtoDock's, so the
    update's own check can give it (``catalog_apps.update_entry``). The
    install form keeps the install's rule. Synchronous."""
    from services.community import catalog_trust
    from storage.apps import db_catalog_apps
    lone = any(not r["template"] for r in db_catalog_apps.list_by_entry(entry, agent=agent))
    return catalog_apps.scope_now(u.sub, agent, lone and catalog_trust.downloads_checked("agents"))


def _manager(user: UserContext | None, agent: str) -> UserContext:
    u = require_human(user)
    if not u.can_manage_agent(agent):
        raise HTTPException(403, catalog_apps.MANAGERS_ONLY)
    return u


@router.get("/v1/community/apps")
async def list_community_apps(user: UserContext = Depends(get_current_user)) -> dict:
    """The catalog's apps, each with the agents the viewer may see that hold
    it. For a person who manages an agent, a creator or an admin: a manager
    may be a platform member, and the store is where they add an app."""
    u = require_human(user)
    if not (roles.is_creator_or_above(u.role) or roles.MANAGER in u.agent_roles.values()):
        raise HTTPException(403, READERS_ONLY)
    from services.community import community_agent_updater, community_agents_catalog
    registry = await _registry("GET /v1/community/apps")
    held = await asyncio.to_thread(catalog_apps.installed_rows, u.can_access_agent)
    entries = catalog_apps.registry_entries(registry)
    labels = await community_agents_catalog.mcp_labels(sorted({
        str(m.get("name")) for e in entries for m in e.get("required_mcps") or []
        if isinstance(m, dict) and m.get("name")}))
    out = []
    for e in entries:
        out.append({
            **e,
            "platform_compat_ok": community_catalog.platform_version_ok(e.get("platform_min_version")),
            "required_mcps": [{**m, "label": labels.get(str(m.get("name")), m.get("name"))}
                              for m in e.get("required_mcps") or [] if isinstance(m, dict)],
            "installed": [{
                **r,
                "update_available": community_agent_updater.catalog_is_newer(e.get("version"), r["version"]),
                "can_remove": not r["with_template"] and u.can_manage_agent(r["agent_slug"]),
                "can_update": not r["with_template"] and u.can_manage_agent(r["agent_slug"]),
            } for r in held.get(e["slug"], [])],
        })
    return {"apps": out}


async def _registry_or_none(route: str) -> dict:
    """The registry, or none when it cannot be read: a panel still lists
    what the agents hold, with no newer version to offer."""
    import httpx

    from services.community import community_agents_catalog
    try:
        return await community_agents_catalog.fetch_registry()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, RuntimeError) as exc:
        logger.warning("%s: could not load the community agents: %s", route, exc)
        return {}


@router.get("/v1/agents/{agent}/community-apps")
async def agent_community_apps(agent: str, user: UserContext = Depends(get_current_user)) -> dict:
    """Agent Settings' Apps panel: the agent's community apps, for a manager
    of the agent (an admin manages every agent)."""
    u = _manager(user, agent)
    registry = await _registry_or_none("GET /v1/agents/{agent}/community-apps")
    return {"apps": await asyncio.to_thread(catalog_apps.agent_apps, registry, agent, u.can_manage_agent)}


@router.get("/v1/admin/community-apps")
async def admin_community_apps(user: UserContext = Depends(get_current_user)) -> dict:
    """The admin's panel: every agent with its community apps."""
    from storage.agents import agent_store
    u = require_admin(user)
    registry = await _registry_or_none("GET /v1/admin/community-apps")

    def rows() -> list[dict]:
        return [{"agent_slug": a["slug"], "agent_name": str(a.get("display_name") or a["slug"]),
                 "apps": catalog_apps.agent_apps(registry, a["slug"], u.can_manage_agent)}
                for a in sorted(agent_store.get_all_agents(), key=lambda a: str(a.get("display_name") or a["slug"]))]
    return {"agents": await asyncio.to_thread(rows)}


@router.get("/v1/community/apps/{entry}/preview")
async def preview_community_app(entry: str, agent: str, user: UserContext = Depends(get_current_user)) -> dict:
    """What installing ``entry`` into ``agent`` would do, against that agent:
    the approval card's shape with the tools and accounts it reaches there,
    the tools the agent lacks, whether the agent's mode takes the app and
    its name is free, and whose copies the presser's consent covers."""
    from api.apps.apps import _requires_status
    from services.apps import binding_target
    from services.community import community_agents_catalog, template_app_seeder
    from storage import database as task_store
    from storage.agents import agent_store
    from storage.apps import db_catalog_apps
    u = _manager(user, agent)
    registry = await _registry("GET /v1/community/apps/{entry}/preview")
    try:
        e = catalog_apps.checked_entry(registry, entry)
    except catalog_apps.CatalogAppRefused as exc:
        raise _refused(exc) from exc
    row_agent = await asyncio.to_thread(agent_store.get_agent, agent)
    if not row_agent:
        raise HTTPException(404, catalog_apps.NO_AGENT)
    kind = str(e["kind"])
    username = await asyncio.to_thread(task_store.get_username_by_sub, u.sub) or ""
    scope_user = username if kind == db_catalog_apps.KIND_USER else ""
    blueprint = e.get("blueprint_json") if isinstance(e.get("blueprint_json"), dict) else None
    app_row = template_app_seeder.preview_shape(e["app_json"], kind, blueprint, has_server=e.get("has_server") is True)
    app_row["slug"] = e["slug"]
    # The copy as it would stand on this agent: a team's runs as the agent, a
    # member's as its owner, so the card names whose account each need uses.
    pseudo = {"agent": agent, "username": scope_user, "owner_sub": u.sub if scope_user else None,
              "bindings": json.dumps(e["app_json"].get("bindings") or [])}
    app_row["requires_status"] = await asyncio.to_thread(
        _requires_status, agent, app_row["requires"], u, {}, pseudo)
    app_row["bindings_reach"] = await asyncio.to_thread(binding_target.reached, pseudo, u.can_access_agent)
    # The install's own rules (``catalog_apps.install_refusal``).
    held_as = await asyncio.to_thread(catalog_apps.entry_held, agent, e["slug"], registry)
    taken = await asyncio.to_thread(catalog_apps.name_taken, agent, e["slug"], kind, username)
    room = await asyncio.to_thread(catalog_apps.has_room, agent, kind, username)
    # The tools it needs and the tools its buttons call (``catalog_apps.button_tools``).
    needs = dict.fromkeys([*(app_row["requires"].get("mcps") or []), *catalog_apps.button_tools(e["app_json"])])
    mcps = await community_agents_catalog.mcp_plan(
        {"required_mcps": [{"name": n} for n in needs]}, agent, u.is_admin)
    # A tool installed nowhere has no manifest to name it: its row takes the
    # catalog's name the tool list carries.
    plan_labels = {str(m.get("name")): str(m.get("label") or "") for m in mcps if isinstance(m, dict)}
    for need in app_row["requires_status"].get("mcps") or []:
        if need.get("label") == need.get("name") and plan_labels.get(need["name"]):
            need["label"] = plan_labels[need["name"]]
    return {
        "entry": e["slug"], "version": str(e.get("version") or ""), "kind": kind, "sig": e["sig"],
        "title": str(e.get("title") or app_row["title"] or e["slug"]),
        "description": str(e.get("description") or ""), "summary": str(e.get("summary") or ""),
        "has_icon": bool(e.get("icon_url")),
        "highlights": [h for h in e.get("highlights") or [] if isinstance(h, dict)],
        "has_server": e.get("has_server") is True,
        # Who approves, by the manifest the signature proves, the rule the install and the update apply.
        "owner_approval": kind == db_catalog_apps.KIND_USER and template_sig.needs_owner(e["app_json"]),
        "guide": str(e.get("guide") or "").strip(), "row": app_row, "required_mcps": mcps,
        "blueprint_tasks": [{"slug": str(t.get("slug") or ""), "description": str(t.get("description") or ""),
                             "prompt": str(t.get("prompt") or "")}
                            for t in (blueprint or {}).get("tasks") or [] if isinstance(t, dict)],
        "blueprint_triggers": [{"slug": str(t.get("slug") or ""), "handler": str(t.get("handler") or ""),
                                "description": str(t.get("description") or "")}
                               for t in (blueprint or {}).get("triggers") or [] if isinstance(t, dict)],
        "mode_ok": not catalog_apps.mode_refusal(row_agent, kind),
        "slug_free": not taken,
        # The title of the app this agent already holds from this entry, under any name; "" for none.
        "held_as": held_as,
        "room_ok": room,
        "consent_scope": await asyncio.to_thread(_scope_shown, u, agent, entry),
        # An admin who is no member of the agent gets no copy of an app for each member.
        "own_copy": kind != db_catalog_apps.KIND_USER or bool(u.agent_roles.get(agent)),
        "agent_name": str(row_agent.get("display_name") or agent),
        "platform_compat_ok": community_catalog.platform_version_ok(e.get("platform_min_version")),
    }


class InstallAppBody(BaseModel):
    entry: str
    # The signature and the kind the dialog showed: the install refuses an
    # entry that changed either since.
    sig: str
    kind: str
    approve: bool = False
    # The dialog showed the app's own program: only then does the consent
    # cover a server.
    approve_server: bool = False


@router.post("/v1/agents/{agent}/apps/from-community")
async def install_community_app(agent: str, body: InstallAppBody,
                                user: UserContext = Depends(get_current_user)) -> dict:
    """A manager adds a catalog app to an agent they manage."""
    u = _manager(user, agent)
    registry = await _registry("POST /v1/agents/{agent}/apps/from-community")
    try:
        return await catalog_apps.install_entry(
            registry, body.entry, agent=agent, sig=body.sig, kind=body.kind, approve=body.approve,
            approve_server=body.approve_server, u=u)
    except catalog_apps.CatalogAppRefused as exc:
        raise _refused(exc) from exc


class UpdateAppBody(BaseModel):
    # The signature and the kind the update's dialog showed.
    sig: str
    kind: str
    approve: bool = False
    approve_server: bool = False
    # The scope the dialog's box said (the preview's ``consent_scope``): the
    # consent is never wider. None from a dialog that sends none.
    consent_scope: Literal["everyone", "own"] | None = None


@router.post("/v1/agents/{agent}/apps/from-community/{slug}/update")
async def update_community_app(agent: str, slug: str, body: UpdateAppBody,
                               user: UserContext = Depends(get_current_user)) -> dict:
    """A manager updates an app they added alone to the catalog's newer
    version: every untouched copy takes it, an edited one's card offers a
    merge."""
    u = _manager(user, agent)
    registry = await _registry("POST /v1/agents/{agent}/apps/from-community/{slug}/update")
    try:
        return await catalog_apps.update_entry(
            registry, slug, agent=agent, sig=body.sig, kind=body.kind, approve=body.approve,
            approve_server=body.approve_server, u=u, consent_scope=body.consent_scope)
    except catalog_apps.CatalogAppRefused as exc:
        raise _refused(exc) from exc


@router.delete("/v1/agents/{agent}/apps/from-community/{slug}")
async def remove_community_app(agent: str, slug: str, user: UserContext = Depends(get_current_user)) -> dict:
    """A manager takes an app they added alone out of the agent; the copies
    stay as their people's own apps."""
    u = _manager(user, agent)
    try:
        return await catalog_apps.remove_app(agent, slug, u)
    except catalog_apps.CatalogAppRefused as exc:
        raise _refused(exc) from exc

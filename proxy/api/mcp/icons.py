"""``GET /v1/mcps/{name}/icon.png``: an MCP's icon for the dashboard;
``GET /v1/community/agents/{slug}/pictures/{app}.png``: a template app's
picture from the agents catalog (the Browse page's "Apps it brings").

The installed folder's ``icon.png`` first (any category), then, for the
Browse dialog's audience (creators and admins), the community catalog's
icon through :mod:`services.community.community_icons`. Cookie sessions
only: the ``.png`` route is what an ``<img>`` in the dashboard loads.
"""

from __future__ import annotations

import asyncio
import hashlib

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from auth import roles
from auth.providers import UserContext, get_current_user, require_auth, require_user
from services.community import community_icons

router = APIRouter(dependencies=[Depends(require_user)])

# An icon costs one request per hour per browser. A miss is cached for five
# minutes only: the URL never changes, and the MCP may get installed (or its
# folder converged, icon included) in the meantime.
_CACHE_HEADERS = {"Cache-Control": "private, max-age=3600"}
_MISS_HEADERS = {"Cache-Control": "private, max-age=300"}


@router.get("/v1/mcps/{name}/icon.png")
async def mcp_icon(
    name: str,
    request: Request,
    user: UserContext | None = Depends(get_current_user),
) -> Response:
    user = require_auth(user)
    if user.is_api_key:
        raise HTTPException(403, "Dashboard sessions only")
    # Every surface that shows an MCP row asks for a creator, an admin or an
    # agent's manager (api/mcp/mcp_controls.py, agent_mcps.py); anyone else
    # would only learn which MCPs are installed from the answer.
    if not roles.is_creator_or_above(user.role) and roles.MANAGER not in user.agent_roles.values():
        raise HTTPException(403, "MCP managers only")
    if not community_icons.valid_name(name):
        raise HTTPException(404, "No such MCP", headers=_MISS_HEADERS)

    body = await asyncio.to_thread(community_icons.installed_icon, name)
    if body is None and roles.is_creator_or_above(user.role):
        body = await community_icons.catalog_icon(name)
    if body is None:
        raise HTTPException(404, "No icon", headers=_MISS_HEADERS)

    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={**_CACHE_HEADERS, "ETag": etag})
    return Response(content=body, media_type="image/png", headers={**_CACHE_HEADERS, "ETag": etag})


@router.get("/v1/community/agents/{slug}/pictures/{app}.png")
async def template_app_picture(
    slug: str,
    app: str,
    request: Request,
    user: UserContext | None = Depends(get_current_user),
) -> Response:
    """A template app's picture, for the Browse page's audience (creators
    and admins at the dashboard)."""
    from services.community import community_agents_catalog
    user = require_auth(user)
    if user.is_api_key:
        raise HTTPException(403, "Dashboard sessions only")
    if not roles.is_creator_or_above(user.role):
        raise HTTPException(403, "Admin or creator only")
    body = await community_agents_catalog.fetch_picture(slug, app)
    if body is None:
        raise HTTPException(404, "No picture", headers=_MISS_HEADERS)
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={**_CACHE_HEADERS, "ETag": etag})
    return Response(content=body, media_type="image/png", headers={**_CACHE_HEADERS, "ETag": etag})


@router.get("/v1/community/apps/{entry}/icon.png")
async def community_app_icon(
    entry: str,
    request: Request,
    user: UserContext | None = Depends(get_current_user),
) -> Response:
    """An app entry's icon, for the store's audience (the picture's)."""
    from services.community import community_agents_catalog
    user = require_auth(user)
    if user.is_api_key:
        raise HTTPException(403, "Dashboard sessions only")
    if not roles.is_creator_or_above(user.role) and roles.MANAGER not in user.agent_roles.values():
        raise HTTPException(403, "Only a person who manages an agent sees the community's apps.")
    key = community_agents_catalog.entry_icon_path(entry)
    body = await community_agents_catalog.fetch_png(key) if key else None
    if body is None:
        raise HTTPException(404, "No icon", headers=_MISS_HEADERS)
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={**_CACHE_HEADERS, "ETag": etag})
    return Response(content=body, media_type="image/png", headers={**_CACHE_HEADERS, "ETag": etag})


@router.get("/v1/community/apps/{entry}/picture.png")
async def community_app_picture(
    entry: str,
    request: Request,
    user: UserContext | None = Depends(get_current_user),
) -> Response:
    """An app entry's picture, for the store's audience: a creator, an
    admin, or a person who manages an agent (the Apps view's readers)."""
    from services.community import community_agents_catalog
    user = require_auth(user)
    if user.is_api_key:
        raise HTTPException(403, "Dashboard sessions only")
    if not roles.is_creator_or_above(user.role) and roles.MANAGER not in user.agent_roles.values():
        raise HTTPException(403, "Only a person who manages an agent sees the community's apps.")
    body = await community_agents_catalog.fetch_picture("", entry)
    if body is None:
        raise HTTPException(404, "No picture", headers=_MISS_HEADERS)
    etag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={**_CACHE_HEADERS, "ETag": etag})
    return Response(content=body, media_type="image/png", headers={**_CACHE_HEADERS, "ETag": etag})

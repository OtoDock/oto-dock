"""Community MCP + agent-template catalog API.

Powers the dashboard's Browse Community MCPs UI plus the install /
manager-request / admin-approval and community-agent-template flows. Catalog
reads proxy GitHub raw via :mod:`services.community.community_catalog` and
augment each entry with local platform state (installed, enabled_for_agents,
update_available); the admin/manager actions live under
``/v1/admin/community/mcps/...``, ``/v1/agents/{slug}/mcp-requests``, and
``/v1/community/agents/...``.
"""

from __future__ import annotations

import asyncio
import errno
import functools
import logging
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from api._guards import require_creator_or_admin
from auth.providers import (
    UserContext,
    get_current_user,
    require_admin,
    require_human,
    require_user,
)
from core import background
from services.community import community_catalog, community_installer
from services.infra import archive_read

logger = logging.getLogger("otodock.community-api")
router = APIRouter(dependencies=[Depends(require_user)])


# Browse access is for creators and admins: creators see the catalog from
# the agent settings flow, admins from the MCP servers admin page; members
# have neither entry point, so the API stays symmetric with the UI.
_CREATOR_DETAIL = "Admin or creator only"

# A background install that stopped on an error nobody raised on purpose.
_INSTALL_STOPPED = "The install stopped on an unexpected error. The server log has the details."
_DISK_FULL = "The server's disk is full."


def _catalog_refusal(route: str, what: str, url: str, exc: BaseException) -> HTTPException:
    """The 502 of a catalog that could not be read: the sentence by cause,
    the cause in the log (the catalog's own line names the host this server
    must reach)."""
    logger.warning("%s: could not load the %s: %s", route, what, exc)
    return HTTPException(502, community_catalog.load_refusal(what, url, exc))


def _install_failure(exc: Exception) -> str:
    """What a background install's job line and notification say when the
    install raised an error of its own (the traceback is in the log)."""
    if isinstance(exc, OSError) and exc.errno in (errno.ENOSPC, errno.EDQUOT):
        return _DISK_FULL
    if isinstance(exc, archive_read.ArchiveTooLarge):
        return f"The community list could not be read. {exc}"
    return _INSTALL_STOPPED


# ---------------------------------------------------------------------------
# GET /v1/community/mcps
# ---------------------------------------------------------------------------

@router.get("/v1/community/mcps")
async def list_community_mcps(
    agent: str | None = None,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """List every MCP in the community catalog with platform-state augmentation.

    Pass ``?agent=<slug>`` to scope the ``pending_request`` field to that
    agent — the manager-side Browse drawer uses this so a row's Request
    button can flip to "Pending" without an extra round trip. Admin context
    (no ``agent`` param) sets ``pending_request`` to ``None`` everywhere but
    populates ``pending_request_count`` (across all agents).
    """
    require_creator_or_admin(user, detail=_CREATOR_DETAIL)

    if agent and not user.can_manage_agent(agent):
        raise HTTPException(403, "Manager access required for this agent")

    try:
        registry = await community_catalog.fetch_registry()
    except Exception as exc:
        raise _catalog_refusal(
            "GET /v1/community/mcps", "community list", community_catalog.REGISTRY_RAW_URL, exc,
        ) from exc

    installed_versions, enabled_for_agents, pending_requests, installed_manifest_hashes = (
        await community_catalog.collect_local_state()
    )

    augmented = [
        community_catalog.augment_entry(
            entry, installed_versions, enabled_for_agents,
            pending_requests=pending_requests,
            agent_slug=agent,
            installed_manifest_hashes=installed_manifest_hashes,
        )
        for entry in registry.get("mcps", [])
    ]

    return {
        "registry_version": registry.get("registry_version"),
        "updated_at": registry.get("updated_at"),
        "platform_min_version": registry.get("platform_min_version"),
        "fetched_from": community_catalog.REGISTRY_RAW_URL,
        "mcps": augmented,
    }


# ---------------------------------------------------------------------------
# GET /v1/community/mcps/{name}
# ---------------------------------------------------------------------------

@router.get("/v1/community/mcps/{name}")
async def get_community_mcp(
    name: str,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Return the registry entry + manifest + README for one community MCP.

    The registry entry is the catalog summary; the manifest is the full MCP
    descriptor the platform installer would consume; the README is the
    markdown shown in the detail dialog of the Browse UI.
    """
    require_creator_or_admin(user, detail=_CREATOR_DETAIL)

    try:
        registry = await community_catalog.fetch_registry()
    except Exception as exc:
        raise _catalog_refusal(
            "GET /v1/community/mcps/{name}", "community list", community_catalog.REGISTRY_RAW_URL, exc,
        ) from exc

    entry = next(
        (m for m in registry.get("mcps", []) if m.get("name") == name),
        None,
    )
    if entry is None:
        raise HTTPException(404, f"MCP '{name}' not found in community catalog")

    installed_versions, enabled_for_agents, pending_requests, installed_manifest_hashes = (
        await community_catalog.collect_local_state()
    )
    augmented = community_catalog.augment_entry(
        entry, installed_versions, enabled_for_agents,
        pending_requests=pending_requests,
        installed_manifest_hashes=installed_manifest_hashes,
    )

    try:
        manifest = await community_catalog.fetch_manifest(name)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.warning("Failed to fetch manifest for %s: %s", name, exc)
        manifest = None

    try:
        readme = await community_catalog.fetch_readme(name)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        logger.warning("Failed to fetch README for %s: %s", name, exc)
        readme = None

    return {
        "entry": augmented,
        "manifest": manifest,
        "readme": readme,
    }


# ---------------------------------------------------------------------------
# POST /v1/admin/community/mcps/{name}/install  (async background job)
# GET  /v1/admin/community/mcps/installs        (progress poll)
# ---------------------------------------------------------------------------

# The background catalog installs. A stop gives one the jobs' short grace and
# then cancels it: a 900s image pull never holds the stop, and an install cut
# there is the same outcome as a mid-install process kill, which the catalog
# tolerates.
INSTALL_OWNER = "catalog-install"


async def _notify_install_failed(name: str, error: str, admin_sub: str) -> None:
    """Durable failure notification for a direct admin catalog install.

    The manager-request/approve flow has its own ``_notify_request_failed``; the
    direct Browse→Install path had none (it surfaced failures synchronously via
    the HTTP error). Now that it's a background job, reuse the same notification
    machinery so the rollback reason reaches the admin even if the drawer closed.
    Success fires nothing — a completed install is self-evident (the catalog flips
    to Installed).
    """
    from services.notifications import notification_manager
    body = (
        f"**{name}** was not installed, and nothing was changed. "
        f"You can try again from Browse Community MCPs."
    )
    excerpt = (error or "")[:300]
    if excerpt:
        body += f"\n\n```\n{excerpt}\n```"
    await notification_manager.fire_notification(
        title="MCP install failed",
        body=body,
        # Platform severity vocabulary is info/success/warning/danger —
        # "error" renders unstyled and plays no sound.
        severity="warning",
        scope="user",
        target=admin_sub,
        source="mcp",
        source_id=f"install:{name}",
    )


async def _run_catalog_install(name: str, admin_sub: str) -> None:
    """Background worker: run the install, drive the progress registry, and fire
    a failure notification on error. Holds the per-MCP install lock for the whole
    pipeline so it can't race the approve-request path on the install dir.
    """
    from core.credentials import catalog_install_registry

    async def _progress(ev: dict) -> None:
        await catalog_install_registry.update(
            name, phase=ev.get("phase"), pct=ev.get("pct"), message=ev.get("message"),
        )

    try:
        async with catalog_install_registry.lock_for(name):
            result = await community_installer.install_from_catalog(
                name, progress_cb=_progress,
            )
        await catalog_install_registry.finish(name, result)
        logger.info(
            "Installed community MCP %s v%s (status=%s)",
            result.get("name"), result.get("version"), result.get("status"),
        )
        # A reinstall may have changed the tools' labels: listed again for the
        # Outside people picks (a first install has no agent to list through).
        from services.mcp import tool_listing
        tool_listing.schedule_after_install(name)
    except HTTPException as exc:
        msg = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        await catalog_install_registry.fail(name, msg)
        await _notify_install_failed(name, msg, admin_sub)
    except Exception as exc:
        logger.exception("Background install of %s failed", name)
        msg = _install_failure(exc)
        await catalog_install_registry.fail(name, msg)
        await _notify_install_failed(name, msg, admin_sub)


@router.post("/v1/admin/community/mcps/{name}/install")
async def install_community_mcp(
    name: str,
    user: UserContext = Depends(get_current_user),
) -> JSONResponse:
    """Start a background install (or update) of a community MCP from the catalog.

    Admin only. Returns ``202`` immediately with the running job; the dashboard
    polls ``GET /v1/admin/community/mcps/installs`` for progress and renders a
    per-MCP bar. A double-click or a second admin hitting the same MCP joins the
    existing job (no second install). The pipeline (validation, copy, npm/pip/
    docker, rollback on failure) runs in the background and completes even if the
    page is closed; failures fire a durable notification.
    """
    require_admin(user)
    from core.credentials import catalog_install_registry

    # Confirm the MCP exists in the catalog (precise 404) and capture its
    # runtime/label for the job's display before kicking off the background work.
    try:
        registry = await community_catalog.fetch_registry()
    except Exception as exc:
        raise _catalog_refusal(
            "POST /v1/admin/community/mcps/{name}/install", "community list",
            community_catalog.REGISTRY_RAW_URL, exc,
        ) from exc
    entry = next((m for m in registry.get("mcps", []) if m.get("name") == name), None)
    if entry is None:
        raise HTTPException(404, f"MCP '{name}' not found in community catalog")

    job, is_new = await catalog_install_registry.start(
        name,
        triggered_by=user.sub,
        runtime=entry.get("runtime", ""),
        label=entry.get("label") or name,
    )
    if is_new:
        background.spawn(_run_catalog_install(name, user.sub), name=name, owner=INSTALL_OWNER,
                         at_stop=background.FINISH)

    return JSONResponse(
        status_code=202, content={"job": job.to_dict(), "started": is_new},
    )


@router.get("/v1/admin/community/mcps/installs")
async def list_catalog_installs(
    user: UserContext = Depends(get_current_user),
) -> dict:
    """In-flight + recently-completed catalog installs. Admin only.

    The Browse drawer polls this (~1.5s) while open to render per-MCP progress
    bars. Terminal jobs linger briefly (catalog_install_registry retention) so a
    poll reliably catches the done/failed state. Admin-global, like the existing
    ``/v1/admin/mcp-requests`` list.
    """
    require_admin(user)
    from core.credentials import catalog_install_registry
    return {"installs": [j.to_dict() for j in catalog_install_registry.snapshot()]}


# ---------------------------------------------------------------------------
# Community skills catalog (standalone skill packages)
# ---------------------------------------------------------------------------

@router.get("/v1/community/skills")
async def list_community_skills(
    agent: str | None = None,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """List the community-skills catalog with platform-state augmentation.

    Mirrors ``GET /v1/community/mcps`` (same augmentation + ``?agent=``
    scoping) with one deliberate difference: an unreachable, uncached
    registry degrades to an EMPTY catalog with ``catalog_unreachable: true``
    instead of a 502 — the Skills tab renders a banner, never an error.
    """
    require_creator_or_admin(user, detail=_CREATOR_DETAIL)
    if agent and not user.can_manage_agent(agent):
        raise HTTPException(403, "Manager access required for this agent")

    registry = await community_catalog.fetch_skills_registry()
    installed_versions, enabled_for_agents, pending_requests, installed_manifest_hashes = (
        await community_catalog.collect_local_state()
    )
    augmented = [
        community_catalog.augment_entry(
            entry, installed_versions, enabled_for_agents,
            pending_requests=pending_requests,
            agent_slug=agent,
            installed_manifest_hashes=installed_manifest_hashes,
        )
        for entry in registry.get("skills", [])
    ]
    return {
        "registry_version": registry.get("registry_version"),
        "updated_at": registry.get("updated_at"),
        "platform_min_version": registry.get("platform_min_version"),
        "fetched_from": community_catalog.SKILLS_REGISTRY_RAW_URL,
        "catalog_unreachable": bool(registry.get("catalog_unreachable")),
        "catalog_refused": registry.get("catalog_refused") or None,
        "skills": augmented,
    }


@router.get("/v1/community/skills/{name}")
async def get_community_skill(
    name: str,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Registry entry + manifest + README for one community skill package."""
    require_creator_or_admin(user, detail=_CREATOR_DETAIL)

    registry = await community_catalog.fetch_skills_registry()
    entry = next(
        (s for s in registry.get("skills", []) if s.get("name") == name), None,
    )
    if entry is None:
        if registry.get("catalog_refused"):
            raise HTTPException(502, registry["catalog_refused"])
        raise HTTPException(404, f"Skill package '{name}' not found in skills catalog")

    installed_versions, enabled_for_agents, pending_requests, installed_manifest_hashes = (
        await community_catalog.collect_local_state()
    )
    augmented = community_catalog.augment_entry(
        entry, installed_versions, enabled_for_agents,
        pending_requests=pending_requests,
        installed_manifest_hashes=installed_manifest_hashes,
    )
    try:
        manifest = await community_catalog.fetch_skills_manifest(name)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        manifest = None
    try:
        readme = await community_catalog.fetch_skills_readme(name)
    except (httpx.HTTPError, httpx.InvalidURL):
        readme = ""
    return {"entry": augmented, "manifest": manifest, "readme": readme}


async def _run_skill_catalog_install(name: str, admin_sub: str) -> None:
    """Background worker for a skills-catalog install (mirrors the MCP twin;
    shares the job registry — package/MCP names can't collide by install-time
    guard, so job keys stay unique)."""
    from core.credentials import catalog_install_registry
    from services.community import skills_installer

    async def _progress(ev: dict) -> None:
        await catalog_install_registry.update(
            name, phase=ev.get("phase"), pct=ev.get("pct"), message=ev.get("message"),
        )

    try:
        async with catalog_install_registry.lock_for(name):
            result = await skills_installer.install_skill_package_from_catalog(
                name, progress_cb=_progress,
            )
        await catalog_install_registry.finish(name, result)
        logger.info(
            "Installed community skill package %s v%s (status=%s)",
            result.get("name"), result.get("version"), result.get("status"),
        )
    except HTTPException as exc:
        msg = exc.detail if isinstance(exc.detail, str) else str(exc.detail)
        await catalog_install_registry.fail(name, msg)
        await _notify_install_failed(name, msg, admin_sub)
    except Exception as exc:
        logger.exception("Background skill install of %s failed", name)
        msg = _install_failure(exc)
        await catalog_install_registry.fail(name, msg)
        await _notify_install_failed(name, msg, admin_sub)


@router.post("/v1/admin/community/skills/{name}/install")
async def install_community_skill(
    name: str,
    user: UserContext = Depends(get_current_user),
) -> JSONResponse:
    """Start a background install (or update) of a skill package. Admin only.

    Same 202 + job semantics as the MCP install endpoint; progress rides the
    same job registry, polled via either installs listing.
    """
    require_admin(user)
    from core.credentials import catalog_install_registry

    registry = await community_catalog.fetch_skills_registry()
    entry = next(
        (s for s in registry.get("skills", []) if s.get("name") == name), None,
    )
    if entry is None:
        if registry.get("catalog_unreachable"):
            raise HTTPException(502, registry.get("catalog_refused") or "Skills catalog is unreachable")
        raise HTTPException(404, f"Skill package '{name}' not found in skills catalog")

    job, is_new = await catalog_install_registry.start(
        name,
        triggered_by=user.sub,
        runtime="none",
        label=entry.get("label") or name,
    )
    if is_new:
        background.spawn(_run_skill_catalog_install(name, user.sub), name=name, owner=INSTALL_OWNER,
                         at_stop=background.FINISH)

    return JSONResponse(
        status_code=202, content={"job": job.to_dict(), "started": is_new},
    )


@router.get("/v1/admin/community/skills/installs")
async def list_skill_catalog_installs(
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Alias of the shared install-jobs snapshot (jobs are keyed by name and
    names are unique across both catalogs)."""
    require_admin(user)
    from core.credentials import catalog_install_registry
    return {"installs": [j.to_dict() for j in catalog_install_registry.snapshot()]}


# ---------------------------------------------------------------------------
# Manager request flow
# ---------------------------------------------------------------------------

class CreateRequestBody(BaseModel):
    mcp_name: str
    # Optional human justification — surfaced on the admin Requests page +
    # in the per-admin notification body. The ``mcps-mcp`` MCP tool marks
    # this required (LLMs compose context-aware reasons cheaply); the UI
    # treats it as optional to keep the manager flow low-friction.
    reason: str = ""
    # Which catalog the requested name lives in: 'mcp' (community-mcps,
    # default) or 'skill' (community-skills). Drives validation here and the
    # installer dispatch in approve_request.
    kind: str = "mcp"


class AdminResolveBody(BaseModel):
    admin_note: str = ""
    # Approve only: attach the requesting agent to THIS instance of the MCP
    # instead of the automatic pick (catch-all / already-attached / lowest-id).
    # Rejected with 400 when the instance doesn't belong to the request's MCP
    # or the MCP is auto-mode. None = today's automatic behavior, which also
    # keeps the instance-save auto-retry hook's call shape unchanged.
    instance_id: int | None = None


def _derive_mcp_display_info(mcp_names: set[str]) -> dict[str, dict]:
    """Per-MCP registry+instance info for request rows — one manifest lookup
    and (for explicit-mode) one instance query per DISTINCT MCP, never per
    row, so the 200-row admin listing stays two queries deep. Synchronous;
    call via ``asyncio.to_thread``."""
    from services.mcp import mcp_registry
    from storage.mcp import mcp_store

    info: dict[str, dict] = {}
    for name in mcp_names:
        manifest = mcp_registry.get_manifest(name)
        if manifest is None:
            info[name] = {"assignment_mode": None, "instances": []}
            continue
        mode = getattr(manifest, "assignment_mode", "auto")
        info[name] = {
            "assignment_mode": mode,
            "instances": mcp_store.get_mcp_instances(name) if mode == "explicit" else [],
        }
    return info


def _augment_request_row(row: dict, mcp_info: dict[str, dict]) -> dict:
    """Normalise a request row for the API response and add derived,
    never-persisted display fields:

    - ``assignment_mode`` — "auto" | "explicit" from the live manifest, or
      ``None`` when the MCP isn't installed (nothing to derive from yet).
    - ``needs_instance`` — True for an OPEN request on an installed
      explicit-mode MCP that no instance currently authorizes the agent for.
      This is the "not actually failed" half of ``install_failed``: the
      install went fine, only admin instance work remains. Derived at read
      time so it can never go stale — the moment an instance covers the
      agent it flips off (and the instance-save hook usually auto-retries
      the request in the same breath).
    - ``instance_count`` — how many instances exist for the MCP (drives the
      dashboard's selector-vs-create-guidance choice without an extra call).
    """
    from storage.mcp import mcp_request_store

    out = {
        **row,
        # Coerce SERIAL id to int just in case psycopg returned ``str`` (it
        # doesn't normally, but the API contract is explicit).
        "id": int(row["id"]),
        "assignment_mode": None,
        "needs_instance": False,
        "instance_count": 0,
    }
    if (row.get("kind") or "mcp") != "mcp":
        return out
    info = mcp_info.get(row["mcp_name"]) or {"assignment_mode": None, "instances": []}
    out["assignment_mode"] = info["assignment_mode"]
    if info["assignment_mode"] != "explicit":
        return out
    instances = info["instances"]
    out["instance_count"] = len(instances)
    if row.get("status") in mcp_request_store.OPEN_STATES:
        agent = row["agent_slug"]
        covered = any(
            i.get("assigned_to_all") or agent in (i.get("agents") or [])
            for i in instances
        )
        out["needs_instance"] = not covered
    return out


async def _augmented_rows(rows: list[dict]) -> list[dict]:
    """Augment request rows with the derived display fields (see
    :func:`_augment_request_row`). Batches the registry/instance lookups per
    distinct MCP and runs them off the event loop."""
    names = {r["mcp_name"] for r in rows if (r.get("kind") or "mcp") == "mcp"}
    info = await asyncio.to_thread(_derive_mcp_display_info, names) if names else {}
    return [_augment_request_row(r, info) for r in rows]


async def _augmented_row(row: dict) -> dict:
    return (await _augmented_rows([row]))[0]


@router.post("/v1/agents/{slug}/mcp-requests")
async def create_mcp_request(
    slug: str,
    body: CreateRequestBody,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Create an MCP assignment request for an agent.

    Manager flow: creates a pending row, notifies every admin. Admin then
    approves via ``POST /v1/admin/mcp-requests/{id}/approve``.

    Admin flow: the request is **auto-approved inline** — same
    ``approve_request`` orchestration runs synchronously, returning the
    resolved row (``installed`` on success, ``install_failed`` with an
    ``admin_note`` for explicit-mode MCPs missing instance config).
    Skips the queue + admin notification entirely so the admin doesn't
    end up approving their own requests through the dashboard. The
    ``reason`` field is still persisted (audit trail), even though no
    second pair of eyes will read it.

    The MCP must exist in the catalog. If already enabled on the agent
    we 409 (nothing to do).
    """
    if not user:
        raise HTTPException(403, "Authentication required")
    if not user.can_manage_agent(slug):
        raise HTTPException(403, "Manager access required for this agent")

    if body.kind not in ("mcp", "skill"):
        raise HTTPException(400, f"Invalid request kind: {body.kind!r}")

    # Confirm the target exists (defense against drive-by POSTs). Skills
    # validate against the skills catalog. MCPs are accepted when they are
    # EITHER installed on this platform — which covers zip/manual installs
    # that were never published to the community catalog; approval skips the
    # install step and runs the same instance-authorization cascade — OR
    # present in the community catalog (the not-yet-installed case). The
    # local manifest check answers first, so a catalog outage cannot 502 a
    # request for an MCP that is already on disk.
    if body.kind == "skill":
        skills_registry = await community_catalog.fetch_skills_registry()
        if not any(s.get("name") == body.mcp_name
                   for s in skills_registry.get("skills", [])):
            if skills_registry.get("catalog_refused"):
                raise HTTPException(502, skills_registry["catalog_refused"])
            raise HTTPException(
                404,
                f"Skill package '{body.mcp_name}' not found in skills catalog",
            )
    else:
        from services.mcp import mcp_manifest_types, mcp_registry
        installed = await asyncio.to_thread(mcp_registry.get_manifest, body.mcp_name)
        if installed is not None and installed.assignment_mode == mcp_manifest_types.ASSIGNMENT_PLATFORM:
            raise HTTPException(409, mcp_manifest_types.PLATFORM_NOT_REQUESTABLE)
        if installed is None:
            try:
                registry = await community_catalog.fetch_registry()
            except Exception as exc:
                raise _catalog_refusal(
                    "POST /v1/agents/{slug}/mcp-requests", "community list",
                    community_catalog.REGISTRY_RAW_URL, exc,
                ) from exc
            if not any(m.get("name") == body.mcp_name for m in registry.get("mcps", [])):
                raise HTTPException(
                    404,
                    f"MCP '{body.mcp_name}' is neither installed on this "
                    f"platform nor in the community catalog",
                )

    # Short-circuit when the MCP is already enabled on the agent — no need to
    # bother the admin.
    from storage.mcp import mcp_request_store, mcp_store
    current = await asyncio.to_thread(mcp_store.get_manager_enabled_mcps, slug)
    if body.mcp_name in current:
        raise HTTPException(409, f"{body.mcp_name} is already turned on for this agent.")

    try:
        row = await asyncio.to_thread(
            mcp_request_store.create_request,
            body.mcp_name, slug, user.sub,
            (body.reason or "").strip(),
            None,
            body.kind,
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc

    if user.is_admin:
        # Admin requester → no queue paperwork; resolve inline.
        # ``approve_request`` handles the full cascade (install if
        # missing → attach to instance for explicit-mode MCPs → enable
        # for agent → notification to the requester). For an admin
        # requesting on their own behalf, the requester notification
        # they get back to themselves is the same "request approved"
        # they'd get for a manager-flow approval — small price for a
        # uniform code path.
        try:
            resolved = await community_installer.approve_request(
                row["id"], user.sub,
                admin_note="Approved at once, since an admin asked for it.",
            )
        except HTTPException:
            raise
        except Exception as exc:
            logger.exception("Admin auto-approve failed for %s", row["id"])
            raise HTTPException(
                500,
                "Your request was saved, but its approval stopped on an error. "
                "The server log has the details.",
            ) from exc
        return await _augmented_row(resolved)

    # Manager flow: queue + notify every admin.
    await community_installer.notify_request_created(row)
    return await _augmented_row(row)


@router.get("/v1/agents/{slug}/mcp-requests")
async def list_agent_mcp_requests(
    slug: str,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """List MCP requests for one agent. Managers see only their own; admins see all."""
    if not user:
        raise HTTPException(403, "Authentication required")
    if not user.can_manage_agent(slug):
        raise HTTPException(403, "Manager access required for this agent")

    from storage.mcp import mcp_request_store
    requested_by = None if user.is_admin else user.sub
    rows = await asyncio.to_thread(
        mcp_request_store.list_requests_for_agent, slug, requested_by,
    )
    return {"requests": await _augmented_rows(rows)}


@router.post("/v1/agents/{slug}/mcp-requests/{request_id}/cancel")
async def cancel_mcp_request(
    slug: str,
    request_id: int,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Manager cancels their own pending request before approval."""
    if not user:
        raise HTTPException(403, "Authentication required")
    if not user.can_manage_agent(slug):
        raise HTTPException(403, "Manager access required for this agent")

    updated = await community_installer.cancel_request(request_id, user.sub)
    if updated["agent_slug"] != slug:
        # Don't leak request IDs from other agents.
        raise HTTPException(404, f"Request {request_id} not found on agent {slug}")
    return await _augmented_row(updated)


@router.get("/v1/admin/mcp-requests")
async def list_admin_mcp_requests(
    open_only: bool = False,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """All requests across all agents. Admin only."""
    require_admin(user)
    from storage.mcp import mcp_request_store
    if open_only:
        rows = await asyncio.to_thread(mcp_request_store.list_open_requests)
    else:
        rows = await asyncio.to_thread(mcp_request_store.list_all_requests)
    pending = await asyncio.to_thread(mcp_request_store.count_pending)
    return {
        "requests": await _augmented_rows(rows),
        "pending_count": pending,
    }


@router.post("/v1/admin/mcp-requests/{request_id}/approve")
async def approve_mcp_request(
    request_id: int,
    body: AdminResolveBody,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Approve a pending request: install if needed + enable for agent. Admin only.

    Also serves as the retry endpoint when the request is in ``install_failed``
    state — re-runs the install path with the same request id.

    ``body.instance_id`` (optional, explicit-mode MCPs only) attaches the
    requesting agent to that specific instance instead of the automatic pick.
    """
    require_admin(user)
    updated = await community_installer.approve_request(
        request_id, user.sub, admin_note=body.admin_note,
        instance_id=body.instance_id,
    )
    return await _augmented_row(updated)


@router.post("/v1/admin/mcp-requests/{request_id}/reject")
async def reject_mcp_request(
    request_id: int,
    body: AdminResolveBody,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Reject a pending request with an optional explanatory note. Admin only."""
    require_admin(user)
    updated = await community_installer.reject_request(
        request_id, user.sub, admin_note=body.admin_note,
    )
    return await _augmented_row(updated)


# ---------------------------------------------------------------------------
# Community agents catalog
# ---------------------------------------------------------------------------

# What the agents list answers of each catalog app: never its documents.
_APP_WORDS = ("slug", "version", "kind", "sig", "title", "description", "summary", "tags", "category",
              "deprecated")

@router.get("/v1/community/agents")
async def list_community_agents(
    user: UserContext = Depends(get_current_user),
) -> dict:
    """List every agent template in the community-agents catalog, and the
    catalog's apps (``apps``).

    Each entry is augmented with ``installed_as`` — the list of agent slugs
    on this platform that were installed from this template.
    """
    require_creator_or_admin(user, detail=_CREATOR_DETAIL)
    from services.community import community_agents_catalog

    try:
        registry = await community_agents_catalog.fetch_registry()
    except Exception as exc:
        raise _catalog_refusal(
            "GET /v1/community/agents", "community agents",
            community_agents_catalog.REGISTRY_RAW_URL, exc,
        ) from exc

    installed_as = await community_agents_catalog.collect_local_state()
    from services.community import community_agent_updater
    versions = await community_agent_updater.installed_versions()
    augmented = []
    for entry in registry.get("agents", []):
        a = community_agents_catalog.augment_entry(entry, installed_as)
        # One template is often several agents: each with its version and
        # whether the catalog is newer.
        a["installed"] = []
        for slug in a.get("installed_as") or []:
            found = community_agent_updater.detect(
                {"community_template": entry.get("slug"),
                 "community_template_version": versions.get(slug, {}).get("version", "")}, entry)
            # A version this platform cannot take is never offered as an update.
            a["installed"].append({"agent_slug": slug, "version": versions.get(slug, {}).get("version", ""),
                                   "update_available": found["update_available"],
                                   "compat_ok": found["compat_ok"]})
        augmented.append(a)
    # Each tool a card lists by the name a person reads.
    labels = await community_agents_catalog.mcp_labels(sorted({
        m["name"] for a in augmented for m in a.get("required_mcps") or [] if isinstance(m, dict) and m.get("name")}))
    for a in augmented:
        a["required_mcps"] = [{**m, "label": labels.get(str(m.get("name")), m.get("name"))} if isinstance(m, dict) else m
                              for m in a.get("required_mcps") or []]
    from services.community import catalog_apps
    return {
        "registry_version": registry.get("registry_version"),
        "updated_at": registry.get("updated_at"),
        "platform_min_version": registry.get("platform_min_version"),
        "fetched_from": community_agents_catalog.REGISTRY_RAW_URL,
        "agents": augmented,
        # The catalog's apps beside its templates, in the words a session's
        # search names one by in a template's apps.json. A read only: the
        # install, the preview and the update are a person's
        # (api/mcp/community_apps.py).
        "apps": [{**{k: e.get(k) for k in _APP_WORDS},
                  "platform_compat_ok": community_catalog.platform_version_ok(e.get("platform_min_version"))}
                 for e in catalog_apps.registry_entries(registry)],
    }


# ---------------------------------------------------------------------------
# Template updates
# ---------------------------------------------------------------------------

class ApplyTemplateUpdateBody(BaseModel):
    from_version: str
    approve_apps: dict[str, str] | None = None
    approve_checks: dict[str, str] | None = None
    # The apps whose server the dialog showed: only for those does the
    # consent let a server reach a copy that runs none.
    approve_servers: list[str] | None = None
    # The new persona's hash the plan answered: another text is refused.
    persona_sha256: str
    # The scope the dialog's box said (the plan's ``consent_scope``): the
    # consent is never wider. None from a dialog that sends none.
    consent_scope: Literal["everyone", "own"] | None = None


class TakeNewVersionBody(BaseModel):
    new_path: str


class WeeklyBody(BaseModel):
    on: bool


UPDATE_REFUSAL = "Only a manager of this agent can update it"
PERSONA_REFUSAL = "Only a manager of this agent can read its persona."


def _require_updater(user: UserContext | None, agent_slug: str,
                     refusal: str = UPDATE_REFUSAL) -> UserContext:
    """A person at the dashboard who manages this agent, whatever their
    platform role (an admin manages every agent): a manager runs the agent
    entirely, and an update installs nothing an admin has not allowed — a
    non-admin's MCP cascade only requests — while the consent it records
    reaches what their role may approve: the shared apps and their own copy,
    or every copy over a version the catalog check proved (decision 74)."""
    u = require_human(user)
    if not u.can_manage_agent(agent_slug):
        raise HTTPException(403, refusal)
    return u


@router.post("/v1/agents/{agent_slug}/update-template/plan")
async def plan_template_update(
    agent_slug: str,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """What updating this agent to the catalog's version would replace, add
    and keep, plus the consent lines of the new version's apps and checks.
    Reads only."""
    u = _require_updater(user, agent_slug)
    from services.community import community_agent_updater
    return await community_agent_updater.plan(agent_slug, u.sub, u.role)


@router.post("/v1/agents/{agent_slug}/update-template", status_code=202)
async def apply_template_update(
    agent_slug: str,
    body: ApplyTemplateUpdateBody,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Run the update as a job (202 with its id): the report reaches the
    presser by notification and ``…/update-template/status``. 409 when the
    agent moved since the plan, the catalog's persona is not the one the plan
    showed, or an update is already running."""
    u = _require_updater(user, agent_slug)
    from services.community import community_agent_updater
    return await community_agent_updater.apply(
        agent_slug, u.sub, u.role, from_version=body.from_version,
        app_consent=body.approve_apps, check_consent=body.approve_checks,
        persona_sha256=body.persona_sha256, server_consent=body.approve_servers,
        consent_scope=body.consent_scope)


@router.get("/v1/agents/{agent_slug}/update-template/status")
async def template_update_status(
    agent_slug: str,
    user: UserContext = Depends(get_current_user),
) -> dict:
    if not user:
        raise HTTPException(403, "Authentication required")
    if not user.can_manage_agent(agent_slug):
        raise HTTPException(403, "Only a manager of this agent can see its updates")
    from services.community import community_agent_updater
    return community_agent_updater.status(agent_slug)


@router.post("/v1/agents/{agent_slug}/update-template/take")
async def take_new_version(
    agent_slug: str,
    body: TakeNewVersionBody,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """"Update this file" of a piece an update kept: the copy stored
    beside it replaces the live one."""
    u = _require_updater(user, agent_slug)
    from services.community import community_agent_updater
    return await community_agent_updater.take(agent_slug, body.new_path, u.sub, u.role)


async def _persona_agent(user: UserContext | None, agent_slug: str) -> UserContext:
    """A person at the dashboard who manages this agent, as for its updates:
    the persona is ``config/``'s, which only its managers read."""
    from storage.agents import agent_store
    u = _require_updater(user, agent_slug, PERSONA_REFUSAL)
    if not await asyncio.to_thread(agent_store.agent_exists, agent_slug):
        raise HTTPException(404, "no such agent")
    return u


@router.get("/v1/agents/{agent_slug}/persona")
async def get_persona(
    agent_slug: str,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """The agent's persona as a manager reads it: the community's part, read
    only, whether ``agent.md`` holds text of its own, and the kept texts."""
    await _persona_agent(user, agent_slug)
    from services.community import community_persona
    return await asyncio.to_thread(community_persona.view, agent_slug)


@router.get("/v1/agents/{agent_slug}/persona/kept/{row_id}")
async def get_kept_persona(
    agent_slug: str,
    row_id: int,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """One kept text and its difference with the text that came after it."""
    await _persona_agent(user, agent_slug)
    from services.community import community_persona
    try:
        return await asyncio.to_thread(community_persona.kept_text, agent_slug, row_id)
    except community_persona.PersonaError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.put("/v1/agents/{agent_slug}/persona/weekly")
async def set_persona_weekly(
    agent_slug: str,
    body: WeeklyBody,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Whether the weekly update takes a new version of this agent by
    itself: a manager's or an admin's choice."""
    await _persona_agent(user, agent_slug)
    from storage.agents import agent_store
    if not await asyncio.to_thread(agent_store.set_weekly_persona_update, agent_slug, body.on):
        raise HTTPException(404, "no such agent")
    return {"weekly": body.on}


@router.get("/v1/community/agents/{template_slug}")
async def get_community_agent(
    template_slug: str,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Return the registry entry + manifest + README for one template."""
    require_creator_or_admin(user, detail=_CREATOR_DETAIL)
    from services.community import community_agents_catalog

    try:
        registry = await community_agents_catalog.fetch_registry()
    except Exception as exc:
        raise _catalog_refusal(
            "GET /v1/community/agents/{template_slug}", "community agents",
            community_agents_catalog.REGISTRY_RAW_URL, exc,
        ) from exc

    entry = next(
        (a for a in registry.get("agents", []) if a.get("slug") == template_slug),
        None,
    )
    if not entry:
        raise HTTPException(404, f"Template '{template_slug}' not in catalog")

    try:
        manifest = await community_agents_catalog.fetch_manifest(template_slug)
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        logger.warning("manifest fetch failed for %s: %s", template_slug, exc)
        manifest = None
    try:
        readme = await community_agents_catalog.fetch_readme(template_slug)
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        logger.warning("readme fetch failed for %s: %s", template_slug, exc)
        readme = ""

    installed_as = await community_agents_catalog.collect_local_state()
    return {
        "entry": community_agents_catalog.augment_entry(entry, installed_as),
        "manifest": manifest,
        "readme": readme,
    }


@router.get("/v1/community/agents/{template_slug}/preview")
async def preview_community_agent_install(
    template_slug: str,
    target_slug: str | None = None,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Dry-run the install — show which MCPs are ready vs. need admin work.

    Used by the unified ``AgentInstallModal`` to render the cascade preview
    before the user commits.
    """
    require_creator_or_admin(user, detail=_CREATOR_DETAIL)
    from services.community import (
        community_agents_catalog,
        community_department_sets,
        department_set_installer,
    )
    from storage.agents import agent_store

    try:
        registry = await community_agents_catalog.fetch_registry()
    except Exception as exc:
        raise _catalog_refusal(
            "GET /v1/community/agents/{template_slug}/preview", "community agents",
            community_agents_catalog.REGISTRY_RAW_URL, exc,
        ) from exc

    entry = next(
        (a for a in registry.get("agents", []) if a.get("slug") == template_slug),
        None,
    )
    if not entry:
        raise HTTPException(404, f"Template '{template_slug}' not in catalog")

    proposed_slug = target_slug or template_slug
    slug_taken = (agent_store.reserved_slug_refusal(proposed_slug) is not None
                  or await asyncio.to_thread(agent_store.agent_exists, proposed_slug))
    suggested = None
    if slug_taken:
        from services.community.community_agent_installer import _propose_free_slug
        suggested = await asyncio.to_thread(_propose_free_slug, proposed_slug)

    # The MCPs classified, the apps and checks the template ships the way
    # the approval card shows them (the consent signatures),
    # and the offer when the template belongs to a set whose other members
    # the person holds as standalone agents (department_set_installer.offer_for).
    mcp_status = await community_agents_catalog.mcp_plan(entry, proposed_slug, user.is_admin)
    apps, checks = community_department_sets.consent_preview(entry)
    offer = await asyncio.to_thread(department_set_installer.offer_for, registry, template_slug, user)
    return {
        "template_slug": template_slug,
        "target_slug": proposed_slug,
        "slug_available": not slug_taken,
        "suggested_slug": suggested,
        "required_mcps": mcp_status,
        "will_create_tasks_agent_scope": sum(
            1 for t in (entry.get("tasks_agent_scope") or [])
        ),
        "platform_compat_ok": community_catalog.platform_version_ok(
            entry.get("platform_min_version"),
        ),
        "apps": apps,
        "checks": checks,
        # Whose copies the caller's consent may cover: an admin's every
        # member's, anyone else's the shared apps and their own copy.
        "consent_scope": "everyone" if user.is_admin else "own",
        "set": offer,
    }


@router.post("/v1/admin/agents/{slug}/reseed-template-items")
async def admin_reseed_template_items(
    slug: str,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Re-fire :func:`on_user_added_to_agent` for every user currently attached.

    Recovery path. Useful when per-user seeding failed mid-loop
    during a default-attach pass (a partial transaction left some users
    with their items, others without) or when an admin manually pruned
    items that should be re-seeded.

    Idempotent: each per-user seed call hits ``idx_dyn_tasks_tpl_user`` /
    ``idx_triggers_tpl_user`` / ``idx_notifs_tpl_user`` so existing items
    don't get duplicated. Returns the sum of newly-seeded items across
    all users; a member's missing per-user apps are queued for the seeder
    (``apps`` counts the queued ones, the worker reports a failure by
    notification).

    Admin only — a person, not a bearer.
    """
    require_admin(user)
    from services.community import community_agent_installer
    from storage import database as user_store
    from storage.agents import agent_store

    if not await asyncio.to_thread(agent_store.agent_exists, slug):
        raise HTTPException(404, f"Agent '{slug}' not found")
    agent = await asyncio.to_thread(agent_store.get_agent, slug)
    if not agent or not agent.get("community_template"):
        raise HTTPException(
            400,
            f"Agent '{slug}' was not installed from a community template, "
            "so there is nothing to restore.",
        )
    if not await asyncio.to_thread(agent_store.get_community_template_data, slug):
        raise HTTPException(
            400,
            f"Agent '{slug}' has no saved template data. Reinstall the "
            "template, then try again.",
        )

    pairs = await asyncio.to_thread(user_store.get_agent_users, slug)
    totals = {"tasks": 0, "triggers": 0, "notifications": 0, "dashboards": 0, "apps": 0,
              "users": len(pairs)}
    per_user: list[dict] = []
    for pair in pairs:
        sub = pair["sub"]
        role = pair["agent_role"]
        try:
            counts = await asyncio.to_thread(
                # Recovery must not resurrect per-user onboarding: a missing
                # user-setup copy means that user COMPLETED it.
                functools.partial(
                    community_agent_installer.on_user_added_to_agent,
                    slug, sub, role, seed_user_setup=False,
                ),
            )
        except Exception:
            logger.exception("reseed failed for (%s, %s)", slug, sub)
            per_user.append({
                "sub": sub, "role": role,
                "error": "Could not restore this person's items. The server log has the details.",
            })
            continue
        for key in ("tasks", "triggers", "notifications", "dashboards", "apps"):
            totals[key] += counts.get(key, 0)
        per_user.append({"sub": sub, "role": role, **counts})

    logger.info("Admin reseed for %s: %s", slug, totals)
    return {"agent_slug": slug, "totals": totals, "per_user": per_user}


class InstallFromCommunityBody(BaseModel):
    template_slug: str
    target_slug: str | None = None  # default to template_slug
    display_name: str | None = None  # default to the template's
    manager_user: str | None = None  # admin-only: install on behalf of someone
    # The dialog's consent: the
    # signature the caller saw per app and check they approve.
    approve_apps: dict[str, str] | None = None
    approve_checks: dict[str, str] | None = None
    approve_servers: list[str] | None = None  # the apps whose server the dialog showed
    # The offer taken (department_set_installer.place_from_set): the set's slug and the
    # department's name; the new agent and the person's standalone agents
    # of the set are placed after the install.
    department_set: dict[str, str] | None = None


@router.post("/v1/agents/install-from-community")
async def install_from_community(
    body: InstallFromCommunityBody,
    user: UserContext = Depends(get_current_user),
) -> dict:
    """Install a community-agents template into a new agent.

    A person at the dashboard (never a bearer: the consent it may carry
    approves apps, the decision ``/v1/apps/{id}/approve`` reserves for a
    human), creator or admin. Cascades required MCPs — pending requests for
    missing/explicit MCPs are tagged with a shared ``batch_id`` so the admin
    sees one combined notification instead of N. The consent is always the
    caller's own, whoever ``manager_user`` names.
    """
    u = require_creator_or_admin(require_human(user), detail=_CREATOR_DETAIL)
    from services.community import community_agent_installer

    installer_sub = u.sub
    if body.manager_user:
        if not u.is_admin:
            raise HTTPException(403, "Only admins can install on behalf of others")
        installer_sub = body.manager_user

    target = body.target_slug or body.template_slug
    try:
        result = await community_agent_installer.install_from_catalog(
            template_slug=body.template_slug,
            target_slug=target,
            installer_user_sub=installer_sub,
            installer_role=u.role,
            display_name=(body.display_name or "").strip(),
            app_consent=body.approve_apps,
            check_consent=body.approve_checks,
            consent_by=u.sub if (body.approve_apps or body.approve_checks) else "",
            server_consent=body.approve_servers,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Community agent install failed for %s", body.template_slug)
        raise HTTPException(500, "Could not install the agent. The server log has the details.") from exc
    if body.department_set:
        # The agent is installed whatever happens here: a refusal is a line.
        result.update(await _place_in_set(body.department_set, result["agent_slug"], u))
    return result


async def _place_in_set(chosen: dict[str, str], new_slug: str, u: UserContext) -> dict:
    from services.community import (
        community_agents_catalog,
        community_department_sets,
        department_set_installer,
    )
    from services.departments import assignment
    try:
        registry = await community_agents_catalog.fetch_registry()
        entry = community_department_sets.find_set(registry, str(chosen.get("slug") or ""))
        dset, problems = community_department_sets.read_entry(entry) if entry else (None, ["no such set"])
        if dset is None:
            return {"department": None, "department_lines": ["The department set is not in the catalog any more."]}
        out = await department_set_installer.place_from_set(
            dset, registry, str(chosen.get("name") or dset.name), u, new_slug)
        return {"department": out["department"], "department_lines": out["lines"]}
    except (department_set_installer.SetInstallRefused, assignment.AssignmentRefused) as exc:
        return {"department": None, "department_lines": [exc.detail]}
    except Exception:
        logger.exception("the set's placement failed after installing %s", new_slug)
        return {"department": None, "department_lines": ["The agent was installed, the department was not made."]}



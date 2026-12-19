"""The folder-app hooks an agent's display tools call:
deploy, check, status, preview, logs, restart. Session-JWT
gated like every hook; the pin authority (``_resolve_pin_visibility`` +
``_require_shared_pin_authority``) decides who may deploy; the others
resolve the row the way unpin does.
"""

import asyncio
import json
import logging
import os
import secrets
import shutil
from pathlib import Path

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

import config
from api.hooks.paths import PathText
from api.hooks.pins import (
    _find_app_row,
    _require_shared_pin_authority,
    _resolve_pin_visibility,
)
from api.sessions.sessions import verify_session_match_async
from core import layout
from core.session.session_state import get_session_security
from core.session.visibility import SCOPE_AGENT
from services.apps import (
    app_deploy,
    app_sandbox,
    app_supervisor,
    outside_reach,
    releases,
)
from services.infra import path_confinement, safe_fs
from storage import database as task_store
from storage.apps import db_apps

logger = logging.getLogger("otodock")
router = APIRouter()


class HookAppScreenshotRequest(BaseModel):
    session_id: str
    slug: str
    visibility: str = ""
    source: str = "working"   # working | live
    # The live app as the person of this chat sees it (decision 56).
    as_person: bool = False


AS_PERSON_LIVE = "A picture as a person is of the live app: ask with source 'live'."
#: One picture as a person a chat each this many seconds.
PERSON_RENDER_INTERVAL_S = 20.0
PERSON_RENDER_PACE = "One picture as a person every 20 seconds in a chat. Ask again in a moment."


class HookItemChatRequest(BaseModel):
    session_id: str
    slug: str
    item: str
    visibility: str = ""


class HookAppDeployRequest(BaseModel):
    session_id: str
    slug: str
    visibility: str = ""
    tail: int = 200
    # purge: the slug typed again (the same confirmation the dialog asks).
    confirm: str = ""


async def _ctx(authorization: str | None, session_id: str):
    """The session's security context once its token matches the session
    and its holder still stands (the person exists, the token is current)."""
    await verify_session_match_async(authorization, session_id)
    ctx = get_session_security(session_id)
    if ctx is None:
        raise HTTPException(status_code=400, detail="unknown session")
    return ctx


def _slug(raw: str) -> str:
    from services.apps.slugs import APP_SLUG_RE
    slug = (raw or "").strip().lower()
    if not APP_SLUG_RE.fullmatch(slug):
        raise HTTPException(status_code=400,
                            detail="slug must be 1-40 chars of [a-z0-9-], starting alphanumeric")
    return slug


def _under_agent(ctx, rel: str) -> Path:
    """A path of the caller's agent tree from a request-derived relative
    path, joined in the shape the scanner recognizes as confined."""
    try:
        return path_confinement.join_under(config.get_agent_dir(ctx.agent), rel)
    except path_confinement.PathOutsideRoot as exc:
        raise HTTPException(status_code=400, detail="the path leaves the agent's tree") from exc


def _scoped(ctx, username: str, rel: str) -> Path:
    """``_under_agent`` for a path of an app folder, refused when a link on
    the way leads out of the scope's workspace (``confine_to_scope``)."""
    path = _under_agent(ctx, rel)
    try:
        app_deploy.confine_to_scope(ctx.agent, username, path)
    except app_deploy.DeployError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return path


async def _folder_source(ctx, slug: str, visibility: str) -> tuple[str, str | None, str]:
    """(username, owner_sub, rel_dir) of the caller's ``apps/<slug>`` folder
    under the pin authority."""
    username, owner_sub = await asyncio.to_thread(_resolve_pin_visibility, ctx, visibility)
    _require_shared_pin_authority(ctx, username)
    root = layout.scope_workspace(username)
    return username, owner_sub, f"{root}/apps/{slug}"


async def deploy_from_session(session_id: str, ctx, slug: str, visibility: str) -> dict:
    """Shared by the deploy hook and ``pin_app`` on a folder."""
    username, owner_sub, rel_dir = await _folder_source(ctx, slug, visibility)
    source = _under_agent(ctx, rel_dir)
    try:
        out = await app_deploy.deploy_folder(ctx.agent, username, owner_sub, slug, source, rel_dir,
                                             session_id=session_id)
    except app_deploy.DeployError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    out["scope"] = db_apps.app_scope(username)
    out["path"] = "/" + rel_dir
    logger.info("Hook app deploy: session=%s agent=%s slug=%s status=%s release=%s problems=%s",
                session_id[:8], ctx.agent, slug, out.get("status"), out.get("release"),
                out.get("problems", 0))
    return out


@router.post("/v1/hooks/apps/deploy")
async def hook_app_deploy(req: HookAppDeployRequest, authorization: str | None = Header(None)):
    ctx = await _ctx(authorization, req.session_id)
    return await deploy_from_session(req.session_id, ctx, _slug(req.slug), req.visibility)


async def _smoke_copy(row: dict, source: Path) -> dict:
    """``check_app``'s smoke start on a copy of the working tree (the copy
    the render takes), never on the folder itself, which a session can
    still change after its check; the copy goes when the smoke ends."""
    from services.apps import app_render
    try:
        tree = await asyncio.to_thread(app_render.copy_working_tree, row, source)
    except (releases.ReleaseInvalid, app_deploy.DeployError) as e:
        return {"ok": False, "server": "failed", "reason": str(e)}
    try:
        return await app_supervisor.smoke(row, tree)
    finally:
        await asyncio.to_thread(releases.remove_tree, tree)


@router.post("/v1/hooks/apps/check")
async def hook_app_check(req: HookAppDeployRequest, authorization: str | None = Header(None)):
    """Validate app.json and smoke-start the working tree's server on a
    scratch port with scratch data; nothing is copied, nothing goes live."""
    ctx = await _ctx(authorization, req.session_id)
    slug = _slug(req.slug)
    username, owner_sub, rel_dir = await _folder_source(ctx, slug, req.visibility)
    source = _scoped(ctx, username, rel_dir)
    from core.remote import remote_file_flow
    if remote_file_flow.is_remote_session(req.session_id):
        try:
            await app_deploy.pull_folder(req.session_id, rel_dir)
        except app_deploy.DeployError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    # The tree first (no link anywhere in it), then the manifest and the
    # page, each read without following a link.
    try:
        files = await asyncio.to_thread(releases.walk_tree, source)
        doc = await asyncio.to_thread(app_deploy.read_app_json, source)
        # As a deploy reads it: off the loop, with the folder, so the step
        # scripts are read and hashed and a missing one is refused here.
        m = await asyncio.to_thread(app_deploy.validate_app_json, doc, ctx.agent, not username, source)
        await asyncio.to_thread(app_deploy.require_entry_page, source)
    except (app_deploy.DeployError, releases.ReleaseInvalid) as e:
        return {"status": "invalid", "reason": e.reason, "slug": slug}
    # What the deploy refuses for an app open to outside people, the check
    # refuses too.
    existing = await asyncio.to_thread(task_store.get_app_by_slug, ctx.agent, username, slug)
    refused = await asyncio.to_thread(outside_reach.release_refusal, existing,
                                      json.loads(m.external_json or "{}"), json.loads(m.files_json or "{}"))
    if refused:
        return {"status": "invalid", "reason": refused, "slug": slug}
    from services.apps import app_lint
    findings = await asyncio.to_thread(app_lint.lint_tree, source, files,
                                       app_lint.declared_from_manifest(m))
    lint = app_lint.summary(findings)
    manifest = {"actions": len(json.loads(m.actions_json)),
                "files": bool(m.files_json), "egress": bool(m.egress_json),
                "handlers": bool(m.handlers_json), "exports": bool(m.exports_json),
                "bindings": bool(m.bindings_json), "requires": bool(m.requires_json),
                "steps": bool(m.steps_json), "secrets": bool(m.secrets_json),
                "inbound": bool(m.inbound_json), "external": bool(m.external_json)}
    if lint["problems"]:
        # A page or server the sandbox would refuse: named first, the smoke
        # would only add noise under it.
        return {"status": app_deploy.RESULT_REFUSED, "slug": slug, "files": len(files),
                "title": m.title, "manifest": manifest, **lint}
    row = existing
    if row is not None and db_apps.app_kind_of(row).serves_tree:
        # A registered app: the working tree is rendered the way a viewer
        # would see it; the render's start of
        # the server is the smoke.
        from services.apps import app_render
        try:
            report = await app_render.render_working_tree(
                row, source, approved=task_store.app_actions_approved(row))
        except app_render.RenderBusy as e:
            raise HTTPException(status_code=429, detail=str(e)) from e
        except releases.ReleaseInvalid as e:
            # A file swapped for a link between the walk above and the copy:
            # the rule's refusal, never an error page.
            raise HTTPException(status_code=400, detail=str(e)) from e
        server = "up" if (report.status in ("ok", "soft") and app_sandbox.server_entry(source)) else (
            "none" if not app_sandbox.server_entry(source) else report.status)
        if report.status == "unavailable":
            smoke = await _smoke_copy(row, source)
            server = smoke.get("server", "none")
            status = "ok" if smoke.get("ok") else "failed"
            extra = {k: v for k, v in smoke.items() if k != "ok"}
        else:
            status = "failed" if report.status == "hard" else "ok"
            extra = {}
        return {"status": status, "slug": slug, "files": len(files), "title": m.title,
                "manifest": manifest, "server": server, "render": report.as_dict(),
                **lint, **extra}
    # Not deployed yet: no page to render (the first deploy renders before
    # it goes live); the server is smoke-started on scratch data. Each check
    # has its own stub id, so its own release root and supervisor key: a
    # concurrent check of the slug keeps its copy when this one ends. A
    # crash leaves the stub root to the boot reconcile (no row has its id).
    stub = {"id": f"check-{slug}-{secrets.token_hex(4)}", "agent": ctx.agent, "slug": slug,
            "username": username, "owner_sub": owner_sub, "actions": m.actions_json, "title": m.title}
    try:
        smoke = await _smoke_copy(stub, source)
    finally:
        await asyncio.to_thread(releases.remove_release_dir, stub)
        app_supervisor.forget(stub["id"])
    return {"status": "ok" if smoke.get("ok") else "failed", "slug": slug,
            "files": len(files), "title": m.title, "manifest": manifest, **lint,
            "render": {"status": "unavailable",
                       "reason": "the app is not deployed yet; the first deploy renders it "
                                 "before it goes live"},
            **{k: v for k, v in smoke.items() if k != "ok"}}


NO_ROW_TO_PICTURE = "Deploy the app first, or call check_app."


@router.post("/v1/hooks/apps/screenshot")
async def hook_app_screenshot(req: HookAppScreenshotRequest, authorization: str | None = Header(None)):
    """``screenshot_app``: the pictures and the verdict of the working tree
    (or the live release) without a deploy."""
    ctx = await _ctx(authorization, req.session_id)
    slug = _slug(req.slug)
    try:
        _vis, row = await _find_app_row(ctx, slug, req.visibility)
    except HTTPException as e:
        if e.status_code != 404:
            raise
        # A folder never deployed has no row to draw: the check smoke-starts it.
        raise HTTPException(status_code=404, detail=NO_ROW_TO_PICTURE) from e
    if not db_apps.app_kind_of(row).serves_tree:
        raise HTTPException(status_code=400, detail="screenshot_app is for folder apps")
    from services.apps import app_render
    approved = task_store.app_actions_approved(row)
    if req.as_person:
        report = await _render_as_person(req, row, approved)
    elif (req.source or "working") == "live":
        try:
            report = await app_render.render_live(row, approved=approved)
        except app_render.RenderBusy as e:
            raise HTTPException(status_code=429, detail=str(e)) from e
    else:
        username, _owner, rel_dir = await _folder_source(ctx, slug, req.visibility)
        source = _scoped(ctx, username, rel_dir)
        from core.remote import remote_file_flow
        if remote_file_flow.is_remote_session(req.session_id):
            try:
                await app_deploy.pull_folder(req.session_id, rel_dir)
            except app_deploy.DeployError as e:
                raise HTTPException(status_code=400, detail=str(e)) from e
        if not source.is_dir():
            raise HTTPException(status_code=400, detail=f"no folder at apps/{slug} in your scope")
        try:
            report = await app_render.render_working_tree(row, source, approved=approved)
        except app_render.RenderBusy as e:
            raise HTTPException(status_code=429, detail=str(e)) from e
        except releases.ReleaseInvalid as e:
            # The working tree holds a link: the rule's refusal, as the
            # check and the deploy answer it.
            raise HTTPException(status_code=400, detail=str(e)) from e
    return {"status": "ok", "app_id": row["id"], "slug": row["slug"],
            "source": req.source or "working", "render": report.as_dict()}


async def _render_as_person(req: HookAppScreenshotRequest, row: dict, approved: bool):
    """``screenshot_app(as_person=true)``: the live app drawn as the person
    of this chat, only where ``person_render.person_of_chat`` says one person
    alone reads and drives it, one a chat each ``PERSON_RENDER_INTERVAL_S``."""
    from api.apps.apps import PressTooFast, _check_fire_rate
    from services.apps import app_render, person_render
    if (req.source or "working") != "live":
        raise HTTPException(status_code=400, detail=AS_PERSON_LIVE)
    person = await person_render.person_of_chat(req.session_id, row)
    if isinstance(person, str):
        raise HTTPException(status_code=403, detail=person)
    try:
        _check_fire_rate("\x00person-render", "", person.chat.get("id") or "", interval=PERSON_RENDER_INTERVAL_S)
    except PressTooFast as e:
        raise HTTPException(status_code=429, detail=PERSON_RENDER_PACE) from e
    try:
        return await app_render.render_live(row, approved=approved, person=person.sub)
    except app_render.RenderBusy as e:
        raise HTTPException(status_code=429, detail=str(e)) from e


@router.post("/v1/hooks/apps/status")
async def hook_app_status(req: HookAppDeployRequest, authorization: str | None = Header(None)):
    ctx = await _ctx(authorization, req.session_id)
    _vis, row = await _find_app_row(ctx, req.slug, req.visibility)
    out = await asyncio.to_thread(app_deploy.status, row)
    # The agent's own ask reads a bearer hook's value to measure it (never
    # returned); the dashboard's status poll never does.
    from services.apps import app_secrets
    short = await asyncio.to_thread(app_secrets.short_bearer_hooks, row)
    if short:
        out["short_hook_secrets"] = short
    return {"status": "ok", "app_id": row["id"], "slug": row["slug"],
            "kind": row.get("kind") or "file", **out}


@router.post("/v1/hooks/apps/preview")
async def hook_app_preview(req: HookAppDeployRequest, authorization: str | None = Header(None)):
    """Copy the working tree to the preview slot (its own data, seeded from
    the live database), start it, and answer with the URL the owner or an
    editor opens."""
    ctx = await _ctx(authorization, req.session_id)
    slug = _slug(req.slug)
    username, _owner, rel_dir = await _folder_source(ctx, slug, req.visibility)
    _vis, row = await _find_app_row(ctx, slug, req.visibility)
    if not db_apps.app_kind_of(row).serves_tree:
        raise HTTPException(status_code=400, detail="preview is for folder apps")
    source = _scoped(ctx, username, rel_dir)
    from core.remote import remote_file_flow
    if remote_file_flow.is_remote_session(req.session_id):
        try:
            await app_deploy.pull_folder(req.session_id, rel_dir)
        except app_deploy.DeployError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        sha = await app_deploy.cut_preview(row, source)
    except app_deploy.DeployError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    server = "none"
    if (releases.preview_dir(row) / "server").is_dir():
        try:
            inst = await app_supervisor.start(row, app_supervisor.PREVIEW)
            server = inst.state
        except app_supervisor.AppUnavailable as e:
            server = f"failed: {e.reason}"
        except Exception:  # the log has the detail, the agent gets the state
            logger.exception("App preview %s: the server did not start", row.get("slug"))
            server = "failed"
    return {"status": "ok", "app_id": row["id"], "url": f"/apps/{row['id']}?preview=1",
            "sha": sha, "server": server}


@router.post("/v1/hooks/apps/logs")
async def hook_app_logs(req: HookAppDeployRequest, authorization: str | None = Header(None)):
    ctx = await _ctx(authorization, req.session_id)
    found_vis, row = await _find_app_row(ctx, req.slug, req.visibility)
    # What a server printed (its users' data included) is for the people
    # who manage the app, as the dashboard's log route is.
    if found_vis == SCOPE_AGENT:
        _require_shared_pin_authority(ctx, "")
    tail = max(1, min(int(req.tail or 200), 2000))
    text = await asyncio.to_thread(app_supervisor.read_log_tail, row, tail)
    from api.apps import app_proxy
    return {"status": "ok", "app_id": row["id"], "log": text,
            "sockets_refused": app_proxy.refused_sockets(row["id"]),
            **app_supervisor.status(row["id"])}


@router.post("/v1/hooks/apps/purge")
async def hook_app_purge(req: HookAppDeployRequest, authorization: str | None = Header(None)):
    """Delete the app with its data: the pin
    authority plus the slug typed again."""
    ctx = await _ctx(authorization, req.session_id)
    found_vis, row = await _find_app_row(ctx, req.slug, req.visibility)
    if found_vis == SCOPE_AGENT:
        _require_shared_pin_authority(ctx, "")
    if (req.confirm or "").strip().lower() != row["slug"]:
        raise HTTPException(status_code=400, detail="pass confirm=<slug> to delete the app and its data")
    from services.apps import app_lifecycle
    out = await app_lifecycle.purge(row)
    logger.info("Hook app purge: session=%s slug=%s", req.session_id[:8], row["slug"])
    return out


@router.post("/v1/hooks/apps/restart")
async def hook_app_restart(req: HookAppDeployRequest, authorization: str | None = Header(None)):
    ctx = await _ctx(authorization, req.session_id)
    found_vis, row = await _find_app_row(ctx, req.slug, req.visibility)
    if found_vis == SCOPE_AGENT:
        _require_shared_pin_authority(ctx, "")
    await app_supervisor.stop(row["id"], app_supervisor.LIVE)
    try:
        inst = await app_supervisor.ensure_up(row)
        state = inst.state
        error = ""
    except app_supervisor.AppUnavailable as e:
        state, error = e.state, e.reason
    return {"status": "ok", "app_id": row["id"], "server": state, "error": error}


class HookDescribeRequest(BaseModel):
    session_id: str
    agent: str
    slug: str


@router.post("/v1/hooks/apps/describe")
async def hook_app_describe(req: HookDescribeRequest, authorization: str | None = Header(None)):
    """``describe_app(agent, slug)``: the signed exports and the guide
    of an APPROVED folder app of an agent the session may reach — its own,
    a delegation target, or one the session's user is a member of — or of
    an app a share placed in the session's agent,
    which answers with the placement and the session's call
    line and, when no edge reaches its home agent, no ``binding``, or of
    the session person's own app on the session's agent (``personal``, no
    ``binding``); 404 otherwise (never an oracle)."""
    from api.apps import app_bindings
    from api.hooks.pins import placement_identity
    ctx = await _ctx(authorization, req.session_id)
    slug = _slug(req.slug)
    agent = (req.agent or "").strip().lower() or ctx.agent

    def _resolve() -> tuple[dict | None, bool, dict | None]:
        from storage.sharing import share_store
        own, person_sub = placement_identity(ctx, req.session_id)
        reach = app_bindings.reachable_agents(ctx.agent, ctx.username or "")
        row = task_store.get_app_by_slug(agent, "", slug) if agent in reach else None
        via_placement = False
        if row is None and agent == ctx.agent and ctx.username:
            row = task_store.get_app_by_slug(agent, ctx.username, slug)
        if row is None:
            # Among the placed rows (a placed personal row too): the shared
            # row first when a personal one shares the slug.
            rows = [r for r in share_store.placements_for_agent(ctx.agent, person_sub)
                    if r.get("agent") == agent and r.get("slug") == slug]
            rows.sort(key=lambda r: bool(r.get("username")))
            row = rows[0] if rows else None
            via_placement = row is not None
        if not row or row.get("hidden") or not db_apps.app_kind_of(row).serves_tree \
                or not task_store.app_actions_approved(row):
            return None, False, None
        return row, via_placement, share_store.placement_role(row["id"], ctx.agent, person_sub, own)

    row, via_placement, placement = await asyncio.to_thread(_resolve)
    if not row:
        raise HTTPException(status_code=404, detail=f"no app '{slug}' of agent '{agent}' to bind to")
    out = {"status": "ok", **await asyncio.to_thread(app_bindings.describe, row, ctx.agent)}
    if row.get("username") and not via_placement:
        out["binding"] = None
        out["binding_follows_department"] = False
        out["personal"] = True
    if via_placement:
        out["binding"] = None
        out["binding_follows_department"] = False
    if placement is not None:
        out["placement"] = {"kind": placement["source"], "share_id": placement["share_id"],
                            "role_cap": placement["role_cap"], "role": placement["role"]}
        out["call"] = f"POST $PROXY_URL/v1/apps/{row['id']}/api/<method> with your session token"
    return out


class HookExportRequest(BaseModel):
    session_id: str
    slug: str
    visibility: str = ""


class HookImportRequest(BaseModel):
    session_id: str
    path: PathText
    visibility: str = ""
    slug: str = ""


@router.post("/v1/hooks/apps/export")
async def hook_app_export(req: HookExportRequest, authorization: str | None = Header(None)):
    """``export_app(slug)``: the app's
    working folder as ``apps/<slug>.otoapp`` in the same scope, its buttons
    by slug and the tasks they point at inside; under the pin authority."""
    from services.apps import app_blueprints
    ctx = await _ctx(authorization, req.session_id)
    slug = _slug(req.slug)
    username, _owner, rel_dir = await _folder_source(ctx, slug, req.visibility)
    row = await asyncio.to_thread(task_store.get_app_by_slug, ctx.agent, username, slug)
    if not row or not db_apps.app_kind_of(row).serves_tree:
        raise HTTPException(status_code=404, detail=f"no folder app '{slug}' in this scope")
    _scoped(ctx, username, row.get("rel_path") or rel_dir)
    try:
        data, blueprint = await asyncio.to_thread(app_blueprints.export_bundle, row)
    except (app_blueprints.BlueprintError, app_deploy.DeployError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    apps_rel = rel_dir.rsplit("/", 1)[0]
    rel = os.path.normpath(f"{apps_rel}/{slug}.otoapp")  # noqa: ASYNC240  # normpath is lexical, it touches no file
    if not rel.startswith(apps_rel + "/"):
        raise HTTPException(status_code=400, detail="the path leaves the agent's tree")
    target = _scoped(ctx, username, rel)
    # Written beneath the agents tree in one rename: a link planted at the
    # bundle's name, next to it or above it is never written through.
    try:
        await asyncio.to_thread(safe_fs.atomic_write_beneath, config.AGENTS_DIR,
                                f"{ctx.agent}/{rel}", data, mkdirs=True)
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"{slug}.otoapp could not be written there: "
                                                    "a link, a folder or a file is in the way") from exc
    from services.infra import file_bookkeeping
    try:
        await file_bookkeeping.push_file_write(ctx.agent, rel, target, writer="app-export")
    except Exception:
        logger.exception("App export %s: workspace push failed (continuing)", slug)
    return {"status": "ok", "slug": slug, "path": "/" + rel, "bytes": len(data),
            "tasks": [t["slug"] for t in blueprint.get("tasks") or []]}


@router.post("/v1/hooks/apps/import")
async def hook_app_import(req: HookImportRequest, authorization: str | None = Header(None)):
    """``import_app(path)``: a ``.otoapp`` in the caller's workspace becomes
    ``apps/<slug>/`` of the chosen scope, its tasks seeded by slug, release 1
    pending on the card — never pre-approved."""
    from services.apps import app_blueprints
    ctx = await _ctx(authorization, req.session_id)
    try:
        rel = path_confinement.normalize_rel_path((req.path or "").strip())
    except path_confinement.PathOutsideRoot:
        rel = ""
    if not rel.endswith(".otoapp"):
        raise HTTPException(status_code=400, detail="path must name a .otoapp file in the workspace")
    username, owner_sub, _rel_dir = await _folder_source(ctx, "x", req.visibility)
    scope_root = layout.scope_workspace(username)
    # The bundle may sit in the shared workspace or in the caller's own
    # tree; another user's tree is never readable here.
    if rel.startswith(f"{layout.WORKSPACE}/") or (ctx.username and rel.startswith(f"{layout.scope_workspace(ctx.username)}/")):
        full_rel = rel
    elif layout.is_personal(rel):
        raise HTTPException(status_code=403, detail="another user's files are not readable here")
    else:
        full_rel = f"{scope_root}/{rel}"
    await asyncio.to_thread(_scoped, ctx, "" if full_rel.startswith(f"{layout.WORKSPACE}/") else ctx.username,
                            full_rel)
    from core.remote import remote_file_flow
    held: list[str] = []
    if remote_file_flow.is_remote_session(req.session_id):
        await remote_file_flow.pull_through(req.session_id, full_rel, held=held)
    # The bundle is read as a regular file beneath the agent's tree, never
    # through a link.
    try:
        data = await asyncio.to_thread(safe_fs.read_bytes_beneath, config.AGENTS_DIR,
                                       f"{ctx.agent}/{full_rel}", max_size=app_blueprints.MAX_BUNDLE_BYTES)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=(
            remote_file_flow.held_reason(full_rel) if held else f"no file at {full_rel}")) from exc
    except safe_fs.FileTooLarge as exc:
        raise HTTPException(status_code=400, detail="the bundle is larger than 40 MB") from exc
    except OSError as exc:
        raise HTTPException(status_code=400, detail=f"{full_rel} is not a regular file in the workspace") from exc
    try:
        folder, blueprint = await asyncio.to_thread(app_blueprints.read_bundle, data)
    except app_blueprints.BlueprintError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        slug = _slug(req.slug or str(blueprint.get("slug") or ""))
        _scoped(ctx, username, f"{layout.scope_workspace(username)}/apps/{slug}")
        out = await app_blueprints.import_folder(
            ctx.agent, username, owner_sub, slug, folder,
            template_slug=f"bundle:{slug}", tasks=blueprint.get("tasks") or [],
            origin=app_blueprints.clean_origin(blueprint) or ("", ""),
            follows=app_blueprints.clean_source(blueprint))
    except (app_blueprints.BlueprintError, app_deploy.DeployError) as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    finally:
        await asyncio.to_thread(shutil.rmtree, folder, True)
    out["scope"] = db_apps.app_scope(username)
    return out


@router.post("/v1/hooks/apps/item-chat")
async def hook_app_item_chat(req: HookItemChatRequest, authorization: str | None = Header(None)):
    """``link_item``: this session's own chat is the chat of one item of the
    app, the one a prompt button naming ``chat_of`` sends a note to. The chat
    is read from the session, never from the call. On a shared app it takes
    the editor tier, as the pin and the state write do."""
    from api.hooks import routing
    from services.apps import item_chats
    ctx = await _ctx(authorization, req.session_id)
    _vis, row = await _find_app_row(ctx, _slug(req.slug), req.visibility)
    try:
        _require_shared_pin_authority(ctx, row.get("username") or "")
    except HTTPException as e:
        raise HTTPException(status_code=e.status_code, detail=item_chats.SHARED_ROLE) from e
    meeting = routing.resolve_hook_route(req.session_id).is_meeting
    chat_id, why = await asyncio.to_thread(item_chats.chat_of_session, ctx, req.session_id, meeting=meeting)
    if why:
        raise HTTPException(status_code=400, detail=why)
    try:
        await asyncio.to_thread(item_chats.link, row, req.item, chat_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return {"status": "ok", "app_id": row["id"], "slug": row["slug"], "item": req.item, "linked": True}

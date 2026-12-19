"""Pinned apps — serve + CRUD + fire_task execution (``/v1/apps``).

Standing agent-authored dashboards: the registry row names a workspace
``.html`` file, served COOKIE-AUTHED (no capability tokens — a standing
surface has stable identity) into the same opaque-origin sandbox as
``/v1/ui`` (every helper reused from ``api.media.ui``, CSP on every
branch). Access rule mirrors ``can_serve_token`` discipline: personal rows
serve only their owner, shared rows anyone assigned to the agent; denied
is the SAME 404 as missing (no oracle).

Actions: buttons in app JS call ``otodock.action(id, args)`` — declared ids
only, validated against the user-approved manifest (services/apps/manifest.py).
fire_task and mcp_tool execute HERE; send_prompt rides the chat WS
(ws/dashboard_chat.py) with the backchannel authority downgrades. Page args
NEVER reach a prompt or a tool un-gated: fire_task substitutes them only
through a user-approved ``args_schema`` (schema-less = verbatim, args
rejected), and mcp_tool validates them against its schema then merges UNDER
the declared ``fixed_args`` before the headless executor
(services/apps/headless_exec.py) runs the one declared tool.
"""

import asyncio
import html as html_escape
import logging
import time
from typing import Any, cast

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

from api.apps.app_runtime import APP_RUNTIME
from api.media.ui import (
    _placeholder,
    _ui_response,
    inject_runtime,
    is_full_document,
    request_origin,
    wrap_fragment,
)
from auth import roles
from auth.providers import (
    UserContext,
    get_current_user,
    require_agent_access,
    require_auth,
    require_human,
)
from core import background, placement
from core.session.visibility import VisibilityUnavailable
from services.apps import binding_target, manifest as _mf, outside_reach
from services.apps.audience import announce_deploy, app_access
from services.apps.manifest import _manifest_target_error
from services.apps.releases import _deploy_lock
from storage import database as task_store
from storage.apps import db_apps

logger = logging.getLogger("otodock.apps")
router = APIRouter()

# Minimum seconds between fires of the same button by the same user. Module
# level so it survives reconnects; the task dedup guard bounds concurrency.
_FIRE_MIN_INTERVAL_S = 2.0
_fire_rate: dict[tuple[str, str, str], float] = {}


class PressTooFast(HTTPException):
    """A call inside its gap: 429 with the words pages match, ``Retry-After``
    and the rest of the gap in milliseconds (``retry_after_ms``), so the
    host sends the call again once it would pass."""

    def __init__(self, wait_s: float) -> None:
        from services.apps.call_rate import TOO_FAST, TooFast
        paced = TooFast(wait_s)
        super().__init__(status_code=429, detail=TOO_FAST,
                         headers={"Retry-After": str(paced.retry_after_s)})
        self.retry_after_ms = paced.retry_after_ms


def _check_fire_rate(app_id: str, action_id: str, sub: str,
                     args_key: str = "",
                     interval: float = _FIRE_MIN_INTERVAL_S) -> None:
    """Min-interval per (app, action[, args], user). ``args_key``
    distinguishes DIFFERENT parameter values of one declared action — a
    control panel often shares one schema-bound action across many widgets
    (one ``toggle`` action, entity in args), and keying without the args
    made pressing two different lights look like hammering one button.
    Same args stay limited (a toggle double-press must not fire twice)."""
    key = (app_id, f"{action_id}|{args_key}" if args_key else action_id, sub)
    now = time.monotonic()
    # A key never seen is not "fired at zero": the monotonic clock starts at
    # boot, so that reading refused every first press for ``interval`` after
    # a host restart (ten minutes for a warm).
    last = _fire_rate.get(key)
    if last is not None and now - last < interval:
        raise PressTooFast(interval - (now - last))
    _fire_rate[key] = now
    if len(_fire_rate) > 1024:
        for k in [k for k, t in _fire_rate.items() if now - t > 300]:
            _fire_rate.pop(k, None)


def _viewer_share(row: dict, user: UserContext) -> tuple[dict | None, dict | None]:
    """How a share reaches this viewer, for the page's words: their person
    share (``granted``), and the placement with the agent it sits in for
    them: in the agent they placed their own share in, the row the Apps
    panel shows there (an agent share, then a department share, then their
    own: ``share_store._merged``), so the page offers that row's menu;
    otherwise the strongest agent or department placement on an agent they
    hold. None, None for an owner, a member or an admin."""
    from storage.sharing import share_store
    if user.is_admin:
        return None, None
    if row.get("username"):
        if (row.get("owner_sub") or "") == user.sub:
            return None, None
    elif user.can_access_agent(row.get("agent") or ""):
        return None, None
    app_id = row.get("id") or ""
    grant = share_store.internal_grant("app", app_id, user.sub)
    placed = share_store.placements_for_user(app_id, user.sub, list(user.agents))
    own = (grant.get("placed_agent") or "") if grant else ""
    if own and not user.can_access_agent(own):
        own = ""
    team = sorted((p for p in placed if p["agent"] == own),
                  key=lambda p: p["kind"] != share_store.AGENT) if own else []
    placement = None
    if own and not team:
        granted = cast("dict", grant)  # own is set only from a grant
        placement = {"kind": granted["grantee_kind"], "share_id": granted["id"],
                     "agent": own, "from_agent": row.get("agent") or "",
                     "role_cap": granted["role_cap"], "shared_by": granted.get("created_by") or ""}
    elif team or placed:
        p = team[0] if team else placed[0]
        placement = {"kind": p["kind"], "share_id": p["share_id"],
                     "agent": p["agent"], "from_agent": row.get("agent") or "",
                     "role_cap": p["role_cap"], "shared_by": p.get("shared_by") or "",
                     # Their own share sits beside the team's row: theirs to remove.
                     "own_share_id": grant["id"] if grant and team else None}
    return grant, placement


def _visible_row(app_id: str, user: UserContext, *, hidden_too: bool = False) -> dict | None:
    """The row iff it exists, is not soft-unpinned (``hidden_too``: or is)
    and ``user`` may reach it — every other outcome is the same absence (no
    oracle). Synchronous: call via ``asyncio.to_thread``."""
    row = task_store.get_app(app_id)
    if not row or (row.get("hidden") and not hidden_too) or not app_access(row, user):
        return None
    return row


def _viewer_username(user: UserContext) -> str:
    u = task_store.get_user(user.sub)
    return (u.get("username") or "") if u else ""


def _can_approve_surface(row: dict, user: UserContext) -> bool:
    """The APP surface of approval authority (the task surface is checked
    per fire_task action). A render principal counts for its own app: it is
    served the scratch copy the check cut (the approval routes themselves
    are closed to it by the render confinement)."""
    if user.is_admin:
        return True
    if user.render_app and user.render_app == row.get("id"):
        return True
    if row.get("username"):
        return (row.get("owner_sub") or "") == user.sub
    return user.can_edit_agent(row.get("agent") or "")


def _can_manage(row: dict, user: UserContext) -> bool:
    """Unpin / reorder authority for this row."""
    return _can_approve_surface(row, user)


def _can_set_secrets(row: dict, user: UserContext) -> bool:
    """Who sets, changes and removes the values of an app's secrets: an
    admin, the owner of a personal app, a manager of a shared one's agent
    (decision 57). An editor reads their state only."""
    if user.is_admin:
        return True
    if row.get("username"):
        return (row.get("owner_sub") or "") == user.sub
    return user.can_manage_agent(row.get("agent") or "")


#: What a viewer reads while an app's first release waits for a person.
FIRST_RELEASE_WAITS = "This app's first release waits for approval on its card."


def release_waits(row: dict) -> str:
    """What a viewer reads while an app with no live release waits for a
    person: the release that waits, "first" only for the first (a later one
    replaced a first release that was never approved)."""
    n = int(row.get("pending_release") or 0)
    return FIRST_RELEASE_WAITS if n <= 1 else f"Release {n} of this app waits for approval on its card."


def _app_document(row: dict, user: UserContext | None, preview: bool) -> tuple[str, str]:
    """``(kind, content)`` for the serve route: the release copy (verified
    against its hash) unless the row has none, or the owner or an editor
    asked for a preview (the page that waits for their approval, else the
    working file); ``waiting`` when its first
    release waits for approval and the viewer is not one of them;
    ``missing`` when the working file is gone, ``too_large`` when it is
    over ``FILE_APP_MAX_BYTES``, ``unreadable`` when it is not a regular
    file inside the agent's tree (a link is never followed), ``damaged``
    when the release no longer matches. Sync."""
    from services.apps import releases
    from services.infra import safe_fs
    approver = preview and _can_approve_surface(row, cast("UserContext", user))
    if not approver and int(row.get("pending_release") or 0) and not row.get("release_path"):
        return "waiting", ""
    waiting = releases.read_waiting_page(row) if approver else None
    if waiting is not None:
        return "ok", waiting.decode("utf-8", "replace")
    if row.get("release_path") and not approver:
        try:
            data = releases.read_release(row)
        except releases.ReleaseDamaged:
            return "damaged", ""
        if data is not None:
            return "ok", data.decode("utf-8", "replace")
    name = (row.get("rel_path") or "").rsplit("/", 1)[-1]
    try:
        return "ok", releases.read_working_file(row).decode("utf-8", "replace")
    except FileNotFoundError:
        return "missing", name
    except safe_fs.FileTooLarge:
        return "too_large", name
    except OSError:
        return "unreadable", name


@router.get("/v1/apps/{app_id}/html")
async def serve_app(
    app_id: str,
    request: Request,
    preview: int = 0,
    user: UserContext | None = Depends(get_current_user),
):
    """Serve a pinned app (sandboxed on every branch — see
    ``api.media.ui._ui_response``): the release copy made at pin time,
    never the working file the agent edits; ``?preview=1`` serves the
    working file to the owner or an editor and the release, silently, to
    anyone else."""
    origin = request_origin(request)
    if user is None:
        return _ui_response(
            _placeholder("Sign in to OtoDock to view this app."), origin, 401,
        )
    # Access-denied is the SAME 404 as missing (no liveness oracle); a
    # soft-unpinned row is gone to every viewer surface.
    row = await asyncio.to_thread(_visible_row, app_id, user)
    if not row:
        return _ui_response(_placeholder("This app no longer exists."), origin, 404)
    if db_apps.app_kind_of(row).serves_tree:
        # A folder app's document (its assets resolve under the hashed
        # client prefix the frame normally loads; this path serves the
        # same document for hosts that key on it).
        from api.apps.app_proxy import folder_document
        return await folder_document(row, user, request, preview=bool(preview))
    kind, content = await asyncio.to_thread(_app_document, row, user, bool(preview))
    if kind == "waiting":
        return _ui_response(_placeholder(release_waits(row)), origin, 404)
    if kind == "missing":
        name = html_escape.escape(content)
        return _ui_response(
            _placeholder(f"The app file <code>{name}</code> was deleted from the workspace."),
            origin, 404,
        )
    if kind == "too_large":
        from services.apps import releases
        name = html_escape.escape(content)
        return _ui_response(
            _placeholder(f"The app file <code>{name}</code> is larger than "
                         f"{releases.FILE_APP_MAX_BYTES // (1024 * 1024)} MB, the most a "
                         "single-file app can be."),
            origin, 404,
        )
    if kind == "unreadable":
        name = html_escape.escape(content)
        return _ui_response(
            _placeholder(f"The app file <code>{name}</code> is not a regular file the platform "
                         "can show. Ask the agent to pin it again."),
            origin, 404,
        )
    if kind == "damaged":
        return _ui_response(
            _placeholder("This app's release is damaged. Ask the agent to pin it again."),
            origin, 404,
        )
    if is_full_document(content):
        return _ui_response(inject_runtime(content, runtime_extra=APP_RUNTIME), origin)
    return _ui_response(wrap_fragment(content, runtime_extra=APP_RUNTIME), origin)


# ── Releases ────────────────────────
async def cut_and_point(row: dict, source) -> dict:
    """Copy the working file into the next release and point the row at it;
    returns the fresh row."""
    from services.apps import releases
    async with _deploy_lock(row["id"]):
        try:
            rel, sha = await asyncio.to_thread(releases.cut_release, row, source)
        except releases.ReleaseInvalid as e:
            raise HTTPException(status_code=400, detail=f"{e.reason}: pin it again with html") from e
        fresh = await asyncio.to_thread(task_store.set_app_release, row["id"], rel, sha)
    return fresh or row


async def rollback_app_row(row: dict, *, by_person: bool, by_sub: str = "") -> dict:
    """Point the row at the release before the current one; 409 when there
    is none. Shared by the REST route (``by_person``, ``by_sub``) and the
    session hook (the agent: ``by_person`` false)."""
    from services.apps import releases
    if db_apps.app_kind_of(row).keeps_data:
        # A folder app rolls its database back with its code.
        from services.apps import app_deploy
        async with _deploy_lock(row["id"]):
            try:
                return await app_deploy.rollback_folder(row, by_person=by_person, by_sub=by_sub)
            except app_deploy.DeployError as e:
                raise HTTPException(status_code=409, detail=str(e)) from e
    async with _deploy_lock(row["id"]):
        prev = await asyncio.to_thread(releases.previous_number, row)
        if prev is None:
            raise HTTPException(status_code=409, detail="no previous release")
        rel, sha = await asyncio.to_thread(releases.point_to, row, prev)
        fresh = await asyncio.to_thread(task_store.set_app_release, row["id"], rel, sha) or row
    screens = await announce_deploy(fresh, prev)
    logger.info("App rolled back: app=%s, release=%s, screens=%s", row.get('slug'), prev, screens)
    return {"release": prev, "screens": screens}


@router.post("/v1/apps/{app_id}/rollback")
async def rollback_app(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """The menu's Roll back: whoever may manage the row, a human at the
    keyboard (``require_human``)."""
    u = require_human(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if not _can_manage(row, u):
        raise HTTPException(status_code=403, detail="Not authorized to roll back this app")
    return {"status": "ok", **await rollback_app_row(row, by_person=True, by_sub=u.sub)}


# ── Folder deploys waiting for a human ─────────


@router.get("/v1/apps/{app_id}/deploy/status")
async def deploy_status(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """The deploy state, the pending release and what it changes — what the
    card shows whoever may see the app."""
    from services.apps import app_deploy
    u = require_auth(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    return await asyncio.to_thread(app_deploy.status, row)


class DeployApproveRequest(BaseModel):
    release: int | None = None
    sig: str | None = None
    sha: str | None = None


@router.post("/v1/apps/{app_id}/deploy/approve")
async def approve_deploy(
    app_id: str,
    req: DeployApproveRequest | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """Take the pending release live; the manifest it carries becomes the
    approved one in the same click. A person at the keyboard with the
    approval authority (``require_human``, the owner or an editor). The
    body names the release and the manifest sig the card RENDERED: a deploy
    while a release waits replaces the waiting copy and its manifest, so
    without them the click would approve whatever the agent shipped since
    the card was drawn (409, like the plain approve route)."""
    from services.apps import app_deploy
    u = require_human(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if not _can_approve_surface(row, u):
        raise HTTPException(status_code=403, detail="Not authorized to approve this app's release")
    if req is not None and (
            (req.release is not None and req.release != int(row.get("pending_release") or 0))
            or (req.sig is not None and req.sig != task_store.manifest_sig(row))):
        raise HTTPException(status_code=409, detail="The release changed since you opened it. Review it again.")
    err = await asyncio.to_thread(_manifest_target_error, row, u)
    if err:
        raise HTTPException(status_code=409, detail=err)
    try:
        return {"status": "ok", **await app_deploy.approve_pending(
            row, u.sub, expect_sig=req.sig if req else None,
            expect_release=req.release if req else None, expect_sha=req.sha if req else None)}
    except app_deploy.DeployError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


@router.post("/v1/apps/{app_id}/deploy/reject")
async def reject_deploy(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    from services.apps import app_deploy
    u = require_human(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if not _can_approve_surface(row, u):
        raise HTTPException(status_code=403, detail="Not authorized to reject this app's release")
    try:
        return await app_deploy.reject_pending(row)
    except app_deploy.DeployError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


def shape_app_rows(rows: list[dict], u: UserContext) -> list[dict]:
    """Registry rows → the client app shape (approval/staleness derived
    live). Shared by the standing list below and the chat Dock pins route
    (``api/agents/chats.py``) so scoped pins carry the exact same approval
    semantics. Synchronous — call via ``asyncio.to_thread``."""
    # Keyed per agent: the pins route may mix rows from different agents
    # (a project spans agents), and mcp availability is per-agent.
    from services.apps import app_steps, catalog, releases
    mcps_by_agent: dict[str, dict[str, str]] = {}
    snap: binding_target.Snapshot | None = None
    out = []
    for row in rows:
        agent = row.get("agent") or ""
        if snap is None and row.get("bindings"):
            snap = binding_target.snapshot()
        actions = _mf.parse_actions(row)
        requires = _mf.parse_requires(row)
        approved = task_store.app_actions_approved(row)
        stale = False
        has_mcp_tool = any(a.get("type") == "mcp_tool" for a in actions)
        if has_mcp_tool and agent not in mcps_by_agent:
            mcps_by_agent[agent] = _mf.assigned_mcp_keys(agent)
        for a in actions:
            if a.get("type") == "mcp_tool":
                a["mcp_available"] = mcps_by_agent.get(agent, {}).get(
                    a.get("mcp") or "") == a.get("mcp")
        catalog.graded_labels(actions)
        # A task button's target as a press judges it (one judge, read once
        # per button): an approval stands for the app, never its approver.
        tasks: dict[str, tuple[dict | None, str]] = {}
        for a in actions:
            if a.get("type") == "fire_task":
                dyn = task_store.get_dynamic_task(a.get("task_id") or "")
                tasks[a["id"]] = (dyn, _mf.task_button_refusal(row, dyn))
                a["task_name"] = (dyn or {}).get("name") or ""
        if approved and any(refused for _dyn, refused in tasks.values()):
            stale = True
        # A placed row is never managed here (its management is the home agent's); its viewer_role is the
        # role every floor judges, the strongest share admitting the viewer, whichever panel lists it.
        placed = row.get("placement")
        external, manager_refused = outside_reach.card_external(row, u)
        can_approve = _can_approve_surface(row, u) and not placed and not manager_refused
        steps = _mf.parse_steps(row)
        # An editor's approval would run such steps with no token, so the
        # card says who may approve instead.
        steps_need_manager = _mf.steps_need_manager(row)
        if steps_need_manager and can_approve and not u.can_manage_agent(agent):
            can_approve = False
        if can_approve:
            for a in actions:
                if a.get("type") == "mcp_tool" and not a.get("mcp_available"):
                    can_approve = False
                if a.get("type") != "fire_task":
                    continue
                dyn, refused = tasks[a["id"]]
                if not dyn or refused or not _mf.user_can_run_task(u, dyn, row):
                    can_approve = False
        out.append({
            "id": row["id"],
            "slug": row["slug"],
            "title": row["title"],
            "description": row.get("description") or "",
            # The row's own agent: a placed row's frame and cards subscribe
            # to it, never to the panel's host.
            "agent": agent,
            "scope": db_apps.app_scope(row.get("username")),
            "pin_scope": ("chat" if row.get("scope_chat_id")
                          else "project" if row.get("scope_project_id")
                          else "standing"),
            "position": row["position"],
            "rel_path": row["rel_path"],
            "updated_at": row["updated_at"],
            "actions": actions,
            "actions_sig": task_store.manifest_sig(row),
            "actions_approved": approved and not stale,
            "approval_stale": stale,
            "can_approve": can_approve,
            "can_manage": _can_manage(row, u) and not placed,
            "can_set_secrets": _can_set_secrets(row, u) and not placed,
            # The role this viewer's action floors are judged against
            # (``min_role``); the host page hides nothing but can say why.
            "viewer_role": _mf.caller_role(row, u),
            # S2: this viewer parked the shared row off their own strip
            # (rows still return — the client's hidden affordance restores).
            "hidden_for_me": bool(row.get("hidden_for_me")),
            # Another user's personal app the viewer holds a share on:
            # a row of their "Shared with you", never managed.
            "granted": bool(row.get("granted")),
            # The release served (0 = the working file) and whether the
            # menu may offer Roll back.
            "release": releases.current_number(row),
            "has_previous_release": releases.previous_number(row) is not None,
            # The manifest's other blocks, for the card's words;
            # `requires_status` says which needs are
            # met for this viewer; `manifest_empty` is the server's
            # "nothing to approve" (the card keys off it, not the actions).
            "files": _mf.parse_files(row),
            "egress": _mf.parse_egress(row),
            "handlers": _mf.parse_handlers(row),
            "exports": _mf.parse_exports(row),
            "bindings": _mf.parse_bindings(row),
            # The bindings read inside the app's department, for the card's
            # words: beside the declaration, never in it.
            "bindings_follow": binding_target.following(row),
            # The agent each binding reaches, for a viewer who may see it.
            "bindings_reach": binding_target.reached(row, u.can_access_agent, snap) if snap else {},
            "requires": requires,
            "requires_status": _requires_status(agent, requires, u, mcps_by_agent, row),
            "manifest_empty": task_store.canonical_manifest(row) == "[]",
            # Steps: the scripts, where they would run, whether a live link reaches
            # the app (the card's warning line) and who may approve.
            "steps": steps,
            **(_step_fields(row) if steps else {}),
            "steps_need_manager": steps_need_manager,
            # Approved, but its scripts get the agent's accounts only once a
            # manager approves it: the card asks a manager.
            "steps_wait": app_steps.steps_wait(row),
            # Secrets: the declared names, where the platform
            # sends each, and whether a value is set — never a value.
            "secrets": _secret_fields(row),
            # Inbound hooks: the public routes a vendor may call.
            "inbound": _mf.parse_inbound(row),
            # External links: what a link may do, with defaults.
            "external": external,
            **_runtime_fields(row, u),
            **(_placement_fields(placed, u) if placed else {}),
            **_follow_fields(row, u, placed is not None),
        })
    return out


def _follow_fields(row: dict, u: UserContext, placed: bool) -> dict:
    """What a copy that follows another agent's app shows whoever may
    manage it (services/apps/app_follow.py): the source, the
    release the copy stands at, whether this viewer may take the source's
    releases, and the update the card offers."""
    if not row.get("follows") or placed or not _can_manage(row, u):
        return {}
    from services.apps import app_follow
    state = app_follow.state(row)
    if not state:
        return {}
    source = state["source"]
    waiting = ((app_follow.parse(row) or {}).get("pending") or {}).get("prompts") or {}
    if waiting:
        # The lines as this viewer would approve them: a task they may not
        # change keeps its prompt.
        source = {**source, "pending_prompts": app_follow.prompt_lines(app_follow.parse(row) or {}, waiting, u.sub)}
    return {"follows": {**source, "can_take": app_follow.may_take(row, u), "update": state["update"]}}


def _placement_fields(info: dict, u: UserContext) -> dict:
    """What a placed row adds: where it comes from, who shared
    it, the cap, and whether this viewer may remove it from this agent (an
    editor or manager of the receiving agent for an agent share, an admin
    for a department share, which ends it for the whole department; nobody
    for a person's own placement: they remove it for themselves, which
    revokes their share). The source team's pending release is theirs alone. The names
    ride the list read; a single-row read looks them up."""
    from storage.agents import agent_store
    from storage.sharing import share_store
    kind = info.get("kind") or ""
    host = info.get("agent") or ""
    source = {} if "from_agent_name" in info else (
        agent_store.get_agent(info.get("from_agent") or "") or {})
    sharer = {} if "shared_by_name" in info else (
        task_store.get_user(info.get("shared_by") or "") or {})
    if kind == share_store.AGENT:
        can_remove = u.can_edit_agent(host)
    elif kind == share_store.DEPARTMENT:
        can_remove = u.is_admin
    else:
        can_remove = False
    return {
        "placement": {
            "kind": kind,
            "share_id": info.get("share_id") or "",
            "from_agent": info.get("from_agent") or "",
            "from_agent_name": (info.get("from_agent_name") or source.get("display_name")
                                or info.get("from_agent") or ""),
            "agent": host,
            "role_cap": info.get("role_cap") or roles.VIEWER,
            "shared_by": info.get("shared_by") or "",
            "shared_by_name": (info.get("shared_by_name") or sharer.get("display_name")
                               or sharer.get("name") or ""),
            "can_remove": can_remove,
            "own_share_id": info.get("own_share_id") or "",
        },
        "deploy_state": db_apps.DEPLOY_IDLE,
        "pending_release": 0,
    }


def _secret_fields(row: dict) -> list[dict]:
    """The card's secrets list: each declared name with its use and whether
    it is set (a names-only read of the store, nothing decrypted). Best
    effort: a lookup that fails leaves the flags out rather than the row."""
    if not _mf.parse_secrets(row):
        return []
    try:
        from services.apps import app_secrets
        return [{k: v for k, v in s.items() if k in ("name", "required", "description",
                                                     "sends_to", "env", "set", "declared")}
                for s in app_secrets.status_for(row)]
    except Exception:
        logger.exception("App %s: the secrets listing failed", row.get("slug"))
        return [{**s, "set": False, "declared": True} for s in _mf.parse_secrets(row)]


def _step_fields(row: dict) -> dict:
    """Where the app's steps run, in the card's words, and whether the app
    has a live external link (a step-running app reachable by a link gets
    the "link input is data" line). Synchronous, best effort: a lookup that
    fails leaves the field out rather than the row."""
    out: dict = {}
    try:
        from services.apps import app_steps
        from services.remote.remote_status import resolve_execution_target
        from storage import remote_store
        identity, _vis = app_steps.identity_for(row)
        target, _reason = resolve_execution_target(
            row.get("agent") or "", identity.creds_user_sub or None, identity.role)
        machine_id = placement.machine_of(target)
        if not machine_id:
            out["step_target"] = {"kind": placement.SITE_LOCAL}
        else:
            machine = remote_store.get_remote_machine(machine_id) or {}
            out["step_target"] = {"kind": "machine",
                                  "name": machine.get("name") or target[:8]}
    except (ImportError, psycopg.Error, VisibilityUnavailable):
        logger.debug("app %s: step placement lookup failed", row.get("slug"), exc_info=True)
    try:
        from storage.sharing import share_store
        out["has_live_link"] = any(
            s.get("scope") == "external" and share_store.is_live(s)
            for s in share_store.list_target_shares("app", row["id"]))
    except (ImportError, psycopg.Error):
        logger.debug("app %s: share lookup failed", row.get("slug"), exc_info=True)
    return out


def _requires_status(agent: str, requires: dict, u: UserContext,
                     mcps_by_agent: dict[str, dict[str, str]], row: dict) -> dict:
    """Which of an app's declared needs are met: an MCP when the agent has
    it assigned, a provider when the identity the app's calls RUN WITH has
    an account on one of the agent's MCPs that uses it — the agent's
    service account for a shared app, the owner's for a personal one (the
    lookup ``integrations.status`` performs; the card names the account
    and whose it is). Each MCP carries the name a person reads for it
    (``community_agents_catalog._mcp_label``, from its installed manifest)."""
    mcps = [m for m in (requires.get("mcps") or []) if isinstance(m, str)]
    providers = [p for p in (requires.get("providers") or []) if isinstance(p, str)]
    if not mcps and not providers:
        return {"mcps": [], "providers": []}
    if agent not in mcps_by_agent:
        mcps_by_agent[agent] = _mf.assigned_mcp_keys(agent)
    keys = mcps_by_agent[agent]
    from services.community.community_agents_catalog import _mcp_label
    from services.mcp import mcp_registry
    status: dict = {"mcps": [{"name": m, "label": _mcp_label(m, mcp_registry.get_manifest(m), None),
                              "assigned": bool(keys.get(m))} for m in mcps],
                    "providers": []}
    if providers:
        from services.apps import catalog
        known = {p["provider"]: p for p in catalog.provider_status(agent, row, u)}
        for p in providers:
            hit = known.get(p) or {}
            status["providers"].append({
                "provider": p, "mcp": hit.get("mcp", ""),
                "connected": bool(hit.get("connected")),
                "account": hit.get("account", ""), "identity": hit.get("identity", ""),
            })
    return status


def _runtime_fields(row: dict, u: UserContext) -> dict:
    """What a folder app adds to the shape: the kind, the tree
    hash the client document is addressed by, the preview copy's hash for
    whoever may open it, the deploy state and the server's state."""
    from services.apps import app_sandbox, app_supervisor, releases
    if not db_apps.app_kind_of(row).serves_tree:
        return {"kind": db_apps.APP_KIND_FILE}
    preview_sha = ""
    if _can_approve_surface(row, u):
        pd = releases.preview_dir(row)
        if (pd / releases.MANIFEST_NAME).is_file():
            preview_sha = releases.tree_sha(pd)
    status = app_supervisor.status(row["id"])
    pending = int(row.get("pending_release") or 0)
    return {
        "kind": db_apps.APP_KIND_FOLDER,
        "release_sha": row.get("release_sha256") or "",
        "preview_sha": preview_sha,
        "has_server": releases.live_runs_server(row),
        "deploy_state": row.get("deploy_state") or db_apps.DEPLOY_IDLE,
        "pending_release": pending,
        # The approval card judges the release that waits, which may bring
        # a server the live one has not (or drop one).
        "pending_has_server": bool(pending and app_sandbox.server_entry(
            releases.app_release_dir(row) / str(pending))),
        "deploying": _deploy_lock(row["id"]).locked(),
        "server": status["server"],
        "server_error": status["error"],
    }


@router.get("/v1/apps")
async def list_apps(
    agent: str,
    user: UserContext | None = Depends(get_current_user),
):
    """The viewer's merged app list: shared rows first, then their own
    personal rows (each by position; order[0] is the default tab). Standing
    rows only — chat/project Dock pins serve through
    ``GET /v1/chats/{chat_id}/pins``. Shared rows the viewer hid for
    themselves (S2) still return, flagged ``hidden_for_me`` — the client
    keeps them off the strip and offers restore."""
    u = require_auth(user)
    require_agent_access(u, agent)

    def _load() -> list[dict]:
        username = _viewer_username(u)
        # A per-user template app this member never got (a crash mid-loop,
        # a restore) is queued for the seeder here, at most once a minute.
        if not u.is_api_key:
            from services.community import template_app_seeder
            try:
                template_app_seeder.heal_missing(agent, u.sub, username)
            except Exception:
                logger.exception("template app heal failed for %s", agent)
        return shape_app_rows(task_store.list_apps(
            agent, username, viewer_sub=u.sub, with_placements=not u.is_api_key), u)

    return {"apps": await asyncio.to_thread(_load)}


@router.get("/v1/apps/{app_id}")
async def read_app(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """One app in the list shape (the full-screen page's header and
    manifest), plus its agent and, for a chat-scoped pin, the chat it
    belongs to; for a viewer a share admits, how (``granted`` for their own
    share, ``placement`` with the agent it sits in for them). Denied is the
    same 404 as missing, like the serve route."""
    u = require_auth(user)

    def _load() -> dict | None:
        row = _visible_row(app_id, u)
        if not row:
            return None
        shaped = shape_app_rows([row], u)[0]
        shaped["agent"] = row.get("agent") or ""
        shaped["chat_id"] = row.get("scope_chat_id") or ""
        if not u.is_api_key:
            grant, placement = _viewer_share(row, u)
            if grant:
                shaped["granted"] = True
                shaped["share_id"] = grant["id"]
            if placement:
                shaped.update(_placement_fields(placement, u))
                shaped["can_manage"] = False
                shaped["can_approve"] = False
                shaped["can_set_secrets"] = False
        return shaped

    out = await asyncio.to_thread(_load)
    if out is None:
        raise HTTPException(status_code=404, detail="App not found")
    return out


@router.get("/v1/apps/{app_id}/state")
async def read_app_state(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """The app's state document for a viewer's page:
    ``{doc, rev}``, ``rev`` 0 for an app never written. Denied is
    the same 404 as missing."""
    u = require_auth(user)

    def _load() -> dict | None:
        if not _visible_row(app_id, u):
            return None
        doc, rev = task_store.get_app_state(app_id)
        return {"doc": doc, "rev": rev}

    out = await asyncio.to_thread(_load)
    if out is None:
        raise HTTPException(status_code=404, detail="App not found")
    return out


@router.post("/v1/apps/{app_id}/hide")
async def hide_app_for_me(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """S2 hide-for-me: park a SHARED standing app off the CALLER's strip
    only — any role (this is the viewer's ✕; the team-wide soft-unpin stays
    ``DELETE /v1/apps/{id}`` behind ``_can_manage``). Personal rows are
    refused: their owner already has the real unpin."""
    u = require_auth(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if row.get("username"):
        # A grantee parks another user's personal app off their own list
        # through the share row; the owner has the real unpin.
        if await asyncio.to_thread(_set_grant_hidden, row, u, True):
            return {"status": "ok"}
        raise HTTPException(
            status_code=400,
            detail="Only a shared app can be hidden for you. Unpin your "
                   "own app instead.",
        )
    if task_store.app_is_scoped(row):
        raise HTTPException(status_code=400,
                            detail="Dock pins cannot be hidden per-user")
    await asyncio.to_thread(task_store.hide_app_for_user, app_id, u.sub)
    return {"status": "ok"}


def _set_grant_hidden(row: dict, u: UserContext, hidden: bool) -> bool:
    """Flip the caller's own hide on their grant of a personal app. False
    when the caller is the owner or holds no grant (the caller then takes
    the row's own path)."""
    if (row.get("owner_sub") or "") == u.sub:
        return False
    from services.apps import audience
    from storage.sharing import share_store
    if not share_store.set_grant_hidden("app", row["id"], u.sub, hidden):
        return False
    audience.forget(row["id"])
    return True


@router.post("/v1/apps/{app_id}/unhide")
async def unhide_app_for_me(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Restore a hide-for-me (S2). Idempotent."""
    u = require_auth(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if row.get("username") and await asyncio.to_thread(_set_grant_hidden, row, u, False):
        return {"status": "ok"}
    await asyncio.to_thread(task_store.unhide_app_for_user, app_id, u.sub)
    return {"status": "ok"}


# ── The platform catalog ─────────────────


def _catalog_entry(row: dict, u: UserContext | None, *, feed: str = "", method: str = "",
                   unattended: bool = False, role: str | None = None) -> dict:
    """The declared, approved entry the viewer clears the floor of; raises
    the refusal otherwise. ``unattended`` is the platform basis (a handler
    of the app itself): the approval is the floor.
    ``role`` judges the floor instead of ``u``'s standing: an agent session
    is judged at its per-agent row, never its owner's platform role."""
    for a in _mf.parse_actions(row):
        if feed and a.get("type") == "data_feed" and a.get("feed") == feed:
            break
        if method and a.get("type") == "platform" and a.get("method") == method:
            break
    else:
        raise HTTPException(status_code=404, detail="not declared by this app")
    if not task_store.app_actions_approved(row):
        raise HTTPException(status_code=409, detail="actions not approved")
    if not unattended and not _mf.meets_floor(a, role or _mf.caller_role(row, u)):
        raise HTTPException(status_code=403, detail=_mf.floor_reason(a))
    return a


@router.get("/v1/apps/{app_id}/catalog/{feed}")
async def read_catalog_feed(
    app_id: str,
    feed: str,
    user: UserContext | None = Depends(get_current_user),
):
    """A feed's snapshot for this viewer, with the sequence deltas continue
    from. The two host-answered feeds are not served here."""
    from services.apps import catalog
    u = require_auth(user)
    if feed not in catalog.FEEDS or feed in catalog.CLIENT_FEEDS:
        raise HTTPException(status_code=404, detail="unknown feed")
    if feed == "notifications" and u.is_api_key:
        # The inbox spans every agent; ``/v1/notifications`` answers a
        # bearer the definitions only, and an app's page is no way round it.
        raise HTTPException(status_code=403, detail="the inbox is a person's own page")

    def _load() -> dict:
        row = _visible_row(app_id, u)
        if not row:
            raise HTTPException(status_code=404, detail="App not found")
        _catalog_entry(row, u, feed=feed)
        agent = row.get("agent") or ""
        return {"rows": catalog.snapshot(feed, agent, u),
                "seq": catalog.current_seq(u.sub, "" if feed == "notifications" else agent, feed)}

    return await asyncio.to_thread(_load)


class PlatformCallRequest(BaseModel):
    args: Any = None


def method_gate(app_id: str, u: UserContext, method: str, args: Any) -> tuple[dict, str, Any]:
    """The route's gates of a platform method, in one place: the row the
    viewer may reach, the role their floors are judged at, the declared and
    approved entry with its floor, and the entry's argument schema.
    ``(row, role, args)``. A media link's every request passes here again
    (``api/apps/app_media.py``), so what a page's call is refused, a link
    that is already out is refused too. Sync: call it off the loop."""
    row = _visible_row(app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    role = _mf.caller_role(row, u)
    entry = _catalog_entry(row, u, method=method, role=role)
    if entry.get("args_schema"):
        validated, err = _mf.validate_args(entry["args_schema"], args)
        if err:
            raise HTTPException(status_code=400, detail=err)
        args = validated
    return row, role, args


@router.post("/v1/apps/{app_id}/catalog/{method}")
async def call_catalog_method(
    app_id: str,
    method: str,
    req: PlatformCallRequest | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """One platform method as the viewer: ``{ok, result}`` or ``{ok: false,
    reason}``. Paced before any work (``call_rate.platform_call``: a
    reserve for a page that opens, then the steady rate); a refusal says
    how long to wait."""
    from services.apps import call_rate, catalog
    u = require_auth(user)
    if method not in catalog.METHODS:
        raise HTTPException(status_code=404, detail="unknown platform method")
    args = req.args if req else None
    actor = f"user:{u.sub}"
    def too_fast(e: call_rate.TooFast) -> JSONResponse:
        return JSONResponse({"detail": call_rate.TOO_FAST, "retry_after_ms": e.retry_after_ms},
                            status_code=429, headers={"Retry-After": str(e.retry_after_s)})

    try:
        call_rate.platform_call(app_id, actor, method, catalog.call_cost(method, args))
    except call_rate.TooFast as e:
        return too_fast(e)

    def _run() -> dict:
        from api.agents import files as files_api
        row, role, gated = method_gate(app_id, u, method, args)
        try:
            return {"ok": True, "result": catalog.run_method(method, row.get("agent") or "", row, u, gated,
                                                              role=role,
                                                              path_gate=files_api.safe_agent_path)}
        except ValueError as e:
            return {"ok": False, "reason": str(e)}
        except PermissionError as e:
            return {"ok": False, "reason": str(e)}

    try:
        async with call_rate.slot(app_id, actor):
            out = await asyncio.to_thread(_run)
    except call_rate.TooFast as e:
        return too_fast(e)
    await finish_platform_result(out, u.sub)
    return out


async def _forget_db_copies(out: dict, row: dict) -> None:
    """``app.forget_copies``: the removal holds the deploy lock, so a release
    or a rollback never starts under it. The lock is taken only when free,
    never waited on: a release going live holds it while its server starts,
    and an app that purges at boot would stall that start, so it is told to
    call again at its next purge. A running preview holds a copy open, so it
    stops first."""
    from services.apps import app_supervisor, releases
    lock = releases._deploy_lock(row["id"])
    if lock.locked():
        out["ok"], out["reason"] = False, "a release is going live, try again after it"
        return
    async with lock:
        await app_supervisor.stop(row["id"], app_supervisor.PREVIEW)
        out["result"]["removed"] = await asyncio.to_thread(releases.drop_db_copies, row)


async def finish_platform_result(out: dict, user_sub: str) -> None:
    """The async tail of a platform method: a notification to oneself goes
    out like any other (toast, inbox, the catalog's own feed); a file the
    method wrote is announced like a pin's (dashboards and satellites)."""
    if not out.get("ok") or not isinstance(out.get("result"), dict):
        return
    if (forget := out["result"].pop("_forget", None)) is not None:
        await _forget_db_copies(out, forget)
    delivery = out["result"].pop("_delivery", None)
    if delivery:
        from services.notifications import notification_manager
        await notification_manager._deliver_to_user(user_sub, delivery)
    written = out["result"].pop("_written", None)
    if written:
        agent, rel, host_path = written
        from pathlib import Path as _Path

        from api.media.uploads import _push_upload_to_active_remote_sessions
        from services.notifications import notification_manager
        await notification_manager.broadcast_file_updated(agent, rel, source="disk")
        await _push_upload_to_active_remote_sessions(agent, rel, _Path(host_path))
    setup = out["result"].pop("_setup", None)
    if setup:
        # ``setup.complete``: the same service
        # the complete_setup tool's route runs, for the viewer alone.
        from services.agents import setup_state
        if setup["scope"] == "user":
            done = await setup_state.complete_user_setup(setup["agent"], setup["username"], setup["sub"])
        else:
            from storage.agents import agent_store
            row = await asyncio.to_thread(agent_store.get_agent, setup["agent"]) or {}
            done = await setup_state.complete_agent_setup(setup["agent"], row)
            done.pop("agent", None)
        out["result"].update(done)


# One keep-warm per (app, viewer) per window: the host page asks on every
# open; the pool entry it builds outlives the window on its own grace.
_WARM_MIN_INTERVAL_S = 600.0


@router.post("/v1/apps/{app_id}/warm")
async def warm_app(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Keep the app's tool manager warm: any accessor of an approved app may
    ask, the build runs in the background under the app's own identity
    (exactly what a click would build), and the entry stays for the
    keep-warm grace. 202 when a build was scheduled, 204 when there is
    nothing to build (no tool buttons, no approval, asked recently)."""
    u = require_auth(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    from services.apps import headless_exec

    def _warmable() -> bool:
        return bool(headless_exec.manifest_mcps(row)) and task_store.app_actions_approved(row)

    if not await asyncio.to_thread(_warmable):
        return Response(status_code=204)
    try:
        _check_fire_rate(app_id, "\x00warm", u.sub, interval=_WARM_MIN_INTERVAL_S)
    except HTTPException:
        return Response(status_code=204)

    # The classes this opener's own presses take (a press below the app's
    # identity runs in a session of its own).
    reaches = await asyncio.to_thread(headless_exec.warm_reaches, row, u)

    async def _build() -> None:
        try:
            for reach in reaches:
                await headless_exec.warm(row, reach)
        except Exception:
            logger.exception("app warm failed: app=%s", row.get('slug'))

    background.spawn(_build(), name="warm", owner="app-warm", at_stop=background.FINISH)
    return Response(status_code=202)


class OrderRequest(BaseModel):
    agent: str
    ids: list[str]


@router.put("/v1/apps/order")
async def reorder_apps(
    req: OrderRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Reorder the viewer's merged list. Positions renumber WITHIN each
    scope group; moving shared rows needs editor+ (viewers may still
    reorder their own personal rows — their shared subsequence must arrive
    unchanged)."""
    u = require_auth(user)
    require_agent_access(u, req.agent)

    def _apply() -> str:
        rows = {r["id"]: r for r in task_store.list_apps(req.agent, _viewer_username(u))}
        wanted = [rows[i] for i in req.ids if i in rows]
        if len(wanted) != len(rows):
            return "The list is stale. Refresh it and try again."
        shared_new = [r["id"] for r in wanted if not r["username"]]
        personal_new = [r["id"] for r in wanted if r["username"]]
        shared_cur = [r["id"] for r in task_store.list_apps(req.agent, "")]
        if shared_new != shared_cur and not (u.is_admin or u.can_edit_agent(req.agent)):
            return "editor role required to reorder shared apps"
        updates = [(i, pos) for pos, i in enumerate(shared_new)]
        updates += [(i, pos) for pos, i in enumerate(personal_new)]
        task_store.set_app_positions(updates)
        return ""

    err = await asyncio.to_thread(_apply)
    if err:
        raise HTTPException(status_code=409 if "stale" in err else 403, detail=err)
    return {"status": "ok"}


@router.delete("/v1/apps/{app_id}")
async def unpin_app(
    app_id: str,
    user: UserContext | None = Depends(get_current_user),
):
    """Dashboard-side unpin is SOFT: the row is hidden, not deleted — the
    workspace ``.html``, the actions manifest AND its approval all survive,
    so an agent ``pin_app(slug)`` restores the app exactly as approved.
    The agent-side unpin hook is the hard delete."""
    u = require_auth(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if not _can_manage(row, u):
        raise HTTPException(status_code=403, detail="Not authorized to unpin this app")
    # A folder app's server stops with the soft unpin.
    from services.apps import app_supervisor
    await app_supervisor.stop(app_id)
    # The parked set stays bounded: rows the hide pruned take their release
    # copies with them (the database owns the rows, not the files).
    pruned: list[dict] = []
    paused: list[dict] = []
    await asyncio.to_thread(task_store.set_app_hidden, app_id, True, pruned=pruned, paused=paused)
    if paused:
        # The paused shares leave their people's inboxes and panels: tell them.
        from services.sharing import share_inbox

        def _targets() -> dict[str, set[str]]:
            out: dict[str, set[str]] = {}
            for share in paused:
                for sub, agents in share_inbox.targets_for(share).items():
                    out.setdefault(sub, set()).update(agents)
            return out
        await share_inbox.send(await asyncio.to_thread(_targets))
    from services.apps import media_links
    media_links.drop_app(app_id)
    if pruned:
        from services.apps import app_lifecycle, releases
        await app_lifecycle.forget_rows(pruned)
        for gone in pruned:
            await app_supervisor.stop(gone["id"])
            await asyncio.to_thread(releases.remove_release_dir, gone)
    return {"status": "ok"}


class PurgeRequest(BaseModel):
    confirm: str = ""


@router.post("/v1/apps/{app_id}/purge")
async def purge_app(
    app_id: str,
    req: PurgeRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """"Delete app and its data": the row, the
    releases, the database and the folder. A person at the keyboard who
    may manage the row, who typed the slug. A soft-unpinned app is purged
    too: its folder and data stay until this removes them."""
    u = require_human(user)
    row = await asyncio.to_thread(_visible_row, app_id, u, hidden_too=True)
    if not row or (row.get("hidden") and not _can_manage(row, u)):
        raise HTTPException(status_code=404, detail="App not found")
    if not _can_manage(row, u):
        raise HTTPException(status_code=403, detail="Not authorized to delete this app")
    if (req.confirm or "").strip().lower() != row["slug"]:
        raise HTTPException(status_code=400, detail="Type the app's ID to confirm.")
    from services.apps import app_lifecycle, media_links
    media_links.drop_app(app_id)
    return await app_lifecycle.purge(row)

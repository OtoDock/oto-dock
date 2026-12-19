"""Declared-action execution (``/v1/apps/{id}/approve``, ``/actions``,
``/actions/batch``).

Buttons in app JS call ``otodock.action(id, args)``: declared ids only,
validated against the user-approved manifest (services/apps/manifest.py).
fire_task and mcp_tool execute HERE; send_prompt rides the chat WS
(ws/dashboard_chat.py) with the backchannel authority downgrades. Page args
NEVER reach a prompt or a tool un-gated: fire_task substitutes them only
through a user-approved ``args_schema`` (schema-less = verbatim, args
rejected), and mcp_tool validates them against its schema then merges UNDER
the declared ``fixed_args`` before the headless executor
(services/apps/headless_exec.py) runs the one declared tool. Split out of
``apps.py`` (the size cap) — the rate dict stays there so every caller and
test shares one.
"""

import asyncio
import copy
import hashlib
import json
import logging
from typing import Any, cast

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from api.apps.apps import (
    PressTooFast,
    _can_approve_surface,
    _check_fire_rate,
    _visible_row,
)
from auth.providers import (
    UserContext,
    effective_role_of,
    get_current_user,
    require_auth,
    require_human,
)
from services.apps import manifest as _mf
from services.apps.manifest import _manifest_target_error
from services.apps.releases import _deploy_lock
from storage import database as task_store

logger = logging.getLogger("otodock.apps")
router = APIRouter()

#: The plain approval never approves the manifest a waiting release carries:
#: that release's card does, in the one click that takes it live.
APPROVE_ON_CARD = "A release of this app is waiting: approve it on its card."
#: Nor a manifest a deploy is writing while it decides whether it waits.
BEING_DEPLOYED = "The app is being deployed. Try again in a moment."


class ApproveRequest(BaseModel):
    sig: str


@router.post("/v1/apps/{app_id}/approve")
async def approve_app(
    app_id: str,
    req: ApproveRequest,
    user: UserContext | None = Depends(get_current_user),
):
    """Approve the declared-actions manifest. The body carries the sig the
    client RENDERED, so a manifest mutated after the approval card was shown
    is refused (409) — the user only ever approves actions they saw. The
    approver must hold run authority for every fire_task target: approval
    is what delegates the run to every app viewer.

    Human-only (``require_human``): the session JWT an agent sandbox holds
    resolves to its owner's role, so on the role alone an editor-owned
    session could pin a manifest and approve it itself, and every button
    would then run on the editor's standing authority with nobody having
    seen the card.

    The approval records the person's role on the agent as the store reads
    it now (what a team app's scripts are granted by). An approval of a row
    already approved is accepted: a manager's raises the role recorded for
    the same signature, and no approval lowers it."""
    u = require_human(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if not _can_approve_surface(row, u):
        raise HTTPException(status_code=403, detail="Not authorized to approve this app's actions")

    err = await asyncio.to_thread(_manifest_target_error, row, u)
    if err:
        raise HTTPException(status_code=403, detail=err)
    if int(row.get("pending_release") or 0):
        raise HTTPException(status_code=409, detail=APPROVE_ON_CARD)
    if _deploy_lock(row["id"]).locked():
        raise HTTPException(status_code=409, detail=BEING_DEPLOYED)
    from services.mcp import outside_picks
    refused = await asyncio.to_thread(outside_picks.approval_refusal, row, u.sub)
    if refused:
        raise HTTPException(status_code=409, detail=refused)
    role = await asyncio.to_thread(effective_role_of, u.sub, row["agent"])
    ok = await asyncio.to_thread(task_store.approve_app_actions, app_id, req.sig, u.sub, approved_role=role)
    if not ok:
        raise HTTPException(status_code=409, detail="The app.json changed. Review it again.")
    fresh = await asyncio.to_thread(task_store.get_app, app_id) or row
    from services.apps import outside_reach
    await asyncio.to_thread(outside_reach.approved_again, fresh)
    await asyncio.to_thread(outside_picks.app_released, fresh)
    out: dict = {"status": "ok"}
    # An approval here (the plain card — the deploy card runs its own
    # go-live) is also what makes the app's handlers real: its schedules
    # become task rows and its events reach the index.
    if task_store.app_kind_of(row).may_serve:
        from services.apps import app_handlers
        try:
            await app_handlers.sync_rows(fresh)
        except Exception:
            logger.exception("App %s: handler rows out of step after approval", row.get("slug"))
    # The folders of the manifest the live release carries (a rollback put
    # it back); a waiting release makes its own at its approval.
    from services.apps import app_folders
    if app_folders.declares_folders(fresh) and not int(fresh.get("pending_release") or 0):
        out["folders"] = await asyncio.to_thread(app_folders.ensure_created_dirs, fresh)
    return out


class ActionRequest(BaseModel):
    args: Any = None
    #: The page follows a press's job: a call past the press's wait answers
    #: ``running`` with a job its host reads until the end.
    follow: bool = False


class PressRouteRequest(ActionRequest):
    #: Whether the page that asks has a chat open: with none, the button's
    #: own fallback (``none``) makes a chat too.
    chat_open: bool = False
    #: The agent whose page asks: a press from an app placed in another
    #: agent is asked for that agent. Empty (the app's own page, an older
    #: tab): the app's own agent.
    agent: str = ""


def _validate_action_args(action: dict, args) -> dict:
    """Gate page-supplied args behind the action's user-approved schema.
    Schema-less actions take NO args (fail-closed: unexpected input is
    refused, not dropped). Raises HTTPException on any mismatch."""
    schema = action.get("args_schema")
    if not schema:
        if args:
            raise HTTPException(status_code=400, detail="This action takes no arguments")
        return {}
    validated, err = _mf.validate_args(schema, args)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return cast("dict", validated)


FILE_ON_A_LINK = "This button names a file, and a shared link opens no file."


def _judge_file_fields(row: dict, action: dict, validated: dict, u: UserContext | None,
                       actor: str, handler: str) -> dict:
    """A declared file field: every file the page named on a tool button is
    judged for the presser, inside the app's declared folders, by the files
    methods' own gate (``catalog.resolve_app_file``: a member of the agent,
    the declared prefix as written and as resolved, the presser's own role
    on the files API, the never-declarable names); the app's own handler or
    step is judged as the app. The tool gets the checked place, ``/`` and
    the agent-relative path. Blocking: call it in a thread."""
    fields = _mf.file_fields(action, validated)
    if not fields:
        return validated
    if not handler and (actor or u is None):
        raise HTTPException(status_code=403, detail=FILE_ON_A_LINK)
    from api.agents.files import safe_agent_path
    from services.apps import catalog
    who = catalog.app_principal(row) if handler else u
    out = copy.deepcopy(validated)
    for name, index, field, mode in fields:
        holder = out if index is None else out[name][index]
        try:
            _raw, rel, _place = catalog.resolve_app_file(
                "files.write" if mode == "write" else "files.read", row["agent"], row, who,
                {"path": holder[field]}, safe_agent_path)
        except (PermissionError, ValueError) as e:
            raise HTTPException(status_code=403, detail=f"{field}: {e}") from e
        holder[field] = "/" + rel
    return out


def merge_checks(task_checks: list[str], action_checks: list[str]) -> list[str]:
    """Checks: a button's checks (names of the agent's checks) join the
    task's refs for the pressed run; a name that is no check on the agent
    stays a visible error verdict at turn end, never a silent skip."""
    return list(dict.fromkeys([*(task_checks or []),
                               *(f"agent:{n}" for n in action_checks if isinstance(n, str) and n)]))


def press_follows(follow: bool, u: UserContext | None, *, actor: str, handler: str) -> bool:
    """Whether a press's call may become a job its page follows: a signed-in
    person's page that asks. A link's visitor, an app's handler and a step
    keep today's answer."""
    return follow and u is not None and not actor and not handler


async def _run_action(row: dict, action_id: str, args, u: UserContext | None,
                      *, actor: str = "", handler: str = "", follow: bool = False) -> dict:
    """Execute one declared fire_task or mcp_tool action on an accessible
    row; every refusal is an HTTPException (the single route surfaces it as
    the response, the batch route as that entry's line). send_prompt
    actions are delivered through the chat WS instead.

    Page args only ever pass through the action's user-approved
    ``args_schema``: a schema-less fire_task fires VERBATIM (args rejected —
    a page-controlled prompt_override would be prompt injection with full
    task authority); with a schema, validated args substitute into the task
    prompt. mcp_tool merges validated args UNDER the declared fixed_args and
    runs the one declared tool headlessly (no agent session, no LLM turn).

    ``actor`` names a caller that is not a platform user (``share:<id>``,
    an external link): it keys the rate limits and the log, the floor sees
    an outside person (``manifest.LINK_ROLE``: only a button floored
    ``external`` answers it), and a task run records the share as its
    trigger source. No principal object is ever built for a link.

    ``handler`` names the app's own handler pressing the button from inside
    a delivery: unattended, so the floor is the
    approval itself (the card said wakes may press the buttons), and a task
    run records ``app:<row id>:<handler>`` as its source."""
    app_id = row["id"]
    who = actor or (u.sub if u else "")
    action = _mf.find_action(row, action_id)
    if action is None:
        raise HTTPException(status_code=404, detail="Unknown action")
    if action.get("type") == "send_prompt":
        raise HTTPException(status_code=400, detail="This action is delivered through the chat")
    if action.get("type") == "data_feed":
        raise HTTPException(status_code=400,
                            detail="Feeds are answered by the host page, not fired")
    if action.get("type") == "platform":
        raise HTTPException(status_code=400,
                            detail="Platform methods are called through otodock.platform, not fired")
    if not task_store.app_actions_approved(row):
        raise HTTPException(status_code=409, detail="Actions not approved")
    if not handler:
        role = _mf.LINK_ROLE if actor.startswith("share:") else await asyncio.to_thread(_mf.caller_role, row, u)
        if not _mf.meets_floor(action, role):
            raise HTTPException(status_code=403, detail=(
                "This button does not work on a shared link." if role == _mf.LINK_ROLE
                else _mf.floor_reason(action)))

    if action.get("type") == "mcp_tool":
        # Click-time re-check: the MCP's availability. The press runs as the
        # app's own identity, never on its approver's standing.
        keys = await asyncio.to_thread(_mf.assigned_mcp_keys, row["agent"])
        if keys.get(action.get("mcp") or "") != action.get("mcp"):
            raise HTTPException(status_code=409, detail="This action's MCP is no longer available")
        validated = _validate_action_args(action, args)
        validated = await asyncio.to_thread(_judge_file_fields, row, action, validated, u, actor, handler)
        merged = _mf.merge_fixed_args(action.get("fixed_args") or {}, validated)
        from services.apps import headless_exec
        # `${account.email}` in an argument (fixed or page-supplied) is the
        # connected account the call runs with — an app never asks a
        # viewer to type the address a Google tool wants.
        merged = await asyncio.to_thread(headless_exec.fill_account_args, row, action, merged)
        merged_json = json.dumps(merged, sort_keys=True, separators=(",", ":"))
        if len(merged_json.encode("utf-8")) > 8192:
            raise HTTPException(status_code=400, detail="Arguments too large")
        # Args-aware, shorter interval for direct tool calls: the schema
        # bounds every value and the headless in-flight guard + the tool's
        # own latency do the heavy limiting. Identical repeat calls (a
        # toggle double-press) still wait the full second.
        args_key = hashlib.sha256(merged_json.encode("utf-8")).hexdigest()[:16]
        _check_fire_rate(app_id, action_id, who, args_key=args_key,
                         interval=2.0 if actor else 1.0)
        # A value the presser chose never reaches past the presser: a press
        # below the app's identity runs at the presser's own reach.
        reach = await asyncio.to_thread(
            headless_exec.press_reach, row, u, actor=actor, handler=handler,
            chose=headless_exec.chooses(action, validated))
        followed = press_follows(follow, u, actor=actor, handler=handler)
        return await headless_exec.execute_app_tool(
            row, action, merged, reach=reach,
            payer=headless_exec.press_payer(row, u, actor=actor, handler=handler),
            follow=followed, presser=u.sub if followed and u is not None else "")

    # fire_task
    task_id = action.get("task_id") or ""
    dyn = await asyncio.to_thread(task_store.get_dynamic_task, task_id)
    # Re-checked at click time: the task may have been edited, rescoped or
    # deleted since approval, and the one judge the approval asked answers.
    err = await asyncio.to_thread(_mf.task_button_refusal, row, dyn)
    if err:
        raise HTTPException(status_code=409, detail=err)
    validated = _validate_action_args(action, args)
    _check_fire_rate(app_id, action_id, who)

    from services.scheduler import scheduler
    task_def = scheduler._row_to_task(cast("dict", dyn))
    task_def.checks = merge_checks(task_def.checks, action.get("checks") or [])
    prompt_override = None
    if action.get("args_schema"):
        # Safe now: the values are schema-bounded (type/enum/length) and the
        # SCHEMA was what the user approved — never free-form page text.
        from services.scheduler.trigger_manager import _substitute_placeholders
        # A caller that is not a platform user (an external link's visitor,
        # a handler woken by a trigger delivery) brings outside values:
        # fenced as webhook data is.
        prompt_override = _substitute_placeholders(
            task_def.prompt or "", validated, fence=bool(actor)) or ""
        if len(prompt_override) > 8000:
            raise HTTPException(status_code=400, detail="Prompt too large after substitution")
    from services.scheduler import task_kinds
    if handler:
        source, trigger_type = f"app:{row['id']}:{handler}", task_kinds.TRIGGER_APP_HANDLER
    elif actor.startswith("share:"):
        source, trigger_type = f"{actor}:{action_id}", task_kinds.TRIGGER_APP_ACTION
    else:
        source, trigger_type = f"{row['slug']}:{action_id}", task_kinds.TRIGGER_APP_ACTION
    run_id = await scheduler.trigger_task_now(
        task_def, trigger_type=trigger_type,
        trigger_source=source,
        prompt_override=prompt_override,
    )
    logger.info(
        "App action fired: app=%s, action=%s, "
        "task=%s, by=%s, run=%s",
        row['slug'], action_id, task_id, who[:24], run_id
    )
    return {"status": "ok", "run_id": run_id}


class BatchCall(BaseModel):
    call_id: str
    action_id: str
    args: Any = None
    follow: bool = False


class BatchRequest(BaseModel):
    calls: list[BatchCall]


BATCH_MAX_CALLS = 32   # an app's actions at most (manifest.MAX_ACTIONS)
BATCH_MIN_INTERVAL_S = 1.0


def paced_batch(e: PressTooFast) -> JSONResponse:
    """A batch refused for its pace: none of its calls ran, and the 429
    names the rest of the second, so the host sends the batch again then."""
    return JSONResponse({"detail": e.detail, "retry_after_ms": e.retry_after_ms},
                        status_code=429, headers=e.headers)


def refusal_line(e: HTTPException, fires: bool) -> dict:
    """A batch entry's refusal. A press inside its gap names its wait when a
    host may send it once more: a tool call, never a task's, whose gap is the
    guard against a double press (a run costs an agent turn)."""
    out: dict = {"status": "denied", "reason": e.detail, "code": e.status_code}
    if isinstance(e, PressTooFast) and not fires:
        out["retry_after_ms"] = e.retry_after_ms
    return out


async def _delivery_caller(request: Request, app_id: str) -> tuple[dict, dict] | None:
    """The app's own server pressing a button from inside a handler:
    the launch token as the bearer plus the forwarded claim of
    principal ``platform`` whose delivery is in flight. None when the bearer
    is not a launch token (the cookie path decides then)."""
    from api.apps import app_proxy
    from services.apps import app_tokens
    token = app_proxy._bearer(request.headers)
    if not token or not app_tokens.verify(token, app_id, app_tokens.PURPOSE_LAUNCH):
        return None
    row = await asyncio.to_thread(task_store.get_app, app_id)
    if not row:
        return None
    if await asyncio.to_thread(task_store.app_row_dormant, row):
        raise HTTPException(status_code=404, detail="App not found")
    await app_proxy.caller_from_token(token, row)   # 401 unless the running instance's
    forwarded = request.headers.get("x-otodock-viewer", "")
    d = await app_proxy.inflight_delivery(forwarded, row)
    # An inbound wake never presses a button: a
    # vendor's event starts no agent turn and no tool call.
    if (app_tokens.verify(forwarded, app_id, app_tokens.PURPOSE_CALLER) or {}).get("kind") == "inbound":
        raise HTTPException(status_code=403, detail="not available to an inbound wake")
    return row, d


async def _step_caller(request: Request, app_id: str) -> tuple[dict, dict] | None:
    """A step's script pressing a button from inside its run:
    the bearer is the step's own caller claim, in flight. None
    when the bearer is not a step claim."""
    from api.apps import app_proxy
    row = await asyncio.to_thread(task_store.get_app, app_id)
    if not row:
        return None
    got = await app_proxy.step_caller(request.headers, row)
    if got is None:
        return None
    # Dormancy is judged only for a verified step claim: an anonymous call
    # learns nothing about the app and gets the cookie path's 401.
    if await asyncio.to_thread(task_store.app_row_dormant, row):
        raise HTTPException(status_code=404, detail="App not found")
    return row, got[1]


@router.post("/v1/apps/{app_id}/actions/batch")
async def run_app_actions_batch(
    app_id: str,
    req: BatchRequest,
    request: Request,
    user: UserContext | None = Depends(get_current_user),
):
    """Several declared actions in one request: one auth and access pass,
    then every entry runs exactly as the single route would, concurrently
    (a manager fans out up to its call cap), with at most one fire_task per
    batch. The response streams one JSON line per entry as it completes,
    ``{call_id, action_id, ...}`` around the single route's body — a refusal
    is that entry's ``{"status": "denied", "reason", "code"}``, never an
    HTTP error for the batch — so a panel fills as its calls land; a call
    inside its gap adds ``retry_after_ms``. The batch itself is limited to
    one per second per (app, viewer), whatever its buttons: the host spaces
    its batches a second apart when it sends them, the network can bring
    two closer, and the 429 says how long to wait (``paced_batch``)."""
    handler, actor = "", ""
    row: dict | None
    if user is None:
        got = await _delivery_caller(request, app_id)
        if got is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        row, d = got
        handler, actor = d["handler"], f"delivery:{d['id']}"
        u = None
    else:
        u = require_auth(user)
        row = await asyncio.to_thread(_visible_row, app_id, u)
        if not row:
            raise HTTPException(status_code=404, detail="App not found")
    calls = req.calls
    if not 1 <= len(calls) <= BATCH_MAX_CALLS:
        raise HTTPException(status_code=400,
                            detail=f"a batch carries 1 to {BATCH_MAX_CALLS} calls")
    ids = [c.call_id for c in calls]
    if len(set(ids)) != len(ids) or not all(0 < len(i) <= 64 and i.isprintable() for i in ids):
        raise HTTPException(status_code=400, detail="call_id must be unique, 1 to 64 characters")
    try:
        _check_fire_rate(app_id, "\x00batch", actor or cast("UserContext", u).sub, interval=BATCH_MIN_INTERVAL_S)
    except PressTooFast as e:
        return paced_batch(e)

    fire_seen = False
    entries: list[tuple[BatchCall, bool, bool]] = []
    for call in calls:
        action = _mf.find_action(row, call.action_id) or {}
        fires = action.get("type") == "fire_task"
        entries.append((call, fires, fires and fire_seen))
        fire_seen = fire_seen or fires

    async def _one(call: BatchCall, fires: bool, extra_fire: bool) -> dict:
        out: dict = {"call_id": call.call_id, "action_id": call.action_id}
        try:
            if extra_fire:
                raise HTTPException(status_code=429, detail="One task run per batch")
            out.update(await _run_action(row, call.action_id, call.args, u,
                                         actor=actor, handler=handler, follow=call.follow))
        except HTTPException as e:
            out.update(refusal_line(e, fires))
        except Exception:
            # One entry's failure is its own line: a raise here would end
            # the stream and lose every sibling's result.
            logger.exception("App %s: batch entry %s failed", row.get("slug"), call.action_id)
            out.update({"status": "denied", "reason": "the action failed", "code": 500})
        return out

    tasks = [asyncio.ensure_future(_one(c, fires, extra)) for c, fires, extra in entries]

    async def _lines():
        for fut in asyncio.as_completed(tasks):
            yield json.dumps(await fut, separators=(",", ":")) + "\n"

    return StreamingResponse(
        _lines(), media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/v1/apps/{app_id}/actions/{action_id}")
async def run_app_action(
    app_id: str,
    action_id: str,
    request: Request,
    req: ActionRequest | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """One declared action (``_run_action``); the batch route is the same
    execution for several. Without a user, the app's own handler may be
    pressing (``_delivery_caller``)."""
    row: dict | None
    if user is None:
        got = await _delivery_caller(request, app_id)
        if got is None:
            got = await _step_caller(request, app_id)
        if got is None:
            raise HTTPException(status_code=401, detail="Not authenticated")
        row, d = got
        return await _run_action(row, action_id, req.args if req else None, None,
                                 actor=f"delivery:{d['id']}", handler=d["handler"])
    u = require_auth(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    return await _run_action(row, action_id, req.args if req else None, u,
                             follow=bool(req and req.follow))


# What ``validate_app_action`` is handed for a press that will make its
# chat: the door's own gate, run before any chat exists.
NEW_CHAT = "new"


@router.post("/v1/apps/{app_id}/actions/{action_id}/route")
async def route_app_press(
    app_id: str,
    action_id: str,
    req: PressRouteRequest | None = None,
    user: UserContext | None = Depends(get_current_user),
):
    """Where a prompt button's press goes and whether it may go, asked by the
    host before a press that makes a chat or names an item's chat
    (``chat_of``): the gate the press's door runs
    (``artifact_interactions.validate_app_action``), the platform's update,
    and for an answer that makes a chat the drive rule of the chat it would
    make (:func:`_new_chat_refusal`), so a refused press leaves no chat
    behind. A button with ``chat_of`` is answered by :func:`_item_answer`.
    It takes no slot of the press's rate window, which the door that
    delivers takes: its own window has the same numbers, on a key of its
    own."""
    from core import drain, work_gate
    from ws import artifact_interactions as _ai, wire_events as wire
    u = require_human(user)
    row = await asyncio.to_thread(_visible_row, app_id, u)
    if not row:
        raise HTTPException(status_code=404, detail="App not found")
    if not _ai.check_rate(f"route:{u.sub}", f"app:{app_id}"):
        return {"ok": False, "reason": "rate limited"}
    if refused := work_gate.refusal(row.get("agent") or ""):
        return {"ok": False, "reason": refused}
    if drain.holding():
        return {"ok": False, "reason": wire.REASON_UPDATING}
    args = req.args if req else None
    page_agent = (req.agent if req else "") or row.get("agent") or ""
    _interaction, reason = await asyncio.to_thread(
        _ai.validate_app_action, NEW_CHAT, page_agent, u.sub, app_id, action_id, args)
    if reason:
        return {"ok": False, "reason": reason}
    action = _mf.find_action(row, action_id) or {}
    arg = action.get("chat_of")
    answer = await _item_answer(u, row, action_id, args, arg) if arg else {"ok": True, "where": "new"}
    where = answer.get("where")
    makes_chat = where in ("new", "own") or (
        where == "none" and (not (req and req.chat_open) or bool(action.get("new_chat"))))
    if answer.get("ok") and makes_chat:
        refused = await asyncio.to_thread(_new_chat_refusal, u, page_agent)
        if refused:
            return {"ok": False, "reason": refused}
    return answer


def _new_chat_refusal(u: UserContext, agent: str) -> str:
    """Why ``u`` may not drive a new chat of theirs on ``agent``, "" when
    they may: the drive rule asked of the chat the host would make. On a
    Shared-only agent that chat is the agent's shared one, which a person
    below the editor role may not drive, nor remove once made."""
    from core.session import visibility
    chat = {"id": "", "agent": agent, "user_sub": visibility.chat_history_owner(agent, u.sub)}
    return visibility.drive_refusal_for(u, chat)


async def _item_answer(u: UserContext, row: dict, action_id: str, args, arg: str) -> dict:
    """Where a press of a button that names an item's chat goes: ``item``
    with the chat's id when the item's chat takes this person's press now;
    ``own`` (a new chat of their own) when it never will by role, owner,
    place or a live terminal; its sentence, with nothing sent and no chat
    made, while a meeting, another person's turn or an update holds it; and
    ``none`` (the button's own fallback) when no chat is linked."""
    from services.apps import item_chats
    from ws.artifact_interactions import press_refusal
    item = args.get(arg) if isinstance(args, dict) else None
    if isinstance(item, int) and not isinstance(item, bool):
        item = str(item)  # a page's numeric id names the key link_item stored as text
    chat_id = await asyncio.to_thread(item_chats.chat_of, row, item) if isinstance(item, str) else None
    chat = await asyncio.to_thread(task_store.get_chat, chat_id) if chat_id else None
    if not chat:
        return {"ok": True, "where": "none"}
    if not await asyncio.to_thread(item_chats.may_press_into, u, chat):
        return {"ok": True, "where": "own"}
    _interaction, refused = await press_refusal(u, chat, row["id"], action_id, args)
    if refused is None:
        return {"ok": True, "where": "item", "chat_id": chat["id"]}
    if refused.lasts:
        return {"ok": True, "where": "own"}
    return {"ok": False, "reason": refused.reason}

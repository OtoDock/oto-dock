"""Task Management REST API.

Consumed by the React dashboard and the schedules-mcp and delegation-mcp servers.
Auth: API key (server-to-server) OR OAuth2 session cookie (dashboard users).
Mutating endpoints gate token callers on the calling agent — the master key
names it in ``X-Agent-Name``, a session token IS its ``agent`` claim — and
dashboard users on their role.
"""

import asyncio
import json
import logging
import uuid
from typing import cast

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

import config
from api.tasks import run_stream, task_quota
from api.tasks.task_access import (
    _caller_agent,
    _check_agent_access_s2s,
    _check_callback_anchor,
    _check_run_access,
    _check_task_permission,  # noqa: F401  # the run targets and the suites read it here
    _enforce_task_scope,
    _resolve_creator_identity,
    _scope_filter_sub,
    session_reach,
)
from api.tasks.task_changes import (
    _delete_task_impl,
    _edit_task_impl,
    task_to_act_on,
)
from api.tasks.task_machine import (  # noqa: F401
    MACHINE_DEFAULT,
    is_default_machine,
    resolve_task_machine,
    task_run_person,
)
from api.tasks.task_requests import (  # noqa: F401
    CreateOneTimeTaskRequest,
    CreateScheduledTaskRequest,
    EditTaskRequest,
    UpdateOnCompleteRequest,
    _resolve_user_tz,
    _stored_task_mode,
    _validate_checks,
    _validate_task_overrides,
    checked_audience,
    task_audience,
)
from api.tasks.task_views import (
    _enrich_run_with_delegator,
    _enrich_run_with_session_cost,
    _label_run_targets,
    _make_model_resolver,
    _run_count_for,
    _task_view,
)
from auth import automations
from auth.providers import (
    UserContext,
    get_current_user,
    require_agent_access,
    require_auth,
    require_user,
    work_cap,
)
from core.session import session_kind, visibility as _vis
from core.session.visibility import nouser_read_targets
from services.scheduler import scheduler, shared, task_kinds
from storage import database as task_store
from storage.agents import agent_store
from storage.automation import run_status
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("otodock.task-api")
# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])


# --- Endpoints ---


@router.get("/v1/session/current")
async def get_current_session(
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Resolve the CALLER'S OWN session for callback routing — NOT identity.

    Returns only ``{session_id, chat_id, last_active}`` — the anchors an MCP
    needs to route a background-task callback back to the originating chat.
    It deliberately carries NO identity (``user_sub`` / ``user_name`` /
    ``username``): the proxy attributes identity from the caller's signed
    session token, so an MCP must never learn "who the user is" from here.

    Resolution keys off the caller's OWN ``session_id`` (from its session JWT),
    never an agent-name + recency scan. That is the structural fix for the
    identity-bleed bug — two concurrent sessions on the same agent each resolve
    ONLY their own session, so identities can never be mixed.
    """
    u = require_auth(user)

    from core.session.session_state import _sessions

    # Session-JWT caller (every stdio MCP) → resolve ITS OWN session by sid.
    if u.session_id:
        meta = _sessions.get(u.session_id)
        chat = await asyncio.to_thread(task_store.get_chat_by_session, u.session_id)
        return {
            "session_id": u.session_id,
            "chat_id": chat["id"] if chat else None,
            "last_active": meta.get("last_active") if meta else None,
        }

    # No session_id in the token. A dashboard cookie has no single "current
    # agent session" to resolve here; only a trusted master-key s2s caller
    # gets the explicit X-Agent-Name most-recently-active lookup.
    if not u.is_service or not x_agent_name:
        return {"session_id": None, "chat_id": None, "last_active": None}

    from core.session.session_state import _dashboard_notify_queues
    # Exclude task sessions (is_task=True) — they share the agent name but must
    # never be returned as the "current" interactive session.
    agent_sessions = [
        (sid, meta) for sid, meta in _sessions.items()
        if meta.get("agent") == x_agent_name and not meta.get("is_task")
    ]
    if not agent_sessions:
        return {"session_id": None, "chat_id": None, "last_active": None}
    # Prefer sessions with an active dashboard WS (can receive live delivery).
    dashboard_sessions = [
        (sid, meta) for sid, meta in agent_sessions if sid in _dashboard_notify_queues
    ]
    pool = dashboard_sessions if dashboard_sessions else agent_sessions
    latest_sid, latest_meta = max(pool, key=lambda x: x[1].get("last_active", ""))
    chat = await asyncio.to_thread(task_store.get_chat_by_session, latest_sid)
    # Prefer a candidate that actually has a chat over an empty pre-warmed one.
    if not chat and len(pool) > 1:
        for sid, meta in sorted(pool, key=lambda x: x[1].get("last_active", ""), reverse=True):
            if sid == latest_sid:
                continue
            alt_chat = await asyncio.to_thread(task_store.get_chat_by_session, sid)
            if alt_chat:
                latest_sid, latest_meta, chat = sid, meta, alt_chat
                break
    return {
        "session_id": latest_sid,
        "chat_id": chat["id"] if chat else None,
        "last_active": latest_meta.get("last_active"),
    }


@router.post("/v1/tasks/scheduled")
async def create_scheduled_task(
    req: CreateScheduledTaskRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    u = require_auth(user)
    await asyncio.to_thread(_enforce_task_scope, u, req.scope, req.agent)
    if u.is_api_key:
        await asyncio.to_thread(_check_agent_access_s2s, req.agent, _caller_agent(u, x_agent_name))
        if u.acting_sub is not None:
            # A delegation edge is the agent's reach, not the person's: a
            # session minted for a person reaches only the agents they can.
            require_agent_access(u, req.agent)
    else:
        # No platform-level require_write(u): _enforce_task_scope already gates
        # by scope (agent-scope needs per-agent editor+; user-scope any user)
        # and require_agent_access gates agent visibility — so a platform
        # "member" who is a per-agent manager/editor can still schedule tasks.
        require_agent_access(u, req.agent)

    # Exactly one timing primitive must be set for a recurring task.
    if req.schedule and req.interval_seconds is not None:
        raise HTTPException(
            400,
            "schedule and interval_seconds are mutually exclusive — pick one",
        )
    if not req.schedule and req.interval_seconds is None:
        raise HTTPException(
            400,
            "Recurring tasks require either schedule (cron) or interval_seconds",
        )
    if req.interval_seconds is not None:
        err = scheduler._validate_interval_seconds(req.interval_seconds)
        if err:
            raise HTTPException(400, err)
    created_by, acting_sub = _resolve_creator_identity(u, req.scope, _caller_agent(u, x_agent_name))
    model = await _validate_task_overrides(req.agent, req.layer, req.model, created_by)

    machine = await resolve_task_machine(u, req.agent, req.machine, scope=req.scope,
                                         created_by=created_by, engine_path=req.layer or "")
    checks = await _validate_checks(req.agent, req.checks, u)
    task_id = f"dyn-{uuid.uuid4().hex[:8]}"
    user_tz = _resolve_user_tz(req.user_tz, u, acting_sub)
    task = scheduler.TaskDefinition(
        id=task_id,
        name=req.name,
        agent=req.agent, role_cap=work_cap(u, req.agent),
        prompt=req.prompt,
        schedule=req.schedule or "",
        interval_seconds=req.interval_seconds,
        llm_mode=req.llm_mode,
        timeout_seconds=req.timeout_seconds,
        created_by=created_by,
        scope=req.scope,
        notification_mode=req.notification_mode,
        notify_severity=req.notify_severity,
        user_tz=user_tz,
        override_model=model or None,
        override_execution_path=req.layer or None,
        target_machine=machine,
        permission_mode=await asyncio.to_thread(_stored_task_mode, req.agent, req.layer,
                                                req.permission_mode),
        checks=checks,
        notify_audience=await task_audience(u, req.notify_audience),
    )
    async with task_quota.creating():
        await task_quota.enforce_task_caps(u, req.agent, created_by, req.scope)
        await scheduler.add_dynamic_task(task)
    timing_desc = (
        f"schedule={req.schedule!r}" if req.schedule
        else f"interval={req.interval_seconds}s"
    )
    logger.info(
        "Created scheduled task: %s scope=%s %s "
        "by %s tz=%s notify=%s",
        task_id, req.scope, timing_desc, created_by, user_tz or '-', req.notification_mode
    )
    return {"task_id": task_id, "status": "created"}


@router.post("/v1/tasks/one-time")
async def create_one_time_task(
    req: CreateOneTimeTaskRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    u = require_auth(user)
    await asyncio.to_thread(_enforce_task_scope, u, req.scope, req.agent)
    if u.is_api_key:
        await asyncio.to_thread(_check_agent_access_s2s, req.agent, _caller_agent(u, x_agent_name))
        if u.acting_sub is not None:
            require_agent_access(u, req.agent)  # see create_scheduled_task
    else:
        # No platform-level require_write(u): _enforce_task_scope already gates
        # by scope (agent-scope needs per-agent editor+; user-scope any user)
        # and require_agent_access gates agent visibility — so a platform
        # "member" who is a per-agent manager/editor can still schedule tasks.
        require_agent_access(u, req.agent)
    await _check_callback_anchor(
        u, req.on_complete_agent, req.on_complete_session_id, None,
    )
    from api.tasks.delegation import session_continue_refusal
    if said := await run_db(session_continue_refusal, u, req.agent, req.continue_session or ""):
        raise HTTPException(403, said)

    # Cross-agent delegation validation
    if req.source_agent and req.source_agent != req.agent:
        allowed = await asyncio.to_thread(agent_store.get_delegation_targets, req.source_agent)
        if req.agent not in allowed:
            raise HTTPException(
                403,
                f"Agent '{req.source_agent}' is not allowed to delegate to '{req.agent}'. "
                f"Configure delegation targets in agent settings.",
            )
    created_by, acting_sub = _resolve_creator_identity(u, req.scope, _caller_agent(u, x_agent_name))
    model = await _validate_task_overrides(req.agent, req.layer, req.model, created_by)

    machine = await resolve_task_machine(u, req.agent, req.machine, scope=req.scope,
                                         created_by=created_by, engine_path=req.layer or "")
    checks = await _validate_checks(req.agent, req.checks, u)
    task_id = f"dyn-{uuid.uuid4().hex[:8]}"
    user_tz = _resolve_user_tz(req.user_tz, u, acting_sub)

    # Resolve task_type: explicit value (e.g. 'trigger' for trigger-only
    # tasks) takes precedence; this route creates the kinds that need no
    # clock (task_kinds.unscheduled: one_time, trigger).
    task_type = req.task_type or task_kinds.ONE_TIME
    kind = task_kinds.of_word(task_type)
    if kind is None or not kind.unscheduled:
        raise HTTPException(400, f"There is no task kind {task_type!r}.")
    # Trigger-only tasks must NOT have run_at / delay_seconds — they only
    # fire when a webhook trigger fires them.
    if task_type == task_kinds.TRIGGER and (req.run_at or req.delay_seconds is not None):
        raise HTTPException(
            400,
            "A trigger task has no start time. "
            "It runs only when its trigger fires.",
        )

    task = scheduler.TaskDefinition(
        id=task_id,
        name=req.name,
        agent=req.agent, role_cap=work_cap(u, req.agent),
        prompt=req.prompt,
        run_at=req.run_at,
        delay_seconds=req.delay_seconds,
        llm_mode=req.llm_mode,
        timeout_seconds=req.timeout_seconds,
        created_by=created_by,
        on_complete_agent=req.on_complete_agent,
        on_complete_prompt=req.on_complete_prompt,
        on_complete_session_id=req.on_complete_session_id,
        continue_session=req.continue_session,
        use_persistent=req.use_persistent,
        scope=req.scope,
        notification_mode=req.notification_mode,
        notify_severity=req.notify_severity,
        user_tz=user_tz,
        task_type=task_type,
        override_model=model or None,
        override_execution_path=req.layer or None,
        target_machine=machine,
        permission_mode=await asyncio.to_thread(_stored_task_mode, req.agent, req.layer,
                                                req.permission_mode),
        checks=checks,
        notify_audience=await task_audience(u, req.notify_audience),
    )
    async with task_quota.creating():
        if task_type in task_quota.COUNTED_KINDS:
            await task_quota.enforce_task_caps(u, req.agent, created_by, req.scope)
        await scheduler.add_dynamic_task(task)
    logger.info(
        "Created task: %s type=%s scope=%s "
        "by %s tz=%s notify=%s",
        task_id, task_type, req.scope, created_by, user_tz or '-', req.notification_mode
    )
    return {"task_id": task_id, "status": "created"}


@router.get("/v1/tasks")
async def list_tasks(
    agent: str | None = Query(None),
    audit: bool = Query(False),
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)
    all_tasks = await run_db(scheduler.get_all_task_definitions)
    # Exclude delegate tasks (background tasks with callback, not real schedules)
    all_tasks = [t for t in all_tasks if not t.use_persistent]
    if agent:
        all_tasks = [t for t in all_tasks if t.agent == agent]
    # Filter by accessible agents for everyone except the master key.
    # Session JWTs are api-key-shaped but carry a real (or no-user)
    # identity — they must NOT see agents outside their reach (H2: keying
    # this on is_api_key let any agent session list every agent's tasks).
    # Delegation edges extend a NO-USER session's reach to the targets'
    # AGENT-SCOPE definitions only (user-scope also dies below — no acting
    # sub); user-backed sessions never consult the roster.
    if not u.is_service:
        edge_reach = await asyncio.to_thread(nouser_read_targets, u)
        all_tasks = [
            t for t in all_tasks
            if u.can_access_agent(t.agent)
            or (t.scope == _vis.SCOPE_AGENT and t.agent in edge_reach)
        ]

    # Scope-aware filtering. Agent-scoped items are shared; a user's user-scoped
    # items are private to them. The admin AUDIT surface (``audit=true``, admin
    # only — the admin Scheduled Tasks page) sees every user's items so it can
    # audit; every other caller — INCLUDING an admin on an agent's settings tab —
    # gets the user-view (own user-scoped + agent-scoped). ``agent`` stays a plain
    # filter in both modes. Keyed on is_service like _scope_filter_sub (H1:
    # keying on is_api_key exempted agent-session callers, so an agent could
    # list OTHER users' user-scoped task definitions — prompts included — on
    # the same agent; the runs endpoint already filtered correctly).
    audit_view = audit and u.is_admin
    if not u.is_service and not audit_view:
        filtered = []
        for t in all_tasks:
            if t.scope == _vis.SCOPE_AGENT:
                if u.sees_agent_automations(t.agent):
                    filtered.append(t)
            elif (t.scope == _vis.SCOPE_USER and u.acting_sub is not None
                    and t.created_by == u.acting_sub):
                filtered.append(t)
        all_tasks = filtered

    # The next fires, one map (the in-memory jobs; standalone computes once).
    next_fires = await run_db(scheduler.next_run_times)
    resolve = _make_model_resolver()
    # The run counts, one grouped query (see _run_count_for).
    counts = await run_db(task_store.count_runs_by_task, [t.id for t in all_tasks])
    from services.agents import offboarding_transfer
    moved_from = await run_db(offboarding_transfer.transferred_from_names,
                              [t.transferred_from for t in all_tasks])

    def _views() -> list[dict]:
        # The platform zone and each row's model resolution read the store:
        # the views are built in one job.
        platform_tz = config.get_platform_timezone()
        reach = session_reach(u)
        out = []
        for t in all_tasks:
            job = {"next_run_time": next_fires[t.id]} if t.id in next_fires else None
            d = _task_view(t, u, resolve, job, platform_tz, moved_from=moved_from, reach=reach)
            d["run_count"] = _run_count_for(t, counts.get(t.id, 0))
            out.append(d)
        return out

    return {"tasks": await run_db(_views)}


@router.delete("/v1/tasks/{task_id}")
async def delete_task(
    task_id: str,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    u = require_auth(user)
    return await _delete_task_impl(task_id, u, x_agent_name)


@router.post("/v1/tasks/{task_id}/delete")
async def delete_task_post(
    task_id: str,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """POST-based delete — avoids IPS rules that block HTTP DELETE."""
    u = require_auth(user)
    return await _delete_task_impl(task_id, u, x_agent_name)


@router.post("/v1/tasks/{task_id}/pause")
async def pause_task(
    task_id: str,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Pause a dynamic task: flip enabled=FALSE and unregister APScheduler job."""
    u = require_auth(user)
    await task_to_act_on(task_id, u, x_agent_name, automations.STOP)
    await scheduler.pause_dynamic_task(task_id)
    return {"status": "paused", "task_id": task_id}


@router.post("/v1/tasks/{task_id}/resume")
async def resume_task(
    task_id: str,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Resume a paused dynamic task: flip enabled=TRUE and re-register job,
    its stored role lowered first, as an edit lowers it. A one-time task whose
    ``run_at`` has passed stays enabled with no job: the Run button fires it."""
    u = require_auth(user)
    dyn = await task_to_act_on(task_id, u, x_agent_name, automations.RESUME)
    async with task_quota.creating():
        # A resumed row counts again: the same cap a create meets.
        await task_quota.enforce_newly_counted(u, dyn, {**dyn, "enabled": True})
        await run_db(task_store.lower_task_role_cap, task_id, work_cap(u, dyn["agent"]))
        await scheduler.resume_dynamic_task(task_id)
    return {"status": "resumed", "task_id": task_id}


@router.patch("/v1/tasks/{task_id}")
async def edit_task(
    task_id: str,
    req: EditTaskRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Partial update of a dynamic task. See ``EditTaskRequest`` for editable fields."""
    u = require_auth(user)
    return await _edit_task_impl(task_id, req, u, x_agent_name)


@router.post("/v1/tasks/{task_id}/edit")
async def edit_task_post(
    task_id: str,
    req: EditTaskRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """POST alias for PATCH (avoids IPS rules that block PATCH)."""
    u = require_auth(user)
    return await _edit_task_impl(task_id, req, u, x_agent_name)


@router.patch("/v1/tasks/{task_id}/on-complete")
async def update_task_on_complete(
    task_id: str,
    req: UpdateOnCompleteRequest,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    """Register or clear a callback on an already-running task.

    Used by create_task_and_wait when the inline SSE wait times out —
    it registers the fallback callback so the agent is still notified.
    """
    u = require_auth(user)
    # Registering an on-complete callback changes the task: an edit's gate.
    dyn = await task_to_act_on(task_id, u, x_agent_name, automations.USE)
    await _check_callback_anchor(
        u, req.on_complete_agent, req.on_complete_session_id, req.on_complete_chat_id,
    )
    # Auto-populate chat_id from session_id if not provided.
    # This is the persistent anchor — works even if the browser closes,
    # the WS disconnects, or the proxy restarts.
    chat_id = req.on_complete_chat_id
    if not chat_id and req.on_complete_session_id:
        chat = await asyncio.to_thread(
            task_store.get_chat_by_session, req.on_complete_session_id,
        )
        if chat:
            chat_id = chat["id"]

    await asyncio.to_thread(
        task_store.update_dynamic_task_on_complete,
        task_id,
        req.on_complete_agent,
        req.on_complete_prompt,
        req.on_complete_session_id,
        chat_id,
    )
    await run_db(task_store.lower_task_role_cap, task_id, work_cap(u, dyn["agent"]))
    return {"status": "updated", "task_id": task_id, "chat_id": chat_id}


@router.post("/v1/tasks/{task_id}/run")
async def run_task_now(
    task_id: str,
    user: UserContext | None = Depends(get_current_user),
    x_agent_name: str | None = Header(None, alias="x-agent-name"),
):
    u = require_auth(user)

    dyn = await task_to_act_on(task_id, u, x_agent_name, automations.USE)
    task_def = scheduler._row_to_task(dyn)
    # A person's own Run now: its start reads their own usage limit too. An
    # agent's call names nobody (a lane its turn opens reads that turn).
    task_def.typist = None if u.is_session else u.acting_sub

    # The run's source names the agent that ran it: a session's own, or the
    # master key's checked header. A person's request names none.
    source = _caller_agent(u, x_agent_name) if u.is_session or u.is_service else None
    with shared.started_at_most(work_cap(u, task_def.agent)):   # this run alone, the row as it is
        run_id = await scheduler.trigger_task_now(
            task_def, trigger_type=task_kinds.TRIGGER_MANUAL, trigger_source=source)

    # Delegated tasks register an on-complete callback to an originating chat.
    # Emit a delegate_spawn to that chat's live pump now that the task has
    # actually started — keyed by the stable task_id, so a rejected delegation
    # never strands a badge. Routed through the pump so it persists in the turn +
    # live-state (push_pump_event is live-only). Falls back to a direct event row
    # if there's no live pump (rare — the delegating agent's turn is normally
    # still streaming when its delegate_task MCP call hits this endpoint).
    on_complete_chat_id = dyn.get("on_complete_chat_id")
    if on_complete_chat_id:
        from core.events.common_events import DELEGATE_SPAWN, CommonEvent
        from core.session.session_state import inject_pump_event
        spawn_data = {
            # "type" rides along so the event-row fallback below persists the
            # same shape the pump stores (the dashboard's history reload keys
            # blocks on event_data["type"], not the event_type column).
            "type": wire.DELEGATE_SPAWN,
            "task_id": task_id,
            "task_name": task_def.name,
            "agent": task_def.agent,
            "prompt_preview": (task_def.prompt or "")[:100],
            # Full prompt — the dashboard's delegate pill expands to it (the
            # preview stays for the collapsed line + older rows).
            "prompt": task_def.prompt or "",
        }
        if not inject_pump_event(
            on_complete_chat_id, CommonEvent(type=DELEGATE_SPAWN, data=spawn_data),
        ):
            await asyncio.to_thread(
                task_store.add_chat_message, on_complete_chat_id, "event", "",
                event_type=wire.DELEGATE_SPAWN, event_data=json.dumps(spawn_data),
            )

    return {"run_id": run_id, "task_id": task_id}


@router.get("/v1/tasks/runs")
async def list_runs(
    agent: str | None = Query(None),
    status: str | None = Query(None),
    task_id: str | None = Query(None),
    session_id: str | None = Query(None),
    created_by: str | None = Query(None),
    audit: bool = Query(False),
    include_delegates: bool = Query(False),
    limit: int = Query(50, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)
    # Only admin / master key can use the created_by filter (admin user dropdown)
    if created_by and not u.is_service and not u.is_admin:
        created_by = None
    scope_sub = _scope_filter_sub(u, agent, audit)
    # The DEFAULT listing excludes delegate runs (surface=chat delegations
    # live in the chat history; API consumers usually want schedules). A
    # direct task_id query is explicit (delegate continue flows resolve
    # output by task id); schedules-mcp passes include_delegates —
    # task-surface background jobs are documented as "visible in the agent's
    # History", and the Active-now widget's task rows click through there
    # expecting to find them.
    exclude = None if (include_delegates or task_id) else "delegate"
    # Accessible-agents filter IN SQL, not a Python post-filter (H2 — session
    # JWTs are api-key-shaped but must stay inside their identity's reach): a
    # post-filter after SQL LIMIT/COUNT returned short pages and an inflated
    # ``total`` on cross-agent listings. Admin passes can_access_agent
    # everywhere, so only non-admin callers are constrained.
    agents_filter: list[str] | None = None
    edge_filter: list[str] | None = None
    if not u.is_service and not u.is_admin:
        reach = set(u.agents)
        if u.agent:
            reach.add(u.agent)
        agents_filter = sorted(reach)
        # Delegation edges add the targets' AGENT-SCOPE runs for a no-user
        # caller — a separate SQL disjunct, NOT a widened agents_filter (the
        # own-agent branch deliberately includes user-scope runs, edge
        # targets must not).
        edge_filter = sorted(
            await asyncio.to_thread(nouser_read_targets, u) - reach
        ) or None
    # Below the editor tier an agent's own runs drop out of the listing,
    # in the same SQL that pages and counts.
    shared: list[str] | None = None
    if scope_sub is not None and agents_filter is not None and u.acting_sub is not None:
        shared = [a for a in agents_filter if u.sees_agent_automations(a)]
    runs = await asyncio.to_thread(
        task_store.list_runs, limit, offset, agent, status, task_id, session_id,
        scope_user_sub=scope_sub, created_by=created_by,
        exclude_task_type=exclude, agents_filter=agents_filter,
        edge_agents_filter=edge_filter, shared_agents=shared,
    )
    total = await asyncio.to_thread(
        task_store.get_run_count, agent, status, scope_user_sub=scope_sub,
        created_by=created_by, exclude_task_type=exclude,
        agents_filter=agents_filter, edge_agents_filter=edge_filter,
        shared_agents=shared, task_id=task_id, session_id=session_id,
    )
    return {"runs": await run_db(_label_run_targets, runs), "total": total,
            "limit": limit, "offset": offset}


@router.get("/v1/tasks/runs/{run_id}")
async def get_run(run_id: str, user: UserContext | None = Depends(get_current_user)):
    u = require_auth(user)
    run = await asyncio.to_thread(task_store.get_run, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found")
    _check_run_access(run, u)
    run = await _enrich_run_with_delegator(run)
    run = await _enrich_run_with_session_cost(run)
    return run


@router.get("/v1/tasks/runs/by-chat/{chat_id}")
async def get_run_by_chat(chat_id: str, user: UserContext | None = Depends(get_current_user)):
    """Look up a task run by its chat_id (for AgentChat to detect task chats)."""
    u = require_auth(user)
    runs = await asyncio.to_thread(task_store.list_runs, limit=1, chat_id=chat_id)
    found = runs[0] if runs else None
    if found is None and session_kind.is_task_chat_id(chat_id):
        # A run's chat row and the run's stamp of it are two writes: a chat
        # whose run never got the stamp is found by the run its id names.
        found = await asyncio.to_thread(task_store.get_run, session_kind.run_id_of_chat(chat_id))
        if found and (found.get("chat_id") or chat_id) != chat_id:
            found = None  # a run of another chat: this id names no chat of it
    if not found:
        raise HTTPException(status_code=404, detail="No run found for this chat")
    _check_run_access(found, u)
    run = await _enrich_run_with_delegator(found)
    run = await _enrich_run_with_session_cost(run)
    return run


@router.post("/v1/tasks/runs/{run_id}/cancel")
async def cancel_run(run_id: str, user: UserContext | None = Depends(get_current_user)):
    u = require_auth(user)
    # The read gate, then the one rule: never a platform role, so a per-agent
    # editor or manager who is a platform "member" cancels what they may.
    def _judge() -> None:
        run = task_store.get_run(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found")
        _check_run_access(run, u)
        row = automations.row_of(automations.RUN, run)
        if said := automations.refusal(u, automations.RUN, row, automations.STOP):
            raise HTTPException(403, said)

    await run_db(_judge)
    cancelled = await scheduler.cancel_run(run_id)
    return {"status": "cancelled" if cancelled else "not_running", "run_id": run_id}


@router.get("/v1/tasks/stats")
async def get_stats(user: UserContext | None = Depends(get_current_user)):
    """Platform-wide run counts: the admin Overview's cards."""
    u = require_auth(user)
    if not (u.is_admin or u.is_service):
        raise HTTPException(403, "Only an admin can read the platform's task counts")
    stats = await run_db(task_store.get_stats)
    stats["scheduled_tasks"] = len(await run_db(scheduler.next_run_times))
    stats["running_tasks"] = len(scheduler.get_running_tasks())
    return stats


@router.get("/v1/tasks/{task_id}")
async def get_task(
    task_id: str,
    audit: bool = Query(False),
    user: UserContext | None = Depends(get_current_user),
):
    """One task's full definition, prompt included, what it runs on and the
    triggers pointing at it. Registered AFTER the static /v1/tasks/runs and
    /v1/tasks/stats routes (Starlette matches in registration order). The
    read gate is the listing's, applied to one row: a row outside the
    caller's reach, another user's user-scope row and a delegate row all
    answer 404, as the listing would simply not show them."""
    u = require_auth(user)
    dyn = await asyncio.to_thread(task_store.get_dynamic_task, task_id)
    task_def = scheduler._row_to_task(dyn) if dyn else None
    if task_def is None or task_def.use_persistent:
        raise HTTPException(404, "Task not found")
    if not u.is_service:
        edge_reach = await asyncio.to_thread(nouser_read_targets, u)
        if not (u.can_access_agent(task_def.agent)
                or (task_def.scope == _vis.SCOPE_AGENT and task_def.agent in edge_reach)):
            raise HTTPException(404, "Task not found")
        if (task_def.scope == _vis.SCOPE_USER and not (audit and u.is_admin)
                and task_def.created_by != u.acting_sub):
            raise HTTPException(404, "Task not found")
        if task_def.scope != _vis.SCOPE_USER and not u.sees_agent_automations(task_def.agent):
            raise HTTPException(404, "Task not found")

    def _build() -> dict:
        from services.agents import offboarding_transfer
        dyn_row = cast("dict", dyn)  # task_def was built from it
        next_fire = scheduler.next_run_time(task_id)
        d = _task_view(task_def, u, _make_model_resolver(),
                       {"next_run_time": next_fire} if next_fire else None,
                       moved_from=offboarding_transfer.transferred_from_names(
                           [dyn_row.get("transferred_from") or ""]),
                       reach=session_reach(u))
        d["transferred_from"] = dyn_row.get("transferred_from") or ""
        d["transferred_at"] = dyn_row.get("transferred_at") or ""
        history = task_store.count_runs_by_task([task_id]).get(task_id, 0)
        if getattr(task_def, "task_type", "") == task_kinds.CONTINUATION:
            d["run_count"] = max(int(dyn_row.get("run_count", 0) or 0), history)
        else:
            d["run_count"] = history
        d["fired"] = bool(dyn_row.get("fired", False))
        d["on_complete_chat_id"] = dyn_row.get("on_complete_chat_id")
        triggers: list[dict] = []
        if task_def.task_type == task_kinds.TRIGGER:
            from api.events.triggers import trigger_webhook_path
            from storage.automation import trigger_store
            # The linkage invariant (a trigger shares its task's scope,
            # agent and creator) makes the task gate above cover its
            # triggers.
            for row in trigger_store.list_triggers(task_id=task_id):
                triggers.append({
                    "id": row["id"],
                    "name": row.get("name") or row.get("slug"),
                    "slug": row.get("slug"),
                    "scope": row.get("scope"),
                    "enabled": bool(row.get("enabled", True)),
                    "subscription_id": row.get("subscription_id"),
                    "webhook_path": trigger_webhook_path(row),
                    "fired_count": row.get("fired_count", 0),
                    "last_fired_at": row.get("last_fired_at"),
                })
        d["triggers"] = triggers
        return d

    return await run_db(_build)


@router.get("/v1/tasks/{task_id}/session")
async def get_task_session(task_id: str, user: UserContext | None = Depends(get_current_user)):
    """Return the session_id from the most recent completed run of a task."""
    u = require_auth(user)
    dyn = await asyncio.to_thread(task_store.get_dynamic_task, task_id)
    task_def = scheduler._row_to_task(dyn) if dyn else None
    if task_def is None and not (u.is_service or u.is_admin):
        # A one-time or delegate row retires with its run: with no row left
        # to check the caller against, the session is not handed out.
        raise HTTPException(404, "Task not found")
    if task_def and not u.is_service:
        require_agent_access(u, task_def.agent)
        if task_def.scope == _vis.SCOPE_USER and task_def.created_by != u.sub:
            raise HTTPException(403, "Not authorized to access this task")
        if task_def.scope != _vis.SCOPE_USER and not u.sees_agent_automations(task_def.agent):
            raise HTTPException(403, "Not authorized to access this task")
    session_id = await asyncio.to_thread(task_store.get_task_session, task_id)
    return {"task_id": task_id, "session_id": session_id}


@router.get("/v1/schedules")
async def list_schedules(user: UserContext | None = Depends(get_current_user)):
    u = require_auth(user)
    jobs = await run_db(scheduler.get_scheduled_jobs)
    if u.is_service:
        return {"schedules": jobs}
    # Filter to schedules the caller may actually see: the job's task must be on
    # an accessible agent, and a user-scoped task is private to its creator.
    # Jobs with no matching task definition (system/maintenance jobs) are hidden
    # from non-service callers — they previously leaked every user's schedule.
    defs_by_id = {t.id: t for t in await run_db(scheduler.get_all_task_definitions)}
    visible = []
    for j in jobs:
        t = defs_by_id.get(j.get("task_id"))
        if t is None or not u.can_access_agent(t.agent):
            continue
        if t.scope == _vis.SCOPE_USER and t.created_by != u.sub:
            continue
        if t.scope != _vis.SCOPE_USER and not u.sees_agent_automations(t.agent):
            continue
        visible.append(j)
    return {"schedules": visible}


async def run_event_stream(run_id: str):
    """The run's live output as server-sent events: everything so far, then
    each frame as it comes, ending on ``done`` (``GET /v1/tasks/runs/{id}/stream``
    and the public route ``GET /v1/api/runs/{id}/stream``)."""
    # Check if already completed — send full output and done event
    run = await asyncio.to_thread(task_store.get_run, run_id)
    if not run:
        yield f"data: {json.dumps({'type': 'error', 'message': 'Run not found'})}\n\n"
        return

    if run_status.is_terminal(run["status"]):
        if run.get("output_text"):
            yield run_stream.sse(run_stream.text_frame(run["output_text"]))
        yield run_stream.sse(run_stream.done_frame(run["status"]))
        return

    # Tell the subscriber what state it is joining — a parked run
    # ("pending", waiting on the memory-admission slot) otherwise streams
    # nothing but keep-alives for minutes with no explanation.
    yield f"data: {json.dumps({'type': 'status', 'status': run['status']})}\n\n"

    # Subscribe to live updates from scheduler. The runner's ``done``
    # (sent after the row is stamped) is the normal end; the row is the
    # backstop — read once after the subscribe (the run may have ended in
    # between, its frame already popped with its buffer) and on every
    # keep-alive tick (a writer with no scheduler task behind it: a
    # dashboard-resumed turn's flip, a recovery after a restart).
    q = await scheduler.subscribe_run(run_id)
    saw_text = False
    try:
        ended = await run_stream.row_end(run_id)
        while True:
            if ended is None:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=run_stream.KEEPALIVE_S)
                except asyncio.TimeoutError:
                    # Keep-alive comment to prevent proxy timeout
                    yield ": keep-alive\n\n"
                    ended = await run_stream.row_end(run_id)
                    continue
            else:
                # The row has ended: hand over what the queue still holds
                # (the subscribe's replay), then the row's own verdict —
                # unless a ``done`` was queued, which is the same verdict.
                try:
                    event = q.get_nowait()
                except asyncio.QueueEmpty:
                    if not saw_text and ended.get("output_text"):
                        yield run_stream.sse(run_stream.text_frame(ended["output_text"]))
                    yield run_stream.sse(run_stream.done_frame(ended["status"]))
                    break
            yield run_stream.sse(event)
            saw_text = saw_text or run_stream.is_text(event)
            if run_stream.is_done(event):
                break
    finally:
        scheduler.unsubscribe_run(run_id, q)


@router.get("/v1/tasks/runs/{run_id}/stream")
async def stream_run_output(
    run_id: str,
    request: Request,
):
    """SSE endpoint for live run output. Used by the schedules-mcp ``run_task(wait=true)``
    tool so spawned tasks can stream output back to the calling agent.

    Auth: the session token in the Authorization header, or the dashboard
    session cookie. A key in the query string is not read (it would land
    in access logs)."""
    user = require_auth(await get_current_user(request))

    # Permission check before starting stream
    pre_run = await asyncio.to_thread(task_store.get_run, run_id)
    if pre_run:
        _check_run_access(pre_run, user)

    return StreamingResponse(
        run_event_stream(run_id),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

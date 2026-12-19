"""Changing a task, shared by the PATCH/DELETE routes and their POST twins: the edit, the
delete, and the task a pause or a resume acts on."""

import asyncio
import json
import logging

import psycopg
from fastapi import HTTPException

from api.tasks import task_quota
from api.tasks.task_access import _manages_agent, require_task_act
from api.tasks.task_machine import (
    _CHAT_TASK_MACHINE,
    is_default_machine,
    resolve_task_machine,
)
from api.tasks.task_requests import (
    _EDIT_REQUIRED,
    EditTaskRequest,
    _stored_task_mode,
    _validate_checks,
    _validate_task_overrides,
    checked_audience,
)
from auth import automations
from auth.providers import UserContext, work_cap
from core.session import visibility as _vis
from services.scheduler import scheduler, task_kinds
from storage import database as task_store
from storage.automation import trigger_store
from storage.pg import run_db

logger = logging.getLogger("otodock.task-api")


_OMITTED = object()   # an edit field the request did not name


async def _delete_task_impl(task_id: str, user: UserContext, x_agent_name: str | None):
    """Shared delete logic for DELETE and POST endpoints."""
    await task_to_act_on(task_id, user, x_agent_name, automations.STOP)
    deleted = await scheduler.remove_dynamic_task(task_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Task not found")
    return {"status": "deleted", "task_id": task_id}


async def task_to_act_on(
    task_id: str, user: UserContext, x_agent_name: str | None, act: str,
) -> dict:
    """The stored row of a task ``user`` may do ``act`` to: 404 for a
    missing one, 403 by ``require_task_act``."""
    def _job() -> dict:
        dyn = task_store.get_dynamic_task(task_id)
        if not dyn:
            raise HTTPException(status_code=404, detail="Task not found")
        require_task_act(dyn, user, x_agent_name, act)
        return dyn
    return await run_db(_job)


async def _edit_task_impl(
    task_id: str, req: EditTaskRequest, user: UserContext,
    x_agent_name: str | None,
):
    """Shared implementation for PATCH and POST /edit endpoints."""
    dyn = await task_to_act_on(task_id, user, x_agent_name, automations.USE)

    # exclude_unset: only fields the caller explicitly supplied flow through.
    # That's how we tell "leave field alone" apart from "explicitly set to None".
    fields = req.model_dump(exclude_unset=True)
    # A NULL in a column the task definition requires is a row no listing,
    # fire or scheduler start can load — refused, never written.
    nulled = [k for k in _EDIT_REQUIRED if k in fields and fields[k] is None]
    if nulled:
        raise HTTPException(status_code=400, detail=f"{', '.join(nulled)} cannot be null")
    if user.is_no_user_session:
        # A session with no person manages its agent's tasks, and an editor
        # can start one: it changes the prompt, mode or checks of a task
        # that fires with a manager's knowledge write only when it holds
        # that write itself, and a wake's only when it drives the chat the
        # wake targets.
        from core.config.task_config_builder import (
            changes_what_runs,
            prompt_edit_refusal,
        )
        if changes_what_runs(dyn, fields):
            refusal = await run_db(prompt_edit_refusal, dyn, user.session_id)
            if refusal:
                raise HTTPException(status_code=403, detail=refusal)
    # schedule / run_at / interval_seconds can be explicitly None (mode switch
    # signal) — the service layer handles cross-field NULL-ing. But at least
    # one editable field must be present.
    if not fields:
        raise HTTPException(
            status_code=400,
            detail="At least one editable field must be provided",
        )
    # Reject contradictory: caller can't set more than one timing primitive
    # to a non-null value in the same request.
    non_null_timing = sum(
        1 for k in ("schedule", "run_at", "interval_seconds") if fields.get(k)
    )
    if non_null_timing > 1:
        raise HTTPException(
            status_code=400,
            detail="Set only one of these: a schedule, a time to run, or an interval.",
        )

    # Per-task execution overrides: request names (model/layer, matching
    # delegate()) → column names. Empty/None clears the pin back to the
    # agent's default; "" rather than NULL keeps every row's inherit-state
    # spelled the same way. Validate against the EFFECTIVE layer — a
    # model-only edit on a task that already pins a layer must be checked
    # against that layer, not the agent's primary one.
    if "model" in fields or "layer" in fields:
        new_layer = (fields.get("layer") if "layer" in fields
                     else dyn.get("override_execution_path")) or None
        new_model = (fields.get("model") if "model" in fields
                     else dyn.get("override_model")) or None
        stored_model = await _validate_task_overrides(dyn["agent"], new_layer, new_model)
        if "model" in fields:
            fields.pop("model")
            fields["override_model"] = stored_model
        if "layer" in fields:
            fields["override_execution_path"] = fields.pop("layer") or ""
    wanted = fields.pop("machine", _OMITTED)
    if wanted is not _OMITTED:
        # Validated for the task's own run person (its creator for a
        # user-scope task, whoever edits it), on the layer it will run.
        if dyn.get("target_chat_id") and not is_default_machine(wanted):
            raise HTTPException(status_code=400, detail=_CHAT_TASK_MACHINE)
        fields["target_machine"] = await resolve_task_machine(
            user, dyn["agent"], wanted, scope=dyn.get("scope") or _vis.SCOPE_USER,
            created_by=dyn.get("created_by"),
            engine_path=fields.get("override_execution_path", dyn.get("override_execution_path")) or "")
    if "permission_mode" in fields or "override_execution_path" in fields:
        # A new mode, or a new engine for the stored one: Auto stays only on
        # an engine with its own review (400 otherwise).
        layer = fields.get("override_execution_path", dyn.get("override_execution_path")) or None
        mode = (fields["permission_mode"] if "permission_mode" in fields
                else dyn.get("permission_mode") or None)
        stored = await asyncio.to_thread(_stored_task_mode, dyn["agent"], layer, mode)
        if "permission_mode" in fields:
            fields["permission_mode"] = stored
    if "checks" in fields:
        refs = await _validate_checks(dyn["agent"], fields.pop("checks") or [], user)
        fields["checks"] = json.dumps(refs) if refs else ""
    if "notify_audience" in fields:
        fields["notify_audience"] = await checked_audience(user, fields["notify_audience"])
    adopter = ""
    if "prompt" in fields and (dyn.get("transferred_from") or ""):
        # A manager of the agent (or an admin) who rewrites a transferred
        # task's prompt adopts it: the row becomes theirs, so their own
        # provenance decides the knowledge-write grant and their own loss of
        # standing moves it on. An editor's edit keeps the record.
        if await run_db(_manages_agent, user, dyn["agent"]):
            adopter = user.acting_sub or ""
            fields["transferred_from"] = ""
            fields["created_by"] = adopter

    timed = any(fields.get(k) for k in ("schedule", "run_at", "interval_seconds"))
    if timed and (dyn.get("task_type") or "") not in task_quota.COUNTED_KINDS + (task_kinds.TRIGGER,):
        # A timing field re-derives the kind: a self-continuation, a delegate
        # worker or a judge run would silently become a scheduled task.
        raise HTTPException(
            status_code=400,
            detail="The timing of this task cannot change. Schedule a new task instead.",
        )
    kind = task_kinds.of_word(dyn.get("task_type"))
    if timed and dyn.get("community_template") and kind is not None and not kind.clocked:
        # A seeded row counts for nobody because its clock is the
        # installer's decision. A clock given by an edit is the editor's:
        # the row stops being the template's (its item slug stays, so the
        # template updater still finds it) and counts from now on.
        fields["community_template"] = None
    # A timing edit can make a row count toward the caps (a trigger task
    # given an interval): judged as a create would be, under the same lock.
    after = {**dyn, **fields}
    if fields.get("schedule") or fields.get("interval_seconds"):
        after["task_type"] = task_kinds.SCHEDULED
    elif fields.get("run_at"):
        after["task_type"] = task_kinds.ONE_TIME
    async with task_quota.creating():
        await task_quota.enforce_newly_counted(user, dyn, after)
        # Lowered before the change lands: a fire between the two never runs it above.
        await run_db(task_store.lower_task_role_cap, task_id, work_cap(user, dyn["agent"]))
        ok, err = await scheduler.update_dynamic_task(task_id, fields)
    if err:
        raise HTTPException(status_code=400, detail=err)
    if not ok:
        raise HTTPException(status_code=404, detail="Task not found")
    if adopter and (dyn.get("task_type") or "") == task_kinds.TRIGGER:
        # A trigger and the task it fires keep one creator.
        await run_db(trigger_store.adopt_linked, task_id, dyn.get("created_by") or "", adopter)
    if (fields.get("name") or "").strip():
        # Task-history rows AND the Active-now widget label a task row by the
        # task's NAME until its run chat has its own title (generated or
        # renamed, ``title_generated``) — re-label the live (running|pending)
        # runs still labeled by the name everywhere now via title_updated;
        # idle rows refresh on the next list poll. Best-effort, sanitized like
        # a chat rename (the frame reaches OTHER users' sidebars).
        try:
            from api.agents.chats import _sanitize_title
            new_name = _sanitize_title(str(fields["name"]))
            chat_ids = await asyncio.to_thread(
                task_store.list_live_run_chats, task_id) if new_name else []
            if chat_ids:
                from services.notifications import notification_manager
                for cid in chat_ids:
                    row = await asyncio.to_thread(task_store.get_chat, cid)
                    if row and not row.get("title_generated"):
                        notification_manager.broadcast_chat_title(
                            row.get("user_sub") or "", cid, new_name,
                            agent=row.get("agent") or "",
                        )
        except (ImportError, psycopg.Error):
            logger.debug("task-rename title broadcast failed for %s",
                         task_id, exc_info=True)
    return {"status": "updated", "task_id": task_id}

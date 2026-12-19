"""Scheduled self-continuations — ``POST /v1/continuations``.

A continuation wakes the CALLING session's chat at a future time: the prompt
is delivered into that very conversation as a new turn (dead sessions resume).
Authority is the session token itself — a continuation can only target the
chat the token drives, so no scope/role matrix applies. Backs the
schedules-mcp ``schedule_continuation`` tool.

One-shot: exactly one of ``at`` / ``in_seconds``. Recurring: ``repeat_cron``
or ``repeat_interval_seconds``, ALWAYS bounded — ``max_runs`` (default 5)
and/or an ``until`` time no further off than ``INTERVAL_MAX_SECONDS`` (a
year); a chat must never wake itself forever. Rows are
ordinary dynamic tasks (task_type='continuation'): they show in list_tasks,
cancel via delete_task, pause via pause_task, and auto-cancel when the chat
is deleted.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from api.tasks import task_quota
from auth.providers import (
    UserContext,
    get_current_user,
    require_auth,
    require_user,
    work_cap,
)
from core.session.session_state import get_user_tz
from core.session.visibility import is_synthetic_owner
from services.scheduler import scheduler, task_kinds
from storage import database as task_store

#: The task list's source word for a chat's own continuation (``listed_model``).
CHATS_OWN_MODEL = "the chat's"

logger = logging.getLogger("otodock.continuations")
# No route here takes an anonymous caller (auth.providers.require_user).
router = APIRouter(dependencies=[Depends(require_user)])

_IN_SECONDS_MIN = 30
_MAX_RUNS_CAP = 100
_DEFAULT_MAX_RUNS = 5


class ContinuationRequest(BaseModel):
    prompt: str
    name: str = ""
    at: str | None = None
    in_seconds: int | None = None
    repeat_cron: str | None = None
    repeat_interval_seconds: int | None = None
    max_runs: int | None = None
    until: str | None = None


@router.post("/v1/continuations")
async def create_continuation(
    req: ContinuationRequest,
    user: UserContext | None = Depends(get_current_user),
):
    u = require_auth(user)
    if not (req.prompt or "").strip():
        raise HTTPException(400, "prompt is required.")

    timing = [k for k in ("at", "in_seconds", "repeat_cron", "repeat_interval_seconds")
              if getattr(req, k) is not None]
    if len(timing) != 1:
        raise HTTPException(
            400,
            "Provide exactly ONE timing field: at | in_seconds (one-shot) or "
            "repeat_cron | repeat_interval_seconds (recurring).",
        )
    recurring = timing[0] in ("repeat_cron", "repeat_interval_seconds")

    if req.at is not None:
        try:
            datetime.fromisoformat(req.at)
        except ValueError as exc:
            raise HTTPException(400, f"Invalid ISO datetime for at: {req.at!r}") from exc
    if req.in_seconds is not None and not (
            _IN_SECONDS_MIN <= req.in_seconds <= scheduler.INTERVAL_MAX_SECONDS):
        raise HTTPException(
            400, f"in_seconds must be between {_IN_SECONDS_MIN} and "
                 f"{scheduler.INTERVAL_MAX_SECONDS}.")
    if req.repeat_interval_seconds is not None:
        err = scheduler._validate_interval_seconds(req.repeat_interval_seconds)
        if err:
            raise HTTPException(400, err)
    if req.until is not None:
        try:
            datetime.fromisoformat(req.until)
        except ValueError as exc:
            raise HTTPException(400, f"Invalid ISO datetime for until: {req.until!r}") from exc

    max_runs = req.max_runs
    if max_runs is not None and not (1 <= max_runs <= _MAX_RUNS_CAP):
        raise HTTPException(400, f"max_runs must be between 1 and {_MAX_RUNS_CAP}.")
    if recurring and max_runs is None and req.until is None:
        max_runs = _DEFAULT_MAX_RUNS
    if not recurring:
        # One-shot rows fire once by construction; bounds don't apply.
        max_runs = None

    # The session token IS the authority: a continuation targets the chat the
    # calling session drives, nothing else.
    if not u.session_id:
        raise HTTPException(400, "Continuations require a session caller.")
    chat = await asyncio.to_thread(task_store.get_chat_by_session, u.session_id)
    if not chat:
        raise HTTPException(
            404, "This session has no chat yet — nothing to continue.")

    owner = chat.get("user_sub") or ""
    synthetic = is_synthetic_owner(owner)
    scope = "agent" if synthetic else "user"
    created_by = (u.acting_sub or u.agent or chat["agent"]) if synthetic else owner
    user_tz = get_user_tz(created_by) if scope == "user" else None

    from api.tasks.tasks import task_audience
    task_id = f"dyn-{uuid.uuid4().hex[:8]}"
    task = scheduler.TaskDefinition(
        id=task_id,
        name=req.name or f"Continuation: {req.prompt[:40]}",
        agent=chat["agent"],
        role_cap=work_cap(u, chat["agent"]),
        prompt=req.prompt,
        task_type=task_kinds.CONTINUATION,
        target_chat_id=chat["id"],
        run_at=req.at,
        delay_seconds=req.in_seconds,
        schedule=req.repeat_cron or "",
        interval_seconds=req.repeat_interval_seconds,
        max_runs=max_runs,
        until_at=req.until,
        created_by=created_by,
        scope=scope,
        notification_mode="none",
        user_tz=user_tz,
        # A run's wake keeps telling who the run tells.
        notify_audience=await task_audience(u, None),
    )
    if recurring and req.until is not None:
        # The end of a recurring wake is read in the row's zone at every
        # fire; it must fall within the longest interval a task may have.
        until = datetime.fromisoformat(req.until)
        if until.tzinfo is None:
            # The platform zone may be read from the database.
            until = until.replace(tzinfo=await asyncio.to_thread(scheduler._resolve_task_tz, task))
        ceiling = datetime.now(timezone.utc) + timedelta(seconds=scheduler.INTERVAL_MAX_SECONDS)
        if until > ceiling:
            raise HTTPException(
                400, f"until must be at most {scheduler.INTERVAL_MAX_SECONDS} seconds (a year) "
                     f"from now; a recurring continuation always ends.")
    async with task_quota.creating():
        await task_quota.enforce_continuation_caps(chat["id"], chat["agent"])
        await scheduler.add_dynamic_task(task)

    fires = {
        "at": f"at {req.at}",
        "in_seconds": f"in {req.in_seconds}s",
        "repeat_cron": f"cron '{req.repeat_cron}'",
        "repeat_interval_seconds": f"every {req.repeat_interval_seconds}s",
    }[timing[0]]
    logger.info(
        "Continuation created: %s chat=%s %s "
        "max_runs=%s until=%s by=%s",
        task_id, chat['id'][:8], fires, max_runs or '-', req.until or '-', created_by
    )
    return {
        "task_id": task_id,
        "chat_id": chat["id"],
        "fires": fires,
        "max_runs": max_runs,
        "until": req.until,
    }


def listed_model(t, chats: dict[str, dict], agent_path: str) -> dict:
    """What the task list says a chat's own continuation runs on: the chat's
    model, whatever a pin or a default says, since its wake runs the chat's own
    session (``wake_session``); none when the chat has none. ``chats`` is the
    listing's memo of the chats it read."""
    import psycopg

    import config
    cid = getattr(t, "target_chat_id", None) or ""
    if cid not in chats:
        try:
            chats[cid] = (task_store.get_chat(cid) if cid else None) or {}
        except psycopg.Error:
            chats[cid] = {}
    chat = chats[cid]
    model = config.live_model_id(chat.get("model") or "")
    tier, tier_label, _good_at = config.get_model_tier(model) if model else (None, "", "")
    return {"effective_model": model, "effective_execution_path": chat.get("execution_path") or agent_path,
            "effective_model_source": CHATS_OWN_MODEL, "effective_model_tier": tier,
            "tier_label": tier_label, "pin_warnings": []}

"""What a task request carries and the checks on it: the request bodies, the audience a
task is delivered to, the time zone, the stored permission mode, the engine overrides and
the checks a task attaches."""

import asyncio
import zoneinfo
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import AfterValidator, BaseModel

from auth import roles
from auth.providers import UserContext
from core.permission_modes import AUTO_REVIEW_MODE
from core.session.session_state import get_user_tz
from services.scheduler import task_fields
from storage import database as task_store
from storage.automation import notification_severity
from storage.pg import run_db

# --- Request models ---

# A severity outside the vocabulary is stored as info, as an app handler's is.
_Severity = Annotated[str, AfterValidator(notification_severity.normalize)]


class CreateScheduledTaskRequest(BaseModel):
    name: str
    agent: str
    prompt: str
    # Recurring: provide EXACTLY ONE of schedule (cron, for wall-clock times)
    # or interval_seconds (every N seconds, for a fixed cadence).
    schedule: str | None = None
    interval_seconds: int | None = None
    llm_mode: str = "cli"
    timeout_seconds: task_fields.Timeout = 600
    scope: str = "user"
    # REQUIRED — no default. The creating agent picks how the task notifies on
    # completion (auto/manual/none). The task agent's prompt is auto-injected
    # with mode-specific guidance so the two never disagree.
    notification_mode: Literal["auto", "manual", "none"]
    notify_severity: _Severity = "info"
    # IANA timezone snapshot. Usually proxy-resolved from the calling session
    # (browser-detected via client_info). Callers may override explicitly.
    user_tz: str | None = None
    # Per-task execution overrides — pin THIS task's runs to a specific model
    # / execution layer instead of the agent's default (the token lever: a
    # cheap default with one expensive recurring task, or vice versa).
    # Validated against the agent's envelope by the same validator that
    # guards delegate spawns. Omit both to inherit.
    model: str | None = None
    layer: str | None = None
    # The machine THIS task's runs use: a machine's name or id, ``local``,
    # or ``default`` / omitted for the agent's default. Validated for the
    # task's run person (``resolve_task_machine``).
    machine: str | None = None
    # The run's permission mode: Don't Ask (the default, every task before
    # 1.9) or Auto (the engine's own review; refused on an agent whose engine
    # has no reviewer). Omit for Don't Ask.
    permission_mode: Literal["dontAsk", "autoReview"] | None = None
    # Checks: the agent's offered checks and the caller's own,
    # by name, run at the end of each run's turn; the agent's mandatory
    # checks run without being named.
    checks: list[str] | None = None
    # Who is told (an agent-scope task): the lowest per-agent role its
    # notifications reach, admins always. Omit for the editor tier, or, from
    # a task run's session, that run's own audience.
    notify_audience: str | None = None


class CreateOneTimeTaskRequest(BaseModel):
    name: str
    agent: str
    prompt: str
    run_at: str | None = None
    delay_seconds: int | None = None
    llm_mode: str = "cli"
    timeout_seconds: task_fields.Timeout = 600
    # on_complete_* are only used by create_task_and_wait (via PATCH after task starts)
    on_complete_agent: str | None = None
    on_complete_prompt: str | None = None
    on_complete_session_id: str | None = None
    # Continue the session of a task run or a worker the caller may continue
    # (``delegation.session_continue_refusal``). A value that is no UUID starts a new one.
    continue_session: str | None = None
    use_persistent: bool = False
    scope: str = "user"
    # REQUIRED — see CreateScheduledTaskRequest.
    notification_mode: Literal["auto", "manual", "none"]
    notify_severity: _Severity = "info"
    source_agent: str | None = None
    user_tz: str | None = None
    # 'one_time' (default — needs run_at OR delay_seconds), 'trigger'
    # (no schedule, fired only via trigger webhook)
    task_type: str | None = None
    # Per-task execution overrides — see CreateScheduledTaskRequest.
    model: str | None = None
    layer: str | None = None
    machine: str | None = None
    # The run's permission mode: Don't Ask (the default, every task before
    # 1.9) or Auto (the engine's own review; refused on an agent whose engine
    # has no reviewer). Omit for Don't Ask.
    permission_mode: Literal["dontAsk", "autoReview"] | None = None
    checks: list[str] | None = None
    notify_audience: str | None = None


def _audience_word(value: str | None) -> str:
    """Who is told, as stored: one of the per-agent roles, else 400."""
    word = (value or "").strip()
    if word not in roles.AGENT_ROLES:
        raise HTTPException(400, f"Who is told must be one of: {', '.join(roles.AGENT_ROLES)}.")
    return word


async def task_audience(u: UserContext, wanted: str | None) -> str:
    """A new task's or trigger's audience: the one asked for (never wider
    than the run creating it, ``checked_audience``), else the audience of
    the task run whose session creates it (a run's follow-up keeps telling
    the same people), else the editor tier."""
    if wanted:
        return await checked_audience(u, wanted)
    if u.is_session and u.session_id:
        return await run_db(task_store.audience_of_session, u.session_id) or roles.EDITOR
    return roles.EDITOR


async def checked_audience(u: UserContext, wanted: str) -> str:
    """``wanted`` as stored, refused with 400 when a task run's own session
    names a wider audience than its run's: the run's audience comes from its
    token, never from a value the run supplies."""
    word = _audience_word(wanted)
    floor = (await run_db(task_store.audience_of_session, u.session_id)
             if u.is_session and u.session_id else None)
    if floor and roles.rank(word) < roles.rank(floor):
        raise HTTPException(400, f"This task run notifies people at the {floor} role and above. "
                                 f"What it creates or edits cannot notify more people than that.")
    return word


def _validate_user_tz(value: str | None) -> str | None:
    """Reject malformed IANA names. Returns the value (or None) on success."""
    if not value:
        return value
    try:
        zoneinfo.ZoneInfo(value)
    except Exception as e:
        raise HTTPException(
            status_code=400, detail="That time zone is not known. Use a name like Europe/Athens.",
        ) from e
    return value


def _resolve_user_tz(
    explicit: str | None, user: UserContext, on_behalf: str | None,
) -> str | None:
    """Default-resolve user_tz from the calling session when not provided.

    Order: explicit (from request) → on_behalf user's last reported TZ →
    dashboard caller's TZ → None (row stays NULL → falls back to platform).
    """
    if explicit:
        return _validate_user_tz(explicit)
    if on_behalf:
        return get_user_tz(on_behalf)
    if user and not user.is_api_key:
        return get_user_tz(user.sub)
    return None


def _stored_task_mode(agent: str, layer: str | None, mode: str | None) -> str:
    """A task's permission mode as stored: '' for Don't Ask, the Auto word
    for Auto, refused (400) on an agent whose run engine offers no Auto (its
    engine has no reviewer: Direct LLM)."""
    problem = task_fields.mode_problem(agent, layer, mode)
    if problem:
        raise HTTPException(400, problem)
    return AUTO_REVIEW_MODE if mode == AUTO_REVIEW_MODE else ""


async def _validate_task_overrides(
    agent: str, layer: str | None, model: str | None, created_by: str | None = None,
) -> str:
    """Reject a per-task model/engine pin outside the agent's envelope.

    Delegates to the SAME validator the delegate-spawn path uses
    (``spawn_authz.validate_spawn_overrides``) so a schedule and a delegation
    can never advertise different sets: layer must be one of the agent's
    enabled execution paths, model must be enabled on that layer, and a
    model alone on the engine the runner picks for it (the creator's own
    engine first). Raises 400. Call after the agent-access check and before
    any row write. Returns the model to store, a retired id as it runs
    today ('' when none is named).
    """
    if not (layer or model):
        return ""
    from services.delegation.spawn_authz import validate_spawn_overrides
    return await asyncio.to_thread(validate_spawn_overrides, agent, layer, model,
                                   user_sub=created_by or "")


class EditTaskRequest(BaseModel):
    name: str | None = None
    prompt: str | None = None
    schedule: str | None = None
    run_at: str | None = None
    interval_seconds: int | None = None
    timeout_seconds: task_fields.Timeout | None = None
    # Optional on edit (None = leave unchanged). Same enum as create.
    notification_mode: Literal["auto", "manual", "none"] | None = None
    notify_severity: _Severity | None = None
    user_tz: str | None = None
    # Per-task execution overrides. "" (or null) CLEARS the pin — the task
    # goes back to the agent's default on its next run; a non-empty value is
    # validated against the agent's envelope like it is on create. Omit the
    # field entirely to leave the current pin untouched.
    model: str | None = None
    layer: str | None = None
    # The task's machine: omit to leave it, ``default`` or "" (or null)
    # clears it back to the agent's default; validated like on create.
    machine: str | None = None
    # The run's permission mode (see the create models); omit to leave it.
    permission_mode: Literal["dontAsk", "autoReview"] | None = None
    # Checks: the whole list; [] clears it. Omit to leave it.
    checks: list[str] | None = None
    # Who is told: one of the per-agent roles. Omit to leave it.
    notify_audience: str | None = None


# The edit fields with no null state: omitted leaves them, null is refused.
_EDIT_REQUIRED = ("name", "prompt", "timeout_seconds", "notification_mode", "notify_severity",
                  "notify_audience")


async def _validate_checks(agent: str, names: list[str] | None, u: UserContext) -> list[str]:
    """The refs of the named checks: each must be one of the
    agent's checks or one of the caller's own; a mandatory one needs no
    naming and is dropped."""
    if not names:
        return []
    from services.checks import documents as _checks
    username = ""
    if u.acting_sub:
        username = await asyncio.to_thread(task_store.get_username_by_sub, u.acting_sub) or ""  # type: ignore[arg-type]  # mypy solves to_thread's return from the target's declared str through `or ""` (checker limitation)
    refs: list[str] = []
    for raw in names:
        if not isinstance(raw, str) or not raw.strip():
            continue
        it = await asyncio.to_thread(_checks.resolve_ref, agent, raw.strip(), username)
        if it is None:
            raise HTTPException(400, f"No check named {raw!r} is on this agent or among your own.")
        if it.mandatory:
            continue
        if it.ref not in refs:
            refs.append(it.ref)
    if len(refs) > 16:
        raise HTTPException(400, "At most 16 checks on one task")
    return refs


class UpdateOnCompleteRequest(BaseModel):
    on_complete_agent: str | None = None
    on_complete_prompt: str | None = None
    on_complete_session_id: str | None = None
    on_complete_chat_id: str | None = None

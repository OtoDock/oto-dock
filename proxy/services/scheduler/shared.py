"""What every scheduler piece shares: the task models (``TaskDefinition``,
``RetryPolicy``), the in-memory registries of running and active runs and
``now_iso``. Registries are mutated in place and may be imported by name.
Whether the platform is going down is ``core.drain.stopping()``.

One piece of the task scheduler; ``services/scheduler/scheduler.py`` is the
facade that assembles them and holds the registry API. Every ``core.*`` and
service import stays function-local so the standalone scheduler can import
this package without the platform.
"""

import asyncio
import contextlib
import contextvars
import logging
from datetime import datetime, timezone

from pydantic import BaseModel, Field

from auth import roles

logger = logging.getLogger("otodock.scheduler")


_running_tasks: dict[str, asyncio.Task] = {}
_run_subscribers: dict[str, list[asyncio.Queue]] = {}
_run_event_buffer: dict[str, list[dict]] = {}  # run_id → all events for replay
_dynamic_task_ids: set[str] = set()
# task_id → run_id of the currently-active run for that task. General task
# robustness: one active run per task at a time, so a scheduled+manual collision
# or a standalone-scheduler retry can't double-fire. Reserved in _execute_task
# (first attempt only) and released in _run_task's finally. (Distinct delegate
# task_ids are NOT blocked — that re-delegation driver is fixed by reliable
# terminal delivery, not here.)
_active_task_ids: dict[str, str] = {}
# The continuations a planned stop held (``core.drain``): task ids, fired
# when the drain is called off (a restart finds them by their time instead).
_held_wakes: list[str] = []
# Task ids whose fire runs now, from the job's call (APScheduler has removed a
# one-shot's job by then) until its execution returns (``runner._fire_task``):
# such a row still fires, whatever its job.
_fires_under_way: set[str] = set()
# run_ids cancelled BY A USER via cancel_run (dashboard Stop / cancel API) —
# distinguishes a deliberate user stop (delegates report "user_interrupted")
# from a shutdown/system cancel. Discarded in _run_task's finally.
_user_cancelled_runs: set[str] = set()
# run_id → reason for a PLATFORM-initiated interrupt (stall-reap, shutdown).
# Read by the per-run CancelledError handler so the runs page can tell a
# platform reap (failed + reason) from a user cancel (cancelled). Popped in
# _run_task's finally (run_ids are never reused — must not accumulate).
_platform_interrupts: dict[str, str] = {}
# The runs whose own task left them live for a reopen (the platform's stop,
# or a machine that came back without the run's session): the run's frame
# keeps a one-time task's row for them, since the reopen reads it.
_left_for_reopen: set[str] = set()
# The runs whose round opened in this process (the run is ``running`` with its
# chat and session on its row): what a planned stop counts as open work. A run
# that waits for its slot or at its lane's gate has started nothing.
_open_rounds: set[str] = set()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def lower_cap(stored: str, cap: str) -> str:
    """The lower of two stored roles a run keeps ("" none of either)."""
    if not cap or (stored and roles.rank(stored) <= roles.rank(cap)):
        return stored
    return cap


# The role the runs a request starts keep for those runs alone (``started_at_most``).
_start_cap: contextvars.ContextVar[str] = contextvars.ContextVar("start_cap", default="")


@contextlib.contextmanager
def started_at_most(cap: str):
    """A run started inside runs at most at ``cap`` for that run alone, its
    stored row unchanged: a session built below its person's role starts
    existing work (``auth/providers.work_cap``). Read by
    ``scheduler.trigger_task_now``."""
    token = _start_cap.set(cap)
    try:
        yield
    finally:
        _start_cap.reset(token)


class RetryPolicy(BaseModel):
    max_attempts: int = 1
    delay_seconds: int = 60


class TaskDefinition(BaseModel):
    id: str
    name: str
    schedule: str = ""
    run_at: str | None = None
    delay_seconds: int | None = None
    # Recurring every N seconds. Mutually exclusive with schedule and run_at.
    # Drives IntervalTrigger; anchored at `created_at + interval_seconds`.
    interval_seconds: int | None = None
    agent: str
    llm_mode: str = "cli"
    prompt: str
    extra_context: list[str] = []
    retry: RetryPolicy = RetryPolicy()
    timeout_seconds: int = 600
    enabled: bool = True
    # A one-time row whose run began (``dynamic_tasks.fired``); its run owns
    # the row from then on. A continuation's row is never marked.
    fired: bool = False
    created_by: str | None = None
    # ISO UTC timestamp of row creation. Drives IntervalTrigger.start_date so
    # the cadence is deterministic across proxy restarts.
    created_at: str | None = None
    on_complete_agent: str | None = None
    on_complete_prompt: str | None = None
    on_complete_session_id: str | None = None
    continue_session: str | None = None
    use_persistent: bool = False
    # Required at the API boundary (Literal['auto','manual','none']).
    # Default exists only so internal constructions (e.g. _row_to_task on
    # historical rows) don't blow up if a row's value is somehow NULL.
    notification_mode: str = "manual"
    notify_severity: str = "info"
    scope: str = "user"
    # IANA timezone snapshotted at creation. Drives the trigger's TZ for
    # cron schedules and the parse-context for naive run_at ISO strings.
    # NULL → fall back to platform TZ (preserves behaviour for static and
    # pre-migration dynamic tasks).
    user_tz: str | None = None
    # 'scheduled' (cron / interval), 'one_time' (run_at / delay), or 'trigger'
    # (only fired by a webhook trigger; no schedule, no run_at). Auto-derived
    # if left empty: schedule or interval_seconds → scheduled, run_at → one_time.
    task_type: str = ""
    # Delegation surface="chat": run the turn INSIDE this existing chat instead
    # of a fresh task-<run_id> chat. The row must already exist (the spawn path
    # creates it with owner/origin/parent stamped).
    target_chat_id: str | None = None
    # Delegation lineage for fresh task-surface workers: the delegating chat
    # and project stamped onto the run's chat row so the dock's lane graph and
    # continuation authority can trace it. In-memory only.
    parent_chat_id: str | None = None
    project_id: str | None = None
    # Per-lane execution overrides — validated against the agent's envelope on
    # WRITE (delegate spawn, or task create/edit) via
    # ``spawn_authz.validate_spawn_overrides``. None / "" = inherit the
    # agent's default at fire time.
    #
    # model + execution_path PERSIST on ``dynamic_tasks`` (2026-08-16): a
    # schedule fires long after its creating session is gone, so the pin has
    # to survive a proxy restart. ``override_execution_mode`` stays in-memory
    # only — it picks interactive-vs-headless for a delegate worker somebody
    # is watching right now, which means nothing for an unattended run.
    override_model: str | None = None
    override_execution_path: str | None = None
    override_execution_mode: str | None = None
    # The machine THIS task's runs use (``dynamic_tasks.target_machine``):
    # "" = the agent's default (the resolver), ``placement.LOCAL`` = the
    # server, else a machine id. Validated on write for the task's run
    # person (``chat_targets.resolve_work_machine``); re-checked at every
    # run (``task_config_builder.task_target``): a machine the guard refuses
    # or that is offline then gives way to the default, and the run says so.
    target_machine: str = ""
    # Whose AI accounts a lane or a judge spends, as the platform recorded
    # it at the spawn (``core/config/spender.py``): "" the subscriptions
    # shared with agents, None a row written before the column (or any
    # other task, whose creator answers).
    spender_sub: str | None = None
    # The role a session built below its person's role created the task at,
    # which its runs keep (``auth/providers.work_cap``); "" the role it runs
    # at for its creator.
    role_cap: str = ""
    # The run's permission mode, persisted: "" = Don't Ask (the unattended
    # word), the Auto word = the engine's own review.
    permission_mode: str = ""
    # Who is told (``dynamic_tasks.notify_audience``): the lowest per-agent
    # role an agent-scope task's notifications reach, admins always. A new
    # task tells the editor tier; a row from before the column, every member.
    notify_audience: str = roles.EDITOR
    # Who typed the turn that started this run: the person whose typed turn
    # delegated the lane (``core/session/turn_holder.typist``), the person
    # who pressed Run now; None for a run nobody typed. Its start reads that
    # person's own usage limit beside its payer's (``runner._limit_refusal``).
    # In-memory only, like the mode: it concerns the run's start, and no view
    # of the task carries it.
    typist: str | None = Field(default=None, exclude=True)
    # The run this definition runs as (``as_run``): a run started again
    # with no fire's payload, also one that waited before its first session,
    # reads from that run's row whether a vendor's delivery started it
    # (``account_context.run_pin``). In-memory only, like the typist.
    run_id: str = Field(default="", exclude=True)
    # A delegate continue that changed the worker's model (``override_model``
    # is the new one, already on the chat row): the runner closes the chat's
    # live session before the round and never rides it warm, so the round
    # resumes the conversation on the new model. In-memory only, like the
    # mode: it concerns this one round.
    respawn_for_model: bool = False
    # Bounded recurring continuations (task_type='continuation'): hard fire
    # bound and/or stop time — a chat must never wake itself forever.
    max_runs: int | None = None
    until_at: str | None = None
    # How many times a continuation fired (``dynamic_tasks.run_count``, its
    # ``max_runs`` bound; dead-chat skips count too); 0 for every other kind.
    run_count: int = 0
    # An app handler's schedule (task_type='app'): the
    # app row and the handler; the runner writes a delivery, never a session.
    app_id: str | None = None
    app_handler: str | None = None
    # Checks: the refs attached to this task's runs (persisted
    # on dynamic_tasks.checks; copied onto each run's chat row at start).
    checks: list[str] = []
    # The first creator of a row the offboarding transfer moved (the
    # prompt's author); "" for a row that never changed hands. A transferred
    # row runs without the knowledge-write grant until a manager adopts it.
    transferred_from: str = ""
    # When the offboarding transfer moved it ("" when it never changed hands).
    transferred_at: str = ""
    # A check's judge run (task_type='check', in-memory only): the judge
    # profile — ``{"check": name, "mcps": [...], "judge_on": auto|platform,
    # "for_chat": the judged chat}``. A run with it is read-only, gets only
    # the listed MCPs, never runs interactive and is never judged itself.
    judge: dict | None = None
    # A call's wrap-up (task_type='wrapup', in-memory only,
    # services/phone/wrapup.py): ``{"chat_id": the conversation,
    # "identity_id": the outside person's row or "", "home": their tree or
    # ""}``. Its config is the phone builder's, never a task's.
    wrapup: dict | None = None
    # Where the run goes when the caller already knows (a judge mirrors the
    # judged session's machine; ``judge_on: platform`` pins "local"). Empty
    # = resolve_execution_target as usual.
    execution_target_override: str = ""


def as_run(task: TaskDefinition, run: dict) -> TaskDefinition:
    """``task`` as one of its runs runs: at the lower of the task's stored
    role and the run's own (``task_runs.role_cap``). A start that changed
    nothing kept its role on the run's row alone, so a run started again
    keeps the role it was started at. A run that keeps none runs at its
    task's. It carries the run's id (``run_id``)."""
    update: dict = {}
    if run.get("role_cap"):
        cap = lower_cap(task.role_cap, run["role_cap"])
        if cap != task.role_cap:
            update["role_cap"] = cap
    run_id = str(run.get("id") or "")
    if run_id != task.run_id:
        update["run_id"] = run_id
    return task.model_copy(update=update) if update else task

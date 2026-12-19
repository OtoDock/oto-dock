"""The one end of a task run.

One statement ends a run that is still live (``db_tasks.end_run``): of every
writer that races to end it, one wins. The winner, and only the winner, sends
the run stream's last frame, pages the task's people by its notification mode
and reports to its delegator, in that order: a report that raises loses no
page. An end that is not the run's first (a finished run a person's turn took
up again) pages nobody and reports nothing, since the run did both already.

``POLICY`` is the one table of what each kind of end writes and who is told.

The report is owed in the store from the end's statement on
(``task_runs.report_state``), with its shape (``shape_of``): what the send
reads back after a restart, never the output or the prompt, which it
collects from the lane by its cursors. ``send`` is its one sender: the end's
winner, the frame's second delivery, the boot and the reaper's tick call it,
and its transaction (``db_tasks.report_sent``) makes it once.
"""

from __future__ import annotations

import asyncio
import enum
import functools
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import psycopg

from core.background import spawn
from core.events import turn_ending
from services.scheduler import lanes, shared
from storage import database as task_store
from storage.automation import db_tasks, run_status

if TYPE_CHECKING:
    from services.scheduler.shared import TaskDefinition

logger = logging.getLogger("otodock.scheduler")


class Who(enum.StrEnum):
    """What ended a run."""

    FINISHED = "finished"
    #: A person's Stop: the dashboard, the cancel route, a Stop on a run that waits.
    PERSON = "person"
    #: The engine's own ending: its usage limit, a refusal.
    ENGINE = "engine"
    #: An error, a start that failed, a cut that cannot reopen, a stranded
    #: run, a machine that came back without the run, a platform failure.
    FAILED = "failed"
    #: The usage limit or the pool cap refused the fire before it ran.
    LIMIT = "limit"


@dataclass(frozen=True)
class Rule:
    status: str
    #: Pages in these notification modes.
    pages_in: frozenset[str]


POLICY: dict[Who, Rule] = {
    Who.FINISHED: Rule(run_status.COMPLETED, frozenset({"auto"})),
    Who.PERSON: Rule(run_status.CANCELLED, frozenset()),
    Who.ENGINE: Rule(run_status.FAILED, frozenset({"auto", "manual"})),
    Who.FAILED: Rule(run_status.FAILED, frozenset({"auto", "manual"})),
    Who.LIMIT: Rule(run_status.LIMIT_EXCEEDED, frozenset()),
}

#: A person's Stop, as the run's row says it.
STOPPED_BY_PERSON = "Interrupted by user"


@dataclass(frozen=True)
class Ending:
    """One end of a run: what ended it, the columns it writes, and the words
    of its page. ``stopped`` names an engine's own ending in the page's title
    (``declined``, ``usage limit``)."""

    who: Who
    fields: dict[str, Any] = field(default_factory=dict)
    body: str = ""
    stopped: str = ""

    @property
    def status(self) -> str:
        return POLICY[self.who].status


Report = Callable[[], Awaitable[Any]]


def finished(**fields: Any) -> Ending:
    return Ending(Who.FINISHED, fields, body=fields.get("output_text") or "")


def stopped_by_person(**fields: Any) -> Ending:
    fields.setdefault("error_message", STOPPED_BY_PERSON)
    return Ending(Who.PERSON, fields)


def failed(reason: str, **fields: Any) -> Ending:
    fields.setdefault("error_message", reason)
    return Ending(Who.FAILED, fields, body=reason)


def engine(summary: str, stopped: str, **fields: Any) -> Ending:
    fields.setdefault("error_message", summary)
    return Ending(Who.ENGINE, fields, body=summary, stopped=stopped)


def refused(reason: str, **fields: Any) -> Ending:
    fields.setdefault("error_message", reason)
    return Ending(Who.LIMIT, fields, body=reason)


#: The longest an ending's words a run's row keeps.
_ERROR_MAX = 2000


async def of_turn(run_id: str, ending: turn_ending.TurnEnding | None, *,
                  stopped: bool = False, limit_line: str | None = None,
                  error: str | None = None, **fields: Any) -> tuple[str, Ending]:
    """How a run's turn ends, for a live run's turn (``TaskRun``) and a turn
    the platform replayed after a restart (``run_readopt``) alike: the status
    its delegator reads and the run's end, which writes ``fields``. The first
    that holds decides: the turn's typed ending (the engine's refusal or
    usage limit is the engine's own end, a ``stopped`` one a person's Stop,
    any other a failure), a provider usage-limit notice the output ended on
    (``limit_line``), an engine error (``error``), a person's Stop
    (``stopped``), a check that did not pass after its rounds on the run's
    chat (``fields``' ``chat_id``) since the run started (its report fails
    the run), else the run finished."""
    if ending is not None and ending.reason == turn_ending.STOPPED:
        ending, stopped = None, True
    if ending is not None:
        summary = ending.summary()[:_ERROR_MAX]
        if ending.reason in (turn_ending.DECLINED, turn_ending.LIMIT):
            word = "declined" if ending.reason == turn_ending.DECLINED else "usage limit"
            return run_status.FAILED, engine(summary, word, **fields)
        return run_status.FAILED, failed(summary, **fields)
    if limit_line:
        return run_status.FAILED, engine(f"Provider usage limit: {limit_line}", "usage limit", **fields)
    if error:
        return run_status.FAILED, failed(error[:_ERROR_MAX], **fields)
    if stopped:
        return run_status.USER_INTERRUPTED, stopped_by_person(**fields)
    report = await asyncio.to_thread(_check_report, run_id, fields.get("chat_id") or "")
    if report:
        logger.info("Task run %s failed a check: %s", run_id, report[:200])
        return run_status.FAILED, failed(report[:_ERROR_MAX], **fields)
    return run_status.COMPLETED, finished(**fields)


def _check_report(run_id: str, chat_id: str) -> str | None:
    """The report of a check that did not pass on the run's chat since the
    run started (``evaluator.final_failure``), None when every check passed
    or the verdicts could not be read. Synchronous."""
    from services.checks import evaluator
    try:
        started = (task_store.get_run(run_id) or {}).get("started_at") or ""
        return evaluator.final_failure(chat_id, started)
    except psycopg.Error:
        logger.debug("Run %s: the check report could not be read", run_id, exc_info=True)
        return None


@dataclass(frozen=True)
class Page:
    title: str
    body: str
    severity: str


def _of_a_boot_not_taken_up(run_id: str) -> bool:
    """A run live at the newest boot that did not catch up (a restore, a
    first start, a downtime past a day), or whose owed report that boot
    read: its end pages nobody and its report wakes nobody, whatever boot
    ends it or sends it. A run that started after that boot pages by its
    mode."""
    from services.infra import platform_marks
    return platform_marks.of_a_boot_not_taken_up(run_id)


def page_of(task: TaskDefinition, ending: Ending) -> Page | None:
    """The page ``ending`` sends for ``task``, by its notification mode."""
    if task.notification_mode not in POLICY[ending.who].pages_in:
        return None
    if ending.who is Who.FINISHED:
        return Page(f"Task Complete: {task.name}", (ending.body or "Task finished.")[:200],
                    task.notify_severity)
    if ending.who is Who.ENGINE:
        return Page(f"Task stopped, {ending.stopped}: {task.name}", ending.body[:200], "warning")
    return Page(f"Task failed: {task.name}", ending.body[:200], "warning")


def _send_page(task: TaskDefinition, page: Page, chat_id: str) -> None:
    from services.notifications import notification_manager
    from services.scheduler import runner
    spawn(notification_manager.fire_notification(
        title=page.title, body=page.body, severity=page.severity, scope=task.scope,
        target=runner._notify_target(task), source="task", source_id=task.id,
        agent_slug=task.agent, chat_id=chat_id, audience=task.notify_audience,
    ), name="fire_notification", owner="runner")


async def _last_frame(run_id: str, status: str) -> None:
    """The run stream's ``done`` frame, its last: the buffer and the
    subscriber list retire with it, so a frame the closing CLI still yields
    reaches nobody."""
    from services.scheduler import runner
    await runner._broadcast(run_id, {"type": "done", "status": status})
    shared._run_event_buffer.pop(run_id, None)
    shared._run_subscribers.pop(run_id, None)


def owes_report(run_id: str, task: TaskDefinition | None) -> bool:
    """Whether the run has a delegator: its task row (else the task as the
    run runs it) names the agent and the prompt its result goes to.
    Synchronous: the DB executor."""
    task_id = task.id if task is not None else (task_store.get_run(run_id) or {}).get("task_id")
    row = task_store.get_dynamic_task(task_id or "") if task_id else None
    agent = (row or {}).get("on_complete_agent") or (task.on_complete_agent if task else None)
    prompt = (row or {}).get("on_complete_prompt") or (task.on_complete_prompt if task else None)
    return bool(agent and prompt)


async def end(run_id: str, ending: Ending, *, task: TaskDefinition | None = None,
              chat_id: str = "", report: Report | None = None,
              shape: dict | None = None) -> dict | None:
    """End ``run_id`` with ``ending``. The answer is the ended row (with its
    ``first_end``), or None when the run had ended already: then nothing was
    written, sent or paged. ``task`` is whose page goes out. A first end of
    a run with a delegator writes its report ``owed`` in the same statement,
    with ``shape`` (the report's shape) when the caller knows it; then
    ``report`` sends it, after the page."""
    owes = await asyncio.to_thread(owes_report, run_id, task)
    row = await asyncio.to_thread(functools.partial(
        task_store.end_run, run_id, ending.status, owes_report=owes, shape=shape, **ending.fields))
    if row is None:
        logger.info("Run %s had ended already: this end writes nothing", run_id)
        return None
    await _last_frame(run_id, ending.status)
    if not row.get("first_end"):
        return row
    if task is not None and not _of_a_boot_not_taken_up(run_id):
        page = page_of(task, ending)
        if page is not None:
            _send_page(task, page, chat_id or row.get("chat_id") or "")
    if report is not None and row.get("owes"):
        await report()
    return row


def end_many(reason: str = task_store.RUN_CUT_REASON,
             exclude_ids: list[str] | None = None) -> int:
    """The nets of the boot and the shutdown, on the caller's thread: every
    live run nothing takes up again ends (``db_tasks.end_many``), with no
    page and no report."""
    return task_store.end_many(reason, exclude_ids)


# ── The owed report ─────────────────────────────────────────────────────

#: The longest of a caller's own words a shape keeps (its fallback output
#: when the lane holds none), and of an ending's detail.
_WORDS_MAX = 2000
_DETAIL_MAX = 600
#: How long a sender of this process counts as alive past the lane's settle
#: ceiling: then the reaper's tick may send its row.
SENDER_GRACE_S = 300.0

#: The runs a sender of this process sends now, and since when (``_clock``).
_senders: dict[str, float] = {}
_clock = time.monotonic
#: How long after a send that raised before its transaction the tick sends
#: the row again, its sender gone.
RAISED_RETRY_S = 60.0
#: The runs whose send in this process raised before its transaction, and
#: when (``_clock``): the tick's, after ``RAISED_RETRY_S``.
_raised: dict[str, float] = {}


def shape_of(status: str, words: str = "", *, worker_chat_id: str = "", output_cursor: int = 0,
             prompt_row_id: int = 0, run_started_at: str = "", ending=None,
             background_pending: int = 0, cut_short: str = "", turn_end_cursor: int = 0,
             lane_chat_id: str = "", wake: bool = True) -> dict:
    """A report's shape as the store keeps it (``task_runs.report_ending``):
    the delegator's status, the typed ending, the lane and its cursors, the
    caller's own ``words`` (capped: a fallback for a lane that holds none of
    the output), within ``db_tasks.REPORT_SHAPE_MAX``."""
    shape: dict[str, Any] = {
        "status": status, "worker_chat_id": worker_chat_id or "", "lane_chat_id": lane_chat_id or "",
        "output_cursor": int(output_cursor or 0), "prompt_row_id": int(prompt_row_id or 0),
        "turn_end_cursor": int(turn_end_cursor or 0), "run_started_at": run_started_at or "",
        "background_pending": int(background_pending or 0), "cut_short": cut_short or "",
        "wake": bool(wake), "words": "",
    }
    if ending is not None:
        shape.update(reason=ending.reason, detail=(ending.detail or "")[:_DETAIL_MAX],
                     resets_at=ending.resets_at or "", exit_code=ending.exit_code)
    room = db_tasks.REPORT_SHAPE_MAX - len(json.dumps(shape, sort_keys=True).encode()) - 64
    text = (words or "")[:_WORDS_MAX]
    while text and len(json.dumps(text).encode()) > room:
        text = text[: max(0, len(text) - 200)]
    shape["words"] = text
    return shape


def ending_of(shape: dict):
    """The typed ending a shape keeps, None for none."""
    if not shape.get("reason"):
        return None
    from core.events import turn_ending
    return turn_ending.TurnEnding(reason=shape["reason"], detail=shape.get("detail") or "",
                                  resets_at=shape.get("resets_at") or "",
                                  exit_code=shape.get("exit_code"))


def _parsed(raw: str) -> dict:
    try:
        value = json.loads(raw or "{}")
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def result_shape(status: str, words: str = "", *, prompt_text: str = "", **lane: Any) -> dict:
    """``shape_of`` from a result's own arguments (those of
    ``delivery._deliver_task_result``): what an end hands its statement when
    it knows the report it will send. The prompt is the send's."""
    return shape_of(status, words, **lane)


def _derived_shape(row: dict) -> dict:
    """The shape of a report owed with none written (its end knew none, and
    its process stopped before its send): what the row says. A ``cancelled``
    run was stopped by a person, a ``completed`` one finished, a ``failed``
    one failed for its own reason, the restart's only where the reason is
    the restart's. A round that opened is collected from the row before the
    run started (``run_recovery.start_cursor``). Synchronous."""
    from core.events import turn_ending
    from services.scheduler import run_recovery
    dyn = task_store.get_dynamic_task(row.get("task_id") or "") or {}
    name = dyn.get("name") or row.get("task_id") or ""
    chat_id = row.get("chat_id") or ""
    opened = bool(row.get("session_id") or "")
    lane: dict[str, Any] = (
        {"worker_chat_id": chat_id, "output_cursor": run_recovery.start_cursor(row, chat_id),
         "run_started_at": row.get("started_at") or ""}
        if opened and chat_id else {"lane_chat_id": chat_id or dyn.get("target_chat_id") or ""})
    status, reason = row.get("status"), row.get("error_message") or ""
    if status == run_status.CANCELLED:
        return shape_of(run_status.USER_INTERRUPTED,
                        f'⚠ Delegated task "{name}" was stopped by the user before it finished.', **lane)
    if status == run_status.COMPLETED:
        return shape_of(run_status.COMPLETED, row.get("output_text") or "", **lane)
    if reason in (run_recovery.RUN_CUT, run_recovery.RUN_CUT_MACHINE, run_recovery.RUN_NOT_STARTED):
        ending = turn_ending.TurnEnding(reason=turn_ending.RESTARTED,
                                        detail="" if opened else turn_ending.NOT_STARTED)
        return shape_of(run_status.FAILED, "" if opened else ending.line(), ending=ending, **lane)
    return shape_of(run_status.FAILED, f'⚠ Delegated task "{name}" failed: {reason}', **lane)


@dataclass
class Owed:
    """A report the send delivers: the run's row, its shape, where it goes."""
    row: dict
    shape: dict
    agent: str
    prompt: str
    chat_id: str
    session_id: str
    task: Any = None


def _skip(run_id: str, why: str) -> None:
    """A report that can never go: marked sent in its one statement, so no
    later boot or tick sends it."""
    if task_store.report_sent(run_id) is not None:
        logger.info("Run %s: its report is not sent, and never will be: %s", run_id, why)


def _read_owed(run_id: str, shape: dict | None, task) -> Owed | None:
    """What the send of ``run_id`` reads before anything is collected: the
    row (None when its report is not owed), its shape (``shape`` written
    when the end's statement wrote none, else derived), the delegator and
    where the result goes. A report that can never go is marked sent here
    (``_skip``) and answered None. Synchronous: the DB executor."""
    row = task_store.get_run(run_id) if run_id else None
    if row is None or row.get("report_state") != db_tasks.REPORT_OWED:
        return None
    stored = _parsed(row.get("report_ending") or "")
    if "status" not in stored:
        task_store.write_report_shape(run_id, shape or _derived_shape(row))
    if shape is not None or "status" not in stored:
        # The run's own sender knows its report best (its end may have
        # written a shape before the output was collected).
        stored = {**(shape or _derived_shape(row)), "retire": bool(stored.get("retire"))}
    dyn = task_store.get_dynamic_task(row.get("task_id") or "")
    if dyn is None and task is None:
        _skip(run_id, "its delegating definition is gone")
        return None
    dyn = dyn or {}
    if task is None:
        from services.scheduler import scheduler
        task = shared.as_run(scheduler._row_to_task(dyn), row)
    agent = dyn.get("on_complete_agent") or task.on_complete_agent or ""
    prompt = dyn.get("on_complete_prompt") or task.on_complete_prompt or ""
    if not agent or not prompt:
        _skip(run_id, f"its task {task.id} names no delegator")
        return None
    session_id = dyn.get("on_complete_session_id") or task.on_complete_session_id or ""
    chat_id = dyn.get("on_complete_chat_id") or ""
    chat = task_store.get_chat(chat_id) if chat_id else None
    if chat is None:
        chat_id = ""
    elif chat.get("session_id"):
        # The chat's current session is the one the ladder is asked about:
        # the id on the task row goes stale when the chat's session is replaced.
        session_id = chat["session_id"]
    if not chat_id and not session_id:
        _skip(run_id, "its delegating chat is gone and it names no session")
        return None
    return Owed(row, stored, agent, prompt, chat_id, session_id, task)


def _sender_alive(run_id: str) -> bool:
    at = _senders.get(run_id)
    return at is not None and _clock() - at < lanes.REPORT_SETTLE_CEILING_S + SENDER_GRACE_S


def senders_alive() -> set[str]:
    """The runs a sender of this process counts as alive for."""
    return {r for r in list(_senders) if _sender_alive(r)}


async def send(run_id: str, *, shape: dict | None = None, output: str = "", prompt_text: str = "",
               task=None, held: str = "") -> None:
    """Send ``run_id``'s owed report, once. Nothing when its report is not
    owed (none, or sent already) or a sender of this process sends it now.
    ``shape`` is written when the end's statement wrote none; ``output``,
    ``prompt_text`` and ``task`` are what the caller holds in memory (after
    a restart they are read back: the lane, the row, the task row).
    ``held``: the lane whose report hold the caller took for this send (the
    boot's): no second one is taken, and it is given back whatever becomes
    of the send. The report of a run of a boot that did not catch up
    (``platform_marks.of_a_boot_not_taken_up``) is written on the
    delegating chat and wakes nobody, whatever shape it stored and whoever
    sends it. A skip for good is marked sent with its log line. The lane's
    settle, the collection and the send's transaction run in a task of
    their own: a raise there leaves the report owed."""
    if _sender_alive(run_id):
        logger.info("Run %s: its report is being sent already", run_id)
        lanes.release_report(held)
        return
    # A sender past its bound is replaced: the newer one's mark is its own.
    stamp = _senders[run_id] = _clock()
    _raised.pop(run_id, None)
    handed = False
    try:
        try:
            owed = await asyncio.to_thread(_read_owed, run_id, shape, task)
        except Exception:
            _raised[run_id] = _clock()
            raise
        if owed is None:
            return
        if _of_a_boot_not_taken_up(run_id):
            owed.shape = {**owed.shape, "wake": False}
        lane = owed.shape.get("worker_chat_id") or ""
        if not held and lane:
            # The lane owes this report until its collection, taken before
            # the task exists, so no turn starts between them.
            lanes.hold_report(lane)
            held = lane
        spawn(_send_owed(run_id, owed, output=output, prompt_text=prompt_text, held=held,
                         stamp=stamp),
              name="report_send", owner="delivery")
        handed = True
    finally:
        if not handed:
            _sender_gone(run_id, stamp)
            lanes.release_report(held)


def _sender_gone(run_id: str, stamp: float) -> None:
    if _senders.get(run_id) == stamp:
        _senders.pop(run_id, None)


async def _send_owed(run_id: str, owed: Owed, *, output: str, prompt_text: str, held: str,
                     stamp: float) -> None:
    from services.scheduler import delivery
    released = False

    def _release() -> None:
        nonlocal released
        if not released:
            released = True
            lanes.release_report(held)

    try:
        sent = await delivery.finish_report(owed, run_id=run_id, output=output,
                                            prompt_text=prompt_text, collected=_release)
        if sent is not None:
            await _retire_after(sent, owed.task)
    except Exception:
        still = await asyncio.to_thread(_still_owed, run_id)
        if still is False:
            logger.exception("Run %s: its report was sent, and what followed the send failed", run_id)
        else:
            _raised[run_id] = _clock()
            logger.exception("Run %s: its report's send failed before it was sent: %s", run_id,
                             "it stays owed" if still else "whether it went could not be read")
    finally:
        _release()
        _sender_gone(run_id, stamp)


def _still_owed(run_id: str) -> bool | None:
    """Whether ``run_id``'s report is still owed in the store, None when
    the store cannot say. Synchronous: off the loop."""
    try:
        row = task_store.get_run(run_id)
    except Exception:  # noqa: BLE001  # asked after a send failed: the store may be what failed
        return None
    return row is not None and row.get("report_state") == db_tasks.REPORT_OWED


def _frameless(run_id: str, task_id: str) -> bool:
    """No frame of this process runs the definition, no run of it is live
    and nothing holds its reservation. Synchronous: the DB executor."""
    return (run_id not in shared._running_tasks and task_id not in shared._active_task_ids
            and not task_store.has_live_run_of_task(task_id))


async def _retire_after(row: dict, task) -> None:
    """The definition's retirement once its report went: a one-time task's
    row goes when its frame marked ``retire`` (its own rule retired it while
    the report was owed), or when no frame of this process runs it, no run
    of it is live and nothing holds its reservation."""
    from services.scheduler import task_kinds
    if task is None or not task_kinds.self_removes(task):
        return
    if not (_parsed(row.get("report_ending") or "").get("retire")
            or await asyncio.to_thread(_frameless, row.get("id") or "", task.id)):
        return
    await asyncio.to_thread(task_store.delete_dynamic_task, task.id)
    shared._dynamic_task_ids.discard(task.id)
    logger.info("Run %s: its one-time task %s retired with its report", row.get("id"), task.id)


# ── The boot ────────────────────────────────────────────────────────────

#: The owed reports the boot read (``hold_owed``): ``send_owed``'s alone,
#: never the reaper's tick's.
_boot_read: set[str] = set()
#: Those whose lane hold the boot took and no send has had yet.
_boot_holds: dict[str, str] = {}


def hold_owed() -> int:
    """Boot, after ``run_recovery.defer_orphaned_runs`` and before a
    machine can report: read the owed reports once and take each one's lane
    hold (``lanes.hold_report``), which ``send_owed`` hands to its send. A
    boot that does not catch up keeps the runs it read beside its live ones
    (``platform_marks.note_boot_runs``) before it stamps, so each of their
    reports wakes nobody, sent by this boot or a later one. Synchronous.
    Returns how many."""
    from services.infra import platform_marks
    for lane in _boot_holds.values():
        lanes.release_report(lane)
    _boot_read.clear()
    _boot_holds.clear()
    for row in task_store.owed_runs():
        lane = row.get("chat_id") or ""
        lanes.hold_report(lane)
        _boot_read.add(row["id"])
        _boot_holds[row["id"]] = lane
    if _boot_holds:
        logger.info("Startup: %d report(s) owed from before the restart", len(_boot_holds))
        platform_marks.note_boot_runs(sorted(_boot_read), catches_up=platform_marks.boot().catches_up,
                                      beside=True)
    return len(_boot_holds)


async def send_owed() -> int:
    """Boot, after the continue pass: each report ``hold_owed`` read is sent
    in a task of its own, spaced as the recovery's own reports are, with the
    boot's hold already taken (``send``'s ``held``: given back whatever
    becomes of the send, and by a row no send reaches). At a boot that does
    not catch up (a restore, a long downtime) each is written on its
    delegating chat and wakes nobody (``send``). Returns how many."""
    from services.scheduler import run_recovery
    taken = list(_boot_holds.items())
    for i, (run_id, lane) in enumerate(taken):
        spawn(_send_held(i * run_recovery._REPORT_SPACING_S, run_id, lane),
              name="owed_report", owner="run_end")
    return len(taken)


async def _send_held(delay: float, run_id: str, lane: str) -> None:
    handed = False
    try:
        if delay > 0:
            await asyncio.sleep(delay)
        if _boot_holds.pop(run_id, None) is None:
            return
        handed = True
        await send(run_id, held=lane)
    finally:
        if not handed and _boot_holds.pop(run_id, None) is not None:
            lanes.release_report(lane)


# ── The reaper's tick ───────────────────────────────────────────────────

#: How many sends of an owed row the tick makes in one process.
TICK_SENDS = 3
#: The tick's sends of each row in this process: how many, and when the last.
_tick_sends: dict[str, tuple[int, float]] = {}
#: The rows whose report stays owed for the next boot, said once each.
_left_for_the_boot: set[str] = set()


def _ended_at(row: dict) -> datetime | None:
    try:
        at = datetime.fromisoformat(row.get("completed_at") or "")
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


#: The bounded retry of stored wakes the tick started, while it runs.
_wake_retry: asyncio.Task | None = None


async def tick() -> int:
    """The reaper's tick (``run_recovery.sweep_expired``): the owed reports
    no sender of this process sends (``_send_overdue``), and the bounded
    retry of stored wakes (``delivery.retry_stored_wakes``) in a task of its
    own, one at a time, so a wake's slot wait holds no sweep. Never raises:
    the sweep goes on. Returns how many sends it started."""
    global _wake_retry
    from services.scheduler import delivery
    if _wake_retry is None or _wake_retry.done():
        _wake_retry = spawn(delivery.retry_stored_wakes(), name="stored_wakes_retry", owner="run_end")
    try:
        return await _send_overdue()
    except Exception:
        logger.exception("The owed reports' tick failed")
        return 0


async def _send_overdue() -> int:
    """Send an owed report that no sender of this process sends (one that
    died, one that raised, another process's) once it is older than the
    settle's ceiling, or, when its send here raised before its transaction,
    ``RAISED_RETRY_S`` after the raise if that comes first. Nothing while the
    platform holds new work, stops or starts, and never a row the boot read
    (``send_owed``'s alone: one of them that raised waits for the next boot).
    A row is sent at most ``TICK_SENDS`` times in one process, each a
    settle's ceiling after the last, or the short wait after a raise; one
    still owed then stays for the next boot, with one log line."""
    from core import drain
    if drain.holding() or drain.stopping() or drain.starting():
        return 0
    rows = await asyncio.to_thread(task_store.owed_runs)
    now, wall = _clock(), datetime.now(timezone.utc)
    started = 0
    for row in rows:
        run_id = row["id"]
        ended = _ended_at(row)
        raised = _raised.get(run_id)
        if run_id in _boot_read or _sender_alive(run_id) or ended is None:
            continue
        if ((wall - ended).total_seconds() < lanes.REPORT_SETTLE_CEILING_S
                and (raised is None or now - raised < RAISED_RETRY_S)):
            continue
        count, last = _tick_sends.get(run_id, (0, 0.0))
        if count >= TICK_SENDS:
            if run_id not in _left_for_the_boot:
                _left_for_the_boot.add(run_id)
                logger.warning("Run %s: its report is still owed after %d sends: it waits for "
                               "the next boot", run_id, count)
            continue
        if count and now - last < (lanes.REPORT_SETTLE_CEILING_S if raised is None else RAISED_RETRY_S):
            continue
        _tick_sends[run_id] = (count + 1, now)
        spawn(send(run_id), name="owed_report_tick", owner="run_end")
        started += 1
    return started

"""Mode C — re-attach in-flight remote turns across a proxy restart.

A run in flight at a proxy restart is not ended by the boot's net
(``run_end.end_many``) when its machine may still hold the turn: the
satellite keeps the CLI alive and the turn either finished or is still
running. For **remote claude-code-cli** sessions this module:

1. At startup, ``defer_orphaned_runs`` parks recovery-eligible runs (remote
   CLI, pinned target, chat row present) with a deadline instead of failing
   them; the runs that reopen (``reopens``) are kept for the continue pass,
   and the rest fail.
2. When a satellite reconnects it reports its live headless sessions
   (``sessions_alive``). ``run_readopt.on_sessions_alive`` adopts each
   parked run whose session the satellite still holds — replaying the
   retained turn buffer through a fresh ``ChatStreamPump`` (so dashboard
   viewers see it stream as if never disconnected), then finalizing the
   run. Plain (non-run)
   chats with a live turn are adopted too, so their tail lands and the turn
   closes. Parked runs whose session a complete report does NOT list go to
   the continue pass, which reopens them.
3. A sweeper fails runs whose recovery deadline lapses with no reconnect.
   While a run's machine is away, the run waits up to the machine's day
   (``away_day``), bounded by its task's own timeout from its start.

A run the platform cut that no machine replays is reopened under its own id
(``reopen_run``): its record (``storage/chat/cut_records.py``) is the continue
pass's (``continue_pass.py``), which calls it. Which runs reopen is
``reopens``. A run that never started is started again
(``start_pending_runs``), except at a boot that takes nothing up, whose answer
sits on the run's row and its record, so a later boot reads the same.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import cast

import psycopg

from core import placement
from core.background import spawn
from core.session import session_closing, session_kind
from services.scheduler import cut_turns, run_end, task_kinds
from services.scheduler.run_readopt import (  # noqa: F401
    CUT_ROUND_WENT_ON,
    LOST_ACCESS,
    LOST_ACCOUNT,
    LOST_SIGNED_OUT,
    LOST_STOPPED,
    RUN_CUT,
    RUN_CUT_MACHINE,
    RUN_MACHINE_AWAY,
    RUN_MACHINE_NOT_BACK,
    RUN_NOT_STARTED,
    RUN_SESSION_CLOSED,
    _driving,
    _drop_local_state,
    _fail_and_report,
    _lane_chat,
    _lane_facts,
    _lane_state,
    _lock,
    _now,
    _parked,
    _report,
    _task_of,
    lost_standing,
    on_sessions_alive,
)
from storage import database as task_store
from storage.automation import run_status
from storage.chat import cut_records

logger = logging.getLogger("otodock.recovery")

# How long a parked run waits for its satellite to reconnect before it is
# failed and its delegator told. A report, never a second start: the run's
# session may still be working there, and a machine that comes back later
# replays its turn into the chat. A machine that is away keeps its run
# waiting past it, up to its day (``_waits_on``).
RECOVERY_DEADLINE_S = 1800.0

# The runs a restart never reopens: an app handler's follows its delivery
# row, and a check's judge run belongs to the turn it judged.
_NEVER_REOPENED = frozenset({task_kinds.RUN_APP, task_kinds.RUN_CHECK, task_kinds.RUN_WRAPUP})

#: How far apart the boot's failed runs report: each may start a turn on its
#: delegator's chat.
_REPORT_SPACING_S = 5.0
# (run id, chat id) of the live runs this boot ends with no record to end them,
# each still live for its one report, its row saying so for the next boot.
_failed_at_boot: list[tuple[str, str]] = []


def _session_machine(chat: dict, session_id: str) -> str:
    """The machine a run's session is on: its own record
    (``session_state.placed_on``), else, for a session nothing records, the
    machine its chat's pin names (a pin ``local`` with no record is the
    platform's place: no machine). Synchronous."""
    from core.session.session_state import placed_on
    on = placed_on(session_id, chat.get("id") or "")
    if on is not None:
        return on
    return placement.machine_of(chat.get("execution_target") or "")


def _is_remote_cli_chat(chat: dict) -> bool:
    """Effective-execution-path test for recovery eligibility. The chat column
    may be EMPTY (= agent default — delegate worker chats never stamp it), so
    resolve it the way the spawn path does before comparing; the literal
    comparison silently excluded every delegate lane from Mode C."""
    from core.session.session_manager import (
        get_layer_capabilities,
        resolve_execution_path,
    )
    path = resolve_execution_path(
        chat.get("agent") or "", chat.get("execution_path") or "",
    )
    caps = get_layer_capabilities(path)
    return bool(caps and caps.runtime.supports_reattach_after_restart)


def chat_runs_no_process(chat: dict) -> bool:
    """Whether the chat's engine runs no process of its own (Direct LLM:
    its loop is in the proxy, only its tools run on a machine): nothing of
    its session or turn can be taken back from a machine."""
    from core.session.session_manager import (
        get_layer_capabilities,
        resolve_execution_path,
    )
    caps = get_layer_capabilities(resolve_execution_path(
        chat.get("agent") or "", chat.get("execution_path") or "",
    ))
    return caps is not None and not caps.runtime.has_os_process


def reopens(run: dict) -> bool:
    """Whether a run the platform cut is one that reopens: not an app
    handler's or a judge's, and not a finished run a person's own turn in
    its chat flipped back to running (it has its end time)."""
    return (run.get("task_type") or "") not in _NEVER_REOPENED and not run.get("completed_at")


def start_cursor(run: dict, chat_id: str) -> int:
    """The chat's last row before the run started (the run's output starts
    after it). Synchronous."""
    return task_store.last_message_before(chat_id, run.get("started_at") or "") if chat_id else 0


def defer_orphaned_runs(*, catches_up: bool = False, clean_stop: bool = False) -> tuple[int, int]:
    """Startup: park recovery-eligible orphaned runs, keep the runs that
    reopen, fail the rest.

    A kept run that started has a record of its own (one cut between its
    turns, or before its first row, gets one here), which the pass works
    from. ``catches_up`` (``platform_marks.Boot.catches_up``): false on a
    first start, after a restore or after a long downtime. Such a boot's
    records say it was not taken up, so the pass gives the card and the run's
    one report, on this boot or a later one. A run the pass would not reach
    (one that cannot have a record, or a pending one at such a boot, which
    must not start) says so on its own row, stays live for its one report
    (``report_failed_at_boot``) and is taken the same way by a later boot.
    ``clean_stop``: the last process stopped by its own shutdown.

    Returns ``(parked, failed)``. Must run BEFORE the satellite heartbeat
    monitor so a run is parked before its satellite can report it, and after
    ``cut_turns.record_at_boot``."""
    orphaned = task_store.list_orphaned_runs()
    from services.infra import platform_marks
    platform_marks.note_boot_runs([r["id"] for r in orphaned], catches_up=catches_up)
    parked_ids: list[str] = []
    kept: list[dict] = []
    _failed_at_boot.clear()
    for run in orphaned:
        chat_id = run.get("chat_id") or ""
        session_id = run.get("session_id") or ""
        chat = task_store.get_chat(chat_id) if chat_id else None
        target = _session_machine(chat, session_id) if chat and session_id else ""
        eligible = (
            bool(session_id) and bool(chat) and not run.get("completed_at")
            and bool(target)
            and _is_remote_cli_chat(cast("dict", chat))
        )
        if eligible:
            # Its machine already said the session is gone (a record the pass
            # has not taken yet): the pass reopens the run, and no deadline may
            # fail it meanwhile.
            standing = cut_records.unsettled_of(chat_id)
            eligible = standing is None or standing["state"] != cut_records.PENDING
        if eligible:
            _parked[session_id] = {
                "run_id": run["id"],
                "chat_id": chat_id,
                "machine_id": target,
                "agent": run.get("agent") or (chat or {}).get("agent") or "",
                "deadline": time.monotonic() + RECOVERY_DEADLINE_S,
            }
            parked_ids.append(run["id"])
            kept.append({**run, "_machine": target})
        elif reopens(run):
            kept.append(run)
    if not catches_up:
        cause = cut_records.CAUSE_NOT_TAKEN_UP
    else:
        cause = cut_records.CAUSE_STOP if clean_stop else cut_records.CAUSE_CRASH
    for run in kept:
        if not _ensure_record(run, cause, catches_up=catches_up):
            task_store.update_run(run["id"], error_message=RUN_CUT)
            _failed_at_boot.append((run["id"], run.get("chat_id") or ""))
        elif run["id"] not in parked_ids:
            _give_a_deadline(run)
    # End every orphaned row EXCEPT the parked and the kept: a run ended
    # this way never reopens, and reports nothing.
    failed = run_end.end_many(exclude_ids=parked_ids + [r["id"] for r in kept])
    if parked_ids or kept:
        logger.info(
            "Startup recovery: parked %d run(s) for satellite re-adopt, kept %d, "
            "failed %d non-recoverable, %d to report", len(parked_ids),
            len(kept) - len(parked_ids) - len(_failed_at_boot), failed, len(_failed_at_boot),
        )
    return len(parked_ids), failed + len(_failed_at_boot)


async def report_failed_at_boot() -> int:
    """Boot, after the pass: each run ``defer_orphaned_runs`` ends fails with
    its one report, spaced, beside the boot. Returns how many."""
    taken = list(_failed_at_boot)
    _failed_at_boot.clear()

    async def _one(delay: float, run_id: str, chat_id: str) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        await _fail_and_report(run_id, chat_id, RUN_CUT)

    for i, (run_id, chat_id) in enumerate(taken):
        spawn(_one(i * _REPORT_SPACING_S, run_id, chat_id), name="run_failed_report",
              owner="run_recovery")
    return len(taken)


def _give_a_deadline(run: dict) -> None:
    """A kept run on an engine with no replay whose record waits for its
    machine: the deadline of a parked run, or a machine that never reports
    leaves it live with nobody told."""
    record = cut_records.unsettled_of(run.get("chat_id") or "")
    if record and record["state"] == cut_records.WAITING and record.get("run_id") == run["id"]:
        _parked[record["session_id"]] = {
            "run_id": run["id"],
            "chat_id": record["chat_id"],
            "machine_id": record["machine_id"],
            "agent": run.get("agent") or "",
            "deadline": time.monotonic() + RECOVERY_DEADLINE_S,
        }


def _refused_by_a_boot(run: dict) -> bool:
    """A boot decided this live run ends and did not live to report it."""
    return run.get("error_message") == RUN_CUT


def _ensure_record(run: dict, cause: str, *, catches_up: bool) -> bool:
    """A kept run that started (it has a chat and a session) and whose chat
    holds no record of it gets one: on its machine it waits for the report,
    else the pass takes it. A run that never started needs none, and starts
    (``start_pending_runs``) only at a boot that catches up. False for a run
    the boot must end: a running one left with no record (nothing would ever
    end it), a pending one at any other boot, and one an earlier boot said so
    of."""
    if _refused_by_a_boot(run):
        return False
    if run.get("status") != run_status.RUNNING:
        return catches_up
    chat_id, sid = run.get("chat_id") or "", run.get("session_id") or ""
    if not chat_id or not sid:
        return False
    record = cut_records.unsettled_of(chat_id)
    if record is not None and run["id"] == record.get("run_id"):
        return True
    if record is not None and sid == record.get("session_id"):
        # The run's own turn, recorded by a pump that did not name the run
        # (a wake's, an older release's): the record is the run's.
        cut_records.name_run(record["id"], run["id"])
        return True
    machine = run.get("_machine") or ""
    made = cut_records.add(
        chat_id, cause=cause, session_id=sid, kind=session_kind.TASK.name, run_id=run["id"],
        machine_id=machine, started_at=run.get("started_at") or "",
        state=cut_records.WAITING if machine else cut_records.PENDING)
    if made is not None and machine:
        cut_turns._park(made, "")
    return made is not None


def give_up_at_shutdown() -> list[str]:
    """The graceful shutdown's net: the ids of the live runs it leaves for
    the next boot (a turn its machine may replay, a run that reopens).
    Synchronous."""
    return [r["id"] for r in task_store.list_orphaned_runs()
            if reopens(r) or is_recovery_eligible(r.get("chat_id") or "")]


async def on_alive_report(report) -> None:
    """A machine's report of one sign-in (``core.remote.satellite_link``),
    after the adoption took what it takes. The turns the restart cut there
    that nothing adopted get their outcome. A report that is not complete
    decides nothing: the next one does, and a parked run keeps its deadline
    until then."""
    if not report.complete or not report.is_current():
        return
    async with _lock:
        # The adoption took the sessions it replays. What is left gets its
        # outcome below, so no deadline may end it a second time: past the
        # card a person's turn can flip the row back to running.
        left = [sid for sid, rec in _parked.items() if rec["machine_id"] == report.machine_id]
        records = [_parked.pop(sid) for sid in left]
    for rec in records:
        logger.info("Recovery: run %s has its outcome from the report of %s",
                    rec.get("run_id") or "(none)", report.machine_id[:8])
    gone = await cut_turns.machine_reported(report)
    from core.session import session_state
    for sid in _unreported_contexts(report):
        # Before the pass is asked: its continue may start the id again.
        logger.info("Recovery: %s on %s is in no report: its reloaded context goes",
                    sid[:8], report.machine_id[:8])
        session_state.forget_parts(sid)
    if gone:
        from services.scheduler import continue_pass
        continue_pass.kick()


def _unreported_contexts(report) -> list[str]:
    """The contexts the security index kept across the restart (reloaded,
    not taken back yet) placed on the reporting machine, that its complete
    report names nowhere and nothing holds or starts: the machine has no such
    session, so nothing could take one back, and none waits for the index's
    prune of a day."""
    from core.session import session_state
    named = set(report.headless) | set(report.terminals)
    return [sid for sid, ctx in list(session_state._session_security.items())
            if sid in session_state._reloaded_state and sid not in named
            and (getattr(getattr(ctx, "placement", None), "machine_id", "") or "") == report.machine_id
            and not session_state.session_is_held(sid) and session_closing.free(sid)]


def register(connection_manager) -> None:
    """Wire the sessions_alive callback + start the deadline sweeper, and
    read each machine's alive report after it."""
    from core.remote import satellite_link
    connection_manager.set_sessions_alive_callback(on_sessions_alive)
    if all(fn is not on_alive_report for _, fn in satellite_link._alive_hooks):
        satellite_link.add_alive_report_hook(on_alive_report, name="cut_turns")


def is_recovery_eligible(chat_id: str) -> bool:
    """True when a chat's in-flight turn can be re-adopted from its satellite
    after a proxy restart: a remote claude-code-cli session on a machine, by
    the same key the boot parks it on (``_session_machine``). Used by the
    shutdown path to LEAVE such a run running (so ``defer_orphaned_runs``
    parks it next boot) instead of failing + closing it."""
    chat = task_store.get_chat(chat_id) if chat_id else None
    if not chat:
        return False
    sid = chat.get("session_id") or ""
    machine = (_session_machine(chat, sid) if sid
               else placement.machine_of(chat.get("execution_target") or ""))
    return bool(machine) and _is_remote_cli_chat(chat)


def _waits_on(rec: dict) -> float | None:
    """How many seconds more a parked run past its deadline waits: while its
    machine is away (``away_day.away``), up to the machine's day, bounded by
    its task's own timeout from the run's start (a scheduled task's next
    fires are not held). None when it waits no more: its machine is there
    and did not report its session, or the bound passed. Synchronous."""
    from services.remote import away_day
    from services.scheduler.run_readopt import _epoch_of
    gone = away_day.away(rec.get("machine_id") or "")
    if gone is None:
        return None
    ends = gone.ends.timestamp()
    run = task_store.get_run(rec.get("run_id") or "") or {}
    dyn = task_store.get_dynamic_task(run.get("task_id") or "") or {}
    started = _epoch_of(run.get("started_at") or "")
    if started is not None and dyn.get("timeout_seconds"):
        ends = min(ends, started + int(dyn["timeout_seconds"]))
    left = ends - time.time()
    return left if left > 0 else None


async def sweep_expired() -> None:
    """Fail parked runs whose recovery deadline lapsed (satellite never
    reconnected), but one whose machine is away within its bound
    (``_waits_on``), which gets that bound as its deadline. Runs on the
    reaper cadence."""
    now = time.monotonic()
    async with _lock:
        lapsed = {sid: rec for sid, rec in _parked.items() if now > rec["deadline"]}
    waits = {sid: await asyncio.to_thread(_waits_on, rec) for sid, rec in lapsed.items()}
    async with _lock:
        records = []
        for sid, rec in lapsed.items():
            if _parked.get(sid) is not rec:
                continue  # adopted or reported meanwhile
            left = waits.get(sid)
            if left is not None:
                rec["deadline"] = time.monotonic() + left
                continue
            records.append(_parked.pop(sid))
    for rec in records:
        rid = rec.get("run_id")
        if rid:
            await _fail_and_report(rid, rec.get("chat_id") or "", RUN_MACHINE_NOT_BACK)
        logger.info(
            "Recovery: parked session %s deadline lapsed — failed run %s",
            (rec.get("chat_id") or "")[:16], rid or "(none)",
        )
    await cut_turns.tell_waiting()
    await run_end.tick()
    # Before the pass's sweep, which can hold this tick for minutes.
    from services.scheduler import stranded_runs
    try:
        await stranded_runs.sweep()
    except psycopg.Error:
        logger.warning("Recovery: the stranded sweep could not read the store", exc_info=True)
    from services.scheduler import continue_pass
    await continue_pass.sweep()


async def report_stopped(run: dict) -> None:
    """The delegator's result of a run a person stopped where no round of it
    was open in this process: it waited for its replay or its reopen
    (``stranded_runs.stop``), or it was reopened and stopped before its round
    (``runner._end_unstamped``). A stopped run's words, with the lane's rows
    since the run started."""
    await _report_unopened(run, run_status.USER_INTERRUPTED, "was stopped by the user before it finished.")


async def report_failed(run: dict, why: str) -> None:
    """The delegator's result of a reopened run that failed before its round
    opened, or that the platform stopped there (``runner._end_unstamped``):
    a failed run's words with the reason, and the lane's rows since the run
    started."""
    await _report_unopened(run, run_status.FAILED, f"failed: {why}")


async def _report_unopened(run: dict, final: str, words: str) -> None:
    run_id, chat_id = run["id"], run.get("chat_id") or ""
    _run, _again, cursor, end = await asyncio.to_thread(_lane_state, run_id, chat_id)
    await _report(run, final, f'⚠ Delegated task "{await _task_name(run)}" {words}', None,
                  **_lane_facts(run, chat_id, cursor, end))


async def _task_name(run: dict) -> str:
    dyn = await asyncio.to_thread(task_store.get_dynamic_task, run.get("task_id") or "")
    return (dyn or {}).get("name") or run.get("task_id") or ""


def cut_reason(record: dict, *, away: bool = False) -> str:
    """The run row's reason for a record nothing continues, by what cut it.
    ``away``: nothing continues it because its computer was away past its
    day; a turn its machine alone cut says so, one the platform's own
    restart cut keeps the restart's words."""
    machine = record.get("cause") == cut_records.CAUSE_MACHINE
    if machine and away:
        return RUN_MACHINE_AWAY
    return RUN_CUT_MACHINE if machine else RUN_CUT


async def reopen_run(run: dict, record: dict) -> bool | None:
    """Reopen a run the platform cut, under its own id (the continue pass
    calls this for the run's record): a continue round on the run's own
    session, built by the task builder with the run's identity, whose
    verdict, checks, end page and delivery to the delegator are the run's
    own. True when the run was started again, None when a person stopped it
    meanwhile (the record was no longer this reopen's to take: nothing is
    done, no card). A run that cannot be (its
    task row is gone, its lane ran again, the task runs already) fails with
    the restart's reason, and its delegator is told as from any run the
    recovery fails (``_fail_and_report``), in the words of what cut it."""
    from services.scheduler import continue_pass, runner, scheduler
    run_id, chat_id = run["id"], run.get("chat_id") or record.get("chat_id") or ""
    reason, cause = cut_reason(record), record.get("cause") or ""
    # The cut run's own task may still be unwinding (a machine cut it while
    # the platform ran): it holds the task's reservation until it ends.
    await runner.unwound(run_id)
    dyn = await asyncio.to_thread(task_store.get_dynamic_task, run.get("task_id") or "")
    chat = await asyncio.to_thread(task_store.get_chat, chat_id) if chat_id else None
    _run, ran_again, _cursor, _end = await asyncio.to_thread(_lane_state, run_id, chat_id)
    if not dyn or not chat or ran_again:
        await _fail_and_report(run_id, chat_id, reason, cause=cause)
        return False
    text = await asyncio.to_thread(continue_pass.words, record, chat)
    # The record is settled by whoever takes the run: this reopen, or a
    # person's Stop (``stranded_runs.stop``). One statement, one winner, and no
    # await between it and the launch.
    if record.get("id") and not await cut_turns.taken_for_reopen(record):
        logger.info("Recovery: run %s is not reopened, its record was settled meanwhile", run_id)
        return None
    if not runner.reopen(run, scheduler._row_to_task(dyn), text):
        await _fail_and_report(run_id, chat_id, reason, cause=cause)
        return False
    logger.info("Recovery: run %s reopened on chat %s", run_id, chat_id[:16])
    return True


async def start_pending_runs() -> int:
    """The runs left ``pending`` with no start: a fire the platform held for
    a planned stop, or one that waited for its slot when the process ended.
    Each starts under its own id with its own prompt (boot, after the
    continue pass, and the drain's resume). Returns how many started."""
    started = await _start_held(await asyncio.to_thread(task_store.list_orphaned_runs))
    if started:
        logger.info("Recovery: started %d run(s) that waited for the platform", started)
    return started


async def start_held_runs(task_id: str) -> int:
    """The runs of one task left ``pending`` with no start, started as the
    boot starts them: when the fire of its that held them ends, and when the
    task is resumed (a paused task's run waits for it). Returns how many
    started."""
    runs = [r for r in await asyncio.to_thread(task_store.list_orphaned_runs)
            if (r.get("task_id") or "") == task_id]
    return await _start_held(runs)


async def _start_held(runs: list[dict]) -> int:
    from core import drain
    from services.scheduler import runner, scheduler, shared
    started = 0
    for run in runs:
        if (run.get("status") != run_status.PENDING or run["id"] in shared._running_tasks
                or not reopens(run) or _refused_by_a_boot(run) or drain.holding()):
            continue
        dyn = await asyncio.to_thread(task_store.get_dynamic_task, run.get("task_id") or "")
        if not dyn:
            await run_end.end(run["id"], run_end.failed(
                "The task was removed before its run started", completed_at=_now()))
            continue
        if not dyn.get("enabled", True):
            continue
        # The reservation its fire kept through the hold.
        if shared._active_task_ids.get(dyn["id"]) == run["id"]:
            shared._active_task_ids.pop(dyn["id"], None)
        if runner.reopen(run, scheduler._row_to_task(dyn), run.get("prompt_text") or "", fresh=True):
            started += 1
            continue
        holder = shared._running_tasks.get(shared._active_task_ids.get(dyn["id"]) or "")
        if holder is not None and not holder.done():
            # Another fire of the task runs: the run starts when it ends.
            spawn(_start_after(holder, dyn["id"]), name="held_run_start", owner="run_recovery")
    return started


async def _start_after(holder: asyncio.Task, task_id: str) -> None:
    """The held runs of a task, started once the fire that held its one-run
    reservation ends (its frame releases the reservation before its task
    ends)."""
    await asyncio.wait({holder})
    await start_held_runs(task_id)

"""Delegate result delivery and continuation wakes: the persistent and one-shot
delivery paths, the echo turn, wake redelivery after a restart and the
interactive re-warm.

One piece of the task scheduler; ``services/scheduler/scheduler.py`` is the
facade that assembles them and holds the registry API. Every ``core.*`` and
service import stays function-local so the standalone scheduler can import
this package without the platform.
"""

import asyncio
import functools
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import psycopg

from auth import roles
from core import drain, placement, work_gate
from core.events import turn_ending
from core.session import chat_rebuild
from core.session.visibility import is_synthetic_owner
from services.scheduler import lanes, shared
from services.scheduler.delivery_identity import (  # noqa: F401
    WakeRole,
    _lane_round_person,
    _standing_of,
    _wake_visibility,
    resolve_delivery_person,
    wake_role,
)
from services.scheduler.lanes import _run_echo_turn_pumped  # noqa: F401
from services.scheduler.wake_session import (  # noqa: F401
    _arm_chat_queue,
    _chat_pin,
    _deliver_via_oneshot,
    _deliver_via_persistent,
    _release_wake_slot,
    _reserve_and_spawn,
    _rewarm_interactive_and_wake,
    _role_after_wait,
    _spawn_wake_session,
    _wait_turn_open,
    _wake_superseded,
)
from services.scheduler.wake_take import (  # noqa: F401
    _carrying,
    _rung_took,
    _took,
    take_carried,
)
from storage import database as task_store
from storage.automation import run_status
from ws import wire_events as wire

if TYPE_CHECKING:

    from core.session.session_delivery import DeliveryOutcome

logger = logging.getLogger("otodock.scheduler")

# Chats one wake sweep delivers at once: a wake that waits for a slot on a
# full box holds up only its own chat.
_SWEEP_CONCURRENCY = 4

def claim_for_turn(chat_id: str, *, notes: bool, take) -> list[dict]:
    """The stored records a page's turn takes into its prompt
    (``claim_pending_wake_records``), which its pump then carries.
    Synchronous: the DB executor."""
    return task_store.claim_pending_wake_records(chat_id, notes=notes, take=take)


def put_back_claimed(chat_id: str, records: list[dict], *, noted: bool = False) -> bool:
    """Claimed records back on the chat as they were (``put_back``), for a
    holder outside the ladder: a pump whose prompt never went out, a closed
    system queue, a terminal at the platform's stop. ``noted``: marked for
    the next pump's end, as a first store is (``store_chat_wake``). True
    when one was stored. Synchronous: the DB executor or the chat's writer
    lane."""
    stored = bool(task_store.put_back(chat_id, records))
    if stored and noted:
        from core.events.stored_wakes import note_stored_wake
        note_stored_wake(chat_id)
    return stored


#: The keys of a result's event the notify payload names itself.
_NOTE_SETS_ITSELF = frozenset({"type", "chat_id", "task_id", "task_name", "agent"})


async def _store_undelivered_wakes(chat_id: str, wakes: list[str], *, person: str = "",
                                   role: str = "", by: str = "", cap: str = "",
                                   records: list[dict] | None = None, offered: bool = True) -> bool:
    """Every rung failed: keep the wakes on the chat for its next warmup or
    turn, each naming the person and role it runs as (``by``: the creator
    whose role a wake with no person runs at). ``records``: the claimed
    records the wakes came from, put back as they were (``put_back``: each
    keeps its run, ``since`` and tries); without them the wakes are a first
    store. A live terminal on the chat
    (a person opened it while the wake waited) takes them at once, when it
    may (``spender.serves_lane``: never a viewer's terminal on a lane's
    chat), and the chat's next pump end offers them. ``offered`` False (a
    wake the engine refused): neither does. A lane whose person cannot run
    it any more keeps none: no start would ever take it (the result's own
    row is on the chat). True when stored."""
    from core.config import spender
    from core.session import interactive_session
    from storage.pg import run_db

    paid = await run_db(spender.round_spender, chat_id)
    if paid is not None and paid.refused:
        logger.info("Wake not stored on chat %s: %s", chat_id[:8], paid.refused)
        return False
    stored = False
    if records:
        stored = bool(await run_db(task_store.put_back, chat_id, records))
    else:
        for wake in wakes:
            stored = bool(await run_db(functools.partial(
                task_store.append_pending_delegate_wake, chat_id, wake,
                person=person, role=role, by=by, cap=cap))) or stored
    if not stored or not offered:
        return stored
    from core.events.stream_pump import note_stored_wake
    note_stored_wake(chat_id)
    isess = interactive_session.find_live_for_chat(chat_id)
    if isess is not None and isess.alive:
        await hand_stored_wakes_to(isess)
    return True


async def hand_stored_wakes_to(isess, *, typed: bool = False) -> int:
    """Queue the wakes stored on a live terminal's chat into it, those it may
    take: a lane's only into a terminal that serves the lane
    (``spender.serves_lane``), a judged chat's only its own person's
    (``chat_rebuild.wake_taker``), none the engine refused
    (``held_after_refusal``) unless a line a person typed went in
    (``typed``): those ride it as a steer, as a person's message on the page
    carries them (``chat_rebuild.turn_taker``). Each keeps its record: one
    the terminal cannot take now, or hands back untyped at its close, is
    stored again as it was. Returns how many it took."""
    from core.config import spender
    from storage.pg import run_db
    chat_id = isess.chat_id or ""
    if not chat_id or getattr(isess, "waits_for_machine", False) or not await run_db(functools.partial(
            spender.serves_lane, chat_id, isess.session_id, built_for=isess.payer)):
        return 0
    taker = await run_db(chat_rebuild.wake_taker, chat_id, isess.session_id)

    def _take(record: dict) -> bool:
        return taker is None or taker(record)
    take = chat_rebuild.turn_taker(_take, typed)
    taken = 0
    for rec in await run_db(functools.partial(
            task_store.claim_pending_wake_records, chat_id, take=take)):
        if isess.queue_prompt(rec["prompt"], "delegate_result_replay", chat_id=chat_id,
                              note=True, record=rec, cap=rec.get("cap") or "",
                              **({"steer": True} if typed else {})) is None:
            await run_db(task_store.put_back, chat_id, [rec])
        else:
            taken += 1
    return taken


def replay_after_release(session_id: str) -> None:
    """A session's seat was released (``pool_bindings.release_subscription``,
    the one release that popped its binding): a wake stored on its chat
    while it served another person may start the lane's own session now.
    Called on the loop and from threads: handed to the loop
    (``token_fanout.on_loop``) as a background task of its own, never
    awaited by the close. Nothing is read while no wake is stored."""
    from core.events import stream_pump
    if not session_id or not stream_pump.stored_wakes_noted():
        return
    from services.engines import token_fanout
    token_fanout.on_loop(functools.partial(_spawn_release_replay, session_id))


def _spawn_release_replay(session_id: str) -> None:
    from core import background
    background.spawn(_replay_after_release(session_id), name=session_id[:8], owner="release-replay")


async def _replay_after_release(session_id: str) -> None:
    from core.events import stream_pump
    from storage.pg import run_db
    try:
        chat = await run_db(_chat_after_release, session_id)
        if chat and stream_pump.take_stored_wake(chat["id"]):
            await _redeliver_chat(chat)
    except Exception:
        logger.exception("session=%s: the stored wakes' replay after its release failed", session_id[:8])


def _chat_after_release(session_id: str) -> dict | None:
    """The chat of a released session, read once the pool's queued writes
    landed: its binding row is gone, so the gate reads no stale payer.
    Synchronous: the DB executor."""
    from services.engines import subscription_pool
    subscription_pool.flush_binding_writes()
    return task_store.get_chat_by_session(session_id)


async def _deliver_task_result(task: shared.TaskDefinition, final_status: str, output_text: str,
                               *, worker_chat_id: str = "", output_cursor: int = 0,
                               prompt_row_id: int = 0, prompt_text: str = "",
                               run_started_at: str = "", ending=None,
                               run_id: str = "", background_pending: int = 0,
                               cut_short: str = "", turn_end_cursor: int = 0,
                               lane_chat_id: str = "", wake: bool = True) -> None:
    """The run's result to its delegator: its shape, written to the store
    where the run's end wrote none, then its one sender (``run_end.send``).
    The report itself is owed in the store from the end's statement on.

    ``worker_chat_id`` (the run's own chat) turns on LANE FINALIZATION inside
    the send's task, after the run released its RAM slot: await lane
    quiescence (a user may still be steering the worker), re-check the
    chat's abort flag, and re-collect cursor-based so the callback carries the
    round's report and its ``[User interjected]`` rows. It also feeds the
    ``{{chat_id}}`` template token. ``run_started_at`` bounds the check
    verdict a failed run carries to this run (a worker chat is reused).
    ``ending`` (``core.events.turn_ending.TurnEnding``) is the turn's typed
    ending when the engine stopped it: the callback names it and the next step.
    ``run_id`` names the run whose report this is and whose attached files
    the result names (``services/delegation/result_files``): read after the
    lane settled, never copied here.
    ``background_pending`` counts the background work still running when the
    run ended: the callback says its results are not in the report.
    ``cut_short`` is the run's own end before the worker's report (a
    ``turn_ending`` word the runner decides; a typed ending other than a
    Stop counts when it is empty): with no file, no ``Blocked on:`` line and
    no message a person wrote after the turn ended (``turn_end_cursor``, the
    worker chat's last row then) the result is flagged ``report_missing`` and
    its callback opens with what to do (``lanes.report_missing``).
    ``lane_chat_id`` names the lane's chat for a run that wrote nothing
    there (a follow-up that never started, a run cancelled before its round
    opened): the callback, the event and the notes name it, and nothing of
    the lane is collected. Every result names its chat one way or the other.
    ``wake`` False writes the result on the delegating chat and wakes
    nobody, whether or not that chat has a session (a cut round whose lane
    goes on with another).
    """
    from services.scheduler import run_end
    shape = run_end.shape_of(
        final_status, output_text, worker_chat_id=worker_chat_id, output_cursor=output_cursor,
        prompt_row_id=prompt_row_id, run_started_at=run_started_at, ending=ending,
        background_pending=background_pending, cut_short=cut_short,
        turn_end_cursor=turn_end_cursor, lane_chat_id=lane_chat_id, wake=wake)
    await run_end.send(run_id, shape=shape, output=output_text, prompt_text=prompt_text, task=task)


def _lane_until(run_id: str, chat_id: str) -> int:
    """The last row of the lane a report collects: a later run of the chat
    whose round opened (it went on at the lane gate's ceiling) starts after
    it, so the report never carries that round's rows; 0 for no bound.
    Synchronous: the DB executor."""
    from services.scheduler import run_recovery
    later = task_store.next_round_of_chat(chat_id, run_id)
    return run_recovery.start_cursor(later, chat_id) if later else 0


_TOKEN_RE = re.compile(r"\{\{(\w+)\}\}")


def _filled(template: str, words: dict[str, str]) -> str:
    """The callback's template with its tokens filled, in one pass: a report
    that quotes a token comes back as the worker wrote it."""
    return _TOKEN_RE.sub(lambda m: words.get(m[1], m[0]), template)


async def finish_report(owed, *, run_id: str, output: str = "", prompt_text: str = "",
                        collected=None) -> dict | None:
    """A send's body (``run_end.send``): the lane's settle and collection,
    the result's words, then its delivery (``_do_deliver``). ``collected``
    is called once the lane's collection is over (the report's hold goes
    back then). Answers the row the send's transaction left, None when it
    sent nothing."""
    from services.scheduler import run_end
    task, shape = owed.task, owed.shape
    status = shape.get("status") or run_status.FAILED
    # With nothing in memory (a send after a restart), the run's own row
    # before the shape's words: the row keeps more of the output.
    output = output or owed.row.get("output_text") or shape.get("words") or ""
    worker_chat_id = shape.get("worker_chat_id") or ""
    output_cursor = int(shape.get("output_cursor") or 0)
    prompt_row_id = int(shape.get("prompt_row_id") or 0)
    prompt_text = prompt_text or owed.row.get("prompt_text") or ""
    ending = run_end.ending_of(shape)
    # The template asks for the report alone, or for every message (a lane
    # delegated for its full trail, a callback set through the API).
    report_only = lanes.REPORT_TOKEN in owed.prompt and lanes.TRAIL_TOKEN not in owed.prompt
    left_out = 0
    try:
        if worker_chat_id:
            # Finalization is best-effort: a failure here must never strand
            # the delegating agent — fall through and deliver what the run
            # already collected.
            try:
                # A user interrupt DEFERS the callback instead of racing the
                # user: the worker serves them directly in its own chat, and
                # the orchestrator gets ONE callback when the lane goes
                # genuinely quiet — carrying the interjections AND the
                # worker's replies. Normal terminals keep the short settle
                # (fire-and-forget pays no latency).
                if status == run_status.USER_INTERRUPTED:
                    await lanes._await_lane_quiescence(
                        worker_chat_id,
                        ceiling_seconds=lanes.REPORT_SETTLE_CEILING_S,
                        settle_seconds=lanes.STOP_SETTLE_S,
                        immediate_quiet_ok=False,
                    )
                else:
                    await lanes._await_lane_quiescence(
                        worker_chat_id, ceiling_seconds=lanes.REPORT_SETTLE_CEILING_S,
                    )
                chat = await asyncio.to_thread(task_store.get_chat, worker_chat_id)
                # A run the engine ended (a typed ending) stays failed: the
                # abort flag it also stamps is for the next turn's context.
                if (chat and chat.get("last_turn_aborted")
                        and status != run_status.FAILED):
                    status = run_status.USER_INTERRUPTED
                until = await asyncio.to_thread(_lane_until, run_id, worker_chat_id)
                lane = await asyncio.to_thread(functools.partial(
                    lanes._collect_lane_output_since, worker_chat_id,
                    output_cursor, prompt_row_id, prompt_text, until,
                    report_only=report_only, finished=status == run_status.COMPLETED,
                ))
                if lane.text:
                    output, left_out = lane
            except Exception:
                logger.exception(
                    "Lane finalization failed for chat %s — "
                    "delivering the run's own collection", worker_chat_id[:8]
                )
    finally:
        if collected is not None:
            collected()
    # A worker that failed a check: the parent receives the
    # final failing result WITH the verdict, never an unchecked one.
    verdict = None
    if status == run_status.FAILED and worker_chat_id:
        try:
            from services.checks import evaluator as _checks
            verdict = await asyncio.to_thread(
                _checks.latest_failure, worker_chat_id, shape.get("run_started_at") or "")
        except psycopg.Error:
            logger.debug("delegate verdict lookup failed", exc_info=True)
    # The files the worker attached; a store error names none.
    files: list = []
    files_skipped: list = []
    files_note = ""
    if run_id:
        try:
            from services.delegation import result_files as _result_files
            from storage.pg import run_db as _run_db
            # The run's attach lock: a copy still in flight records first.
            async with _result_files.run_lock(run_id):
                files, files_skipped, files_note = await _run_db(_result_files.delivery_lists, run_id)
        except Exception:
            logger.exception("Result files lookup failed for run %s", run_id)
    # The chat a caller continues: the lane's, collected or only named.
    named = worker_chat_id or shape.get("lane_chat_id") or ""
    # A follow-up that never started has no last message to mistake for
    # its outcome: its ending's own note says what to do.
    cut = shape.get("cut_short") or (ending.reason if ending is not None
                                     and ending.reason != turn_ending.STOPPED
                                     and ending.detail != turn_ending.NOT_STARTED else "")
    turn_end_cursor = int(shape.get("turn_end_cursor") or 0)
    continued = False
    if cut and worker_chat_id and turn_end_cursor:
        try:
            continued = await asyncio.to_thread(
                lanes.user_rows_after, worker_chat_id, turn_end_cursor)
        except psycopg.Error:
            logger.debug("the lane's rows after the turn could not be read", exc_info=True)
    missing = lanes.report_missing(cut, status, output, files, files_skipped,
                                   continued=continued)
    # The line in place of what was left out is the agent's: the card, which
    # links to the lane's chat, shows the text without it.
    brought = f"{lanes.left_out_note(left_out, named)}\n\n{output}" if left_out else output or ""
    result_prompt = _filled(owed.prompt, {
        "report": brought, "output": brought, "task_id": task.id, "task_name": task.name,
        "status": status, "chat_id": named, "agent": task.agent})
    if verdict:
        result_prompt += (f"\n\n[Check {verdict['check']} did not pass after "
                          f"{verdict['round']} round(s): {verdict.get('summary') or ''}]")
    # Appended here, not a template token: task rows stored before this
    # carry the old template and get the note all the same.
    if ending is not None:
        result_prompt += f"\n\n[{ending.callback_note(named)}]"
    if files_note:
        result_prompt += f"\n\n{files_note}"
    background_pending = int(shape.get("background_pending") or 0)
    if background_pending:
        cont = (f'delegate(continue_id="{named}")' if named
                else "delegate(continue_id=…)")
        result_prompt += (f"\n\n[The worker's run ended with {background_pending} "
                          f"background job(s) still running; their results are not in "
                          f"this report. Continue the worker with {cont} to collect them.]")
    if missing:
        # First, before the template: the agent reads the worker's last
        # message as the outcome otherwise.
        result_prompt = (f"[{lanes.missing_report_note(cut, named)}]\n\n"
                         + result_prompt)
    logger.info("Task result delivery starting: task=%s, session=%s, chat=%s",
                task.id, (owed.session_id or '-')[:8], owed.chat_id or 'none')
    return await _do_deliver(
        owed.session_id, owed.agent, result_prompt, task,
        chat_id=owed.chat_id, wake=shape.get("wake", True) is not False,
        worker_chat_id=named,
        output_text=output,
        status=status,
        verdict=verdict,
        ending=ending,
        files=files,
        files_skipped=files_skipped,
        background_pending=background_pending,
        report_missing=missing,
        run_id=run_id,
    )


def _ending_fields(ending) -> dict:
    """The delegate_result event's typed ending fields (none without one)."""
    if ending is None:
        return {}
    return {"reason": ending.reason, "resets_at": ending.resets_at}


def _result_extras(verdict: dict | None, files: list | None,
                   files_skipped: list | None, *, background_pending: int = 0,
                   report_missing: bool = False) -> dict:
    """The delegate_result event's optional keys beyond the typed ending: a
    failed run's check verdict, the worker's attached files (both lists
    ride together once either has an entry), the background work still
    running, and ``report_missing`` for a result that ended without a report;
    each absent otherwise, so an older result keeps its shape. The same keys
    ride the notify payload, from which the dashboard socket's rung rebuilds
    the event (``ws/dashboard_server_events.result_event_from_notify``)."""
    out: dict = {"verdict": verdict} if verdict else {}
    if files or files_skipped:
        out["files"] = list(files or [])
        out["files_skipped"] = list(files_skipped or [])
    if background_pending:
        out["background_pending"] = background_pending
    if report_missing:
        out["report_missing"] = True
    return out


async def _do_deliver(session_id: str, agent: str, result_prompt: str, task: shared.TaskDefinition,
                      *, chat_id: str | None = None, output_text: str = "",
                      status: str = run_status.COMPLETED, verdict: dict | None = None,
                      ending=None, files: list | None = None,
                      files_skipped: list | None = None,
                      background_pending: int = 0,
                      report_missing: bool = False,
                      worker_chat_id: str = "", wake: bool = True,
                      run_id: str = "") -> dict | None:
    """Deliver ``run_id``'s owed result: its one transaction, then its wake
    from the store through the session-delivery ladder.

    The transaction (``db_tasks.report_sent``, one job on the delegating
    chat's writer lane, so the event row stays ahead of the answer's rows)
    takes the report from ``owed`` to ``sent`` (a second send writes
    nothing), writes the ``delegate_result`` event row with the run's id in
    its data and, when the result wakes the chat, its wake record with the
    run's id. What decides that no record is stored is read before it:
    ``wake`` False, a person ``wake_role`` refuses (one who no longer holds
    the agent, one below the editor tier on a Shared-only chat or as a
    lane's delegator on their own computer: ``identity.refused``), a lane
    whose person may not run it (``spender.round_spender``). The open page's
    frame goes out right after it. Then the sender claims that one record by
    its run id and hands it to the ladder as a stored wake goes (a claim
    that finds none sends nothing: another door took it); an undelivered
    wake, and one whose delivery is cancelled before a rung took it, goes
    back through ``put_back``. A result with a session and no chat is marked sent and
    goes to the ladder by its session: no row, no record.

    The routing itself (PTY, WS notify, pump, persistent, one-shot) lives in
    ``core.session.session_delivery.deliver_prompt``; this wrapper owns the
    DELEGATE semantics — the ``delegate_result`` event payload, the live-state
    badge, the ``task_result_prompt`` notify shape, and the echo persistence.
    The persistent/one-shot rungs are passed by name so they resolve through
    this module at call time (tests monkeypatch them here). ``worker_chat_id``
    rides the event for the card's link to the lane and nothing else.
    Answers the row the transaction left, None when it wrote nothing.
    """
    from core.config import spender
    from core.events import chat_writer
    from core.session.session_state import broadcast_chat_frame, mark_delegate_completed
    from storage.chat import db_chat_wakes
    from storage.pg import run_db

    if not chat_id and session_id:
        # A delegator named by its session alone: its card goes on the chat
        # that holds the session ("no row" only when none holds it).
        chat_id = ((await run_db(task_store.get_chat_by_session, session_id)) or {}).get("id") or None
    # Update live state immediately (for reconnect accuracy)
    if chat_id:
        mark_delegate_completed(chat_id, task.name, task_id=task.id, status=status)

    # Delegate event data shared across all paths. task_id is the stable
    # spawn↔result correlation key (the frontend keys the delegate block by it).
    # status (completed/failed/cancelled) drives the badge icon + lets the
    # frontend skip minting an empty bubble for a no-output terminal.
    # The bubble keeps the TAIL on overflow: output_text is the whole lane
    # narration and the worker's actual deliverable is its final message —
    # a head cut always amputates it. The result PROMPT to the parent agent
    # stays uncapped.
    output_preview = lanes._delegate_output_preview(output_text or "")
    fields = {
        "task_id": task.id,
        "task_name": task.name,
        "agent": task.agent,
        "output_text": output_preview,
        "status": status,
        **({"worker_chat_id": worker_chat_id} if worker_chat_id else {}),
        **_result_extras(verdict, files, files_skipped,
                         background_pending=background_pending,
                         report_missing=report_missing),
        **(_ending_fields(ending)),
        **({"run_id": run_id} if run_id else {}),
    }
    # The frame names the delegating chat, so a socket shows it on that
    # chat alone. The stored row needs no name: it is that chat's row.
    delegate_event = {"type": wire.DELEGATE_RESULT, **({"chat_id": chat_id} if chat_id else {}),
                      **fields}
    delegate_event_data = json.dumps(fields, default=str)

    # Resolve with the originating session's user + role so a user-pinned
    # remote target (or admin-default remote) is honored on the
    # persistent/one-shot rungs — a bare resolve would default to local and
    # miss a user override / break remote start.
    # The chat decides who wakes: a person's own chat as its owner, a
    # Shared-only chat as the person whose session delegated the work,
    # any other (a task or phone chat, none at all) by the worker's scope;
    # at most at the role the work keeps (``wake_role``).
    identity = await resolve_delivery_person(
        chat_id, session_id, task.created_by, task.scope, agent,
        cap=task.role_cap, run_id=run_id) if wake else None
    deliver_user_sub: str | None = (identity.person or None) if identity else None
    deliver_role = identity.role if identity else ""
    # A result that wakes nobody keeps the person whose session delegated
    # the work as its creator: it rides only their session or one of
    # nobody, and is stored as theirs (``chat_rebuild.takes_wake``).
    creator = ("" if deliver_user_sub or identity is None else
               await run_db(chat_rebuild.wake_creator, task.created_by or "", agent))

    why_not = ""
    if not wake:
        why_not = "it wakes nobody"
    elif identity is not None and identity.refused:
        why_not = f"{identity.person[:8]} no longer holds agent '{agent}'"
    elif chat_id:
        paid = await run_db(spender.round_spender, chat_id)
        if paid is not None and paid.refused:
            why_not = paid.refused

    if not chat_id:
        # A result with a session and no chat: no row, no record.
        sent = await run_db(task_store.report_sent, run_id)
        if sent is None:
            logger.info("Task result of run %s was sent already: task=%s", run_id, task.name)
            return None
        if why_not:
            logger.info("Task result kept nowhere: %s: session=%s, task=%s",
                        why_not, (session_id or '-')[:8], task.name)
            return sent
    else:
        record = None if why_not else db_chat_wakes.new_record(
            result_prompt, person=deliver_user_sub or "", role=deliver_role, by=creator,
            cap=task.role_cap, run_id=run_id)
        sent = await chat_writer.submit(chat_id, functools.partial(
            task_store.report_sent, run_id, chat_id=chat_id, event_data=delegate_event_data,
            record=record), label="delegate_result")
        if sent is None:
            logger.info("Task result of run %s was sent already: chat=%s, task=%s",
                        run_id, chat_id[:8], task.name)
            return None
        # The open page's card, whoever delivers the wake, also for a card
        # that wakes nobody.
        broadcast_chat_frame(chat_id, delegate_event)
        if why_not or not sent.get("stored"):
            logger.info("Task result kept as an event only: %s: chat=%s, task=%s",
                        why_not or "its record was not stored", chat_id[:8], task.name)
            return sent
        # A wake is new work for a pause: its record stays stored, for a
        # turn once the agent runs again, and rides no live session.
        if refused := work_gate.refusal(agent, wake=True):
            logger.info("Task result's wake kept stored: %s: chat=%s, task=%s",
                        refused, chat_id[:8], task.name)
            return sent
        # Its own record alone (a chat holds one record of a run); the
        # others stay stored, in order.
        claimed = await run_db(task_store.claim_pending_wake_records, chat_id,
                               take=lambda r: r.get("run_id") == run_id)
        if not claimed:
            # Another door took it first (a warm-up, a terminal's start, a
            # sweep): that door delivers it.
            logger.info("Task result's wake was taken by another door: chat=%s, task=%s",
                        chat_id[:8], task.name)
            return sent
        record = claimed[0]
    await _wake_with(record if chat_id else None, session_id, agent, result_prompt, task,
                     chat_id=chat_id or "", person=deliver_user_sub, role=deliver_role, by=creator,
                     target_chat=identity.chat if identity else None,
                     delegate_event=delegate_event, run_id=run_id)
    return sent


REFUSED_TITLE = "A result waits in a chat"


def _engine_refused(outcome: "DeliveryOutcome", chat_id: str) -> str:
    """Why the engine refused the wake's turn before it answered anything,
    as the rung that ran it handed back (``DeliveryOutcome.refusal``: at the
    account's usage limit, or at its sign-in): the wake was not taken up.
    "" when it was."""
    return outcome.refusal if chat_id else ""


#: The line a wake kept after a refusal carries for the agent: the engine
#: keeps a turn it refused in its own history, so the agent may read it twice.
SECOND_COPY = ("This result may already be above in this conversation. If it is, this is a second copy: "
               "do not act on it again.")


def _second_copy(prompt: str) -> str:
    """``prompt`` with the second copy's line above it, once."""
    return prompt if prompt.startswith(SECOND_COPY) else f"{SECOND_COPY}\n\n{prompt}"


async def keep_refused_turn(chat_id: str, records: list[dict], *, why: str, typed: bool) -> None:
    """A page's turn the engine refused before it answered anything: the
    wakes it carried go back as any refused wake does (``_keep_refused``),
    told only for a turn nobody typed (a typed turn shows its person the
    card), and the notes it took go back as they were."""
    from storage.chat.db_chats import WAKE_NOTE
    from storage.pg import run_db
    chat = await run_db(task_store.get_chat, chat_id)
    if not chat:
        return
    notes = [r for r in records if r.get("kind") == WAKE_NOTE]
    wakes = [r for r in records if r.get("kind") != WAKE_NOTE]
    if notes:
        await run_db(task_store.put_back, chat_id, notes)
    if wakes:
        first = wakes[0]
        await _keep_refused(chat, wakes, agent=chat.get("agent") or "", person=first.get("person") or None,
                            role=first.get("role") or "", by=first.get("by") or "",
                            cap=first.get("cap") or "", why=why, tell=not typed)


async def keep_unanswered(chat_id: str, records: list[dict], *, stopped: bool = False) -> bool:
    """A turn that went out and ended before it answered anything (lost,
    failed at once, stopped, a frame the computer did not answer): the
    engine may hold its prompt, so the wakes it carried go back with the
    second copy's line and one try more, as a refused wake's, marked with
    the time (``db_chat_wakes.UNANSWERED``), so the retry ends at its third
    and nobody is told. ``stopped``: its person pressed Stop, so its tries
    are spent and only a message in that chat offers it
    (``held_after_refusal``). The notes go back as they were. True when one
    was stored."""
    from storage.chat import db_chat_wakes
    from storage.chat.db_chats import WAKE_NOTE
    from storage.pg import run_db
    at = datetime.now(timezone.utc).isoformat()
    notes = [r for r in records if r.get("kind") == WAKE_NOTE]
    wakes = []
    for r in records:
        if r.get("kind") == WAKE_NOTE:
            continue
        tries = int(r.get("tries") or 0) + 1
        wakes.append({**r, "prompt": _second_copy(r["prompt"]), db_chat_wakes.UNANSWERED: at,
                      "tries": max(tries, WAKE_RETRY_TRIES) if stopped else tries})
    stored = bool(notes) and bool(await run_db(task_store.put_back, chat_id, notes))
    if wakes:
        stored = await _store_undelivered_wakes(chat_id, [w["prompt"] for w in wakes], records=wakes,
                                                offered=False) or stored
    return stored


async def _keep_refused(chat: dict, records: list[dict], *, agent: str, person: str | None,
                        role: str, by: str, cap: str, why: str, tell: bool = True) -> None:
    """The engine refused the turn of ``records`` (``why``: at its usage
    limit, or the AI provider refused its sign-in): each
    goes back with one try more and the time of the refusal
    (``db_chat_wakes.REFUSED``), whichever door offered it, and the chat is
    not noted, so no pump's end offers it again. No door but its person's
    own turn offers it for five minutes, nor at all once its tries ran out
    (``held_after_refusal``). The chat's person is told when no refused
    record waited there yet: the mark rides the records, so a restart tells
    nobody again. The engine keeps the refused turn in its own history, so
    each prompt goes back with the line that it may be a second copy
    (``SECOND_COPY``)."""
    from storage.chat import db_chat_wakes
    from storage.pg import run_db
    chat_id = chat.get("id") or ""
    told = (any(r.get(db_chat_wakes.REFUSED) for r in records)
            or await run_db(db_chat_wakes.refused_waits, chat_id))
    at = datetime.now(timezone.utc).isoformat()
    back = [{**r, "prompt": _second_copy(r["prompt"]), "tries": int(r.get("tries") or 0) + 1,
             db_chat_wakes.REFUSED: at} for r in records]
    if await _store_undelivered_wakes(chat_id, [r["prompt"] for r in records], person=person or "",
                                      role=role, by=by, cap=cap, records=back, offered=False) and not told and tell:
        await _tell_refused(agent, chat, person, why)


#: What the person is told when a wake there waits, by why the engine
#: refused its turn: the agent named as the dashboard names it.
_REFUSED_WORDS = {
    turn_ending.LIMIT: ("{label} could not take up a result in a chat because its AI account reached its "
                        "usage limit. The result stays in the chat and is offered again a few minutes later. "
                        "Your next message in that chat takes it up too."),
    turn_ending.REFUSED_SIGN_IN: ("{label} could not read a result in a chat. The AI provider refused the "
                                  "sign-in of the account that chat uses. The result is kept. Sign in again "
                                  "in AI Engines, or ask your admin if the account is shared. Your next "
                                  "message in that chat takes the result up."),
}


async def _tell_refused(agent: str, chat: dict | None, person: str | None, why: str) -> None:
    """The chat's person (the wake's, else its owner) is told that a wake
    there waits, in the words of why the engine refused it; a chat no person
    owns tells nobody."""
    chat_id = (chat or {}).get("id") or ""
    if not chat_id:
        return
    owner = (chat or {}).get("user_sub") or ""
    who = person or ("" if is_synthetic_owner(owner) else owner)
    if not who:
        return
    from services.notifications import notification_manager
    label = await asyncio.to_thread(notification_manager.agent_label, agent)
    await notification_manager.fire_notification(
        REFUSED_TITLE,
        _REFUSED_WORDS.get(why, _REFUSED_WORDS[turn_ending.LIMIT]).format(label=label),
        severity="warning", scope="user", target=who, source="delegation",
        agent_slug=agent, chat_id=chat_id,
    )


async def _wake_with(record: dict | None, session_id: str, agent: str, result_prompt: str,
                     task: shared.TaskDefinition, *, chat_id: str, person: str | None, role: str,
                     by: str, target_chat: dict | None, delegate_event: dict,
                     run_id: str) -> None:
    """The ladder for a claimed record (or, with no chat, the result by its
    session). An undelivered wake goes back as it was; so does one whose
    delivery is cancelled before a rung took it. One whose turn the engine
    refused at its usage limit goes back marked (``_keep_refused``). A wake that
    runs as nobody below the editor tier (its maker was lowered) starts no
    session and rides a live process only, as the sweep's does
    (``_redeliver_group``): undelivered, it stays only for its maker's next
    turn on a judged chat."""
    from storage.pg import run_db
    took: list[bool] = []
    token = _rung_took.set(took)
    carrying = _carrying.set({"records": [record] if record is not None else []})
    try:
        await _offer_wake(record, session_id, agent, result_prompt, task, chat_id=chat_id, person=person,
                          role=role, by=by, target_chat=target_chat, delegate_event=delegate_event,
                          run_id=run_id)
    except asyncio.CancelledError:
        if record is not None and not took:
            # Cancelled from its hand-over until a rung or the hook took it
            # (its first reads, a start's slot wait): the record goes back
            # for the chat's next door, once.
            await asyncio.shield(run_db(task_store.put_back, chat_id, [record]))
        raise
    finally:
        _rung_took.reset(token)
        _carrying.reset(carrying)


async def _offer_wake(record: dict | None, session_id: str, agent: str, result_prompt: str,
                      task: shared.TaskDefinition, *, chat_id: str, person: str | None, role: str,
                      by: str, target_chat: dict | None, delegate_event: dict,
                      run_id: str) -> None:
    """The offer of ``_wake_with``, inside its take's frame."""
    from core.events import chat_writer
    from storage.pg import run_db
    prompt = (record or {}).get("prompt") or result_prompt
    spawns = bool(person) or roles.can_edit(role)
    chat_row = target_chat or {"id": chat_id, "agent": agent}
    keep = spawns or bool(chat_id and await run_db(_kept_for_creator, chat_row, by))

    async def _on_outcome(outcome: "DeliveryOutcome") -> None:
        # From here the hook settles the wake, whatever cancels the
        # delivery: taken by a rung, kept, stored again or dropped, once.
        _took()
        await asyncio.shield(_settle(outcome))

    async def _settle(outcome: "DeliveryOutcome") -> None:
        refused = _engine_refused(outcome, chat_id)
        if refused:
            logger.info("Task result's wake refused by the engine (%s): chat=%s, task=%s",
                        refused, chat_id[:8], task.name)
        # Every rung failed: the record goes back on the chat, as it was;
        # the next warmup/turn claims and injects it so the orchestrator
        # continues then (a manual re-warm included). Here, not after the
        # ladder, so the hand-back of a result queued on a terminal that
        # closed first stores it too.
        unanswered = outcome.unanswered and not refused
        if (outcome.path == "none" or refused or unanswered) and chat_id and record is not None:
            if (await run_db(wake_role, record, chat_row)).refused:
                logger.info(
                    "Delegate wake not stored: %s no longer holds "
                    "agent '%s': chat=%s, task=%s", (person or "-")[:8], agent, chat_id[:8], task.name)
                return
            if not keep:
                logger.info(
                    "Delegate wake not stored: no live process took it and none may start "
                    "below the editor tier: chat=%s, task=%s", chat_id[:8], task.name)
                return
            if refused:
                await _keep_refused(chat_row, [record], agent=agent, person=person, role=role,
                                    by=by, cap=task.role_cap, why=refused)
            elif unanswered:
                await keep_unanswered(chat_id, [record], stopped=outcome.stopped)
            elif await _store_undelivered_wakes(chat_id, [prompt], person=person or "", role=role,
                                                by=by, cap=task.role_cap, records=[record]):
                logger.info(
                    "Delegate wake undeliverable: stored for replay on next "
                    "warmup: chat=%s, task=%s", chat_id[:8], task.name
                )
        # Only the assistant echo (the LLM's reaction to the result) needs
        # a real response. A failed --resume (dead session) returns None
        # and must NOT be saved as the assistant message; a pump-driven echo
        # turn returns "" — the pump persisted the turn itself. Runs via the
        # ladder's on_outcome hook so a PTY close-handback's late
        # persistent/one-shot echo is saved identically.
        if not outcome.response:
            return
        if outcome.chat_id:
            # On the chat's lane, behind the event row, off the loop.
            await chat_writer.submit(
                outcome.chat_id,
                functools.partial(task_store.add_chat_message, outcome.chat_id,
                                  "assistant", outcome.response),
                label="delegate_echo",
            )
            logger.info("Task result echo saved to chat DB: chat=%s, task=%s", outcome.chat_id[:8], task.name)
        else:
            from core.session import session_state as _state_mod
            _state_mod._save_pending_result(outcome.session_id, outcome.response)
            logger.info("Task result echo saved as pending: session=%s, task=%s", outcome.session_id[:8], task.name)

    # A person's own chat wakes as the chat, any other as nobody's.
    woken = await run_db(chat_rebuild.wake_build, target_chat, person, role)
    notify_payload = {
        "type": wire.NOTIFY_TASK_RESULT_PROMPT,
        # Originating (delegating) chat/session so the dashboard handler
        # runs the synthesis turn on THIS chat, not whatever the socket
        # happens to be viewing. The ladder overwrites session_id/chat_id
        # with the resolved anchors.
        "session_id": session_id,
        "chat_id": chat_id or None,
        "task_id": task.id,
        "task_name": task.name,
        "result_prompt": prompt,
        "delegate_agent": task.agent,
        **{k: v for k, v in delegate_event.items() if k not in _NOTE_SETS_ITSELF},
        **({"record": record} if record is not None else {}),
    }
    try:
        outcome = await chat_rebuild.rebuild_and_resume(
            chat_id, prompt,
            source="delegate_result",
            session_id=session_id,
            agent=agent,
            person=person,
            role=role,
            mode=woken.mode, kind=woken.kind, build=woken.build,
            notify_payload=notify_payload,
            pump_event=delegate_event,
            on_outcome=_on_outcome,
            spawns=spawns,
            by=by,
            cap=task.role_cap,
            records=[record] if record is not None else None,
        )
    except Exception:
        # A rung that raises (a broken spawn, a config or DB error) never
        # reaches the ladder's hook: the wake is stored the way the hook
        # stores an undelivered one (the standing re-check included).
        logger.exception("Task result delivery raised: session=%s, task=%s",
                         (session_id or '-')[:8], task.id)
        from core.session.session_delivery import DeliveryOutcome
        outcome = DeliveryOutcome("none", chat_id=chat_id, session_id=session_id)
        await _on_outcome(outcome)
    logger.info("Task result of run %s delivered via %s: session=%s, task=%s", run_id,
                outcome.path, outcome.session_id[:8] if outcome.session_id else '-', task.name)


#: How old a stored wake is before the reaper's tick offers it again, and
#: how many failed tries of the tick each record gets.
WAKE_RETRY_AFTER_S = 300.0
WAKE_RETRY_TRIES = 3
#: When the tick last offered each chat (``time.monotonic``), for its
#: spacing: kept in memory, so a restart's first tick may offer at once.
_offered_at: dict[str, float] = {}


def _retry_before() -> str:
    """The ISO time ``WAKE_RETRY_AFTER_S`` ago."""
    return datetime.fromtimestamp(time.time() - WAKE_RETRY_AFTER_S, timezone.utc).isoformat()


def held_after_refusal(record: dict) -> bool:
    """The engine refused the record's turn, or its turn ended before it
    answered, less than ``WAKE_RETRY_AFTER_S`` ago, or it has no try left
    after one: no door but a message in its chat offers it now
    (``db_chat_wakes.refusal_holds``)."""
    from storage.chat import db_chat_wakes
    return db_chat_wakes.refusal_holds(record, _retry_before(), WAKE_RETRY_TRIES)


async def retry_stored_wakes() -> int:
    """The reaper's tick: a stored wake waits a bounded time. The chats
    holding a wake stored five minutes ago with tries left are offered to
    the sweep (``redeliver_pending_wakes``, its gate of four at once), but
    none while the platform holds new work, stops or starts, no chat a turn
    runs or starts on (``turn_holder.live``), and no chat sooner than five
    minutes after the tick last offered it: a record no rung may take (one
    kept for its person's next turn) keeps its count and stays due, and is
    claimed and put back once in five minutes, not at every tick. A try
    counts only when a rung was tried and failed, and only this tick's: a
    restart's sweep or a machine's reconnect counts none. A turn the engine
    refused counts one at every door, and its record is due five minutes
    after the refusal (``held_after_refusal``). A chat whose
    computer is away (``away_day.chat_away``) is not offered, so it starts
    nothing and spends no try: the machine's return within its day offers
    it (``redeliver_pending_wakes(machine_id)``), and past its day its
    wakes wait for the person's next message there (``_at_reachable_places``).
    A record past its tries waits for the chat's next door, and rides along
    with a due one of its chat; one the engine refused waits for its
    person's next message. The tick marks first each machine that is away
    (``away_day.mark_away``)."""
    from core.session import turn_holder
    from services.remote import away_day
    try:
        await asyncio.to_thread(away_day.mark_away)
    except Exception:
        # The marks wait for the next tick: the retry still asks each chat's place.
        logger.exception("The away machines' marks were not written")
    if drain.holding() or drain.stopping() or drain.starting():
        return 0
    rows = await asyncio.to_thread(task_store.list_chats_with_due_wakes, _retry_before(),
                                   WAKE_RETRY_TRIES)
    now = time.monotonic()
    for chat_id, at in list(_offered_at.items()):
        if now - at >= WAKE_RETRY_AFTER_S:
            del _offered_at[chat_id]
    chats = [c for c in rows if c["id"] not in _offered_at and turn_holder.live(c) is None]
    chats = await asyncio.to_thread(_at_reachable_places, chats) if chats else chats
    if not chats:
        return 0
    for c in chats:
        _offered_at[c["id"]] = now
    return await redeliver_pending_wakes(chats=chats, counts_tries=True)


def _at_reachable_places(chats: list[dict]) -> list[dict]:
    """The chats whose place can take a start now: the platform's, or a
    machine that is there (``away_day.chat_away``). A chat whose computer is
    away past its day keeps its wakes for the person's next message there
    (``task_store.keep_past_day``). Synchronous: off the loop."""
    from services.remote import away_day
    out = []
    for chat in chats:
        gone = away_day.chat_away(chat)
        if gone is None:
            out.append(chat)
        elif gone.past():
            task_store.keep_past_day(chat["id"])
    return out


async def keep_past_day(machine_id: str, session_ids: list[str] | tuple[str, ...] = ()) -> int:
    """The machine came back after its day: the wakes stored on its chats
    (pinned there, or running one of ``session_ids``) are not offered. Each
    stays stored and rides the person's next message there. Returns how
    many were kept so."""
    from storage.pg import run_db
    rows = await asyncio.to_thread(task_store.list_chats_with_pending_wakes, machine_id, session_ids)
    kept = 0
    for chat in rows:
        kept += await run_db(task_store.keep_past_day, chat["id"])
    if kept:
        logger.info("Wake redelivery: machine %s came back after its day: %d wake(s) wait for "
                    "a person's message", placement.log_id(machine_id), kept)
    return kept


async def redeliver_pending_wakes(machine_id: str | None = None,
                                  session_ids: list[str] | tuple[str, ...] = (), *,
                                  chats: list[dict] | None = None,
                                  counts_tries: bool = False) -> int:
    """Redeliver delegate wakes parked on chats (stored when every delivery
    rung failed — typically the proxy restarted inside the delivery window).

    Startup runs it once after boot settles; every satellite reconnect runs it
    scoped to that machine's chats, pinned there or running one of
    ``session_ids`` (an idle satellite chat's wake can only deliver once its
    machine is back). Per-chat claims are atomic, so a
    concurrent warmup/turn claim wins cleanly and this pass no-ops for that
    chat. Every door asks the chat's computer first (``_redeliver_chat``).
    A chat whose session is parked for Mode C re-adopt is skipped —
    the reconnect pass retries it after the adopt settles. Failed deliveries
    re-persist the original wakes (same caller-side contract as
    ``_deliver_task_result``). Chats are delivered ``_SWEEP_CONCURRENCY`` at a
    time. ``chats``: the chats to offer, as the list reads them (the bounded
    retry's); ``counts_tries``: a group a rung tried and failed goes back
    with one try more. Returns the number of chats woken."""
    rows = chats if chats is not None else await asyncio.to_thread(
        task_store.list_chats_with_pending_wakes, machine_id, session_ids,
    )
    gate = asyncio.Semaphore(_SWEEP_CONCURRENCY)

    async def _one(chat: dict) -> bool:
        async with gate:
            return await _redeliver_chat(chat, counts_tries=counts_tries)

    results = await asyncio.gather(*(_one(chat) for chat in rows), return_exceptions=True)
    woken = 0
    for chat, result in zip(rows, results, strict=False):
        if isinstance(result, BaseException):
            logger.error("Wake redelivery: chat %s failed", chat["id"][:8], exc_info=result)
        elif result:
            woken += 1
    return woken


async def _redeliver_chat(chat: dict, *, counts_tries: bool = False) -> bool:
    """One chat of the wake sweep; True when a rung woke it. The claimed
    wakes go in groups, one per person and role they were stored for, one
    group after another (a person's own chat: all as its owner; a chat the
    agent works in as itself: all as its round is, ``_sweep_identity``). A
    note (``WAKE_NOTE``) stays stored for the chat's next typed message, and
    so does a wake past its day (``PAST_DAY``) and one the engine refused
    (``held_after_refusal``). A chat whose computer is away
    (``away_day.chat_away``) is not offered: within its day the machine's
    return offers it, and past its day its wakes are kept so. Nor is a chat
    of an agent paused on a hosted install's plan (``work_gate``, a wake):
    its wakes stay stored, for a turn once the agent runs again."""
    from core.events.stream_pump import note_stored_wake
    from services.remote import away_day
    from services.scheduler import run_recovery
    from storage.pg import run_db
    chat_id = chat["id"]
    if work_gate.refusal(chat.get("agent") or "", wake=True):
        return False
    gone = await run_db(away_day.chat_away, chat)
    if gone is not None:
        if gone.past():
            await run_db(task_store.keep_past_day, chat_id)
        return False
    if (chat.get("session_id") or "") in run_recovery._parked:
        note_stored_wake(chat_id)  # its wakes wait for the session's return
        return False
    # A chat whose cut turn the continue pass has not settled is the pass's:
    # a wake that started a session there first would take the turn's place.
    from storage.chat import cut_records
    if await run_db(cut_records.unsettled_of, chat_id) is not None:
        note_stored_wake(chat_id)  # its wakes wait for the pass to settle
        return False
    agent = chat.get("agent") or ""
    owner = chat.get("user_sub") or ""
    lane = await run_db(_lane_round_person, chat) is not None
    personal = not lane and bool(owner) and not is_synthetic_owner(owner)
    if personal:
        # Checked before the claim, so a failed read leaves the wakes stored.
        if await run_db(_standing_of, owner, agent) == roles.NO_ACCESS:
            dropped = await run_db(functools.partial(
                task_store.claim_pending_delegate_wake, chat_id, notes=True))
            logger.info(
                "Wake redelivery: chat %s dropped %d wake(s): its owner no longer "
                "holds agent '%s'", chat_id[:8], len(dropped), agent,
            )
            return False
    records = await run_db(functools.partial(
        task_store.claim_pending_wake_records, chat_id,
        take=lambda r: not task_store.past_its_day(r) and not held_after_refusal(r)))
    # Grouped as records: each keeps its run, ``since`` and tries. A run's
    # record runs at a role read now (``wake_role``), never the one it
    # stored, so its stored role parts no group.
    groups: dict[tuple[str, str, str, str, bool], list[dict]] = {}
    for rec in records:
        cap = rec.get("cap") or ""
        ran = bool(rec.get("run_id"))
        key = ((owner, "", "", cap, False) if personal else ("", "", "", cap, False) if lane
               else (rec["person"], "" if ran else rec["role"], rec["by"], cap, ran))
        groups.setdefault(key, []).append(rec)
    woken = False
    items = list(groups.items())
    for n, ((person, role, by, cap, _ran), group) in enumerate(items):
        try:
            woken = await _redeliver_group(chat, group, person=person, role=role,
                                           by=by, cap=cap, counts_tries=counts_tries) or woken
        except asyncio.CancelledError:
            # The group in flight is its own to put back; the groups never
            # handed to it go back here, as they were.
            rest = [rec for _key, later in items[n + 1:] for rec in later]
            if rest:
                await asyncio.shield(run_db(task_store.put_back, chat_id, rest))
            raise
        except Exception:
            # One group's broken spawn (bad config, dead layer) must neither
            # kill the sweep nor eat the CLAIMED wakes: re-persist and move
            # on (a corrupt user config.toml fails the oneshot).
            logger.exception(
                "Wake redelivery: chat %s delivery raised, re-storing %d wake(s)",
                chat_id[:8], len(group),
            )
            await run_db(task_store.put_back, chat_id, group)
            note_stored_wake(chat_id)
    return woken


def _sweep_identity(chat: dict, record: dict) -> WakeRole:
    """Who one group of stored wakes runs as (``record``: the group's first,
    whose person, creator, cap and run the group shares): ``wake_role``,
    after the payer's gate. A lane whose person cannot run it any more is
    refused: no start is ever made for it, so its wakes are dropped.
    Synchronous: call it on the DB executor."""
    from core.config import spender
    paid = spender.round_spender(chat.get("id") or "")
    if paid is not None and paid.refused:
        return WakeRole("", "", False, True)
    return wake_role(record, chat)


def _kept_for_creator(chat: dict, by: str) -> bool:
    """Whether a wake that names nobody and can start nothing stays stored
    for its creator's next turn: on a judged chat, while its creator may
    still write there (the editor tier, an admin anywhere). A wake with no
    creator is the agent's own work, which no person's turn carries.
    Synchronous: the DB executor."""
    from auth.providers import acting_role_of
    from core.session.visibility import judged
    agent = chat.get("agent") or ""
    creator = chat_rebuild.wake_creator(by, agent)
    return bool(creator) and judged(chat) and roles.can_edit(acting_role_of(creator, agent))


async def _redeliver_group(chat: dict, records: list[dict], *, person: str, role: str,
                           by: str, cap: str = "", counts_tries: bool = False) -> bool:
    """Deliver one group of claimed wake records; True when a rung woke the
    chat. Undelivered, the records go back as they were (``put_back``).
    A wake that runs as nobody below the editor tier can start no session
    (it would run from the agent's own state, which the start floor
    refuses), so it rides a live process only: undelivered, it stays for its
    creator's next turn on a judged chat (``chat_rebuild.takes_wake``) and is
    dropped elsewhere, the agent's own work with no creator included."""
    from storage.pg import run_db
    took: list[bool] = []
    token = _rung_took.set(took)
    carrying = _carrying.set({"records": list(records)})
    try:
        return await _offer_group(chat, records, person=person, role=role, by=by, cap=cap,
                                  counts_tries=counts_tries)
    except asyncio.CancelledError:
        if not took:
            # Cancelled from its hand-over until a rung or the hook took it
            # (its first reads, a start's slot wait, the platform's stop):
            # its records go back as they were, once.
            await asyncio.shield(run_db(task_store.put_back, chat["id"], records))
        raise
    finally:
        _rung_took.reset(token)
        _carrying.reset(carrying)


async def _offer_group(chat: dict, records: list[dict], *, person: str, role: str,
                        by: str, cap: str = "", counts_tries: bool = False) -> bool:
    """The offer of ``_redeliver_group``, inside its take's frame."""
    from storage.pg import run_db

    chat_id = chat["id"]
    agent = chat.get("agent") or ""
    prompts = [r["prompt"] for r in records]
    group = {**(records[0] if records else {}), "person": person, "role": role, "by": by, "cap": cap}
    wake = await run_db(_sweep_identity, chat, group)
    user_sub, deliver_role, shared = wake.person or None, wake.role, wake.shared
    if wake.refused:
        logger.info(
            "Wake redelivery: chat %s dropped %d wake(s): %s no longer holds agent '%s'%s",
            chat_id[:8], len(prompts), (user_sub or "-")[:8], agent,
            " at the editor tier" if shared else "",
        )
        return False
    spawns = user_sub is not None or roles.can_edit(deliver_role)
    # Kept for a person's next turn only on a shared chat of an agent that is
    # Shared-only now: the chat of an agent that left the mode takes no such
    # turn, so the wake is dropped there as the continuation fire drops it.
    keep = spawns or await run_db(_kept_for_creator, chat, by)
    refusals: list[bool] = []

    async def _on_outcome(outcome: "DeliveryOutcome") -> None:
        # From here the hook settles the group, whatever cancels the sweep:
        # taken by a rung, kept, stored again or dropped, once.
        _took()
        await asyncio.shield(_settle(outcome))

    async def _settle(outcome: "DeliveryOutcome") -> None:
        # Same contract as _do_deliver's hook: every rung failed, or the
        # engine refused the turn → re-store the original wakes; pump-driven
        # turns return "" (already persisted); dead resumes return None.
        refused = _engine_refused(outcome, chat_id)
        if refused:
            refusals.append(True)
            logger.info("Wake redelivery: chat %s: the engine refused the turn (%s, %d wake(s))",
                        chat_id[:8], refused, len(prompts))
        unanswered = outcome.unanswered and not refused
        if outcome.path == "none" or refused or unanswered:
            if user_sub and (await run_db(wake_role, group, chat)).refused:
                return
            if not keep:
                logger.info(
                    "Wake redelivery: chat %s dropped %d wake(s): no live process took "
                    "them and none may start below the editor tier", chat_id[:8], len(prompts),
                )
                return
            if refused:
                await _keep_refused(chat, records, agent=agent, person=user_sub, role=role,
                                    by=by, cap=cap, why=refused)
            elif unanswered:
                await keep_unanswered(chat_id, records, stopped=outcome.stopped)
            else:
                # The bounded retry's failed try counts, when a rung was tried.
                back = ([{**r, "tries": int(r.get("tries") or 0) + 1} for r in records]
                        if counts_tries and outcome.tried else records)
                await _store_undelivered_wakes(chat_id, prompts, person=person, role=role, by=by,
                                               cap=cap, records=back)
        if outcome.response and outcome.chat_id:
            from core.events import chat_writer
            await chat_writer.submit(
                outcome.chat_id,
                functools.partial(task_store.add_chat_message, outcome.chat_id,
                                  "assistant", outcome.response),
                label="delegate_echo",
            )

    woken = await run_db(chat_rebuild.wake_build, chat, user_sub, deliver_role)
    outcome = await chat_rebuild.rebuild_and_resume(
        chat_id, "\n\n".join(prompts),
        source="delegate_result_replay",
        session_id=chat.get("session_id") or "",
        agent=agent,
        person=user_sub,
        role=deliver_role,
        mode=woken.mode, kind=woken.kind, build=woken.build,
        spawns=spawns,
        on_outcome=_on_outcome,
        by=by,
        cap=cap,
        records=records,
    )
    if outcome.path == "none" or refusals:
        logger.info(
            "Wake redelivery: chat %s undeliverable (%d wake(s))", chat_id[:8], len(prompts),
        )
        return False
    logger.info(
        "Wake redelivery: chat %s woken via %s (%d wake(s))",
        chat_id[:8], outcome.path, len(prompts),
    )
    return True


# ---------------------------------------------------------------------------
# A tool's job's result (services/tool_jobs)
# ---------------------------------------------------------------------------

def job_wake_record(person: str, by: str, cap: str) -> dict:
    """The record a tool job's wake or note is stored with: its person, the
    role a wake of no person keeps (the job's cap), its maker and its cap.
    ``delivery_identity.wake_role`` reads it at delivery, and a Docker tool's
    job's file save reads it at the save (``tool_jobs.jobs.wake_context``)."""
    return {"person": person, "role": "" if person else cap, "by": by, "cap": cap}


async def store_job_result(chat_id: str, text: str, *, person: str, by: str, cap: str,
                           wake: bool, offer: bool = True) -> bool:
    """A tool job's result on its chat (``services/tool_jobs``). ``wake``: a
    wake at the job's cap (a person's wake runs at their role now, never above
    it; one of no person at the cap), stored before any offer, and its offer
    spawned, so the job's own end never waits behind a session's start.
    Otherwise a note that rides the chat's next typed message and starts no
    turn. ``offer`` False (the boot): stored alone, the boot's redelivery
    offers it after the settle. True when stored."""
    from core import background
    from storage.pg import run_db
    record = job_wake_record(person, by, cap)
    if not wake:
        return bool(await run_db(functools.partial(
            task_store.append_pending_delegate_wake, chat_id, text, note=True, **record)))
    stored = await _store_undelivered_wakes(chat_id, [text], offered=offer, **record)
    if stored and offer:
        background.spawn(_offer_stored(chat_id), name=chat_id[:8], owner="tool-job-wake")
    return stored


async def _offer_stored(chat_id: str) -> None:
    """The wake sweep's offer for one chat, at once."""
    from storage.pg import run_db
    chat = await run_db(task_store.get_chat, chat_id)
    if chat:
        await _redeliver_chat(chat)

"""Scheduled fires: same-tick spawn spacing and the self-continuation fire
(coalescing cursors included).

One piece of the task scheduler; ``services/scheduler/scheduler.py`` is the
facade that assembles them and holds the registry API. Every ``core.*`` and
service import stays function-local so the standalone scheduler can import
this package without the platform.
"""

import asyncio
import collections
import functools
import json
import logging
import random
from datetime import datetime, timezone

import psycopg

import config
from auth import roles
from core import background, work_gate
from services.scheduler import delivery, shared
from services.scheduler.delivery_identity import resolve_delivery_person, wake_role
from storage import database as task_store
from ws import wire_events as wire

logger = logging.getLogger("otodock.scheduler")


# Continuation coalescing: chat_id → the id of the newest wake's own row. A
# recurring wake is SKIPPED while no row follows it: the previous wake is still
# unprocessed in the chat (queued behind a turn or a gate, or stored for the
# chat's next turn), and stacking wake prompts would burn turns on stale pings.
# The wake's own row, never the chat's last row after the delivery: a rung that
# runs the wake's turn before it returns (an idle or a dead session, a closed
# terminal warmed again) has written the turn's rows by then, and an idle chat
# then wrote nothing after them for as long as nobody typed. A one-shot wake is
# never skipped. In-memory only: a restart forgets the cursor, worst case one
# extra wake (documented).
_continuation_cursors: dict[str, int] = {}
# Consecutive coalesce-skips per continuation task id. A recurring continuation
# bounded only by max_runs on a permanently-dead chat never increments
# run_count (skips return early), so the row would outlive its bound until
# manual delete. From the 3rd consecutive skip onward each skip counts toward
# max_runs; the first two stay free so a slow live turn never burns runs.
# In-memory like the cursors — a restart just restarts the grace window.
_continuation_skip_counts: dict[str, int] = {}
_SKIP_AGING_GRACE = 2
# The recurring continuations whose last fire was kept for its person
# (``chat_rebuild.KEPT``): a fire while that wake waits joins it, unaged.
# In memory on purpose: a stored wake names no task, so after a restart a
# kept fire may fire again beside its copy.
_continuation_kept: set[str] = set()


def _kept_still(task, chat: dict) -> bool:
    """Whether a recurring continuation's last fire was kept for its person
    and its wake still waits stored on ``chat`` (a record of its own words,
    not a note)."""
    from storage.chat.db_chats import wake_records
    if task.id not in _continuation_kept:
        return False
    return any(r["prompt"] == task.prompt and "kind" not in r
               for r in wake_records(chat.get("pending_delegate_wake") or ""))


# ── Same-tick spawn spacing ─────────────────────────────────────────────
# APScheduler fires every job due at the same instant concurrently, so tasks
# sharing a fire time (several 06:30 digests) used to start their CLI +
# sandbox + MCP handshakes in the same second — a burst that spikes RAM/CPU
# on small hosts. Scheduled fires now RESERVE start slots at least
# config.TASK_SPAWN_SPACING_SECONDS apart: reservation happens under a lock,
# the sleep happens outside it, so concurrent fires wait in parallel and
# wake staggered in reservation order. A lone fire reserves the current
# instant and waits zero. Fire TIMES stay exact (run rows, next_run_time and
# cron semantics untouched); only the session start is deferred. The slot
# only ever moves forward, so a fire takes one only when it will run (after
# the usage and pool checks), at most one fire per task waits at a time
# (``_spacing_pending``), and a fire re-reads its row after the wait: the
# queue is bounded by the enabled tasks times the spacing, a refused fire
# delays nobody, and a delete or a pause takes effect before the spawn.
_spawn_slot_lock = asyncio.Lock()
_next_spawn_slot: float = 0.0
_spacing_pending: set[str] = set()


async def _reserve_spawn_slot() -> float:
    """Reserve the next task-session start slot; return seconds to wait."""
    global _next_spawn_slot
    spacing = float(getattr(config, "TASK_SPAWN_SPACING_SECONDS", 0) or 0)
    if spacing <= 0:
        return 0.0
    async with _spawn_slot_lock:
        now = asyncio.get_running_loop().time()
        slot = max(now, _next_spawn_slot)
        _next_spawn_slot = slot + spacing
        return slot - now


# Fairness across creators: waiting fires are queued per creator (FIFO) and
# the spaced slots go to the creators in round robin, so one person's burst
# of due tasks cannot push everyone else's starts back. With the spacing off
# (0), a spaced fire (a clock-aligned kind) waits a random 0 to
# _CRON_JITTER_S instead, so a cron minute does not start in one instant.
_CRON_JITTER_S = 3.0
_jitter = random.uniform


class _FairGate:
    """One loop's waiting fires: per-creator FIFOs, the round-robin order of
    the creators, and the dispatcher that releases them slot by slot."""

    def __init__(self) -> None:
        self.waiting: dict[str, collections.deque[asyncio.Future]] = {}
        self.order: collections.deque[str] = collections.deque()
        self.dispatcher: asyncio.Task | None = None

    def has_waiters(self) -> bool:
        return any(not f.done() for q in self.waiting.values() for f in q)

    def pop_next(self) -> asyncio.Future | None:
        for _ in range(len(self.order)):
            creator = self.order.popleft()
            q = self.waiting.get(creator)
            while q and q[0].done():
                q.popleft()
            if not q:
                self.waiting.pop(creator, None)
                continue
            fut = q.popleft()
            if q:
                self.order.append(creator)
            else:
                self.waiting.pop(creator, None)
            return fut
        return None

    def release_all(self) -> None:
        for q in self.waiting.values():
            for fut in q:
                if not fut.done():
                    fut.set_result(None)
        self.waiting.clear()
        self.order.clear()

    def cancel_all(self) -> None:
        for q in self.waiting.values():
            for fut in q:
                fut.cancel()
        self.waiting.clear()
        self.order.clear()


_fair_gates: dict[asyncio.AbstractEventLoop, _FairGate] = {}


def _fair_gate() -> _FairGate:
    loop = asyncio.get_running_loop()
    gate = _fair_gates.get(loop)
    if gate is None:
        for stale in [lp for lp in _fair_gates if lp.is_closed()]:
            _fair_gates.pop(stale, None)
        gate = _fair_gates[loop] = _FairGate()
    return gate


async def _creator_of(task_id: str) -> str:
    """The task's creator (the fairness key); a failed read shares one bucket."""
    from storage.pg import run_db
    try:
        row = await run_db(task_store.get_dynamic_task, task_id)
        return str((row or {}).get("created_by") or "")
    except psycopg.Error:
        logger.debug("spawn gate: creator lookup failed for %s", task_id, exc_info=True)
        return ""


async def _dispatch_fair(gate: _FairGate) -> None:
    """Release the waiting fires one spaced slot at a time, the next creator
    in round robin at each slot. A waiter left behind by an ending
    dispatcher is released, never stranded (a stranded fire would keep its
    task id in ``_spacing_pending`` and drop every later fire of it). At a
    stop the dispatcher is cancelled, and each fire still waiting is
    cancelled with it: it writes nothing, as when the scheduler's own stop
    cancels a fire."""
    try:
        while gate.has_waiters():
            wait = await _reserve_spawn_slot()
            if wait > 0:
                await asyncio.sleep(wait)
            fut = gate.pop_next()
            if fut is not None:
                fut.set_result(None)
    except asyncio.CancelledError:
        gate.cancel_all()
        raise
    finally:
        gate.release_all()


async def _spawn_spacing_gate(task_id: str) -> None:
    spacing = float(getattr(config, "TASK_SPAWN_SPACING_SECONDS", 0) or 0)
    if spacing <= 0:
        wait = _jitter(0.0, _CRON_JITTER_S)
        if wait > 0:
            await asyncio.sleep(wait)
        return
    creator = await _creator_of(task_id)
    loop = asyncio.get_running_loop()
    gate = _fair_gate()
    fut = loop.create_future()
    if creator not in gate.waiting:
        gate.waiting[creator] = collections.deque()
        gate.order.append(creator)
    gate.waiting[creator].append(fut)
    if gate.dispatcher is None or gate.dispatcher.done():
        gate.dispatcher = background.spawn(_dispatch_fair(gate), name="dispatch-fair", owner="spacing-gate",
                                           at_stop=background.CANCEL)
    queued_at = loop.time()
    await fut
    waited = loop.time() - queued_at
    if waited >= 0.5:
        logger.info("Task %s: spacing session spawn by %.1fs (herd smoothing)",
                    task_id, waited)


async def _fire_continuation(task: shared.TaskDefinition) -> str:
    """Fire one scheduled self-continuation: deliver the wake prompt INTO the
    target chat as a new turn (via the session-delivery ladder — live pump,
    PTY injection, dead-session resume all inherited). No run row, no task
    slot — the driven turn's cost lands on the chat like any other turn.

    Guards, in order: chat gone → self-cancel; past ``until_at`` → self-cancel;
    coalesce (previous wake unprocessed → skip). A chat whose computer is
    away (``away_day.chat_away``) tries no rung: the wake is kept as an
    undelivered one is, for the machine's return within its day, and past
    its day for the person's next message there. So is the wake of an agent
    paused on a hosted install's plan (``work_gate``, a wake), for a turn
    once the agent runs again. Post-fire: one-shot rows auto-delete;
    recurring rows count fires and self-cancel at ``max_runs``."""
    from core.session import chat_rebuild

    # the registry API; a module import would cycle with the facade
    from services.scheduler import scheduler as _api

    chat_id = task.target_chat_id or ""
    chat = await asyncio.to_thread(task_store.get_chat, chat_id) if chat_id else None
    if not chat:
        logger.info("Continuation %s: chat %s gone — cancelling", task.id, chat_id[:8] or '-')
        await _api.remove_dynamic_task(task.id)
        _continuation_cursors.pop(chat_id, None)
        _continuation_skip_counts.pop(task.id, None)
        _continuation_kept.discard(task.id)
        return ""

    if task.until_at:
        try:
            until = datetime.fromisoformat(task.until_at)
            if until.tzinfo is None:
                until = until.replace(tzinfo=_api._resolve_task_tz(task))
            if datetime.now(timezone.utc) >= until:
                logger.info("Continuation %s: past until=%s — cancelling", task.id, task.until_at)
                await _api.remove_dynamic_task(task.id)
                return ""
        except ValueError:
            logger.warning("Continuation %s: bad until_at %r — ignoring bound", task.id, task.until_at)

    last_id = await asyncio.to_thread(task_store.get_last_chat_message_id, chat_id)
    prev = _continuation_cursors.get(chat_id)
    recurring = bool(task.schedule) or task.interval_seconds is not None
    if recurring and _kept_still(task, chat):
        # Its last fire waits stored for its own person's turn: this fire
        # joins it, whatever was written since, and the series does not age
        # toward its end (one stored copy, one card, one counted run).
        logger.info(
            "Continuation %s: previous wake kept for its person on chat %s, "
            "this fire joins it", task.id, chat_id[:8]
        )
        return ""
    if prev is not None and last_id <= prev and not recurring:
        # A one-shot carries its own words and has no next run: it goes down
        # the ladder like a delegate result, behind the wake in front of it.
        logger.info(
            "Continuation %s: previous wake still unprocessed on chat %s, "
            "this one-shot wake is delivered behind it", task.id, chat_id[:8]
        )
    elif prev is not None and last_id <= prev:
        skips = _continuation_skip_counts.get(task.id, 0) + 1
        _continuation_skip_counts[task.id] = skips
        logger.info(
            "Continuation %s: previous wake still unprocessed on "
            "chat %s — coalesced (skipped ×%s)", task.id, chat_id[:8], skips
        )
        if task.max_runs and skips > _SKIP_AGING_GRACE:
            new_count = await asyncio.to_thread(
                task_store.increment_dynamic_task_run_count, task.id,
            )
            if new_count >= task.max_runs:
                logger.info(
                    "Continuation %s: dead-chat skips reached "
                    "max_runs=%s — cancelling", task.id, task.max_runs
                )
                await _api.remove_dynamic_task(task.id)
                _continuation_skip_counts.pop(task.id, None)
        return ""
    _continuation_skip_counts.pop(task.id, None)

    from core.events import chat_writer
    from core.session.session_state import broadcast_chat_frame
    from storage.pg import run_db
    # Whom the wake acts for, at which role, and whether it may: the one
    # rule a result's delivery asks (``resolve_delivery_person``, of the
    # record this wake would store; the agent's own wake is stored at the
    # manager role). A person's own chat wakes as its owner, a chat the
    # agent works in as itself as its round is, a Shared-only chat as the
    # person who scheduled the wake.
    identity = await resolve_delivery_person(chat_id, "", task.created_by, task.scope, task.agent,
                                             cap=task.role_cap, role=roles.MANAGER)
    if identity.refused:
        # The delegate rung's rule, before any rung is tried: a person who
        # no longer holds the agent (on a Shared-only chat: the editor tier)
        # wakes nothing and stores nothing. The fire still counts, so the
        # row ends the way a delivered one does.
        logger.info(
            "Continuation %s not delivered: %s no longer "
            "holds agent '%s': chat=%s",
            task.id, identity.person[:8], task.agent, chat_id[:8]
        )
        await _end_fired_row(task)
        return ""

    wake_prompt = task.prompt
    wake_event_data = json.dumps({"prompt": wake_prompt, "task_id": task.id})
    persisted: list[str] = []
    wake_row: list[asyncio.Future] = []

    def _persist_wake(target_chat_id: str) -> None:
        # On the chat's lane, off the loop, ahead of the wake turn's rows; the
        # card's frame to a viewer of the chat (the rungs that reach here
        # carry no socket of their own; the socket's rung sends it itself).
        persisted.append(target_chat_id)
        if target_chat_id:
            wake_row.append(chat_writer.submit(
                target_chat_id,
                functools.partial(task_store.add_chat_message, target_chat_id, "event", "",
                                  event_type=wire.PERSISTED_SCHEDULE_WAKE,
                                  event_data=wake_event_data),
                label="schedule_wake",
            ))
            broadcast_chat_frame(target_chat_id, {
                "type": wire.SCHEDULE_WAKE, "chat_id": target_chat_id,
                "prompt": wake_prompt, "task_id": task.id,
            })

    # The chat owner's remote pins and role are honoured on the persistent
    # and one-shot rungs, as a result's are. A wake of nobody keeps who
    # scheduled it as its creator, whose role now it runs at.
    deliver_user_sub: str | None = identity.person or None
    deliver_role = identity.role
    creator = ("" if deliver_user_sub else
               await run_db(chat_rebuild.wake_creator, task.created_by or "", task.agent))
    record = {"person": deliver_user_sub or "", "role": deliver_role, "by": creator,
              "cap": task.role_cap}
    # A wake that runs as nobody below the editor tier would run from the
    # agent's own state, which the start floor refuses: it rides a live
    # process (the call it was scheduled from) and starts none, and an
    # undelivered one is not kept.
    spawns = deliver_user_sub is not None or roles.can_edit(deliver_role)

    async def _save_echo(outcome) -> None:
        # Every rung refused (a reservation that timed out on a full box, or
        # gave way to a person opening the chat): the wake is kept for the
        # chat's next turn, unless the rule refuses its person by now (the
        # delegate rung's rule).
        if outcome.path == "none" and chat_id:
            if (await run_db(wake_role, record, chat)).refused:
                logger.info(
                    "Continuation %s wake not stored: %s "
                    "no longer holds agent '%s': chat=%s",
                    task.id, (deliver_user_sub or "-")[:8], task.agent, chat_id[:8]
                )
            elif not spawns:
                logger.info(
                    "Continuation %s wake not stored: no live process took it "
                    "and none may start at %s: chat=%s",
                    task.id, deliver_role, chat_id[:8]
                )
            elif await delivery._store_undelivered_wakes(
                    chat_id, [wake_prompt], person=deliver_user_sub or "", role=deliver_role,
                    by=creator, cap=task.role_cap):
                logger.info(
                    "Continuation %s wake undeliverable: stored for the "
                    "chat's next turn: chat=%s", task.id, chat_id[:8]
                )
        # The echo lands on the chat's lane behind the wake's own rows (the
        # search row rebuild runs off the loop with it).
        if not outcome.response:
            return
        if outcome.chat_id:
            await chat_writer.submit(
                outcome.chat_id,
                functools.partial(task_store.add_chat_message, outcome.chat_id, "assistant",
                                  outcome.response),
                label="wake_echo",
            )
        else:
            from core.session import session_state as _state_mod
            _state_mod._save_pending_result(outcome.session_id, outcome.response)

    from core.session.session_delivery import DeliveryOutcome
    from services.remote import away_day
    paused = work_gate.refusal(task.agent, wake=True)
    gone = None if paused else await run_db(away_day.chat_away, chat)
    if paused or gone is not None:
        # No rung may take it (the agent is paused) or reach its computer:
        # the wake's row and its record, as the hook keeps an undelivered
        # one, and the cursor coalesces the series' later fires behind it.
        logger.info("Continuation %s: chat %s waits for %s, the wake is stored",
                    task.id, chat_id[:8], "its agent" if paused else "its computer")
        _persist_wake(chat_id)
        await _save_echo(DeliveryOutcome("none", chat_id=chat_id,
                                         session_id=chat.get("session_id") or ""))
        if gone is not None and gone.past():
            await run_db(task_store.keep_past_day, chat_id)
        _continuation_kept.discard(task.id)
        mark = await _handed_over_at(chat_id, wake_row)
        _continuation_cursors[chat_id] = max(mark, _continuation_cursors.get(chat_id, 0))
        await _end_fired_row(task)
        return ""
    # A person's own chat wakes as the chat, any other as nobody's.
    woken = await run_db(chat_rebuild.wake_build, chat, deliver_user_sub, deliver_role)
    try:
        outcome = await chat_rebuild.rebuild_and_resume(
            chat_id, wake_prompt,
            source="schedule_wake",
            session_id=chat.get("session_id") or "",
            agent=task.agent,
            person=deliver_user_sub,
            role=deliver_role,
            mode=woken.mode, kind=woken.kind, build=woken.build,
            spawns=spawns,
            notify_payload={
                "type": wire.NOTIFY_CONTINUATION_PROMPT,
                "session_id": chat.get("session_id") or "",
                "chat_id": chat_id,
                "task_id": task.id,
                "task_name": task.name,
                "prompt": wake_prompt,
            },
            persist_event=_persist_wake,
            on_outcome=_save_echo,
            by=creator,
            cap=task.role_cap,
        )
        logger.info("Continuation %s fired via %s: chat=%s", task.id, outcome.path, chat_id[:8])
        if outcome.path == chat_rebuild.KEPT:
            _continuation_kept.add(task.id)
        else:
            _continuation_kept.discard(task.id)
    except Exception:
        # A rung that raises never reaches the ladder's hook: the event row
        # is written if no rung wrote it, and the wake is stored the way the
        # hook stores an undelivered one (the standing re-check included).
        logger.exception("Continuation %s delivery failed: chat=%s", task.id, chat_id[:8])
        if not persisted:
            _persist_wake(chat_id)
        await _save_echo(DeliveryOutcome("none", chat_id=chat_id,
                                         session_id=chat.get("session_id") or ""))
    mark = await _handed_over_at(chat_id, wake_row)
    _continuation_cursors[chat_id] = max(mark, _continuation_cursors.get(chat_id, 0))

    await _end_fired_row(task)
    return ""


async def _handed_over_at(chat_id: str, wake_row: list[asyncio.Future]) -> int:
    """The row a fired wake is judged by, for the cursor: its own row, which
    the ladder writes before any rung runs the wake's turn. The socket's rung
    writes the row itself after it returns, before the turn it starts: the
    chat's last row now, a lane job. A row that failed marks nothing (0), so
    the next wake is never held back by a turn's own rows."""
    from core.events import chat_writer
    if wake_row:
        try:
            return int(await wake_row[0])
        except psycopg.Error:
            logger.warning("Continuation wake row failed on chat %s", chat_id[:8], exc_info=True)
            return 0
    return await chat_writer.submit(
        chat_id, functools.partial(task_store.get_last_chat_message_id, chat_id),
        label="wake_cursor",
    )


def wake_skips(task_id: str) -> int:
    """How many times in a row a recurring continuation's wake was skipped
    because the chat had not taken the previous one (0 after a delivery and
    after a restart)."""
    return _continuation_skip_counts.get(task_id, 0)


async def _end_fired_row(task: shared.TaskDefinition) -> None:
    """Post-fire: a one-shot row has served its purpose; a recurring row
    counts the fire and self-cancels at ``max_runs``."""
    from services.scheduler import scheduler as _api
    if not task.schedule and task.interval_seconds is None:
        await _api.remove_dynamic_task(task.id)
        return
    new_count = await asyncio.to_thread(
        task_store.increment_dynamic_task_run_count, task.id,
    )
    if task.max_runs and new_count >= task.max_runs:
        logger.info("Continuation %s: reached max_runs=%s, cancelling", task.id, task.max_runs)
        await _api.remove_dynamic_task(task.id)

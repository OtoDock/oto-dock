"""One admitted task run (``runner._run_task_body``): the run's state and
its phases, from the running stamp to the delivered result, and the two
handlers' and the ``finally``'s bodies.

The phases import the platform's modules at call time, as the run body did
(the tests patch the defining modules before a run), and reach the runner's
own functions through the runner module, the patch target the tests use.
The runner imports this module at its own import, so the names bound here
at module level are bound when the runner's were.
"""

import asyncio
import contextlib
import functools
import json
import logging
import time
from typing import TYPE_CHECKING, cast

import config
from core import drain, placement
from core.events import turn_ending
from core.session import dead_session, session_closing, session_kind
from core.session.resume_probe import RESUME_PROBE_BUDGET_BACKGROUND_S, ResumeUndecided
from services.scheduler import (
    delivery,
    interactive,
    lanes,
    run_end,
    run_recovery,
    runner,
    shared,
    task_kinds,
)
from services.scheduler.task_rounds import TaskRounds
from storage import database as task_store
from storage.automation import run_status
from storage.chat import meeting_status

if TYPE_CHECKING:
    from core.events.stream_pump import ChatStreamPump
    from core.execution_layer import AgentConfig, ExecutionLayer
    from core.session.interactive_session import InteractiveSession
    from services.remote.remote_status import ChatPlace

logger = logging.getLogger("otodock.scheduler")


class LeftForReopen(Exception):
    """The platform's stop or the run's machine cut the run's turn: the run
    is left as it is, no verdict and no delivery, for the boot or the
    continue pass to reopen (``run_recovery.reopen_run``). Also a run whose
    round had not opened when a planned stop began to hold new work: it is
    left ``pending`` for ``run_recovery.start_pending_runs``."""


class RoundLost(Exception):
    """The run's row ended before its round opened (a Stop on a run that
    waited, the stranded sweep): the end that won wrote its verdict and its
    report, and the round opens nothing."""


class TaskRun(TaskRounds):
    """One admitted task run: its identity, its chat and session, the
    engine session it drives, and the facts its end is written from. The
    phases run in the order of ``admitted``; the two handlers and the
    ``finally`` of ``runner._run_task_body`` call ``leave_for_recovery``,
    ``cancelled``, ``failed`` and ``release``."""

    def __init__(self, run_id: str, session_id: str, task: shared.TaskDefinition, prompt: str,
                 trigger_type: str, trigger_source: str | None, attempt: int,
                 trigger_payload: dict | None, _ident, _slot_target: str, *,
                 reopened: dict | None = None, slot_id: str = "") -> None:
        # The run row of a run the platform cut, started again under its id
        # as a continue round on its own session: the first start's time and
        # output cursor stand, so the result holds the whole round, and the
        # prompt (the platform's words) lands as a wake row.
        self.reopened = reopened
        # Where the run's chat keeps its engine record
        # (``remote_status.chat_place``), read at the round's open.
        self.chat_place: ChatPlace | None = None
        self.wake_text = prompt
        self.run_id = run_id
        self.session_id = session_id
        self.task = task
        self.prompt = prompt
        self.trigger_type = trigger_type
        self.trigger_source = trigger_source
        self.attempt = attempt
        self.trigger_payload = trigger_payload
        self._ident = _ident
        self._slot_target = _slot_target
        # The id the run's admission slot is held under (``runner._run_task_body``).
        self.slot_id = slot_id or session_id
        self.start = time.monotonic()
        self.chat_id = self.task.target_chat_id or session_kind.task_chat_id(self.run_id)
        self.output_cursor = 0  # pre-run message cursor; set in step 1
        self.prompt_row_id = 0  # the driven prompt's own row; excluded from collection
        self.layer: ExecutionLayer | None = None  # bound in step 2; guards the except cleanup if config build fails
        self.pump: ChatStreamPump | None = None  # bound in step 6 (headless only); step 7 reads last_error
        # Set when a graceful abort leaves the session warm (step 7): the
        # finally must then keep its session-index entry so the idle reaper
        # + /v1/session/current still see the live session.
        self.session_kept_warm = False
        # Set when the step-1 lane gate had to reap a wedged prior pump: the
        # round must then respawn, never reuse (see _settle_prior_lane).
        self.lane_reaped = False
        self.lane_claim: object | None = None  # its chat, held from its last gate (settle_and_hold)
        # Seat accounting for the except path: the config build acquires a
        # pool seat that only start_session's bind lets a close release. A
        # round that failed after the build but before the bind (offline
        # target, spawn failure) must give the seat back itself. Step 2
        # binds it and the layer; the steps after it cast their reads.
        self.agent_cfg: AgentConfig | None = None
        self.reused_warm = False
        # The chat's line about the task's machine giving way is written
        # once per run (a fresh continue round binds the layer twice).
        self.machine_noted = False
        self.session_started = False
        # The round asked its layer for its own session, and the terminal
        # that start registered (None for a headless one): its end closes
        # that terminal alone, never another opened under the id since.
        self.start_asked = False
        self.own_terminal: InteractiveSession | None = None
        self.seat_released = False  # the offline-target branch returns it itself
        # The round's starts in flight (``_spawn_and_drive``): a fresh round
        # adds its new id's.
        self.openings: contextlib.AsyncExitStack | None = None
        # The history digest a round that resumes nothing claimed for a
        # terminal's first submit ("" for none).
        self.seed_digest = ""
        # A continue round that drives the lane's LIVE interactive terminal
        # instead of spawning (see step 1): the terminal is the person's, so
        # no close, no session-index pop; the chat's hold is released at end.
        self.borrowed = None
        self.terminal_hold: interactive.TerminalHold | None = None
        # The verdict is written once (run_end.end). A cancel or a failure that
        # lands after it — during the delivery or the session close — is
        # logged and never stamped over it, pages nobody and retries
        # nothing; a delivery that raised after it is retried with the same
        # status and output the success path was delivering.
        self.row_ended = False
        self.final_status = ""
        self.final_output = ""
        # The turn's typed ending when it ended short (any of
        # turn_ending.REASONS): the run's error, the page and the callback name it.
        self.ending = None
        # The run's own end before the worker's report, a turn_ending word ("":
        # the turn finished): the callback's "ended without a report" reads it
        # (lanes.report_missing), never the answer's length.
        self.cut_short = ""
        # The worker's turn returned (the pump or the terminal): a failure
        # after it is the platform's, not a turn that stopped half way.
        self.turn_done = False
        # The worker chat's last row when the turn ended: a person's message
        # after it continued the lane (the report flag reads it).
        self.turn_end_cursor = 0
        # The run's start: a reused worker chat's verdicts before it belong
        # to earlier runs. Stamped when the round opens (``_open_round``): a
        # round that waited at the lane gate starts after the turn it waited
        # behind. A reopened run keeps its first start.
        self.run_started_at = (reopened or {}).get("started_at") or shared.now_iso()
        # The round opened: the run is ``running`` and its cursor is taken.
        # Before that nothing of the lane is this run's to collect.
        self.round_opened = False
        # A lane gate ended the follow-up with its words: the session id it
        # was given is the lane's live one, and nothing of it is this run's.
        self.not_started = False
        # The run owes its report from here (lanes.report_pending): the keys
        # are taken now, since the body may move to another session id.
        self.report_keys = (self.chat_id, self.session_id)
        # Exactly-once result delivery per run: the success path sets this right
        # after its _deliver_task_result; the cancel/exception handlers then skip
        # THEIR delivery (a failure after the result went out — e.g. session close
        # raising — used to deliver the same result a second time).
        self.result_delivered = False
        # The facts the phases hand each other.
        self.user_stop = False
        self.platform_reason: str | None = None
        self.first_prompt_in_argv = False
        self.stamp_first_prompt = False
        self.engine_prompt = prompt
        # The run's own prompt and the current round's nudge: a round that
        # cannot resume runs the prompt again with the nudge after it.
        self.run_prompt = prompt
        self.round_nudge = ""
        # The run's one round after a usage limit (``_limit_round``).
        self.limit_rounds = 0
        self.task_total_cost = 0.0
        # The chat's cost when this round opened: a run's cost is its own
        # round's, never what earlier rounds of its worker chat spent.
        self.cost_before = 0.0
        self.engine_ending = None
        # A terminal's typed ending, for a run with no pump (its own terminal,
        # a borrowed one): ``interactive.terminal_ending``.
        self.terminal_ending = None
        self.limit_line: str | None = None
        self.run_error: str | None = None
        self.background_pending = 0

    async def admitted(self) -> None:
        """The run from its running stamp to its delivered result."""
        from core.events import chat_writer
        # The run stays ``pending`` until its round opens (``_open_round``):
        # a follow-up that waits at either lane gate is a run that has not
        # started, which a restart starts again.
        await self._settle_lane()
        if self.borrowed is not None:
            await self._open_round()
            # 2-6, borrowed: the follow-up goes INTO the terminal (steered
            # when its turn is open, pasted at quiescence otherwise) and
            # the round waits for that turn's end; the tailer persists
            # the turn, so the collection and delivery below stand. The
            # prompt's row is written from the injection, after what the
            # terminal produced before it read the prompt.
            # A terminal at its limit ends the round at once: the run reads
            # what refused it before it asks.
            held = self.borrowed.limit_ending()
            self.prompt_row_id = await interactive._run_borrowed_terminal_turn(
                self.borrowed, self.prompt, persist_row=self._prompt_row_job, cap=self.task.role_cap)
            self.terminal_ending = held or interactive.terminal_ending(self.borrowed)
        else:
            await self._spawn_and_drive()
            # A cut is no verdict: read before the rounds and the meeting
            # wait below, which the reopen does not wait for.
            self._leave_if_cut()
            await self._limit_round()
            await self._switch_rounds()

        completed_meeting_id = await self._await_meeting()
        self.turn_done = True
        self.turn_end_cursor = await chat_writer.submit(
            self.chat_id, functools.partial(task_store.get_last_chat_message_id, self.chat_id),
            label="turn_end")
        self._leave_if_cut()
        await self._read_verdict(completed_meeting_id)
        await self._stamp_end()

        # Interactive task: close the PTY session now the run is terminal
        # (frees the slot; the transcript is already persisted). Headless tasks
        # let their pump-session idle-reap. No-op for a non-interactive run.
        if self.owns_the_ids_terminal():
            await interactive._close_interactive_task_session(self.session_id)

    def owns_the_ids_terminal(self) -> bool:
        """The terminal under the id is the round's own to close: the one its
        own start registered (it asked for its own session, borrowed none, and
        nothing ended it first) and still there. Any other is a person's: the
        lane's, one opened while the round built, or one opened after the
        round's turn (``otodock resume`` takes the chat at the reply's end)."""
        if self.borrowed is not None or not self.start_asked or self.not_started or self.own_terminal is None:
            return False
        from core.session import interactive_registry
        return interactive_registry.get(self.session_id) is self.own_terminal

    def _leave_if_cut(self) -> None:
        """A turn the platform's stop cut, or one its machine cut (it came
        back without the session, and the continue pass takes the turn), is
        no verdict of the run."""
        if self.pump is not None and (self.pump.cut_by_platform or self.pump.cut_by_machine):
            raise LeftForReopen(self.run_id)

    def _turn_ended_clean(self) -> bool:
        """The turn returned on its own: no engine error, no typed ending,
        not cut by the platform, not stopped by a person (a terminal's turn
        is never a round's)."""
        pump = self.pump
        return (pump is not None and not pump.cut_by_platform and pump.last_ending is None
                and not pump.last_error and not getattr(pump, "stopped", False))

    async def _gate(self, waited):
        """A lane gate's wait (``waited``); a follow-up it ends is marked."""
        try:
            return await waited
        except lanes.LaneNotStarted:
            self.not_started = True
            raise

    def _leave_if_held(self) -> None:
        """A planned stop holds new work: a run whose round has not opened
        starts nothing. It is left ``pending``, and the boot or the drain's
        resume starts it (``run_recovery.start_pending_runs``), as a fire
        the hold met at its launch (``runner._execute_task``; a check's
        judge run passes there too). A reopened run is a round already
        open: it goes on."""
        if (self.reopened is None and not self.round_opened and drain.holding()
                and not task_kinds.of(self.task).judge):
            raise LeftForReopen(self.run_id)

    async def _settle_lane(self) -> None:
        """Step 1: the chat row (a worker chat's, or the backstop), the lane
        gate, the lane's live terminal when the round drives it, and where
        the chat keeps its engine record."""
        from core.session import session_state as _state
        from storage.pg import run_db
        self._leave_if_held()
        # 1. Persist the chat row + the user's prompt FIRST — BEFORE the slow
        #    spawn (config build / start_session / offline-target hard-fail) — so
        #    a pre-turn failure still shows the prompt and is visible in
        #    the run's chat instead of an empty one. General task robustness:
        #    applies to every task type (scheduled / one-time / delegate).
        if self.task.target_chat_id:
            # Worker chat (surface="chat") — the spawn path created the row
            # with owner/origin/parent stamped. A missing row means the
            # user deleted the chat between spawn and fire.
            if not await run_db(task_store.get_chat, self.chat_id):
                raise RuntimeError("The worker chat for this run no longer exists")
            from core.config.task_config_builder import continues_in_chat
            from services.remote import chat_move
            moving = chat_move.moving_sentence(self.chat_id)
            if moving and continues_in_chat(self.task):
                # Its session is on its way: the round would resume the
                # copy the move leaves behind.
                raise RuntimeError(f"{moving} Continue it when the move ends.")
            # BEFORE the output cursor below: a reap flushes the prior
            # round's blocks, and those rows must not be collected as
            # this run's output. Healthy live turns are WAITED out, not
            # reaped (a reap cancels the user's in-flight turn).
            if runner._is_valid_session_uuid(self.task.continue_session):   # its second gate holds it
                self.lane_reaped = await self._gate(lanes._settle_prior_lane(self.chat_id, self.run_id))
            else:
                self.lane_reaped, self.lane_claim = await self._gate(lanes.settle_and_hold(
                    self.chat_id, self.run_id, self.task.created_by or ""))
            # The gate may have waited through the start of a planned stop:
            # a follow-up released then opens no round.
            self._leave_if_held()
            # A live interactive terminal on the lane IS the lane: the
            # round drives it instead of spawning a second CLI on its
            # session (a `--resume` beside a live TUI dual-writes the
            # transcript, and the round's close took the person's
            # terminal with it). Rounds that drive a chat's terminal
            # serialize on the chat's hold, taken BEFORE the cursor so
            # the round collects only its own turn.
            if runner._is_valid_session_uuid(self.task.continue_session):
                self.terminal_hold = await interactive.hold_terminal(self.chat_id)
                found = await interactive.lane_terminal(self.chat_id, self.task)
                if found.refusal:
                    # The round never types into it, nor resumes beside it,
                    # and nothing under the id is its own to close.
                    self.terminal_hold.release()
                    self.terminal_hold = None
                    self.not_started = True
                    raise RuntimeError(found.refusal)
                if found.terminal is not None and self.task.respawn_for_model:
                    # A terminal opened after the route's check: it keeps the
                    # model it runs, so the round types nothing into it.
                    self.terminal_hold.release()
                    self.terminal_hold = None
                    self.not_started = True
                    raise RuntimeError(lanes.MODEL_TERMINAL_OPEN)
                self.borrowed = found.terminal
                if self.borrowed is None:
                    self.terminal_hold.release()
                    self.terminal_hold = None
                else:
                    run_sid, self.session_id = self.session_id, self.borrowed.session_id
                    # The frame stamped the run's id a task session; the
                    # terminal's entry is the dashboard's and stays so.
                    if run_sid != self.session_id:
                        _state._sessions.pop(run_sid, None)
                    entry = _state._sessions.get(self.session_id)
                    if entry is not None:
                        entry.pop("is_task", None)
                        entry.pop("check", None)
                    _state._save_sessions()
                    logger.info(
                        "Task %s: driving the live terminal "
                        "%s on lane chat %s (no spawn)",
                        self.run_id, self.session_id[:8], self.chat_id[:8]
                    )
        elif not await run_db(task_store.get_chat, self.chat_id):
            # Backstop: _execute_task pre-creates the row before the slot
            # (queued visibility); this covers direct _run_task callers
            # and a chat deleted while the run was parked.
            await run_db(runner._create_task_chat_row, self.chat_id, self.run_id, self.task)
        # Read before this round names its own session on the row: a fresh
        # run's chat has no record, a worker's next round the last round's.
        await self._read_chat_place()

    async def _open_round(self) -> None:
        """The round opens: the run's running stamp with its chat and its
        session, the abort flags and the output cursor. After the lane
        gate and the terminal's lookup, and for a spawned round after its
        build and a follow-up's second gate: nothing of the chat is written
        while the lane is another turn's."""
        from core.events import chat_writer
        from storage.pg import run_db
        # Clear stale abort flags from a PRIOR round on this chat —
        # scheduler-driven turns don't run the dashboard's turn-start clear,
        # and the post-run user_interrupted check keys on these flags (a
        # stale graceful=True from a prior round must not suppress a
        # close after THIS round's non-graceful abort).
        # The flag clear and the cursor are ONE job on the chat's lane:
        # the cursor must see the chat's queued rows, and nothing may land
        # between the two. Cursor BEFORE this round's prompt lands: output
        # collection (and the failure-path collection) reports only what
        # THIS run produced.
        _checks = (json.dumps(list(self.task.checks))
                   if self.task.target_chat_id and self.task.checks else None)

        def _start_round(_sid=self.session_id, _checks=_checks) -> int:
            # A worker chat carries its earlier rounds' cost; a run's own
            # chat, and a round the restart reopened, count whole.
            self.cost_before = float((task_store.get_chat(self.chat_id) or {}).get("total_cost") or 0) \
                if self.task.target_chat_id and self.reopened is None else 0.0
            task_store.update_chat(
                self.chat_id, session_id=_sid,
                last_turn_aborted=False, last_abort_graceful=False,
                # A worker chat that already existed takes this run's
                # checks: the evaluator reads the chat row
                # for every kind of session.
                **({"checks": _checks} if _checks is not None else {}),
            )
            return task_store.get_last_chat_message_id(self.chat_id)

        # The run is running from now, with its chat and its session on its
        # row in the same write (a run with no session on its row never
        # started anything). A row that ended meanwhile opens no round, nor
        # one a planned stop that began during the gates holds.
        try:
            self._leave_if_held()
            if self.reopened is None:
                self.run_started_at = shared.now_iso()
            if not await run_db(task_store.open_round, self.run_id, started_at=self.run_started_at,
                                chat_id=self.chat_id, session_id=self.session_id):
                raise RoundLost(self.run_id)
        except (LeftForReopen, RoundLost):
            if self.agent_cfg is not None and not self.seat_released:
                # The build's seat: nothing bound it, and the frame's end
                # gives back no seat.
                from core.config.config_builder import release_config_seat
                release_config_seat(self.session_id, self.agent_cfg)
                self.seat_released = True
            raise
        self.round_opened = True
        self.output_cursor = await chat_writer.submit(self.chat_id, _start_round, label="run_start")
        if self.reopened is not None:
            self.output_cursor = await run_db(
                run_recovery.start_cursor, self.reopened, self.chat_id)
        # The prompt's row lands after the config build below (fast relative
        # to start_session, so it still precedes the slow spawn), or from the
        # injection hook of a borrowed terminal.
        # Open work for a planned stop from here (``startup_drain._runs``).
        shared._open_rounds.add(self.run_id)

    async def _read_chat_place(self) -> None:
        """Where the run's chat keeps its engine record, for the build."""
        from services.remote import remote_status
        from storage.pg import run_db
        self.chat_place = remote_status.chat_place(await run_db(task_store.get_chat, self.chat_id))

    async def _spawn_and_drive(self) -> None:
        """Steps 2 to 6 for a round that spawns: the config, the layer, a
        continue's warm or resumed session, the start, the turn."""
        # One start in flight of the id from the build on (a continued round's
        # close of its own session leaves what the round took under it), and
        # of the new id a fresh round takes, from before its build.
        async with contextlib.AsyncExitStack() as openings:
            # Out last, with no await before the turn registers: the chat's hold ends.
            openings.callback(lambda: lanes.free_lane(self.chat_id, self.lane_claim))
            await openings.enter_async_context(session_closing.opening(self.session_id))
            self.openings = openings
            await self._build_config()
            follow_up = runner._is_valid_session_uuid(self.task.continue_session)
            if follow_up:
                await self._second_gate()
            if not self.round_opened:
                # A run's own next round (``task_rounds``) rides the round it
                # opened: its output and its start are the run's.
                await self._open_round()
            await self._place_build()
            await self._bind_layer()
            if follow_up:
                await self._continue_round()
            await self._prepare_interactive()
            await self._persist_prompt_row()
            await self._start_session()
        await self._drive_turn()

    async def _build_config(self) -> None:
        """The task's agent config, and the slot on the box it lands on."""
        from core.config.task_config_builder import build_task_agent_config
        from storage.pg import run_db
        # 2. Build config via task_config_builder (handles scope creds,
        #    security context, task suffix, env vars). trigger_payload
        #    threads through so manifest agent_context blocks resolve
        #    ${trigger.*} tokens for webhook-fired tasks.
        # The run's chat row carries the engine and model the runner
        # resolved when it created it (``_create_task_chat_row``; a
        # delegated worker's row the same): the builder takes them so the
        # session runs where the row says.
        row = await run_db(task_store.get_chat, self.chat_id) or {}
        from services.remote import remote_status
        place = self.chat_place or remote_status.ChatPlace("", False)
        self.agent_cfg = await build_task_agent_config(
            self.task.agent, self.task, self.session_id,
            trigger_payload=self.trigger_payload,
            execution_path=row.get("execution_path") or "",
            model=row.get("model") or "",
            prefer=place.machine or placement.machine_of(self._slot_target),
            stay_shared=place.shared,
            stay_on=place.stays,
        )
        built = self._built_on()
        # The runner's guess and the build parted (a compute machine signed
        # in or left between them, another one took the run): the slot moves
        # to the box the run lands on (the slot's own exit releases it,
        # idempotent). A run on a paired machine keeps the slot its machine
        # holds, and a run of the platform's place with no compute machine
        # never gets here: its build was refused.
        where, parted = "", False
        if built is not None:
            where, parted = str(built.machine_id), not placement.runs_on(self._slot_target, str(built.machine_id))
        if parted:
            from core import concurrency
            concurrency.release(self.slot_id)
            await lanes.retake_task_slot(
                self.slot_id, target=where, execution_path=self.agent_cfg.execution_path,
                mcp_config_path=self.agent_cfg.mcp_config_path or "", ring_key=self.task.created_by or "")

    def _built_on(self) -> "placement.PlacementCapabilities | None":
        """The compute machine the build put the run on, None for a paired
        machine's run."""
        _ctx = getattr(self.agent_cfg, "security_context", None)
        return placement.compute_of(getattr(_ctx, "placement", None) if _ctx is not None else None)

    async def _place_build(self) -> None:
        """Where the build put the run, once its round is open: the chat's
        engine record; an offline target ends the run."""
        from storage import remote_store
        from storage.pg import run_db
        built = self._built_on()
        # The run's chat stays where its engine record will live: a worker's
        # next round resumes there (the builder sets no chat id on a
        # headless run, so the start does not record it).
        await run_db(remote_store.set_chat_compute_machine, self.chat_id,
                     str(built.machine_id) if built is not None and built.own_copy else "")
        # Hard-fail if the resolved target is the offline sentinel from
        # the resolver. Without this, agent-level remote targets silently
        # fall back to local CLI when the satellite is unreachable, which
        # masks misconfigurations and produces wrong results (different
        # MCPs, different filesystem). Mirrors ws/dashboard.py warmup.
        from core.config.config_builder import release_config_seat
        target = cast("AgentConfig", self.agent_cfg).execution_target
        if placement.is_offline_sentinel(target):
            # Every branch below raises — the build's seat goes back now,
            # once: the except's release is skipped for it.
            release_config_seat(self.session_id, self.agent_cfg)
            self.seat_released = True
            offline_machine_id = placement.offline_machine_of(target)
            machine = remote_store.get_remote_machine(offline_machine_id)
            if not machine:
                # Deleted mid-flight (the delete's bulk chat transition
                # races this run). The row is already fixed — the next
                # run fresh-resolves and auto-continues.
                raise RuntimeError(
                    "This task's remote machine is gone, so the next "
                    "run goes where the agent runs now."
                )
            machine_label = machine.get("name") or offline_machine_id[:8]
            is_admin_target = placement.machine_is_admin_paired(machine)
            from services.remote import machine_away
            if machine_away.held_out(offline_machine_id):
                # Its version keeps it out, or it is still in its update: no
                # session runs there until it is done.
                raise machine_away.MachineAway(machine_away.away_sentence(offline_machine_id, machine_label, ""))
            from core.config import task_config_builder as tcb
            if getattr(self.agent_cfg, "fallback_reason", None) == tcb.FALLBACK_CONTINUE_REFUSED:
                # Its run may not use the machine its session lives on now: a
                # fresh session elsewhere would leave the work's memory behind.
                raise RuntimeError(tcb.continue_refused(machine_label))
            if tcb.continues_in_chat(self.task) or (
                    not is_admin_target and await run_db(tcb.worker_machine_owner, self.task)):
                # A continue of a chat's session, or a chat worker on its
                # delegator's own computer: it waits for its machine, the
                # chat keeps its place.
                raise RuntimeError(
                    f"{machine_label} is offline, so this work cannot run there now. "
                    f"Reconnect it, then continue the work."
                )
            if is_admin_target:
                raise RuntimeError(
                    f"This agent's remote machine '{machine_label}' is currently offline. "
                    f"Please reconnect the remote machine or contact your admin."
                )
            raise RuntimeError(
                f"Your remote machine '{machine_label}' is offline. "
                f"Reconnect it from User Settings → Remote Machines, or remove the per-agent override."
            )

    async def _bind_layer(self) -> None:
        """The execution layer of the config's own target and path, the
        chat pinned to that target, the session's chat ids."""
        from core.session.session_manager import get_execution_layer
        from storage.pg import run_db
        # Resolve the execution layer from the config's already-resolved
        # target + path so the layer can never disagree with the config
        # (the divergence that silently ran user-scoped tasks on local).
        # The layer's person: the run's own, else a chat worker's delegator
        # on their own computer (``placement_sub``), whose session there
        # carries none of the agent's secrets.
        cfg = cast("AgentConfig", self.agent_cfg)
        _built = self._built_on()
        self.layer = get_execution_layer(
            self.task.agent,
            execution_path=cfg.execution_path,
            user_sub=self._ident.creds_user_sub or cfg.placement_sub or None,
            role=self._ident.role,
            execution_target=cfg.execution_target,
            **({"placement_built": _built} if _built else {}),
        )

        # Pin the task chat to the target it actually runs on
        # — same affinity as dashboard chats (ws/dashboard.py warmup pin).
        # Makes a task run's continues resume on the origin machine, and
        # lets delete_remote_machine transition task chats to
        # auto-continue like any other chat.
        await run_db(
            task_store.update_chat, self.chat_id,
            execution_target=cast("AgentConfig", self.agent_cfg).execution_target,
        )
        await self._record_target()

        # Pass chat_id to meetings-mcp so it uses the task's chat
        # (/v1/session/current excludes task sessions, returning the
        # wrong chat_id for meetings started from tasks).
        cast("AgentConfig", self.agent_cfg).extra_env["MEETINGS_MCP_CHAT_ID"] = self.chat_id
        cast("AgentConfig", self.agent_cfg).extra_env["MEETINGS_MCP_SESSION_ID"] = self.session_id
        cast("AgentConfig", self.agent_cfg).extra_env["NOTIF_MCP_CHAT_ID"] = self.chat_id

        # For continue_session (multi-turn delegation), prefer driving the
        # turn on the still-warm session; otherwise the session has prior
        # conversation on disk — use --resume to preserve context.
        # Same UUID guard as _execute_task: bad data falls back to fresh
        # session rather than passing "--resume false" to the CLI.
        self.reused_warm = False

    async def _record_target(self) -> None:
        """The run's record of where it ran (``task_runs.execution_target``)
        and, once per run, the chat's line when the task's own machine gave
        way to the default (``task_config_builder.task_target``)."""
        from core.config import task_config_builder
        from storage.pg import run_db
        from ws import wire_events as wire
        cfg = cast("AgentConfig", self.agent_cfg)
        target = placement.machine_of(cfg.execution_target) or placement.LOCAL
        await run_db(task_store.update_run, self.run_id, execution_target=target)
        if (getattr(cfg, "fallback_reason", None) != task_config_builder.FALLBACK_TASK_MACHINE
                or self.machine_noted):
            return
        self.machine_noted = True
        note = await run_db(task_config_builder.task_machine_note, self.task, self._ident, target)
        # The amber machine card (SystemEvent.tsx), a line of the run's own.
        await runner.note_run_chat(self.chat_id, wire.SUBTYPE_MACHINE_NOT_ANSWERING, note,
                                   "task_machine_fallback")

    async def _second_gate(self) -> None:
        """A follow-up's lane gate once more, before its round opens: the
        config build did DB and thread work since the first, so a turn
        (on a shared chat in any state), a cut turn or a report owed may
        have arisen meanwhile. Waited out as at the first gate, a wedged
        pump reaped; a quiet lane passes at once. A quiet observation here
        means the respawn path can't hit the satellite stale-live guard
        mid-turn, and from it the round holds the chat until its turn
        registers (``settle_and_hold``): no person's pump is replaced."""
        reaped, self.lane_claim = await self._gate(lanes.settle_and_hold(
            self.chat_id, self.run_id, self.task.created_by or ""))
        self.lane_reaped = self.lane_reaped or reaped

    async def _continue_round(self) -> None:
        """A continue round: a model change's close, the warm session
        reused, else a resume checked (or a fresh session)."""
        from core.config.config_builder import release_config_seat
        from storage.pg import run_db
        cfg = self.agent_cfg
        reason = await lanes.close_reason(self.task, self.session_id, self.chat_id,
                                          model=getattr(cfg, "model", "") or "")
        if reason:
            # The live session runs the old model, the old payer's account, a
            # role above the round's or is a person's own, so it goes (under
            # its layer's session lock) and the round resumes the conversation
            # on agent_cfg's model, account and role, as itself, never warm.
            await self._gate(lanes._close_for_model_change(
                self.session_id, self.run_id, slot_target=self._slot_target,
                reason=reason, retake=self.slot_id == self.session_id, chat_id=self.chat_id,
                execution_path=getattr(cfg, "execution_path", "") or "",
                mcp_config_path=getattr(cfg, "mcp_config_path", "") or "",
                ring_key=self.task.created_by or "", claim=self.lane_claim,
            ))
        elif not self.lane_reaped:
            self.reused_warm = await lanes._try_reuse_warm_session(
                self.layer, self.agent_cfg, self.session_id, self.run_id, cap=self.task.role_cap,
            )
        if self.reused_warm:
            # No spawn: the turn rides the warm session (dashboard
            # turn-2+ semantics; spawn-time binding/context stand).
            # Release the seat this round's config build acquired —
            # nothing will bind it — and force headless: the
            # force-headless below keys on agent_cfg.resume, which
            # reuse never sets.
            cast("AgentConfig", self.agent_cfg).interactive = False
            # keep_binding: the id is the LIVE warm session's, bound
            # by the round that spawned it — only this round's seat
            # (and its acquire-window claim) goes back.
            release_config_seat(self.session_id, self.agent_cfg, keep_binding=True)
            # The build may have named another machine (the recorded one's
            # tunnel read down): the turn rides the warm session, so the
            # chat records where that one runs.
            from core.session.session_manager import record_chat_place
            await run_db(record_chat_place, self.chat_id, self.session_id)
        else:
            await self._resume_or_fresh()

    async def _resume_or_fresh(self) -> None:
        """The continued round's dead session, by its owner
        (``dead_session``): a resumability pre-check (same gate as dashboard
        warmups and the one-shot delivery: a blind --resume on a missing
        conversation makes the CLI's "No conversation found with session
        ID: …" the run's entire output), then a resume under its id, or a
        fresh session in the SAME chat under a new id, so a half-present
        file under the old one can't collide."""
        from storage.pg import run_db
        if runner._rebuilds_from_rows(self.agent_cfg):
            # An engine that rebuilds its conversation from its rounds' rows
            # resumes under the same id (the round's prompt row is skipped by
            # id at the start below).
            cast("AgentConfig", self.agent_cfg).resume = True
            return
        resume_username = ""
        if runner._resume_username_needed(self.task):
            resume_username = await run_db(
                task_store.get_username_by_sub, self.task.created_by) or ""
        row = await run_db(task_store.get_chat, self.chat_id) or {}
        try:
            settled = await dead_session.settle_dead(
                cast("ExecutionLayer", self.layer), self.session_id, agent=self.task.agent,
                username=resume_username, budget_s=RESUME_PROBE_BUDGET_BACKGROUND_S,
                thread=row.get("codex_thread_id") or "")
        except ResumeUndecided:
            # The machine did not answer within the budget: a fresh session
            # here would drop the lane's context for good, so the round fails
            # and the next continue asks again.
            raise RuntimeError(
                "The machine running this chat did not answer in "
                "time; the round was not started"
            ) from None
        retired = (await dead_session.retire(settled, keep_slot=True)
                   if settled.outcome is dead_session.Outcome.FRESH else None)
        if retired is None or retired.outcome is not dead_session.Outcome.FRESH:
            # Its conversation is there, or the session came back (another
            # door started it): the round resumes it under its id.
            cast("AgentConfig", self.agent_cfg).resume = True
            return
        await self._fresh_round(settled, retired.session_id)

    async def _fresh_round(self, dead: dead_session.Settled, new_sid: str) -> None:
        """A continued round whose session left no conversation goes on under
        ``new_sid`` in the same chat: its prompt (a reopened run's own, a
        round's nudge after the run's prompt), the chat's row by the owner
        (``dead_session.write_fresh_row``: the seed the round's first prompt
        then carries), a start in flight of the new id, and the config built
        and the layer bound again under it."""
        from core.config.config_builder import release_config_seat
        from core.events import chat_writer
        from core.session import session_state as _state
        from storage.pg import run_db
        if self.reopened is not None:
            # Nothing of the cut round is there to continue: the run's own
            # prompt runs from the start.
            self.prompt = self.reopened.get("prompt_text") or self.prompt
        elif self.round_nudge:
            self.prompt = f"{self.run_prompt}\n\n{self.round_nudge}"
        old_sid = self.session_id
        self.session_id = new_sid
        _state._sessions[self.session_id] = _state._sessions.pop(
            old_sid, {"created": True, "message_count": 0},
        )
        # The config built for the dead id names it: its MCP config, its
        # OTO_SESSION_ID, the meetings MCP's session. The build's seat goes
        # back and the config is built again under the new id; a full pool
        # can give the seat away meanwhile, and the round then fails as any
        # start without one.
        release_config_seat(old_sid, self.agent_cfg)
        self.seat_released = True
        await chat_writer.submit(self.chat_id, functools.partial(
            dead_session.write_fresh_row, self.chat_id, dead, self.session_id), label="fresh_round")
        await run_db(task_store.update_run, self.run_id, session_id=self.session_id)
        logger.warning(
            "Delegate continue: session %s has no resumable "
            "conversation on agent=%s — fresh session "
            "%s in the same chat",
            old_sid[:8], self.task.agent, self.session_id[:8]
        )
        if self.openings is not None:
            await self.openings.enter_async_context(session_closing.opening(self.session_id))
        await self._build_config()
        self.seat_released = False
        await self._bind_layer()

    async def _prepare_interactive(self) -> None:
        """The engine prompt and, for an interactive run, the terminal
        hold and the first prompt's way in."""
        from core.session import session_state as _state
        from storage.pg import run_db
        # Interactive task prep. Only FRESH interactive spawns run
        # interactive — a continue_session RESUME stays headless
        # (resuming would also make the tailer replay prior turn-end
        # signals). The frontend resolves the terminal on re-open from the
        # chat's stored execution_mode, so pin it.
        self.first_prompt_in_argv = False
        if cast("AgentConfig", self.agent_cfg).interactive and cast("AgentConfig", self.agent_cfg).resume:
            cast("AgentConfig", self.agent_cfg).interactive = False
        # The zone the run's [Current time] line speaks: the one the
        # task was made in, else its creator's browser, else the
        # platform's (every reader's fallback) — on the final id.
        run_tz = self.task.user_tz or _state.get_user_tz(self.task.created_by or "")
        if run_tz:
            _state.set_session_user_tz(self.session_id, run_tz)
        # A run's first prompt carries the time and parallel-activity
        # lines a dashboard turn carries: a headless engine stamps them
        # at its own turn site, an interactive one is handed them here.
        # A check's judge judges the work and gets neither.
        self.stamp_first_prompt = not task_kinds.of(self.task).judge
        self.engine_prompt = self.prompt
        # A session resuming nothing takes the chat's pending history seed
        # (a move on a summary, a removed machine, a fresh round's own): its
        # first prompt carries the digest, its row stays the round's prompt.
        # One that resumes, rides a warm session or rebuilds from its rows
        # keeps the seed.
        await self._claim_seed()
        if cast("AgentConfig", self.agent_cfg).interactive:
            # The chat's terminal hold, BEFORE the spawn: a continue
            # round arriving now waits for this round and its close
            # instead of borrowing the terminal being spawned.
            self.terminal_hold = await interactive.hold_terminal(self.chat_id)
            # The interactive session is keyed to the run chat (the remote
            # start passes chat_id=config.chat_id to its registration).
            # task_config_builder doesn't set it (the headless pump gets chat_id
            # directly), so set it here — without it the transcript tailer
            # short-circuits on an empty chat_id and the completion watcher never
            # fires (the run hangs) + nothing persists.
            cast("AgentConfig", self.agent_cfg).chat_id = self.chat_id
            await run_db(task_store.update_chat, self.chat_id, execution_mode="interactive")
            if self.stamp_first_prompt:
                self.engine_prompt = await runner._interactive_prelude(
                    self.prompt, run_tz, self.session_id)
            # An engine whose TUI takes the cold prompt as a launch argument
            # (Codex auto-runs it after MCP warm) gets it there; the others
            # get it via the PTY flush in the watcher.
            from core.session.session_manager import get_layer_capabilities
            _rc = get_layer_capabilities(cast("AgentConfig", self.agent_cfg).execution_path or "")
            # A digest is lines: it is pasted at the first submit, never a
            # launch argument.
            if _rc is not None and _rc.runtime.interactive_first_prompt_via_argv and not self.seed_digest:
                cast("AgentConfig", self.agent_cfg).interactive_first_prompt = self.engine_prompt
                self.first_prompt_in_argv = True
                # The TUI journals the launch argument as its first user
                # line: noted before the spawn, so the first tail skips it
                # (the prompt's row is the run's); a start that fails takes
                # the note back (``_start_session``).
                from core.session.transcript_tool_events import note_sent_prompt
                note_sent_prompt(self.chat_id, self.engine_prompt, owner=self.session_id)

    async def _claim_seed(self) -> None:
        """The chat's pending seed for a session that resumes nothing,
        claimed on the chat's lane with its one-time card
        (``core/session/history_seed``): ahead of a headless first prompt,
        or kept for a terminal's first submit (``_start_session``)."""
        from core.events import chat_writer
        from core.session import history_seed
        self.seed_digest = ""
        cfg = cast("AgentConfig", self.agent_cfg)
        if cfg.resume or self.reused_warm or runner._rebuilds_from_rows(cfg):
            return
        if cfg.interactive:
            self.seed_digest, _notice = await chat_writer.submit(self.chat_id, functools.partial(
                history_seed.consume_pending_seed_digest, self.chat_id,
                history_seed.TERMINAL_SEED_MAX_CHARS), label="task_seed")
            return
        self.engine_prompt, _notice = await chat_writer.submit(self.chat_id, functools.partial(
            history_seed.consume_pending_seed, self.chat_id, self.prompt), label="task_seed")

    def _prompt_row_job(self) -> "asyncio.Future[int]":
        """The prompt's row submitted on the chat's lane (its rows must land
        in order; the search row rebuild runs off the loop with it): the
        card the dashboard draws, with the meta naming the agent the prompt
        came from. An interactive run's terminal journals the same text and
        the tailer skips it (the note made where the prompt is typed)."""
        from core.events import chat_writer
        if self.reopened is not None:
            from services.scheduler import continue_pass
            return chat_writer.submit(
                self.chat_id, functools.partial(continue_pass.write_wake_row, self.chat_id,
                                                self.wake_text),
                label="continue_wake",
            )
        meta = lanes.prompt_row_meta(self.task.on_complete_agent, self.task.agent)
        return chat_writer.submit(
            self.chat_id,
            functools.partial(task_store.add_chat_message, self.chat_id, "user", self.prompt,
                              event_data=json.dumps(meta)),
            label="task_prompt",
        )

    async def _persist_prompt_row(self) -> None:
        """The prompt's row in the chat, behind the round's start."""
        self.prompt_row_id = await self._prompt_row_job()

    async def _start_session(self) -> None:
        """Step 3 and 4: the session started (unless reused) and marked a
        task session."""
        from core.session import session_state as _state
        # 3. Start session via execution layer (skipped when the round
        #    rides an already-warm session — see _try_reuse_warm_session)
        if not self.reused_warm:
            if cast("AgentConfig", self.agent_cfg).resume and self.prompt_row_id and runner._rebuilds_from_rows(cast("AgentConfig", self.agent_cfg)):
                cast("AgentConfig", self.agent_cfg).extra_env["_RESUME_SKIP_ROW"] = str(self.prompt_row_id)
            self.start_asked = True
            try:
                await cast("ExecutionLayer", self.layer).start_session(self.session_id, cast("AgentConfig", self.agent_cfg))
            except BaseException as e:
                if self.first_prompt_in_argv:
                    # The launch argument's note stood for a journal line
                    # that never comes, and no session registered to drop it.
                    from core.session.transcript_tool_events import drop_sent_prompt
                    drop_sent_prompt(self.chat_id, self.engine_prompt, owner=self.session_id)
                if isinstance(e, dead_session.SessionHeld):
                    # A person's terminal of the lane took the id while this
                    # round started: the round closes nothing of it and says so.
                    self.not_started = True
                    raise RuntimeError(interactive.TERMINAL_HOLDS_LANE) from e
                raise
            from core.session import interactive_registry
            self.own_terminal = interactive_registry.get(self.session_id)
            if self.seed_digest and self.own_terminal is not None:
                # Pasted ahead of the first prompt at its first submit.
                self.own_terminal.set_pending_seed(self.seed_digest)
        self.session_started = True

        # 4. Mark as task session so /v1/session/current excludes it.
        _state._sessions.setdefault(self.session_id, {"created": True, "message_count": 0})
        _state._sessions[self.session_id].update({
            "is_task": True,
            "client_type": session_kind.TASK.name,
            "agent": self.task.agent,
            "last_active": shared.now_iso(),
            **({"check": True} if task_kinds.of(self.task).judge else {}),
        })
        _state._save_sessions()

    async def _drive_turn(self) -> None:
        """Steps 5 and 6: the turn driven to its end."""
        from core.events.stream_pump import ChatStreamPump, _active_pumps
        from core.events.task_producer import task_produce
        from core.session.session_state import get_permission_queue
        # 5/6. Drive the turn to completion.
        if cast("AgentConfig", self.agent_cfg).interactive:
            # Interactive task: NO pump/producer — a PTY emits bytes, not
            # CommonEvents. Inject the first prompt (Claude via PTY;
            # Codex rode the launch argv) and wait for the turn-end signal:
            # the transcript/rollout tailer fires interactive_session's
            # on_turn_complete (gated bg-empty + min-turn-time). The tailer
            # also persists the turns to chat_messages, so the shared
            # output collection, the run's end and its delivery below Just Work.
            await interactive._run_interactive_task(
                self.session_id, self.chat_id, self.engine_prompt, self.first_prompt_in_argv, run_id=self.run_id,
            )
            from core.session import interactive_session
            self.terminal_ending = interactive.terminal_ending(interactive_session.get(self.session_id))
        else:
            # 5. Create event queue + launch producer
            event_queue: asyncio.Queue = asyncio.Queue()
            # The task's timeout bounds how long the run waits for the
            # background work its turn left running (commands and
            # subagents alike), never below today's floors and never past
            # the per-turn ceiling the stall watchdog reaps at.
            bg_wait = float(min(max(self.task.timeout_seconds or 600, 600),
                                config.CLAUDE_TIMEOUT))
            producer = asyncio.create_task(
                task_produce(
                    cast("ExecutionLayer", self.layer), self.session_id, self.prompt, event_queue, self.run_id,
                    broadcast_fn=runner._broadcast, settle_timeout=30.0,
                    bg_cmd_ceiling=bg_wait, bg_sub_ceiling=max(bg_wait, 1800.0),
                    inject_time=self.stamp_first_prompt,
                )
            )

            # 6. Create pump, register in _active_pumps, and run to completion.
            # Registration allows dashboard WS to attach for live streaming.
            perm_queue = get_permission_queue(self.session_id)
            # The usage goes to whoever pays (``core/config/spender.py``, the
            # person the build bound the seat to): a person's own task on a
            # Shared-only agent is the agent's. No await before the pump is
            # registered: the producer already runs.
            from core.config import spender
            payer = spender.Spender(getattr(self.agent_cfg, "subscription_user_sub", "") or None, "run")
            self.pump = ChatStreamPump(
                chat_id=self.chat_id,
                session_id=self.session_id,
                producer=producer,
                event_queue=event_queue,
                perm_queue=perm_queue,
                scope=spender.bucket(payer, self.task.scope),
                source_type=session_kind.TASK.source_type,
            )
            # The turn's open-turn row names the run, so a turn the platform
            # cuts is this run's to reopen.
            self.pump.run_id = self.run_id
            self.pump.fee_person = lanes.lane_typist(self.task)   # whose limit its tools' fees count in
            # After its one round on another account, a limit fails the run
            # with its card, as before.
            self.pump.limit_round_taken = bool(self.limit_rounds)
            _active_pumps[self.chat_id] = self.pump
            self.pump.start()
            # Run to completion under the stall watchdog (reaps a wedged
            # turn instead of holding the run "generating" forever).
            await lanes._watch_task_pump(
                self.layer, self.pump, self.run_id, self.chat_id, self.session_id,
                on_parked=lambda: lanes.tell_run_parked(self.task, self.chat_id))

    async def _await_meeting(self) -> str | None:
        """Step 6b: a meeting the agent started, waited out (ten minutes
        at most). Answers its id."""
        # 6b. If the agent started a meeting, wait for it to conclude.
        # The meeting pump starts after the task pump clears (orchestrator
        # checks is_done). We poll the DB for the meeting status.
        active_meeting = await asyncio.to_thread(
            task_store.get_active_meeting_for_chat, self.chat_id
        )
        completed_meeting_id: str | None = None
        if active_meeting:
            completed_meeting_id = active_meeting["id"]
            logger.info("Task %s: waiting for meeting %s to conclude", self.run_id, completed_meeting_id)
            meeting_wait_start = time.monotonic()
            while True:
                await asyncio.sleep(2)
                m = await asyncio.to_thread(task_store.get_meeting, completed_meeting_id)
                if not m or meeting_status.is_terminal(m["status"]):
                    break
                if time.monotonic() - meeting_wait_start > 600:
                    logger.warning("Task %s: meeting %s wait timed out after 10min", self.run_id, completed_meeting_id)
                    break
            logger.info("Task %s: meeting %s finished", self.run_id, completed_meeting_id)
        return completed_meeting_id

    def cost_of_round(self, chat_row: dict | None) -> float:
        """What the run's chat spent since this round opened."""
        return max(0.0, float((chat_row or {}).get("total_cost") or 0) - self.cost_before)

    async def _read_verdict(self, completed_meeting_id: str | None) -> None:
        """Step 7 and 8: the chat's cost and abort state, the output, and
        what the run's verdict reads (``run_end.of_turn``, at its end): the
        turn's ending, a usage limit, an engine error."""
        from storage.pg import run_db
        # 7. The round's cost: what the chat spent since the round opened
        # (the pump saved the chat's running total).
        chat_row = await run_db(task_store.get_chat, self.chat_id)
        self.task_total_cost = self.cost_of_round(chat_row)
        # A user watching the lane pressed Stop mid-turn (WS abort set the
        # flag; step 1 cleared any stale one). The run itself completed —
        # partial output is persisted — but the delegating agent must see
        # "user_interrupted", not a clean completion.
        self.final_status, self.session_kept_warm = lanes._post_run_session_action(chat_row)
        await self._close_after_interrupt()
        await self._collect_output(completed_meeting_id)
        self._engine_failure()

    async def _close_after_interrupt(self) -> None:
        """A Stop mid-turn: the session closed unless it was kept warm."""
        if self.final_status == run_status.USER_INTERRUPTED and self.layer is not None:
            if self.session_kept_warm:
                logger.info(
                    "Task %s: graceful abort — keeping session "
                    "%s warm on lane chat %s",
                    self.run_id, self.session_id[:8], self.chat_id[:8]
                )
            else:
                try:
                    await self.layer.close_session(self.session_id)
                except Exception:  # noqa: BLE001  # closing an aborted run's session
                    logger.debug(
                        "Task %s: post-abort close_session failed", self.run_id,
                        exc_info=True,
                    )

    async def _collect_output(self, completed_meeting_id: str | None) -> None:
        """The output: a meeting's last summary, else the run's own rows."""
        # 8. Collect output text for the on-complete delivery payload.
        # For meetings: use the moderator's final summary (not the entire
        # transcript which would overwhelm the parent with redundant text).
        if completed_meeting_id:
            meeting_data = await asyncio.to_thread(task_store.get_meeting, completed_meeting_id)
            turns = await asyncio.to_thread(task_store.get_meeting_turns, completed_meeting_id)
            moderator = (meeting_data or {}).get("moderator", "")
            mod_turns = [t for t in (turns or []) if t.get("agent") == moderator and t.get("content")]
            self.final_output = mod_turns[-1]["content"] if mod_turns else lanes._collect_task_output(self.chat_id, self.output_cursor)
        else:
            self.final_output = lanes._collect_task_output(self.chat_id, self.output_cursor)

    def _engine_failure(self) -> None:
        """The turn's typed ending, a usage-limit notice and an engine error
        on the verdict."""
        # A turn that ended short (a decline, a limit, an error, an exit,
        # a silence, a loss) carries its typed ending on the pump: the run
        # failed for that reason, whatever an abort flag on the chat says.
        # A ``stopped`` ending is the person's Stop (a review turn or a
        # queued message met the process the abort ended): the run reads
        # as interrupted, never as failed, and the ending only reaches the
        # delegating agent's callback as its note.
        self.ending = (getattr(self.pump, "last_ending", None) if self.pump is not None
                       else self.terminal_ending)
        self.engine_ending = (self.ending if self.ending is not None
                         and self.ending.reason != turn_ending.STOPPED else None)
        if (self.ending is not None and self.engine_ending is None
                and self.final_status == run_status.COMPLETED):
            self.final_status = run_status.USER_INTERRUPTED
        if self.engine_ending is not None and self.final_status in (
                run_status.COMPLETED, run_status.USER_INTERRUPTED):
            self.final_status = run_status.FAILED
            logger.warning("Task run %s ended by the engine: %s", self.run_id, self.engine_ending.summary())

        # A run killed by a provider usage limit streams the limit notice
        # as a clean result text — without this check it lands as a
        # deceptive `completed` with the notice as output (an interactive
        # run has no pump, so no typed ending).
        self.limit_line = (
            lanes._limit_notice(self.final_output) if self.final_status == run_status.COMPLETED else None
        )
        if self.limit_line:
            self.final_status = run_status.FAILED
            logger.warning(
                "Task run %s stopped on a provider usage limit: %s",
                self.run_id, self.limit_line
            )

        # A run whose stream DIED on an engine/provider error (claude
        # is_error result — e.g. "Not logged in"; codex turn failure —
        # e.g. a cross-engine model 400) used to land as a deceptive
        # `completed` with empty (or error-text) output and $0 cost.
        # The pump breaks its loop on the ERROR event and records the
        # message — terminal by construction, so consult it exactly like
        # the limit notice. Empty output alone NEVER fails a run.
        self.run_error = None
        if self.final_status == run_status.COMPLETED and not self.limit_line:
            self.run_error = (getattr(self.pump, "last_error", "") or "").strip() or None
            if self.run_error:
                self.final_status = run_status.FAILED
                logger.warning(
                    "Task run %s failed on an engine error: "
                    "%s", self.run_id, self.run_error[:300]
                )
        # The engine's own stop: a check that did not pass is a verdict
        # (``run_end.of_turn``), never a turn cut short.
        self.cut_short = (self.engine_ending.reason if self.engine_ending is not None
                     else turn_ending.LIMIT if self.limit_line
                     else turn_ending.ERROR if self.run_error else "")

    async def _stamp_end(self) -> None:
        """The run's end through the one owner (``run_end``): the row, the
        stream's last frame, the page, then the delegating agent's result."""
        duration_ms = int((time.monotonic() - self.start) * 1000)
        # Work the run left running: the idle reaper spares its session, and
        # the run row says so. A Docker tool's job has no session and counts too.
        from core.session import background_leash
        from storage.mcp import tool_job_store
        from storage.pg import run_db
        self.background_pending = (background_leash.background_pending_count(self.session_id)
                                   + await run_db(tool_job_store.count_running_in_session, self.session_id))
        if self.background_pending:
            logger.warning(
                "Task %s finishing with %s still running",
                self.run_id[:8], background_leash.pending_summary(self.session_id)
            )
        fields = dict(
            background_pending=self.background_pending,
            output_text=self.final_output[:10000] if self.final_output else "",
            completed_at=shared.now_iso(),
            duration_ms=duration_ms,
            session_id=self.session_id,
            cost_usd=self.task_total_cost if self.task_total_cost > 0 else None,
            chat_id=self.chat_id,
        )
        self.final_status, ending = await run_end.of_turn(
            self.run_id, self.engine_ending,
            stopped=self.final_status == run_status.USER_INTERRUPTED,
            limit_line=self.limit_line, error=self.run_error, **fields)
        if self.engine_ending is not None and not self.final_output:
            self.final_output = self.engine_ending.line()
        elif ending.who is run_end.Who.FAILED and not self.final_output:
            # Pre-output engine failure: deliver a clearly-marked
            # NON-EMPTY terminal so a delegating agent sees the failure
            # (not an empty bubble) and doesn't re-delegate — twin of
            # the exception path's fail_output synthesis.
            self.final_output = (
                f'⚠ Task "{self.task.name}" failed on an engine error: '
                f'{ending.body[:300]}'
            )
        row = await run_end.end(self.run_id, ending, task=self.task, chat_id=self.chat_id,
                                report=self._deliver_result, shape=self._report_shape())
        self.row_ended = True
        if row is None:
            # Another end won (a Stop on the run, the stranded sweep): it
            # wrote the verdict and its report.
            self.result_delivered = True
        logger.info(
            "Task ended: run=%s, task=%s, status=%s, duration=%sms",
            self.run_id, self.task.id, row["status"] if row else "ended before", duration_ms
        )
        # Shared-library turn-end reconcile (see ChatStreamPump): a worker
        # or scheduled run that deleted/wrote inside a library in its
        # sandbox gets it propagated now, not at the next 5-min sweep.
        try:
            from services.knowledge import library_projector
            library_projector.schedule_reconcile_for_agent(self.task.agent)
        except Exception:  # noqa: BLE001  # the library reconcile is scheduled best effort, the run is done
            pass

    def _report_shape(self) -> dict:
        """The report's shape as the run's end knows it (``run_end.shape_of``)."""
        return run_end.shape_of(
            self.final_status, self.final_output, worker_chat_id=self.chat_id,
            output_cursor=self.output_cursor, prompt_row_id=self.prompt_row_id,
            run_started_at=self.run_started_at, ending=self.ending,
            background_pending=self.background_pending, cut_short=self.cut_short,
            turn_end_cursor=self.turn_end_cursor)

    async def _deliver_result(self) -> None:
        """The run's result to its delegating agent, once its end won. The
        verdict stands from here: a raise in the delivery is delivered again
        by ``failed``, never stamped a failure."""
        self.row_ended = True
        await delivery._deliver_task_result(
            self.task, self.final_status, self.final_output,
            worker_chat_id=self.chat_id, output_cursor=self.output_cursor,
            prompt_row_id=self.prompt_row_id, prompt_text=self.prompt,
            run_started_at=self.run_started_at, ending=self.ending,
            run_id=self.run_id, background_pending=self.background_pending,
            cut_short=self.cut_short, turn_end_cursor=self.turn_end_cursor,
        )
        self.result_delivered = True

    def leave_for_recovery(self) -> bool:
        """A shutdown that leaves a re-adoptable remote turn running:
        True when the cancel is re-raised with the run left as it is."""
        self.user_stop = self.run_id in shared._user_cancelled_runs
        # Read, not taken: the mark stays until the frame retires
        # (``runner._retire``), so a second cancel while the run ends finds it.
        self.platform_reason = shared._platform_interrupts.get(self.run_id)
        # Graceful shutdown of a re-adoptable remote turn: LEAVE the run
        # running and DON'T close the satellite session — the CLI keeps
        # working, and after restart defer_orphaned_runs parks it +
        # sessions_alive re-adopts it (Mode C). Suppress the pump's
        # durable flush so the recovery replay doesn't duplicate content.
        if drain.stopping() and not self.user_stop and self.platform_reason is None:
            # (a follow-up still at the lane gate has no turn of its own:
            # the chat's pump is another turn's)
            if self.round_opened and run_recovery.is_recovery_eligible(self.chat_id):
                # The machine keeps the turn: nothing of it is written here.
                from core.events.stream_pump import suppress_recovery_flush
                suppress_recovery_flush(self.chat_id)
            logger.info(
                "Shutdown: leaving run %s running for the restart (chat=%s)",
                self.run_id, self.chat_id
            )
            return True
        return False

    def cut_by_the_stop(self, e: Exception) -> bool:
        """A failure the platform's stop caused, which the boot takes up
        again: any raise once the platform is going down, but one after the
        run's verdict, a terminal its person closed, a follow-up the lane
        gate ended and a run no machine could take, which end as they would."""
        if not drain.stopping() or self.row_ended:
            return False
        if isinstance(e, (lanes.LaneNotStarted, placement.PlacementRefused)):
            return False
        return not (isinstance(e, interactive._InteractiveSessionDied) and e.had_viewer)

    async def cancelled(self) -> None:
        """The cancel's end: the verdict, the session closed, the seat back,
        the delegating agent told."""
        row, told = None, None
        if self.row_ended:
            logger.info(
                "Task %s: cancelled after the run ended — the verdict stands", self.run_id
            )
        elif self.user_stop:
            told = (run_status.USER_INTERRUPTED,
                    f'⚠ Delegated task "{self.task.name}" was stopped by the user before it finished.',
                    self._lane_of_round())
            row = await run_end.end(
                self.run_id, run_end.stopped_by_person(
                    completed_at=shared.now_iso(),
                    duration_ms=int((time.monotonic() - self.start) * 1000)),
                task=self.task, chat_id=self.chat_id, shape=run_end.result_shape(told[0], told[1], **told[2]))
        else:
            # A cancellation the user never asked for (stall-reap,
            # shutdown, a cancelled pump task) is a platform failure —
            # never stamp it "cancelled", the runs page must be able to
            # tell the two apart.
            reason = self.platform_reason or (
                "Stopped when the platform stopped" if drain.stopping() else "Stopped by the platform")
            told = (run_status.FAILED, f'⚠ Delegated task "{self.task.name}" failed: {reason}',
                    {"lane_chat_id": self.chat_id})
            row = await run_end.end(
                self.run_id, run_end.failed(
                    reason, completed_at=shared.now_iso(),
                    duration_ms=int((time.monotonic() - self.start) * 1000)),
                task=self.task, chat_id=self.chat_id, shape=run_end.result_shape(told[0], told[1], **told[2]))
        if self.user_stop and self.pump is not None:
            # A person's Stop reaches the round's turn before its session
            # closes: the pump reads its end as stopped, never as a machine
            # that was lost.
            from core.session import chat_rebuild
            chat_rebuild.mark_stopped(self.pump, by=chat_rebuild.STOP_BY_PERSON)
            chat_rebuild.note_stopped(self.chat_id, self.session_id, by=chat_rebuild.STOP_BY_PERSON)
        if self.layer is not None and not self.not_started:
            # The producer stops before its session closes: a Direct LLM
            # stream is a task of this process that a close leaves running.
            with contextlib.suppress(Exception):
                await self.layer.abort(self.session_id)
        if self.owns_the_ids_terminal():
            await interactive._close_interactive_task_session(self.session_id)
        if self.layer is not None and not self.not_started:
            await self.layer.close_session(self.session_id)
        if (self.agent_cfg is not None and not self.session_started and not self.reused_warm
                and not self.seat_released):
            # Built, never bound — as on the failure path below.
            from core.config.config_builder import release_config_seat
            release_config_seat(self.session_id, self.agent_cfg)
        logger.info(
            "Task cancelled: run=%s (user=%s, "
            "platform_reason=%s)",
            self.run_id, self.user_stop, self.platform_reason or 'none'
        )
        # The delegating agent is told the run ended, else its delegate badge
        # spins "running" and, with no result, it may delegate again: when
        # the end's statement wrote the report owed (its row's delegator, a
        # callback registered after the start too). While the platform stops
        # the report stays owed with its shape, and the boot sends it. A
        # person's Stop reports "user_interrupted" with the lane's collection
        # (its settle collects the partial output and a redirect message).
        if (row is not None and told is not None and row.get("first_end") and row.get("owes")
                and not drain.stopping() and not self.result_delivered):
            await delivery._deliver_task_result(self.task, told[0], told[1], run_id=self.run_id, **told[2])

    async def failed(self, e: Exception) -> None:
        """A failure's end: the verdict, the session closed, the seat back, the
        delegating agent told, the page, the retry."""
        from storage.pg import run_db
        # A dead PTY on a watched interactive worker = the user closed or
        # killed the CLI deliberately — report user_interrupted, don't retry,
        # don't page anyone about a "failure".
        self.user_stop = isinstance(e, interactive._InteractiveSessionDied) and e.had_viewer
        from core.concurrency_scan import SlotWaited
        if isinstance(e, (placement.PlacementRefused, SlotWaited)):
            # No machine took the run, or no place came in time: a refusal, no crash.
            logger.warning("Task refused: run=%s, task=%s: %s", self.run_id, self.task.id, e)
        else:
            logger.exception("Task failed: run=%s, task=%s: %s", self.run_id, self.task.id, e)
        row = None
        if self.row_ended:
            logger.info(
                "Task %s: failure after the run ended — the verdict stands", self.run_id
            )
        else:
            fields = dict(completed_at=shared.now_iso(),
                          duration_ms=int((time.monotonic() - self.start) * 1000),
                          chat_id=self.chat_id)
            row = await run_end.end(
                self.run_id,
                run_end.stopped_by_person(**fields) if self.user_stop else run_end.failed(str(e), **fields),
                task=self.task, chat_id=self.chat_id,
                shape=self._result_shape(
                    run_status.USER_INTERRUPTED if self.user_stop else run_status.FAILED,
                    self._failure_words(e)))
            if row is None:
                # Another end won: its verdict and its report stand.
                self.result_delivered = True
        # A follow-up the lane gate ended closes nothing: the session runs on.
        if self.owns_the_ids_terminal():
            await interactive._close_interactive_task_session(self.session_id)
        if self.layer is not None and not self.not_started:
            await self.layer.close_session(self.session_id)
        if (self.agent_cfg is not None and not self.session_started and not self.reused_warm
                and not self.seat_released):
            # Built, never bound: close_session above found no binding to
            # release, so the seat would stay taken until a restart. A live
            # session's binding under the id stays.
            from core.config.config_builder import release_config_seat
            release_config_seat(self.session_id, self.agent_cfg, keep_binding=self.not_started)

        if self.result_delivered:
            logger.info(
                "Task %s: result already delivered — skipping the "
                "failure re-delivery (post-delivery cleanup error)", self.task.id
            )
        elif self.row_ended:
            # The delivery itself raised after the verdict: the report is
            # still owed with the success path's shape, and its one sender
            # sends it (a send that went through finds it sent). The run
            # did not fail, and a synthesized "failed" would make the
            # delegating agent re-delegate a completed task.
            await run_end.send(self.run_id, shape=self._report_shape(), output=self.final_output,
                               prompt_text=self.prompt, task=self.task)
        else:
            # Collect whatever output was saved before the error; if none
            # (a pre-turn failure — bad config / dead process / offline
            # target), deliver a clearly-marked NON-EMPTY terminal so the
            # delegating agent sees the failure (not an empty bubble) and
            # doesn't re-delegate. Delegate-only via _deliver_task_result's
            # on_complete gate; harmless for plain tasks.
            # A round that never opened wrote nothing: the lane's rows are
            # other rounds'.
            collected = (lanes._collect_task_output(self.chat_id, self.output_cursor)
                         if self.round_opened and not self.not_started else "")
            if collected and not self.turn_done and not self.turn_end_cursor:
                with contextlib.suppress(Exception):
                    self.turn_end_cursor = await run_db(task_store.get_last_chat_message_id, self.chat_id)
            # The lane gate ended it before its round opened: nothing ran,
            # so nothing failed.
            fail_output = collected or self._failure_words(e)
            await delivery._deliver_task_result(
                self.task, run_status.USER_INTERRUPTED if self.user_stop else run_status.FAILED, fail_output,
                run_id=self.run_id, **self._lane_of_round(),
                # The turn died half way after writing something: what it
                # wrote is not its report.
                cut_short=(turn_ending.EXITED
                           if collected and not self.turn_done and not self.user_stop else ""),
                turn_end_cursor=self.turn_end_cursor,
            )

        # A retry is for a run that failed — never for a cleanup failure
        # after the verdict, which would run a completed task again.
        if (self.attempt < self.task.retry.max_attempts and not self.user_stop and not self.row_ended
                and row is not None):
            logger.info(
                "Retrying task %s "
                "(attempt %s/%s)",
                self.task.id, self.attempt + 1, self.task.retry.max_attempts
            )
            await asyncio.sleep(self.task.retry.delay_seconds)
            await runner._execute_task(
                self.task, trigger_type=self.trigger_type,
                trigger_source=self.trigger_source, attempt=self.attempt + 1,
                trigger_payload=self.trigger_payload,
            )

    def _failure_words(self, e: Exception) -> str:
        """A failed run's result when its lane holds none of its output."""
        if self.user_stop:
            return f'⚠ Delegated task "{self.task.name}" was stopped by the user.'
        if isinstance(e, lanes.LaneNotStarted):
            return f'⚠ Delegated task "{self.task.name}" was not started: {e}'
        return f'⚠ Delegated task "{self.task.name}" failed: {e}'

    def _result_shape(self, status: str, words: str) -> dict:
        """The shape of this run's result, its lane as ``_lane_of_round``
        names it: what its end hands the statement, so a send that never
        happens in this process sends what this one would."""
        return run_end.result_shape(status, words, **self._lane_of_round())

    def _lane_of_round(self) -> dict:
        """How a result of this run names its lane: with the lane's
        collection once the round opened (its cursor is taken), by its chat
        alone before that or when a lane gate ended it
        (``delivery._deliver_task_result``)."""
        if not self.round_opened or self.not_started:
            return {"lane_chat_id": self.chat_id}
        return {"worker_chat_id": self.chat_id, "output_cursor": self.output_cursor,
                "prompt_row_id": self.prompt_row_id, "prompt_text": self.prompt,
                "run_started_at": self.run_started_at}

    def release(self) -> None:
        """The ``finally``: the session's index entry, the terminal hold, the
        report window."""
        from core.session import session_state as _state
        # Reap the task's in-memory session-index entry (added at the top of
        # runner._execute_task and again by _start_session). Task sessions
        # were never removed, so _sessions leaked one is_task entry per run — growing
        # index.json unboundedly and (pre-fix) poisoning the recency lookups
        # that /v1/session/current + /v1/location/request used to do. The live
        # process is already closed by the layer, and any callback re-binds via
        # the persistent chat_id (not this entry), so dropping it here is safe.
        # Idempotent under retries (the retry's _run_task already popped it).
        # EXCEPT after a graceful abort: the session was deliberately left
        # warm, so its entry must survive for the idle reaper +
        # /v1/session/current until the layer actually closes it.
        if (not self.session_kept_warm and self.borrowed is None and not self.not_started
                and _state._sessions.pop(self.session_id, None) is not None):
            _state._save_sessions()
        if self.terminal_hold is not None:
            self.terminal_hold.release()
        lanes.free_lane(self.chat_id, self.lane_claim)
        from services.remote import chat_reload
        if not self.not_started:
            chat_reload.drop_task_round(self.session_id)
        lanes.release_report(*self.report_keys)
        # The one-time task's row is the frame's to retire (_run_task):
        # this finally never runs for a run cancelled before admission.

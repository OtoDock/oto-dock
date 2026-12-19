"""The rounds a task run adds to its first turn on its own (``TaskRun``'s
base): a switch of its account and the round after a usage limit, each a
resume of the run's session in the same chat."""

import functools
import json
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from services.scheduler import lanes, shared
from storage import database as task_store

if TYPE_CHECKING:
    from core.events.stream_pump import ChatStreamPump
    from core.session.interactive_session import InteractiveSession
    from services.remote.remote_status import ChatPlace

logger = logging.getLogger("otodock.scheduler")


class TaskRounds:
    """The rounds of ``TaskRun`` after its first turn. The run's state lives
    on ``TaskRun``; these name the parts they read."""

    run_id: str
    session_id: str
    chat_id: str
    output_cursor: int
    task: shared.TaskDefinition
    pump: "ChatStreamPump | None"
    limit_rounds: int
    chat_place: "ChatPlace | None"
    round_nudge: str
    prompt: str
    engine_prompt: str
    reused_warm: bool
    lane_reaped: bool
    first_prompt_in_argv: bool
    stamp_first_prompt: bool
    session_started: bool
    start_asked: bool
    own_terminal: "InteractiveSession | None"
    _turn_ended_clean: Callable[[], bool]
    _spawn_and_drive: Callable[[], Awaitable[None]]

    async def _switch_rounds(self) -> None:
        """The rounds the run's own account switch asked for
        (``chat_reload.take_task_round``): after a turn that ended clean and
        did not end on a usage-limit notice, each closes the session and
        resumes it on the account, in the same chat, under the chain bound;
        the run's cursor stays the first round's, so its one result covers
        every round."""
        from services.remote import chat_reload
        from storage.pg import run_db
        rounds = 0
        while (pending := chat_reload.take_task_round(self.session_id)) is not None:
            if not self._turn_ended_clean() or rounds >= chat_reload.CHAIN_MAX:
                logger.info("Task %s: its account switch is kept for its next start, the "
                            "turn did not end clean or the chain is full", self.run_id)
                return
            text = await run_db(lanes._collect_task_output, self.chat_id, self.output_cursor)
            if lanes._limit_notice(text):
                logger.info("Task %s: its account switch is kept for its next start, the "
                            "turn ended on a usage limit", self.run_id)
                return
            rounds += 1
            await self._next_round(*pending)

    async def _limit_round(self) -> None:
        """A turn a usage limit cut, which another account can take on (the
        pump asked ``pool_limits.limit_continues`` and showed no card): one
        next round of the run, on the account the new start picks (the limit
        rests the old one), with the platform's words. The run is not failed
        or reported for it. One per run: a limit in that round fails it as
        before, and so does a run past its chain bound."""
        from services.remote import chat_reload
        from storage import remote_store
        from storage.pg import run_db
        pump = self.pump
        if pump is None or not getattr(pump, "limit_continues", False) or self.limit_rounds:
            return
        stopped = chat_reload._bound(
            self.chat_id, await run_db(remote_store.reloads_since_person, self.chat_id), run=True)
        if stopped:
            pump.limit_continues = False
            logger.info("Task %s: no round after its limit: %s", self.run_id, stopped)
            await self._limit_card(pump)
            return
        self.limit_rounds = 1
        logger.info("Task %s: a usage limit cut its turn, it continues on another account", self.run_id)
        await chat_reload.note_limit_round(self.chat_id)
        await self._round_on(chat_reload.LIMIT_NUDGE)

    async def _limit_card(self, pump) -> None:
        """The limit's card in the run's chat, which the pump left out when it
        expected a round on another account."""
        from core.events import chat_writer
        from core.events.stream_pump import turn_ended_block
        from ws import wire_events as wire
        ending = getattr(pump, "last_ending", None)
        if ending is None:
            return
        await chat_writer.submit(self.chat_id, functools.partial(
            task_store.add_chat_message, self.chat_id, "event", "", event_type=wire.SYSTEM,
            event_data=json.dumps(turn_ended_block(ending))), label="limit_card")

    async def _next_round(self, reason: str, said: list[str]) -> None:
        """One round of the run's own: the chat told, the session closed as
        a model change closes it (``lanes._close_for_model_change``) and
        the conversation resumed with the platform's nudge, where the first
        round ran, the config built again (the choices read anew)."""
        from services.remote import chat_reload
        await chat_reload.note_round(self.chat_id, reason, said)
        await self._round_on(chat_reload.resume_nudge(reason, said))

    async def _round_on(self, nudge: str) -> None:
        """The next round's start with ``nudge`` (``_next_round``,
        ``_limit_round``)."""
        from services.remote import remote_status
        from storage.pg import run_db
        row = await run_db(task_store.get_chat, self.chat_id) or {}
        # Where round one left the record: this round resumes it there.
        self.chat_place = remote_status.chat_place(row)
        self.round_nudge = nudge
        self.prompt = self.engine_prompt = self.round_nudge
        self.task = self.task.model_copy(update={
            "continue_session": self.session_id, "respawn_for_model": True,
            "target_machine": row.get("execution_target") or self.task.target_machine,
        })
        self.reused_warm = False
        self.lane_reaped = False
        self.first_prompt_in_argv = False
        self.stamp_first_prompt = False
        self.session_started = self.start_asked = False
        self.own_terminal = None
        await self._spawn_and_drive()

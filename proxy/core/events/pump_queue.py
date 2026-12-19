"""The inputs a running pump takes besides engine events: the plan's implement message
on its own queue, a steer the engine took mid-turn, the chat's queued turn, the artifact
interactions, and the queues' close."""

import asyncio
import functools
import logging

from core.events import chat_writer, input_queue
from core.events.common_events import (
    ENGINE_TURN_SENT,
    QUEUE_TURN,
    CommonEvent,
    TurnInput,
)
from core.events.pump_persist import PumpPersistMixin
from core.events.stored_wakes import store_chat_wake
from core.session.session_state import SystemPrompt, built_role
from storage.pg import run_db
from ws import wire_events as wire

# A pump-internal event (never a layer's): a message the engine took into
# the running turn, put on the pump's own event queue by ``record_steer`` so
# its row lands in stream order. ``{"item": QueuedInput, "extra_meta",
# "frame_extra"}``.
STEER_ACCEPTED = "steer_accepted"
# Its twin for an approved button's note the engine took (``record_press_steer``):
# ``{"interaction": dict}``, recorded as the app's own row.
PRESS_STEERED = "press_steered"

#: A drained batch's state on its ``QUEUE_TURN`` event: ``SUBMITTED`` once the
#: pump has put the write of its rows on the lane (from then on the batch is
#: the turn's), ``VOID`` when its producer took it back before that (the pump
#: then skips the event).
SUBMITTED = "submitted"
VOID = "void"

logger = logging.getLogger("otodock")


class PumpQueueMixin(PumpPersistMixin):
    """The inputs a running pump takes besides engine events, and the queues' close."""

    _recovery_eligible: bool | None
    sending: SystemPrompt | None

    # Cap the pump's own list (the plan's implement message).
    _QUEUE_CAP = 64

    # queue_message's refusal of a closed queue (-1 is the cap).
    QUEUE_CLOSED = -2

    def queue_message(self, item: TurnInput) -> int:
        """Queue the plan's implement message for the producer's next turn.
        Returns the index, -1 at the cap, ``QUEUE_CLOSED`` when nothing drains
        the queue any more. A typed or spoken message never comes here: it
        waits in the chat's queue (``core/events/input_queue.py``)."""
        if self.queue_closed:
            return self.QUEUE_CLOSED
        if len(self.message_queue) >= self._QUEUE_CAP:
            return -1
        self.message_queue.append(item)
        return len(self.message_queue) - 1

    def record_steer(self, qi: "input_queue.QueuedInput", *,
                     extra_meta: dict | None = None, frame_extra: dict | None = None) -> bool:
        """A message the engine took into the running turn, recorded in
        stream order: the event goes on the pump's own queue, so the blocks
        the engine produced before it are saved first and its user row lands
        after them, then ``steered`` with the row's id reaches the attached
        viewers at that point of the stream. False when the pump is done (the
        caller writes the row on the lane and fans the frame out)."""
        if self._done:
            return False
        self.accepts_in_flight += 1
        self.event_queue.put_nowait(CommonEvent(type=STEER_ACCEPTED, data={
            "item": qi, "extra_meta": extra_meta, "frame_extra": frame_extra,
        }))
        return True

    def record_press_steer(self, interaction: dict) -> bool:
        """An approved button's note the engine took into the running turn
        (its door, ``ws/dashboard_dispatch._on_app_action``, through
        ``chat_steer.steer_into``), recorded in stream order as the app's
        own row, never a person's. False when the pump is done (the caller
        writes it with ``input_queue.record_press_steer_late``)."""
        if self._done:
            return False
        self.accepts_in_flight += 1
        self.event_queue.put_nowait(CommonEvent(type=PRESS_STEERED, data={"interaction": interaction}))
        return True

    async def _save_before_steer(self) -> None:
        """What a steer's row lands after: the text so far flushed and the
        turn's blocks saved early, the previews held for the turn's end
        among them (the dashboard gets them now, ahead of the steer)."""
        self._flush_pending_text()
        await self._flush_pending_previews()
        if self._recovery_eligible is None:
            from services.scheduler import run_recovery
            self._recovery_eligible = bool(await run_db(
                run_recovery.is_recovery_eligible, self.chat_id))
        self._save_turn_blocks(note_range=self._recovery_eligible, early=True)

    async def _accept_press_steer(self, data: dict) -> None:
        """The PRESS_STEERED handler: the blocks so far saved, then one
        ``app_action`` event row marked steered, awaited on the lane after
        them, then its frame forwarded in place. No person's row, no title,
        no new engine turn, and a question the agent asked still waits for
        its person: a page's note is not their answer."""
        from core.events import artifact_events
        from storage import database as task_store
        interaction = data["interaction"]
        try:
            await self._save_before_steer()
            await chat_writer.submit(self.chat_id, functools.partial(
                task_store.add_chat_message, self.chat_id, "event", "", event_type=wire.APP_ACTION,
                event_data=artifact_events.event_row_json(interaction, steered=True)), label="press_steer")
            self._presses_unread.append(interaction)
        finally:
            self.accepts_in_flight -= 1
        frame = artifact_events.ws_frame(interaction, self.chat_id, steered=True)
        frame["pump_type"] = frame.pop("type")
        await self._forward(frame)

    async def _accept_steer(self, data: dict) -> None:
        """The STEER_ACCEPTED handler: the text so far flushed and the blocks
        saved, the steer's row awaited on the lane after them, then the
        frame forwarded in place."""
        qi = data["item"]
        # The person's message reached the turn: an answer waits no more.
        self._asked = self._plan_waits = False
        try:
            await self._save_before_steer()
            ids = await input_queue.get(self.chat_id).accept_job(
                [qi], extra_meta=data.get("extra_meta"), pump=self)
            self._steers_unread.append(qi)
        finally:
            self.accepts_in_flight -= 1
        await self._forward({"pump_type": wire.PUMP_WS_EVENT,
                             "event": input_queue.steered_frame(
                                 self.chat_id, qi, ids, data.get("frame_extra"))})
        input_queue.tell_photos(self.chat_id, [qi])

    async def _accept_queue_turn(self, data: dict) -> None:
        """The QUEUE_TURN handler: the producer drained the chat's queue (and
        its own list) as its next turn. The blocks so far are saved
        first, so the user rows land after them in DB order (the previous
        turn's tail, a meeting turn's content), then the accept job, one
        user row per message with its attachments and, in a meeting, the
        moderator's badge. The producer waits on ``accepted`` before the
        engine gets the batch, so a crash in between leaves the rows
        queued, never answered twice. A batch its producer took back
        (``VOID``) is skipped; from the mark ``SUBMITTED`` on it is the
        turn's, and a write that fails with nobody waiting on it gives it
        back here. A nudge's ``text`` is a row of its own."""
        q = await input_queue.loaded(self.chat_id)
        if data.get(VOID):
            return
        # No await from here to the write's submit, so a cancel of the
        # producer falls before the mark or after the write is on the lane.
        self._flush_pending_text()
        if self._turn_blocks:
            self._save_turn_blocks()
        # The restart replay covers the engine turn starting now only.
        self._steer_saved_ranges = []
        self._engine_turn_begins()
        self._asked = self._plan_waits = False
        inputs = list(data.get("inputs") or [])
        if not inputs and data.get("text"):
            meta = data.get("event_data") or {}
            inputs = [input_queue.QueuedInput(
                queue_id="", chat_id=self.chat_id, author_sub="",
                item=TurnInput(data["text"], image_meta=list(meta.get("images") or []),
                               files=list(meta.get("files") or [])))]
        meeting_agent = data.get("meeting_agent")
        extra_meta: dict | None = None
        if meeting_agent:
            from storage.agents import agent_store as _agent_store
            ad = _agent_store.get_agent(meeting_agent)
            extra_meta = {
                "agent_slug": meeting_agent,
                "agent_display_name": (ad or {}).get("display_name", meeting_agent),
                "agent_color": (ad or {}).get("color", ""),
                "badge": "meeting prompt",
            }
        accepted = data.get("accepted")
        self.accepts_in_flight += 1
        try:
            # The batch is the turn's from the line its write goes on the
            # lane: a raise above leaves it to the producer, which gives it back.
            data[SUBMITTED] = True
            ids = await q.accept_job(inputs, extra_meta=extra_meta, pump=self)
        except Exception as e:
            if accepted is not None and not accepted.done():
                accepted.set_exception(e)
            elif accepted is None or accepted.cancelled():
                # Nobody waits on the batch any more, and no row of it was
                # written.
                self._give_back(data.get("inputs") or [])
            raise
        finally:
            self.accepts_in_flight -= 1
        if accepted is not None and not accepted.done():
            accepted.set_result(ids)
        batch = TurnInput.combine([qi.item for qi in inputs])
        # The live echo to every socket of the chat's audience and of the
        # authors (the attached viewer among them): the joined bubble now,
        # one bubble per row after a reload.
        input_queue.fan_out(self.chat_id, {
            "type": wire.QUEUE_SENT,
            "queue_ids": [qi.queue_id for qi in inputs if qi.queue_id],
            "message_ids": ids, "text": batch.text, **batch.frame_fields(),
        }, authors={qi.author_sub for qi in inputs})
        input_queue.tell_photos(self.chat_id, inputs)

    async def hand_batch(self, taken: list["input_queue.QueuedInput"],
                         own: list["input_queue.QueuedInput"]) -> list[int]:
        """The producer's drained batch as the pump's next engine turn: its
        rows land first, and their ids come back once they did. ``taken``
        came from the chat's queue, ``own`` from the pump's own list (the
        plan's implement message). Until the pump
        marks the batch ``SUBMITTED`` it is the producer's: any end of the
        producer before then, a cancel included, gives it back and voids the
        event. A failed write gives it back too."""
        data: dict = {"inputs": taken + own,
                      "accepted": asyncio.get_running_loop().create_future()}
        self.event_queue.put_nowait(CommonEvent(type=QUEUE_TURN, data=data))
        try:
            return await data["accepted"]
        except asyncio.CancelledError:
            if not data.get(SUBMITTED):
                data[VOID] = True
                self._give_back(data["inputs"])
            raise
        except Exception:
            self._give_back(data["inputs"])
            raise

    def _give_back(self, inputs: list["input_queue.QueuedInput"]) -> None:
        """A batch none of whose rows was written: the chat's messages wait
        again, on a turn its person stopped they go back to their authors
        (the Stop returned every other waiting one), and the pump's own
        entries go to its undelivered card."""
        taken = [qi for qi in inputs if qi.queue_id]
        if taken:
            if self.stopped:
                input_queue.return_soon(self.chat_id, "stopped", items=taken)
            else:
                input_queue.get(self.chat_id).put_back(taken)
        self._leftover_messages.extend(qi.item for qi in inputs if not qi.queue_id)

    def cancel_all_queued(self, reason: str = "revoked") -> None:
        """Everything queued behind this pump's turn, for a caller that stops
        it outside a dashboard socket (offboarding): the turn is stopped,
        the interactions and the implement message go, and the chat's queue
        goes back to its authors."""
        self.stopped = True
        self.cancel_all_artifacts()
        self.message_queue.clear()
        input_queue.return_soon(self.chat_id, reason)

    def cancel_all_artifacts(self) -> None:
        """Drop the queued artifact interactions, a closed queue's leftover
        included (they were never delivered, so nothing persists)."""
        self.artifact_queue.clear()
        self.artifact_leftover.clear()

    def queue_artifact(self, interaction: dict) -> bool:
        """Queue an artifact interaction for the boundary drain. False when
        the queue is closed or the pending cap is hit (each delivery costs a
        real agent turn)."""
        from core.events.artifact_events import QUEUE_CAP
        if self.queue_closed or len(self.artifact_queue) >= QUEUE_CAP:
            return False
        self.artifact_queue.append(interaction)
        return True

    def close_queue(self) -> None:
        """Nothing drains the queues from here on: queue_message and
        queue_artifact refuse, an implement message still queued is kept for
        the pump's end (an undelivered card), and an interaction moves to the
        leftover list (``take_artifact_leftover``). A typed message is the
        chat's own queue's, delivered at this pump's end. A system prompt
        still queued is not a viewer's to send: the stored records it came
        with go back as they were, and a text with none goes to the chat's
        durable wake (for ``identity``, else ``wake_person``); the chat's
        next turn replays them, and ``system_queue_consumer`` drops so the
        delivery ladder takes its other rungs. Idempotent."""
        self.queue_closed = True
        self.system_queue_consumer = False
        self._leftover_messages.extend(self.message_queue)
        self.message_queue.clear()
        self.artifact_leftover.extend(self.artifact_queue)
        self.artifact_queue.clear()
        for text in self.system_queue:
            self._store_system_prompt(text)
        self.system_queue.clear()

    def _store_system_prompt(self, text: str) -> None:
        """A system prompt nothing will send: the stored records it came with
        go back as they were, and a text with none goes to the chat's durable
        wake (for ``identity``, else ``wake_person``)."""
        from services.scheduler.delivery import put_back_claimed
        person = self.identity or self.wake_person
        role = "" if person else built_role(self.session_id)
        chat_writer.submit(
            self.chat_id,
            functools.partial(put_back_claimed, self.chat_id, text.records, noted=True)
            if isinstance(text, SystemPrompt) else
            functools.partial(store_chat_wake, self.chat_id, str(text), person, role=role),
            label="queue_wake",
        )

    async def send_system_prompt(self, send) -> bool:
        """The queue's next system prompt as an engine turn through the
        producer's ``send`` (True on an ERROR). It is marked as its own send
        (``sending``, read by the pump's ``handed``; a text with no record
        through a carrier of none) and goes back if and only if its own
        frame was never taken, however the send ends (a refusal, a cancel
        before the mark): to the queue's head while the queue is open, to
        the store once it is closed. Then it answers failed, so nothing more
        is sent."""
        prompt = self.system_queue.pop(0)
        carrier = prompt if isinstance(prompt, SystemPrompt) else SystemPrompt(prompt, [])
        self.sending, failed = carrier, True
        try:
            await self.event_queue.put(CommonEvent(
                type=ENGINE_TURN_SENT, data={"carrier": carrier} if carrier.records else {}))
            failed = await send(prompt)
        finally:
            self.sending = None
            if not carrier.sent:
                failed = True
                self._unsent_system_prompt(prompt)
        return failed

    async def _prompt_turn_begins(self, carrier: SystemPrompt | None) -> None:
        """A system prompt's engine turn begins in the stream
        (``ENGINE_TURN_SENT``): the one before it is settled, and ``carrier``
        waits for an answer of its own turn (``_prompt_answered``) until the
        next one begins or the pump ends."""
        await self._give_back_unanswered_prompt()
        self._prompt_turn, self._prompt_answered = carrier, False

    async def _give_back_unanswered_prompt(self) -> None:
        """A system prompt that carried stored records, whose own frame went
        out and whose own engine turn ended before it answered anything: its
        records go back once, as a page's turn's do (the turn before it
        answered, which says nothing of this one). Refused by the engine, as
        a refused wake (``delivery.keep_refused_turn``), else as a second
        copy (``delivery.keep_unanswered``)."""
        carrier, self._prompt_turn = self._prompt_turn, None
        if carrier is None or not carrier.sent or self._prompt_answered or self.limit_continues:
            return
        from core.session.session_delivery import refusal_of, stopped_by_person
        from services.scheduler import delivery
        records, carrier.records = carrier.records, []
        why = refusal_of(self, answered=False)
        try:
            if why:
                await delivery.keep_refused_turn(self.chat_id, records, why=why, typed=False)
            else:
                await delivery.keep_unanswered(self.chat_id, records, stopped=stopped_by_person(self))
        except Exception:
            logger.exception("Unanswered system prompt: chat %s, its %d stored record(s) were not put back",
                             self.chat_id[:8], len(records))

    def _unsent_system_prompt(self, prompt: str) -> None:
        """A system prompt whose frame never went out: back at the queue's
        head, or stored once nothing drains the queue (``_store_system_prompt``)."""
        if not self.queue_closed:
            self.system_queue.insert(0, prompt)
            return
        self._store_system_prompt(prompt)

    def take_artifact_leftover(self) -> list[dict]:
        """What the closed artifact queue held, once, in queue order."""
        arts = list(self.artifact_leftover)
        self.artifact_leftover.clear()
        return arts

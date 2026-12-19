"""The pump's run: its start and live state, the loop that reads the hook items and the
engine's events and hands each kind on (the producer's end, an accepted queued turn or
steer, the artifact and review turns), follow_ending's close and card, the end-of-turn
signal, and the stops (an abort, a chat's delete). The error ending, the loop's tail and
its end stay in ``stream_pump`` beside the state they read."""

import asyncio
import contextlib
import json
import logging
import time

from core.background import spawn
from core.events import chat_writer, input_queue, turn_checkpoint, turn_ending
from core.events.bg_command_state import get_bg_command_registry
from core.events.common_events import (
    ARTIFACT_TURN,
    BG_REVIEW_TURN,
    ENGINE_TURN_SENT,
    ERROR,
    METADATA,
    PRODUCER_DONE,
    QUEUE_TURN,
    CommonEvent,
)
from core.events.pump_prompts import PumpPromptsMixin
from core.events.pump_queue import PRESS_STEERED, STEER_ACCEPTED
from core.events.turn_cards import _pass_takes, turn_ended_block
from core.session import session_kind
from core.session.session_state import _chat_streaming_state, get_subagent_registry
from services.notifications import notification_manager
from storage import database as task_store
from storage.pg import run_db
from ws import chat_phase, wire_events as wire

#: The endings with the engine gone before it went on: a message steered into
#: the turn just before may never have been read.
_ENDS_UNREAD = frozenset({turn_ending.EXITED, turn_ending.LOST, turn_ending.SILENT})

logger = logging.getLogger("otodock")


class PumpLoopMixin(PumpPromptsMixin):
    """The pump's start, its loop and the items it hands on, and its stops."""

    _task: asyncio.Task | None
    last_ending: turn_ending.TurnEnding | None
    _return_upto: int | None

    async def end_for_delete(self, timeout: float = 5.0) -> None:
        """The chat is being deleted: the turn ends now and the pump's rows
        and turn-end job are queued on the chat's lane before the route
        queues the row delete. Stopped and deleting (no alert, no title,
        the queue returned to nobody: its rows go with the chat), the
        session told (a settling run ends), the interactions and system
        prompts dropped, the producer ended on the hard path (the session
        is closed right after), then the pump's task awaited within
        ``timeout``. A pump already done but still unwinding is awaited the
        same way."""
        self.stopped = True
        self.deleting = True
        self._title_armed = False
        if self.session_id:
            from core.session import session_events
            session_events.note_stop(self.session_id)
        self.cancel_all_artifacts()
        self.message_queue.clear()
        self.system_queue.clear()
        if not self._done:
            self.abort()
        if self._task is not None and not self._task.done():
            ended, _ = await asyncio.wait({self._task}, timeout=timeout)
            if not ended:
                logger.warning(
                    "chat=%s: the pump did not end within %.0fs of the chat's delete; "
                    "the row delete goes ahead of its last writes", self.chat_id[:8], timeout)

    def abort(self):
        """Kill the producer — pump will exit its loop."""
        self._abort_requested = True
        self.producer.cancel()
        # Flip live-state agents/delegates/workflows inactive so a late
        # live_state snapshot (e.g. a reconnect after the abort) can't resurrect
        # cleared work — the frontend badges derive from these blocks' active
        # flags. The dicts are the same refs held in live_blocks, so this also
        # updates the ordered reconstruction list.
        live = _chat_streaming_state.get(self.chat_id)
        if live:
            for a in live.get("active_agents", []):
                a["active"] = False
            for d in live.get("active_delegates", []):
                d["active"] = False
            for c in live.get("active_commands", []):
                c["active"] = False
            for w in live.get("workflows", {}).values():
                w["active"] = False
        self._end_open_steps()

    def _end_open_steps(self) -> None:
        """A stopped turn's steps still open end on every page viewing the
        chat, not only on the page that pressed Stop (its ``aborted`` frame
        reaches that one alone), and the turn saves them as no longer
        running. A graceful Stop never aborts the pump: the turn's own end
        flushes its open steps through here."""
        for tool_evt in self._active_tools.values():
            if tool_evt.get("active"):
                tool_evt["active"] = False
                self.push_ws_event({"type": wire.TOOL_END, "name": tool_evt.get("name", ""),
                                    "tool_id": tool_evt.get("tool_id", "")})

    def start(self) -> asyncio.Task:
        """Start the pump's background processing task. The live state
        exists from here on, so a viewer attaching before the task first
        runs still gets its live_state snapshot."""
        self._init_live_state()
        self._task = asyncio.create_task(self._run())
        return self._task

    def _init_live_state(self) -> None:
        self._live_ready = True
        _chat_streaming_state[self.chat_id] = {
            "streaming": True,
            "session_id": self.session_id,
            "started_at": time.time(),
            "live_blocks": [],       # ordered list — preserves text/widget interleaving
            "active_tools": [],      # still-running tools (for status bar)
            "active_agents": [],     # all agents with active flag (for status bar)
            "active_delegates": [],  # all delegates (for status bar)
            "active_commands": [],   # background bash commands with active flag (for status bar)
            "pending_permission": None,
            "thinking_active": False,
            "thinking_text": "",
            "thinking_tokens": 0,    # live-only ~token gauge (adaptive-effort models)
            "todos": [],             # current TodoWrite checklist for floating panel
            "goal": None,            # codex thread goal for the GoalPanel
            "meeting_agent": None,   # current speaker in meetings
            "meeting_participants": [],  # participant list for MeetingIndicator
            "workflows": {},         # tool_use_id → live dynamic-workflow tree
        }
        # Let the SubagentStop hook endpoint route per-agent completions back
        # to this chat without a DB lookup (DB lookup is the fallback).
        get_subagent_registry(self.session_id).chat_id = self.chat_id
        get_bg_command_registry(self.session_id).chat_id = self.chat_id

    async def _run(self):
        """Main pump loop: reads CommonEvent objects, updates state, saves to DB."""
        if not self._live_ready:
            self._init_live_state()

        try:
            # Inside the try: whatever the start job does, the finally below
            # must run — a pump that never leaves _active_pumps is the
            # stuck-chat failure class. The matching "ready" fires in the
            # finally when the turn genuinely ends.
            self._submit_turn_start()
            self._last_save_at = asyncio.get_running_loop().time()
            while True:
                # Poll permission queue (non-blocking)
                if self.perm_queue is not None:
                    try:
                        perm_data = self.perm_queue.get_nowait()
                        await self._handle_perm_event(perm_data)
                    except asyncio.QueueEmpty:
                        pass

                # Read CommonEvent from event queue (faster poll when WS attached)
                timeout = 0.15 if self._ws_queues else 2.0
                try:
                    event: CommonEvent = await asyncio.wait_for(
                        self.event_queue.get(), timeout=timeout,
                    )
                except asyncio.TimeoutError:
                    await self._maybe_checkpoint()
                    continue

                # Throttled sidebar-recency touch (see _activity_touch in stream_pump).
                _touch_now = time.monotonic()
                if _touch_now - self._activity_touch >= 60.0:
                    self._activity_touch = _touch_now
                    with contextlib.suppress(Exception):
                        await run_db(task_store.touch_chat, self.chat_id)

                if event.type == ERROR:
                    await self._on_error_event(event)
                    break

                if event.type == PRODUCER_DONE:
                    await self._on_producer_done()
                    break

                if event.type in (QUEUE_TURN, STEER_ACCEPTED, PRESS_STEERED):
                    await self._on_accept_event(event)
                    continue

                if event.type == ARTIFACT_TURN:
                    await self._on_artifact_turn(event)
                    continue

                if event.type == BG_REVIEW_TURN:
                    await self._on_review_turn(event)
                    continue

                if event.type == ENGINE_TURN_SENT:
                    if self._engine_done:
                        self._engine_turn_begins()
                    await self._prompt_turn_begins(event.data.get("carrier"))
                    continue

                # Process event (text, thinking, tools, metadata, etc.)
                # The engine went on after any message steered into its turn.
                # The cost of the calls it made before an ending is no sign
                # that it did.
                if not (event.type == METADATA and event.data.get("cost_only")):
                    self._steers_unread.clear()
                    self._presses_unread.clear()
                if self._engine_done and turn_checkpoint.opens_engine_turn(event):
                    # A prompt the engine took on its own after its result
                    # (no producer sent it): a new engine turn.
                    self._engine_turn_begins()
                await self._process_event(event)
                await self._maybe_checkpoint()

        except Exception as e:
            logger.exception(
                "ChatStreamPump error: chat=%s, error=%s", self.chat_id, e,
            )
        finally:
            self._settle_stop_cut()
            await self._persist_tail()
            await self._end_turn()

    def close_turn(self) -> None:
        """``follow_ending``'s close of a pump's turn: the queue."""
        self.close_queue()

    async def show_card(self, ending: turn_ending.TurnEnding, frame: dict) -> None:
        """``follow_ending``'s card on a pump: the error frame, then the
        ending as the chat's ``turn_ended`` row after the turn's text so far
        (a reload shows the card where the live frame showed it; this loop
        BREAKS on ERROR, and the ``finally`` saves the blocks in order), the
        flags a lost partial turn needs on the same lane, and what was queued
        until now goes back to its authors at the pump's end (a message sent
        after it is the next turn)."""
        self.last_ending = ending
        if not getattr(self, "cut_by_machine", False):
            # A turn the pass carries on shows no error: its viewer reads the
            # stream's end, and the continued turn follows.
            await self._forward(frame)
        self._flush_pending_text()
        if not self.cut_by_platform and self.chat_id not in _pass_takes:
            self._turn_blocks.append(self._stamp_speaker(turn_ended_block(ending)))
            stamps = ending.abort_stamps()
            if stamps:
                self._submit_chat_update("abort_flags", **stamps)
        self._return_upto = input_queue.get(self.chat_id).seq
        if self.leaves_steers_unread():
            self._steers_lost.extend(self._steers_unread)
            self._unread_presses_wait()
        self._steers_unread.clear()
        self._presses_unread.clear()

    def _unread_presses_wait(self) -> None:
        """An app's note steered into a turn the engine then left with
        nothing after it: it waits again for the chat's next turn, as a note
        pressed at work does (the leftover a viewer takes at the stream's
        end), since the engine may never have read it."""
        self.artifact_leftover.extend(self._presses_unread)
        self._presses_unread.clear()

    def leaves_steers_unread(self) -> bool:
        """The ending's verdict on a message steered into its turn with
        nothing from the engine after it: the engine went away (lost, exited,
        silent), so the message may never have been read, unless the machine
        or the platform takes the turn up again (it reads it there). Asked
        when the ending is shown, by the tail for a steer it accepts late,
        and for a steer written once the pump is done."""
        ending = self.last_ending
        return (ending is not None and ending.reason in _ENDS_UNREAD and not self.cut_by_platform
                and not getattr(self, "cut_by_machine", False) and self.chat_id not in _pass_takes)

    async def _on_producer_done(self) -> None:
        """The producer's end: the permission queue drained, the turn's
        rest saved in order, the cost job, the title fire once."""
        # Final perm queue drain
        if self.perm_queue is not None:
            while True:
                try:
                    perm_data = self.perm_queue.get_nowait()
                    await self._handle_perm_event(perm_data)
                except asyncio.QueueEmpty:
                    break
        # Save remaining text/events in order
        self._flush_pending_text()
        await self._flush_pending_previews()
        if self.stopped:
            self._end_open_steps()
        for tool_evt in self._active_tools.values():
            self._turn_blocks.append(tool_evt)
        self._active_tools.clear()
        save_fut = self._save_turn_blocks()
        if save_fut is None and self._checkpoint_fut is not None and not self._checkpoint_fut.done():
            save_fut = self._checkpoint_fut
        self._submit_cost_job()
        # LLM chat-title: a short first response never crossed the
        # streaming threshold — fire once the turn-end save has
        # landed (the service reads the first prompt + response
        # from the DB). The atomic claim dedupes against the
        # threshold fire. One pump == one turn.
        if self._title_armed:
            self._title_armed = False
            from services import title_generator
            _title_cid = self.chat_id

            def _fire_title(_f=None, *, _cid=_title_cid) -> None:
                spawn(title_generator.request_chat_title(_cid),
                      name="request_chat_title", owner="stream_pump")

            if save_fut is not None:
                save_fut.add_done_callback(_fire_title)
            else:
                _fire_title()
        # all_done goes out from the finally, after this turn's rows
        # have landed: "done" means "persisted" to the queue drain
        # and the resume re-send.
        self._completed = True
        if not self.run_id:
            from services.remote import chat_reload
            chat_reload.limit_turn_ended(self.chat_id)

    async def _on_accept_event(self, event: CommonEvent) -> None:
        """A queued turn, or a message or an app's note the engine took into
        the running turn: its row and its frame, or the typed error that
        ends the turn."""
        # An accept that fails (a lane or DB error) ends the turn
        # typed, with its row and its card, like any error.
        accept = {QUEUE_TURN: self._accept_queue_turn, PRESS_STEERED: self._accept_press_steer}.get(
            event.type, self._accept_steer)
        try:
            await accept(event.data)
        except Exception as e:
            logger.exception("chat=%s: an accept failed", self.chat_id[:8])
            await self.event_queue.put(CommonEvent(type=ERROR, data={
                "message": f"the message could not be saved: {e}"}))

    async def _on_artifact_turn(self, event: CommonEvent) -> None:
        """Drained backchannel interactions: one event row each, forwarded
        live."""
        # Drained backchannel interactions (artifact sends AND
        # app send_prompt actions, kind-tagged): one distinct
        # event row per entry (NEVER a "user" row — the row type +
        # the framed prompt carry the provenance), forwarded live
        # so the sender's transcript shows the chip at delivery.
        from core.events import artifact_events as _ai
        self._engine_turn_begins()
        _art_rows = [
            (_ai.event_type(it), _ai.event_row_json(it))
            for it in event.data.get("interactions", [])
        ]
        _art_cid = self.chat_id

        def _art_job(_rows=_art_rows, *, _cid=_art_cid) -> None:
            for _etype, _edata in _rows:
                task_store.add_chat_message(
                    _cid, "event", "", event_type=_etype, event_data=_edata,
                )

        if _art_rows:
            chat_writer.submit(_art_cid, _art_job, label="artifact_turn")
        for it in event.data.get("interactions", []):
            frame = _ai.ws_frame(it, self.chat_id)
            frame["pump_type"] = frame.pop("type")
            await self._forward(frame)

    async def _on_review_turn(self, event: CommonEvent) -> None:
        """A run's review of its finished background work (the task
        producer's): the blocks so far saved, then one nudge row per kind on
        the lane after them, then the badges of the jobs it names cleared
        (a completion read during the settle reaches no viewer when the
        registry has no chat bound) and each kind's frame flagged ``review``
        so the viewer ends the bubble there, as the rows draw it. Never a
        person's row: nobody wrote the nudge."""
        self._flush_pending_text()
        if self._turn_blocks:
            self._save_turn_blocks()
        # The restart replay covers the engine turn starting now only.
        self._steer_saved_ranges = []
        self._engine_turn_begins()
        nudges = [n for n in event.data.get("nudges") or () if n.get("event_type")]
        if not nudges:
            return
        rows = [(n["event_type"], json.dumps({"count": n.get("count", 0),
                                               "labels": list(n.get("labels") or ())}))
                for n in nudges]
        chat_id = self.chat_id

        def _job() -> int:
            # One transaction for both kinds: never one line without the other.
            return task_store.add_chat_messages_batch(
                chat_id, [("event", "", etype, edata) for etype, edata in rows])

        def _landed(f: asyncio.Future) -> None:
            # The rows are final and no live block holds them: a reconnect
            # mid-review reads them from the history (only a person's row is
            # exempt from the in-flight cut).
            if f.cancelled() or f.exception() is not None:
                return
            self._db_msg_cutoff_id = max(self._db_msg_cutoff_id or 0, f.result() or 0)

        # The rows land before the frames, as a queued turn's do, and are
        # counted in flight the same way: a resume at the boundary drains
        # the lane before its cut, so it reads them from the history. A
        # failed write is logged by the lane; the frames still go out.
        self.accepts_in_flight += 1
        try:
            fut = chat_writer.submit(chat_id, _job, label="review_turn")
            fut.add_done_callback(_landed)
            with contextlib.suppress(Exception):
                await fut
        finally:
            self.accepts_in_flight -= 1
        live = _chat_streaming_state.get(chat_id)
        for n in nudges:
            agents = n["event_type"] == wire.PERSISTED_BG_NUDGE
            for tuid in n.get("tool_use_ids") or ():
                if not tuid:
                    continue
                if agents:
                    await self._on_subagent_end({"tool_use_id": tuid}, live)
                else:
                    # The producer knows the job ended, not how.
                    await self._on_bg_command_end({"tool_use_id": tuid}, live)
            await self._forward({"pump_type": wire.PUMP_WS_EVENT, "event": {
                "type": wire.BG_AGENTS_COMPLETE if agents else wire.BG_COMMANDS_COMPLETE,
                "count": n.get("count", 0), "review": True}})

    def _fire_end_of_turn(self, chat: dict | None, in_meeting: bool,
                          agent_label: str) -> None:
        """The turn genuinely ended: clear the sidebar dot on every device (a
        background chat has no other live signal), then fire the origin-routed
        end-of-turn alert. ``chat`` / ``in_meeting`` / ``agent_label`` come from
        the turn-end job (read after the rows landed). The alert is skipped
        during meetings (per-speaker turn ends are not completions) and for
        a pump the scheduler drives (``source_type == session_kind.TASK.source_type``
        — the DRIVER's kind, a captured wake into its warm session included) —
        a task's completion alert is its ``notification_mode`` contract, and an
        extra "finished" push on top is noise. A continued (re-warmed) task chat
        runs through a dashboard-driven pump (``DASHBOARD.source_type``) and keeps the normal
        per-turn signal — it is the only completion signal those follow-up
        turns have."""
        if not chat:
            return
        notification_manager.broadcast_chat_status(
            chat["user_sub"], self.chat_id, chat_phase.READY,
            agent=chat.get("agent") or "",
        )
        # A deleted chat's turn ended because the chat is going: the dot
        # clears everywhere, nothing "finished".
        if self.source_type == session_kind.TASK.source_type or self.deleting:
            return
        if not in_meeting:
            title, body = notification_manager.turn_end_words(
                agent_label or chat.get("agent") or "", asked=self._asked,
                plan=self._plan_waits)
            spawn(notification_manager.fire_ephemeral(
                chat["user_sub"], title=title, body=body, chat_id=self.chat_id,
            ), name="fire_ephemeral", owner="stream_pump")

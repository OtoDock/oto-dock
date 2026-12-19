"""One remote turn: send, stream, settle, stop (mixin).

``_send_turn`` runs the shared part of a turn on a satellite — the upload
barrier, the time prefix, the abort-ack wait, the stale-event drain, the
command id, the ``send_message`` frame, the ``turn_active`` guard — and
streams the turn through the ENGINE's remote adapter
(``RemoteEngineAdapter.begin_turn`` / ``stream_turn``), which owns the
per-engine translation and turn-end decision. Nothing here names an
engine. Mixed into RemoteExecutionLayer; split out of remote_execution.py.
"""

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import config
from core.events import turn_ending
from core.events.common_events import DONE, ERROR, CommonEvent
from core.execution_layer import prompt_handed, prompt_refused
from core.remote import computer_reach, upload_inflight
from core.remote.connection.commands import CommandUnanswered
from core.remote.remote_session_info import RemoteSessionInfo
from core.session import session_kind
from core.session.background_frames import (
    log_between_turns_census,
)
from core.session.session_state import get_session_client_type, get_session_user_tz

logger = logging.getLogger("remote-layer")


def record_resume_handle(info: RemoteSessionInfo, handle: str) -> None:
    """The satellite reported the engine's resume handle for ``info``'s
    session (the ``_resume_handle`` queue marker): record it on the session.
    An engine's remote adapter calls this when its queue consumer sees the
    marker.

    Deliberately NOT a database write. The marker lands right behind
    ``session_started`` — before the dashboard warmup has bound the chat to
    the session — so a ``get_chat_by_session`` here finds nothing (the
    released code did exactly that and every remote Codex chat since the
    router started at session start lost its thread id). The chat row
    (``chats.codex_thread_id``) is written by the stream pump from the
    METADATA event the adapter emits on the first turn — the same path the
    local layer uses."""
    if handle and handle != info.resume_handle:
        info.resume_handle = handle


def _barrier_ceiling(session_id: str, kwargs: dict) -> float:
    """How long a turn waits for its files at most. Someone speaking hears the
    wait: every spoken turn says what of the last answer was heard, a duplex
    chat's included, and a call's follow-up turn is known by its session."""
    if ("barge_in_chars" in kwargs
            or get_session_client_type(session_id) == session_kind.PHONE.name):
        return upload_inflight.BARRIER_SPOKEN_S
    return upload_inflight.BARRIER_MAX_S


if TYPE_CHECKING:
    from core.remote.remote_host import RemoteLayerHost as _Host
else:
    _Host = object


class RemoteTurnMixin(_Host):
    # --- ExecutionLayer interface: one turn ---

    def took_back(self, session_id: str) -> None:
        """The session's computer came back and its held queue was taken back
        (``satellite_connection.register``): nothing of the turn could be read
        while it was away, so the turn's silence counts from now."""
        info = self._sessions.get(session_id)
        if info is not None:
            info.last_event_at = info.last_activity = time.monotonic()

    def engine_for(self, session_id: str) -> str:
        """The engine behind a remote session, for ``session_events`` — read
        from that engine's own descriptor. "" for an unknown session (this
        runs before the session is checked)."""
        info = self._sessions.get(session_id)
        if info is None:
            return ""
        return self.capabilities_for(session_id).identity.short_name

    async def _send_turn(
        self, session_id: str, message: str, **kwargs,
    ) -> AsyncIterator[CommonEvent]:
        """One turn on the satellite (``send_message`` on the base wraps the
        turn-end loop)."""
        info = self._sessions.get(session_id)
        if not info:
            yield CommonEvent(type=ERROR, data={"message": "Remote session not found"})
            return
        adapter = self._adapter(info)

        info.last_activity = time.monotonic()

        # Barrier on in-flight dashboard-upload pushes for this agent:
        # ``/v1/upload`` returns before its satellite push completes
        # (``api/media/uploads.py``), so a prompt referencing a just-attached
        # file must wait for the bytes to land on the machine first. Bounded —
        # at a bound the turn proceeds without the file, and the agent and the
        # chat are told. Returns immediately (no wait) when nothing is in
        # flight, i.e. the vast majority of turns.
        files_late = False
        if info.files_synced and not await upload_inflight.wait_settled(
                info.agent_name, machine_id=info.machine_id,
                ceiling=_barrier_ceiling(session_id, kwargs)):
            message = await upload_inflight.turn_goes_on_without_files(
                session_id, info.machine_id, info.agent_name, message)
            files_late = True
        # The person's own files on the engine's last word: the model, the
        # place and the files' arrival are known only here.
        message, frame_files = await adapter.turn_files(
            info, message, list(kwargs.get("files") or ()), late=files_late)

        inject_time = kwargs.get("inject_time", False)
        settle_after_result = kwargs.get("settle_after_result", 0)

        # Inject the time prefix on the proxy side so the satellite doesn't
        # need to know the user's TZ. Satellite is told inject_time=False —
        # we pre-inject here using the session's user_tz (or platform fallback).
        from core.session import start_context
        message = start_context.fence_turn(message)
        if inject_time:
            user_tz = get_session_user_tz(session_id)
            message = f"[Current time: {config.format_current_time(user_tz)}]\n\n{message}"
        # The start's riding part on the conversation's first turn, then the
        # other chats of the agent on change, as the local sessions say it.
        # Claude Code takes the block as its own message, which the CLI's
        # terminal never draws; elsewhere it leads the turn's text.
        start = await start_context.prelude(session_id, parallel=inject_time)
        own_message = bool(start.block) and \
            start_context.engine_door(info.execution_path) == start_context.DOOR_MESSAGE
        lead = start.line if own_message else start.prefix
        if lead:
            message = f"{lead}\n\n{message}"
        inject_time = False

        # If this turn follows an abort, wait for the satellite's
        # `session_aborted` confirmation first so the dying CLI's flushed output
        # has fully arrived before we drain it (otherwise late stale events —
        # e.g. a buffered image — leak into this turn, and we'd race the
        # still-dying subprocess on resume). No-op for normal turns: no abort
        # event is armed, so this returns immediately.
        acked = await self._cm.wait_abort_acked(info.machine_id, session_id)
        if not acked and info.cli_dead:
            logger.warning(
                "Remote session %s: resume proceeding without abort ack "
                "(old satellite or lost message)", session_id[:8],
            )

        if not adapter.owns_event_queue:
            # Drain any stale events left over from a previous aborted turn. (An
            # engine whose router owns the queue has no stragglers here: a
            # prior turn's leftovers went to a bg buffer or the now-discarded
            # prior consumer.)
            await self._drain_stale_events(info)

        # Fresh per-turn state — the engine's (a per-turn translator and settle
        # controller, the registry prunes, a fresh main-turn consumer), and
        # the turn's own silence clock. Whether the proxy's own abort ended
        # the process since the last turn is read first: a send that meets
        # that dead process below is a stop, not a lost machine.
        killed_before = info.proxy_killed
        info.proxy_killed = False
        info.last_event_at = time.monotonic()
        info.task_turn = bool(settle_after_result and settle_after_result > 0)
        info.own_message_turn = own_message
        await adapter.begin_turn(info, settle_after_result)

        # Pre-mint the command_id so we can correlate the satellite's
        # eventual ``turn_ended`` back to THIS send_message. A previous turn's
        # late turn_ended (delayed by the satellite-side file-scan running
        # past our 2s drain budget) carries the prior command_id and is
        # filtered out by the engine's turn stream. Without this, a stale
        # turn_ended terminates the new turn with zero events and the agent's
        # response is never persisted.
        command_id = str(uuid.uuid4())
        info.current_send_command_id = command_id

        # The engine runs this reply in the session's mode: a pick held while
        # a reply ran, or one a restart left unknown, goes before the message.
        await self.sync_engine_mode(info)

        # Send message to satellite
        if not prompt_handed():
            return
        try:
            await self._cm.send_command(info.machine_id, {
                "type": "send_message",
                "session_id": session_id,
                "message": message,
                "execution_path": info.execution_path,
                "inject_time": inject_time,
                **({"start_context": start.block} if own_message else {}),
                **frame_files,
            }, command_id=command_id)
            start.started()
        except RuntimeError as e:
            if not isinstance(e, CommandUnanswered):
                # Refused by the computer, or never written. A frame whose
                # answer never came stays sent: the computer may hold it.
                prompt_refused()
            # If the satellite reports there's no live session to take the
            # message, flag it so the dashboard's auto-resume path spawns a
            # fresh one (resumed from the on-disk transcript) on the next
            # attempt. Two shapes mean the same "no session on the satellite":
            #   - "CLI process not running": the session object survives but
            #     its subprocess died (crash / prior abort) — see
            #     session_manager.send_message.
            #   - "Session not found": the session object itself is gone from
            #     the satellite registry — the dominant case after a satellite
            #     WS drop/reconnect kills and drops in-flight sessions while
            #     the proxy still holds a stale, connected-looking info (so
            #     is_session_process_dead read False and let the send through).
            # Without mapping the latter to cli_dead the chat was bricked:
            # every resend hit the same dead id and re-raised "Session not
            # found", never triggering auto-resume. can_resume_session still
            # verifies the transcript before issuing --resume, so a truly
            # unresumable chat reseeds from history rather than resuming blind.
            # The dead subprocess is the ``stopped`` ending when the proxy's
            # own abort ended it (a Stop, its watchdog) on an engine whose
            # hard abort kills the process, and nothing started it since;
            # the machine was never lost. (After a typed ending's kill the
            # pump has already stopped reading, so no second ending is seen.)
            # A missing session object is never our kill: the satellite's
            # abort keeps it, a reconnect drops it.
            err_text = str(e)
            data: dict = {"message": err_text}
            if "CLI process not running" in err_text or "Session not found" in err_text:
                info.cli_dead = True
                reason = turn_ending.LOST
                if ("CLI process not running" in err_text and killed_before
                        and self.capabilities_for(session_id).runtime.hard_abort_kills_process):
                    reason = turn_ending.STOPPED
                lost = turn_ending.TurnEnding(reason=reason, detail=err_text)
                data = {"message": lost.line(), "ending": lost.as_dict()}
            yield CommonEvent(type=ERROR, data=data)
            yield CommonEvent(type=DONE)
            return

        # Read events and translate through the engine's turn stream, which
        # owns the turn-end decision. ``turn_active`` guards the whole stream
        # (cleared even when the generator is abandoned) so the idle reaper
        # can tell an in-flight turn from a genuinely idle session.
        info.turn_active = True
        try:
            async with contextlib.aclosing(adapter.stream_turn(info, self._cm)) as events:
                failures = computer_reach.Failures()
                async for event in events:
                    event, ending, at_once = await computer_reach.read_event(
                        self._cm, info.machine_id, event, failures)
                    if at_once:
                        # The engine retries a connection it cannot make for
                        # minutes in silence: its process ends here, and the
                        # next message resumes it.
                        await self._hard_abort(session_id)
                        yield event
                        yield CommonEvent(type=DONE)
                        return
                    if (ending is not None and ending.reason in turn_ending.KILLS_PROCESS
                            and self.capabilities_for(session_id).runtime.hard_abort_kills_process):
                        # A typed ending (a decline, a usage limit): the
                        # satellite ends the CLI before the ending is
                        # forwarded, since a consumer may stop at the ERROR
                        # and a declined Claude turn goes on by itself. The
                        # session is flagged dead, so its next start resumes.
                        await self._hard_abort(session_id)
                        yield event
                        yield CommonEvent(type=DONE)
                        return
                    yield event
        finally:
            info.turn_active = False
            # Lines the turn's end kept, or that came meanwhile: the reader
            # between turns takes them once the producer lets the session go.
            from core.remote.remote_bg_commands import lines_wait, wake_reader
            if not adapter.owns_event_queue and lines_wait(info):
                wake_reader(info, self._cm)

    async def record_waiting_turns(self, session_id: str) -> None:
        """The stale drain, run before a new turn writes the person's
        message: a turn the engine ran by itself that waits on the queue is
        recorded above that message. A turn or a capture holding the session
        reads it itself; the send's own drain stays the backstop."""
        info = self._sessions.get(session_id)
        if info is None or self._adapter(info).owns_event_queue:
            return
        from core.remote.remote_bg_commands import lines_wait
        if not lines_wait(info):
            return
        try:
            await asyncio.wait_for(info.lock.acquire(), timeout=0.1)
        except asyncio.TimeoutError:
            return
        try:
            await self._drain_stale_events(info)
        finally:
            info.lock.release()

    async def _drain_stale_events(self, info: RemoteSessionInfo) -> None:
        """Drain frames buffered on ``info.event_queue`` between turns. Log a
        bounded type census (never payloads — frames can carry base64
        bodies): a swallowed late answer from an orphaned prior turn is
        otherwise invisible (queue events buffered satellite-side between
        turns arrive AFTER this drain and are handled by the engine's
        foreign-skip gate instead). A self-wake bracket buffered here (the
        satellite's post-turn drain forwarded it while nobody listened) is
        CAPTURED to the chat instead of dropped — the pre-send rule that
        makes the next bracket the user turn's own."""
        from core.remote.remote_bg_commands import read_between_turns
        _, drained = await read_between_turns(info, self._cm, quiet_s=0, source="remote_stale_drain")
        log_between_turns_census(f"Remote session {info.session_id[:8]}", drained)

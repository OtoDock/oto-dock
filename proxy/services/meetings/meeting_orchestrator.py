"""Multi-agent meeting orchestrator — directed message routing with parallel execution.

Manages the lifecycle of agent meetings. Instead of round-robin, agents use
`direct_to` to control who speaks next. Multiple agents addressed simultaneously
run in parallel. All responses go to a shared transcript visible to everyone.
"""

import asyncio
import contextlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, cast

from auth import roles
from core import placement
from core.events import input_queue
from core.events.bg_command_state import get_bg_command_registry
from core.events.common_events import (
    METADATA,
    PRODUCER_DONE,
    QUEUE_TURN,
    SYSTEM,
    CommonEvent,
)
from core.events.stream_pump import ChatStreamPump, _active_pumps
from core.session import session_kind, session_state
from core.session.session_manager import (
    get_execution_layer,
)
from core.session.session_state import (
    _save_sessions,
    _sessions,
    cleanup_meeting_session_info,
    forget_session,
    get_permission_queue,
    get_subagent_registry,
    set_meeting_session_info,
)

# Config + per-turn prompt builders live in services.meetings.meeting_context; imported
# here so existing call sites and tests (meeting_orchestrator.build_meeting_agent_config
# / build_turn_prompt / _parse_directed_agents) are unchanged.
from services.engines import pool_bindings
from services.meetings.meeting_context import (  # noqa: F401
    _parse_directed_agents,
    build_meeting_agent_config,
    build_turn_prompt,
)
from services.meetings.meeting_sessions import (
    _meeting_session_engines,
    _meeting_session_layers,
    _session_layer,
)
from storage import database as task_store
from storage.agents import agent_store
from storage.chat import meeting_status
from storage.pg import run_db
from ws import wire_events as wire

if TYPE_CHECKING:
    pass
from services.meetings.meeting_failure import (
    _START_CLAIM_WAIT_S,
    _convener_of,
    _notify_meeting_failed,
    pump_session_of,
)
from services.meetings.meeting_notes import (
    _ENDED,
    _FAILED,
    _STOPPED,
    _announce_departure,
    _departed,
    _drain_system_notes,
    _leave_parent_note,
    _note_departure,
)
from services.meetings.meeting_turns import (  # noqa: F401
    _THIN_TURN_MAX_CHARS,
    TurnResult,
    _run_live_turn,
    _run_parallel_batch,
    _start_participant_bg_monitors,
    _tool_resets_tail,
)

logger = logging.getLogger("otodock")

_active_meetings: dict[str, asyncio.Task] = {}


async def own_session(meeting: dict, session_id: str, *, person: str | None, agent: str = "",
                      moderator: bool = False) -> bool:
    """Whether ``session_id`` is one of ``meeting``'s own: the session of the
    chat that hosts it while it acts for the meeting's convener (``person``,
    the token's person: the convener, or nobody for the agent's own
    meeting), or one of its participants' meeting sessions (``agent``'s, or
    the moderator's with ``moderator``). Another session of the same agent
    is none of them."""
    if not session_id:
        return False
    if session_id == (meeting.get("parent_session_id") or ""):
        # One session id serves whoever writes in a shared chat next.
        return ((not agent or agent == meeting.get("moderator"))
                and (person or "") == await _convener_of(meeting))
    info = session_state.get_meeting_session_info(session_id) or {}
    return (info.get("pump_session_id") == pump_session_of(meeting.get("id") or "")
            and (not agent or info.get("agent_slug") == agent)
            and (not moderator or bool(info.get("is_moderator"))))


async def shutdown_meetings() -> None:
    """Cancel all active meeting orchestration tasks for graceful shutdown."""
    if not _active_meetings:
        return

    count = len(_active_meetings)
    logger.info("Meeting shutdown: cancelling %s active meeting(s)", count)
    for _meeting_id, task in list(_active_meetings.items()):
        if not task.done():
            task.cancel()

    tasks = [t for t in _active_meetings.values() if not t.done()]
    if tasks:
        done, pending = await asyncio.wait(tasks, timeout=15)
        if pending:
            logger.warning(
                "Meeting shutdown: %s meeting(s) didn't finish in 15s", len(pending)
            )

    logger.info("Meeting shutdown: all active meetings cancelled")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Meeting producer (directed queue architecture)
# ---------------------------------------------------------------------------

async def meeting_produce(
    meeting_id: str,
    agent_sessions: dict[str, str],
    event_queue: asyncio.Queue,
    pump: ChatStreamPump,
    meeting_participants: list[dict] | None = None,
) -> None:
    """Producer for the meeting — directed message routing with parallel execution."""
    meeting = await run_db(task_store.get_meeting, meeting_id)
    if not meeting:
        # The host chat's pump ends only on PRODUCER_DONE.
        await event_queue.put(CommonEvent(type=PRODUCER_DONE, data={}))
        return

    run = _MeetingRun(meeting_id, agent_sessions, event_queue, pump, meeting)
    # Emit meeting_started as the very first event (so WS receives it live)
    await event_queue.put(CommonEvent(type=SYSTEM, data={
        "subtype": wire.SUBTYPE_MEETING_STARTED,
        "meeting_id": meeting_id,
        "topic": meeting["topic"],
        "participants": meeting_participants or [],
        "moderator": run.moderator,
        "max_turns": run.max_turns,
    }))

    try:
        # Moderator speaks first. Inside the try: a moderator that is not a
        # participant ends the meeting with an error and PRODUCER_DONE still
        # goes out, so the host chat's pump ends.
        run.pending[run.moderator].append({"type": "start"})
        while run.meeting_active and run.total_turns < run.max_turns:
            if await run.next_round():
                break
        # Meeting concluded
        await event_queue.put(CommonEvent(type=SYSTEM, data={
            "subtype": wire.SUBTYPE_MEETING_CONCLUDED,
            "meeting_id": meeting_id,
            "total_turns": run.total_turns,
            "cost_usd": run.meeting_total_cost,
        }))
    except asyncio.CancelledError:
        run.ending = _STOPPED
        logger.info("Meeting %s cancelled", meeting_id)
        await event_queue.put(CommonEvent(type=SYSTEM, data={
            "subtype": wire.SUBTYPE_MEETING_CONCLUDED,
            "meeting_id": meeting_id,
            "total_turns": run.total_turns,
            "cost_usd": run.meeting_total_cost,
            "cancelled": True,
        }))
    except Exception as e:
        run.ending = _FAILED
        logger.exception("Meeting %s producer error: %s", meeting_id, e)
        await event_queue.put(CommonEvent(type=SYSTEM, data={
            "subtype": wire.SUBTYPE_MEETING_CONCLUDED,
            "meeting_id": meeting_id,
            "total_turns": run.total_turns,
            "error": str(e)[:200],
        }))
    finally:
        # Before PRODUCER_DONE: the turn the pump's end lets start reads it.
        # The note is best effort; the done event is not (the host chat's
        # pump ends only on it).
        try:
            await _leave_parent_note(meeting_id, run.transcript, run.total_turns, run.ending,
                                     summary=run.ended_by_moderator)
        finally:
            await event_queue.put(CommonEvent(type=PRODUCER_DONE, data={}))


class _MeetingRun:
    """One meeting producer's state: the meeting row, who speaks and who
    waits, the transcript, the cost, the turn counts the rounds move, and
    how the producer ended."""

    def __init__(self, meeting_id: str, agent_sessions: dict[str, str],
                 event_queue: asyncio.Queue, pump: ChatStreamPump, meeting: dict) -> None:
        self.meeting_id = meeting_id
        self.agent_sessions = agent_sessions
        self.event_queue = event_queue
        self.pump = pump
        self.meeting = meeting
        self.max_turns = self.meeting.get("max_turns", 30)
        self.moderator = self.meeting["moderator"]
        self.active_participants = json.loads(self.meeting["active_participants"])
        self.transcript: list[dict] = []
        self.total_turns = 0
        self.meeting_total_cost = 0.0
        # Per-agent cumulative cost tracking — METADATA from CLI is cumulative,
        # so we compute per-turn delta: turn_cost = metadata_cost - last_cost.
        self._agent_cumulative_cost: dict[str, float] = {}
        self.last_speaker: str | None = None
        self.turns_since_moderator = 0
        self.paused_pending: dict | None = None
        self.meeting_active = True
        # Whose queued messages a round takes, read once at the first round.
        self._queue_author: str | None = None
        self._queue_author_read = False
        # Thin-turn auto-restate state: one restate per agent per meeting
        # (loop-proof), and the thin turn's routing deferred until the restated
        # message exists so the recipient isn't queued to read an empty report.
        self.restated_agents: set[str] = set()
        self.pending_restates: dict[str, list[str] | None] = {}

        # Per-agent pending queues
        self.pending: dict[str, list] = {a: [] for a in self.active_participants}
        # How the producer ended: only an ended meeting leaves its host chat a note,
        # and its closing words are a summary only when the moderator ended it.
        self.ending = _ENDED
        self.ended_by_moderator = False

    async def next_round(self) -> bool:
        """One round: the agents with work queued speak (one live, several
        in parallel and shown in turn) and their turns are routed. True when
        nobody is left to speak."""
        # Find agents with pending messages
        ready = [a for a in self.active_participants if self.pending.get(a)]

        # A pending restate runs ALONE. The thin turn's routing is
        # deferred, but another agent's routing from the same round can
        # still queue a recipient — running it in parallel with the
        # restate lets it read the transcript without the restated
        # findings (the moderator can end the meeting while the restate
        # is still streaming, and the batch's end_meeting break discards
        # the restated content entirely).
        if self.pending_restates:
            restate_ready = [a for a in ready if a in self.pending_restates]
            if restate_ready:
                ready = restate_ready

        if not ready:
            if self.last_speaker == self.moderator or self.moderator not in self.active_participants:
                # Moderator was last (natural conclusion), or is out of
                # the meeting: a wrap-up queued for it would never run
                # and the loop would go round without yielding.
                return True
            else:
                # Auto-queue moderator for wrap-up
                self.pending.setdefault(self.moderator, []).append({"type": "wrapup"})
                return False

        batch_results = await self._run_batch(ready)
        # Process results: update transcript, route responses
        batch_agents = set(r.agent for r in batch_results)

        for result in batch_results:
            if await self._apply_result(result, batch_agents):
                break
        await self._after_round(batch_agents, batch_results)
        return False

    async def _run_batch(self, ready: list[str]) -> list:
        """The ready agents' turns: one streams live, several run in parallel."""
        # Snapshot pending for ready agents, then clear
        pending_snapshot = {a: list(self.pending.get(a, [])) for a in ready}
        for a in ready:
            self.pending[a] = []

        if len(ready) == 1:
            # Single agent: stream live to pump (no buffering)
            batch_results = [await _run_live_turn(
                ready[0], self.agent_sessions, self.meeting, self.transcript,
                pending_snapshot, self.event_queue, self.meeting_id,
            )]
        else:
            # Multiple agents: parallel execution, sequential display
            batch_results = await _run_parallel_batch(
                ready, self.agent_sessions, self.meeting, self.transcript,
                pending_snapshot, self.event_queue, self.meeting_id,
            )
        return batch_results

    async def _apply_result(self, result, batch_agents: set[str]) -> bool:
        """One turn of the round: its cost, its transcript entry and row, an
        end, a proposal to conclude, a leave, a restate, its routing. True
        when the rest of the batch is not routed (an end, a proposal)."""
        if "_failed" in result.tools_called:
            # A turn that failed (its participant lost in the middle) still
            # costs the calls it made.
            await self._count_cost(result)
        if await self._drop_failed(result):
            return False
        entry = await self._record_turn(result)
        # Check end_meeting — the MODERATOR's only. The signal is
        # recorded at TOOL_INPUT, before the API refuses a
        # participant's call (403), so without this guard any
        # participant could end the meeting by calling it.
        if "end_meeting" in result.tools_called and result.agent == self.moderator:
            self.meeting_active = False
            self.ended_by_moderator = True
            return True

        # Check propose_conclude — pause, queue only moderator
        if "propose_conclude" in result.tools_called:
            self.paused_pending = {a: list(self.pending.get(a, [])) for a in self.pending}
            for a in self.pending:
                self.pending[a] = []
            self.pending.setdefault(self.moderator, []).append({
                "type": "conclude_proposal",
                "from": result.agent,
            })
            return True
        if await self._left(result):
            return False
        # Thin-turn auto-restate: data tools ran but no text followed
        # the last data-tool result — the findings stayed in
        # (non-streamed) thinking and the relay would deliver nothing
        # of substance. Queue the SAME agent to restate before the
        # recipients run; the thin entry stays on the transcript
        # (routing controls turn order, not visibility).
        directed = result.directed_to
        if result.agent in self.pending_restates:
            # This turn IS the restate — deliver it, inheriting the
            # deferred targets when it didn't call direct_to again.
            deferred = self.pending_restates.pop(result.agent)
            if directed is None:
                directed = deferred
        else:
            ran_data_tools = any(
                t.get("name") and _tool_resets_tail(t["name"])
                for t in result.tools
            )
            relayable = len(result.content.strip())
            if (result.agent not in self.restated_agents
                    and (relayable == 0
                         or (ran_data_tools and result.tail_text == 0
                             and relayable < _THIN_TURN_MAX_CHARS))):
                self.restated_agents.add(result.agent)
                self.pending_restates[result.agent] = directed
                self.pending.setdefault(result.agent, []).append({"type": "restate"})
                logger.info(
                    "Meeting %s: thin turn from %s "
                    "(%s chars, no text after tools) — restating",
                    self.meeting_id, result.agent, len(result.content)
                )
                return False

        # Route response based on direct_to
        if directed is not None:
            for target in directed:
                if target in self.active_participants and target != result.agent:
                    self.pending.setdefault(target, []).append(entry)
        else:
            # Broadcast to all except self and agents in same batch
            for other in self.active_participants:
                if other != result.agent and other not in batch_agents:
                    self.pending.setdefault(other, []).append(entry)
        return False

    async def _drop_failed(self, result) -> bool:
        """A turn that failed takes its agent out of the meeting (a failed
        moderator ends it). True for such a turn."""
        if "_failed" in result.tools_called:
            self.active_participants = [a for a in self.active_participants if a != result.agent]
            self.pending_restates.pop(result.agent, None)
            await _note_departure(result.agent, self.transcript)
            # Under the row's lock: a leave written by the route
            # meanwhile stays written.
            await run_db(task_store.remove_active_participant, self.meeting_id,
                         result.agent, meeting_status.LEAVABLE)
            try:
                _sid = self.agent_sessions[result.agent]
                layer = _session_layer(_sid, result.agent)
                await layer.close_session(_sid)
            except Exception:  # noqa: BLE001  # closing a meeting agent's session at the meeting's end
                pass
            # A failed agent must not strand the meeting: if the
            # MODERATOR failed there is nobody to drive rounds or
            # conclude — end now (the meeting previously froze with no
            # further turns until a proxy restart marked it orphaned).
            # If too few participants remain, wrap up via the
            # moderator (mirrors the leave_meeting path).
            if result.agent == self.moderator:
                self.meeting_active = False
            elif len(self.active_participants) < 2:
                self.pending.setdefault(self.moderator, []).append({"type": "wrapup"})
            return True
        return False

    async def _record_turn(self, result) -> dict:
        """Count the turn, add its cost (a CLI session reports a running
        total), and store it in the transcript and the meeting's rows."""
        self.total_turns += 1
        self.last_speaker = result.agent

        turn_delta = await self._count_cost(result)

        # Add to transcript
        entry = {
            "agent": result.agent,
            "content": result.content,
            "thinking": result.thinking,
            "tools": result.tools,
            "role": "assistant",
        }
        self.transcript.append(entry)

        # Save to DB
        await run_db(
            task_store.add_meeting_turn,
            self.meeting_id, self.total_turns, 0, result.agent, "assistant",
            result.content, result.thinking,
            json.dumps(result.tools),
            self.agent_sessions.get(result.agent, ""),
            turn_delta,
        )
        return entry

    async def _count_cost(self, result) -> float:
        """The turn's cost: added to the meeting's total, and queued for the
        pump as a row of the account that served the speaker."""
        # Compute per-turn cost delta.
        # CLI METADATA is cumulative per session → compute delta.
        # Codex/Direct METADATA has cost_is_delta=True → use directly.
        raw_cost = result.cost or 0
        if result.cost_is_delta:
            # Cost is already per-turn (Codex, Direct LLM)
            turn_delta = raw_cost
        else:
            # Cost is cumulative (CLI) — compute delta per agent session
            prev_cost = self._agent_cumulative_cost.get(result.agent, 0)
            turn_delta = max(0, raw_cost - prev_cost)
            if raw_cost > 0:
                self._agent_cumulative_cost[result.agent] = raw_cost
        self.meeting_total_cost += turn_delta

        # Emit cost as metadata so the pump can forward to frontend.
        # The turn_end event has cost=0; this separate event carries the delta.
        if turn_delta > 0:
            speaker = self.agent_sessions.get(result.agent, "")
            # The account and the payer that served the speaker, read where
            # the turn ended: a failed or closing session lets its binding
            # go before the pump reads the event.
            account, payer = pool_bindings.bound_attribution(speaker) if speaker else (None, None)
            await self.event_queue.put(CommonEvent(type=METADATA, data={
                "cost_usd": turn_delta,
                "_meeting_cost": True,  # flag so pump knows this is meeting cost
                # The speaker's session: the pump resolves cost_billed
                # (show/hide) per participant account, not the host's.
                "session_id": speaker,
                "_meeting_account": account or "",
                "_meeting_payer": payer,
            }))
        return turn_delta

    async def _left(self, result) -> bool:
        """A turn that called leave_meeting: its agent leaves (the moderator's
        leave ends the meeting). True for such a turn."""
        # Check leave_meeting
        if "leave_meeting" in result.tools_called:
            self.active_participants = [a for a in self.active_participants if a != result.agent]
            self.pending_restates.pop(result.agent, None)
            self.pending.pop(result.agent, None)
            # The route's own write took it out already when the
            # call succeeded; under the row's lock either way, so a
            # concurrent leave stays written.
            await run_db(task_store.remove_active_participant, self.meeting_id,
                         result.agent, meeting_status.LEAVABLE)
            await _announce_departure(result.agent, self.agent_sessions, self.event_queue,
                                      self.transcript)
            if result.agent == self.moderator:
                # Nobody is left to drive the rounds or conclude:
                # the meeting ends, as when the moderator fails.
                self.meeting_active = False
            elif len(self.active_participants) < 2:
                if self.last_speaker != self.moderator:
                    self.pending.setdefault(self.moderator, []).append({"type": "wrapup"})
                else:
                    self.meeting_active = False
            return True
        return False

    async def _read_queue_author(self) -> str | None:
        """Whose queued messages a round takes: every one, or on a judged
        chat (``visibility.judged``) only its convener's, as their own turn
        would. The others wait in the queue and go out after the meeting as
        their authors' own turns (its pump's end delivers them)."""
        from core.session import chat_rebuild
        if not await run_db(chat_rebuild.judged_chat, self.pump.chat_id):
            return None
        return self.meeting.get("created_by") or input_queue.NOBODY

    async def _after_round(self, batch_agents: set[str], batch_results: list) -> None:
        """What the round leaves to settle: the meeting row read again (a
        leave, an end or a resume from outside), the moderator's check-in,
        the person's messages and the background notes."""
        # Check if moderator decided to resume after propose_conclude, or
        # whether an end or a leave landed from outside this loop.
        self.meeting = await run_db(task_store.get_meeting, self.meeting_id)
        # A leave through the route (the creator, an admin, the master
        # key, or the agent's own call) edits only the row: the agents it
        # took out leave the loop here, after the round they may have
        # spoken in, and the work queued for them is dropped.
        gone = _departed(self.active_participants, self.meeting)
        if gone:
            self.active_participants = [a for a in self.active_participants if a not in gone]
            for agent in gone:
                self.pending.pop(agent, None)
                self.pending_restates.pop(agent, None)
                if self.paused_pending:
                    self.paused_pending.pop(agent, None)
                await _announce_departure(agent, self.agent_sessions, self.event_queue, self.transcript)
            if self.moderator in gone:
                self.meeting_active = False
            elif len(self.active_participants) < 2 and self.meeting_active:
                if self.last_speaker != self.moderator:
                    self.pending.setdefault(self.moderator, []).append({"type": "wrapup"})
                else:
                    self.meeting_active = False
        if self.meeting and self.meeting["status"] == meeting_status.PAUSED:
            # The moderator spoke without ending: resume. One conditional
            # write, so an end that lands between the read and here
            # (CONCLUDING) is never overwritten back to ACTIVE.
            if self.moderator in batch_agents and self.meeting_active and await run_db(
                    task_store.update_meeting_if, self.meeting_id,
                    (meeting_status.PAUSED,), status=meeting_status.ACTIVE):
                if self.paused_pending:
                    for a, msgs in self.paused_pending.items():
                        if a != self.moderator and msgs and a in self.active_participants:
                            self.pending.setdefault(a, []).extend(msgs)
                    self.paused_pending = None
        elif self.meeting and self.meeting["status"] in meeting_status.ROUND_STOPS:
            self.meeting_active = False

        # Auto-queue moderator after 3+ turns without speaking
        if self.moderator in batch_agents:
            self.turns_since_moderator = 0
        else:
            self.turns_since_moderator += len([r for r in batch_results if "_failed" not in r.tools_called])

        # Hold the check-in while a restate is in flight — a moderator
        # turn queued now would run in parallel with the restating agent
        # and read the transcript before the restated findings exist.
        if (self.turns_since_moderator >= 3 and not self.pending.get(self.moderator)
                and not self.pending_restates):
            self.pending.setdefault(self.moderator, []).append({"type": "checkin"})
            self.turns_since_moderator = 0

        # Check for user messages: the chat's queue, read per round (a
        # meeting turn never takes a steer). The pump writes their rows,
        # after the round's content, and clears the chips.
        if not self._queue_author_read:
            self._queue_author = await self._read_queue_author()
            self._queue_author_read = True
        queued_now = input_queue.get(self.pump.chat_id).take(self._queue_author)
        if queued_now:
            await self.event_queue.put(CommonEvent(type=QUEUE_TURN, data={"inputs": queued_now}))
        for queued in queued_now:
            # The agents read the engine text (attachment paths included);
            # the row keeps the raw text and the attachment meta.
            user_entry = {
                "agent": "user",
                "content": queued.item.cli_text,
                "thinking": "",
                "tools": [],
                "role": "user",
            }
            self.transcript.append(user_entry)
            # User messages go only to the moderator — the moderator
            # decides how to act (route to others, answer directly, etc.)
            self.pending.setdefault(self.moderator, []).append(user_entry)

        # Background-work nudges from the bg monitors (system_queue).
        _drain_system_notes(self.pump, self.transcript, self.pending, self.moderator)


async def fail_meeting(meeting_id: str, reason: str) -> None:
    """A meeting that will not run (its convener lost the agent): marked
    failed with the reason and surfaced into the requesting chat."""
    await _notify_meeting_failed(meeting_id, reason)


# ---------------------------------------------------------------------------
# Orchestrator entry point
# ---------------------------------------------------------------------------

async def start_meeting(meeting_id: str) -> None:
    """Start the meeting orchestrator."""
    meeting = await run_db(task_store.get_meeting, meeting_id)
    if not meeting:
        logger.error("Meeting %s not found", meeting_id)
        return
    if meeting["status"] != meeting_status.PENDING:
        logger.error("Meeting %s status is %s, expected pending", meeting_id, meeting['status'])
        return

    # ── Usage limit pre-check (mirrors the scheduler + chat gates) ──
    # Agent-scope meetings spend the platform pool under the host (parent-chat)
    # agent's budget; user-scope meetings draw on the creator's platform-auth
    # budget. Block before spawning any session if already over. Best-effort —
    # the reason surfaces on the meeting (summary + failed status).
    try:
        from core import work_gate
        from core.config import spender
        from services.billing import pool_caps, usage_service
        from services.engines import subscription_pool
        host_chat = await run_db(task_store.get_chat, meeting["parent_chat_id"]) or {}
        host_agent = host_chat.get("agent") or meeting.get("moderator", "")
        # The platform refuses new work (a full disk) before any limit.
        blocked_reason = work_gate.refusal(host_agent) or ""
        # The limit and the cap of whoever pays (``core/config/spender.py``):
        # the creator of a person's meeting, else the host agent's.
        payer = await run_db(spender.meeting_spender, meeting, host_agent)
        if not payer.sub:
            if host_agent:
                ls = await asyncio.to_thread(usage_service.check_agent_limit, host_agent)
                if not ls["allowed"]:
                    blocked_reason = f"Agent '{host_agent}' usage limit exceeded"
        else:
            creator = await run_db(task_store.get_user, payer.sub)
            creator_role = (creator or {}).get("role", "member")
            ls = await asyncio.to_thread(usage_service.check_user_limit, payer.sub, creator_role)
            if not ls["allowed"]:
                blocked_reason = "User usage limit exceeded"
        # The subscription pool cap, on the engine the host agent's
        # participant runs on (``engine_of_work``: the payer's own on that
        # agent; a participant on another engine is refused by the pool at
        # its own spawn).
        if not blocked_reason and host_agent:
            from services.engines.engine_resolution import engine_of_work
            host_layer = (await asyncio.to_thread(engine_of_work, host_agent, payer.sub)).engine
            if not payer.sub:
                cap = await asyncio.to_thread(pool_caps.evaluate, "platform", "", host_layer)
                cap_sub = None
            else:
                cap_sub = payer.sub
                cap = await asyncio.to_thread(pool_caps.evaluate, "user", cap_sub, host_layer)
            if not cap.allowed and (
                cap.on_reached != "continue"
                or not await asyncio.to_thread(
                    subscription_pool.cap_continue_available, host_layer, cap_sub)
            ):
                blocked_reason = cap.short_reason()
        if blocked_reason:
            logger.warning("Meeting %s blocked by usage limit: %s", meeting_id, blocked_reason)
            await _notify_meeting_failed(meeting_id, blocked_reason)
            return
    except Exception as e:  # noqa: BLE001  # a failed usage pre-check lets the meeting start
        logger.error("Meeting %s usage limit pre-check failed: %s", meeting_id, e)

    # Pending to active in one conditional write: a second start of the same
    # meeting, or a failure written while the checks above awaited (the
    # offboarding's fail_meeting), leaves the row elsewhere and this start
    # runs nothing.
    if not await run_db(task_store.update_meeting_if, meeting_id,
                        (meeting_status.PENDING,), status=meeting_status.ACTIVE):
        logger.info("Meeting %s: no longer pending, not started", meeting_id)
        return
    parent_chat_id = meeting["parent_chat_id"]
    participants = json.loads(meeting["participants"])

    # Resolve parent session ID — used for permission mode inheritance.
    # Meeting agents' hooks check get_session_mode(parent_session_id) to
    # inherit the chat's permission mode (default/acceptEdits/dontAsk).
    parent_session_id = meeting.get("parent_session_id") or ""

    existing_pump = _active_pumps.get(parent_chat_id)
    if not parent_session_id and existing_pump:
        parent_session_id = existing_pump.session_id or ""
    # The chat's turn starters take turns: the meeting waits for the turn
    # that called it (the moderator's ack may still stream) and for any other
    # starter, then holds the chat through the participants' setup until its
    # own pump is registered.
    if (existing_pump and not existing_pump.is_done) or input_queue.is_claimed(parent_chat_id):
        logger.info("Meeting %s: waiting for the turn on %s to end", meeting_id, parent_chat_id[:8])
    claim = await input_queue.claim_when_free(parent_chat_id, timeout=_START_CLAIM_WAIT_S,
                                              person=await _convener_of(meeting))
    if claim is None:
        await _notify_meeting_failed(
            meeting_id, "The meeting could not start: the chat stayed busy with another turn.",
            wait=False)
        return
    try:
        await _start_meeting_claimed(meeting_id, meeting, parent_chat_id,
                                     parent_session_id, participants, claim)
    finally:
        input_queue.get(parent_chat_id).release(claim)


async def _start_meeting_claimed(meeting_id: str, meeting: dict, parent_chat_id: str,
                                 parent_session_id: str, participants: list,
                                 claim: object) -> None:
    """``start_meeting`` past the chat's claim: the participants' sessions,
    then the meeting's pump. A failure hands the claim to the failure's own
    pump; the pump's registration releases it."""
    # Create sessions for each participant (parallel for speed)
    agent_sessions: dict[str, str] = {}

    # Pre-allocate session IDs.
    from core.concurrency import acquire_meeting_slots, release_meeting_slots
    session_id_map = {slug: str(uuid.uuid4()) for slug in participants}
    all_sids = list(session_id_map.values())

    # Pass 1: build every participant's config — which RESOLVES each execution
    # target — BEFORE acquiring slots, so we reserve only the LOCAL participants
    # against the local ceiling G (a participant routed to a satellite is bounded
    # by THAT satellite's budget, not the proxy's). Building a config spawns
    # nothing and takes no slot, so it is safe before the atomic acquire — but
    # it DOES take a pool seat per participant (the subscription acquire lives
    # in the builder), which only start_session's bind lets a close release:
    # every exit below that abandons a built config returns its seat
    # (config_builder.release_config_seat).
    from core.config.config_builder import release_config_seat
    _built = await asyncio.gather(
        *[build_meeting_agent_config(slug, meeting, session_id_map[slug])
          for slug in participants],
        return_exceptions=True,
    )
    _build_err = next((r for r in _built if isinstance(r, BaseException)), None)
    if _build_err is not None:
        from core.sandbox.session_config_dir import AgentStateRefused
        from services.engines.subscription_pool import NoSubscriptionError
        refused = isinstance(_build_err, AgentStateRefused)
        no_place = isinstance(_build_err, placement.PlacementRefused)
        if refused:
            logger.info("Meeting %s: a participant is below the editor tier: %s", meeting_id, _build_err)
        elif no_place:
            logger.info("Meeting %s: a participant has no place to run: %s", meeting_id, _build_err)
        else:
            logger.error("Meeting %s: failed to build participant configs: %s",
                         meeting_id, _build_err,
                         exc_info=_build_err)
        for slug, r in zip(participants, _built, strict=False):
            if not isinstance(r, BaseException):
                release_config_seat(session_id_map[slug], r)
        if refused:
            # A participant would run as the agent below the editor tier: the
            # refusal is the reason, named with its participant.
            who = next(slug for slug, r in zip(participants, _built, strict=False) if r is _build_err)
            await _notify_meeting_failed(
                meeting_id, f"The meeting could not start: {who}: {_build_err}",
                claim=claim)
        elif isinstance(_build_err, NoSubscriptionError):
            # The pool refused a participant (its subscription cap, or a
            # user-scope block): the reason is the message, not a crash.
            await _notify_meeting_failed(
                meeting_id, f"The meeting could not start: {_build_err}",
                claim=claim, refusal=_build_err.reason)
        elif no_place:
            # No compute machine is connected, or a participant's machine may
            # not take it: the refusal's own sentence, written for a person.
            await _notify_meeting_failed(
                meeting_id, f"The meeting could not start: {_build_err}", claim=claim)
        else:
            await _notify_meeting_failed(
                meeting_id,
                f"The meeting could not start, because the participants' sessions could not be prepared: {str(_build_err)[:200]}.",
                claim=claim,
            )
        return
    agent_cfgs = dict(zip(participants, _built, strict=False))
    # A participant placed on a compute machine reserves on its box.
    sid_targets = {session_id_map[slug]: placement.admission_target(
                       cfg.execution_target or placement.LOCAL,
                       placement.compute_of(getattr(cfg.security_context, "placement", None)))
                   for slug, cfg in agent_cfgs.items()}
    sid_paths = {session_id_map[slug]: (cfg.execution_path or "")
                 for slug, cfg in agent_cfgs.items()}
    # A Direct-LLM participant reserves for its stdio MCPs.
    sid_mcps = {session_id_map[slug]: (cfg.mcp_config_path or "")
                for slug, cfg in agent_cfgs.items()}

    # Atomic-N reserve of the participants the platform counts, each on its box
    # (a machine of a person or an admin counts its own). All-or-nothing.
    adm = await acquire_meeting_slots(all_sids, targets=sid_targets, exec_paths=sid_paths,
                                      mcp_paths=sid_mcps)
    if not adm:
        logger.error("Meeting %s: denied — %s", meeting_id, adm.user_message)
        for slug, cfg in agent_cfgs.items():
            release_config_seat(session_id_map[slug], cfg)
        await _notify_meeting_failed(
            meeting_id,
            adm.user_message or "The platform cannot start the meeting right now.",
            claim=claim,
        )
        return

    async def _create_session(agent_slug: str, sid: str) -> tuple[str, str]:
        agent_cfg = agent_cfgs[agent_slug]  # built in pass 1 (target already resolved)
        # Thread the meeting creator's user_sub + role into the layer resolver,
        # exactly like the chat (ws/dashboard.py) and task (scheduler.py) paths.
        # build_meeting_agent_config already resolved execution_target WITH the
        # creator's sub (user-paired override), but get_execution_layer re-runs
        # the per-user satellite isolation guard against that target. Without
        # user_sub the guard treats this as an agent-scope session and refuses
        # to run on a user-paired machine — so a user-scoped meeting whose
        # participant is routed to the creator's OWN user-paired machine fails
        # ("Agent-scope sessions cannot run on user-paired remote machines")
        # before any meeting pump exists, leaving the dashboard with nothing to
        # attach to. Agent-scope meetings keep an empty user_sub (→ None), so
        # the guard still correctly refuses them on user-paired machines.
        # The compute placement the config carries goes with it: the
        # builder decided where, and the layer is that place's.
        built = placement.compute_of(getattr(agent_cfg.security_context, "placement", None))
        layer = get_execution_layer(
            agent_slug,
            execution_path=agent_cfg.execution_path,
            user_sub=agent_cfg.user_sub or None,
            role=getattr(agent_cfg.security_context, "role", roles.MANAGER) or roles.MANAGER,
            execution_target=agent_cfg.execution_target,
            **({"placement_built": built} if built else {}),
        )
        _meeting_session_layers[sid] = layer
        _meeting_session_engines[sid] = (agent_cfg.execution_path, agent_cfg.model)
        await layer.start_session(sid, agent_cfg)
        return agent_slug, sid

    try:
        # return_exceptions=True is load-bearing twice over: a plain gather
        # (a) raises on the first failure while sibling spawns KEEP RUNNING —
        # they would start_session() after the rollback below has already
        # released their reservations — and (b) leaves no record of which
        # participants DID spawn. Waiting for every outcome makes the rollback
        # complete and race-free.
        results = await asyncio.gather(
            *[_create_session(slug, session_id_map[slug]) for slug in participants],
            return_exceptions=True,
        )
        first_err = next((r for r in results if isinstance(r, BaseException)), None)
        if first_err is not None:
            raise first_err
        pump_session_id = pump_session_of(meeting_id)
        for agent_slug, sid in cast("list[tuple[str, str]]", results):  # an exception among them was raised above
            agent_sessions[agent_slug] = sid
            _sessions.setdefault(sid, {"created": True, "message_count": 0})
            _sessions[sid].update({
                "is_task": True,
                "is_meeting": True,
                "client_type": session_kind.MEETING.name,
                "agent": agent_slug,
                "last_active": now_iso(),
                "meeting_id": meeting_id,
            })
            # Register for the hook route resolver: permission-mode inheritance
            # plus out-of-band event rebinding to the pump queue + parent chat
            # (is_moderator: only the moderator's end_meeting ends a turn).
            set_meeting_session_info(sid, parent_session_id, pump_session_id,
                                     agent_slug, parent_chat_id,
                                     is_moderator=(agent_slug == meeting["moderator"]))
            # Bind background-work tracking to the parent chat from the start
            # (re-stamped after every turn — the CLI layer resets per turn).
            get_subagent_registry(sid).chat_id = parent_chat_id
            get_bg_command_registry(sid).chat_id = parent_chat_id
        _save_sessions()

    except Exception as e:
        logger.exception("Meeting %s: failed to create sessions: %s", meeting_id, e)
        # Roll back from the per-spawn layer map — NOT agent_sessions, which is
        # populated only after a fully-successful gather and is always empty
        # here (the pre-fix rollback closed nothing, orphaning every sibling
        # that spawned before the failing participant).
        from services.engines import subscription_pool as _pool
        for slug in participants:
            sid = session_id_map[slug]
            layer = _meeting_session_layers.pop(sid, None)
            _meeting_session_engines.pop(sid, None)
            # A participant that spawned and bound owns its seat: closing it
            # releases it. One that never bound (never reached start_session,
            # or whose start_session raised) still holds the build's seat.
            was_bound = _pool.session_bound(sid)
            if layer is not None:
                with contextlib.suppress(Exception):
                    await layer.close_session(sid)
            if not was_bound:
                release_config_seat(sid, agent_cfgs[slug])
        release_meeting_slots(all_sids)
        await _notify_meeting_failed(
            meeting_id,
            f"The meeting could not start, because the participants' sessions failed to start: {str(e)[:200]}.",
            claim=claim,
        )
        return

    # meeting_started event is emitted through the pump (first event in producer)
    # so the WS receives it live when it attaches.

    # Build participant data for the meeting_started event
    _meeting_participants = [
        {
            "slug": slug,
            "display_name": (agent_store.get_agent(slug) or {}).get("display_name", slug),
            "color": (agent_store.get_agent(slug) or {}).get("color", ""),
        }
        for slug in participants
    ]

    # Create pump and producer
    event_queue: asyncio.Queue = asyncio.Queue()
    convener = await _convener_of(meeting)

    pump = ChatStreamPump(
        chat_id=parent_chat_id,
        session_id=pump_session_id,
        producer=cast("asyncio.Task", None),  # set below, before the pump starts
        event_queue=event_queue,
        perm_queue=get_permission_queue(pump_session_id),
        scope=meeting["scope"],
        source_type=session_kind.MEETING.source_type,
    )
    pump.convener = convener

    producer_task = asyncio.create_task(
        meeting_produce(meeting_id, agent_sessions, event_queue, pump,
                        meeting_participants=_meeting_participants)
    )
    pump.producer = producer_task
    pump.system_queue_consumer = True  # _drain_system_notes reads it each round
    pump.queue_closed = False  # meeting_produce reads the user messages each round

    _active_pumps[parent_chat_id] = pump
    input_queue.get(parent_chat_id).release(claim)
    _active_meetings[meeting_id] = cast("asyncio.Task", asyncio.current_task())  # a coroutine runs in a task

    try:
        pump.start()
        await cast("asyncio.Task", pump._task)  # start() set it
    finally:
        _active_meetings.pop(meeting_id, None)

        turns = await run_db(task_store.get_meeting_turns, meeting_id)
        total_cost = sum(t.get("cost_usd", 0) for t in turns)

        for slug, sid in agent_sessions.items():
            cleanup_meeting_session_info(sid)
            try:
                layer = _session_layer(sid, slug)
                await layer.close_session(sid)
            except Exception:  # noqa: BLE001  # closing the sessions of a meeting that failed to start
                pass
            _meeting_session_layers.pop(sid, None)
            _meeting_session_engines.pop(sid, None)
        release_meeting_slots(list(agent_sessions.values()))
        # Clean up the meeting pump's permission queue
        await forget_session(pump_session_id)

        # Extract moderator's final summary from the last moderator turn
        meeting = await run_db(task_store.get_meeting, meeting_id)
        moderator = (meeting or {}).get("moderator", "")
        mod_turns = [t for t in turns if t.get("agent") == moderator and t.get("content")]
        meeting_summary = mod_turns[-1]["content"] if mod_turns else ""

        # One conditional write: a row already failed or concluded keeps it.
        if meeting:
            await run_db(
                task_store.update_meeting_if, meeting_id,
                meeting_status.STATUSES - meeting_status.TERMINAL,
                status=meeting_status.CONCLUDED,
                concluded_at=now_iso(),
                cost_usd=total_cost,
                summary=meeting_summary[:5000],
            )

        # Usage recording: handled by the pump at PRODUCER_DONE (source_type="meeting").
        # The pump's _total_cost_delta includes meeting per-turn deltas, and it records
        # one usage_records entry. No separate recording here to avoid double-counting.

        logger.info("Meeting %s concluded, cost=$%.4f", meeting_id, total_cost)


# ---------------------------------------------------------------------------
# Meeting control functions
# ---------------------------------------------------------------------------

async def end_meeting(meeting_id: str, agent_slug: str | None = None) -> dict:
    meeting = await run_db(task_store.get_meeting, meeting_id)
    if not meeting:
        return {"error": "Meeting not found"}
    if meeting["status"] not in meeting_status.ENDABLE:
        return {"error": "Meeting not active"}
    if agent_slug and agent_slug != meeting["moderator"]:
        return {"error": "Only the moderator can end the meeting"}
    # The status may have moved since the read: the write is conditional.
    if not await run_db(task_store.update_meeting_if, meeting_id, meeting_status.ENDABLE,
                        status=meeting_status.CONCLUDING):
        return {"error": "Meeting not active"}
    return {"status": meeting_status.CONCLUDING, "meeting_id": meeting_id}


async def leave_meeting(meeting_id: str, agent_slug: str, reason: str = "") -> dict:
    meeting = await run_db(task_store.get_meeting, meeting_id)
    if not meeting:
        return {"error": "Meeting not found"}
    if meeting["status"] not in meeting_status.LEAVABLE:
        return {"error": "Meeting not active"}
    if agent_slug not in json.loads(meeting["active_participants"]):
        return {"error": "Agent not in meeting"}
    # Under the row's lock: two agents leaving at once both leave.
    active = await run_db(task_store.remove_active_participant, meeting_id, agent_slug,
                          meeting_status.LEAVABLE)
    if active is None:
        return {"error": "Meeting not active"}
    return {"status": "left", "meeting_id": meeting_id, "agent": agent_slug, "remaining": len(active)}

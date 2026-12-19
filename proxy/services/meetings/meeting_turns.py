"""One participant's meeting turn, alone (its events forwarded live to the pump) or in a
parallel batch: the turn's result and tracker, the batch's prompts, and the watch on
the background work a participant leaves behind."""

import asyncio
import logging
from dataclasses import dataclass, field

from core.background import spawn
from core.events import tool_roles, turn_ending
from core.events.bg_command_state import get_bg_command_registry
from core.events.common_events import (
    ERROR,
    METADATA,
    PLAN_MODE,
    SYSTEM,
    TEXT,
    THINKING,
    TOOL_INPUT,
    TOOL_RESULT,
    TOOL_USE,
    CommonEvent,
)
from core.events.pump_bg_monitors import (
    _bg_agent_monitor,
    _bg_command_monitor,
    bg_command_monitor_running,
    bg_monitor_running,
)
from core.session.session_state import (
    clear_meeting_turn_routed,
    get_subagent_registry,
    note_meeting_turn_text,
)
from services.meetings.meeting_context import _parse_directed_agents, build_turn_prompt
from services.meetings.meeting_sessions import (
    _ready_for_turn,
    _session_layer,
    _stopped_for_memory_event,
)
from storage.agents import agent_store
from storage.pg import run_db
from ws import wire_events as wire

logger = logging.getLogger("otodock")


# ---------------------------------------------------------------------------
# Turn result dataclass
# ---------------------------------------------------------------------------

@dataclass
class TurnResult:
    agent: str
    events: list  # collected CommonEvent list
    content: str = ""
    thinking: str = ""
    tools: list = field(default_factory=list)
    cost: float = 0.0
    cost_is_delta: bool = False  # True if cost is per-turn (Codex/Direct), False if cumulative (CLI)
    directed_to: list[str] | None = None  # from direct_to tool, None = broadcast
    tools_called: set = field(default_factory=set)  # end_meeting, propose_conclude, leave_meeting
    tail_text: int = 0  # TEXT chars after the last data-tool result (thin-turn restate signal)


# Thin-turn auto-restate: only an agent's response TEXT is relayed to the
# other participants — adaptive-effort models sometimes leave their findings
# in (non-streamed) thinking and route onward believing the report was
# delivered, so the others receive nothing and the meeting burns a manual
# restatement round. Two signatures trigger a restate: a turn with NO
# response text at all (nothing to relay, whatever tools ran, only
# ToolSearch included), and a tool-using turn where no text followed the
# last data-tool result. `_THIN_TURN_MAX_CHARS` guards the second shape (a
# full report written BEFORE a final verification tool must not trigger a
# restate).
_THIN_TURN_MAX_CHARS = 300


def _tool_resets_tail(name: str) -> bool:
    """Whether a TOOL_RESULT for `name` resets the tail-text tracker. Meeting
    tools only route (their result lands after the written report) and a
    tool-discovery call only loads schemas (models legitimately run it
    between the report text and direct_to) — neither invalidates text
    written before it."""
    return "meetings-mcp__" not in name and tool_roles.role_of(name) != tool_roles.DISCOVERY


class _TurnTracker:
    """Per-turn bookkeeping shared by both turn runners.

    Collects the relayable text, thinking and tool names, the routing signal
    (``direct_to`` targets, ``end_meeting`` & co), the METADATA cost, and
    decides which events reach the pump:

    - METADATA and PLAN_MODE never do (cost is tracked per turn here; plan
      mode is disabled in meetings).
    - TEXT after a meeting tool's close event is dropped — the transcript
      echo guard — EXCEPT after the MODERATOR's ``end_meeting`` when fewer
      than ``_THIN_TURN_MAX_CHARS`` were written before it: that text IS the
      summary (discarded, the meeting would conclude with a one-line
      opener). The close event of a tool is emitted at the next content
      block, so the salvage decision lands right before the summary's first
      delta.
    - The text length is mirrored into the meeting session info
      (``note_meeting_turn_text``) so the hook's turn-end backstop
      (api/hooks) can word its end_meeting reason from the same number.
    """

    def __init__(self, agent_slug: str, session_id: str, is_moderator: bool):
        self.agent = agent_slug
        self.session_id = session_id
        self.is_moderator = is_moderator
        self.text: list[str] = []
        self.thinking: list[str] = []
        self.tools: list[dict] = []
        self.cost = 0.0
        self.cost_is_delta = False
        self.directed_to: list[str] | None = None
        self.tools_called: set[str] = set()
        self.tail_text = 0
        self.chars = 0
        self.meeting_tool_done = False
        self.salvage = False
        self.lost = ""
        self.stopped_for_memory = False

    def observe(self, event: CommonEvent) -> bool:
        """Account for one stream event; True when it should be forwarded."""
        if event.type == ERROR:
            ending = turn_ending.from_dict(event.data.get("ending"))
            if ending is not None and ending.reason == turn_ending.LOST:
                # The session is gone in the middle of the turn (its machine
                # came back without it): the turn fails (``raise_if_lost``).
                self.lost = ending.line()
                return False
            if (ending is not None and ending.reason == turn_ending.EXITED
                    and ending.detail == turn_ending.MEMORY):
                # The machine's memory guard stopped the engine: the meeting
                # says so about this agent in its own line, the chat's card
                # for the same ending is never forwarded, and the agent's
                # next turn starts its engine again (``_ready_for_turn``).
                self.stopped_for_memory = True
                return False
        if event.type == METADATA:
            # Cost only — meeting costs are tracked separately via
            # meeting_turns, never forwarded to the pump.
            cost = event.data.get("cost_usd", 0)
            if cost > 0:
                # A per-turn engine's events add up (a reply's calls priced
                # ahead of its ending, then more); a CLI's is its running total.
                self.cost_is_delta = bool(event.data.get("cost_is_delta"))
                self.cost = self.cost + cost if self.cost_is_delta else cost
            return False
        if event.type == PLAN_MODE:
            return False
        if event.type == TEXT:
            if self.meeting_tool_done and not self.salvage:
                return False
            content = event.data.get("content", "")
            self.text.append(content)
            self.tail_text += len(content)
            self.chars += len(content)
            note_meeting_turn_text(self.session_id, self.chars)
        elif event.type == THINKING:
            txt = event.data.get("text", "") or event.data.get("content", "")
            if txt:
                self.thinking.append(txt)
        elif event.type == TOOL_USE:
            self.tools.append({"name": event.data.get("name", "")})
        elif event.type == TOOL_INPUT:
            tool_name = event.data.get("name", "")
            if "meetings-mcp__direct_to" in tool_name:
                ti = event.data.get("tool_input", {})
                parsed = _parse_directed_agents(ti.get("agents"))
                if parsed is not None:
                    self.directed_to = parsed  # last usable direct_to wins
            elif "meetings-mcp__end_meeting" in tool_name:
                self.tools_called.add("end_meeting")
            elif "meetings-mcp__propose_conclude" in tool_name:
                self.tools_called.add("propose_conclude")
            elif "meetings-mcp__leave_meeting" in tool_name:
                self.tools_called.add("leave_meeting")
        elif event.type == TOOL_RESULT:
            # name FIRST: the stream's tool_id is a UUID, so matching it
            # first left the suppression permanently off (transcript-echo
            # junk after direct_to was displayed AND relayed).
            name = event.data.get("name", "") or event.data.get("tool_id", "")
            if "meetings-mcp__" in name:
                if (self.is_moderator and name.endswith("end_meeting")
                        and self.chars < _THIN_TURN_MAX_CHARS):
                    self.salvage = True
                self.meeting_tool_done = True
            elif _tool_resets_tail(name):
                self.tail_text = 0
        return True

    def raise_if_lost(self) -> None:
        """A turn whose session was lost fails through its runner's own
        failure path: the failure line, and the meeting goes on without it."""
        if self.lost:
            raise RuntimeError(self.lost)

    def result(self) -> TurnResult:
        return TurnResult(
            agent=self.agent,
            events=[],  # already forwarded live
            content="".join(self.text),
            thinking="".join(self.thinking),
            tools=self.tools,
            cost=self.cost,
            cost_is_delta=self.cost_is_delta,
            directed_to=self.directed_to,
            tools_called=self.tools_called,
            tail_text=self.tail_text,
        )


def _start_participant_bg_monitors(
    agent_slug: str, session_id: str, chat_id: str,
) -> None:
    """Post-turn background-work watch for a meeting participant.

    Dashboard chats launch these from the WS turn loop; meeting participants
    have no WS, so the orchestrator is the launch point. Meeting agents are
    prompt-instructed not to background work, but that is prompt-only — when
    one does anyway, its completions must still resolve against the meeting's
    parent chat (badge clears + review nudge) instead of leaking as
    forever-pending registry entries. The CLI layer resets both registries at
    every turn start, so the parent-chat binding is re-stamped after each
    turn, not just at session create.
    """
    reg = get_subagent_registry(session_id)
    bgreg = get_bg_command_registry(session_id)
    reg.chat_id = chat_id
    bgreg.chat_id = chat_id
    layer = _session_layer(session_id, agent_slug)
    if reg.has_pending and not bg_monitor_running(session_id):
        spawn(_bg_agent_monitor(layer, session_id, chat_id, reg.pending_count),
              name="bg_agent_monitor", owner="meeting_orchestrator")
    if bgreg.has_pending and not bg_command_monitor_running(session_id):
        spawn(_bg_command_monitor(layer, session_id, chat_id, bgreg.pending_count),
              name="bg_command_monitor", owner="meeting_orchestrator")


# ---------------------------------------------------------------------------
# Live turn runner (single agent — events forwarded directly to pump)
# ---------------------------------------------------------------------------

async def _run_live_turn(
    agent_slug: str,
    agent_sessions: dict[str, str],
    meeting: dict,
    transcript: list[dict],
    pending: dict[str, list],
    event_queue: asyncio.Queue,
    meeting_id: str,
) -> TurnResult:
    """Run a single agent's turn with live streaming to the pump."""
    # Build prompt
    pending_msgs = pending.get(agent_slug, [])
    prompt_type = "normal"
    propose_from = None
    for msg in pending_msgs:
        if isinstance(msg, dict) and msg.get("type") in ("start", "wrapup", "checkin", "conclude_proposal", "restate"):
            prompt_type = msg["type"]
            propose_from = msg.get("from")
            break

    prompt = await run_db(build_turn_prompt, meeting, agent_slug, transcript,
                          prompt_type=prompt_type, propose_from=propose_from)

    # Emit turn_start
    ad = await run_db(agent_store.get_agent, agent_slug)
    await event_queue.put(CommonEvent(type=SYSTEM, data={
        "subtype": wire.SUBTYPE_MEETING_TURN_START,
        "meeting_id": meeting_id,
        "agent": agent_slug,
        "agent_display_name": (ad or {}).get("display_name", agent_slug),
        "agent_color": (ad or {}).get("color", ""),
    }))

    # Stream events live to pump — reuse the layer the session was started on.
    session_id = agent_sessions[agent_slug]
    layer = _session_layer(session_id, agent_slug)
    tracker = _TurnTracker(agent_slug, session_id,
                           agent_slug == meeting["moderator"])

    try:
        # The hook backstop's per-turn state spans exactly this send: cleared
        # before (a restate may run tools again) and after (a flag left set
        # would deny the between-turn hooks of tolerated background work).
        clear_meeting_turn_routed(session_id)
        async with layer.session_lock(session_id):
            layer = await _ready_for_turn(meeting, agent_slug, session_id)
            async for event in layer.send_message(session_id, prompt):
                if not tracker.observe(event):
                    continue
                # Tag with meeting agent and forward LIVE to pump
                event.data["_meeting_agent"] = agent_slug
                await event_queue.put(event)
        tracker.raise_if_lost()

    except Exception as e:  # noqa: BLE001  # an agent's failed turn becomes a failure event, the meeting goes on
        logger.error("Meeting %s: agent %s failed: %s", meeting_id, agent_slug, e)
        await event_queue.put(CommonEvent(type=SYSTEM, data={
            "subtype": wire.SUBTYPE_MEETING_AGENT_FAILED,
            "agent": agent_slug,
            "error": str(e)[:200],
        }))
        return TurnResult(agent=agent_slug, events=[], tools_called={"_failed"},
                          cost=tracker.cost, cost_is_delta=tracker.cost_is_delta)
    finally:
        clear_meeting_turn_routed(session_id)

    if tracker.stopped_for_memory:
        await event_queue.put(await _stopped_for_memory_event(agent_slug))

    # Background work the agent left running keeps resolving after its turn.
    _start_participant_bg_monitors(agent_slug, session_id, meeting["parent_chat_id"])

    # Emit turn_end — cost is added later by meeting_produce after computing
    # per-turn delta (METADATA cost is cumulative per CLI session).
    await event_queue.put(CommonEvent(type=SYSTEM, data={
        "subtype": wire.SUBTYPE_MEETING_TURN_END,
        "agent": agent_slug,
        "cost_usd": 0,  # placeholder — meeting_produce emits actual cost as metadata
    }))

    return tracker.result()


# ---------------------------------------------------------------------------
# Parallel batch runner
# ---------------------------------------------------------------------------

def _batch_prompts(
    ready_agents: list[str],
    meeting: dict,
    transcript: list[dict],
    pending: dict[str, list],
) -> dict[str, str]:
    """Each agent's prompt for a parallel batch, in one job (agent reads)."""
    prompts: dict[str, str] = {}
    for agent_slug in ready_agents:
        pending_msgs = pending.get(agent_slug, [])
        prompt_type = "normal"
        propose_from = None
        for msg in pending_msgs:
            if isinstance(msg, dict):
                t = msg.get("type", "")
                if t in ("start", "wrapup", "checkin", "conclude_proposal", "restate"):
                    prompt_type = t
                    propose_from = msg.get("from")
                    break
        prompts[agent_slug] = build_turn_prompt(
            meeting, agent_slug, transcript,
            prompt_type=prompt_type, propose_from=propose_from,
        )
    return prompts


async def _run_parallel_batch(
    ready_agents: list[str],
    agent_sessions: dict[str, str],
    meeting: dict,
    transcript: list[dict],
    pending: dict[str, list],
    event_queue: asyncio.Queue,
    meeting_id: str,
) -> list[TurnResult]:
    """Run multiple agents in parallel with live streaming.

    All LLM calls start simultaneously. Each agent's events go to a
    per-agent queue. The coordinator streams the first agent to produce
    events live to the pump. When it finishes, the next agent's queued
    events flush immediately (they were generating in parallel).
    """

    prompts = await run_db(_batch_prompts, ready_agents, meeting, transcript, pending)

    # Per-agent event queues and result holders
    agent_queues: dict[str, asyncio.Queue] = {a: asyncio.Queue() for a in ready_agents}
    agent_results: dict[str, TurnResult] = {}
    failures: dict[str, str] = {}

    def _failed_line(agent_slug: str) -> CommonEvent:
        return CommonEvent(type=SYSTEM, data={
            "subtype": wire.SUBTYPE_MEETING_AGENT_FAILED,
            "agent": agent_slug,
            "error": failures.get(agent_slug) or "unknown error",
        })

    async def _run_agent(agent_slug: str) -> None:
        """Run one agent, forwarding events to its queue."""
        q = agent_queues[agent_slug]
        sid = agent_sessions[agent_slug]
        layer = _session_layer(sid, agent_slug)
        tracker = _TurnTracker(agent_slug, sid, agent_slug == meeting["moderator"])

        try:
            clear_meeting_turn_routed(sid)
            async with layer.session_lock(sid):
                layer = await _ready_for_turn(meeting, agent_slug, sid)
                async for event in layer.send_message(sid, prompts[agent_slug]):
                    if not tracker.observe(event):
                        continue
                    await q.put(event)
            tracker.raise_if_lost()
        except Exception as e:  # noqa: BLE001  # an agent's failed turn is marked failed, the meeting goes on
            logger.error("Meeting %s: agent %s failed: %s", meeting_id, agent_slug, e)
            tracker.tools_called.add("_failed")
            failures[agent_slug] = str(e)[:200]
        finally:
            clear_meeting_turn_routed(sid)

        if tracker.stopped_for_memory:
            await q.put(await _stopped_for_memory_event(agent_slug))
        if "_failed" not in tracker.tools_called:
            # Background work the agent left running keeps resolving after its turn.
            _start_participant_bg_monitors(agent_slug, sid, meeting["parent_chat_id"])

        agent_results[agent_slug] = tracker.result()
        await q.put(None)  # done sentinel

    # Start all agents simultaneously
    tasks = [asyncio.create_task(_run_agent(a)) for a in ready_agents]

    # Stream agents one at a time — first to produce events goes first
    remaining = set(ready_agents)
    results_ordered: list[TurnResult] = []

    while remaining:
        # Wait for any remaining agent to have events ready
        chosen = None
        while not chosen:
            for a in list(remaining):
                if not agent_queues[a].empty():
                    chosen = a
                    break
            if not chosen:
                await asyncio.sleep(0.05)

        remaining.discard(chosen)

        first = await agent_queues[chosen].get()
        failed = agent_results.get(chosen)
        if first is None and failed and "_failed" in failed.tools_called:
            await event_queue.put(_failed_line(chosen))     # nothing of its turn to show
            results_ordered.append(failed)
            continue

        # Emit turn_start
        ad = await run_db(agent_store.get_agent, chosen)
        await event_queue.put(CommonEvent(type=SYSTEM, data={
            "subtype": wire.SUBTYPE_MEETING_TURN_START,
            "meeting_id": meeting_id,
            "agent": chosen,
            "agent_display_name": (ad or {}).get("display_name", chosen),
            "agent_color": (ad or {}).get("color", ""),
        }))

        # Forward events live from this agent's queue
        event = first
        while event is not None:
            event.data["_meeting_agent"] = chosen
            await event_queue.put(event)
            event = await agent_queues[chosen].get()

        # Collect result and emit turn_end — cost is added by meeting_produce
        result = agent_results.get(chosen)
        if result and "_failed" in result.tools_called:
            # What it did stands, and the person reads why it stopped, as on a live turn.
            await event_queue.put(_failed_line(chosen))
            results_ordered.append(result)
            continue
        await event_queue.put(CommonEvent(type=SYSTEM, data={
            "subtype": wire.SUBTYPE_MEETING_TURN_END,
            "agent": chosen,
            "cost_usd": 0,  # placeholder — meeting_produce emits actual cost
        }))
        if result:
            results_ordered.append(result)

    # Ensure all tasks complete
    await asyncio.gather(*tasks, return_exceptions=True)

    return results_ordered

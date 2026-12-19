"""ChatStreamPump — decoupled stream processor for dashboard chat turns.

Runs independently of WebSocket connections:
- Reads CommonEvent objects from producer via event queue
- Maintains live streaming state (_chat_streaming_state)
- Saves text and events to DB at turn boundaries
- Optionally forwards events to an attached WS subscriber

Execution-layer agnostic: consumes CommonEvent (not ClaudeStreamChunk).

Module-level state (_active_pumps here, _pending_permissions in
pump_prompts.py and re-exported here) is imported by ws/dashboard.py;
_session_cumulative_cost and _GOAL_UNSET are
defined beside the handlers in pump_event_handlers.py and re-exported here
for the tests.
"""

import asyncio
import contextlib
import functools
import json
import logging
import time
import uuid
from datetime import datetime, timezone

import psycopg

from core import background, drain
from core.events import (
    chat_writer,
    input_queue,
    turn_checkpoint,
    turn_ending,
)
from core.events.pump_event_handlers import (  # _GOAL_UNSET and the cost map are re-exported here for the tests
    _GOAL_UNSET,
    _session_cumulative_cost,
)
from core.events.pump_loop import PumpLoopMixin
from core.events.pump_persist import (  # noqa: F401
    DELEGATE_TOOL,
    _recovery_suppress_flush,
    suppress_recovery_flush,
)
from core.events.pump_prompts import (  # noqa: F401
    _RETRY_QUIET_S,
    _call_key,
    _pending_permissions,
)
from core.events.pump_queue import (
    PRESS_STEERED,
    STEER_ACCEPTED,
    VOID,
)
from core.events.pump_rows import (  # noqa: F401
    _open_turn_row,
    _record_usage,
    _serialize_turn_rows,
    _stored_binding,
)
from core.events.pump_viewers import (
    _ViewerQueue,
)
from core.events.replay_overlap import ReplayOverlap
from core.events.stored_wakes import (  # noqa: F401
    _stored_wake_chats,
    note_stored_wake,
    store_chat_wake,
    stored_wakes_noted,
    take_stored_wake,
)
from core.events.tool_fees import paid_tool, untold
from core.events.turn_cards import (  # noqa: F401
    _card_frame,
    _pass_takes,
    shelve_undelivered,
    the_pass_takes_it,
    turn_ended_block,
    undelivered_card,
)
from services.notifications import notification_manager
from storage import database as task_store
from storage.automation import run_status
from storage.chat import open_turns
from storage.pg import run_db
from ws import chat_phase, wire_events as wire

# isort: split
from core.events.bg_command_state import get_bg_command_registry
from core.events.common_events import (
    ERROR,  # noqa: F401
    QUEUE_TURN,
    TEXT,
    THINKING,
    WORKFLOW_PROGRESS,
    CommonEvent,
    TurnInput,
)
from core.session import session_kind, turn_holder
from core.session.session_state import (
    SystemPrompt,
    _chat_streaming_state,
    get_subagent_registry,
)

# Min seconds between workflow_progress WS forwards per workflow (the live
# tree is re-sent every tick; coalesce so a busy workflow can't flood the
# satellite WS send-queue / frame cap). The terminal
# frame and WORKFLOW_END always go through.
_WORKFLOW_PROGRESS_MIN_INTERVAL = 0.3

# LLM chat-title early-fire thresholds — canonical values live in
# services/title_generator.py (shared with the interactive funnel). Chars:
# fire once the first response crosses the length threshold. Tools: a
# tool-heavy first turn (agentic work, little prose) can run for minutes
# without crossing it — fire at the tool-call count instead; subagent/
# delegate spawns count too (they equally signal a long working turn), and
# the fire is effectively prompt-only-titled (pending text flushes per
# event; no assistant rows are persisted mid-turn) — intended cap behavior.
from services.title_generator import (  # noqa: F401  # read by the handlers' module; a test imports the tool one from here
    TITLE_CHAR_THRESHOLD as _TITLE_CHAR_THRESHOLD,
    TITLE_TOOL_THRESHOLD as _TITLE_TOOL_THRESHOLD,
)

logger = logging.getLogger("otodock")

# Text and thinking deltas coalesce per pump: a delta goes out at once when
# none went out in the last window, else it joins one pending frame flushed
# at the window's end (any other frame flushes it first). A token-by-token
# engine then costs at most one delta frame per window per viewer.
_DELTA_FLUSH_S = 0.04
# A dashboard viewer's queue is cut here (about 1 MB of frames): cleared, one
# PUMP_RESYNC, nothing after it, so a stalled viewer cannot grow memory.
_VIEWER_QUEUE_MAX = 2048
# Pump-local item (not a wire type): the viewer fell behind and must resync
# through a resume (chat_history, then a fresh live_state).
PUMP_RESYNC = "resync"


def _delta_key(event_type: str, payload: dict) -> tuple | None:
    """What a delta may merge with, or None when the frame never coalesces:
    a TEXT that is only content (a note only with a note), a THINKING text
    delta (same other keys), a THINKING progress ping (latest wins)."""
    if event_type == TEXT:
        return (TEXT, bool(payload.get("note"))) if payload.keys() <= {"content", "note"} else None
    if event_type == THINKING:
        phase = payload.get("phase")
        if phase == "progress":
            return ("progress",) if payload.keys() == {"phase", "estimated_tokens"} else None
        if payload.get("text") and phase not in ("start", "end"):
            others = dict(payload)
            others.pop("text")
            return (THINKING, json.dumps(others, sort_keys=True, default=str))
    return None


# Active stream pumps per chat — decoupled from WebSocket connections.
# When a WS detaches (chat switch, browser close), the pump keeps running.
# When a WS reconnects, it attaches to the existing pump for live updates.
_active_pumps: dict[str, "ChatStreamPump"] = {}  # chat_id -> pump



def pending_preview_snapshot(chat_id: str, file_id: str) -> str | None:
    """The snapshot of a document push the chat's pump holds for the turn's
    flush (pushed this turn; a checkpoint may have saved its row already,
    the same version), None when there is none. A save from the document
    pane refreshes that version rather than the file's previous one. Read on
    the loop."""
    pump = _active_pumps.get(chat_id)
    if pump is None:
        return None
    evt = pump._pending_previews.get(file_id)
    return (evt or {}).get("snapshot_id") or None


def replay_noted_wakes(chat_id: str) -> None:
    """Replay the wakes stored on ``chat_id`` once, when this process noted
    one there (``note_stored_wake``): what held them back, a turn, a session
    or a terminal, has just gone. One replay takes the mark. Call it on the
    loop."""
    if chat_id and take_stored_wake(chat_id):
        _spawn_replay(chat_id)


async def _replay_stored_wakes(chat_id: str) -> None:
    """The stored wakes of a chat whose turn just ended, through the
    delivery's sweep of one chat (its starters ask the chat's claim; a
    refused one stores the wake again for the next pump end)."""
    from services.scheduler import delivery
    try:
        chat = await run_db(task_store.get_chat, chat_id)
        if chat:
            await delivery._redeliver_chat(chat)
    except Exception:
        logger.exception("chat=%s: the stored wakes' replay failed", chat_id[:8])


#: The owner of a chat's stored wakes replayed at a turn's end (``core.background``).
REPLAY_OWNER = "wake-replay"

#: The endings of a turn whose chat the pass takes that the pass carries on
#: (``cut_by_machine``): the machine's lost marker, and an engine's error or
#: exit that reached the pump in the same instant ahead of it.
_PASS_TAKES_ENDINGS = frozenset({turn_ending.LOST, turn_ending.ERROR, turn_ending.EXITED})


def _spawn_replay(chat_id: str) -> None:
    background.spawn(_replay_stored_wakes(chat_id), name=f"replay-{chat_id[:8]}", owner=REPLAY_OWNER,
                     at_stop=background.FINISH)


class ChatStreamPump(PumpLoopMixin):
    """Decoupled stream processor for chat turns.

    Runs independently of WebSocket connections:
    - Reads CommonEvent objects from producer via event_queue
    - Maintains live streaming state (_chat_streaming_state)
    - Saves text and events to DB at turn boundaries
    - Optionally forwards events to an attached WS subscriber

    When no WS is attached, the pump continues saving to DB.
    When a WS attaches (or re-attaches), it gets the live stream.
    """

    def __init__(
        self,
        chat_id: str,
        session_id: str,
        producer: asyncio.Task,
        event_queue: asyncio.Queue,
        perm_queue: asyncio.Queue | None,
        implementing_plan: str = "",
        scope: str = "user",
        source_type: str = "chat",
        chat_owner: str = "",
        chat_agent: str = "",
        driver_tells_parked: bool = False,
        turn_kind: str = "",
    ):
        self.turn_kind = turn_kind   # the open-turn row's kind, when the source does not tell it
        self.chat_id = chat_id
        self.session_id = session_id
        self.producer = producer
        self.event_queue = event_queue
        self.perm_queue = perm_queue
        self.implementing_plan = implementing_plan
        self.scope = scope
        self.source_type = source_type
        # The chat row's owner + agent when the caller already holds them
        # (dashboard turns): the turn-start "streaming" broadcast then fires
        # synchronously in _run, in the frame order viewers expect; other
        # producers get it from the start job's result.
        self._chat_owner = chat_owner
        self._chat_agent = chat_agent
        # The driver tells the person itself when the turn parks on a prompt
        # nobody watches (the delegate echo's watchdog): no ping of our own
        # while no viewer is attached.
        self.driver_tells_parked = driver_tells_parked

        self._ws_queues: list[_ViewerQueue] = []
        self._done = False
        # PUMP_ENDED went out: a later attach() gets it at once.
        self._ended = False
        self._live_ready = False  # _init_live_state ran (start() or _run)
        # Delta coalescing (_forward_delta): the pending frame, its merge key,
        # when a delta frame last went out, the flush timer.
        self._delta_item: dict | None = None
        self._delta_key: tuple | None = None
        self._delta_sent_at = float("-inf")
        self._delta_timer: asyncio.TimerHandle | None = None
        self._abort_requested = False  # abort() sets; drives the resumed-task run-status close
        # The run a person's turn on a finished task chat took up again, as the
        # turn's open found it: the turn's close ends that run, no other.
        self._flipped_run: list[str | None] = []
        self._task: asyncio.Task | None = None
        # Terminal engine/provider error, if the stream died on one. The
        # event loop BREAKS on ERROR, so a non-empty value here is terminal
        # by construction. Task runs consult it (scheduler step 7) so an
        # engine failure ("Not logged in", a cross-engine model 400) never
        # lands as a deceptive `completed` run with empty output.
        self.last_error: str = ""
        # The typed ending of the turn (every way it ended short: a decline,
        # a limit, an error, an exit, a silence, a loss); the runner and the
        # delegator read it.
        self.last_ending: turn_ending.TurnEnding | None = None
        # The engine answered something of this pump's turns (a text, a
        # thought, a tool call): a limit that ends the turn then cut work
        # the conversation holds (``session_delivery.refusal_of``).
        self.answered = False
        # The platform's own stop ended the turn: its open-turn record stays
        # and the chat gets neither a card nor abort flags here. What the
        # chat reads is the continue pass's to write after the restart
        # (``services/scheduler/continue_pass.py``).
        self.cut_by_platform = False
        # The platform's stop aborted the pump (``note_cut_by_stop``): its cut
        # is settled when the loop ends (``_settle_stop_cut``).
        self._stop_cut_noted = False
        # The task run that drives this pump ("" for a chat's own turn), for
        # the turn's record.
        self.run_id = ""
        # A usage limit cut the turn and another account takes it on: no
        # limit card, the queue not handed back; a chat's turn continues once
        # through the reload (``chat_reload.schedule_for_limit``), a run's in
        # its next round (``TaskRun._limit_round``).
        self.limit_continues = False
        # The stored wakes and notes this pump's turn took from the chat's
        # store (a page's turn, a server turn's record): its end puts them
        # back when its prompt was never handed to the session (``sent``, the
        # layer's mark, ``handed``), or when the engine refused the turn at
        # once. Once put back (``_carried_back``) the pump sends nothing.
        self.carried: list[dict] = []
        self.sent = False
        self._carried_back = False
        # The mark's state across this pump's sends: the last one not yet
        # known taken, and how many were (a later send's refusal leaves
        # the first turn's records sent).
        self._send_open, self._sends_taken = False, 0
        # A system prompt that carries stored records, while it is sent
        # (``send_system_prompt``).
        self.sending: SystemPrompt | None = None
        # The system prompt whose engine turn runs in the stream (from its
        # ``ENGINE_TURN_SENT``), and whether that turn answered anything.
        self._prompt_turn: SystemPrompt | None = None
        self._prompt_answered = False
        # A headless rung's echo pump: a refusal at once is put back by the
        # rung (``delivery._keep_refused``), never here.
        self.refusal_is_the_rungs = False
        # A truncated replay's walk against the rows the turn saved before
        # the cut (``core/events/replay_overlap.py``), set by the recovery.
        self.replay_overlap: ReplayOverlap | None = None
        # The turn ended lost and the continue pass carries it on (its
        # machine came back without the session, ``the_pass_takes_it``): no
        # card, and a run that drives it is left for the pass to reopen.
        self.cut_by_machine = False
        # The run already took its one round after a limit (``TaskRun``).
        self.limit_round_taken = False

        # The plan's implement message (never a typed or spoken message:
        # those wait in the chat's own queue, input_queue.py), shared
        # with a producer that drains them as its next turn while the queue
        # is open (``queue_message``); one left at the close is kept in the
        # chat as an undelivered card.
        self.message_queue: list[TurnInput] = []
        self._leftover_messages: list[TurnInput] = []
        # Messages steered into the running turn with nothing from the engine
        # since (cleared at its next event), and those a lost, exited or
        # silent ending left so: the card at the pump's end tells their
        # authors.
        self._steers_unread: list[input_queue.QueuedInput] = []
        self._steers_lost: list[input_queue.QueuedInput] = []
        # An app's notes steered into the running turn with nothing from the
        # engine since (``_unread_presses_wait``), and how many the engine
        # took in this engine turn: at most ``artifact_events.QUEUE_CAP``,
        # back to 0 when a turn begins (``_engine_turn_begins``).
        self._presses_unread: list[dict] = []
        self.press_steers = 0
        # Accept jobs this pump has in flight (a steer's row, a drained
        # batch's rows, a run's review rows): a resume drains the chat's lane
        # before its cut.
        self.accepts_in_flight = 0
        # The person pressed Stop (``ws/dashboard_dispatch._on_abort``): the
        # queue was returned there, nothing is returned at the end.
        self.stopped = False
        # Who stopped it (``chat_rebuild.STOP_BY_PERSON`` or
        # ``STOP_BY_PLATFORM``), set beside ``stopped`` by each door through
        # ``chat_rebuild.mark_stopped``, which keeps a person's: only a
        # person's Stop of this turn spends a wake's tries
        # (``session_delivery.stopped_by_person``).
        self.stop_by = ""
        # The chat is being deleted (``end_for_delete``): the turn ends now,
        # no alert fires, no title is asked, the queue goes to nobody.
        self.deleting = False
        # The queue sequence at this pump's failure: the messages queued up
        # to it are returned at its end, later ones go out as the next turn.
        self._return_upto: int | None = None
        # A satellite turn the proxy may re-adopt after a restart: the id
        # ranges a steer's early save wrote, since the current engine turn
        # began (the turn's open-turn record holds every early save's).
        self._recovery_eligible: bool | None = None
        self._steer_saved_ranges: list[tuple[int, int]] = []
        # The turn's open-turn record (``storage/chat/open_turns.py``): the
        # token the start wrote (only the pump registered for the chat
        # writes one), deleted by that token at the end.
        self._turn_token = ""
        # The engine's result (DONE) arrived in the current engine turn.
        self._engine_done = False
        # Checkpoints (``turn_checkpoint.py``): the loop time of the last
        # save, the last checkpoint's job, the live twins, the checklist's
        # row, the ids of the live blocks checkpoints in flight will trim
        # (new words never go into one), the foreground subagents whose
        # spawn is done, the plan reviews answered (when), a search row owed.
        self._last_save_at: float | None = None
        self._checkpoint_fut: asyncio.Future | None = None
        self._live_twins: turn_checkpoint.Twins = {}
        self._todo_ref: turn_checkpoint.RowRef | None = None
        self._checkpoint_trims: set[int] = set()
        self._spawns_done: set[str] = set()
        self._reviews_answered: dict[str, float] = {}
        self._search_owed = False
        # System prompt queue — delivered silently (no user bubble).
        # Used for delegate results and bg nudges during background drain.
        self.system_queue: list[str] = []
        # True only when a producer actually DRAINS system_queue (dashboard
        # turn loop, duplex, meetings). Task/scheduler pumps never do — the
        # delivery ladder must not "succeed" onto a queue nobody reads
        # (queue_pump_prompt checks this flag).
        self.system_queue_consumer: bool = False
        # The person this pump's turns run as, set by a producer that runs
        # as one (the dashboard and duplex turns): a system prompt left on
        # the queue at close is stored as their wake. "" stores no person.
        self.wake_person: str = ""
        # The person the session's context names (``spender.session_person``):
        # a system prompt the pump never ran is kept for them.
        self.identity: str = ""
        # A turn the platform itself started with no socket (a delegated
        # result, a wake): the person its session was started for and what
        # started it (``lanes._run_echo_turn_pumped``). Both empty otherwise.
        self.driven_for: str = ""
        self.driven_by: str = ""
        # The person a run's turns are for when nobody types them: a lane's
        # typist (``TaskDefinition.typist``), whose limit its tools' fees
        # count in (``pump_rows.fee_owner``). "" for none.
        self.fee_person: str = ""
        # Who typed the engine turn the pump runs now (``typed_by``).
        self._typed_by: str = ""
        self.convener: str | None = None  # a meeting's convener ("" the agent's own)
        # Artifact-interaction queue (shared with producer closure) — pending
        # otodock.send payloads from display_ui artifacts, delivered as their
        # own framed turn(s) at the boundary (ws/artifact_interactions.py).
        self.artifact_queue: list[dict] = []
        # The artifact queue accepts only while a producer still drains it
        # (a typed message waits in the chat's own queue instead,
        # core/events/input_queue.py). A producer that drains it opens it
        # when it shares its list; a pump nothing drains (task run,
        # recovery, phone, delegate echo) keeps it closed, so queue_artifact
        # refuses instead of acknowledging an interaction nobody sends.
        # close_queue moves what it holds to the leftover list a viewer
        # takes once.
        self.queue_closed: bool = True
        self.artifact_leftover: list[dict] = []

        # Subagent spawn/finish tracking is authoritative in the per-session
        # SubagentRegistry (core/session/state/subagents.py), keyed by session_id —
        # the SubagentStop hook reaches it out-of-band, and it's id-keyed so
        # parallel agents finishing out of order are tracked correctly.
        # Live dynamic-workflow trees (keyed by tool_use_id) — last WS-forward
        # time per workflow for progress coalescing.
        self._wf_last_forward: dict[str, float] = {}
        # Last chats.updated_at bump — sidebar recency. Interactive turns get
        # this for free (the transcript tailer persists rows continuously); a
        # headless turn can sit inside one long tool call persisting nothing,
        # sinking a GENERATING chat down the sidebar. Any stream event is
        # activity; the touch is throttled in the event loop.
        self._activity_touch = time.monotonic()
        self._pending_text: list[str] = []  # text chunks since last event
        self._pending_note = False  # the pending segment is a progress note (TEXT ``note``)
        self._turn_blocks: list[dict] = []  # ordered text segments + events
        # Highest DB message id before this pump's first row — the id-based
        # cutoff that excludes in-flight turn saves from chat_history on live
        # reconnect (id-based, not a row count: a *windowed* resume can't index
        # a 50-row page — see ws/dashboard.py truncation). None until the start
        # job — a chat-lane read, so it is ordered after the previous pump's
        # rows — lands: no row of this turn can exist before that, so None reads
        # as "withhold nothing". Each save advances it as it lands.
        self._db_msg_cutoff_id: int | None = None
        # LLM chat-title generation (services/title_generator.py): the one-time
        # title upgrade for chats not yet LLM-titled. Fired in the TEXT handler
        # once the first response crosses _TITLE_CHAR_THRESHOLD, in the
        # TOOL_USE handler at _TITLE_TOOL_THRESHOLD tool calls, or after the
        # turn-end save for a short first response. Task chats title like every
        # chat (they live in the sidebar's Task history view); only a meeting
        # pump is excluded (its chat is the PARENT chat, titled by its own
        # turn). Armed by default — the service's atomic claim makes a
        # redundant attempt a no-op — and disarmed by the start job when the
        # row says the title was already generated.
        self._title_armed = source_type != session_kind.MEETING.source_type
        self._completed = False  # PRODUCER_DONE reached: all_done goes out after the drain
        self._owner_sub = ""
        self._tool_seen = 0  # tool calls this pump — the title tool-count trigger
        self._active_tools: dict[str, dict] = {}
        self._pending_previews: dict[str, dict] = {}  # file_id -> latest preview (flushed at turn end)
        # file_id -> the row a save wrote for its held preview, and the block
        self._preview_rows: dict[str, tuple[turn_checkpoint.RowRef, dict]] = {}
        # Armed by a preview flush; _save_turn_blocks then prunes this chat's
        # unreferenced version-pinned snapshots (reference-driven GC — must run
        # AFTER the flushed rows persist, or their snapshots look orphaned).
        self._gc_snapshots_pending = False
        self._thinking_text = ""
        self._total_cost_delta = 0.0
        # LLM-only delta (METADATA events) — used to write the LLM usage_records
        # row distinct from per-MCP rows. Computing the LLM share as
        # `_total_cost_delta - sum(_mcp_cost_by_key.values())` would drift due
        # to float subtraction; tracking it directly avoids that.
        self._llm_cost_delta = 0.0
        # MCP cost accumulated this turn by provider, model, the person the
        # call was made for and whose account the tool ran on — one
        # usage_records row per key at PRODUCER_DONE (``pump_rows.fee_owner``).
        self._mcp_cost_by_key: dict[tuple[str, str, str, str], float] = {}
        # A meeting's turns by the account and the payer that served the
        # speaker (the orchestrator stamps them on each cost event): one usage
        # row each at PRODUCER_DONE, so an account's card and cap count them.
        self._meeting_cost_by_account: dict[tuple[str, str | None], float] = {}
        # The MCP calls started and not answered (step id -> tool), and the
        # ids of the answers read (``_on_tool_answer``).
        self._open_calls: dict[str, str] = {}
        self._cut_calls: list[str] = []
        self._answered_calls: set[str] = set()
        # Seed from previous pump's last CLI cost (cumulative per process)
        self._last_session_cost = _session_cumulative_cost.get(session_id, 0.0)
        self._cost_saved = False
        # The session's stored pool binding, read by the turn-start job when
        # the pool's memory did not know the session (``_usage_snapshot``).
        self._stored_binding: dict | None = None
        self._binding_read = False
        self._meeting_agent: str | None = None  # current speaker in meetings
        self._context_used = 0
        self._context_max = 0
        self._cache_read = 0
        self._cache_write = 0
        self._input_tokens = 0
        self._output_tokens = 0

        # Plan filename: reuse across reviews in the same chat to avoid duplicates
        self._plan_filename: str = ""

        # Current todo list from TodoWrite (for live_state reconnection)
        self._current_todos: list[dict] = []
        # Codex thread goal (GOAL_UPDATE) — mirrored in live.goal + written
        # through to chats.thread_goal on change. Starts UNSET (not None): a
        # cleared event in a later pump must still NULL the column even though
        # this pump never saw the goal being set.
        self._current_goal = _GOAL_UNSET
        # Codex update_plan checklist persisted as a TodoWrite-shaped block
        # (one per turn-segment, updated in place; reset in _save_turn_blocks).
        self._todo_block: dict | None = None

        # Permission gating: only one blocking prompt shown at a time
        self._permission_active: dict | None = None  # currently shown permission
        self._permission_buffer: list[dict] = []  # queued permissions waiting
        # The "needs your input" ping: the cards shown with one (or quietly,
        # as a retried call's card) by request id -> call key, and the calls
        # whose pinged card was retired with its caller gone, key -> when.
        self._pinged: dict[str, str] = {}
        self._retried: dict[str, float] = {}
        # A question card drawn in this turn, or a plan review left waiting
        # between turns (a Codex plan), not yet followed by a message the
        # person sent (``_accept_queue_turn``, ``_accept_steer``): the
        # end-of-turn notice says what waits for them.
        self._asked = False
        self._plan_waits = False

        # Stop-and-send flags ({"fired": bool, "note": bool}) — assigned ONLY
        # by dashboard_chat._start_new_stream, whose producer drains
        # message_queue (the same ownership pattern as the shared queue
        # lists). None = foreign producer (task/meeting/duplex/delegate-echo/
        # recovery pumps) that never drains typed messages: the fire site
        # treats None as "queue-only", so an interrupt can never destroy a
        # turn whose queued message nothing would deliver.
        self.stop_and_send: dict | None = None
        # The pump records a turn the engine started by itself
        # (``wake_capture``): no driven turn to replay after a restart.
        self.records_engine_turn = False


    @property
    def is_done(self) -> bool:
        return self._done

    @property
    def typed_by(self) -> str:
        """The person who typed the engine turn the pump runs now ("" for a
        turn nobody typed: a wake, a result, a review, an app's message),
        set by its producer at each turn: a chat lane that turn delegates is
        attended only by them (``api/tasks/delegation``), and a continue of
        the turn after a cut is typed only by them (the open-turn row keeps
        it, ``open_turns.set_typist``)."""
        return self._typed_by

    @typed_by.setter
    def typed_by(self, sub: str) -> None:
        if sub == self._typed_by:
            return
        self._typed_by = sub
        if self._turn_token:
            chat_writer.submit(self.chat_id, functools.partial(
                open_turns.set_typist, self.chat_id, self._turn_token, sub), label="turn_typist")


    async def _maybe_checkpoint(self) -> None:
        """A long turn's settled blocks saved while it runs (``turn_checkpoint.due_upto``)."""
        upto = turn_checkpoint.due_upto(self, suppressed=self.chat_id in _recovery_suppress_flush)
        if upto:
            self._checkpoint_fut = self._save_turn_blocks(upto=upto)


    def _submit_turn_start(self) -> None:
        """Turn-start persistence, never awaited: the cutoff read + the row
        that says whether the title was already generated (one lane job —
        ordered after the previous pump's rows and before any of ours), plus
        the resumed-task History open. The "streaming" sidebar dot fires
        synchronously when the caller supplied the owner, else from the job.
        A stalled lane must not stop this turn from streaming: the cutoff
        stays None (withhold nothing) until the job lands."""
        chat_id = self.chat_id
        if self._chat_owner:
            self._owner_sub = self._chat_owner
            notification_manager.broadcast_chat_status(
                self._owner_sub, chat_id, chat_phase.STREAMING, agent=self._chat_agent,
            )

        # A session the pool's memory does not know has its stored binding
        # read here, for the turn's usage snapshot: a close at the turn's end
        # deletes the row on the binding writer while the cost job waits.
        from services.engines import subscription_pool
        session_id = self.session_id
        read_binding = None in subscription_pool.bound_attribution(session_id)

        live = turn_holder.live_of_pump(self)

        def _job() -> tuple[int, dict, dict | None, dict | None]:
            row = task_store.get_chat(chat_id) or {}
            return (task_store.get_last_chat_message_id(chat_id), row,
                    _stored_binding(session_id) if read_binding else None,
                    turn_holder.line_on(row, live))

        def _started(f: asyncio.Future) -> None:
            if f.cancelled() or f.exception() is not None:
                return
            cutoff, row, binding, turn_for = f.result()
            turn_holder.announce(row, turn_for, self)
            self._stored_binding, self._binding_read = binding, read_binding
            self._db_msg_cutoff_id = max(self._db_msg_cutoff_id or 0, cutoff or 0)
            if row.get("title_generated"):
                self._title_armed = False
            self._seed_cost_baseline(row)
            if not self._chat_owner:
                # Light this chat's sidebar dot on every device of its owner
                # — the authoritative turn-start signal, viewed or background.
                # Shared-only chats (synthetic agent:: owner) fan out to every
                # user of the agent via the agent arg.
                self._owner_sub = row.get("user_sub") or ""
                if self._owner_sub:
                    notification_manager.broadcast_chat_status(
                        self._owner_sub, chat_id, chat_phase.STREAMING,
                        agent=row.get("agent") or "",
                    )

        chat_writer.submit(chat_id, _job, label="turn_start").add_done_callback(_started)
        # The turn's open-turn record, its own job (a failure never touches
        # the cutoff above), by the pump that owns the chat only (a captured
        # wake's pump beside it must not replace its token). A meeting
        # pump's session is never a satellite's: none recorded.
        if _active_pumps.get(chat_id) is self:
            self._turn_token = uuid.uuid4().hex
            kind = self.turn_kind or next((k.name for k in session_kind.KINDS
                                           if k.source_type and k.source_type == self.source_type), "")
            chat_writer.submit(chat_id, functools.partial(
                _open_turn_row, chat_id, self._turn_token,
                "" if self.source_type == session_kind.MEETING.source_type else session_id,
                kind, self.run_id, self.implementing_plan, self._typed_by),
                label="turn_open")
        if session_kind.is_task_chat_id(chat_id) and self.source_type != session_kind.TASK.source_type:
            # Dashboard-RESUMED task conversation (the scheduler's own runs are
            # source_type == "task"): reflect the live turn in the Task History
            # row, which otherwise freezes on its pre-resume terminal state.
            # Terminal-states-only guard: never touch a run some other pump or
            # the scheduler still owns. The matching close is the turn-end job.
            flipped = self._flipped_run

            def _reopen() -> None:
                flipped[:] = [task_store.reopen_for_person_turn(chat_id)]

            chat_writer.submit(chat_id, _reopen, label="run_open")


    def _submit_turn_end_job(self) -> asyncio.Future:
        """The turn's last lane job: ``last_response_at`` (after every message
        row — the sidebar unread indicator), the resumed-task History close
        (compare-and-set: only a turn this pump opened), and the chat row +
        meeting flag + agent label the loop-side broadcasts consume — no
        re-read on the loop."""
        chat_id = self.chat_id
        now_iso = datetime.now(timezone.utc).isoformat()
        resumed_task = (session_kind.is_task_chat_id(chat_id)
                        and self.source_type != session_kind.TASK.source_type)
        aborted = self._abort_requested
        flipped = self._flipped_run

        def _job() -> tuple[dict | None, bool, str]:
            with contextlib.suppress(Exception):
                task_store.update_chat(chat_id, last_response_at=now_iso)
            if resumed_task and flipped and flipped[0]:
                # The user stopping the turn reads as cancelled, everything
                # else as completed, on the run this pump's open flipped and
                # only while it is still live: a wedged-pump reap stamps
                # failed + reason before aborting us, and that verdict must
                # survive. A second end of the run: no page, no report.
                try:
                    task_store.end_run(
                        flipped[0], run_status.CANCELLED if aborted else run_status.COMPLETED)
                except psycopg.Error as e:
                    logger.debug("resumed-task run status close failed: %s", e)
            chat = task_store.get_chat(chat_id)
            if not chat:
                return None, False, ""
            meeting = bool(task_store.get_active_meeting_for_chat(chat_id))
            label = notification_manager.agent_label(chat["agent"]) if chat.get("agent") else ""
            return chat, meeting, label

        return chat_writer.submit(chat_id, _job, label="turn_end")


    def _deliver(self, item: dict) -> None:
        """Put ``item`` on every subscriber's queue; never waits on a viewer.
        A bounded queue at its cap is cleared and gets one PUMP_RESYNC."""
        for q in list(self._ws_queues):
            if q.overflowed:
                continue
            if q.bounded and q.qsize() >= _VIEWER_QUEUE_MAX:
                while not q.empty():
                    q.get_nowait()
                q.put_nowait({"pump_type": PUMP_RESYNC})
                q.overflowed = True
                logger.warning(
                    "ChatStreamPump chat=%s: a viewer fell "
                    "%s frames behind; resyncing it",
                    self.chat_id, _VIEWER_QUEUE_MAX)
                continue
            q.put_nowait(item)

    def _flush_deltas(self) -> None:
        """Deliver the pending delta frame, if any (before any other frame)."""
        if self._delta_timer is not None:
            self._delta_timer.cancel()
            self._delta_timer = None
        item, self._delta_item, self._delta_key = self._delta_item, None, None
        if item is not None:
            self._delta_sent_at = time.monotonic()
            self._deliver(item)


    async def _forward_delta(self, event_type: str, payload: dict):
        """``_forward_event`` for a text or thinking delta, coalesced: at once
        when no delta frame went out in the last ``_DELTA_FLUSH_S``, else
        merged into one pending frame flushed at the window's end."""
        key = _delta_key(event_type, payload)
        if key is None:
            await self._forward_event(event_type, payload)
            return
        if not self._ws_queues:
            return
        event = {"type": wire.WIRE_OF_EVENT[event_type], **payload}
        pending = self._delta_item
        if pending is not None and self._delta_key == key:
            merged = pending["event"]
            if key[0] == TEXT:
                merged["content"] += event["content"]
            elif key[0] == THINKING:
                merged["text"] += event["text"]
            else:
                merged["estimated_tokens"] = event["estimated_tokens"]
            return
        self._flush_deltas()
        item = {"pump_type": wire.PUMP_WS_EVENT, "event": event}
        now = time.monotonic()
        if now - self._delta_sent_at >= _DELTA_FLUSH_S:
            self._delta_sent_at = now
            self._deliver(item)
            return
        self._delta_item, self._delta_key = item, key
        self._delta_timer = asyncio.get_running_loop().call_later(
            self._delta_sent_at + _DELTA_FLUSH_S - now, self._flush_deltas)


    async def _on_error_event(self, event: CommonEvent) -> None:
        """An ERROR event ends the turn: the typed ending, the account
        rested, the queue closed, the error frame, the ``turn_ended`` row."""
        err_msg = event.data.get("message", "")
        self.last_error = err_msg or "engine error"
        typed = turn_ending.from_dict(event.data.get("ending"))
        # Every error that ends the turn is typed: an untyped one
        # (a session gone, a producer's exception) is the
        # ``error`` ending with its own words, so the chat keeps
        # its card and the next message starts a new turn.
        ending = typed or turn_ending.TurnEnding(
            reason=turn_ending.ERROR, detail=err_msg or "engine error",
        )
        if drain.stopping() and ending.reason in (turn_ending.EXITED, turn_ending.LOST):
            # The shutdown closing the session is what ended the engine.
            ending = turn_ending.TurnEnding(reason=turn_ending.RESTARTED, detail=ending.detail)
            typed = None
            self.cut_by_platform = not (self.stopped or self.deleting)
        self.last_ending = ending
        if self.chat_id in _pass_takes and ending.reason in _PASS_TAKES_ENDINGS:
            # Its machine came back without the session: the pass carries the
            # turn on, also when an engine error sat ahead of the lost marker.
            # Set before the first await below, for the run's reader.
            self.cut_by_machine = not (self.stopped or self.deleting)
        # What follows (``pool_limits.follow_ending``, the one owner a
        # terminal's limit shares): the subscription rested by what ended the
        # turn (a typed limit until the window it names resets, account-wide or
        # for that model family only; a limit it did not fully name by the
        # account's reading; a transient overload only a brief nudge), the
        # queue closed before any await and before the viewer sees the error
        # (a message sent from here on waits in the chat's queue for the next
        # turn), then the turn's continuation on another account with no card
        # (the queue kept and held for the waiter), else the card.
        from services.engines import subscription_pool as _subpool
        self.limit_continues = await _subpool.follow_ending(self, ending, typed, event.data, err_msg)
        if self.limit_continues:
            self._flush_pending_text()


    async def _persist_tail(self) -> None:
        """The loop's end, first half: nothing drains the queues any more,
        the producer is ended and awaited, what the turn left unflushed is
        saved (the thinking rest, the active tools, a late steer, the spoken
        leftovers) and the plan's status lands."""
        self._done = True
        # A hook card put after the final drain, while this pump still looked
        # live, is shown between turns now (nothing awaits since the flag).
        # A failure there never skips the rest of the tail.
        from core.session import engine_prompts
        try:
            engine_prompts.hand_off_hook_cards(self.perm_queue, session_id=self.session_id,
                                               chat_id=self.chat_id)
        except Exception:
            logger.exception("ChatStreamPump: the hook cards of chat=%s were not handed off",
                             self.chat_id)
        # Whatever ended the pump (a cancelled producer, an exception),
        # nothing drains the queues any more.
        self.close_queue()
        self.producer.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self.producer

        # Save any unflushed text/events (error recovery)
        self._flush_pending_text()
        await self._flush_pending_previews()
        # Persist in-progress thinking text too — if the producer died
        # mid-stream (e.g. asyncio.LimitOverrunError on a large MCP
        # tool-result line), thinking events between phase=start and
        # phase=end would otherwise never reach _turn_blocks and the
        # block would silently vanish on chat refresh.
        if self._thinking_text:
            self._turn_blocks.append(self._stamp_speaker({
                "type": wire.THINKING, "content": self._thinking_text,
            }))
            self._thinking_text = ""
        if self.stopped:
            self._end_open_steps()
        for tool_evt in self._active_tools.values():
            self._turn_blocks.append(tool_evt)
        self._save_turn_blocks()
        self._submit_cost_job()
        self._tell_unanswered()
        # A steer the engine accepted after the loop's last read: its row
        # lands after the final save, and its frame still reaches the
        # attached viewers before their done.
        while not self.event_queue.empty():
            late = self.event_queue.get_nowait()
            if late.type == STEER_ACCEPTED:
                with contextlib.suppress(Exception):
                    await self._accept_steer(late.data)
            elif late.type == PRESS_STEERED:
                with contextlib.suppress(Exception):
                    await self._accept_press_steer(late.data)
            elif late.type == QUEUE_TURN and not late.data.get(VOID):
                # A batch the loop never took (a meeting round's): the chat's
                # again. A producer's own batch is void by now (its end above).
                self._give_back(late.data.get("inputs") or [])
        # The ending's verdict holds for a steer accepted after it was shown.
        if self.leaves_steers_unread():
            self._steers_lost.extend(self._steers_unread)
            self._unread_presses_wait()
        self._steers_unread.clear()
        self._presses_unread.clear()
        if self._leftover_messages:
            # An implement message nothing sent stays in the chat as a card.
            shelve_undelivered(self.chat_id, self._leftover_messages)
            self._leftover_messages = []
        if self._steers_lost:
            shelve_undelivered(self.chat_id, [qi.item for qi in self._steers_lost],
                               reason=wire.UNDELIVERED_NOT_READ)
            self._steers_lost = []

        if self.implementing_plan and not self.cut_by_platform and not (
                drain.stopping() and not self._completed):
            # (a turn the stop cut did not implement its plan: the continue
            # marks it when it ends)
            chat_writer.submit(
                self.chat_id,
                functools.partial(
                    task_store.update_chat_plan_status,
                    self.chat_id, self.implementing_plan, "implemented",
                ),
                label="plan_status",
            )


    def _tell_unanswered(self) -> None:
        """One line for the paid calls with no answer at the turn's end: the
        main agent's and a sub-agent's of a turn that was stopped or whose
        session ended, and one Direct LLM stopped waiting for. None of them is
        counted, and the vendor may bill them. A call Claude Code or Codex cut
        or interrupted is an error answer there, neither counted nor named.
        An answer that comes later is counted where it is read: by a later
        turn, or with none running by ``fees_between_turns``, which has a line
        for it. Not for a chat marked for a replay, which reads the turn again."""
        if self.chat_id in _recovery_suppress_flush:
            return
        with contextlib.suppress(Exception):
            names = [*self._open_calls.values(), *self._cut_calls, *untold(self.session_id)]
            paid = sorted({mcp for name in names if (mcp := paid_tool(name))})
            if paid:
                logger.warning("chat=%s: paid tool calls had no answer when the reply ended: %s",
                               self.chat_id[:8], ", ".join(paid))


    def handed(self) -> bool:
        """The layer is about to write this pump's prompt
        (``execution_layer.prompt_handed``): from now on what it carries is
        the turn's, and so are the records of the system prompt being sent.
        False when it went back already: nothing is sent."""
        if self._carried_back:
            return False
        # The send before this one was not refused: the computer took it.
        self._sends_taken += self._send_open
        self._send_open = self.sent = True
        if self.sending is not None:
            self.sending.handed()
        return True

    def refused(self) -> None:
        """The session refused the frame: that prompt was not handed over.
        Once an earlier send of this pump was taken, what the pump carries
        stays that turn's."""
        self._send_open = False
        if not self._sends_taken:
            self.sent = False
        if self.sending is not None:
            self.sending.refused()

    async def give_back_unsent(self) -> None:
        """What this pump carries goes back to the chat's store as it was, when
        its prompt was never handed to the session (the pump's end, the
        platform's stop that leaves the pump for the boot's replay); the pump
        sends nothing after it."""
        if not self.carried or self.sent or self._carried_back:
            return
        records, self.carried, self._carried_back = self.carried, [], True
        from services.scheduler import delivery
        from storage.pg import run_db
        try:
            await run_db(delivery.put_back_claimed, self.chat_id, records)
        except Exception:
            logger.exception("Unsent turn: chat %s, its %d stored record(s) were not put back",
                             self.chat_id[:8], len(records))

    async def _give_back_refused(self) -> None:
        """What the turn carried from the chat's store goes back: unsent, as
        it was (``give_back_unsent``); refused by the engine before it
        answered anything (``session_delivery.refusal_of``), as a refused
        wake (``delivery.keep_refused_turn``); sent and ended before it
        answered anything, unrefused (``unanswered_of``), as a second copy
        (``delivery.keep_unanswered``). Before the pump leaves
        ``_active_pumps``, so the person's next send takes it again."""
        if not self.carried:
            return
        if not self.sent:
            await self.give_back_unsent()
            return
        if self.refusal_is_the_rungs:
            return
        from core.session.session_delivery import (
            refusal_of,
            stopped_by_person,
            unanswered_of,
        )
        why = refusal_of(self)
        if not why and not unanswered_of(self):
            return
        records, self.carried = self.carried, []
        from services.scheduler import delivery
        try:
            if why:
                await delivery.keep_refused_turn(self.chat_id, records, why=why, typed=bool(self.typed_by))
            else:
                await delivery.keep_unanswered(self.chat_id, records, stopped=stopped_by_person(self))
        except Exception:
            logger.exception("Ended turn: chat %s, its %d stored record(s) were not put back",
                             self.chat_id[:8], len(records))

    async def _end_turn(self) -> None:
        """The loop's end, second half: the turn-end job (this pump's only
        when it still owns the chat), the rows drained before all_done, the
        live state left or trimmed to the running badges, the registry, the
        queue's hand-off and the stored wakes' replay (not for a chat being
        deleted), pump_ended, the sidebar dot and the alert, the library
        reconcile."""
        # Supersession guard: a NEWER pump may already own this chat — an
        # abort + fast resend starts the next turn's pump while this one is
        # still unwinding. Only the still-current pump may stamp the turn
        # end, tear down shared per-chat state or declare the chat ready
        # below; a late pop / "ready" broadcast from the aborted pump would
        # wipe the new turn's live state and flip the live UI idle mid-turn
        # (the session_id check alone doesn't cover Codex, where abort
        # keeps the daemon and the next turn reuses the same session_id).
        was_active_pump = _active_pumps.get(self.chat_id) is self
        end_fut = self._submit_turn_end_job() if was_active_pump else None
        if self._turn_token and not self._keeps_open_turn():
            chat_writer.submit(self.chat_id, functools.partial(
                open_turns.end_turn, self.chat_id, self._turn_token), label="turn_close")
        end_row: dict | None = None
        end_meeting = False
        end_label = ""
        still_active = was_active_pump
        try:
            # Every row of this turn is committed before the pump leaves
            # _active_pumps, forwards all_done and declares the chat ready
            # — "done" means "persisted" to the post-turn queue drain and
            # the resume re-send. The loop stays free meanwhile.
            await self._give_back_refused()
            await self._give_back_unanswered_prompt()
            await self._drain_writes()
            if end_fut is not None and not end_fut.cancelled() and end_fut.exception() is None:
                end_row, end_meeting, end_label = end_fut.result()
            if self._completed:
                await self._forward({"pump_type": wire.PUMP_ALL_DONE})
        finally:
            # Shared-state teardown runs whatever happened above (a
            # cancellation inside the drain must not leave the pump
            # registered as live). Re-check ownership: a newer pump may
            # have registered during the drain.
            # Clear live state + deregister (only if we're still the
            # current pump). EXCEPTION: while background subagents are
            # still running, keep a reduced live-state residual — the
            # running-agent badges only — so a reconnect between this
            # turn's end and the nudge turn still renders them. The
            # turn's text/widgets are in the DB now (drained above), so
            # live_blocks are dropped to avoid double-rendering against
            # chat history; the status bar's active_agents is the only
            # thing the DB can't reconstruct mid-flight. Each agent's
            # badge clears via mark_subagent_done as it finishes; the
            # nudge turn's pump pops the state fully when has_pending is
            # finally False.
            still_active = _active_pumps.get(self.chat_id) is self
            live = _chat_streaming_state.get(self.chat_id)
            if still_active and live and live.get("session_id") == self.session_id:
                if (get_subagent_registry(self.session_id).has_pending
                        or get_bg_command_registry(self.session_id).has_pending):
                    live["streaming"] = False
                    live["live_blocks"] = []
                    live["active_tools"] = []
                    live["pending_permission"] = None
                    live["thinking_active"] = False
                    live["thinking_text"] = ""
                    live["thinking_tokens"] = 0
                    live["todos"] = []
                    live["active_agents"] = [
                        a for a in live.get("active_agents", []) if a.get("active")
                    ]
                    live["active_delegates"] = [
                        d for d in live.get("active_delegates", []) if d.get("active")
                    ]
                    live["active_commands"] = [
                        c for c in live.get("active_commands", []) if c.get("active")
                    ]
                else:
                    _chat_streaming_state.pop(self.chat_id, None)
            if still_active:
                del _active_pumps[self.chat_id]
                _pass_takes.discard(self.chat_id)
                # What the chat's queue still holds: what was queued
                # before a failure goes back to its authors, the rest
                # goes out as the next turn (an attached viewer drains its
                # own on its loop's way out first). A pump that ended
                # without its result and without a Stop failed too, except
                # a chat's turn a limit cut that continues: its queue waits
                # for the continuation's waiter. A superseded pump leaves it
                # to the pump that owns the chat now.
                if (self._return_upto is None and not self._completed
                        and not self.stopped
                        and not (self.limit_continues and not self.run_id)):
                    self._return_upto = input_queue.get(self.chat_id).seq
                # A deleted chat's queue goes with the chat: nothing is
                # returned or delivered, no wake is replayed.
                if not self.deleting:
                    input_queue.on_pump_end(
                        self.chat_id, return_upto=self._return_upto,
                        viewers=self.has_viewers,
                    )
                    # A turn the pass carries on replays no stored wake: the
                    # continued turn's end does, so the two never both start
                    # the chat's session.
                    if not self.cut_by_machine:
                        replay_noted_wakes(self.chat_id)

            # Signal any remaining subscribers (a later attach gets it too)
            self._flush_deltas()
            self._ended = True
            self._deliver({"pump_type": wire.PUMP_ENDED})

        # Fire the ephemeral turn-complete signal — but NOT while background
        # subagents are still running. When the LLM spawns bg agents and ends
        # its turn ("launched, I'll review when done"), the work is not
        # actually finished; the genuine completion is the nudge turn that
        # fires once every SubagentStop has landed. Notifying here would alert
        # "finished" prematurely (and, for the in-app ping, twice). The nudge
        # turn's pump end has no pending agents, so it fires the real one.
        # notification_manager decides foreground (in-app onDone ping) vs
        # backgrounded (FCM vibration) — we just gate on "genuinely done".
        try:
            if not still_active:
                # Superseded by a newer pump for this chat: it broadcast
                # "streaming" at its _run entry, so OUR "ready" would land
                # after it and clear the live dot/stop button mid-turn.
                # The new pump owns the ready broadcast + notification.
                logger.debug(
                    "chat=%s: superseded pump — skipping ready "
                    "broadcast + end-of-turn notification", self.chat_id
                )
            elif get_subagent_registry(self.session_id).has_pending:
                logger.debug(
                    "chat=%s: end-of-turn notification deferred — "
                    "background subagents still running (nudge turn will fire it)",
                    self.chat_id
                )
                turn_holder.announce_over(end_row)
            else:
                self._fire_end_of_turn(end_row, end_meeting, end_label)
        except Exception:  # noqa: BLE001  # the end-of-turn fan-out must not break the pump's teardown
            pass  # Don't break pump cleanup for notification failure

        # Shared-library turn-end reconcile: a sandbox delete/write inside
        # a library (mirror or source) passes no proxy chokepoint — kick
        # the projector now so the agent's own change lands before it
        # reports, instead of waiting for the 5-minute sweep. No-op for
        # agents without library rows (one indexed SELECT). Uses the row
        # the turn-end job returned — no loop-side read.
        try:
            if end_row and end_row.get("agent"):
                from services.knowledge import library_projector
                library_projector.schedule_reconcile_for_agent(end_row["agent"])
        except ImportError:
            pass

        logger.info(
            "ChatStreamPump ended: chat=%s, "
            "blocks=%s, plan=%s",
            self.chat_id, len(self._turn_blocks), self.implementing_plan or 'none'
        )


    def note_cut_by_stop(self) -> None:
        """The platform's stop aborts this pump
        (``startup_shutdown._flush_active_pumps``): a turn its engine had not
        finished and nobody stopped is the platform's cut, as one whose
        engine ends under the stop is (``cut_by_platform``). A run reads it
        so and is left for its reopen, never ended with part of its answer.
        Noted here whatever the loop has read so far (a next engine turn may
        have begun unread), and judged when the loop ends alone
        (``_settle_stop_cut``), after it read what had already arrived."""
        self._stop_cut_noted = True

    def _unfinished(self) -> bool:
        """The turn's engine has not finished it, no ending came, and nobody
        stopped or deleted it."""
        return not (self._engine_done or self.last_ending is not None or self.stopped or self.deleting)

    def _settle_stop_cut(self) -> None:
        """The loop's end: the stop's cut stands only for a turn still
        unfinished now. A result or an ending already on its way when the
        stop marked it was read first: that turn had ended."""
        if self._stop_cut_noted and self._unfinished():
            self.cut_by_platform = True

    def _keeps_open_turn(self) -> bool:
        """The turn's open-turn record outlives the pump: the replay writes
        this turn (it takes the record), or the platform's stop cut it (its
        engine ended under the stop, or the pump was aborted with neither
        the engine's result nor a typed ending) and nobody stopped or
        deleted it. The boot turns the record into the cut turn's
        (``services/scheduler/cut_turns.py``)."""
        if self.chat_id in _recovery_suppress_flush:
            return True
        if self.stopped or self.deleting:
            return False
        return self.cut_by_platform or (
            drain.stopping() and not self._engine_done and self.last_ending is None)


    # The two handlers kept beside the globals they read while the rest
    # live in pump_event_handlers.py: this one's coalescing window and clock
    # share a home with _forward_delta's (the clock the characterization
    # trace replaces is this module's `time`).
    async def _on_workflow_progress(self, ed: dict, live: dict | None) -> None:
        tuid = ed.get("tool_use_id", "")
        progress = ed.get("workflow_progress", [])
        # Live state always holds the latest snapshot (reconnect accuracy).
        if live and tuid in live.get("workflows", {}):
            live["workflows"][tuid]["progress"] = progress
        # Coalesce WS forwards so a fast workflow can't flood the satellite.
        now = time.monotonic()
        if now - self._wf_last_forward.get(tuid, 0.0) >= _WORKFLOW_PROGRESS_MIN_INTERVAL:
            self._wf_last_forward[tuid] = now
            await self._forward_event(WORKFLOW_PROGRESS, {
                "tool_use_id": tuid, "workflow_progress": progress,
            })

    # Kept here: tests/core/test_status_surface.py pins the `completed`
    # compare below to this file's path.
    async def _on_context_compact(self, ed: dict, live: dict | None) -> None:
        # Context compression event (CLI auto-compact, Codex compaction, etc.)
        phase = ed.get("phase", "")
        evt = {"type": wire.CONTEXT_COMPACT, **ed}
        await self._forward({"pump_type": wire.PUMP_WS_EVENT, "event": evt})
        if phase == "completed":
            self._flush_pending_text()
            self._turn_blocks.append(evt)
            if live:
                live["live_blocks"].append(evt)
            # The engine just forgot what it had not saved: the next
            # message carries the memory-capture reminder once.
            from services.memory import memory_nudge
            memory_nudge.arm(self.session_id)
        elif phase == "usage":
            # Post-compaction gauge state (no chip, not a turn block): a
            # compaction at/after turn end has no follow-up METADATA frame,
            # so the compacted size is persisted here — a reopened chat
            # must not show the pre-compaction gauge.
            post = int(ed.get("post_tokens", 0) or 0)
            if post > 0:
                self._context_used = post
                if ed.get("context_max"):
                    self._context_max = int(ed["context_max"])
                if self.chat_id:
                    self._submit_chat_update("context_used", context_used=post)


# The background-work monitors live in pump_bg_monitors.py; re-exported here
# so `from core.events.stream_pump import bg_monitor_running` (ws/dashboard) works.
from core.events.pump_bg_monitors import (  # noqa: F401
    _bg_agent_monitor,
    _bg_command_monitor,
    bg_command_monitor_running,
    bg_monitor_running,
)


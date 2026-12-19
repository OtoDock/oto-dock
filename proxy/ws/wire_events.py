"""The wire catalogue — every frame the proxy sends a client, named once.

The dashboard socket (``/ws/dashboard``, ``ws/dashboard.py``) speaks JSON
frames ``{"type": <name>, ...}`` in both directions. This module is the one
place their names live: the outbound frames (``TEXT`` … ``WARMUP_READY``,
with a payload ``TypedDict`` each, kept in ``ws/wire_payloads.py`` and
re-exported here, and the ``FRAMES`` table that says
whether a frame belongs to one chat and how it is persisted), the inbound
messages (``IN_WARMUP`` … and the ``INBOUND`` dispatcher table both socket
loops walk), the tables the stream pump reads to turn a ``CommonEvent``
into a frame and a frame into a chat row, and the vocabularies that sit
beside the wire without being on it: the pump's item kinds (``PUMP_*``),
the hook queue's item kinds (``ITEM_*``), the notify queue's internal kinds
(``NOTIFY_*``), the live-block kinds (``LIVE_*``), the persisted row kinds
(``PERSISTED_*``), ``system.subtype`` and the reason codes the frames
carry. The dashboard's mirror is ``dashboard/src/api/wireEvents.ts``; a
proxy-side test reads it and keeps the two equal
(``tests/session/test_wire_events.py``); the acceptance test
(``tests/session/test_wire_surface.py``) refuses a frame name spelled as a
literal anywhere else.

Every string here is FROZEN: a frame name, a payload key and a persisted
``event_type`` are read by every dashboard bundle ever served, by the
phone daemon, by the share host and by every row in ``chat_messages``.
Naming a value here is the fix; renaming it is a wire change and needs
its own plan (a renamed frame took the phone pipeline down on
2026-08-14 — ``ws/phone.py``). A NEW frame is one constant, one
``TypedDict``, one ``FRAMES`` row, one mirror entry and one receiver case.

The sockets, and what each does with a type it does not know:

* **The dashboard socket** — this catalogue. The receiver
  (``hooks/useDashboardWs.ts`` with its frame handlers in
  ``hooks/dashboardWs/``) switches on the name, hands the ``pty_*``,
  ``ui``, ``check_verdict``, ``artifact_*`` and ``app_action*`` frames to a
  subscription bus, and warns ONCE per unknown type; a bundle older than
  this phase drops an unknown type silently. ``execution_mode_changed``
  is sent and never acted on (catalogued so it does not warn).
* **The phone socket** (``/ws/phone``, ``ws/phone.py``) — seven frames in
  a ``{"type", "turn", "data": {...}}`` envelope (``PHONE_*``), built from
  the pump's items by ``ws.phone._pump_item_to_phone_ws``; the daemon
  (``phone/proxy/client.py``) ignores a type it does not know.
* **The duplex daemon socket** (``ws/duplex_attach.py``) — the phone
  frames again (the same translator) plus the interactive feed; the
  daemon's ``phone/duplex/connection.py`` routes six names and drops the
  rest.
* **The duplex browser socket** (``/ws/duplex``, ``ws/duplex.py``) — its
  own ten frames (``ready``, ``state``, ``interim``, ``interim_final``,
  ``final``, ``flush``, ``pause``, ``resume``, ``end``, ``error``), listed
  in that module's docstring; ``hooks/useDuplexVoice.ts`` ignores an
  unknown type. Not catalogued here.
* **The share host** (``dashboard/src/sharehost/main.ts``, a separately
  built bundle, and ``pages/SharedChatPage.tsx``) reads no frame: it reads
  the snapshot document ``services/sharing/chat_snapshot.build`` writes
  (``version: 1``), keyed by the persisted ``event_type`` — an unknown
  kind renders as a collapsed card with the raw row.
* **The audio socket** (``ws/audio.py``) and **the satellite protocol**
  (``ws/satellite.py``, ``core/remote/*``) are their own protocols and
  are not catalogued here.

The ``error`` frame is ONE string with THREE shapes — the dashboard's
``ErrorFrame`` (``message``), the phone and duplex daemon sockets'
``PhoneErrorFrame`` (``turn``, ``data.message``) and the duplex browser
socket's ``DuplexErrorFrame`` (``reason``). Unifying them is a wire
change and stays deferred; the three names document the three readers.

A stdlib leaf: ``ws/__init__.py`` is empty, so the pump imports this at
module level without pulling the socket modules.
"""

from __future__ import annotations

from typing import NamedTuple

from core.events import common_events as _ce
from ws.wire_payloads import (  # noqa: F401
    AbortedFrame,
    ActionCardFrame,
    AppActionAckFrame,
    AppActionFrame,
    AppDeployedFrame,
    AppPushFrame,
    AppStateFrame,
    ArtifactAckFrame,
    ArtifactInteractionFrame,
    BgAgentDoneFrame,
    BgCommandDoneFrame,
    BgCommandSpawnFrame,
    CatalogFrame,
    ChatHistoryDeltaFrame,
    ChatHistoryFrame,
    ChatMetaFrame,
    ChatMovedFrame,
    ChatReadFrame,
    ChatRowsFrame,
    ChatStatusFrame,
    ChatStatusSnapshotFrame,
    CheckVerdictFrame,
    CommandsCountFrame,
    ContextCompactFrame,
    CountFrame,
    DelegateResultFrame,
    DelegateSpawnFrame,
    DocumentPreviewFrame,
    DoneFrame,
    DuplexErrorFrame,
    EngineSwitchedFrame,
    ErrorFrame,
    ExecutionModeChangedFrame,
    FileFrame,
    FileUpdatedFrame,
    GoalUpdateFrame,
    ImageGeneratingFrame,
    ImageGenFailedFrame,
    ImagesFrame,
    InstallFrame,
    LimitFrame,
    ListCardFrame,
    LivenessFrame,
    LiveStateFrame,
    LocationRequestFrame,
    MachineLinkFrame,
    McpCostFrame,
    MediaFailedFrame,
    MediaFrame,
    MediaProcessingFrame,
    MetadataFrame,
    ModeChangedFrame,
    ModelChangedFrame,
    NotificationCountFrame,
    NotificationFrame,
    OpenAppFrame,
    PermissionPromptFrame,
    PermissionResolvedFrame,
    PhoneErrorFrame,
    PlanModeFrame,
    PlanReviewFrame,
    PlanStatusFrame,
    PongFrame,
    PreWarmupReadyFrame,
    PreWarmupRefusedFrame,
    PromptRetiredFrame,
    PtyArtifactFrame,
    PtyExitFrame,
    PtyOutputFrame,
    PtyPermissionFrame,
    PtyStatusFrame,
    QuestionFrame,
    QueueClearedFrame,
    QueuedFrame,
    QueueRemovedFrame,
    QueueSentFrame,
    QueueSnapshotFrame,
    SatelliteUpdateFrame,
    SatelliteUpdateSyncFrame,
    ScheduleWakeFrame,
    ServerInfoFrame,
    ServerTurnStartFrame,
    SettingsCardFrame,
    ShareInboxFrame,
    SteeredFrame,
    SwitchEngineDeniedFrame,
    SystemFrame,
    TargetMismatchFrame,
    TaskSpawnFrame,
    TextFrame,
    ThinkingFrame,
    TitleUpdatedFrame,
    TodoUpdateFrame,
    ToolEndFrame,
    ToolInfoFrame,
    ToolJobFrame,
    ToolResultFrame,
    ToolStartFrame,
    TransferFrame,
    TurnCompleteFrame,
    UiFrame,
    UrlFrame,
    WarmupFailedFrame,
    WarmupHeartbeatFrame,
    WarmupReadyFrame,
    WarmupStartedFrame,
    WorkflowEndFrame,
    WorkflowProgressFrame,
    WorkflowStartFrame,
)

# ---------------------------------------------------------------------------
# The outbound frames of the dashboard socket
# ---------------------------------------------------------------------------

# The turn stream (the pump forwards these; every one belongs to one chat).
TEXT = "text"
THINKING = "thinking"
TOOL_START = "tool_start"
TOOL_INFO = "tool_info"
TOOL_END = "tool_end"
TOOL_RESULT = "tool_result"
TASK_SPAWN = "task_spawn"
BG_AGENT_DONE = "bg_agent_done"
BG_COMMAND_SPAWN = "bg_command_spawn"
BG_COMMAND_DONE = "bg_command_done"
BG_AGENTS_COMPLETE = "bg_agents_complete"
BG_COMMANDS_COMPLETE = "bg_commands_complete"
FG_AGENTS_COMPLETE = "fg_agents_complete"
WORKFLOW_START = "workflow_start"
WORKFLOW_PROGRESS = "workflow_progress"
WORKFLOW_END = "workflow_end"
DELEGATE_SPAWN = "delegate_spawn"
DELEGATE_RESULT = "delegate_result"
SCHEDULE_WAKE = "schedule_wake"  # the platform's own prompt into a chat (the row of a scheduled wake or of the resume after a move; only the wake sends the frame)
CHECK_VERDICT = "check_verdict"
WRAPUP = "wrapup"  # the wrap-up after a call: an event row under the conversation (services/phone/wrapup.py)
PERMISSION_PROMPT = "permission_prompt"
PLAN_REVIEW = "plan_review"
QUESTION = "question"
SETTINGS_CARD = "settings_card"   # a setting's card for every viewer of the chat (api/settings)
ACTION_CARD = "action_card"       # an action card: words and up to three buttons (api/cards)
LIST_CARD = "list_card"           # a live list the dashboard fetches for each viewer (api/cards)
PROMPT_RETIRED = "prompt_retired"   # a prompt card whose wait ended with no answer
PERMISSION_RESOLVED = "permission_resolved"   # a card answered on another socket
LOCATION_REQUEST = "location_request"
PLAN_MODE = "plan_mode"
SYSTEM = "system"
METADATA = "metadata"
MCP_COST = "mcp_cost"
TODO_UPDATE = "todo_update"
GOAL_UPDATE = "goal_update"
CONTEXT_COMPACT = "context_compact"
DONE = "done"
ERROR = "error"
ABORTED = "aborted"
LIVE_STATE = "live_state"
LIMIT_WARNING = "limit_warning"
LIMIT_REACHED = "limit_reached"
TOOL_JOB = "tool_job"  # a tool's job: its progress live, its end a row the job writes (services/tool_jobs)

# The artifacts (the hook queue's renderables; ``core/events/artifact_events.py``
# builds them, the pump and the PTY drainer forward them).
IMAGES = "images"
IMAGE_GENERATING = "image_generating"
IMAGE_GEN_FAILED = "image_gen_failed"
URL = "url"
FILE = "file"
VIDEO = "video"
AUDIO = "audio"
MEDIA_PROCESSING = "media_processing"
MEDIA_FAILED = "media_failed"
DOCUMENT_PREVIEW = "document_preview"
UI = "ui"
ARTIFACT_INTERACTION = "artifact_interaction"
ARTIFACT_ACK = "artifact_ack"
APP_ACTION = "app_action"
APP_ACTION_ACK = "app_action_ack"

# The queue and the turn's control frames.
QUEUED = "queued"
QUEUE_REMOVED = "queue_removed"
QUEUE_SENT = "queue_sent"
QUEUE_CLEARED = "queue_cleared"
QUEUE_SNAPSHOT = "queue_snapshot"
STEERED = "steered"
MODE_CHANGED = "mode_changed"
MODEL_CHANGED = "model_changed"
EXECUTION_MODE_CHANGED = "execution_mode_changed"
PLAN_STATUS = "plan_status"
SERVER_TURN_START = "server_turn_start"
CARD_REFUSED = "card_refused"   # chat_id, request_id, message: a refused card's answer
TURN_REFUSED = "turn_refused"   # chat_id, message, turn_for: a refused Stop or driving frame

# The chat and session lifecycle.
WARMUP_STARTED = "warmup_started"
WARMUP_HEARTBEAT = "warmup_heartbeat"
WARMUP_READY = "warmup_ready"
WARMUP_FAILED = "warmup_failed"
PRE_WARMUP_READY = "pre_warmup_ready"
PRE_WARMUP_REFUSED = "pre_warmup_refused"
CHAT_HISTORY = "chat_history"
CHAT_HISTORY_DELTA = "chat_history_delta"
CHAT_STATUS = "chat_status"
CHAT_STATUS_SNAPSHOT = "chat_status_snapshot"
CHAT_READ = "chat_read"
CHAT_ROWS = "chat_rows"
CHAT_META = "chat_meta"
CHAT_MOVED = "chat_moved"
# A running move's transfer: ``move_id``, ``to_label``, ``done`` and ``total``
# bytes (``total`` 0: unknown) and the ``phase`` (``MOVE_PHASES``).
CHAT_MOVE_PROGRESS = "chat_move_progress"
CHAT_VIEW_ONLY = "chat_view_only"
ENGINE_SWITCHED = "engine_switched"
SWITCH_ENGINE_DENIED = "switch_engine_denied"
LIVENESS = "liveness"
TARGET_MISMATCH = "target_mismatch"   # target_check's answer: the banner's fields, or none
TITLE_UPDATED = "title_updated"
TURN_COMPLETE = "turn_complete"

# The interactive terminal (a PTY has no pump; the bus carries these).
PTY_OUTPUT = "pty_output"
PTY_EXIT = "pty_exit"
PTY_PERMISSION = "pty_permission"
PTY_ARTIFACT = "pty_artifact"
PTY_STATUS = "pty_status"

# The user's other screens: notifications, files, apps, machines, transfers.
NOTIFICATION = "notification"
NOTIFICATION_SILENT = "notification_silent"
NOTIFICATION_COUNT = "notification_count"
FILE_UPDATED = "file_updated"
DOCUMENT_REFUSED = "document_refused"
APP_PUSH = "app_push"
APP_STATE = "app_state"
OPEN_APP = "open_app"
APP_DEPLOYED = "app_deployed"
CATALOG = "catalog"
SHARE_INBOX = "share_inbox"
INSTALL_STARTED = "install_started"
INSTALL_MCP_PLAN = "install_mcp_plan"
INSTALL_PROGRESS = "install_progress"
INSTALL_HEARTBEAT = "install_heartbeat"
INSTALL_VERIFYING = "install_verifying"
INSTALL_DONE = "install_done"
INSTALL_FAILED = "install_failed"
MCP_INSTALL_FAILED = "mcp_install_failed"
TRANSFER_STARTED = "transfer_started"
TRANSFER_MACHINE_STATE = "transfer_machine_state"
TRANSFER_PROGRESS = "transfer_progress"
TRANSFER_DONE = "transfer_done"
TRANSFER_STATE = "transfer_state"
SATELLITE_UPDATING = "satellite_updating"
SATELLITE_UPDATED = "satellite_updated"
SATELLITE_UPDATE_FAILED = "satellite_update_failed"
SATELLITE_UPDATE_SYNC = "satellite_update_sync"
MACHINE_LINK = "machine_link"   # a machine connected or left: the page reads its places again

# The connection itself.
SERVER_INFO = "server_info"
PONG = "pong"


class Frame(NamedTuple):
    """What the receiver needs to know about a frame besides its name.

    ``persisted`` is true of the pump's path; two frames have a second
    minter that persists nothing — a held Codex ``question`` (re-presented
    from the pending permissions) and the hook queue's ``permission_prompt``
    item (the ``PERMISSION_REQUEST`` event persists the block). A row minter
    (the reseed card, the undelivered-input card, the stale-rejected
    permission, the delegate-spawn fallback) spells the same constant: for
    those the row kind and the frame name coincide.
    """

    per_chat: bool
    """The frame belongs to ONE chat's stream: the receiver drops it when
    its ``chat_id`` names a chat the view is not showing (an untagged frame
    passes). False = a global frame, never filtered."""
    persisted: str | None
    """The ``chat_messages.event_type`` the frame's block is stored under,
    or None when the frame is live-only. ``TEXT`` is the exception in the
    other direction: it is stored as an ``assistant`` row (no event row)."""


# The persisted row kinds (``chat_messages.event_type``): a frame's block is
# stored under its own name except where the row kind differs.
PERSISTED_TOOL = "tool"           # tool_start + tool_info + tool_end, one row
PERSISTED_BG_NUDGE = "bg_nudge"   # the review nudge after background agents
PERSISTED_BG_COMMAND_NUDGE = "bg_command_nudge"
PERSISTED_SCHEDULE_WAKE = SCHEDULE_WAKE   # the wake's row, under the frame's own name

FRAMES: dict[str, Frame] = {
    TEXT: Frame(True, None),
    THINKING: Frame(True, THINKING),
    TOOL_START: Frame(True, PERSISTED_TOOL),
    TOOL_INFO: Frame(True, PERSISTED_TOOL),
    TOOL_END: Frame(True, PERSISTED_TOOL),
    TOOL_RESULT: Frame(True, PERSISTED_TOOL),
    TASK_SPAWN: Frame(True, TASK_SPAWN),
    BG_AGENT_DONE: Frame(True, None),
    BG_COMMAND_SPAWN: Frame(True, BG_COMMAND_SPAWN),
    BG_COMMAND_DONE: Frame(True, None),
    BG_AGENTS_COMPLETE: Frame(True, None),
    BG_COMMANDS_COMPLETE: Frame(True, None),
    FG_AGENTS_COMPLETE: Frame(True, None),   # minted by the liveness clear alone; no layer mints the subtype
    WORKFLOW_START: Frame(True, None),
    WORKFLOW_PROGRESS: Frame(True, None),
    WORKFLOW_END: Frame(True, None),
    DELEGATE_SPAWN: Frame(True, DELEGATE_SPAWN),
    DELEGATE_RESULT: Frame(True, DELEGATE_RESULT),
    SCHEDULE_WAKE: Frame(True, PERSISTED_SCHEDULE_WAKE),
    CHECK_VERDICT: Frame(False, CHECK_VERDICT),
    PERMISSION_PROMPT: Frame(True, PERMISSION_PROMPT),
    PLAN_REVIEW: Frame(True, PLAN_REVIEW),
    QUESTION: Frame(True, QUESTION),
    SETTINGS_CARD: Frame(True, SETTINGS_CARD),
    ACTION_CARD: Frame(True, ACTION_CARD),
    LIST_CARD: Frame(True, LIST_CARD),
    PROMPT_RETIRED: Frame(True, None),
    PERMISSION_RESOLVED: Frame(True, None),
    LOCATION_REQUEST: Frame(True, None),
    PLAN_MODE: Frame(True, PLAN_MODE),
    SYSTEM: Frame(True, SYSTEM),
    METADATA: Frame(True, METADATA),
    MCP_COST: Frame(True, MCP_COST),
    TODO_UPDATE: Frame(True, None),
    GOAL_UPDATE: Frame(True, None),
    CONTEXT_COMPACT: Frame(True, CONTEXT_COMPACT),
    DONE: Frame(True, None),
    ERROR: Frame(True, None),
    ABORTED: Frame(True, None),
    LIVE_STATE: Frame(True, None),
    LIMIT_WARNING: Frame(True, None),
    LIMIT_REACHED: Frame(True, None),
    TOOL_JOB: Frame(True, TOOL_JOB),
    IMAGES: Frame(True, IMAGES),
    IMAGE_GENERATING: Frame(True, IMAGE_GENERATING),   # a turn ending mid-generation freezes the placeholder
    IMAGE_GEN_FAILED: Frame(True, None),
    URL: Frame(True, URL),
    FILE: Frame(True, FILE),
    VIDEO: Frame(True, VIDEO),
    AUDIO: Frame(True, AUDIO),
    MEDIA_PROCESSING: Frame(True, None),
    MEDIA_FAILED: Frame(True, None),
    DOCUMENT_PREVIEW: Frame(True, DOCUMENT_PREVIEW),
    UI: Frame(False, UI),
    ARTIFACT_INTERACTION: Frame(False, ARTIFACT_INTERACTION),
    ARTIFACT_ACK: Frame(False, None),
    APP_ACTION: Frame(False, APP_ACTION),
    APP_ACTION_ACK: Frame(False, None),
    # The chat's queue frames are chat-routed: they reach every socket of the
    # chat's audience whatever it views, and name the chat whose queue they
    # describe (core/events/input_queue.py). A steer stays in its stream.
    QUEUED: Frame(False, None),
    QUEUE_REMOVED: Frame(False, None),
    QUEUE_SENT: Frame(False, None),
    QUEUE_CLEARED: Frame(False, None),
    QUEUE_SNAPSHOT: Frame(False, None),
    STEERED: Frame(True, None),
    MODE_CHANGED: Frame(True, None),
    MODEL_CHANGED: Frame(True, None),
    EXECUTION_MODE_CHANGED: Frame(False, None),
    PLAN_STATUS: Frame(False, None),
    SERVER_TURN_START: Frame(False, None),
    CARD_REFUSED: Frame(True, None),
    TURN_REFUSED: Frame(True, None),
    WARMUP_STARTED: Frame(False, None),
    WARMUP_HEARTBEAT: Frame(False, None),
    WARMUP_READY: Frame(False, None),
    WARMUP_FAILED: Frame(False, None),
    PRE_WARMUP_READY: Frame(False, None),
    PRE_WARMUP_REFUSED: Frame(False, None),
    CHAT_HISTORY: Frame(False, None),
    CHAT_HISTORY_DELTA: Frame(True, None),
    CHAT_STATUS: Frame(False, None),
    CHAT_STATUS_SNAPSHOT: Frame(False, None),
    CHAT_READ: Frame(False, None),
    CHAT_ROWS: Frame(True, None),
    CHAT_META: Frame(True, None),
    CHAT_MOVED: Frame(False, None),
    CHAT_MOVE_PROGRESS: Frame(False, None),
    # The viewed chat is driven from outside (a phone call): sent before the
    # read-only history of a full resume; the page re-resumes on ready.
    CHAT_VIEW_ONLY: Frame(True, None),
    ENGINE_SWITCHED: Frame(False, None),
    SWITCH_ENGINE_DENIED: Frame(False, None),
    LIVENESS: Frame(False, None),
    TARGET_MISMATCH: Frame(False, None),
    TITLE_UPDATED: Frame(False, None),
    TURN_COMPLETE: Frame(False, None),   # origin-routed: it targets chats the view is not showing
    PTY_OUTPUT: Frame(True, None),
    PTY_EXIT: Frame(True, None),
    PTY_PERMISSION: Frame(True, None),
    PTY_ARTIFACT: Frame(True, None),
    PTY_STATUS: Frame(True, None),
    NOTIFICATION: Frame(False, None),
    NOTIFICATION_SILENT: Frame(False, None),
    NOTIFICATION_COUNT: Frame(False, None),
    FILE_UPDATED: Frame(False, None),
    DOCUMENT_REFUSED: Frame(False, None),
    APP_PUSH: Frame(False, None),
    APP_STATE: Frame(False, None),
    OPEN_APP: Frame(False, None),
    APP_DEPLOYED: Frame(False, None),
    CATALOG: Frame(False, None),
    SHARE_INBOX: Frame(False, None),
    INSTALL_STARTED: Frame(False, None),
    INSTALL_MCP_PLAN: Frame(False, None),
    INSTALL_PROGRESS: Frame(False, None),
    INSTALL_HEARTBEAT: Frame(False, None),
    INSTALL_VERIFYING: Frame(False, None),
    INSTALL_DONE: Frame(False, None),
    INSTALL_FAILED: Frame(False, None),
    MCP_INSTALL_FAILED: Frame(False, None),
    TRANSFER_STARTED: Frame(False, None),
    TRANSFER_MACHINE_STATE: Frame(False, None),
    TRANSFER_PROGRESS: Frame(False, None),
    TRANSFER_DONE: Frame(False, None),
    TRANSFER_STATE: Frame(False, None),
    SATELLITE_UPDATING: Frame(False, None),
    SATELLITE_UPDATED: Frame(False, None),
    SATELLITE_UPDATE_FAILED: Frame(False, None),
    SATELLITE_UPDATE_SYNC: Frame(False, None),
    MACHINE_LINK: Frame(False, None),
    SERVER_INFO: Frame(False, None),
    PONG: Frame(False, None),
}

PER_CHAT_FRAMES: frozenset[str] = frozenset(n for n, f in FRAMES.items() if f.per_chat)

# The ``event_type`` vocabulary of ``chat_messages``: every frame kind that
# is persisted under its own name, the three renamed kinds, and the rows
# the server writes without a frame (the two nudges).
PERSISTED_EVENT_TYPES: frozenset[str] = frozenset(
    {f.persisted for f in FRAMES.values() if f.persisted}
    | {PERSISTED_BG_NUDGE, PERSISTED_BG_COMMAND_NUDGE}
)

# The live-block kinds (``live_state.live_blocks[].type``): what a reconnect
# renders before the rows land. Four differ from their frame and row names.
LIVE_TEXT = TEXT
LIVE_THINKING = THINKING
LIVE_TOOL = PERSISTED_TOOL
LIVE_AGENT = "agent"          # a task_spawn while it runs
LIVE_COMMAND = "command"      # a bg_command_spawn while it runs
LIVE_DELEGATE = "delegate"    # a delegate_spawn while it runs
LIVE_BLOCK_KINDS: frozenset[str] = frozenset({
    LIVE_TEXT, LIVE_THINKING, LIVE_TOOL, LIVE_AGENT, LIVE_COMMAND, LIVE_DELEGATE,
})


# ---------------------------------------------------------------------------
# The tables the pump reads: CommonEvent → wire, wire → block
# ---------------------------------------------------------------------------

# The frame a CommonEvent becomes (``core/events/pump_event_handlers._process_event``
# forwards through ``_forward_event``; a type missing here is not forwarded
# as a frame — DONE is a turn boundary, QUEUE_TURN and ARTIFACT_TURN are
# queue drains handled in ``_run``, BG_REVIEW_TURN a run's review boundary
# that forwards ``bg_*_complete`` itself, ENGINE_TURN_SENT a send's mark; QUESTION and DELEGATE_RESULT are names
# the pump never receives: the hook queue mints the ``question`` frame and
# the delivery ladder mints ``delegate_result``). The exceptions the table
# cannot say: TOOL_RESULT also emits a content-carrying ``tool_result`` frame
# before its ``tool_end``; SYSTEM drops ``task_started`` / ``task_progress``;
# METADATA carrying only a Codex thread id emits nothing; a THINKING block
# persists at ``phase == end`` only, a CONTEXT_COMPACT block at
# ``completed`` only, and TODO_UPDATE persists a ``tool`` block named by
# ``tool_roles.TODO_SNAPSHOT``.
WIRE_OF_EVENT: dict[str, str] = {
    _ce.TEXT: TEXT,
    _ce.THINKING: THINKING,
    _ce.TOOL_USE: TOOL_START,
    _ce.TOOL_INPUT: TOOL_INFO,
    _ce.TOOL_RESULT: TOOL_END,
    _ce.PERMISSION_REQUEST: PERMISSION_PROMPT,
    _ce.SUBAGENT_START: TASK_SPAWN,
    _ce.SUBAGENT_END: BG_AGENT_DONE,
    _ce.BG_COMMAND_START: BG_COMMAND_SPAWN,
    _ce.BG_COMMAND_END: BG_COMMAND_DONE,
    _ce.WORKFLOW_START: WORKFLOW_START,
    _ce.WORKFLOW_PROGRESS: WORKFLOW_PROGRESS,
    _ce.WORKFLOW_END: WORKFLOW_END,
    _ce.DELEGATE_SPAWN: DELEGATE_SPAWN,
    _ce.CHECK_VERDICT: CHECK_VERDICT,
    _ce.PLAN_MODE: PLAN_MODE,
    _ce.SYSTEM: SYSTEM,
    _ce.METADATA: METADATA,
    _ce.TODO_UPDATE: TODO_UPDATE,
    _ce.GOAL_UPDATE: GOAL_UPDATE,
    _ce.CONTEXT_COMPACT: CONTEXT_COMPACT,
    _ce.ERROR: ERROR,
    _ce.QUEUE_TURN: QUEUE_SENT,
    _ce.PRODUCER_DONE: DONE,
}

# The live block a frame opens while its work runs (the same dict is the
# ``active_*`` entry and the ``live_blocks`` entry; ``active`` flips off on
# the matching *_done / *_end frame).
LIVE_BLOCK_OF_WIRE: dict[str, str] = {
    TEXT: LIVE_TEXT,
    THINKING: LIVE_THINKING,
    TOOL_START: LIVE_TOOL,
    TASK_SPAWN: LIVE_AGENT,
    BG_COMMAND_SPAWN: LIVE_COMMAND,
    DELEGATE_SPAWN: LIVE_DELEGATE,
}


def photos_not_attached_block(count: int) -> dict:
    """The chat's notice that ``count`` photos of the person's message did
    not reach the agent: the ``system`` block its row stores, written right
    after the person's row, and the live frame carries (with its
    ``chat_id``)."""
    return {"type": SYSTEM, "subtype": SUBTYPE_PHOTOS_NOT_ATTACHED,
            "message": PHOTOS_NOT_ATTACHED_ONE if count == 1 else PHOTOS_NOT_ATTACHED_MANY,
            "count": count}


def settings_card_block(setting: str, label: str, catalog_version: int) -> dict:
    """The block a setting's card stores and the frame carries: the id, the
    label and the catalog's version, no value. The
    pump appends it to the turn, the terminal's drainer persists it and
    sends it as a window."""
    return {"type": SETTINGS_CARD, "setting": setting, "label": label,
            "catalog_version": catalog_version}


def action_card_block(card_id: str, title: str, text: str, note: str,
                      buttons: list[dict], options: list[dict]) -> dict:
    """The block an action card stores and the frame carries (services/cards):
    the card's id, the server's words, the agent's note, the buttons' ids,
    labels and kinds, the options; never an action's parameters. The
    dashboard reads the card's state by its id."""
    return {"type": ACTION_CARD, "card_id": card_id, "title": title, "text": text,
            "note": note, "buttons": buttons, "options": options}


def list_card_block(kind: str, filters: dict, title: str, person: str) -> dict:
    """The block a list card stores and the frame carries (services/cards):
    the kind of list, the filters the agent asked for, the title and who
    asked for it. No row of the list travels: the dashboard fetches it with
    each viewer's own sign-in when the card renders."""
    return {"type": LIST_CARD, "kind": kind, "filters": filters, "title": title, "person": person}


def client_frame(msg: dict) -> dict:
    """A client's message with the platform's own keys taken out: a key
    starting with an underscore (``_server_kick``, ``_artifact_framed``,
    ``_focus_line``) is set by a handler that calls another in process,
    never by a browser, and a client that sent one would run a turn with
    no user row."""
    return {k: v for k, v in msg.items() if not str(k).startswith("_")}


def persisted_of(frame: str) -> str | None:
    """The row kind a frame's block is stored under (None: live-only; TEXT:
    an assistant row) — ``FRAMES`` asked by name."""
    f = FRAMES.get(frame)
    return f.persisted if f else None


# ---------------------------------------------------------------------------
# The pump's item kinds (``pump_type``): read by the stream loop
# (``ws/dashboard_chat_stream.py``), the phone translator (``ws/phone.py``)
# and the duplex forwarder (``ws/duplex_attach.py``). Never on the wire.
# ---------------------------------------------------------------------------

PUMP_WS_EVENT = "ws_event"                     # {"event": <a frame>}
PUMP_PERMISSION_PROMPT = "perm_permission_prompt"  # {"perm_data", "meeting_agent"?}
PUMP_PLAN_REVIEW = "perm_plan_review"          # {"perm_data", "filename"}
PUMP_QUESTION_PROMPT = "perm_question_prompt"  # {"perm_data"}
PUMP_MODE_RESTORED = "perm_mode_restored"      # {"mode"}
PUMP_ARTIFACT_INTERACTION = ARTIFACT_INTERACTION  # the drained chip, keys as the frame
PUMP_APP_ACTION = APP_ACTION
PUMP_IS_DONE = "is_done"                       # a turn boundary, rows saved
PUMP_ALL_DONE = "all_done"                     # every turn done, rows landed
PUMP_ERROR = "error"                           # {"message", "reason"?, "resets_at"?}
PUMP_DETACHED = "detached"                     # another socket took over
PUMP_ENDED = "pump_ended"                      # the pump finished or died
PUMP_TERMINAL: tuple[str, ...] = (PUMP_ALL_DONE, PUMP_ENDED, PUMP_ERROR)


# ---------------------------------------------------------------------------
# The hook queue's item kinds (``event_type`` of a permission-queue item):
# minted by ``api/hooks/*``, read by the pump's ``_handle_perm_event`` /
# ``_show_permission`` and the PTY drainer (``ws/dashboard_pty.py``). The
# artifact kinds and the three prompts share the frame's name; two do not.
# ---------------------------------------------------------------------------

ITEM_PERMISSION_PROMPT = PERMISSION_PROMPT
ITEM_PLAN_REVIEW = PLAN_REVIEW
ITEM_QUESTION = QUESTION                # Claude's fire-and-forget question card
ITEM_QUESTION_PROMPT = "question_prompt"  # Codex's held question (a request_id)
ITEM_SETTINGS_CARD = SETTINGS_CARD      # the settings tool's card (api/settings)
ITEM_ACTION_CARD = ACTION_CARD          # a tool's action card (api/cards)
ITEM_LIST_CARD = LIST_CARD              # a tool's list card (api/cards)
ITEM_MODE_RESTORED = "mode_restored"    # the plan-mode restore after a review
ITEM_TOOL_RESULT = TOOL_RESULT
# A prompt's wait ended with no answer: {"request_id", "caller_gone"?}; the
# pump frees its slot and forwards PROMPT_RETIRED.
ITEM_PROMPT_RETIRED = PROMPT_RETIRED
ITEM_KINDS: frozenset[str] = frozenset({
    ITEM_PERMISSION_PROMPT, ITEM_PLAN_REVIEW, ITEM_QUESTION, ITEM_QUESTION_PROMPT,
    ITEM_MODE_RESTORED, ITEM_TOOL_RESULT, ITEM_PROMPT_RETIRED, ITEM_SETTINGS_CARD, ITEM_ACTION_CARD,
    ITEM_LIST_CARD,
    IMAGES, IMAGE_GENERATING, IMAGE_GEN_FAILED, URL, FILE, VIDEO, AUDIO,
    MEDIA_PROCESSING, MEDIA_FAILED, DOCUMENT_PREVIEW, UI,
})


# ---------------------------------------------------------------------------
# The notify queue's internal kinds: proxy → the connection's own loop
# (``ws/dashboard_server_events.py``). Never on the wire; every other item
# on that queue IS a frame and is forwarded verbatim.
# ---------------------------------------------------------------------------

NOTIFY_SERVER_KICK = "_server_kick"           # the backgrounded warmup's first turn
NOTIFY_BG_NUDGE = "bg_nudge"                  # background agents finished → a review turn
NOTIFY_BG_COMMAND_NUDGE = "bg_command_nudge"  # background commands finished → a review turn
NOTIFY_LIVENESS_CLEAR = "liveness_clear"      # a session died: clear the badges
NOTIFY_CHAT_UI_FRAME = "chat_ui_frame"        # {"chat_id", "frame"}: a frame for one chat's viewer
NOTIFY_TASK_RESULT_PROMPT = "task_result_prompt"  # a delegate's result → a synthesis turn
NOTIFY_CONTINUATION_PROMPT = "continuation_prompt"  # a scheduled wake → a wake turn
NOTIFY_LOCATION_REQUEST = LOCATION_REQUEST    # {"data": <the frame>} when no pump carries it


# ---------------------------------------------------------------------------
# system.subtype and the reason codes the frames carry
# ---------------------------------------------------------------------------

# The subtypes the PROXY mints or persists: the reseed card (a frame and a
# row), the undelivered-input card and the tailers' compaction separator
# (rows only), the self-wake marker and the meeting orchestrator's seven
# (frames and rows). Two open classes ride beside them: the CLI translator
# passes every raw subtype it does not consume straight through
# (``api_retry`` … — ``core/layers/cli/translator.py``) and the Direct
# layer forwards any unknown chunk kind as a subtype
# (``core/layers/direct/layer.py``); the dashboard renders the ones it
# knows and ignores the rest. The dashboard also synthesises six of its
# own (``warmup_failed.reason`` → a card; the two nudge rows → a label).
SUBTYPE_SESSION_RESEEDED = "session_reseeded"
SUBTYPE_UNDELIVERED_INPUT = "undelivered_input"
# A turn's typed ending (``core/events/turn_ending``), persisted by the pump
# after the turn's blocks so a reload shows the card where the live ``error``
# frame showed it: ``reason``, the ``message`` (the ending's line), its
# ``detail`` and ``resets_at``, an ``exit_code`` for an exited process.
SUBTYPE_TURN_ENDED = "turn_ended"
# The one message the turn-ended card's Resume sends (the dashboard's
# ``lib/messageBlocks.RESUME_TEXT``). The cancelled-context builder passes
# over a row carrying it, so a second Resume still names the prompt that
# started the work.
RESUME_TEXT = "Continue from where you stopped."
# ``undelivered_input.reason`` of a queued message nothing sent: a delivery
# the drive gate or the session refused (``queued``) or the turn it waited
# for ended other than cleanly (``turn_failed``), both written always (the
# live return can be lost), or a Stop's or an offboarding's return no socket
# of the author took (``stopped``); a message steered into a turn whose
# engine went away with nothing after it (``not_read``); the terminal's
# abandoned cold flush carries none.
UNDELIVERED_QUEUED = "queued"
UNDELIVERED_TURN_FAILED = "turn_failed"
UNDELIVERED_STOPPED = "stopped"
UNDELIVERED_NOT_READ = "not_read"
SUBTYPE_BG_WAKE = "bg_wake"
SUBTYPE_CONTEXT_COMPRESSED = "context_compressed"   # the interactive tailers
SUBTYPE_MEETING_STARTED = "meeting_started"
SUBTYPE_MEETING_TURN_START = "meeting_turn_start"
SUBTYPE_MEETING_TURN_END = "meeting_turn_end"
SUBTYPE_MEETING_CONCLUDED = "meeting_concluded"
SUBTYPE_MEETING_AGENT_FAILED = "meeting_agent_failed"
SUBTYPE_MEETING_AGENT_STOPPED = "meeting_agent_stopped"  # the memory guard stopped its engine; it stays
SUBTYPE_MEETING_AGENT_LEFT = "meeting_agent_left"
SUBTYPE_MEETING_FAILED = "meeting_failed"
# Live only: a turn that could not wait in the chat's queue (its row was
# written: a server kick, an interaction) while the chat's machine is still
# reconnecting; ``message`` says to send it again.
SUBTYPE_MACHINE_RECONNECTING = "machine_reconnecting"
# Live, the same turn when the chat's machine is connected but did not answer
# the resume probe within the inline budget; ``message`` says to send it
# again. Persisted once in a task run's chat when the task's own machine gave
# way to the agent's default (``services/scheduler/task_run._record_target``).
SUBTYPE_MACHINE_NOT_ANSWERING = "machine_not_answering"
# Persisted in a task run's chat when its task asks for Auto and the run's
# engine has no reviewer: the run keeps Auto and what needs a review is
# refused, ``message`` says so (``core/config/task_config_builder``).
SUBTYPE_RUN_MODE = "run_mode"
# Persisted once in a chat at a boot that does not catch up (a restore, a
# downtime past a day) when results or queued messages waited there and were
# not sent; ``message`` says why and what (``continue_pass.set_aside_at_boot``).
SUBTYPE_SET_ASIDE = "set_aside"
# A cut turn whose machine has not reported, a while after the restart: the
# chat is told once, with no abort flags. Its own subtype: the card that may
# follow is another row, not this one again (``open_turns._closing_row_in``).
SUBTYPE_TURN_WAITING = "turn_waiting"
SUBTYPE_TURN_DROPPED = "turn_dropped"  # an Escape dropped a terminal's turn (``_check_dropped_turn``)
# A terminal the platform closed (its idle ceiling, or room for another) while the
# agent's background work was reported there: that work may have ended with it.
SUBTYPE_TERMINAL_CLOSED_OVER_WORK = "terminal_closed_over_work"
# A permission request the engine raised on its own channel that was refused
# with no person's answer (``core/session/engine_prompts``): ``message`` names
# the call and why (nobody answered in time, a phone call, an older
# satellite); the turn went on.
SUBTYPE_ENGINE_PROMPT_REFUSED = "engine_prompt_refused"
# A chat moved to another place (services/remote/chat_move.py): ``message``
# says from where to where and whether its memory came with it; ``reason`` is
# ``failed`` for a move that did not finish. The frame's word (``CHAT_MOVED``).
SUBTYPE_CHAT_MOVED = CHAT_MOVED
# The chat's session was rebuilt at its agent's request
# (services/remote/chat_reload.py): ``message`` says why, ``reason`` is one
# of the ``MOVED_*`` words below (a reload that did not happen, a chain that
# stopped, a chat that did not continue by itself). The live frame with
# ``terminal`` set and no message tells a viewer the chat's new terminal is
# up; it is never a row.
SUBTYPE_SESSION_RELOADED = "session_reloaded"
# The chat's line about its machine's tools (services/mcp/mcp_sync.py): its
# session started with tools still installing there, named; a second line
# says how they ended. ``message`` is the sentence.
SUBTYPE_TOOLS_INSTALLING = "tools_installing"
# Photos of a person's message that did not reach the agent (one that did
# not decode, one saved earlier that could not be read back): the row
# right after the person's (``photos_not_attached_block`` below),
# ``message`` the sentence, ``count`` how many.
SUBTYPE_PHOTOS_NOT_ATTACHED = "photos_not_attached"
PHOTOS_NOT_ATTACHED_ONE = "The photo did not reach the agent. Attach it again as JPEG or PNG."
PHOTOS_NOT_ATTACHED_MANY = "The photos did not reach the agent. Attach them again as JPEG or PNG."
# A turn that started on its machine without files still on their way there:
# the push goes on behind it (``core/remote/upload_inflight``, which holds the
# notice's words).
SUBTYPE_FILES_LATE = "files_late"
# A tool's server refused the key or the account the gateway added
# (``services/oauth/token_refusals``): ``message`` names the tool and who
# can fix it, once per session and tool.
SUBTYPE_TOOL_REFUSED = "tool_refused"
# A recording the session's model listens to that only its own limits kept a
# file (its length, its size, its format): the row comes before the reply,
# ``message`` the sentence of the limit (``core/layers/codex/remote``).
SUBTYPE_SOUND_AS_FILE = "sound_as_file"
# The refusal of a message whose text is empty and none of whose photos and
# files reached the agent: nothing of it is sent, no row is written.
NOTHING_REACHED_THE_AGENT = ("None of the photos or files reached the agent, so nothing was sent. "
                             "Attach them again, with photos as JPEG or PNG.")
# The refusal of something new while the platform holds new work for an
# update (``core.drain``) and it cannot wait in a chat's queue: a new chat's
# first message, a new meeting, a call. An app's click is refused with the
# short reason.
PLATFORM_UPDATING = "OtoDock is updating. Send it again in a few minutes."
REASON_UPDATING = "updating"
# A ``chat_moved`` row's ``reason``: the move did not finish; the agent moved
# the chat ten times in a row with no message from a person, so it does not
# continue by itself; the agent's move could not resume the chat by itself.
# A ``session_reloaded`` row takes the same three for its reload.
MOVED_FAILED = "failed"
# A ``session_reseeded`` row's ``reason``: the engine switch closed the question
# a turn waited on, with that turn.
RESEEDED_QUESTION_CLOSED = "question_closed"
MOVED_RESUME_STOPPED = "resume_stopped"
MOVED_RESUME_SKIPPED = "resume_skipped"
# A ``session_reloaded`` line about the agent's own account of a tool: one
# left the agent, or its default moved. No reload of the agent's own. Also
# the line of a chat that changed AI account.
MOVED_ACCOUNT_CHANGED = "account_changed"
# A ``session_reloaded`` line of a chat whose change of AI account waits for
# the text typed in its terminal to be sent or cleared.
MOVED_ACCOUNT_CHANGE_WAITS = "account_change_waits"
# A ``session_reloaded`` line of a chat stopped on a machine that no longer
# runs its agent for the person's role (``machine_sessions.ROLES_OFF_LINE``).
MOVED_PLACE_CHANGED = "place_changed"
# ``chat_move_progress.phase``: the platform's own staging copy, the bytes on
# the wire, the commit on the target.
MOVE_PHASE_STAGE = "stage"
MOVE_PHASE_COPY = "copy"
MOVE_PHASE_COMMIT = "commit"
MOVE_PHASES: tuple[str, ...] = (MOVE_PHASE_STAGE, MOVE_PHASE_COPY, MOVE_PHASE_COMMIT)
# A ``schedule_wake`` row's ``source`` when the platform resumed a chat after
# the agent moved it (no ``source``: a scheduled self-continuation).
WAKE_SOURCE_MOVE = "move"
# The same after the agent reloaded the chat's session.
WAKE_SOURCE_RELOAD = "reload"
# The same after the platform itself cut the chat's turn (a restart, a lost
# machine) and continued it (``services/scheduler/continue_pass.py``).
WAKE_SOURCE_CONTINUE = "continue"
# ``server_turn_start.cause``: the review of finished background work (its
# nudge row and ``bg_*_complete`` frame came just before), a worker's result
# answered, a scheduled wake, a backgrounded warmup's first turn.
CAUSE_BG_REVIEW = "bg_review"
CAUSE_DELEGATE_RESULT = DELEGATE_RESULT
CAUSE_WAKE = "wake"
CAUSE_KICK = "kick"
SERVER_TURN_CAUSES: frozenset[str] = frozenset({
    CAUSE_BG_REVIEW, CAUSE_DELEGATE_RESULT, CAUSE_WAKE, CAUSE_KICK,
})
SYSTEM_SUBTYPES: frozenset[str] = frozenset({
    SUBTYPE_SESSION_RESEEDED, SUBTYPE_UNDELIVERED_INPUT, SUBTYPE_TURN_ENDED, SUBTYPE_BG_WAKE,
    SUBTYPE_CONTEXT_COMPRESSED, SUBTYPE_MACHINE_RECONNECTING, SUBTYPE_MACHINE_NOT_ANSWERING,
    SUBTYPE_RUN_MODE, SUBTYPE_SET_ASIDE, SUBTYPE_TURN_WAITING, SUBTYPE_TURN_DROPPED,
    SUBTYPE_TERMINAL_CLOSED_OVER_WORK, SUBTYPE_ENGINE_PROMPT_REFUSED, SUBTYPE_CHAT_MOVED, SUBTYPE_SESSION_RELOADED, SUBTYPE_TOOLS_INSTALLING,
    SUBTYPE_PHOTOS_NOT_ATTACHED, SUBTYPE_FILES_LATE, SUBTYPE_MEETING_STARTED,
    SUBTYPE_MEETING_TURN_START,
    SUBTYPE_MEETING_TURN_END, SUBTYPE_MEETING_CONCLUDED, SUBTYPE_MEETING_AGENT_FAILED,
    SUBTYPE_MEETING_AGENT_STOPPED, SUBTYPE_MEETING_AGENT_LEFT, SUBTYPE_MEETING_FAILED,
    SUBTYPE_TOOL_REFUSED, SUBTYPE_SOUND_AS_FILE,
})
# The raw CLI subtypes the pump never persists (they drive registries).
SYSTEM_SUBTYPES_TRANSIENT: tuple[str, ...] = ("task_started", "task_progress")

# ``warmup_failed.reason``: the pool's classifier
# (``services/engines/subscription_pool.NoSubscriptionError``) plus the two
# spawn outcomes ``ws/dashboard_warmup.py`` names. The dashboard maps them
# onto its own system-card subtypes (``no_subscription``, ``pool_cap``,
# ``target_unavailable``, ``session_error``).
REASON_AUTH_OFF = "auth_off"
REASON_ADMIN_OAUTH_ONLY = "admin_oauth_only"
REASON_NO_POOL = "no_pool"
REASON_NONE = "none"
REASON_THROTTLED = "throttled"
REASON_OWN_SUB_EXPIRED = "own_sub_expired"
REASON_POOL_CAP = "pool_cap"
# The agent allows only local models on the engine and none is connected.
REASON_LOCAL_ONLY = "local_only"
REASON_TARGET_UNAVAILABLE = "target_unavailable"
REASON_SESSION_ERROR = "session_error"
# A chat that runs as the agent, for a person below the editor tier
# (``core/sandbox/session_config_dir.AgentStateRefused``): a role matter.
REASON_BELOW_EDITOR = "below_editor"
WARMUP_FAILED_REASONS: frozenset[str] = frozenset({
    REASON_AUTH_OFF, REASON_ADMIN_OAUTH_ONLY, REASON_NO_POOL, REASON_NONE,
    REASON_THROTTLED, REASON_OWN_SUB_EXPIRED, REASON_POOL_CAP, REASON_LOCAL_ONLY,
    REASON_TARGET_UNAVAILABLE, REASON_SESSION_ERROR, REASON_BELOW_EDITOR,
})

# ``session_reseeded.reason`` (``chats.pending_history_seed``'s kind prefix,
# ``core/session/history_seed.py``).
SEED_MACHINE_REMOVED = "machine_removed"
SEED_MOVED = "moved"
SEED_ENGINE_SWITCH = "engine_switch"
SEED_RESUME_FAILED = "resume_failed"
SEED_RETENTION = "retention"
SEED_REASONS: frozenset[str] = frozenset({
    SEED_MACHINE_REMOVED, SEED_MOVED, SEED_ENGINE_SWITCH, SEED_RESUME_FAILED,
    SEED_RETENTION,
})


# ---------------------------------------------------------------------------
# The phone socket (``ws/phone.py``): seven frames out, four messages in.
# ---------------------------------------------------------------------------

PHONE_WARMUP_READY = WARMUP_READY   # {"data": {"session_id", "llm_mode"}}
PHONE_SESSION = "session"           # {"turn", "data": {"session_id"}} — read by the daemon, minted by no live path (frozen)
PHONE_TEXT = TEXT                   # {"turn", "data": {"content"}}
PHONE_TOOL_START = TOOL_START       # {"turn", "data": {"name", "tool_use_id"}}
PHONE_TOOL_END = TOOL_END           # {"turn", "data": {"tool_use_id", "result_preview"}}
PHONE_DONE = DONE                   # {"turn", "data": {}}
PHONE_ERROR = ERROR                 # PhoneErrorFrame
# A call tool the agent called (services/phone/call_control.py): {"turn"?,
# "data": {"request_id", "action", "reason" | "target" | "question"}}; the
# daemon answers with the inbound ``call_control_result`` below.
PHONE_CALL_CONTROL = "call_control"
PHONE_FRAMES: frozenset[str] = frozenset({
    PHONE_WARMUP_READY, PHONE_SESSION, PHONE_TEXT, PHONE_TOOL_START,
    PHONE_TOOL_END, PHONE_DONE, PHONE_ERROR, PHONE_CALL_CONTROL,
})
PHONE_IN_WARMUP = "warmup"
PHONE_IN_CHAT = "chat"
PHONE_IN_ABORT = "abort"
PHONE_IN_CLOSE = "close"
PHONE_IN_CALL_CONTROL_RESULT = "call_control_result"   # {"data": {"request_id", "ok", "message"}}


# ---------------------------------------------------------------------------
# The inbound messages of the dashboard socket and the dispatcher table
# ---------------------------------------------------------------------------

IN_PRE_WARMUP = "pre_warmup"
IN_WARMUP = "warmup"
IN_CHAT = "chat"
IN_ARTIFACT_INTERACTION = ARTIFACT_INTERACTION
IN_APP_ACTION = APP_ACTION
IN_RESUME_CHAT = "resume_chat"
IN_LEAVE_CHAT = "leave_chat"     # the page shows no chat (the new-chat view)
IN_CHAT_READ = CHAT_READ
IN_PERMISSION_RESPONSE = "permission_response"
IN_QUESTION_RESPONSE = "question_response"
IN_LOCATION_RESPONSE = "location_response"
IN_PLAN_REVIEW_RESPONSE = "plan_review_response"
IN_PTY_ATTACH = "pty_attach"
IN_PTY_TAKEOVER = "pty_takeover"
IN_PTY_INPUT = "pty_input"
IN_PTY_RESIZE = "pty_resize"
IN_PTY_ATTACHMENTS = "pty_attachments"
IN_MODE_CHANGE = "mode_change"
IN_MODEL_CHANGE = "model_change"
IN_EXECUTION_MODE_CHANGE = "execution_mode_change"
IN_EXECUTION_MODE_SWITCH = "execution_mode_switch"
IN_COMPACT_CONTEXT = "compact_context"
IN_MOVE_CHAT = "move_chat"
IN_SWITCH_ENGINE = "switch_engine"
IN_PROBE_LIVENESS = "probe_liveness"
IN_TARGET_CHECK = "target_check"
IN_IMPLEMENT_PLAN = "implement_plan"
IN_ABORT = "abort"
IN_CANCEL_QUEUED = "cancel_queued"
IN_CANCEL_ALL_QUEUED = "cancel_all_queued"
IN_CLIENT_INFO = "client_info"
IN_USER_ACTIVE = "user_active"
IN_USER_IDLE = "user_idle"
IN_FOCUS = "focus"
IN_CATALOG_SUBSCRIBE = "catalog_subscribe"
IN_CATALOG_UNSUBSCRIBE = "catalog_unsubscribe"
IN_PING = "ping"
IN_CLOSE = "close"

# What the stream loop does with a message that arrives while a turn streams.
MID_STREAM_SAME = "same"      # the handler runs with the pump in hand
MID_STREAM_DETACH = "detach"  # the loop detaches and hands the message back
MID_STREAM_END = "end"        # the loop detaches and ends (the socket is closing)
MID_STREAM_DROP = "drop"      # logged and dropped until the turn ends


class Inbound(NamedTuple):
    handler: str      # a DashboardConnection method: async (msg, *, stream=None)
    mid_stream: str   # MID_STREAM_*
    # The frame drives the chat (answers, keys, picks, a stop): between turns
    # the router refuses it while the chat's live session sits on another
    # person's computer (ws/dashboard_chat_move.py). A send and a warmup ask
    # in their own handlers (they may hand the chat over first).
    drives: bool = False


INBOUND: dict[str, Inbound] = {
    IN_PRE_WARMUP: Inbound("_on_pre_warmup", MID_STREAM_DETACH),
    IN_WARMUP: Inbound("_on_warmup", MID_STREAM_DETACH),
    IN_CHAT: Inbound("_on_chat", MID_STREAM_SAME),
    IN_ARTIFACT_INTERACTION: Inbound("_on_artifact_interaction", MID_STREAM_SAME, drives=True),
    IN_APP_ACTION: Inbound("_on_app_action", MID_STREAM_SAME, drives=True),
    IN_RESUME_CHAT: Inbound("_on_resume_chat", MID_STREAM_DETACH),
    IN_LEAVE_CHAT: Inbound("_on_leave_chat", MID_STREAM_DETACH),
    IN_CHAT_READ: Inbound("_on_chat_read", MID_STREAM_SAME),
    IN_PERMISSION_RESPONSE: Inbound("_on_permission_response", MID_STREAM_SAME, drives=True),
    IN_QUESTION_RESPONSE: Inbound("_on_question_response", MID_STREAM_SAME, drives=True),
    IN_LOCATION_RESPONSE: Inbound("_on_location_response", MID_STREAM_SAME, drives=True),
    IN_PLAN_REVIEW_RESPONSE: Inbound("_on_plan_review_response", MID_STREAM_SAME, drives=True),
    IN_PTY_ATTACH: Inbound("_on_pty_attach", MID_STREAM_DROP),
    IN_PTY_TAKEOVER: Inbound("_on_pty_takeover", MID_STREAM_DROP, drives=True),
    IN_PTY_INPUT: Inbound("_on_pty_input", MID_STREAM_DROP, drives=True),
    IN_PTY_RESIZE: Inbound("_on_pty_resize", MID_STREAM_DROP),
    IN_PTY_ATTACHMENTS: Inbound("_on_pty_attachments", MID_STREAM_DROP, drives=True),
    IN_MODE_CHANGE: Inbound("_on_mode_change", MID_STREAM_SAME, drives=True),
    IN_MODEL_CHANGE: Inbound("_on_model_change", MID_STREAM_SAME, drives=True),
    IN_EXECUTION_MODE_CHANGE: Inbound("_on_execution_mode_change", MID_STREAM_DROP, drives=True),
    IN_EXECUTION_MODE_SWITCH: Inbound("_on_execution_mode_switch", MID_STREAM_DROP, drives=True),
    IN_COMPACT_CONTEXT: Inbound("_on_compact_context", MID_STREAM_DROP, drives=True),
    IN_MOVE_CHAT: Inbound("_on_move_chat", MID_STREAM_DROP),
    IN_SWITCH_ENGINE: Inbound("_on_switch_engine", MID_STREAM_SAME, drives=True),
    IN_PROBE_LIVENESS: Inbound("_on_probe_liveness", MID_STREAM_DROP),
    IN_TARGET_CHECK: Inbound("_on_target_check", MID_STREAM_SAME),
    IN_IMPLEMENT_PLAN: Inbound("_on_implement_plan", MID_STREAM_DROP, drives=True),
    IN_ABORT: Inbound("_on_abort", MID_STREAM_SAME, drives=True),
    IN_CANCEL_QUEUED: Inbound("_on_cancel_queued", MID_STREAM_SAME),
    IN_CANCEL_ALL_QUEUED: Inbound("_on_cancel_all_queued", MID_STREAM_SAME),
    IN_CLIENT_INFO: Inbound("_on_client_info", MID_STREAM_DROP),
    IN_USER_ACTIVE: Inbound("_on_user_active", MID_STREAM_SAME),
    IN_USER_IDLE: Inbound("_on_user_idle", MID_STREAM_SAME),
    IN_FOCUS: Inbound("_on_focus", MID_STREAM_SAME),
    IN_CATALOG_SUBSCRIBE: Inbound("_on_catalog_subscription", MID_STREAM_SAME),
    IN_CATALOG_UNSUBSCRIBE: Inbound("_on_catalog_subscription", MID_STREAM_SAME),
    IN_PING: Inbound("_on_ping", MID_STREAM_SAME),
    IN_CLOSE: Inbound("_on_close", MID_STREAM_END),
}

# A handler's return values (both loops read them).
HANDLED_CLOSE = "close"   # the between-turns loop: close the socket
HANDLED_BREAK = "break"   # the stream loop: the turn's loop ends (an abort)

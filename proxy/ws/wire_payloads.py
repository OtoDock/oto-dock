"""The payload of every frame of the wire catalogue (``ws/wire_events.py``): one
``TypedDict`` per frame, keyed as the wire is (frozen), with ``_PerChat`` carrying the
optional ``chat_id`` tag the stream loop stamps, and the two other shapes of ``error``.

A stdlib leaf, like the catalogue that re-exports every public name here."""

from __future__ import annotations

from typing import Any, NotRequired, TypedDict

# ---------------------------------------------------------------------------
# The payloads (one TypedDict per frame; ``_PerChat`` carries the optional
# ``chat_id`` tag the stream loop stamps). Keys are the wire's, frozen.
# ---------------------------------------------------------------------------

class _PerChat(TypedDict, total=False):
    chat_id: str


class TextFrame(_PerChat):
    content: str
    note: NotRequired[bool]  # a progress note: the agent's words between steps, drawn faint


class ThinkingFrame(_PerChat, total=False):
    phase: str            # start | delta | progress | end
    text: str
    estimated_tokens: int
    note: bool            # on an end: the block is re-sent as a note text, the page drops it


class ToolStartFrame(_PerChat, total=False):
    name: str
    tool_id: str


class ToolInfoFrame(_PerChat, total=False):
    name: str
    summary: str
    tool_input: Any
    file_path: str


class ToolEndFrame(_PerChat, total=False):
    name: str
    tool_id: str


class ToolResultFrame(_PerChat, total=False):
    tool_name: str
    tool_use_id: str
    summary: str
    result_content: str
    is_error: bool


class TaskSpawnFrame(_PerChat, total=False):
    description: str
    subagent_type: str
    run_in_background: bool
    tool_use_id: str
    tool_input: Any


class BgAgentDoneFrame(_PerChat):
    tool_use_id: str


class BgCommandSpawnFrame(_PerChat, total=False):
    tool_use_id: str
    command: str
    description: str


class BgCommandDoneFrame(_PerChat, total=False):
    tool_use_id: str
    status: str


class CountFrame(_PerChat):
    """``bg_agents_complete``, and the base of ``bg_commands_complete``."""
    count: int
    # A run's own review starts here, inside the run's turn (the task
    # producer's): the viewer ends the bubble and draws the nudge's line.
    review: NotRequired[bool]


class CommandsCountFrame(CountFrame):
    """``bg_commands_complete``."""
    # A review sent while other commands run on (the monitor's stall review):
    # the viewer keeps the running ones' badges.
    still_running: NotRequired[int]


class WorkflowStartFrame(_PerChat, total=False):
    tool_use_id: str
    workflow_name: str


class WorkflowProgressFrame(_PerChat, total=False):
    tool_use_id: str
    workflow_progress: list


class WorkflowEndFrame(_PerChat):
    tool_use_id: str


class DelegateSpawnFrame(_PerChat, total=False):
    """``chat_id`` on the persisted row is the WORKER chat; on the live
    frame the stream loop's tag overwrites it (a payload collision, deferred)."""
    task_id: str
    task_name: str
    agent: str
    surface: str
    prompt_preview: str
    prompt: str


class DelegateResultFrame(_PerChat, total=False):
    task_id: str
    task_name: str
    agent: str
    output_text: str
    status: str           # a storage/automation/run_status.py DELEGATE_RESULTS word
    # A worker turn's typed ending (any of turn_ending.REASONS) and its reset
    # time; the dashboard keeps its status icon.
    reason: str
    resets_at: str
    # A failed run's newest failing check verdict (services/checks, the
    # evaluator's row), when one landed since the run started.
    verdict: dict
    # Background work (a command, a subagent) still running when the worker's
    # turn ended; the delegating chat's prompt names the count.
    background_pending: int
    # The run's own end cut the worker's turn short and it left no report (no
    # file, no "Blocked on:" line): services/scheduler/lanes.report_missing.
    # Absent otherwise.
    report_missing: bool
    # The deliverables the worker attached, as they landed in the
    # delegator's tree (``{path, bytes}``, agent-tree-relative), and the
    # ones that did not land, each with its reason (``{path, reason}``).
    files: list
    files_skipped: list
    # The worker's own chat, for the card's link to the lane (``chat_id`` is
    # the delegating chat this frame belongs to). Absent for a run with none.
    worker_chat_id: str
    # The run whose report this is (``task_runs.id``): its row and its wake
    # record carry it too.
    run_id: str


class ScheduleWakeFrame(_PerChat):
    """The platform's own prompt into the chat, sent where a scheduled wake's
    row is written (``task_id`` names the continuation). The move's resume
    writes the same row with ``source`` and sends no frame. The dashboard
    draws the card and opens the answer's bubble under it."""
    prompt: str
    task_id: NotRequired[str]
    source: NotRequired[str]


class CheckVerdictFrame(_PerChat, total=False):
    """The card event of ``services/checks/render.card_event``, forwarded
    as-is (``check``, ``status``, ``summary``, ``findings``, ``round``…)."""
    check: str
    status: str
    summary: str
    findings: list
    round: int
    rounds: int
    ran_on: str


class PermissionPromptFrame(_PerChat, total=False):
    request_id: str
    tool_name: str
    tool_input: Any
    description: str
    meeting_agent: str


class PlanReviewFrame(_PerChat, total=False):
    request_id: str
    plan: str
    tool_input: Any
    filename: str


class QuestionFrame(_PerChat, total=False):
    request_id: str       # present for a held (Codex) question only
    tool_name: str
    tool_input: Any


class SettingsCardFrame(_PerChat):
    """A setting's card: the settings tool asked for
    it through ``POST /v1/settings/card``. The row and the frame carry the
    catalog's id, its label and the catalog's version, never a value: the
    dashboard reads the value with each viewer's own sign-in."""
    setting: str
    label: str
    catalog_version: int


class ActionCardFrame(_PerChat):
    """An action card (services/cards): the card's id, the server's words,
    the agent's note, the buttons (id, label, kind, a say button's message)
    and the declared options; never an action's parameters. The dashboard
    reads the card's state by its id."""
    card_id: str
    title: str
    text: str
    note: str
    buttons: list
    options: list


class ListCardFrame(_PerChat):
    """A list card (services/cards): the kind of list, the filters, the
    title and who asked for it. The rows are fetched by the dashboard with
    each viewer's own sign-in, never carried."""
    kind: str
    filters: dict
    title: str
    person: str


class PromptRetiredFrame(_PerChat):
    request_id: str       # the permission, plan review or held question card


class _PermissionResolvedBase(_PerChat):
    request_id: str       # the permission, plan review or held question card


class PermissionResolvedFrame(_PermissionResolvedBase, total=False):
    """A card answered on another socket of the chat: every other viewer
    closes it the way its own answer would (a permission with ``approved``,
    a plan review with its ``action``, a question with the id alone)."""
    approved: bool
    action: str


class LocationRequestFrame(_PerChat):
    request_id: str


class PlanModeFrame(_PerChat, total=False):
    action: str           # enter | exit
    plan: str
    filename: str
    tool_input: Any


class SystemFrame(_PerChat, total=False):
    subtype: str
    message: str
    machine_name: str
    reason: str
    agent: str
    agent_display_name: str
    agent_color: str
    round: int
    participants: list
    max_rounds: int
    max_turns: int
    meeting_id: str
    mcp: str
    pct: int
    phase: str
    terminal: bool
    resets_at: str
    # An undelivered message's card: the refusal's own sentence.
    why: str


class MetadataFrame(_PerChat, total=False):
    cost_usd: float
    cost_billed: bool
    duration_ms: int
    duration_api_ms: int
    context_used: int
    context_max: int
    cache_read: int
    cache_write: int
    input_tokens: int
    output_tokens: int


class McpCostFrame(_PerChat):
    cost_usd: float
    cost_billed: bool
    provider: str
    model: str
    tool: str
    mcp: str


class TodoUpdateFrame(_PerChat):
    todos: list


class GoalUpdateFrame(_PerChat):
    goal: dict | None


class ContextCompactFrame(_PerChat, total=False):
    phase: str            # started | completed | failed | usage
    trigger: str          # auto | manual
    pre_tokens: int
    post_tokens: int
    context_max: int
    messages_summarized: int


class DoneFrame(_PerChat):
    pass


class _ErrorFrameBase(_PerChat):
    message: str


class ErrorFrame(_ErrorFrameBase, total=False):
    """The dashboard socket's error: a message, a chat tag when mid-turn, and
    for a turn that ended typed, its ending: ``reason`` (one of
    ``core/events/turn_ending.REASONS``: ``declined``, ``limit``, ``error``,
    ``exited``, ``silent``, ``lost``) and ``resets_at`` (ISO-8601 UTC, ""
    when unknown). A pump's frame always carries ``chat_id`` and a ``done``
    follows it once the turn's rows landed; a bare error (the dispatcher's
    refusal of one message) carries neither. The refusal of a message the
    page drew no bubble for (a queue-only send during "Getting ready", a
    busy send) names its ``queue_id`` and nothing else, so the page keeps
    its warmup and hands the text back (the turn rule's: ``turn_for``). A
    plan's Implement refused names its ``plan_path``: the page offers the
    plan again and says why."""
    reason: str
    resets_at: str
    queue_id: str
    turn_for: dict
    turn_chat: str
    plan_path: str


class AbortedFrame(_PerChat):
    pass


class LiveStateFrame(_PerChat, total=False):
    streaming: bool
    session_id: str
    started_at: float
    live_blocks: list
    active_tools: list
    active_agents: list
    active_delegates: list
    active_commands: list
    pending_permission: dict | None
    thinking_active: bool
    thinking_text: str
    thinking_tokens: int
    todos: list
    goal: dict | None
    workflows: dict
    meeting_agent: str | None
    meeting_participants: list


class LimitFrame(_PerChat, total=False):
    """``limit_warning`` / ``limit_reached``: the pool cap, or the usage
    periods (``monthly``, ``weekly``, ``self``) spread in."""
    pool: dict
    monthly: dict | None
    weekly: dict | None
    self: dict


class ToolJobFrame(_PerChat):
    """``tool_job``: a tool's job in its chat (``services/tool_jobs``), live
    while it runs; its end is also a row of the same kind."""
    job_id: str
    title: str
    state: str
    fraction: float | None
    message: str
    person: str
    set_up_by: str
    line: NotRequired[str]  # the end's own line, sent once its row is in the chat
    answer: NotRequired[str]  # with the line: the tool's answer, where the work is


class ImagesFrame(_PerChat):
    images: list


class ImageGeneratingFrame(_PerChat, total=False):
    prompt_preview: str
    model: str


class ImageGenFailedFrame(_PerChat):
    pass


class UrlFrame(_PerChat, total=False):
    url: str
    title: str
    description: str


class FileFrame(_PerChat, total=False):
    filename: str
    download_url: str
    description: str


class MediaFrame(_PerChat, total=False):
    """``video`` / ``audio``."""
    src_kind: str         # url | token
    url: str
    token: str
    media_url: str
    mime: str
    caption: str
    title: str
    poster: str


class MediaProcessingFrame(_PerChat, total=False):
    media_kind: str       # video | audio
    caption: str


class MediaFailedFrame(_PerChat, total=False):
    error: str


class DocumentPreviewFrame(_PerChat, total=False):
    wopi_url: str
    # The WOPI token, on the live frame only (artifact_events.LIVE_ONLY_KEYS):
    # a stored row drops both, and a card from history mints its own.
    access_token: str
    access_token_ttl: int  # the token's expiry, epoch milliseconds
    filename: str
    file_id: str
    download_url: str
    snapshot_id: str
    generation: int
    version: int  # the push's number among the file's pushes in the chat


class UiFrame(_PerChat, total=False):
    token: str
    ui_url: str
    title: str
    height: int | None
    path: str


class ArtifactInteractionFrame(_PerChat, total=False):
    token: str
    title: str
    payload: Any


class ArtifactAckFrame(TypedDict, total=False):
    token: str
    status: str           # sent | queued | denied | unavailable
    reason: str


class AppActionFrame(_PerChat, total=False):
    app_id: str
    slug: str
    title: str
    action_id: str
    label: str
    prompt: str


class AppActionAckFrame(TypedDict, total=False):
    app_id: str
    action_id: str
    status: str
    reason: str


class _QueueAttachments(TypedDict, total=False):
    """The attachment meta a queued or steered message carries
    (``TurnInput.frame_fields``): the photos as saved (``{name, path}``) and
    the validated files (``{path, name}``); absent on a text-only message.
    ``card`` (``{card_id, button}``) marks a message a card's say button
    sent for the person."""
    images: list
    files: list
    card: dict


class _QueueWaiting(TypedDict, total=False):
    """Why a message waits beyond the chat's turn: ``reconnect`` while the
    chat's machine is reconnecting (``input_queue.WAITING_RECONNECT``)."""
    waiting: str


class _QueueChip(_PerChat, _QueueAttachments, _QueueWaiting):
    queue_id: str         # the client-minted id of the waiting message
    text: str
    author_sub: str       # who typed it (a shared chat shows a teammate's chips)
    view_chat_id: str     # the chat its author viewed when not the queue's own


class QueuedFrame(_QueueChip):
    index: int            # its place in the chat's queue


class _Returned(_QueueAttachments, total=False):
    """On the author's sockets only: the message handed back to the
    composer (``returned: true``, the text and the attachments)."""
    returned: bool
    text: str


class QueueRemovedFrame(_PerChat, _Returned):
    queue_id: str
    index: int


class QueueSentFrame(_PerChat, _QueueAttachments):
    queue_ids: list       # the queued messages the turn took
    message_ids: list     # their chat_messages ids (one row per message)
    text: str             # the batch joined, as the engine got it


class QueueClearedFrame(_PerChat, _Returned):
    queue_ids: list
    reason: str           # cancel, stopped, turn_failed, drive_refused, revoked, past_day


class _QueueSnapshotBase(_PerChat):
    messages: list        # the chat's waiting messages, as ``_QueueChip`` entries


class QueueSnapshotFrame(_QueueSnapshotBase, total=False):
    queue_chat_id: str    # the queue's own chat when the viewed chat is a sibling run's


class _SteerMeta(TypedDict, total=False):
    event_data: dict      # a delegated steer: the delegating agent's identity (lane_steer)
    queue_id: str
    message_id: int       # the steer's row: its place in the chat


class SteeredFrame(_PerChat, _QueueAttachments, _SteerMeta):
    text: str


class ModeChangedFrame(_PerChat):
    mode: str
    refusal: NotRequired[str]  # why a live terminal took no pick: the button shows ``mode`` again


class ModelChangedFrame(_PerChat):
    model: str


class ExecutionModeChangedFrame(_PerChat):
    # ``chat_id``: the chat the ack or a refused pick's echo is about; absent
    # for a new chat's pick (nothing to apply it to yet). Not a per-chat
    # stream frame: the dashboard matches the id itself.
    execution_mode: str


class PlanStatusFrame(TypedDict):
    filename: str
    status: str


class ServerTurnStartFrame(_PerChat):
    cause: str            # SERVER_TURN_CAUSES: what started the turn


class WarmupStartedFrame(TypedDict, total=False):
    chat_id: str
    agent: str
    execution_path: str
    execution_target: str
    new_chat: bool


class WarmupHeartbeatFrame(TypedDict):
    chat_id: str


class WarmupReadyFrame(TypedDict, total=False):
    session_id: str | None
    chat_id: str
    mode: str
    model: str
    needs_warmup: bool
    execution_path: str
    execution_target: str
    execution_mode: str
    interactive: bool
    turn_open: bool
    fallback_reason: str | None
    offline_machine_name: str
    pinned_target: str
    pinned_label: str
    resolved_target: str
    resolved_label: str


class WarmupFailedFrame(TypedDict, total=False):
    chat_id: str
    error: str
    reason: str           # WARMUP_FAILED_REASONS


class PreWarmupReadyFrame(TypedDict):
    session_id: str


class PreWarmupRefusedFrame(TypedDict, total=False):
    agent: str
    execution_path: str
    reason: str           # a WARMUP_FAILED_REASONS word
    error: str


class ChatHistoryFrame(TypedDict, total=False):
    chat_id: str
    agent: str
    messages: list
    has_more: bool
    restore: dict
    plans: list
    total_cost: float
    context_used: int
    context_max: int
    cache_read: int
    cache_write: int
    output_tokens: int
    execution_path: str
    execution_mode: str
    model: str
    mode: str
    process_alive: bool
    # Present only on a chat that runs as the agent which this person may
    # not drive: the drive gate's sentence; the dashboard locks the mode,
    # model and terminal pickers with it as their tooltip.
    drive_refusal: str
    # True when the live turn's attach follows (its ``live_state``): the
    # dashboard holds these rows and paints them with the live blocks once.
    live_pending: bool
    turn_for: dict        # a shared chat's running turn: whose (turn_holder.line)


class _ChatHistoryDeltaKeys(TypedDict):
    # The keys a delta always carries (``Required[...]`` is invisible at run
    # time under this module's postponed annotations; the later base's
    # requiredness wins in a TypedDict's MRO).
    chat_id: str
    messages: list
    since_id: int


class ChatHistoryDeltaFrame(ChatHistoryFrame, _ChatHistoryDeltaKeys, total=False):  # type: ignore[misc]  # mypy refuses bases that disagree on a key's requiredness; at run time the later base wins (the comment above)
    """A history re-send of the viewed chat for a client that declared
    ``history_deltas``: a ``resume_chat`` with ``delta`` or one of the
    server's re-sends (a task or meeting chat's turn end, a task chat's next
    run, the idle poll's attach, a promised pump gone before its attach).
    ``ChatHistoryFrame``'s fields with ``messages`` holding the rows above
    the floors of the last history this connection got for the chat (the
    viewed chat and its sibling runs, ascending by id; a user row above a
    live pump's cutoff can come again, so the client dedupes by id and
    re-derives its view from every row it holds). Never the first frame of
    a view: a connection with no floor for the chat is sent the full
    history instead. The sender always sets
    ``chat_id``, ``messages`` and ``since_id`` (``_ChatHistoryDeltaKeys``);
    the rest stay optional."""


class ChatStatusFrame(TypedDict):
    chat_id: str
    status: str           # a ws/chat_phase.py WIRE_PHASES word: streaming | ready
    turn_for: NotRequired[dict]  # a shared chat's streaming: whose turn (turn_holder.line)


class ChatStatusSnapshotFrame(TypedDict):
    chat_ids: list


class ChatReadFrame(TypedDict):
    chat_id: str


class ChatRowsFrame(TypedDict, total=False):
    chat_id: str
    agent: str


class ChatMetaFrame(TypedDict, total=False):
    chat_id: str
    delegate_role: str
    project_id: str


class ChatMovedFrame(TypedDict, total=False):
    """A chat moved to another place, or its move did not finish (``ok``):
    the move's id, what travelled (``memory``: ``files`` or ``summary``),
    where it runs now, both places' names and the sentence to show."""
    chat_id: str
    move_id: str
    ok: bool
    memory: str
    new_target: str
    label: str
    from_label: str
    message: str


class EngineSwitchedFrame(TypedDict):
    chat_id: str
    execution_path: str
    model: str


class SwitchEngineDeniedFrame(TypedDict, total=False):
    chat_id: str
    message: str
    process_alive: bool


class LivenessFrame(TypedDict):
    chat_id: str
    process_alive: bool


class TargetMismatchFrame(TypedDict, total=False):
    chat_id: str
    pinned_target: str
    pinned_label: str
    resolved_target: str
    resolved_label: str


class TitleUpdatedFrame(TypedDict):
    chat_id: str
    title: str


class TurnCompleteFrame(TypedDict, total=False):
    chat_id: str
    title: str
    body: str


class PtyOutputFrame(_PerChat, total=False):
    session_id: str
    data: str             # base64
    replay: bool
    reset: bool


class PtyExitFrame(_PerChat, total=False):
    session_id: str
    reason: str
    code: int


class PtyPermissionFrame(_PerChat, total=False):
    kind: str             # permission | plan_review | question
    session_id: str
    request_id: str
    tool_name: str
    tool_input: Any
    plan: str
    filename: str
    meeting_agent: str


class PtyArtifactFrame(_PerChat, total=False):
    session_id: str
    event: dict           # an artifact frame (IMAGES … UI), db_message_id when persisted


class PtyStatusFrame(_PerChat, total=False):
    session_id: str
    state: str            # attached | read_only | reconnecting | reconnected
    controller: str
    tui_theme: str


class NotificationFrame(TypedDict):
    """``notification`` / ``notification_silent``."""
    delivery: dict


class NotificationCountFrame(TypedDict):
    count: int


class ShareInboxFrame(TypedDict, total=False):
    """The recipient's "Shared with you" section changed:
    ``pending`` is their count of decisions waiting, ``agents`` the agents
    whose Apps panel gained or lost a placed app for them."""
    pending: int
    agents: list


class FileUpdatedFrame(TypedDict, total=False):
    agent_slug: str
    rel_path: str
    file_id: str
    source: str           # collabora | disk
    pin: dict


class AppPushFrame(TypedDict):
    app_id: str
    payload: Any
    ts: int


class AppStateFrame(TypedDict):
    app_id: str
    doc: Any
    rev: int


class OpenAppFrame(TypedDict, total=False):
    app_id: str
    title: str
    agent: str
    opened_by: str
    scope_chat_id: str
    scope_project_id: str


class AppDeployedFrame(TypedDict):
    app_id: str
    release: Any
    actions_sig: str


class CatalogFrame(TypedDict, total=False):
    agent: str
    feed: str
    seq: int
    delta: Any
    snapshot: Any


class InstallFrame(TypedDict, total=False):
    """The ``install_*`` family and ``mcp_install_failed``, keyed by
    ``machine_id`` + ``agent``."""
    machine_id: str
    agent: str
    mcp: str
    phase: str
    pct: int
    message: str
    error: str
    mcps_to_install: list
    mcps_to_update: list
    warmup_failures: list


class TransferFrame(TypedDict, total=False):
    """The ``transfer_*`` family, keyed by ``transfer_id``."""
    transfer_id: str
    agent_slug: str
    rel_path: str
    filename: str
    kind: str
    bytes_total: int
    bytes_sent: int
    started_at: str
    machines: list
    done: bool
    machine_id: str
    state: str
    error: str
    ok: bool


class SatelliteUpdateFrame(TypedDict, total=False):
    """``satellite_updating`` / ``satellite_updated`` / ``satellite_update_failed``."""
    machine_id: str
    machine_name: str
    from_version: str
    to_version: str
    version: str
    started_at: str
    error: str
    rolled_back_to: str
    attempts: int
    auto_update_paused: bool
    personal: bool


class SatelliteUpdateSyncFrame(TypedDict):
    inflight: list


class MachineLinkFrame(TypedDict):
    machine_id: str


class ServerInfoFrame(TypedDict):
    build_id: str
    version: str
    updating: NotRequired[bool]  # new work is held for an update (core.drain): absent at connect when not


class PongFrame(TypedDict):
    build_id: str


# The other two shapes of ``error``.

class PhoneErrorFrame(TypedDict, total=False):
    """The phone and duplex daemon sockets: ``turn`` when turn-scoped."""
    turn: int
    data: dict            # {"message": str}


class DuplexErrorFrame(TypedDict):
    """The duplex browser socket (``ws/duplex.py``)."""
    reason: str           # bad_token | engine_offline | access_denied

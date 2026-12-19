/**
 * The wire catalogue — the TypeScript mirror of the proxy's
 * `ws/wire_events.py`: every frame the dashboard socket carries, named
 * once. The proxy-side test `tests/session/test_wire_events.py` reads this
 * file and keeps `WIRE`, `FRAMES`, `PERSISTED`, `LIVE_BLOCK` and `OUT`
 * equal to the Python; the acceptance test refuses a frame name spelled as
 * a literal anywhere else in the dashboard. The payload interfaces are
 * hand-kept on both sides. The artifact kinds' behaviour (what a frame
 * evicts, replaces, persists, replays) lives in `lib/kinds/artifact.ts`.
 *
 * Every string here is FROZEN — a frame name, a payload key and a
 * persisted `event_type` are read by every bundle ever served, by the phone
 * daemon, by the share host and by every `chat_messages` row. A new frame
 * is one `WIRE` entry, one `FRAMES` row, one payload interface, one union
 * member and one receiver case; a renamed one is a wire change.
 */

import type { LimitPayload } from './usage'
import type { NotificationDelivery } from './notifications'
import type { ToolInput } from '../lib/tools/input'
import type { DelegateBlockStatus } from '../lib/status/run'
import type { MoveMemory } from './remoteMachines'
import type {
  QueueClearedFrame, QueueRemovedFrame, QueueSentFrame, QueueSnapshotFrame, QueuedFrame, SteeredFrame,
} from './wire/queueFrames'

/** The outbound frames (proxy → dashboard). */
export const WIRE = {
  // The turn stream.
  TEXT: 'text',
  THINKING: 'thinking',
  TOOL_START: 'tool_start',
  TOOL_INFO: 'tool_info',
  TOOL_END: 'tool_end',
  TOOL_RESULT: 'tool_result',
  TASK_SPAWN: 'task_spawn',
  BG_AGENT_DONE: 'bg_agent_done',
  BG_COMMAND_SPAWN: 'bg_command_spawn',
  BG_COMMAND_DONE: 'bg_command_done',
  BG_AGENTS_COMPLETE: 'bg_agents_complete',
  BG_COMMANDS_COMPLETE: 'bg_commands_complete',
  FG_AGENTS_COMPLETE: 'fg_agents_complete',
  WORKFLOW_START: 'workflow_start',
  WORKFLOW_PROGRESS: 'workflow_progress',
  WORKFLOW_END: 'workflow_end',
  DELEGATE_SPAWN: 'delegate_spawn',
  DELEGATE_RESULT: 'delegate_result',
  SCHEDULE_WAKE: 'schedule_wake',
  CHECK_VERDICT: 'check_verdict',
  PERMISSION_PROMPT: 'permission_prompt',
  PLAN_REVIEW: 'plan_review',
  QUESTION: 'question',
  SETTINGS_CARD: 'settings_card',
  ACTION_CARD: 'action_card',
  LIST_CARD: 'list_card',
  PROMPT_RETIRED: 'prompt_retired',
  PERMISSION_RESOLVED: 'permission_resolved',
  LOCATION_REQUEST: 'location_request',
  PLAN_MODE: 'plan_mode',
  SYSTEM: 'system',
  METADATA: 'metadata',
  MCP_COST: 'mcp_cost',
  TODO_UPDATE: 'todo_update',
  GOAL_UPDATE: 'goal_update',
  CONTEXT_COMPACT: 'context_compact',
  DONE: 'done',
  ERROR: 'error',
  ABORTED: 'aborted',
  LIVE_STATE: 'live_state',
  LIMIT_WARNING: 'limit_warning',
  LIMIT_REACHED: 'limit_reached',
  TOOL_JOB: 'tool_job',   // a tool's job: its progress live, its end a row the job writes
  // The artifacts.
  IMAGES: 'images',
  IMAGE_GENERATING: 'image_generating',
  IMAGE_GEN_FAILED: 'image_gen_failed',
  URL: 'url',
  FILE: 'file',
  VIDEO: 'video',
  AUDIO: 'audio',
  MEDIA_PROCESSING: 'media_processing',
  MEDIA_FAILED: 'media_failed',
  DOCUMENT_PREVIEW: 'document_preview',
  UI: 'ui',
  ARTIFACT_INTERACTION: 'artifact_interaction',
  ARTIFACT_ACK: 'artifact_ack',
  APP_ACTION: 'app_action',
  APP_ACTION_ACK: 'app_action_ack',
  // The queue and the turn's control frames.
  QUEUED: 'queued',
  QUEUE_REMOVED: 'queue_removed',
  QUEUE_SENT: 'queue_sent',
  QUEUE_CLEARED: 'queue_cleared',
  QUEUE_SNAPSHOT: 'queue_snapshot',
  STEERED: 'steered',
  MODE_CHANGED: 'mode_changed',
  MODEL_CHANGED: 'model_changed',
  EXECUTION_MODE_CHANGED: 'execution_mode_changed',
  PLAN_STATUS: 'plan_status',
  SERVER_TURN_START: 'server_turn_start',
  CARD_REFUSED: 'card_refused',
  TURN_REFUSED: 'turn_refused',
  // The chat and session lifecycle.
  WARMUP_STARTED: 'warmup_started',
  WARMUP_HEARTBEAT: 'warmup_heartbeat',
  WARMUP_READY: 'warmup_ready',
  WARMUP_FAILED: 'warmup_failed',
  PRE_WARMUP_READY: 'pre_warmup_ready',
  PRE_WARMUP_REFUSED: 'pre_warmup_refused',
  CHAT_HISTORY: 'chat_history',
  CHAT_HISTORY_DELTA: 'chat_history_delta',
  CHAT_STATUS: 'chat_status',
  CHAT_STATUS_SNAPSHOT: 'chat_status_snapshot',
  CHAT_READ: 'chat_read',
  CHAT_ROWS: 'chat_rows',
  CHAT_META: 'chat_meta',
  CHAT_MOVED: 'chat_moved',
  CHAT_MOVE_PROGRESS: 'chat_move_progress',
  CHAT_VIEW_ONLY: 'chat_view_only',
  ENGINE_SWITCHED: 'engine_switched',
  SWITCH_ENGINE_DENIED: 'switch_engine_denied',
  LIVENESS: 'liveness',
  TARGET_MISMATCH: 'target_mismatch',
  TITLE_UPDATED: 'title_updated',
  TURN_COMPLETE: 'turn_complete',
  // The interactive terminal.
  PTY_OUTPUT: 'pty_output',
  PTY_EXIT: 'pty_exit',
  PTY_PERMISSION: 'pty_permission',
  PTY_ARTIFACT: 'pty_artifact',
  PTY_STATUS: 'pty_status',
  // The user's other screens.
  NOTIFICATION: 'notification',
  NOTIFICATION_SILENT: 'notification_silent',
  NOTIFICATION_COUNT: 'notification_count',
  FILE_UPDATED: 'file_updated',
  DOCUMENT_REFUSED: 'document_refused',
  APP_PUSH: 'app_push',
  APP_STATE: 'app_state',
  OPEN_APP: 'open_app',
  APP_DEPLOYED: 'app_deployed',
  CATALOG: 'catalog',
  SHARE_INBOX: 'share_inbox',
  INSTALL_STARTED: 'install_started',
  INSTALL_MCP_PLAN: 'install_mcp_plan',
  INSTALL_PROGRESS: 'install_progress',
  INSTALL_HEARTBEAT: 'install_heartbeat',
  INSTALL_VERIFYING: 'install_verifying',
  INSTALL_DONE: 'install_done',
  INSTALL_FAILED: 'install_failed',
  MCP_INSTALL_FAILED: 'mcp_install_failed',
  TRANSFER_STARTED: 'transfer_started',
  TRANSFER_MACHINE_STATE: 'transfer_machine_state',
  TRANSFER_PROGRESS: 'transfer_progress',
  TRANSFER_DONE: 'transfer_done',
  TRANSFER_STATE: 'transfer_state',
  SATELLITE_UPDATING: 'satellite_updating',
  SATELLITE_UPDATED: 'satellite_updated',
  SATELLITE_UPDATE_FAILED: 'satellite_update_failed',
  SATELLITE_UPDATE_SYNC: 'satellite_update_sync',
  MACHINE_LINK: 'machine_link',
  // The connection itself.
  SERVER_INFO: 'server_info',
  PONG: 'pong',
} as const

export type WireType = (typeof WIRE)[keyof typeof WIRE]

/** The persisted row kinds (`chat_messages.event_type`) that differ from a
 *  frame name, the rows the server writes without a frame, and the wake's
 *  row under its frame's name. */
export const PERSISTED = {
  TOOL: 'tool',
  BG_NUDGE: 'bg_nudge',
  BG_COMMAND_NUDGE: 'bg_command_nudge',
  SCHEDULE_WAKE: 'schedule_wake',
} as const

/** The event rows a feature writes under a chat with no frame of their own
 *  and no place in the frame table. The proxy names each beside the frames
 *  (`ws/wire_events.py`: `WRAPUP` sits after `CHECK_VERDICT`), so it stays
 *  out of `WIRE`, `FRAMES` and `PERSISTED`, which the mirror test holds
 *  equal to the frame table. `WRAPUP`: the wrap-up after a call, one row at
 *  the end of a phone conversation (`services/phone/wrapup.py`). */
export const EVENT_ROW = {
  WRAPUP: 'wrapup',
} as const

/** The live-block kinds (`live_state.live_blocks[].type`). */
export const LIVE_BLOCK = {
  TEXT: WIRE.TEXT,
  THINKING: WIRE.THINKING,
  TOOL: PERSISTED.TOOL,
  AGENT: 'agent',
  COMMAND: 'command',
  DELEGATE: 'delegate',
} as const

export interface FrameMeta {
  /** The frame belongs to ONE chat's stream: a `chat_id` naming another
   *  chat drops it before dispatch (an untagged frame passes). */
  perChat: boolean
  /** The `event_type` the frame's block is stored under, or null when the
   *  frame is live-only (`text` is stored as an assistant row). */
  persisted: string | null
}

export const FRAMES: Record<WireType, FrameMeta> = {
  text: { perChat: true, persisted: null },
  thinking: { perChat: true, persisted: 'thinking' },
  tool_start: { perChat: true, persisted: 'tool' },
  tool_info: { perChat: true, persisted: 'tool' },
  tool_end: { perChat: true, persisted: 'tool' },
  tool_result: { perChat: true, persisted: 'tool' },
  task_spawn: { perChat: true, persisted: 'task_spawn' },
  bg_agent_done: { perChat: true, persisted: null },
  bg_command_spawn: { perChat: true, persisted: 'bg_command_spawn' },
  bg_command_done: { perChat: true, persisted: null },
  bg_agents_complete: { perChat: true, persisted: null },
  bg_commands_complete: { perChat: true, persisted: null },
  fg_agents_complete: { perChat: true, persisted: null },   // minted by the liveness clear alone
  workflow_start: { perChat: true, persisted: null },
  workflow_progress: { perChat: true, persisted: null },
  workflow_end: { perChat: true, persisted: null },
  delegate_spawn: { perChat: true, persisted: 'delegate_spawn' },
  delegate_result: { perChat: true, persisted: 'delegate_result' },
  schedule_wake: { perChat: true, persisted: 'schedule_wake' },
  check_verdict: { perChat: false, persisted: 'check_verdict' },
  permission_prompt: { perChat: true, persisted: 'permission_prompt' },
  plan_review: { perChat: true, persisted: 'plan_review' },
  question: { perChat: true, persisted: 'question' },
  settings_card: { perChat: true, persisted: 'settings_card' },
  action_card: { perChat: true, persisted: 'action_card' },
  list_card: { perChat: true, persisted: 'list_card' },
  prompt_retired: { perChat: true, persisted: null },
  permission_resolved: { perChat: true, persisted: null },
  location_request: { perChat: true, persisted: null },
  plan_mode: { perChat: true, persisted: 'plan_mode' },
  system: { perChat: true, persisted: 'system' },
  metadata: { perChat: true, persisted: 'metadata' },
  mcp_cost: { perChat: true, persisted: 'mcp_cost' },
  todo_update: { perChat: true, persisted: null },
  goal_update: { perChat: true, persisted: null },
  context_compact: { perChat: true, persisted: 'context_compact' },
  done: { perChat: true, persisted: null },
  error: { perChat: true, persisted: null },
  aborted: { perChat: true, persisted: null },
  live_state: { perChat: true, persisted: null },
  limit_warning: { perChat: true, persisted: null },
  limit_reached: { perChat: true, persisted: null },
  tool_job: { perChat: true, persisted: 'tool_job' },
  images: { perChat: true, persisted: 'images' },
  image_generating: { perChat: true, persisted: 'image_generating' },   // a turn ending mid-generation freezes the placeholder
  image_gen_failed: { perChat: true, persisted: null },
  url: { perChat: true, persisted: 'url' },
  file: { perChat: true, persisted: 'file' },
  video: { perChat: true, persisted: 'video' },
  audio: { perChat: true, persisted: 'audio' },
  media_processing: { perChat: true, persisted: null },
  media_failed: { perChat: true, persisted: null },
  document_preview: { perChat: true, persisted: 'document_preview' },
  ui: { perChat: false, persisted: 'ui' },
  artifact_interaction: { perChat: false, persisted: 'artifact_interaction' },
  artifact_ack: { perChat: false, persisted: null },
  app_action: { perChat: false, persisted: 'app_action' },
  app_action_ack: { perChat: false, persisted: null },
  // The chat's queue frames are chat-routed: they reach every socket of the
  // chat's audience and name the chat whose queue they describe. A steer
  // stays in its stream.
  queued: { perChat: false, persisted: null },
  queue_removed: { perChat: false, persisted: null },
  queue_sent: { perChat: false, persisted: null },
  queue_cleared: { perChat: false, persisted: null },
  queue_snapshot: { perChat: false, persisted: null },
  steered: { perChat: true, persisted: null },
  mode_changed: { perChat: true, persisted: null },
  model_changed: { perChat: true, persisted: null },
  execution_mode_changed: { perChat: false, persisted: null },
  plan_status: { perChat: false, persisted: null },
  server_turn_start: { perChat: false, persisted: null },
  card_refused: { perChat: true, persisted: null },
  turn_refused: { perChat: true, persisted: null },
  warmup_started: { perChat: false, persisted: null },
  warmup_heartbeat: { perChat: false, persisted: null },
  warmup_ready: { perChat: false, persisted: null },
  warmup_failed: { perChat: false, persisted: null },
  pre_warmup_ready: { perChat: false, persisted: null },
  pre_warmup_refused: { perChat: false, persisted: null },
  chat_history: { perChat: false, persisted: null },
  chat_history_delta: { perChat: true, persisted: null },
  chat_status: { perChat: false, persisted: null },
  chat_status_snapshot: { perChat: false, persisted: null },
  chat_read: { perChat: false, persisted: null },
  chat_rows: { perChat: true, persisted: null },
  chat_meta: { perChat: true, persisted: null },
  chat_moved: { perChat: false, persisted: null },
  chat_move_progress: { perChat: false, persisted: null },
  chat_view_only: { perChat: true, persisted: null },
  engine_switched: { perChat: false, persisted: null },
  switch_engine_denied: { perChat: false, persisted: null },
  liveness: { perChat: false, persisted: null },
  target_mismatch: { perChat: false, persisted: null },
  title_updated: { perChat: false, persisted: null },
  turn_complete: { perChat: false, persisted: null },
  pty_output: { perChat: true, persisted: null },
  pty_exit: { perChat: true, persisted: null },
  pty_permission: { perChat: true, persisted: null },
  pty_artifact: { perChat: true, persisted: null },
  pty_status: { perChat: true, persisted: null },
  notification: { perChat: false, persisted: null },
  notification_silent: { perChat: false, persisted: null },
  notification_count: { perChat: false, persisted: null },
  file_updated: { perChat: false, persisted: null },
  document_refused: { perChat: false, persisted: null },
  app_push: { perChat: false, persisted: null },
  app_state: { perChat: false, persisted: null },
  open_app: { perChat: false, persisted: null },
  app_deployed: { perChat: false, persisted: null },
  catalog: { perChat: false, persisted: null },
  share_inbox: { perChat: false, persisted: null },
  install_started: { perChat: false, persisted: null },
  install_mcp_plan: { perChat: false, persisted: null },
  install_progress: { perChat: false, persisted: null },
  install_heartbeat: { perChat: false, persisted: null },
  install_verifying: { perChat: false, persisted: null },
  install_done: { perChat: false, persisted: null },
  install_failed: { perChat: false, persisted: null },
  mcp_install_failed: { perChat: false, persisted: null },
  transfer_started: { perChat: false, persisted: null },
  transfer_machine_state: { perChat: false, persisted: null },
  transfer_progress: { perChat: false, persisted: null },
  transfer_done: { perChat: false, persisted: null },
  transfer_state: { perChat: false, persisted: null },
  satellite_updating: { perChat: false, persisted: null },
  satellite_updated: { perChat: false, persisted: null },
  satellite_update_failed: { perChat: false, persisted: null },
  satellite_update_sync: { perChat: false, persisted: null },
  machine_link: { perChat: false, persisted: null },
  server_info: { perChat: false, persisted: null },
  pong: { perChat: false, persisted: null },
}

/** Frames that belong to a single chat's stream — derived, never listed. A
 *  frame carrying a `chat_id` different from the viewed chat is dropped
 *  before dispatch; untagged frames pass. `turn_complete` is per-chat by
 *  origin but its receiver decides by chat id itself. */
export const PER_CHAT_FRAMES: ReadonlySet<string> = new Set(
  (Object.keys(FRAMES) as WireType[]).filter((k) => FRAMES[k].perChat),
)

export function isWireType(t: unknown): t is WireType {
  return typeof t === 'string' && Object.prototype.hasOwnProperty.call(FRAMES, t)
}

/** `system.subtype`: the ones the proxy mints or persists (the meeting
 *  orchestrator's seven, the reseed card, the undelivered-input card, the
 *  self-wake marker, the install progress, the tailers' compaction
 *  separator, the not-sent line of a turn whose machine is reconnecting,
 *  the session reload's note)
 *  and, marked, the ones the DASHBOARD synthesises from other
 *  frames (`warmup_failed.reason`, the two nudge rows, the live compaction).
 *  The CLI passes raw subtypes through as well; the renderer ignores what
 *  it does not know. */
export const SYSTEM_SUBTYPE = {
  SESSION_RESEEDED: 'session_reseeded',
  UNDELIVERED_INPUT: 'undelivered_input',
  TURN_ENDED: 'turn_ended',
  BG_WAKE: 'bg_wake',
  CONTEXT_COMPRESSED: 'context_compressed',
  MEETING_STARTED: 'meeting_started',
  MEETING_TURN_START: 'meeting_turn_start',
  MEETING_TURN_END: 'meeting_turn_end',
  MEETING_CONCLUDED: 'meeting_concluded',
  MEETING_AGENT_FAILED: 'meeting_agent_failed',
  MEETING_AGENT_STOPPED: 'meeting_agent_stopped',
  MEETING_AGENT_LEFT: 'meeting_agent_left',
  MEETING_FAILED: 'meeting_failed',
  MACHINE_RECONNECTING: 'machine_reconnecting',
  MACHINE_NOT_ANSWERING: 'machine_not_answering',
  // A task run whose task asks for Auto on an engine with no reviewer: it
  // used Don't Ask, and the server's sentence says why.
  RUN_MODE: 'run_mode',
  // A boot that did not catch up (a restore, a downtime past a day): the
  // results and messages that waited in the chat were not sent.
  SET_ASIDE: 'set_aside',
  // A turn cut by a restart whose machine has not reported yet: told once.
  TURN_WAITING: 'turn_waiting',
  TURN_DROPPED: 'turn_dropped',
  // A terminal the platform closed (its idle ceiling, or room for another)
  // while the agent's background work was reported there.
  TERMINAL_CLOSED_OVER_WORK: 'terminal_closed_over_work',
  ENGINE_PROMPT_REFUSED: 'engine_prompt_refused',
  // A person's move of the chat: where it went, or why it did not finish
  // (`reason` CHAT_MOVED_REASON).
  CHAT_MOVED: 'chat_moved',
  // The agent asked the platform to rebuild the chat's session (a reload):
  // the server's note (a row and the same block live, `reason` the words of
  // CHAT_MOVED_REASON, none when it went through). A terminal chat's new
  // terminal is announced live alone by `terminal: true` with no message:
  // no card, the page attaches to it.
  SESSION_RELOADED: 'session_reloaded',
  // The chat's machine still installs some of its tools, or they ended: the
  // server's sentence names them.
  TOOLS_INSTALLING: 'tools_installing',
  // Photos of the person's message that did not reach the agent (the
  // server's sentence, and `count`).
  PHOTOS_NOT_ATTACHED: 'photos_not_attached',
  FILES_LATE: 'files_late',
  // A recording the agent got as a file, not as sound (its length, size or
  // format): the server's sentence.
  SOUND_AS_FILE: 'sound_as_file',
  // A tool's server refused the key or the account the platform added: the
  // server's sentence names the tool and who can fix it, once per session.
  TOOL_REFUSED: 'tool_refused',
  // Dashboard-synthesised (never sent by the proxy).
  NO_SUBSCRIPTION: 'no_subscription',
  POOL_CAP: 'pool_cap',
  TARGET_UNAVAILABLE: 'target_unavailable',
  SESSION_ERROR: 'session_error',
  BELOW_EDITOR: 'below_editor',
  BG_AGENTS_COMPLETED: 'bg_agents_completed',
  BG_COMMANDS_COMPLETED: 'bg_commands_completed',
  // A queued or busy send the proxy refused (the error names its queue id).
  QUEUE_REFUSED: 'queue_refused',
} as const

/** The platform's one sentence while it updates, and the short reason a
 *  refused click carries for it (the proxy's `PLATFORM_UPDATING`,
 *  `REASON_UPDATING`). */
export const PLATFORM_UPDATING = 'OtoDock is updating. Send it again in a few minutes.'
export const REASON_UPDATING = 'updating'

/** `undelivered_input.reason` (the proxy's `UNDELIVERED_*`): why a message
 *  from the chat's queue was not sent (a refused delivery, a failed turn, a
 *  Stop), or why one steered into a turn may not have been read (its engine
 *  went away with nothing after it). The terminal's abandoned cold flush
 *  carries none. */
export const UNDELIVERED_REASON = {
  QUEUED: 'queued',
  TURN_FAILED: 'turn_failed',
  STOPPED: 'stopped',
  NOT_READ: 'not_read',
} as const

/** `chat_moved.reason` (the proxy's `MOVED_*`): none for a move that
 *  finished, `failed` for one that did not (the chat stayed), and the two
 *  ends of the agent's own move that did not resume the chat by itself.
 *  A `session_reloaded` note's `reason` takes the same words,
 *  `account_changed` for a line about an account a chat uses, and
 *  `account_change_waits` for a change of AI account that waits on the text
 *  typed in the chat's terminal, and `place_changed` for a chat stopped on a
 *  machine that no longer runs its agent for the person's role. */
/** A `session_reseeded` row's `reason` (`wire_events.RESEEDED_QUESTION_CLOSED`):
 * the engine switch closed the question a turn waited on. */
export const SESSION_RESEEDED_REASON = {
  QUESTION_CLOSED: 'question_closed',
} as const

export const CHAT_MOVED_REASON = {
  FAILED: 'failed',
  RESUME_STOPPED: 'resume_stopped',
  RESUME_SKIPPED: 'resume_skipped',
  ACCOUNT_CHANGED: 'account_changed',
  ACCOUNT_CHANGE_WAITS: 'account_change_waits',
  PLACE_CHANGED: 'place_changed',
} as const

/** `chat_move_progress.phase` (the proxy's `MOVE_PHASES`): the platform's
 *  own staging copy, the bytes on the wire, the commit on the target. */
export const MOVE_PHASE = {
  STAGE: 'stage',
  COPY: 'copy',
  COMMIT: 'commit',
} as const
export type MovePhase = (typeof MOVE_PHASE)[keyof typeof MOVE_PHASE]

/** A `schedule_wake` row's `source` (the proxy's `WAKE_SOURCE_*`): the
 *  platform resumed the chat after the agent moved it, after the agent
 *  reloaded its session, or after its own restart in the middle of a turn. */
export const WAKE_SOURCE = { MOVE: 'move', RELOAD: 'reload', CONTINUE: 'continue' } as const

/** `server_turn_start.cause` (the proxy's `SERVER_TURN_CAUSES`): what started
 *  the turn. Only a review's own turn draws the nudge line the
 *  `bg_*_complete` frame before it noted. */
export const SERVER_TURN_CAUSE = {
  BG_REVIEW: 'bg_review',
  DELEGATE_RESULT: 'delegate_result',
  WAKE: 'wake',
  KICK: 'kick',
} as const
export type ServerTurnCause = (typeof SERVER_TURN_CAUSE)[keyof typeof SERVER_TURN_CAUSE]

/** The kind of a held prompt (`live_state.pending_permission.event_type`,
 *  the proxy's hook-queue `ITEM_*`): what a reconnect re-renders. */
export const HOOK_ITEM = {
  PERMISSION_PROMPT: 'permission_prompt',
  PLAN_REVIEW: 'plan_review',
  QUESTION_PROMPT: 'question_prompt',
} as const

/** `warmup_failed.reason` (the proxy's `WARMUP_FAILED_REASONS`). */
export const WARMUP_FAILED_REASON = {
  AUTH_OFF: 'auth_off',
  ADMIN_OAUTH_ONLY: 'admin_oauth_only',
  NO_POOL: 'no_pool',
  NONE: 'none',
  THROTTLED: 'throttled',
  OWN_SUB_EXPIRED: 'own_sub_expired',
  POOL_CAP: 'pool_cap',
  LOCAL_ONLY: 'local_only',
  TARGET_UNAVAILABLE: 'target_unavailable',
  SESSION_ERROR: 'session_error',
  BELOW_EDITOR: 'below_editor',
} as const

/** The inbound messages (dashboard → proxy); the proxy's `INBOUND` table
 *  names the same words. */
export const OUT = {
  PRE_WARMUP: 'pre_warmup',
  WARMUP: 'warmup',
  CHAT: 'chat',
  ARTIFACT_INTERACTION: 'artifact_interaction',
  APP_ACTION: 'app_action',
  RESUME_CHAT: 'resume_chat',
  LEAVE_CHAT: 'leave_chat',
  CHAT_READ: 'chat_read',
  PERMISSION_RESPONSE: 'permission_response',
  QUESTION_RESPONSE: 'question_response',
  LOCATION_RESPONSE: 'location_response',
  PLAN_REVIEW_RESPONSE: 'plan_review_response',
  PTY_ATTACH: 'pty_attach',
  PTY_TAKEOVER: 'pty_takeover',
  PTY_INPUT: 'pty_input',
  PTY_RESIZE: 'pty_resize',
  PTY_ATTACHMENTS: 'pty_attachments',
  MODE_CHANGE: 'mode_change',
  MODEL_CHANGE: 'model_change',
  EXECUTION_MODE_CHANGE: 'execution_mode_change',
  EXECUTION_MODE_SWITCH: 'execution_mode_switch',
  COMPACT_CONTEXT: 'compact_context',
  MOVE_CHAT: 'move_chat',
  SWITCH_ENGINE: 'switch_engine',
  PROBE_LIVENESS: 'probe_liveness',
  TARGET_CHECK: 'target_check',
  IMPLEMENT_PLAN: 'implement_plan',
  ABORT: 'abort',
  CANCEL_QUEUED: 'cancel_queued',
  CANCEL_ALL_QUEUED: 'cancel_all_queued',
  CLIENT_INFO: 'client_info',
  USER_ACTIVE: 'user_active',
  USER_IDLE: 'user_idle',
  FOCUS: 'focus',
  CATALOG_SUBSCRIBE: 'catalog_subscribe',
  CATALOG_UNSUBSCRIBE: 'catalog_unsubscribe',
  PING: 'ping',
  CLOSE: 'close',
} as const

// ---------------------------------------------------------------------------
// The payloads — one interface per frame, the keys frozen. `chat_id` is the
// stream loop's tag on per-chat frames.
// ---------------------------------------------------------------------------

export interface PerChat { chat_id?: string }

export interface TextFrame extends PerChat { type: typeof WIRE.TEXT; content: string; note?: boolean }
export interface ThinkingFrame extends PerChat { type: typeof WIRE.THINKING; phase?: string; text?: string; estimated_tokens?: number; note?: boolean }
export interface ToolStartFrame extends PerChat { type: typeof WIRE.TOOL_START; name: string; tool_id?: string }
export interface ToolInfoFrame extends PerChat { type: typeof WIRE.TOOL_INFO; name: string; summary?: string; tool_input?: ToolInput | null; file_path?: string }
export interface ToolEndFrame extends PerChat { type: typeof WIRE.TOOL_END; name: string; tool_id?: string }
export interface ToolResultFrame extends PerChat { type: typeof WIRE.TOOL_RESULT; tool_name: string; tool_use_id?: string; summary: string; result_content?: string; is_error?: boolean }
export interface TaskSpawnFrame extends PerChat { type: typeof WIRE.TASK_SPAWN; description: string; subagent_type?: string; run_in_background?: boolean; tool_use_id?: string; tool_input?: ToolInput | null }
export interface BgAgentDoneFrame extends PerChat { type: typeof WIRE.BG_AGENT_DONE; tool_use_id?: string }
export interface BgCommandSpawnFrame extends PerChat { type: typeof WIRE.BG_COMMAND_SPAWN; tool_use_id?: string; command?: string; description?: string }
export interface BgCommandDoneFrame extends PerChat { type: typeof WIRE.BG_COMMAND_DONE; tool_use_id?: string; status?: string }
/** `review`: a run's own review starts here, inside the run's turn (the
 *  task producer's), its nudge row stored in turn order. */
export interface BgAgentsCompleteFrame extends PerChat { type: typeof WIRE.BG_AGENTS_COMPLETE; count: number; review?: boolean }
/** `still_running`: the commands that run on beside the ones a review names; their badges stay. */
export interface BgCommandsCompleteFrame extends PerChat { type: typeof WIRE.BG_COMMANDS_COMPLETE; count: number; review?: boolean; still_running?: number }
export interface FgAgentsCompleteFrame extends PerChat { type: typeof WIRE.FG_AGENTS_COMPLETE }
export interface WorkflowStartFrame extends PerChat { type: typeof WIRE.WORKFLOW_START; tool_use_id: string; workflow_name?: string }
export interface WorkflowProgressFrame extends PerChat { type: typeof WIRE.WORKFLOW_PROGRESS; tool_use_id: string; workflow_progress: unknown[] }
export interface WorkflowEndFrame extends PerChat { type: typeof WIRE.WORKFLOW_END; tool_use_id: string }
/** `chat_id` on the persisted row is the WORKER chat; on the live frame the
 *  stream loop's tag overwrites it (a payload collision, deferred). */
export interface DelegateSpawnFrame extends PerChat { type: typeof WIRE.DELEGATE_SPAWN; task_id?: string; task_name: string; agent: string; surface?: string; prompt_preview: string; prompt?: string }
/** A deliverable the worker attached, as it landed in this chat's agent tree. */
export interface DelegateResultFile { path: string; bytes: number }
/** A deliverable that did not land, with the proxy's reason. */
export interface DelegateResultSkipped { path: string; reason: string }
// reason / resets_at: a worker turn's typed ending, any reason; the
// block keeps its status icon and reads neither. verdict: a failed run's
// newest failing check verdict, when one landed since the run started.
export interface DelegateResultFrame extends PerChat {
  type: typeof WIRE.DELEGATE_RESULT
  task_id?: string
  task_name: string
  agent?: string
  output_text?: string
  status?: string
  reason?: TurnEndingReason
  resets_at?: string
  verdict?: Record<string, unknown>
  // Background work still running when the worker's turn ended.
  background_pending?: number
  // The worker's turn was cut short and left no report (no file, no
  // "Blocked on:" line); absent otherwise.
  report_missing?: boolean
  files?: DelegateResultFile[]
  files_skipped?: DelegateResultSkipped[]
  // The worker's own chat, for the card's link to the lane (`chat_id` is the
  // delegating chat this frame belongs to).
  worker_chat_id?: string
  // The run whose report this is; its row and its wake record carry it too.
  run_id?: string
}
/** The platform's own prompt into the chat, sent where a scheduled wake's
 *  row is written (`task_id` names the continuation). The move's resume
 *  writes the same row with `source` and sends no frame. The dashboard draws
 *  the card and opens the answer's bubble under it. */
export interface ScheduleWakeFrame extends PerChat { type: typeof WIRE.SCHEDULE_WAKE; prompt: string; task_id?: string; source?: string }
export interface CheckVerdictFrame extends PerChat { type: typeof WIRE.CHECK_VERDICT; check?: string; status?: string; pass?: boolean; score?: number | null; summary?: string; findings?: CheckFindingWire[]; findings_total?: number; round?: number; rounds?: number; ran_on?: string; cost_usd?: number; verdict_id?: string; [k: string]: unknown }
export interface PermissionPromptFrame extends PerChat { type: typeof WIRE.PERMISSION_PROMPT; request_id: string; tool_name: string; tool_input: ToolInput | null; description?: string; meeting_agent?: string }
export interface PlanReviewFrame extends PerChat { type: typeof WIRE.PLAN_REVIEW; request_id: string; plan: string; tool_input: ToolInput | null; filename?: string }
export interface QuestionFrame extends PerChat { type: typeof WIRE.QUESTION; tool_name: string; tool_input: ToolInput | null; request_id?: string }
/** A setting's card for every viewer of the chat: the catalog's id, its
 *  label and the catalog's version, never a value (the dashboard reads it
 *  with each viewer's own sign-in). */
export interface SettingsCardFrame extends PerChat { type: typeof WIRE.SETTINGS_CARD; setting: string; label: string; catalog_version: number }
/** An action card (the proxy's services/cards): the server's words, the agent's note, the
 *  buttons' ids, labels and kinds (a say button's message too) and the
 *  options; the card's state is read by its id with the viewer's own
 *  sign-in, never from the frame. */
export interface ActionCardFrame extends PerChat {
  type: typeof WIRE.ACTION_CARD; card_id: string; title: string; text: string; note: string
  buttons: { id: string; label: string; kind: string; message?: string }[]; options: { id: string; label: string; default: boolean }[]
}
/** A list card (the proxy's services/cards): the kind of list, the filters
 *  the agent asked for, the title and who asked for it. No row
 *  travels: the dashboard fetches the list with the viewer's own sign-in
 *  when the card renders. */
export interface ListCardFrame extends PerChat { type: typeof WIRE.LIST_CARD; kind: string; filters: Record<string, string>; title: string; person: string }
/** A permission, plan review or held question card whose wait ended with no
 *  answer (its caller went away, it ran out, a Stop or a close released it). */
export interface PromptRetiredFrame extends PerChat { type: typeof WIRE.PROMPT_RETIRED; request_id: string }
/** A card answered on another socket of the chat: closed here the way its
 *  own answer would close it (a permission with `approved`, a plan review
 *  with its `action`, a question with the id alone). */
export interface PermissionResolvedFrame extends PerChat { type: typeof WIRE.PERMISSION_RESOLVED; request_id: string; approved?: boolean; action?: string }
export interface LocationRequestFrame extends PerChat { type: typeof WIRE.LOCATION_REQUEST; request_id: string }
export interface PlanModeFrame extends PerChat { type: typeof WIRE.PLAN_MODE; action: string; plan?: string; filename?: string; tool_input?: ToolInput | null }
export interface SystemFrame extends PerChat { type: typeof WIRE.SYSTEM; subtype: string; message?: string; agent?: string; agent_display_name?: string; agent_color?: string; round?: number; participants?: MeetingParticipant[]; max_rounds?: number; max_turns?: number; meeting_id?: string; machine_name?: string; reason?: string; resets_at?: string; mcp?: string; pct?: number; phase?: string; terminal?: boolean; why?: string }
export interface MetadataFrame extends PerChat { type: typeof WIRE.METADATA; cost_usd?: number; cost_billed?: boolean; duration_ms?: number; duration_api_ms?: number; context_used?: number; context_max?: number; cache_read?: number; cache_write?: number; input_tokens?: number; output_tokens?: number }
export interface McpCostFrame extends PerChat { type: typeof WIRE.MCP_COST; cost_usd: number; cost_billed?: boolean; provider: string; model: string; tool: string; mcp: string }
export interface TodoUpdateFrame extends PerChat { type: typeof WIRE.TODO_UPDATE; todos: Array<{ content: string; status: string; activeForm?: string }> }
export interface ThreadGoal {
  objective: string
  /** active | complete | paused | usageLimited | budgetLimited; absent on
   *  rows persisted before the field existed (treated as active). */
  status?: string
  token_budget: number | null
  tokens_used: number
  time_used_seconds: number
}
export interface GoalUpdateFrame extends PerChat { type: typeof WIRE.GOAL_UPDATE; goal: ThreadGoal | null }
export interface ContextCompactFrame extends PerChat { type: typeof WIRE.CONTEXT_COMPACT; phase: string; trigger?: string; pre_tokens?: number; post_tokens?: number; context_max?: number; messages_summarized?: number }
export interface DoneFrame extends PerChat { type: typeof WIRE.DONE }
/** A turn's typed ending rides the pump's error frame as `reason`
 *  (`core/events/turn_ending.REASONS`); a `done` follows it once the turn's
 *  rows landed. A bare error (one refused message) carries no `chat_id`. */
export type TurnEndingReason = 'declined' | 'limit' | 'error' | 'exited' | 'silent' | 'lost' | 'stopped' | 'restarted'
export const RESEND_REASONS: ReadonlySet<string> = new Set(['error', 'exited', 'silent', 'lost', 'stopped'])
export interface ErrorFrame extends PerChat {
  type: typeof WIRE.ERROR
  message: string
  reason?: TurnEndingReason
  resets_at?: string
  /** The refusal of a message the page drew no bubble for (a queue-only
   *  send, a busy send): the page keeps its warmup and hands the text back. */
  queue_id?: string
  /** A message refused while another person's turn runs on a shared chat:
   *  whose turn it is, on the chat `turn_chat` (no `chat_id`: a refusal ends
   *  no turn). */
  turn_for?: TurnFor
  turn_chat?: string
  /** A plan's Implement refused before it started: offered again, with why. */
  plan_path?: string
}
export interface AbortedFrame extends PerChat { type: typeof WIRE.ABORTED; session_id?: string }
export interface LiveStateFrame extends PerChat {
  type: typeof WIRE.LIVE_STATE
  streaming: boolean
  session_id: string
  started_at: number
  live_blocks: LiveBlock[]
  active_tools: unknown[]
  active_agents: unknown[]
  active_delegates: unknown[]
  active_commands?: unknown[]
  pending_permission: HeldPromptItem | null
  thinking_active?: boolean
  thinking_text?: string
  thinking_tokens?: number
  todos?: Array<{ content: string; status: string; activeForm?: string }>
  goal?: ThreadGoal | null
  workflows?: Record<string, { tool_use_id: string; workflow_name?: string; progress?: unknown[]; active?: boolean }>
  meeting_agent?: string | null
  meeting_participants?: Array<{ slug: string; display_name: string; color: string }>
}
export interface LimitWarningFrame extends PerChat, LimitPayload { type: typeof WIRE.LIMIT_WARNING }
export interface LimitReachedFrame extends PerChat, LimitPayload { type: typeof WIRE.LIMIT_REACHED }
/** A tool's job in its chat: live while it runs (the status bar's Jobs badge); its end is also a row,
 *  which alone carries ``line`` (the chat's line) and ``answer`` (the tool's). */
export interface ToolJobFrame extends PerChat {
  type: typeof WIRE.TOOL_JOB; job_id: string; title: string; state: string; fraction: number | null
  message: string; person: string; set_up_by: string; line?: string; answer?: string
}
export interface GalleryImageWire { url?: string; image_data?: string; mime_type?: string; caption?: string; attribution?: string; link_url?: string; download_url?: string }
export interface ImagesFrame extends PerChat { type: typeof WIRE.IMAGES; images: GalleryImageWire[] }
export interface ImageGeneratingFrame extends PerChat { type: typeof WIRE.IMAGE_GENERATING; prompt_preview: string; model: string }
export interface ImageGenFailedFrame extends PerChat { type: typeof WIRE.IMAGE_GEN_FAILED }
export interface UrlFrame extends PerChat { type: typeof WIRE.URL; url: string; title: string; description: string }
export interface FileFrame extends PerChat { type: typeof WIRE.FILE; filename: string; download_url: string; description: string }
export interface MediaFields { src_kind?: string; url?: string; media_url?: string; token?: string; mime?: string; caption?: string; title?: string; poster?: string }
export interface VideoFrame extends PerChat, MediaFields { type: typeof WIRE.VIDEO }
export interface AudioFrame extends PerChat, MediaFields { type: typeof WIRE.AUDIO }
export interface MediaProcessingFrame extends PerChat { type: typeof WIRE.MEDIA_PROCESSING; media_kind?: string; caption?: string }
export interface MediaFailedFrame extends PerChat { type: typeof WIRE.MEDIA_FAILED; error?: string }
export interface DocumentPreviewFrame extends PerChat { type: typeof WIRE.DOCUMENT_PREVIEW; wopi_url: string; access_token?: string; access_token_ttl?: number; filename: string; file_id: string; download_url: string; snapshot_id?: string; generation?: number; version?: number }
export interface UiFrame extends PerChat { type: typeof WIRE.UI; token: string; ui_url: string; title?: string; height?: number | null; path?: string }
export interface ArtifactInteractionFrame extends PerChat { type: typeof WIRE.ARTIFACT_INTERACTION; token: string; title?: string; payload?: unknown }
export interface ArtifactAckFrame { type: typeof WIRE.ARTIFACT_ACK; token: string; status: string; reason?: string }
export interface AppActionFrame extends PerChat { type: typeof WIRE.APP_ACTION; app_id: string; slug?: string; title?: string; action_id: string; label?: string; prompt?: string; steered?: boolean }
export interface AppActionAckFrame { type: typeof WIRE.APP_ACTION_ACK; app_id: string; action_id: string; status: string; reason?: string }
/** `QueueChip.waiting` (the proxy's `input_queue.WAITING_*`): the chat's
 *  machine is reconnecting, the message goes out when it is back within its
 *  day (past it, `queue_cleared` with `past_day` hands it back); or a
 *  teammate's terminal is open on the chat, it goes out when that closes;
 *  or the platform is about to stop for an update, it goes out when the
 *  platform is back. */
export const QUEUE_WAITING = {
  RECONNECT: 'reconnect',
  MACHINE: 'machine',
  TERMINAL: 'terminal',
  UPDATING: 'updating',
} as const
/** `refusal`: why a live terminal took no pick; `mode` is then the chat's own. */
export interface ModeChangedFrame extends PerChat { type: typeof WIRE.MODE_CHANGED; mode: string; refusal?: string }
export interface ModelChangedFrame extends PerChat { type: typeof WIRE.MODEL_CHANGED; model: string }
/** The ack of `execution_mode_change` and the echo of a refused terminal
 *  pick: the chat's stored mode. Applied to the viewed chat only (`chat_id`);
 *  absent for a new chat's pick. */
export interface ExecutionModeChangedFrame { type: typeof WIRE.EXECUTION_MODE_CHANGED; execution_mode: string; chat_id?: string }
export interface PlanStatusFrame { type: typeof WIRE.PLAN_STATUS; filename: string; status: string }
export interface ServerTurnStartFrame extends PerChat { type: typeof WIRE.SERVER_TURN_START; cause?: ServerTurnCause }
/** A card's answer this person may not give (another person's turn runs on
 *  the shared chat): the card opens again with the sentence. */
export interface CardRefusedFrame extends PerChat { type: typeof WIRE.CARD_REFUSED; request_id: string; message: string }
/** A Stop or a press this person may not make while another person's turn
 *  runs on the shared chat: why, and whose turn it is. It ends nothing. */
export interface TurnRefusedFrame extends PerChat { type: typeof WIRE.TURN_REFUSED; message: string; turn_for?: TurnFor | null }
export interface WarmupStartedFrame { type: typeof WIRE.WARMUP_STARTED; chat_id: string; agent: string; execution_path?: string; execution_target?: string; new_chat?: boolean }
export interface WarmupHeartbeatFrame { type: typeof WIRE.WARMUP_HEARTBEAT; chat_id: string }
export interface WarmupReadyFrame {
  type: typeof WIRE.WARMUP_READY
  session_id: string | null
  chat_id: string
  mode: string
  model?: string
  needs_warmup?: boolean
  execution_path?: string
  execution_target?: string
  /** Interactive CLI: true when a live PTY-backed TUI session exists (mount
   *  the terminal); `execution_mode` is the chat's stored override
   *  ('interactive' | '-p' | '') for the toggle state. */
  interactive?: boolean
  execution_mode?: string
  turn_open?: boolean
  fallback_reason?: string | null
  /** Populated only when fallback_reason === 'user-override-offline'. */
  offline_machine_name?: string
  /** Pin-vs-current-target mismatch — present only when the open chat is
   *  pinned to a target different from the agent's resolved one AND the
   *  viewer is the chat owner/admin. Absent = no mismatch (a stored one
   *  is cleared). */
  pinned_target?: string
  pinned_label?: string
  resolved_target?: string
  resolved_label?: string
}
/** `chat_id` is absent when the warmup was refused before a chat was minted
 * (a send below the editor role on a Shared-only agent writes nothing). */
export interface WarmupFailedFrame { type: typeof WIRE.WARMUP_FAILED; chat_id?: string; error: string; reason?: string }
export interface PreWarmupReadyFrame { type: typeof WIRE.PRE_WARMUP_READY; session_id: string }
/** A new chat's pre-warm the builders refused: the same sentence a send would meet. */
export interface PreWarmupRefusedFrame { type: typeof WIRE.PRE_WARMUP_REFUSED; agent: string; execution_path: string; reason: string; error: string }
/** Work of the chat that still runs: a background sub-agent's or command's
 *  spawn `tool_use_id`, or a delegation's task id (the one its
 *  `delegate_spawn` row carries), and the text its badge shows; a
 *  delegation also names its agent. */
export interface RunningBackgroundEntry {
  id: string
  description: string
  agent?: string
}
/** What a history's rows cannot say (every stored spawn reads finished, a
 *  delegation's spawn may be older than the page): the work of the chat
 *  that still runs. Sent only when there is some; `delegates` only by a
 *  2.0 proxy or later. */
export interface RunningBackgroundWire {
  agents?: RunningBackgroundEntry[]
  commands?: RunningBackgroundEntry[]
  delegates?: RunningBackgroundEntry[]
}
export interface ChatHistoryFrame {
  type: typeof WIRE.CHAT_HISTORY
  chat_id?: string
  agent?: string
  messages: DbMessageRow[]
  has_more?: boolean
  /** `cost`: the gauge's word over the whole chat (a 2.0 proxy or later): the
   *  newest turn's account and the sum of its tool fee rows. */
  restore?: { todos?: TodoItemWire[]; meeting?: MeetingRestore | null; goal?: ThreadGoal | null; cost?: ChatCostWire }
  plans?: DbPlanRow[]
  total_cost?: number
  context_used?: number
  context_max?: number
  cache_read?: number
  cache_write?: number
  output_tokens?: number
  execution_path?: string
  execution_mode?: string
  model?: string
  mode?: string
  process_alive?: boolean
  /** On a chat that runs as the agent which this person may not drive: the
   *  server's refusal, shown on the locked mode, model and terminal pickers. */
  drive_refusal?: string
  /** The live turn's attach follows: hold these rows and paint them with
   *  its `live_state` in one go (a 1.7.0 proxy never sends it). */
  live_pending?: boolean
  /** While a turn runs on a shared chat: whose turn it is. */
  turn_for?: TurnFor
  /** Background work still running (absent: none, or an older proxy). */
  running?: RunningBackgroundWire
}
/** A history re-send of the viewed chat, for a client that declared
 *  `history_deltas`: a `resume_chat` with `delta`, or one of the server's
 *  re-sends (a task or meeting chat's turn end, a task chat's next run, the
 *  idle poll's attach, a promised pump gone before its attach). The history
 *  frame's fields with `messages` holding the rows above the floors of the
 *  last history this connection got for the chat (the chat and its sibling
 *  runs, ascending by id; a row can come again, so the receiver dedupes by id).
 *  Never the first frame of a view. */
export interface ChatHistoryDeltaFrame extends Omit<ChatHistoryFrame, 'type'> {
  type: typeof WIRE.CHAT_HISTORY_DELTA
  chat_id: string
  since_id: number
}
/** Whose turn runs on a shared chat: the person's sub ('' no person), the
 *  name the line shows, the person who set up a turn of no person, and
 *  whether it is a meeting. */
/** Whose turn runs on a shared chat; `line` is the server's sentence for
 *  everyone else (the page keeps no copy of the words). */
export interface TurnFor { sub: string; name: string; by: string; meeting?: boolean; line?: string }
export interface ChatStatusFrame {
  type: typeof WIRE.CHAT_STATUS
  chat_id: string
  status: string
  /** On a shared chat's `streaming`: whose turn runs there; null when no
   *  turn holds the chat any more; absent says nothing of the turn. */
  turn_for?: TurnFor | null
}
export interface ChatStatusSnapshotFrame { type: typeof WIRE.CHAT_STATUS_SNAPSHOT; chat_ids: string[] }
export interface ChatReadFrame { type: typeof WIRE.CHAT_READ; chat_id: string }
export interface ChatRowsFrame { type: typeof WIRE.CHAT_ROWS; chat_id: string; agent?: string }
export interface ChatMetaFrame { type: typeof WIRE.CHAT_META; chat_id: string; delegate_role?: string; project_id?: string }
/** A move of the chat ended, sent to every tab viewing it (the mover's
 *  included): `ok` false keeps the chat where it was and `message` is the
 *  sentence to show; `memory` says what went with it. */
export interface ChatMovedFrame {
  type: typeof WIRE.CHAT_MOVED
  chat_id: string
  move_id: string
  ok: boolean
  memory: MoveMemory
  new_target: string
  label: string
  from_label: string
  message: string
}
/** A running move's transfer, to every tab that sees the chat: `done` of
 *  `total` bytes (`total` 0: unknown) in `phase`. Live only; `chat_moved`
 *  ends it. */
export interface ChatMoveProgressFrame {
  type: typeof WIRE.CHAT_MOVE_PROGRESS
  chat_id: string
  move_id: string
  to_label: string
  done: number
  total: number
  phase: MovePhase
}
/** The viewed chat is driven from outside (`kind`: `phone`): sent before the
 *  read-only history of a full resume; the page re-resumes on `ready`.
 *  `lock`: a call holds the chat (the agent's conversation for good, a
 *  person's own until the call ends), the composer's sentence meanwhile;
 *  absent for a call that runs inside the chat (typed messages wait). */
export interface ChatViewOnlyFrame { type: typeof WIRE.CHAT_VIEW_ONLY; chat_id: string; kind: string; lock?: string }
export interface EngineSwitchedFrame { type: typeof WIRE.ENGINE_SWITCHED; chat_id: string; execution_path: string; model: string }
export interface SwitchEngineDeniedFrame { type: typeof WIRE.SWITCH_ENGINE_DENIED; chat_id: string; message: string; process_alive?: boolean }
export interface LivenessFrame { type: typeof WIRE.LIVENESS; chat_id: string; process_alive: boolean }
/** `target_check`'s answer for the socket's chat: the banner's four fields
 *  when it runs elsewhere than the agent's new chats, none when it does not. */
export interface TargetMismatchFrame {
  type: typeof WIRE.TARGET_MISMATCH
  chat_id: string
  pinned_target?: string
  pinned_label?: string
  resolved_target?: string
  resolved_label?: string
}
export interface TitleUpdatedFrame { type: typeof WIRE.TITLE_UPDATED; chat_id: string; title: string }
export interface TurnCompleteFrame { type: typeof WIRE.TURN_COMPLETE; chat_id?: string; title?: string; body?: string }
export interface PtyOutputFrame extends PerChat { type: typeof WIRE.PTY_OUTPUT; session_id: string; data: string; replay?: boolean; reset?: boolean }
export interface PtyExitFrame extends PerChat { type: typeof WIRE.PTY_EXIT; session_id: string; reason: string; code?: number }
export interface PtyPermissionFrame extends PerChat { type: typeof WIRE.PTY_PERMISSION; kind: string; session_id: string; request_id?: string; tool_name?: string; tool_input?: ToolInput | null; plan?: string; filename?: string; meeting_agent?: string }
export interface PtyArtifactFrame extends PerChat { type: typeof WIRE.PTY_ARTIFACT; session_id: string; event: PersistedEvent & { db_message_id?: number } }
export interface PtyStatusFrame extends PerChat { type: typeof WIRE.PTY_STATUS; session_id: string; state: string; controller?: string; tui_theme?: string }
export interface NotificationFrame { type: typeof WIRE.NOTIFICATION; delivery: NotificationDelivery }
export interface NotificationSilentFrame { type: typeof WIRE.NOTIFICATION_SILENT; delivery: NotificationDelivery }
export interface NotificationCountFrame { type: typeof WIRE.NOTIFICATION_COUNT; count: number }
/** The viewer's "Shared with you" section changed: `pending` decisions wait,
 *  and the Apps panels of `agents` gained or lost a placed app. */
export interface ShareInboxFrame { type: typeof WIRE.SHARE_INBOX; pending?: number; agents?: string[] }
export interface FileUpdatedFrame { type: typeof WIRE.FILE_UPDATED; agent_slug: string; rel_path: string; file_id?: string; source?: string; pin?: boolean }
export interface DocumentRefusedFrame { type: typeof WIRE.DOCUMENT_REFUSED; file_id: string; wopi_id: string; why: string; kept?: boolean; agent_slug: string; rel_path: string }
export interface AppPushFrame { type: typeof WIRE.APP_PUSH; app_id: string; payload: unknown; ts: number }
export interface AppStateFrame { type: typeof WIRE.APP_STATE; app_id: string; doc: Record<string, unknown>; rev: number }
export interface OpenAppFrame {
  type: typeof WIRE.OPEN_APP
  app_id: string
  title: string
  agent: string
  /** The agent whose session asked, when it is not the app's own (an app a
   *  share placed in it); absent from an older proxy. */
  opened_by?: string
  scope_chat_id: string
  scope_project_id: string
  /** Set by the page that showed the app, so the shell's toast (which
   *  looks a tick later) stays quiet. Never on the wire. */
  handled?: boolean
}
export interface AppDeployedFrame { type: typeof WIRE.APP_DEPLOYED; app_id: string; release: number; actions_sig: string }
export interface CatalogFrame { type: typeof WIRE.CATALOG; agent: string; feed: string; seq: number; delta?: Record<string, unknown>; snapshot?: unknown[] }
interface InstallKeyed { machine_id: string; agent: string }
export interface InstallStartedFrame extends InstallKeyed { type: typeof WIRE.INSTALL_STARTED }
export interface InstallMcpPlanFrame extends InstallKeyed { type: typeof WIRE.INSTALL_MCP_PLAN; mcps_to_install: string[]; mcps_to_update: string[] }
export interface InstallProgressFrame extends InstallKeyed { type: typeof WIRE.INSTALL_PROGRESS; mcp: string; phase: string; pct: number; message?: string; files_total?: number }
export interface InstallHeartbeatFrame extends InstallKeyed { type: typeof WIRE.INSTALL_HEARTBEAT }
export interface InstallVerifyingFrame extends InstallKeyed { type: typeof WIRE.INSTALL_VERIFYING; message?: string }
export interface InstallDoneFrame extends InstallKeyed { type: typeof WIRE.INSTALL_DONE; warmup_failures?: string[] }
export interface InstallFailedFrame extends InstallKeyed { type: typeof WIRE.INSTALL_FAILED; error: string }
export interface McpInstallFailedFrame extends InstallKeyed { type: typeof WIRE.MCP_INSTALL_FAILED; mcp: string; error: string }
interface TransferKeyed { transfer_id: string; agent_slug: string }
/** One machine's row of a transfer (`transfer_started`, `transfer_state`). */
export interface TransferMachineWire { machine_id: string; name?: string; state?: string; bytes_sent?: number; bytes_total?: number; error?: string }
export interface TransferStartedFrame extends TransferKeyed { type: typeof WIRE.TRANSFER_STARTED; rel_path: string; filename: string; kind: string; bytes_total: number; started_at: string; machines: TransferMachineWire[] }
export interface TransferMachineStateFrame extends TransferKeyed { type: typeof WIRE.TRANSFER_MACHINE_STATE; machine_id: string; state: string; error?: string }
export interface TransferProgressFrame extends TransferKeyed { type: typeof WIRE.TRANSFER_PROGRESS; machine_id: string; bytes_sent: number; bytes_total: number }
export interface TransferDoneFrame extends TransferKeyed { type: typeof WIRE.TRANSFER_DONE; ok: boolean }
export interface TransferStateFrame extends TransferKeyed { type: typeof WIRE.TRANSFER_STATE; rel_path: string; filename: string; kind: string; bytes_total: number; started_at: string; machines: TransferMachineWire[]; done?: boolean }
export interface SatelliteUpdatingFrame { type: typeof WIRE.SATELLITE_UPDATING; machine_id: string; machine_name?: string; from_version?: string; to_version: string; started_at?: string }
export interface SatelliteUpdatedFrame { type: typeof WIRE.SATELLITE_UPDATED; machine_id: string; machine_name?: string; version: string }
export interface SatelliteUpdateFailedFrame { type: typeof WIRE.SATELLITE_UPDATE_FAILED; machine_id: string; machine_name?: string; error: string; rolled_back_to?: string; attempts?: number; auto_update_paused?: boolean; personal?: boolean }
export interface SatelliteUpdateSyncFrame {
  type: typeof WIRE.SATELLITE_UPDATE_SYNC
  inflight: Array<{ machine_id: string; machine_name?: string; from_version?: string; to_version: string }>
}
/** A machine connected or left: every place the page shows is read again. */
export interface MachineLinkFrame { type: typeof WIRE.MACHINE_LINK; machine_id: string }
/** `updating`: the platform holds new work before it stops for an update.
 *  The connect frame carries the key only while it holds; the frame pushed
 *  at every change carries it either way. */
export interface ServerInfoFrame { type: typeof WIRE.SERVER_INFO; build_id: string; version: string; updating?: boolean }
export interface PongFrame { type: typeof WIRE.PONG; build_id?: string }

/** Every frame the dashboard socket carries, discriminated on `type`. */
export type WireFrame =
  | TextFrame | ThinkingFrame | ToolStartFrame | ToolInfoFrame | ToolEndFrame | ToolResultFrame
  | TaskSpawnFrame | BgAgentDoneFrame | BgCommandSpawnFrame | BgCommandDoneFrame
  | BgAgentsCompleteFrame | BgCommandsCompleteFrame | FgAgentsCompleteFrame
  | WorkflowStartFrame | WorkflowProgressFrame | WorkflowEndFrame
  | DelegateSpawnFrame | DelegateResultFrame | ScheduleWakeFrame | CheckVerdictFrame
  | PermissionPromptFrame | PlanReviewFrame | QuestionFrame | SettingsCardFrame | ActionCardFrame | ListCardFrame | PromptRetiredFrame | PermissionResolvedFrame
  | LocationRequestFrame | PlanModeFrame
  | SystemFrame | MetadataFrame | McpCostFrame | TodoUpdateFrame | GoalUpdateFrame | ContextCompactFrame
  | DoneFrame | ErrorFrame | AbortedFrame | LiveStateFrame | LimitWarningFrame | LimitReachedFrame | ToolJobFrame
  | ImagesFrame | ImageGeneratingFrame | ImageGenFailedFrame | UrlFrame | FileFrame | VideoFrame | AudioFrame
  | MediaProcessingFrame | MediaFailedFrame | DocumentPreviewFrame | UiFrame
  | ArtifactInteractionFrame | ArtifactAckFrame | AppActionFrame | AppActionAckFrame
  | QueuedFrame | QueueRemovedFrame | QueueSentFrame | QueueClearedFrame | QueueSnapshotFrame | SteeredFrame
  | ModeChangedFrame | ModelChangedFrame | ExecutionModeChangedFrame | PlanStatusFrame | ServerTurnStartFrame
  | CardRefusedFrame | TurnRefusedFrame
  | WarmupStartedFrame | WarmupHeartbeatFrame | WarmupReadyFrame | WarmupFailedFrame | PreWarmupReadyFrame
  | PreWarmupRefusedFrame
  | ChatHistoryFrame | ChatHistoryDeltaFrame | ChatStatusFrame | ChatStatusSnapshotFrame | ChatReadFrame | ChatRowsFrame | ChatMetaFrame
  | ChatMovedFrame | ChatMoveProgressFrame | ChatViewOnlyFrame | EngineSwitchedFrame | SwitchEngineDeniedFrame | LivenessFrame | TargetMismatchFrame | TitleUpdatedFrame | TurnCompleteFrame
  | PtyOutputFrame | PtyExitFrame | PtyPermissionFrame | PtyArtifactFrame | PtyStatusFrame
  | NotificationFrame | NotificationSilentFrame | NotificationCountFrame | ShareInboxFrame | FileUpdatedFrame | DocumentRefusedFrame
  | AppPushFrame | AppStateFrame | OpenAppFrame | AppDeployedFrame | CatalogFrame
  | InstallStartedFrame | InstallMcpPlanFrame | InstallProgressFrame | InstallHeartbeatFrame
  | InstallVerifyingFrame | InstallDoneFrame | InstallFailedFrame | McpInstallFailedFrame
  | TransferStartedFrame | TransferMachineStateFrame | TransferProgressFrame | TransferDoneFrame | TransferStateFrame
  | SatelliteUpdatingFrame | SatelliteUpdatedFrame | SatelliteUpdateFailedFrame | SatelliteUpdateSyncFrame | MachineLinkFrame
  | ServerInfoFrame | PongFrame

/** The payload of one frame kind: `WirePayload<'text'>` is `TextFrame`. */
export type WirePayload<T extends WireType> = Extract<WireFrame, { type: T }>

// ---------------------------------------------------------------------------
// The shapes the frames above carry inside them: a turn's events as the
// history and the live state replay them, and their parts.
// ---------------------------------------------------------------------------

/** A meeting participant as the live `meeting_started` event names it. */
export interface MeetingParticipant { slug: string; display_name: string; color: string }
/** The cost gauge's facts the history's restore carries: whether the newest
 *  turn's account bills money, and the chat's tool fees. */
export interface ChatCostWire { billed: boolean; fees: number }
/** A participant in the history's restore: an older proxy sent the slug alone. */
export type MeetingParticipantWire = string | Partial<MeetingParticipant>
/** The meeting half of the history's restore. */
export interface MeetingRestore { active?: boolean; participants?: MeetingParticipantWire[]; max_turns?: number }

/** A check verdict's finding as the proxy writes it. */
export interface CheckFindingWire { location: string; severity: string; text: string }

/** A checklist item (`todo_update`, the history's restore). */
export interface TodoItemWire { content: string; status: string; activeForm?: string }

/** A stored plan the history restores to the plan panel. */
export interface DbPlanRow { filename: string; content: string; status: string }

/** A stored chat row as the history sends it; `event_data` is the event's
 * JSON (an event row's `PersistedEvent`, a user row's attachment meta). */
export interface DbMessageRow {
  id: number
  role: string
  content?: string | null
  event_type?: string | null
  event_data?: string | null
  created_at: string
}

/** A tool card's event: the persisted row (`panel_only` marks the checklist
 * snapshot the panel restores) and the live state's running card. */
export interface ToolBlockWire {
  type: typeof PERSISTED.TOOL
  name?: string
  tool_id?: string
  summary?: string
  active?: boolean
  panel_only?: boolean
  tool_input?: ToolInput | null
  tool_result?: string
  result_summary?: string
  /** The step ended in an error (its result says so). */
  is_error?: boolean
}

/** The persisted kinds that are no frame of their own. */
export interface ScheduleWakeEvent { type: typeof PERSISTED.SCHEDULE_WAKE; prompt?: string; source?: string }
export interface BgNudgeEvent { type: typeof PERSISTED.BG_NUDGE | typeof PERSISTED.BG_COMMAND_NUDGE; count?: number; labels?: string[] }
/** The wrap-up after a call (`EVENT_ROW.WRAPUP`): how it ended (`state`, the
 *  record's `wrapup`), the outcome, the follow-ups and what it wrote (a
 *  memory topic or a file of the person's). The row's data carries no
 *  `type`: its column names it. */
export interface WrapupEvent {
  type: typeof EVENT_ROW.WRAPUP
  state?: string
  outcome?: string
  follow_ups?: string[]
  wrote?: { kind: string; name: string }[]
  run_id?: string
}

/** The keys the store adds to a frame it persists. */
interface PersistedExtras { _meeting_agent?: string; dismissed?: boolean }

/** A persisted row's event: the frame it was sent as (with the keys a
 * stored card keeps: a permission's answer, a plan review's action, a
 * subagent's report, a thinking block's text) or a persisted-only kind. */
export type PersistedEvent = PersistedExtras & (
  | Exclude<WireFrame, PermissionPromptFrame | PlanReviewFrame | TaskSpawnFrame | ThinkingFrame>
  | (PermissionPromptFrame & { approved?: boolean })
  | (PlanReviewFrame & { action?: string })
  | (TaskSpawnFrame & { tool_result?: string })
  | (ThinkingFrame & { content?: string })
  | ToolBlockWire | ScheduleWakeEvent | BgNudgeEvent | WrapupEvent
)

/** The live state's own cards (`live_blocks[]` beside the replayed frames). */
export interface LiveAgentBlock {
  type: typeof LIVE_BLOCK.AGENT
  description?: string
  subagent_type?: string
  active?: boolean
  tool_use_id?: string
  background?: boolean
  tool_input?: ToolInput | null
  tool_result?: string
}
export interface LiveDelegateBlock {
  type: typeof LIVE_BLOCK.DELEGATE
  task_name?: string
  agent?: string
  status?: DelegateBlockStatus
  active?: boolean
  task_id?: string
  prompt?: string
}
export interface LiveCommandBlock {
  type: typeof LIVE_BLOCK.COMMAND
  command?: string
  description?: string
  active?: boolean
  tool_use_id?: string
}

/** One block of `live_state.live_blocks`: a live card or a replayed frame
 * (a live text or thinking block carries its `content`). */
export type LiveBlock =
  | LiveAgentBlock | LiveDelegateBlock | LiveCommandBlock | ToolBlockWire
  | Exclude<WireFrame, ThinkingFrame | TextFrame>
  | (ThinkingFrame & { content?: string })
  | (TextFrame & { content?: string })

/** The held prompt a reconnect re-presents (`live_state.pending_permission`,
 * the hook queue's item: `event_type` names a plan review or a question). */
export interface HeldPromptItem {
  event_type?: string
  request_id?: string
  tool_name?: string
  tool_input?: ToolInput | null
  description?: string
  plan?: string
  filename?: string
}

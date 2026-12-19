// The chat queue's frames: a waiting message, its chips and their attachment
// meta, and the frames that add, take, hand back or replace them. Part of the
// wire catalogue (api/wireEvents.ts): its `WIRE` names them, its `WireFrame`
// union carries them, and `QUEUE_WAITING` (what a chip waits for) stays there
// with the catalogue's other word tables.

import type { PerChat, WIRE } from '../wireEvents'

/** The attachment meta a queued or steered message carries: the photos as
 * the server saved them (`{name, path}`) and the validated files
 * (`{path, name}`); absent when the message has none. */
export interface QueueAttachments {
  /** A photo by its saved path; a refused send's by the data it carried. */
  images?: Array<{ name: string; path?: string; base64?: string }>
  files?: Array<{ path: string; name: string }>
  /** The message a card's say button sent for the person (the proxy's
   *  `_QueueAttachments.card`): the card and the button pressed. */
  card?: { card_id: string; button: string }
}
/** One waiting message of a chat's queue: its id (client-minted), its text,
 *  who typed it (a shared chat shows a teammate's chips), and the chat its
 *  author viewed when not the queue's own (a task chat viewed through a
 *  sibling run's pump: the chip is filed there). */
export interface QueueChip extends QueueAttachments {
  queue_id: string
  text: string
  author_sub: string
  view_chat_id?: string
  /** What the message waits for besides a free turn (`QUEUE_WAITING`). */
  waiting?: string
}
/** On the author's sockets only: the message handed back to the composer. */
export interface QueueReturned extends QueueAttachments { returned?: boolean; text?: string }
export interface QueuedFrame extends PerChat, QueueChip { type: typeof WIRE.QUEUED; index: number }
export interface QueueRemovedFrame extends PerChat, QueueReturned {
  type: typeof WIRE.QUEUE_REMOVED
  queue_id: string
  index: number
}
/** The turn took the queued messages: their rows' ids, one per message (a
 *  1.7.0 proxy sends neither id list). */
export interface QueueSentFrame extends PerChat, QueueAttachments {
  type: typeof WIRE.QUEUE_SENT
  queue_ids?: string[]
  message_ids?: number[]
  text: string
}
/** `reason`: cancel, stopped, turn_failed, drive_refused, revoked or past_day; the
 *  chips of `queue_ids` go (every chip when it lists none). */
export interface QueueClearedFrame extends PerChat, QueueReturned {
  type: typeof WIRE.QUEUE_CLEARED
  queue_ids?: string[]
  reason?: string
}
/** `queue_chat_id`: the queue's own chat when the viewed chat is a sibling
 *  run's (the resume's snapshot); the audience's snapshot names the queue's
 *  chat as `chat_id` and each entry its `view_chat_id`. */
export interface QueueSnapshotFrame extends PerChat { type: typeof WIRE.QUEUE_SNAPSHOT; messages: QueueChip[]; queue_chat_id?: string }
/** A message the running turn took. `message_id` is its row (its place in
 *  the chat: the bubble renders at once); a delegated steer carries the
 *  delegating agent's identity in `event_data` (the same meta the row
 *  stores), so the bubble wears its badge. */
export interface SteeredFrame extends PerChat, QueueAttachments {
  type: typeof WIRE.STEERED
  text: string
  queue_id?: string
  message_id?: number | null
  event_data?: { agent_slug?: string; agent_display_name?: string; agent_color?: string; badge?: string }
}

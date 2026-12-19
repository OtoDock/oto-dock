// The bubbles the history builds from stored rows: their ids (the first row
// each holds), the keys a rebuild keeps for the bubbles on screen, and the
// stored row of a reply the page streamed.
import { WIRE, type DbMessageRow } from '../../api/wireEvents'
import type { DisplayMessage } from '../../components/chat/types'
import { dbMessagesToDisplay, isAgentReply } from '../messageBlocks'

/** A bubble built from stored rows is named by its first row
 *  (`dbMessagesToDisplay`): `db-<id>`, `db-evt-<id>`, `db-delresult-<id>`. */
const STORED_BUBBLE = /^db-(?:evt-|delresult-)?(\d+)$/

/** The first stored row of a bubble the history built, else null: every
 *  other id is a bubble the page streamed, kept until the chat reloads. */
export function storedRowId(messageId: string): number | null {
  const m = STORED_BUBBLE.exec(messageId)
  return m ? Number(m[1]) : null
}

/**
 * `next` (the bubbles rebuilt from the rows) keyed as `prev` drew them: a
 * bubble that now holds the row an earlier bubble was keyed by keeps that
 * key, so rows merged into a bubble on screen (an older page, a delta, the
 * rich view's read) never mount it again. The first earlier bubble to claim
 * one wins; a key another rebuilt bubble has as its id is not carried.
 */
export function carryRenderKeys(prev: DisplayMessage[], next: DisplayMessage[]): DisplayMessage[] {
  const at = new Map<number, number>()
  next.forEach((m, i) => m.rows?.forEach((r) => at.set(r, i)))
  if (at.size === 0) return next
  const ids = new Set(next.map((m) => m.id))
  const claimed = new Map<number, { key: string; row: number }>()
  for (const p of prev) {
    const row = p.keyRow ?? storedRowId(p.id)
    if (row === null) continue
    const i = at.get(row)
    if (i === undefined || claimed.has(i)) continue
    const key = p.renderKey ?? p.id
    if (key !== next[i].id && ids.has(key)) continue
    claimed.set(i, { key, row })
  }
  if ([...claimed].every(([i, c]) => c.key === next[i].id)) return next
  return next.map((m, i) => {
    const c = claimed.get(i)
    if (!c || c.key === m.id) return m
    return { ...m, renderKey: c.key, keyRow: c.row }
  })
}

/** A reply's answer as the person read it, for comparing a streamed bubble
 *  with the same reply built from its rows: the text without the progress
 *  notes, with no spacing (the two join their pieces differently). */
function answerKey(m: DisplayMessage): string {
  return m.blocks
    .flatMap((b) => (b.type === WIRE.TEXT && !b.note ? [b.content] : []))
    .join('')
    .replace(/\s+/g, '')
}

/** A bubble whose reply is whole: built from stored rows, or its turn's
 *  metadata arrived. */
function completeReply(m: DisplayMessage): boolean {
  return storedRowId(m.id) !== null || m.blocks.some((b) => b.type === WIRE.METADATA)
}

/** The first stored row of the streamed reply `messages[index]`, found
 *  among `rows` (the chat's newest, oldest first): the stored reply with the
 *  same answer at the same place from the end among equal answers (a later
 *  equal reply still being written is not stored yet, so it does not count).
 *  Null when it is not there (not stored yet, or it reads differently):
 *  never a guess. */
export function findStoredReply(messages: DisplayMessage[], index: number, rows: DbMessageRow[]): number | null {
  const key = answerKey(messages[index])
  if (!key) return null
  const twinsAfter = messages.slice(index + 1)
    .filter((m) => isAgentReply(m) && completeReply(m) && answerKey(m) === key).length
  const stored = dbMessagesToDisplay(rows, undefined).filter((m) => isAgentReply(m) && answerKey(m) === key)
  const match = stored[stored.length - 1 - twinsAfter]
  return match ? storedRowId(match.id) : null
}

/**
 * A prompt button's press that makes a chat, names an item's chat, or travels
 * to the agent's home before it is delivered. The host asks the platform
 * first where the press goes and whether it may go (`askPressRoute`, the gate
 * its door runs), so a refused press leaves no chat behind. A press handed to
 * the home in router state carries that answer, and gets its own from the
 * leg that delivers it (`awaitPressReply`, `answerPress`), so the page hears
 * `sent` only after the delivery.
 */
import { apiFetch } from '../../api/auth'
import { emitAppToast } from '../../lib/appToasts'
import { refusalSentence } from '../../lib/appRefusals'

export type PressAck = { status: string; reason?: string }

/** How long a press handed to the home waits for its delivery's answer. */
export const PRESS_REPLY_MS = 30_000

const replies = new Map<string, (ack: PressAck) => void>()

/** The answer of the press `key` once its delivering leg gives one, or
 *  "not delivered" after `PRESS_REPLY_MS`. */
export function awaitPressReply(key: string, ms: number = PRESS_REPLY_MS): Promise<PressAck> {
  return new Promise((resolve) => {
    const timer = setTimeout(() => {
      replies.delete(key)
      resolve({ status: 'denied', reason: 'not delivered' })
    }, ms)
    replies.set(key, (ack) => {
      clearTimeout(timer)
      replies.delete(key)
      resolve(ack)
    })
  })
}

/** The delivering leg's answer for the press `key`; nothing when nobody waits. */
export function answerPress(key: string | undefined, ack: PressAck): void {
  if (key) replies.get(key)?.(ack)
}

/** Where a press goes: `new` a new chat, `item` the item's chat (`chatId`),
 *  `own` a new chat of the presser's own, `none` the button's own fallback;
 *  or the refusal the page hears, with no chat made. */
export type PressRoute =
  | { ok: true; where: 'new' | 'item' | 'own' | 'none'; chatId?: string }
  | { ok: false; ack: PressAck }

const WHERE = new Set(['item', 'own', 'none'])

/** Where the press goes and whether it may go, before any chat is made or
 *  opened for it. `chatOpen`: the page has a chat open, so the button's own
 *  fallback goes into it and makes no chat. `agent`: the agent whose page
 *  asks (an app placed there is asked for it); none on the app's own page. */
export async function askPressRoute(
  appId: string, actionId: string, args: unknown, chatOpen = false, agent = '',
): Promise<PressRoute> {
  const refused = (reason: string): PressRoute => ({ ok: false, ack: { status: 'denied', reason } })
  try {
    const res = await apiFetch(`/v1/apps/${encodeURIComponent(appId)}/actions/${encodeURIComponent(actionId)}/route`, {
      method: 'POST',
      body: JSON.stringify({ args: args ?? null, chat_open: chatOpen, agent }),
    })
    if (!res.ok) return refused('could not start a chat')
    const route = (await res.json()) as { ok: boolean; reason?: string; where?: string; chat_id?: string }
    if (!route.ok) return refused(route.reason || 'refused')
    const where = WHERE.has(route.where || '') ? (route.where as 'item' | 'own' | 'none') : 'new'
    return { ok: true, where, chatId: route.chat_id }
  } catch {
    return refused('could not start a chat')
  }
}

/** Remove a chat the host made for a press that was then refused: it holds
 *  no message. */
export async function dropMadeChat(chatId: string): Promise<void> {
  try {
    await apiFetch(`/v1/chats/${encodeURIComponent(chatId)}`, { method: 'DELETE' })
  } catch {
    // The chat stays empty: nothing else to undo.
  }
}

/** The sentence a person reads for a refused press (`refusalSentence`). */
export function pressRefusalSentence(reason: string | undefined): string {
  return refusalSentence(reason) || 'Try again in a moment.'
}

/** Tell the person why a press the screen moved for was not sent: the app's
 *  panel is closed by then, so the page's own answer reaches nobody. */
export function sayPressRefused(ack: PressAck): void {
  emitAppToast({ title: 'Your note was not sent', body: pressRefusalSentence(ack.reason), severity: 'warning' })
}

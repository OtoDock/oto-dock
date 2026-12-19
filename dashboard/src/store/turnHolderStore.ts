// Whose turn runs on each shared chat, as the server says it: the `turn_for`
// of a `chat_status` streaming frame (sent to every page of the chat at the
// turn's start) and of a `chat_history` (a page that opens the chat while the
// turn runs). A streaming frame without it changes nothing: the server sends
// more of those in a turn (a page's attach, the sidebar's dot). A `ready`, a
// streaming frame whose `turn_for` is null (a turn that left background work
// running) and a history read with no turn running clear it. A refusal of
// this page's Stop, press or answer says why in place of the line until the
// turn ends. The server refuses what the line describes either way: the line
// only says so before anyone tries.

import { create } from 'zustand'

import type { TurnFor } from '../api/wireEvents'
import { serverSentence } from '../lib/http/serverSentence'

interface TurnHolderState {
  byChat: Record<string, TurnFor>
  /** The sentence of a refusal this page met on the chat, until its turn ends. */
  refusals: Record<string, string>
  /** A turn started, or a page opened the chat during one: `turnFor` names
   *  whose it is; a history with none (no turn runs, or a chat nobody
   *  shares) clears it. */
  note: (chatId: string, turnFor: TurnFor | undefined) => void
  /** The chat's turn ended. */
  clear: (chatId: string) => void
  /** The server refused this page something on the chat: why. */
  refuse: (chatId: string, message: string) => void
}

function without<T>(map: Record<string, T>, key: string): Record<string, T> {
  const next = { ...map }
  delete next[key]
  return next
}

export const useTurnHolderStore = create<TurnHolderState>((set) => ({
  byChat: {},
  refusals: {},
  note: (chatId, turnFor) => set((s) => {
    if (!chatId) return s
    if (!turnFor) {
      if (!(chatId in s.byChat) && !(chatId in s.refusals)) return s
      return { byChat: without(s.byChat, chatId), refusals: without(s.refusals, chatId) }
    }
    const was = s.byChat[chatId]
    const sameTurn = !!was && was.sub === turnFor.sub && was.by === turnFor.by
    return { byChat: { ...s.byChat, [chatId]: turnFor },
             refusals: sameTurn ? s.refusals : without(s.refusals, chatId) }
  }),
  clear: (chatId) => set((s) => {
    if (!(chatId in s.byChat) && !(chatId in s.refusals)) return s
    return { byChat: without(s.byChat, chatId), refusals: without(s.refusals, chatId) }
  }),
  refuse: (chatId, message) => set((s) => {
    if (!chatId || !message) return s
    return { refusals: { ...s.refusals, [chatId]: message } }
  }),
}))

/** A streaming `chat_status`: no `turn_for` says nothing of the turn, null
 *  says no turn holds the chat any more, a value names whose turn it is. */
export function noteStreaming(chatId: string, frame: { turn_for?: TurnFor | null }): void {
  if (!chatId || !('turn_for' in frame)) return
  const store = useTurnHolderStore.getState()
  if (frame.turn_for) store.note(chatId, frame.turn_for)
  else store.clear(chatId)
}

/** The server refused this page something on a shared chat: whose turn
 *  runs there, and why, shown in place of the line. */
export function noteRefused(chatId: string, message: string, turnFor?: TurnFor | null): void {
  const store = useTurnHolderStore.getState()
  if (turnFor) store.note(chatId, turnFor)
  store.refuse(chatId, serverSentence(message))
}

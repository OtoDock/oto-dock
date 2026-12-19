import type { TurnFor } from '../../api/wireEvents'
import { useTurnHolderStore } from '../../store/turnHolderStore'

export interface TurnHold {
  /** The line under the chat: whose turn runs, for everyone else. */
  line: string | null
  /** Send is off for this person while that turn runs (a draft stays). */
  sendLocked: boolean
  /** This person may stop the running turn: its person, the person who set
   *  up a turn of no person, or a manager of the agent. */
  mayStop: boolean
}

/** What the composer shows on a shared chat while someone's turn runs there,
 *  in the server's words. `streaming`: the page knows the chat's turn runs (a
 *  line read from a history that a turn's end then outran never stays).
 *  `refusal`: why the server refused this page something during the turn,
 *  shown in place of the line. */
export function turnHold(
  turnFor: TurnFor | undefined,
  mySub: string,
  canManage: boolean,
  streaming: boolean,
  refusal = '',
): TurnHold {
  if (!turnFor || !streaming || (turnFor.sub && turnFor.sub === mySub)) {
    return { line: null, sendLocked: false, mayStop: true }
  }
  const setUpByMe = !turnFor.sub && !!turnFor.by && turnFor.by === mySub
  return {
    line: setUpByMe ? null : (refusal || turnFor.line || null),
    sendLocked: !setUpByMe,
    mayStop: setUpByMe || canManage,
  }
}

export function useTurnHolder(
  chatId: string | null | undefined, mySub: string, canManage: boolean, streaming: boolean,
): TurnHold {
  const turnFor = useTurnHolderStore((s) => (chatId ? s.byChat[chatId] : undefined))
  const refusal = useTurnHolderStore((s) => (chatId ? s.refusals[chatId] : undefined))
  return turnHold(turnFor, mySub, canManage, streaming, refusal)
}

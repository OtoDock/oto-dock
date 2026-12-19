import type { DisplayMessage, MessageBlock } from '../../components/chat/types'
import { WIRE } from '../../api/wireEvents'

/** The card the page marked answered at its click, open again after the
 *  server refused the answer (another person's turn runs on the shared chat):
 *  the permission, plan review or question card with `requestId`, unanswered,
 *  with the server's sentence under it. The same array when no card has that
 *  id. */
export function reopenRefusedCard(
  messages: DisplayMessage[], requestId: string, refusal: string,
): DisplayMessage[] {
  const isIt = (b: MessageBlock) =>
    (b.type === 'permission' || b.type === WIRE.PLAN_REVIEW || b.type === WIRE.QUESTION)
    && 'requestId' in b && b.requestId === requestId
  if (!requestId || !messages.some((m) => m.blocks.some(isIt))) return messages
  return messages.map((msg) => {
    if (!msg.blocks.some(isIt)) return msg
    return {
      ...msg,
      blocks: msg.blocks.map((b): MessageBlock => {
        if (!isIt(b)) return b
        if (b.type === 'permission') return { ...b, resolved: false, approved: undefined, refusal }
        if (b.type === WIRE.PLAN_REVIEW) return { ...b, resolved: false, action: undefined, refusal }
        if (b.type === WIRE.QUESTION) return { ...b, answered: false, refusal }
        return b
      }),
    }
  })
}

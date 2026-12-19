/**
 * A card the page marked answered at its click opens again when the server
 * refuses the answer (another person's turn runs on the shared chat), with
 * the server's sentence under it, on that page and with no reload.
 */
import { describe, it, expect } from 'vitest'

import { reopenRefusedCard } from './cardRefused'
import type { DisplayMessage } from '../../components/chat/types'

const SAID = 'Maria is working in this chat. Only Maria can answer this.'

function turn(): DisplayMessage[] {
  return [{
    id: 'm1', role: 'assistant', createdAt: new Date().toISOString(),
    blocks: [
      { type: 'text', content: 'Writing the file.' },
      { type: 'permission', requestId: 'req-1', toolName: 'Write', toolInput: {}, resolved: true, approved: true },
      { type: 'plan_review', requestId: 'req-2', plan: 'p', toolInput: {}, resolved: true, action: 'approve' },
      { type: 'question', toolName: 'AskUserQuestion', toolInput: {}, requestId: 'req-3', answered: true },
    ],
  }]
}

describe('reopenRefusedCard', () => {
  it('opens the permission card again with why', () => {
    const [msg] = reopenRefusedCard(turn(), 'req-1', SAID)
    expect(msg.blocks[1]).toMatchObject({ resolved: false, approved: undefined, refusal: SAID })
    expect(msg.blocks[2]).toMatchObject({ resolved: true, action: 'approve' })
  })

  it('opens a plan review and a question the same way', () => {
    expect(reopenRefusedCard(turn(), 'req-2', SAID)[0].blocks[2])
      .toMatchObject({ resolved: false, action: undefined, refusal: SAID })
    expect(reopenRefusedCard(turn(), 'req-3', SAID)[0].blocks[3])
      .toMatchObject({ answered: false, refusal: SAID })
  })

  it('leaves the messages as they were for an id no card has', () => {
    const messages = turn()
    expect(reopenRefusedCard(messages, 'req-unknown', SAID)).toBe(messages)
    expect(reopenRefusedCard(messages, '', SAID)).toBe(messages)
  })
})

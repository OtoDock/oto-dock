/**
 * Whose turn runs on a shared chat reaches the store from the frames a page
 * gets when it opens the chat during another person's turn: the history
 * names the person, and the attach's own streaming status, which carries no
 * `turn_for`, leaves the line. The turn's end clears it.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act } from '@testing-library/react'
import { FakeWebSocket } from '../fakeWebSocket'
import { connectDashboardWs } from '../dashboardWsHarness'
import { useTurnHolderStore } from '@/store/turnHolderStore'
import { useChatStore } from '@/store/chatStore'

const MARIA = { sub: 'sub-maria', name: 'Maria', by: '' }

describe('useDashboardWs: whose turn runs on a shared chat', () => {
  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket as unknown as typeof WebSocket)
    useTurnHolderStore.setState({ byChat: {}, refusals: {} })
  })

  afterEach(() => {
    vi.unstubAllGlobals()
  })

  function frame(ws: FakeWebSocket, msg: Record<string, unknown>) {
    act(() => { ws.onmessage?.({ data: JSON.stringify(msg) }) })
  }

  it('keeps the person a history named through a streaming frame without one', () => {
    const { ws } = connectDashboardWs(() => ({ viewedChatId: 'c-shared' }))
    frame(ws, { type: 'chat_history', chat_id: 'c-shared', messages: [], turn_for: MARIA })
    frame(ws, { type: 'chat_status', chat_id: 'c-shared', status: 'streaming' })
    expect(useTurnHolderStore.getState().byChat['c-shared']).toEqual(MARIA)
    frame(ws, { type: 'chat_status', chat_id: 'c-shared', status: 'ready' })
    expect(useTurnHolderStore.getState().byChat['c-shared']).toBeUndefined()
  })

  it('clears the line on a streaming frame that says no turn holds the chat', () => {
    const { ws } = connectDashboardWs(() => ({ viewedChatId: 'c-shared' }))
    frame(ws, { type: 'chat_status', chat_id: 'c-shared', status: 'streaming', turn_for: MARIA })
    frame(ws, { type: 'chat_status', chat_id: 'c-shared', status: 'streaming', turn_for: null })
    expect(useTurnHolderStore.getState().byChat['c-shared']).toBeUndefined()
  })

  it('learns the line from a refused Stop and keeps the turn on screen', () => {
    const said = 'Maria is working in this chat. Only Maria or a manager of this agent can stop the agent.'
    const onError = vi.fn()
    const { ws } = connectDashboardWs(() => ({ viewedChatId: 'c-shared', onError }))
    act(() => { useChatStore.getState().setStreaming('c-shared') })
    frame(ws, { type: 'turn_refused', chat_id: 'c-shared', message: said, turn_for: MARIA })
    expect(useTurnHolderStore.getState().byChat['c-shared']).toEqual(MARIA)
    expect(useTurnHolderStore.getState().refusals['c-shared']).toBe(said)
    expect(onError).not.toHaveBeenCalled()
    expect(useChatStore.getState().byChat['c-shared']?.status).toBe('streaming')
  })

  it('learns the line from a refused send, which names its chat apart', () => {
    const { ws } = connectDashboardWs(() => ({ viewedChatId: 'c-shared' }))
    frame(ws, { type: 'error', message: 'Maria is working in this chat. Please wait until the agent has finished.',
                queue_id: 'q-1', turn_for: MARIA, turn_chat: 'c-shared' })
    expect(useTurnHolderStore.getState().byChat['c-shared']).toEqual(MARIA)
  })

  it('takes the person a turn start names, and a later history with none clears it', () => {
    const { ws } = connectDashboardWs(() => ({ viewedChatId: 'c-shared' }))
    frame(ws, { type: 'chat_status', chat_id: 'c-shared', status: 'streaming', turn_for: MARIA })
    expect(useTurnHolderStore.getState().byChat['c-shared']).toEqual(MARIA)
    frame(ws, { type: 'chat_history', chat_id: 'c-shared', messages: [] })
    expect(useTurnHolderStore.getState().byChat['c-shared']).toBeUndefined()
  })
})

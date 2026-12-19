/**
 * A restart during a cold send: after the reconnect the page reads the
 * active chats, which list every warmup still running. A warmup the list
 * does not show ends (its chat's warming dot, and the page's own when it
 * began on an earlier socket); one the list shows keeps going, and so does a
 * warmup begun on the socket that reads.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act } from '@testing-library/react'
import { connectDashboardWs } from '../dashboardWsHarness'
import { FakeWebSocket } from '../fakeWebSocket'
import { useChatStore } from '@/store/chatStore'
import { CHAT_PHASE } from '@/lib/status/chat'

const active = vi.hoisted(() => ({ rows: [] as Array<{ id: string; agent: string; title: string; status: string }> }))
vi.mock('@/api/chats', async (orig) => ({
  ...(await orig<typeof import('@/api/chats')>()),
  fetchActiveChats: vi.fn(async () => active.rows),
}))

function restart(old: FakeWebSocket) {
  act(() => { old.onclose?.({ code: 1012, reason: '' }) })
  act(() => { vi.advanceTimersByTime(1000) })
  const fresh = FakeWebSocket.instances[FakeWebSocket.instances.length - 1]
  act(() => { fresh.onopen?.() })
  return fresh
}

async function settle() {
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
}

describe('a warmup a restart lost', () => {
  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket as unknown as typeof WebSocket)
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    useChatStore.setState({ byChat: {} })
    active.rows = []
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('ends at the reconnect when the server lists no warmup for the chat', async () => {
    const onWarmupLost = vi.fn()
    const { hook, ws } = connectDashboardWs(() => ({ onWarmupLost }))
    act(() => { hook.result.current.warmup('agent-a', 'c1') })
    act(() => { useChatStore.getState().beginWarmup('c1', { agent: 'agent-a' } as never) })
    restart(ws)
    await settle()
    expect(onWarmupLost).toHaveBeenCalledTimes(1)
    expect(useChatStore.getState().byChat.c1?.status).not.toBe(CHAT_PHASE.WARMING)
  })

  it('keeps a warmup the server still lists', async () => {
    const onWarmupLost = vi.fn()
    const { hook, ws } = connectDashboardWs(() => ({ onWarmupLost }))
    act(() => { hook.result.current.warmup('agent-a', 'c1') })
    act(() => { useChatStore.getState().beginWarmup('c1', { agent: 'agent-a' } as never) })
    active.rows = [{ id: 'c1', agent: 'agent-a', title: '', status: CHAT_PHASE.WARMING }]
    restart(ws)
    await settle()
    expect(onWarmupLost).not.toHaveBeenCalled()
    expect(useChatStore.getState().byChat.c1?.status).toBe(CHAT_PHASE.WARMING)
  })

  it('keeps a warmup begun on the socket that reads', async () => {
    const onWarmupLost = vi.fn()
    const { hook, ws } = connectDashboardWs(() => ({ onWarmupLost }))
    restart(ws)
    act(() => { hook.result.current.warmup('agent-a') })
    await settle()
    expect(onWarmupLost).not.toHaveBeenCalled()
  })
})

/**
 * A turn on the viewed chat that this page neither drove nor attached to (a
 * phone call that ended before its view-only frame came, a terminal's turn):
 * no done reaches this socket, so the chat's ready reads its rows again. A
 * turn the page drove, or one it attached to, reads nothing more.
 */
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act } from '@testing-library/react'
import { FakeWebSocket } from '../fakeWebSocket'
import { connectDashboardWs } from '../dashboardWsHarness'

function resumes(ws: FakeWebSocket, chatId: string): number {
  return ws.sent.map((s) => JSON.parse(s)).filter((m) => m.type === 'resume_chat' && m.chat_id === chatId).length
}

function frame(ws: FakeWebSocket, msg: Record<string, unknown>) {
  act(() => { ws.onmessage?.({ data: JSON.stringify(msg) }) })
}

describe('a turn this page did not see', () => {
  beforeEach(() => {
    FakeWebSocket.instances = []
    vi.stubGlobal('WebSocket', FakeWebSocket as unknown as typeof WebSocket)
  })
  afterEach(() => { vi.unstubAllGlobals() })

  it('is read at its ready when the page could not attach', () => {
    let ptyLive = true
    const { hook, ws } = connectDashboardWs(() => ({ viewedChatId: 'c1', isViewedChatPtyLive: () => ptyLive }))
    act(() => { hook.result.current.resumeChat('c1') })
    frame(ws, { type: 'chat_history', chat_id: 'c1', messages: [], has_more: false })
    frame(ws, { type: 'chat_status', chat_id: 'c1', status: 'streaming' })
    expect(resumes(ws, 'c1')).toBe(1)
    ptyLive = false
    frame(ws, { type: 'chat_status', chat_id: 'c1', status: 'ready' })
    expect(resumes(ws, 'c1')).toBe(2)
    frame(ws, { type: 'chat_status', chat_id: 'c1', status: 'ready' })
    expect(resumes(ws, 'c1')).toBe(2)
  })

  it('reads nothing more for a turn the page drove', () => {
    const { hook, ws } = connectDashboardWs(() => ({ viewedChatId: 'c1' }))
    act(() => { hook.result.current.resumeChat('c1') })
    frame(ws, { type: 'chat_history', chat_id: 'c1', messages: [], has_more: false })
    act(() => { hook.result.current.sendMessage('hello', 'c1') })
    frame(ws, { type: 'chat_status', chat_id: 'c1', status: 'streaming' })
    frame(ws, { type: 'done', chat_id: 'c1' })
    frame(ws, { type: 'chat_status', chat_id: 'c1', status: 'ready' })
    expect(resumes(ws, 'c1')).toBe(1)
  })

  it('reads nothing more for a turn the page attached to', () => {
    const { hook, ws } = connectDashboardWs(() => ({ viewedChatId: 'c1' }))
    act(() => { hook.result.current.resumeChat('c1') })
    frame(ws, { type: 'chat_history', chat_id: 'c1', messages: [], has_more: false })
    frame(ws, { type: 'chat_status', chat_id: 'c1', status: 'streaming' })
    expect(resumes(ws, 'c1')).toBe(2)
    frame(ws, { type: 'chat_status', chat_id: 'c1', status: 'ready' })
    expect(resumes(ws, 'c1')).toBe(2)
  })
})

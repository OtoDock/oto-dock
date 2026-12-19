/**
 * An approved app button's note the running turn took (row 33), live: its
 * `app_action` frame carries `steered`, and its chip joins the running
 * turn's message with the turn's clock running on, where a note that waited
 * for the turn's end opens a chip turn of its own.
 */
import { describe, it, expect, vi } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useChatStream } from '@/hooks/useChatStream'

const handlers = vi.hoisted(() => ({} as Record<string, (msg: unknown) => void>))

const wsMock = vi.hoisted(() => ({
  streaming: true,
  connected: true,
  sendMessage: vi.fn(),
  sendPermission: vi.fn(),
  sendPlanReviewResponse: vi.fn(),
  sendQuestionResponse: vi.fn(),
  resumeChat: vi.fn(),
  implementPlan: vi.fn(),
  sendLocationResponse: vi.fn(),
  sendAppAction: vi.fn(),
  setStreaming: vi.fn(),
  subscribe: vi.fn((type: string, fn: (msg: unknown) => void) => {
    handlers[type] = fn
    return () => {}
  }),
}))

const captured = vi.hoisted(() => ({ cb: null as any }))

vi.mock('@/hooks/useDashboardWs', () => ({
  useDashboardWs: (cb: any) => {
    captured.cb = cb
    return wsMock
  },
}))

const NOTE = { type: 'app_action', chat_id: 'chat-1', app_id: 'a1', slug: 'brief', title: 'Brief', action_id: 'ask', label: 'Ask', prompt: 'Analyze May for me' }

function renderStream() {
  return renderHook(() =>
    useChatStream({ agents: [], initialChatId: 'chat-1', queue: { addQueued: vi.fn(), clearQueued: vi.fn() } }),
  )
}

describe("an app's note, live", () => {
  it('a steered note joins the running turn', () => {
    const { result } = renderStream()
    act(() => captured.cb.onText('Reading the brief.'))
    const before = result.current.messages.length
    act(() => handlers.app_action({ ...NOTE, steered: true }))
    expect(result.current.messages.length).toBe(before)
    const last = result.current.messages[result.current.messages.length - 1]
    expect(last.role).toBe('assistant')
    expect(last.blocks.map((b) => b.type)).toEqual(['text', 'app_action'])
  })

  it('a note delivered at the turn boundary opens a chip turn of its own', () => {
    const { result } = renderStream()
    act(() => captured.cb.onText('Reading the brief.'))
    const before = result.current.messages.length
    act(() => handlers.app_action(NOTE))
    expect(result.current.messages.length).toBe(before + 2)
    expect(result.current.messages[before].blocks.map((b) => b.type)).toEqual(['app_action'])
  })

  it("a press's ack waits 90 seconds, and a steered one reads as sent with no chip turn of its own", async () => {
    vi.useFakeTimers()
    try {
      const { result } = renderStream()
      act(() => captured.cb.onText('Reading the brief.'))
      const before = result.current.messages.length
      let answer: { status: string } | null = null
      act(() => {
        void result.current.sendAppAction({ id: 'a1', slug: 'brief', title: 'Brief' }, 'ask', 'Ask', 'Analyze May for me', { month: 'May' })
          .then((r) => { answer = r })
      })
      await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
      expect(answer).toBeNull()
      await act(async () => {
        handlers.app_action_ack({ type: 'app_action_ack', app_id: 'a1', action_id: 'ask', status: 'steered' })
        await vi.runOnlyPendingTimersAsync()
      })
      expect(answer).toEqual({ status: 'sent', reason: undefined })
      expect(result.current.messages.length).toBe(before)
    } finally {
      vi.useRealTimers()
    }
  })
})

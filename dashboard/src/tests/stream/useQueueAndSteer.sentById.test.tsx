/**
 * `queue_sent` finds the page's own sent bubble by its queue id: a waiting
 * message with the same words as a fresh send keeps its own bubble.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useChatStream } from '@/hooks/useChatStream'
import { useChatStore } from '@/store/chatStore'

const wsMock = vi.hoisted(() => ({
  streaming: false,
  sendMessage: vi.fn(),
  sendPermission: vi.fn(),
  sendPlanReviewResponse: vi.fn(),
  sendQuestionResponse: vi.fn(),
  resumeChat: vi.fn(),
  implementPlan: vi.fn(),
  sendLocationResponse: vi.fn(),
  subscribe: vi.fn(() => () => {}),
}))

const captured = vi.hoisted(() => ({ cb: null as any }))

vi.mock('@/hooks/useDashboardWs', () => ({
  useDashboardWs: (cb: any) => {
    captured.cb = cb
    return wsMock
  },
}))

function renderStream() {
  return renderHook(() =>
    useChatStream({
      agents: [],
      initialChatId: 'chat-1',
      queue: { addQueued: vi.fn(), clearQueued: vi.fn() },
    }),
  )
}

const texts = (msgs: { role: string; blocks: Array<{ type: string; content?: string }> }[]) =>
  msgs.filter((m) => m.role === 'user').map((m) => m.blocks.find((b) => b.type === 'text')?.content)

describe('the sent bubble by its queue id', () => {
  beforeEach(() => {
    useChatStore.getState().clear('chat-1')
  })

  it('a waiting "yes" drained ahead of a fresh "yes" draws its own bubble first', () => {
    const { result } = renderStream()
    act(() => result.current.handleSendMessage('yes'))
    result.current.sentWithBubbleRef.current = 'yes'
    result.current.sentWithBubbleIdRef.current = 'q-new'
    act(() => captured.cb.onQueueSent({ type: 'queue_sent', chat_id: 'chat-1', queue_ids: ['q-old'], message_ids: [4], text: 'yes' }))
    expect(texts(result.current.messages)).toEqual(['yes', 'yes'])
  })

  it('the queue_sent of the sent message itself adds no second bubble', () => {
    const { result } = renderStream()
    act(() => result.current.handleSendMessage('yes'))
    result.current.sentWithBubbleRef.current = 'yes'
    result.current.sentWithBubbleIdRef.current = 'q-new'
    act(() => captured.cb.onQueueSent({ type: 'queue_sent', chat_id: 'chat-1', queue_ids: ['q-new'], message_ids: [5], text: 'yes' }))
    expect(texts(result.current.messages)).toEqual(['yes'])
    expect(result.current.sentWithBubbleIdRef.current).toBeNull()
  })
})

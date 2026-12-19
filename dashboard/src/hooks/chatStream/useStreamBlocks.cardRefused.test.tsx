/**
 * A card answer the server refused (another person's turn runs on the
 * shared chat) arrives as `card_refused`: the card the page marked answered
 * at the click opens again on that page with the sentence under it, and the
 * composer waits on it again. A frame for an id no card has changes nothing.
 */
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useChatStream } from '@/hooks/useChatStream'
import { useChatStore } from '@/store/chatStore'
import { useTurnHolderStore } from '@/store/turnHolderStore'

const wsMock = vi.hoisted(() => ({
  streaming: true,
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

const SAID = 'Maria is working in this chat. Only Maria can answer this.'

function renderStream() {
  return renderHook(() =>
    useChatStream({
      agents: [],
      initialChatId: 'chat-1',
      queue: { addQueued: vi.fn(), clearQueued: vi.fn() },
    }),
  )
}

function cards(result: { current: ReturnType<typeof useChatStream> }) {
  return result.current.messages.flatMap((m) => m.blocks).filter((b: any) => b.type === 'permission') as any[]
}

describe('a refused card answer', () => {
  beforeEach(() => {
    useChatStore.getState().clear('chat-1')
  })

  it('opens the card again with the sentence, with no reload', () => {
    useChatStore.getState().setStreaming('chat-1')
    const { result } = renderStream()
    act(() => captured.cb.onPermissionPrompt({ request_id: 'req-a', tool_name: 'Write', tool_input: {} }))
    act(() => result.current.handlePermissionRespond('req-a', true))
    expect(cards(result)).toEqual([expect.objectContaining({ resolved: true, approved: true })])
    expect(result.current.permissionPending).toBe(false)

    act(() => captured.cb.onCardRefused({ chat_id: 'chat-1', request_id: 'req-a', message: SAID }))
    expect(cards(result)).toEqual([
      expect.objectContaining({ requestId: 'req-a', resolved: false, approved: undefined, refusal: SAID }),
    ])
    expect(result.current.permissionPending).toBe(true)
  })

  it('leaves the cards as they are for an id no card has, and says why in place of the line', () => {
    useTurnHolderStore.setState({ byChat: {}, refusals: {} })
    const { result } = renderStream()
    act(() => captured.cb.onPermissionPrompt({ request_id: 'req-a', tool_name: 'Write', tool_input: {} }))
    act(() => result.current.handlePermissionRespond('req-a', false))
    act(() => captured.cb.onCardRefused({ chat_id: 'chat-1', request_id: 'req-location', message: SAID }))
    expect(cards(result)).toEqual([expect.objectContaining({ resolved: true, approved: false })])
    expect(result.current.permissionPending).toBe(false)
    expect(useTurnHolderStore.getState().refusals['chat-1']).toBe(SAID)
  })

  it('loses its sentence once its own person answers it on another page', () => {
    useChatStore.getState().setStreaming('chat-1')
    const { result } = renderStream()
    act(() => captured.cb.onPermissionPrompt({ request_id: 'req-a', tool_name: 'Write', tool_input: {} }))
    act(() => result.current.handlePermissionRespond('req-a', true))
    act(() => captured.cb.onCardRefused({ chat_id: 'chat-1', request_id: 'req-a', message: SAID }))
    act(() => captured.cb.onPermissionResolved({ chat_id: 'chat-1', request_id: 'req-a', approved: true }))
    expect(cards(result)).toEqual([
      expect.objectContaining({ requestId: 'req-a', resolved: true, approved: true, refusal: undefined }),
    ])
  })
})

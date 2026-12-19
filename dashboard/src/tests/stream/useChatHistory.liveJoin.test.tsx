// A turn's live part and the rows the history ends with draw one reply: a
// reconnect mid-review fills the review's nudge-only bubble (the ids a reload
// draws), the saved part keeps no footer of its own above the live part, and
// the rich view's nudge merges the newest page into the rows the view holds.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, act, render, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useRef } from 'react'
import ChatMessages from '@/components/chat/ChatMessages'
import { useChatStream } from '@/hooks/useChatStream'
import { useChatMessages } from '@/hooks/useChatMessages'
import { dbMessagesToDisplay } from '@/lib/messageBlocks'
import { LIVE_BLOCK } from '@/api/wireEvents'
import type { DisplayMessage } from '@/components/chat/types'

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
  useDashboardWs: (cb: any) => { captured.cb = cb; return wsMock },
}))
const older = vi.hoisted(() => ({ fetch: vi.fn() }))
vi.mock('@/api/chats', async (orig) => ({
  ...(await orig<typeof import('@/api/chats')>()),
  fetchOlderMessages: older.fetch,
}))

let nextId = 1
beforeEach(() => { nextId = 1 })
function row(role: string, content: string, eventType = '', eventData: object | null = null, id = nextId++) {
  return {
    id,
    role,
    content,
    event_type: eventType,
    event_data: eventData ? JSON.stringify(eventData) : '',
    created_at: '2026-10-22T03:20:00+00:00',
  }
}
const nudgeRow = (kind: 'bg_command_nudge' | 'bg_nudge', count: number) =>
  row('event', '', kind, { count, labels: ['b1 — a build'] })
const metadataRow = () => row('event', '', 'metadata', { type: 'metadata', cost_usd: 0, duration_ms: 5 })
const toolRow = (id: string) => row('event', '', 'tool', { type: 'tool', name: 'Bash', tool_id: id, summary: '' })
const liveTool = { type: LIVE_BLOCK.TOOL, name: 'Bash', tool_id: 't5', active: true }

class ObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

// The copy buttons each agent bubble's footer draws while the turn runs (a
// person's bubble has its own, which is no footer), by message id.
function footers(messages: DisplayMessage[]): Record<string, number> {
  vi.stubGlobal('ResizeObserver', ObserverStub)
  vi.stubGlobal('IntersectionObserver', ObserverStub)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(
    <QueryClientProvider client={qc}>
      <ChatMessages messages={messages} agentName="a" agentDisplayName="Agent A" onPermissionRespond={() => {}} streaming />
    </QueryClientProvider>,
  )
  const counts: Record<string, number> = {}
  for (const m of messages) {
    if (m.role !== 'assistant') continue
    const bubble = view.container.querySelector<HTMLElement>(`[data-msg-id="${m.id}"]`)
    counts[m.id] = bubble ? within(bubble).queryAllByTitle('Copy message').length : 0
  }
  view.unmount()
  vi.unstubAllGlobals()
  return counts
}

function renderStream() {
  return renderHook(() => useChatStream({
    agents: [], initialChatId: 'chat-1', queue: { addQueued: vi.fn(), clearQueued: vi.fn() },
  }))
}

describe("a turn's live part below its saved part", () => {
  it('a reconnect mid-review fills the nudge-only bubble: the ids a reload draws', () => {
    const { result } = renderStream()
    const rows = [row('user', 'build it'), row('assistant', 'Started.'), metadataRow(), nudgeRow('bg_command_nudge', 1)]
    act(() => captured.cb.onChatHistory({
      type: 'chat_history', chat_id: 'chat-1', has_more: false, live_pending: true, messages: rows,
    }))
    act(() => captured.cb.onLiveState({ type: 'live_state', chat_id: 'chat-1', streaming: true, live_blocks: [liveTool] }))
    const reload = dbMessagesToDisplay([...rows, toolRow('t5')], [])
    expect(result.current.messages.map((m) => m.id)).toEqual(reload.map((m) => m.id))
    const review = result.current.messages[result.current.messages.length - 1]
    expect(review.blocks.map((b) => b.type)).toEqual(['system', 'tool'])
    expect(result.current.currentMsgRef.current?.id).toBe(review.id)
  })

  it('draws one footer for the saved part and the live part it goes on from', () => {
    const { result } = renderStream()
    act(() => captured.cb.onChatHistory({
      type: 'chat_history', chat_id: 'chat-1', has_more: false, live_pending: true,
      messages: [row('user', 'build it'), row('assistant', 'Building.'), toolRow('t4')],
    }))
    act(() => captured.cb.onLiveState({
      type: 'live_state', chat_id: 'chat-1', streaming: true,
      live_blocks: [{ type: LIVE_BLOCK.TEXT, content: 'Now the tests.' }],
    }))
    const [saved, live] = result.current.messages.filter((m) => m.role === 'assistant')
    expect(live.continuation).toBe(true)
    expect(footers(result.current.messages)).toEqual({ [saved.id]: 0, [live.id]: 1 })
  })
})

describe("the rich view's nudge", () => {
  function renderMessages() {
    return renderHook(() => {
      const speaker = useRef(null)
      const chat = useRef<string | null>('chat-1')
      return useChatMessages({ agents: [], meetingSpeakerRef: speaker, chatIdRef: chat })
    })
  }
  const textsOf = (msgs: DisplayMessage[]) =>
    msgs.flatMap((m) => m.blocks.filter((b) => b.type === 'text').map((b: any) => b.content))

  it('merges the newest page into the rows held: the older page stays', async () => {
    const { result } = renderMessages()
    act(() => result.current.seedDbHistory([row('user', 'three', '', null, 30), row('assistant', 'four', '', null, 40)], true))
    older.fetch.mockResolvedValueOnce({ messages: [row('user', 'one', '', null, 10), row('assistant', 'two', '', null, 20)], has_more: false })
    await act(async () => { await result.current.loadOlder() })
    act(() => result.current.seedDbHistory([
      row('user', 'three', '', null, 30), row('assistant', 'four', '', null, 40), row('assistant', 'five', '', null, 50),
    ], true, true))
    expect(textsOf(result.current.messages)).toEqual(['one', 'two', 'three', 'four', 'five'])
    expect(result.current.hasMoreOlder).toBe(false)
  })

  it('a page past the rows held seeds the window again', () => {
    const { result } = renderMessages()
    act(() => result.current.seedDbHistory([row('user', 'three', '', null, 30)], true))
    act(() => result.current.seedDbHistory([row('assistant', 'nine', '', null, 90)], true, true))
    expect(textsOf(result.current.messages)).toEqual(['nine'])
  })
})

// A step that ended in an error carries the flag the step line draws as a red
// mark: from the live result frame, and from a reconnect's live state.
import { describe, it, expect, vi } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useChatStream } from '@/hooks/useChatStream'
import { LIVE_BLOCK } from '@/api/wireEvents'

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

function renderStream() {
  return renderHook(() => useChatStream({
    agents: [], initialChatId: 'chat-1', queue: { addQueued: vi.fn(), clearQueued: vi.fn() },
  }))
}

const tools = (result: any) => result.current.messages.flatMap((m: any) => m.blocks.filter((b: any) => b.type === 'tool'))

describe('a step that ended in an error', () => {
  it('takes the flag from its live result, and a fine step takes none', () => {
    const { result } = renderStream()
    act(() => captured.cb.onToolStart({ name: 'Bash', tool_id: 't1', summary: 'make' }))
    act(() => captured.cb.onToolResult({ tool_name: 'Bash', tool_use_id: 't1', summary: 'exit 2', result_content: 'boom', is_error: true }))
    act(() => captured.cb.onToolEnd({ name: 'Bash', tool_id: 't1' }))
    act(() => captured.cb.onToolStart({ name: 'Read', tool_id: 't2', summary: 'a.txt' }))
    act(() => captured.cb.onToolResult({ tool_name: 'Read', tool_use_id: 't2', summary: '3 lines', result_content: 'abc' }))
    act(() => captured.cb.onToolEnd({ name: 'Read', tool_id: 't2' }))
    const [failed, fine] = tools(result)
    expect(failed).toMatchObject({ status: 'done', isError: true })
    expect(fine.isError).toBeUndefined()
  })

  it('lands on its own step when several of one tool are open', () => {
    const { result } = renderStream()
    for (const id of ['t1', 't2']) act(() => captured.cb.onToolStart({ name: 'Bash', tool_id: id, summary: '' }))
    act(() => captured.cb.onToolResult({ tool_name: 'Bash', tool_use_id: 't1', summary: 'exit 2', result_content: 'boom', is_error: true }))
    act(() => captured.cb.onToolResult({ tool_name: 'Bash', tool_use_id: 't2', summary: '1 line', result_content: 'fine', is_error: false }))
    const [failed, fine] = tools(result)
    expect(failed).toMatchObject({ toolId: 't1', isError: true, toolResult: 'boom', resultSummary: 'exit 2' })
    expect(fine).toMatchObject({ toolId: 't2', toolResult: 'fine', resultSummary: '1 line' })
    expect(fine.isError).toBeUndefined()
  })

  it('reaches a step that was done on the page before its tool ran', () => {
    const { result } = renderStream()
    act(() => captured.cb.onToolStart({ name: 'Bash', tool_id: 't1', summary: '' }))
    act(() => captured.cb.onToolEnd({ name: 'Bash', tool_id: 't1' }))
    act(() => captured.cb.onToolStart({ name: 'Read', tool_id: 't2', summary: '' }))
    act(() => captured.cb.onToolResult({ tool_name: 'Bash', tool_use_id: 't1', summary: 'exit 2', result_content: 'boom', is_error: true }))
    const [failed, open] = tools(result)
    expect(failed).toMatchObject({ status: 'done', isError: true, toolResult: 'boom', resultSummary: 'exit 2' })
    expect(open).toMatchObject({ status: 'running' })
    expect(open.isError).toBeUndefined()
    expect(open.toolResult).toBeUndefined()
  })

  it('is marked by its flag, and never by a word of its line or its output', () => {
    const { result } = renderStream()
    for (const id of ['t1', 't2']) act(() => captured.cb.onToolStart({ name: 'Bash', tool_id: id, summary: '' }))
    act(() => captured.cb.onToolResult({ tool_name: 'Bash', tool_use_id: 't1', summary: '1 line', result_content: 'done', is_error: true }))
    act(() => captured.cb.onToolResult({ tool_name: 'Bash', tool_use_id: 't2', summary: 'error: exit 2', result_content: 'Error: failed', is_error: false }))
    const [failed, fine] = tools(result)
    expect(failed).toMatchObject({ toolId: 't1', isError: true, resultSummary: '1 line', toolResult: 'done' })
    expect(fine).toMatchObject({ toolId: 't2', resultSummary: 'error: exit 2', toolResult: 'Error: failed' })
    expect(fine.isError).toBeUndefined()
  })

  it('a result whose step is not on the page marks no other step', () => {
    const { result } = renderStream()
    act(() => captured.cb.onToolStart({ name: 'Bash', tool_id: 't2', summary: '' }))
    act(() => captured.cb.onToolResult({ tool_name: 'Bash', tool_use_id: 't1', summary: 'exit 2', result_content: 'boom', is_error: true }))
    expect(tools(result)[0].isError).toBeUndefined()
    expect(tools(result)[0].toolResult).toBeUndefined()
  })

  it('a result with no id goes to the running step of its name', () => {
    const { result } = renderStream()
    act(() => captured.cb.onToolStart({ name: 'Bash', tool_id: 't1', summary: '' }))
    act(() => captured.cb.onToolResult({ tool_name: 'Bash', summary: 'exit 2', result_content: 'boom', is_error: true }))
    expect(tools(result)[0]).toMatchObject({ isError: true, toolResult: 'boom' })
  })

  it("keeps the flag through a reconnect's live state", () => {
    const { result } = renderStream()
    act(() => captured.cb.onLiveState({
      type: 'live_state', chat_id: 'chat-1', streaming: true,
      live_blocks: [{ type: LIVE_BLOCK.TOOL, name: 'Bash', tool_id: 't1', active: false, is_error: true }],
    }))
    expect(tools(result)[0]).toMatchObject({ status: 'done', isError: true })
  })
})

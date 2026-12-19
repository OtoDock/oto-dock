// A gallery, a player or a failure takes away the newest placeholder of its
// kind, as the server does in the turn it saves, so a reload draws the same.
import { describe, it, expect, vi } from 'vitest'
import { renderHook, act } from '@testing-library/react'
import { useChatStream } from '@/hooks/useChatStream'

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

const kinds = (result: any) => result.current.messages.flatMap((m: any) => m.blocks.map((b: any) => b.type))
const prompts = (result: any) => result.current.messages.flatMap((m: any) => m.blocks)
  .filter((b: any) => b.type === 'image_generating').map((b: any) => b.promptPreview)

describe('a placeholder its artifact replaces', () => {
  it('goes newest first: a gallery and a failed picture each take one', () => {
    const { result } = renderStream()
    act(() => captured.cb.onImageGenerating({ prompt_preview: 'first', model: 'm' }))
    act(() => captured.cb.onImageGenerating({ prompt_preview: 'second', model: 'm' }))
    act(() => captured.cb.onImageGenerating({ prompt_preview: 'third', model: 'm' }))
    act(() => captured.cb.onImages({ images: [{ url: 'https://example.com/a.png' }] }))
    expect(prompts(result)).toEqual(['first', 'second'])
    act(() => captured.cb.onImageGenFailed({}))
    expect(prompts(result)).toEqual(['first'])
    expect(kinds(result)).toEqual(['image_generating', 'images'])
  })

  it('takes the newest transcode skeleton when its player or its failure arrives', () => {
    const { result } = renderStream()
    act(() => captured.cb.onMediaProcessing({ media_kind: 'video', caption: 'one' }))
    act(() => captured.cb.onMediaProcessing({ media_kind: 'video', caption: 'two' }))
    act(() => captured.cb.onMediaFailed({ error: 'no codec' }))
    const left = result.current.messages.flatMap((m: any) => m.blocks).filter((b: any) => b.type === 'media_processing')
    expect(left.map((b: any) => b.caption)).toEqual(['one'])
  })
})

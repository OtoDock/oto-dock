import { describe, it, expect, vi, afterEach } from 'vitest'
import { renderHook, act } from '@testing-library/react'

import { CODEX_BUILD_PROMPT, CODEX_PICK_WAIT_MS, useCodexImplement } from '@/pages/agent/chat/useCodexImplement'
import { modeAnswered } from '@/pages/agent/chat/useAgentChatStream'

// ─── A Codex plan card's "Implement" is one press of two steps: a mode pick,
//     then the build message. The message goes once the server took the pick,
//     so a pick it warns about (another person's background work that its
//     close would end) is the whole press, and the warning's second step is
//     the person's next press. ───────────────────────────────────────────────

function setup(chatId: string | null = 'c1', mode = 'plan') {
  const handleModeChange = vi.fn()
  const sendFromChat = vi.fn()
  const hook = renderHook(
    ({ chatId: c }) => useCodexImplement({ chatId: c, mode, handleModeChange, sendFromChat }),
    { initialProps: { chatId } },
  )
  return { hook, handleModeChange, sendFromChat }
}

afterEach(() => { vi.useRealTimers() })

describe('useCodexImplement', () => {
  it('sends the build message once the pick was taken', () => {
    const { hook, handleModeChange, sendFromChat } = setup()
    act(() => { hook.result.current.implement('auto') })
    expect(handleModeChange).toHaveBeenCalledWith('auto')
    expect(sendFromChat).not.toHaveBeenCalled()
    act(() => { hook.result.current.pickAnswered() })
    expect(sendFromChat).toHaveBeenCalledWith(CODEX_BUILD_PROMPT)
  })

  it('sends nothing when the pick is answered with a warning, and the next press goes on', () => {
    const { hook, sendFromChat } = setup()
    act(() => { hook.result.current.implement('auto') })
    act(() => { hook.result.current.pickAnswered('Ana is working in this chat. Pick it again to stop that work and go on.') })
    expect(sendFromChat).not.toHaveBeenCalled()
    act(() => { hook.result.current.pickAnswered() })          // a later pick's answer is not this press's
    expect(sendFromChat).not.toHaveBeenCalled()
    act(() => { hook.result.current.implement('auto') })
    act(() => { hook.result.current.pickAnswered() })
    expect(sendFromChat).toHaveBeenCalledTimes(1)
  })

  it('sends at once when the chat already runs in the mode', () => {
    const { hook, handleModeChange, sendFromChat } = setup('c1', 'auto')
    act(() => { hook.result.current.implement('auto') })
    expect(handleModeChange).not.toHaveBeenCalled()
    expect(sendFromChat).toHaveBeenCalledWith(CODEX_BUILD_PROMPT)
  })

  it('an answer for another chat or one that came too late sends nothing', () => {
    const { hook, sendFromChat } = setup()
    act(() => { hook.result.current.implement('auto') })
    hook.rerender({ chatId: 'c2' })
    act(() => { hook.result.current.pickAnswered() })
    expect(sendFromChat).not.toHaveBeenCalled()

    vi.useFakeTimers()
    act(() => { hook.result.current.implement('auto') })
    vi.advanceTimersByTime(CODEX_PICK_WAIT_MS)
    act(() => { hook.result.current.pickAnswered() })
    expect(sendFromChat).not.toHaveBeenCalled()
  })
})


describe('the stream reaches the Implement', () => {
  it("the page's latest values carry the hook's answer", () => {
    const latestRef = { current: {} as { codexPickAnswered?: (refusal?: string) => void } }
    const hook = renderHook(() => useCodexImplement({
      chatId: 'c1', mode: 'plan', handleModeChange: vi.fn(), sendFromChat: vi.fn(), latestRef,
    }))
    expect(latestRef.current.codexPickAnswered).toBe(hook.result.current.pickAnswered)
  })

  it("the stream's answer to a pick goes to it, with its refusal", () => {
    const codexPickAnswered = vi.fn()
    const interactive = { modeAnswered: vi.fn() }
    modeAnswered({ interactive, codexPickAnswered } as never, 'Ana is working in this chat.')
    expect(interactive.modeAnswered).toHaveBeenCalled()
    expect(codexPickAnswered).toHaveBeenCalledWith('Ana is working in this chat.')
  })
})

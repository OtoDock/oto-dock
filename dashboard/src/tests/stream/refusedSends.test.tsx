/**
 * A send the server refused before any turn (a full disk, the same sentence
 * at every door) reads its reason on the page: a new chat's first message
 * and a message into an idle chat swap their bubble for the card (its
 * heading and the reason) and their text is back in the composer, a plan's
 * Implement is offered again with its card, and a queued message refused at
 * its turn keeps the reason on its undelivered card.
 */
import { describe, it, expect, vi } from 'vitest'
import { render, renderHook, act, screen } from '@testing-library/react'
import { useChatStream } from '@/hooks/useChatStream'
import SystemEvent from '@/components/chat/SystemEvent'
import { SYSTEM_SUBTYPE, UNDELIVERED_REASON } from '@/api/wireEvents'
import { eventToBlock } from '@/lib/messageBlocks'

const DISK = "The server's disk is almost full, so new work cannot start now."

const wsMock = vi.hoisted(() => ({
  streaming: false, sendMessage: vi.fn(), sendPermission: vi.fn(), sendPlanReviewResponse: vi.fn(),
  sendQuestionResponse: vi.fn(), resumeChat: vi.fn(), implementPlan: vi.fn(), sendLocationResponse: vi.fn(),
  subscribe: vi.fn(() => () => {}),
}))
const captured = vi.hoisted(() => ({ cb: null as any }))
vi.mock('@/hooks/useDashboardWs', () => ({ useDashboardWs: (cb: any) => { captured.cb = cb; return wsMock } }))

function stream(initialChatId: string | null, isWarmingUp: boolean) {
  const onWarmupReset = vi.fn()
  const hook = renderHook(() => useChatStream({ agents: [], initialChatId, isWarmingUp, onWarmupReset,
    queue: { addQueued: vi.fn(), clearQueued: vi.fn() } }))
  // The page's own send: its bubble, the empty placeholder, its queue id.
  act(() => {
    hook.result.current.setMessages([
      { id: 'u1', role: 'user', blocks: [{ type: 'text', content: 'hello' }], createdAt: '' },
      { id: 'a1', role: 'assistant', blocks: [], createdAt: '' }])
    hook.result.current.sentWithBubbleIdRef.current = 'q-own'
  })
  return { hook, onWarmupReset }
}

const cardOf = (messages: any[]) => messages.flatMap((m) => m.blocks).filter((b: any) => b.subtype === SYSTEM_SUBTYPE.QUEUE_REFUSED)

describe('a send refused before any turn', () => {
  it("a new chat's first message: the chat stops getting ready and the card replaces the bubble", () => {
    const { hook, onWarmupReset } = stream(null, true)
    act(() => captured.cb.onError(DISK, undefined, { queueId: 'q-own', returned: true }))
    expect(hook.result.current.messages.map((m) => m.role)).toEqual(['assistant'])
    expect(cardOf(hook.result.current.messages)).toEqual([
      { type: 'system', subtype: SYSTEM_SUBTYPE.QUEUE_REFUSED, message: DISK, returned: true }])
    expect(onWarmupReset).toHaveBeenCalledTimes(1)
    expect(hook.result.current.sentWithBubbleIdRef.current).toBeNull()
  })

  it('a message into an existing chat: the bubble goes, its text is back, the card says why', () => {
    const { hook, onWarmupReset } = stream('chat-1', false)
    act(() => captured.cb.onError(DISK, undefined, { queueId: 'q-own', chatId: 'chat-1', returned: true }))
    expect(hook.result.current.messages.map((m) => m.role)).toEqual(['assistant'])
    expect(cardOf(hook.result.current.messages)[0].message).toBe(DISK)
    expect(onWarmupReset).not.toHaveBeenCalled()
  })

  it("another send's refusal leaves this page's bubble and warmup alone", () => {
    const { hook, onWarmupReset } = stream('chat-1', true)
    act(() => captured.cb.onError(DISK, undefined, { queueId: 'q-other', chatId: 'chat-1', returned: true }))
    expect(hook.result.current.messages[0].role).toBe('user')
    expect(cardOf(hook.result.current.messages)).toHaveLength(1)
    expect(onWarmupReset).not.toHaveBeenCalled()
  })

  it("a plan's Implement: the plan is offered again and the card says why", () => {
    const { hook } = stream('chat-1', false)
    act(() => {
      hook.result.current.setSessionPlans([{ filename: 'plan.md', content: 'x', status: 'implemented' } as any])
      captured.cb.onPlanRefused('plan.md', DISK)
    })
    expect(hook.result.current.sessionPlans[0].status).toBe('pending')
    expect(cardOf(hook.result.current.messages)).toEqual([
      { type: 'system', subtype: SYSTEM_SUBTYPE.QUEUE_REFUSED, message: DISK, plan: true }])
  })
})

describe('the cards read the reason', () => {
  it('a refused message says it was not sent and why, and no more', () => {
    const { container } = render(<SystemEvent subtype={SYSTEM_SUBTYPE.QUEUE_REFUSED} message={DISK} returned />)
    expect(screen.getByText('This message was not sent')).toBeTruthy()
    expect(screen.getByText(DISK)).toBeTruthy()
    expect(container.textContent).toBe(`This message was not sent${DISK}`)
  })

  it('a refused message the page could not hand back asks to be typed again', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.QUEUE_REFUSED} message={DISK} />)
    expect(screen.getByText('Type it again.')).toBeTruthy()
  })

  it("a refused Implement says the plan was not started, and why", () => {
    const { container } = render(<SystemEvent subtype={SYSTEM_SUBTYPE.QUEUE_REFUSED} message={DISK} plan />)
    expect(screen.getByText('The plan was not started')).toBeTruthy()
    expect(container.textContent).toBe(`The plan was not started${DISK}`)
  })

  it("a queued message refused at its turn keeps the refusal's sentence on its card", () => {
    const block = eventToBlock({ type: 'system', subtype: SYSTEM_SUBTYPE.UNDELIVERED_INPUT,
                                 reason: UNDELIVERED_REASON.QUEUED, message: 'later', why: DISK } as any)
    expect(block).toMatchObject({ why: DISK })
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT} reason={UNDELIVERED_REASON.QUEUED}
                        message="later" why={DISK} />)
    expect(screen.getByText(`${DISK} Copy it and send it again.`)).toBeTruthy()
    expect(screen.queryByText(/The agent did not get it/)).toBeNull()
  })
})

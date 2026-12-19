import { describe, it, expect, vi } from 'vitest'
import { useCallback, useState, type ReactNode } from 'react'
import { act, render, renderHook } from '@testing-library/react'
import { MemoryRouter, useLocation, useNavigate } from 'react-router-dom'

import { useAppSendPrompt, usePendingAppAction } from '@/pages/agent/chat/useOverlayPanels'
import { onAppToast, type AppToast } from '@/lib/appToasts'

const route = vi.hoisted(() => ({
  answer: { ok: true, where: 'new' } as
    | { ok: true; where: 'new' | 'item' | 'own' | 'none'; chatId?: string }
    | { ok: false; ack: { status: string; reason?: string } },
  asked: 0,
}))
vi.mock('@/components/apps/appPress', async (real) => ({
  ...(await real<typeof import('@/components/apps/appPress')>()),
  askPressRoute: vi.fn(async () => { route.asked += 1; return route.answer }),
  dropMadeChat: vi.fn(async () => {}),
}))

// ─── A send_prompt pressed on the full-screen app page arrives on the agent's
//     home in router state. The page's first render has no open socket yet:
//     delivering then sent on a closed socket, the action was refused, and the
//     new chat stayed empty. It waits for the socket, and delivers once. ─────

const pending = {
  app: { id: 'app-1', slug: 'board', title: 'Board' },
  action: { id: 'go', label: 'Go', prompt: 'do it' },
  args: { n: 1 },
}

function wrapper({ children }: { children: ReactNode }) {
  return (
    <MemoryRouter initialEntries={[{ pathname: '/chat/dev', state: { pendingAppAction: pending } }]}>
      {children}
    </MemoryRouter>
  )
}

describe('usePendingAppAction', () => {
  it('waits for the socket, then delivers the action once', () => {
    const send = vi.fn(async () => ({ status: 'sent' }))
    const hook = renderHook(
      ({ connected, chatId }: { connected: boolean; chatId: string | null }) =>
        usePendingAppAction({ chatId, agentName: 'dev', connected, handleAppSendPrompt: send }),
      { wrapper, initialProps: { connected: false, chatId: null } },
    )
    expect(send).not.toHaveBeenCalled()
    hook.rerender({ connected: true, chatId: null })
    expect(send).toHaveBeenCalledTimes(1)
    expect(send).toHaveBeenCalledWith(pending.app, pending.action, pending.args, undefined)
    hook.rerender({ connected: false, chatId: null })
    hook.rerender({ connected: true, chatId: null })
    expect(send).toHaveBeenCalledTimes(1)
  })

  it('delivers a second press too: the guard is the press, not the page', () => {
    // The chat page is not remounted between a chat and the agent's home,
    // so a guard of "once per page" lost every press after the first.
    const send = vi.fn(async () => ({ status: 'sent' }))
    let go: (state: object) => void = () => {}
    function Nav({ children }: { children: ReactNode }) {
      const navigate = useNavigate()
      go = (state) => navigate('/chat/dev', { state })
      return <>{children}</>
    }
    const first = { pendingAppAction: { ...pending, key: 'press-1' } }
    renderHook(
      () => usePendingAppAction({ chatId: null, agentName: 'dev', connected: true, handleAppSendPrompt: send }),
      {
        wrapper: ({ children }: { children: ReactNode }) => (
          <MemoryRouter initialEntries={[{ pathname: '/chat/dev', state: first }]}><Nav>{children}</Nav></MemoryRouter>
        ),
      },
    )
    expect(send).toHaveBeenCalledTimes(1)
    act(() => go({ pendingAppAction: { ...pending, key: 'press-2' } }))
    expect(send).toHaveBeenCalledTimes(2)
    act(() => go({ pendingAppAction: { ...pending, key: 'press-2' } }))   // the same press seen again
    expect(send).toHaveBeenCalledTimes(2)
  })

  it('leaves an open chat alone', () => {
    const send = vi.fn(async () => ({ status: 'sent' }))
    renderHook(
      () => usePendingAppAction({ chatId: 'c-1', agentName: 'dev', connected: true, handleAppSendPrompt: send }),
      { wrapper },
    )
    expect(send).not.toHaveBeenCalled()
  })
})

// ─── A button that always starts a new chat, pressed over a chat that drives
//     a terminal. The chat page is one component for a chat and for the
//     agent's home: moving to the home alone left the open chat's id in
//     place, so the press was answered "sent" and never delivered. ──────────

describe('a new_chat press over a terminal chat', () => {
  it('is delivered once into a new terminal, and navigates no further', async () => {
    const routeSend = vi.fn(() => true)
    const sendPtyInput = vi.fn()
    const seen: Array<string | undefined> = []
    let press: () => Promise<{ status: string; reason?: string }> = async () => ({ status: 'unset' })
    let shown: { chatId: string | null; sessionId: string | null; path: string } = { chatId: '', sessionId: '', path: '' }

    function Page() {
      // The chat page's own state, as AgentChat holds it: a chat that drives a terminal is open.
      const [chatId, setChatId] = useState<string | null>('c-1')
      const [sessionId, setSessionId] = useState<string | null>('s-1')
      const navigate = useNavigate()
      const location = useLocation()
      const handleNewChat = useCallback(() => {
        setChatId(null)
        setSessionId(null)
        navigate('/chat/dev', { replace: true })
      }, [navigate])
      const { handleAppSendPrompt } = useAppSendPrompt({
        interactive: { sessionInteractive: true, interactiveMode: true, routeSend, setShowRichView: vi.fn() },
        chatId, ws: { sendPtyInput }, sessionId, warmingUp: false, mode: 'ask', model: 'm',
        chatActiveLayer: null, selectedLayer: null, setAppsOpen: vi.fn(), setWarmingUp: vi.fn(),
        serverKickPendingRef: { current: false }, sendAppAction: vi.fn(), agentName: 'dev',
        keepAppsOnChatEntryRef: { current: false }, handleSelectChat: vi.fn(), handleNewChat,
      } as never)
      usePendingAppAction({ chatId, agentName: 'dev', connected: true, handleAppSendPrompt })
      press = () => handleAppSendPrompt(pending.app as never, { ...pending.action, new_chat: true } as never, {})
      const key = (location.state as { pendingAppAction?: { key?: string } } | null)?.pendingAppAction?.key
      if (key && !seen.includes(key)) seen.push(key)
      shown = { chatId, sessionId, path: location.pathname }
      return null
    }

    render(<MemoryRouter initialEntries={['/chat/dev/c-1']}><Page /></MemoryRouter>)
    // The press answers once the home delivered it: it is started, the home's
    // effects run, then its answer is read.
    let pressed: Promise<{ status: string; reason?: string }> = Promise.resolve({ status: 'unset' })
    act(() => { pressed = press() })
    await act(async () => { await Promise.resolve() })
    await act(async () => { await new Promise((r) => setTimeout(r, 0)) })
    const ack = await pressed
    expect(ack.status).toBe('sent')
    expect(shown).toEqual({ chatId: null, sessionId: null, path: '/chat/dev' })   // the home, with no chat open
    expect(routeSend).toHaveBeenCalledTimes(1)                                    // one delivery, by the cold start
    const [text, route] = routeSend.mock.calls[0] as unknown as [string, { chatId: string | null; sessionId: string | null }]
    expect(text).toContain('do it')
    expect(route.chatId).toBeNull()
    expect(route.sessionId).toBeNull()
    expect(sendPtyInput).not.toHaveBeenCalled()                                   // never typed into the open terminal
    expect(seen).toHaveLength(1)                                                  // the press travelled once
  })
})

// ─── A refused press makes no chat, and a press handed to the home answers
//     with its delivery's own answer. ──────────────────────────────────────

describe('a press that makes a chat', () => {
  it('is refused before any chat is made', async () => {
    route.answer = { ok: false, ack: { status: 'denied', reason: 'actions not approved' } }
    const made = vi.spyOn(globalThis, 'fetch')
    const handleSelectChat = vi.fn()
    let press: () => Promise<{ status: string; reason?: string }> = async () => ({ status: 'unset' })
    function Page() {
      const { handleAppSendPrompt } = useAppSendPrompt({
        interactive: { sessionInteractive: false, interactiveMode: false, routeSend: vi.fn(), setShowRichView: vi.fn() },
        chatId: null, ws: { sendPtyInput: vi.fn() }, sessionId: null, warmingUp: false, mode: 'ask', model: 'm',
        chatActiveLayer: null, selectedLayer: null, setAppsOpen: vi.fn(), setWarmingUp: vi.fn(),
        serverKickPendingRef: { current: false }, sendAppAction: vi.fn(), agentName: 'dev',
        keepAppsOnChatEntryRef: { current: false }, handleSelectChat, handleNewChat: vi.fn(),
      } as never)
      press = () => handleAppSendPrompt(pending.app as never, pending.action as never, {})
      return null
    }
    render(<MemoryRouter initialEntries={['/chat/dev']}><Page /></MemoryRouter>)
    let ack = { status: '' } as { status: string; reason?: string }
    await act(async () => { ack = await press() })
    expect(ack).toEqual({ status: 'denied', reason: 'actions not approved' })
    expect(made).not.toHaveBeenCalled()
    expect(handleSelectChat).not.toHaveBeenCalled()
    made.mockRestore()
    route.answer = { ok: true, where: 'new' }
  })

  it('removes the chat it made when the door then refuses the press', async () => {
    vi.useFakeTimers()
    const made = vi.spyOn(globalThis, 'fetch').mockResolvedValue(
      new Response(JSON.stringify({ chat: { id: 'c-made' } }), { status: 200 }))
    const sendAppAction = vi.fn(async () => ({ status: 'denied', reason: 'This agent is set to Shared only.' }))
    const handleSelectChat = vi.fn()
    const handleNewChat = vi.fn()
    let press: () => Promise<{ status: string; reason?: string }> = async () => ({ status: 'unset' })
    function Page() {
      const { handleAppSendPrompt } = useAppSendPrompt({
        interactive: { sessionInteractive: false, interactiveMode: false, routeSend: vi.fn(), setShowRichView: vi.fn() },
        chatId: null, ws: { sendPtyInput: vi.fn() }, sessionId: null, warmingUp: false, mode: 'ask', model: 'm',
        chatActiveLayer: null, selectedLayer: null, setAppsOpen: vi.fn(), setWarmingUp: vi.fn(),
        serverKickPendingRef: { current: false }, sendAppAction, agentName: 'dev',
        keepAppsOnChatEntryRef: { current: false }, handleSelectChat, handleNewChat,
      } as never)
      press = () => handleAppSendPrompt(pending.app as never, pending.action as never, {})
      return null
    }
    render(<MemoryRouter initialEntries={['/chat/dev']}><Page /></MemoryRouter>)
    const { dropMadeChat } = await import('@/components/apps/appPress')
    vi.mocked(dropMadeChat).mockClear()
    let pressed: Promise<{ status: string; reason?: string }> = Promise.resolve({ status: 'unset' })
    act(() => { pressed = press() })
    await act(async () => { await vi.advanceTimersByTimeAsync(800) })
    await expect(pressed).resolves.toEqual({ status: 'denied', reason: 'This agent is set to Shared only.' })
    expect(handleSelectChat).toHaveBeenCalledWith('c-made')
    expect(dropMadeChat).toHaveBeenCalledWith('c-made')
    expect(handleNewChat).toHaveBeenCalledTimes(1)                 // back to the page it came from
    vi.mocked(dropMadeChat).mockClear()
    made.mockRestore()
    vi.useRealTimers()
  })

  it("answers with the delivering leg's answer, which reaches the page", async () => {
    const { answerPress, awaitPressReply } = await import('@/components/apps/appPress')
    const reply = awaitPressReply('press-9', 1000)
    answerPress('press-9', { status: 'denied', reason: 'This chat works as the agent.' })
    await expect(reply).resolves.toEqual({ status: 'denied', reason: 'This chat works as the agent.' })
    const late = awaitPressReply('press-10', 10)
    await expect(late).resolves.toEqual({ status: 'denied', reason: 'not delivered' })
  })
})

// ─── A button that names an item's chat goes where the platform answers: the
//     item's chat (the screen moves there and the note goes through that
//     chat's door), a chat of the person's own, or the button's own fallback.
//     A press handed over from another page is not asked again. ─────────────

function itemPage(opts: { chatId: string | null; sendAppAction: ReturnType<typeof vi.fn>; handleSelectChat: ReturnType<typeof vi.fn> }) {
  let press: (asked?: never) => Promise<{ status: string; reason?: string }> = async () => ({ status: 'unset' })
  function Page() {
    const { handleAppSendPrompt } = useAppSendPrompt({
      interactive: { sessionInteractive: false, interactiveMode: false, routeSend: vi.fn(), setShowRichView: vi.fn() },
      chatId: opts.chatId, ws: { sendPtyInput: vi.fn() }, sessionId: null, warmingUp: false, mode: 'ask', model: 'm',
      chatActiveLayer: null, selectedLayer: null, setAppsOpen: vi.fn(), setWarmingUp: vi.fn(),
      serverKickPendingRef: { current: false }, sendAppAction: opts.sendAppAction, agentName: 'dev',
      keepAppsOnChatEntryRef: { current: false }, handleSelectChat: opts.handleSelectChat, handleNewChat: vi.fn(),
    } as never)
    press = (asked) => handleAppSendPrompt(pending.app as never, { ...pending.action, chat_of: 'cand' } as never,
      { cand: 'c-7' }, asked)
    return null
  }
  render(<MemoryRouter initialEntries={['/chat/dev/c-1']}><Page /></MemoryRouter>)
  return (asked?: never) => press(asked)
}

describe('a press that names an item chat', () => {
  it("moves to the item's chat and sends through its door, and a refusal there stays", async () => {
    vi.useFakeTimers()
    route.answer = { ok: true, where: 'item', chatId: 'c-item' }
    const made = vi.spyOn(globalThis, 'fetch')
    const sendAppAction = vi.fn(async () => ({ status: 'denied', reason: 'rate limited' }))
    const handleSelectChat = vi.fn()
    const press = itemPage({ chatId: 'c-1', sendAppAction, handleSelectChat })
    const toasts: AppToast[] = []
    const off = onAppToast((t) => toasts.push(t))
    let pressed: Promise<{ status: string; reason?: string }> = Promise.resolve({ status: 'unset' })
    act(() => { pressed = press() })
    await act(async () => { await vi.advanceTimersByTimeAsync(800) })
    await expect(pressed).resolves.toEqual({ status: 'denied', reason: 'rate limited' })
    off()
    // The panel is closed by then: the person reads the reason in the chat they moved to.
    expect(toasts).toEqual([{ title: 'Your note was not sent', body: 'Too many presses at once. Try again in a moment.',
      severity: 'warning' }])
    expect(handleSelectChat).toHaveBeenCalledTimes(1)
    expect(handleSelectChat).toHaveBeenCalledWith('c-item')        // never back to the open chat
    const { askPressRoute } = await import('@/components/apps/appPress')
    expect(askPressRoute).toHaveBeenLastCalledWith('app-1', 'go', { cand: 'c-7' }, true, 'dev')   // a chat is open, on dev's page
    expect(sendAppAction).toHaveBeenCalledTimes(1)
    expect(made).not.toHaveBeenCalled()                           // no chat made, none dropped
    const { dropMadeChat } = await import('@/components/apps/appPress')
    expect(dropMadeChat).not.toHaveBeenCalled()
    made.mockRestore()
    vi.useRealTimers()
    route.answer = { ok: true, where: 'new' }
  })

  it('says a refusal in plain words, and a sentence of the platform as it is', async () => {
    const { pressRefusalSentence } = await import('@/components/apps/appPress')
    expect(pressRefusalSentence('meeting in progress')).toBe('A meeting is running in this chat.')
    expect(pressRefusalSentence('chat not ready')).toBe('The chat did not open in time. Try again.')
    expect(pressRefusalSentence('updating')).toBe('OtoDock is updating. Send it again in a few minutes.')
    expect(pressRefusalSentence("Eddie's turn runs now. Wait for it to end, then try again."))
      .toBe("Eddie's turn runs now. Wait for it to end, then try again.")
    expect(pressRefusalSentence('actions not approved')).toBe("This app's buttons are not approved yet.")
    expect(pressRefusalSentence('no user gesture')).toBe('Try again in a moment.')
  })

  it('gives a plain sentence for each refusal a person meets, and none for a page mistake', async () => {
    const { ackSentence, refusalSentence } = await import('@/lib/appRefusals')
    const met: Record<string, string> = {
      'rate limited': 'Too many presses at once. Try again in a moment.',
      'Too fast — try again in a moment': 'Too many presses at once. Try again in a moment.',
      'approval stale': 'The app changed since its buttons were approved. They wait for a new approval.',
      "the app's owner may not run this task": "The app's owner may no longer run this button's task. Please ask a manager of the agent.",
      "the app's owner may not run this tool": "The app's owner may no longer run this button's tool. Please ask a manager of the agent.",
      'Actions not approved': "This app's buttons are not approved yet.",
      'not available in this view': 'This button does not work here.',
      'password required': 'Open the link again and enter its password.',
      'network error': 'The press got no answer. Try again in a moment.',
      'this action needs the editor role': 'This button needs the editor role or above.',
      'HTTP 502': 'The button did not work. Try again in a moment.',
      'A release of this app is waiting: approve it on its card.': 'A release of this app is waiting: approve it on its card.',
    }
    for (const [reason, sentence] of Object.entries(met)) expect(refusalSentence(reason)).toBe(sentence)
    for (const mistake of [
      'unknown action', 'Unknown action', 'apps use declared actions', 'no user gesture',
      'feeds are subscriptions: use otodock.feed(name, cb)', 'not available in the rendered check',
      'a media link stays in the app', 'This action takes no arguments', 'HTTP 404', '',
    ]) expect(refusalSentence(mistake)).toBe('')
    // A tool that ran and failed answers the page, a press that went says nothing.
    expect(ackSentence('denied', 'rate limited')).toEqual({ sentence: 'Too many presses at once. Try again in a moment.' })
    expect(ackSentence('error', 'The tool failed.')).toEqual({})
    expect(ackSentence('sent', 'rate limited')).toEqual({})
  })

  it("sends in place when the item's chat is the open one, and the fallback leaves the open chat", async () => {
    for (const answer of [{ ok: true, where: 'item', chatId: 'c-1' }, { ok: true, where: 'none' }] as const) {
      route.answer = answer
      const sendAppAction = vi.fn(async () => ({ status: 'sent' }))
      const handleSelectChat = vi.fn()
      const press = itemPage({ chatId: 'c-1', sendAppAction, handleSelectChat })
      let ack = { status: '' } as { status: string; reason?: string }
      await act(async () => { ack = await press() })
      expect(ack).toEqual({ status: 'sent' })
      expect(sendAppAction).toHaveBeenCalledTimes(1)
      expect(handleSelectChat).not.toHaveBeenCalled()
    }
    route.answer = { ok: true, where: 'new' }
  })

  it('takes a chat of its own when the item chat will never take the press', async () => {
    route.answer = { ok: true, where: 'own' }
    const made = vi.spyOn(globalThis, 'fetch').mockRejectedValue(new Error('offline'))
    const sendAppAction = vi.fn(async () => ({ status: 'sent' }))
    const press = itemPage({ chatId: 'c-1', sendAppAction, handleSelectChat: vi.fn() })
    let ack = { status: '' } as { status: string; reason?: string }
    await act(async () => { ack = await press() })
    expect(made).toHaveBeenCalledTimes(1)                          // the new-chat road, not the open chat
    expect(String(made.mock.calls[0][0])).toContain('/v1/chats')
    expect(sendAppAction).not.toHaveBeenCalled()
    expect(ack).toEqual({ status: 'denied', reason: 'could not start a chat' })
    made.mockRestore()
    route.answer = { ok: true, where: 'new' }
  })

  it('is not asked again when another page handed over its answer', async () => {
    const before = route.asked
    const sendAppAction = vi.fn(async () => ({ status: 'sent' }))
    const press = itemPage({ chatId: 'c-1', sendAppAction, handleSelectChat: vi.fn() })
    await act(async () => { await press({ ok: true, where: 'none' } as never) })
    expect(route.asked).toBe(before)
    expect(sendAppAction).toHaveBeenCalledTimes(1)
  })
})

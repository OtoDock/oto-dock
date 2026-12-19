// "The app has the focus" (pages/agent/chat/useDockedAppFocus.ts): a tap into
// a docked app's frame folds the panel when the room is short; a keyboard
// that opens later folds it too, until the person opens it. The focus in the
// page's own parts, the overlay closing and another chat open it; the dock's
// own controls, what they open over the page and the room growing do not.

import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, act } from '@testing-library/react'
import { createPortal } from 'react-dom'
import { lastRefusalKey, newestReplyKey, useDockedAppFocus } from '@/pages/agent/chat/useDockedAppFocus'
import { ChatBottomPanel } from '@/pages/agent/chat/ChatComposerBar'
import type { DisplayMessage } from '@/components/chat/types'
import { setDictationActive } from '@/audio/speechActivity'
import { _resetRoomForTests } from '@/lib/ui/appRoom'

type Props = { shown?: boolean; chat?: string; reply?: string | null; hold?: boolean; opensOn?: string }

function Page({ shown = true, chat = 'c1', reply = 'r1', hold = false, opensOn = '' }: Props) {
  const f = useDockedAppFocus({ appShown: shown, chatId: chat, replyKey: reply, hold, opensOn })
  return (
    <div>
      <div data-app-dock="">
        <iframe title="app" data-testid="frame" />
        <button type="button">app menu</button>
      </div>
      <button type="button">top bar</button>
      <button type="button" data-composer-pill="" onClick={f.open}>pill</button>
      <span data-testid="state">{f.folded ? 'folded' : 'open'}{f.newReply ? ' new' : ''}</span>
      {createPortal(<button type="button">over the page</button>, document.body)}
    </div>
  )
}

const vv = Object.assign(new EventTarget(), { width: 390, height: 740, scale: 1, offsetTop: 0, offsetLeft: 0 })
const state = () => screen.getByTestId('state').textContent
const show = (props: Props = {}) => {
  const root = document.body.appendChild(Object.assign(document.createElement('div'), { id: 'root' }))
  return render(<Page {...props} />, { container: root })
}
const tapIntoApp = () => act(() => {
  screen.getByTestId('frame').focus()
  window.dispatchEvent(new Event('blur'))
  vi.advanceTimersByTime(600)
})
const viewport = (width: number, height: number, scale = 1) => act(() => {
  Object.assign(vv, { width, height, scale })
  vv.dispatchEvent(new Event('resize'))
})

// A touch screen, where the composer moves at once and a keyboard is told
// from the room; a test sets `touch.on = false` for a mouse.
const touch = { on: true }

beforeEach(() => {
  vi.useFakeTimers()
  _resetRoomForTests()
  touch.on = true
  Object.assign(vv, { width: 390, height: 740, scale: 1 })
  Object.defineProperty(window, 'visualViewport', { configurable: true, value: vv })
  Object.defineProperty(window, 'matchMedia', {
    configurable: true,
    value: (query: string) => ({
      matches: query === '(pointer: coarse)' && touch.on, media: query, onchange: null,
      addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}, dispatchEvent: () => false,
    }),
  })
})
afterEach(() => {
  vi.useRealTimers()
  setDictationActive(false)
  document.getElementById('root')?.remove()
})

describe('useDockedAppFocus', () => {
  it('a tap into the app folds the panel on a short screen, and the focus in the page opens it', () => {
    show()
    tapIntoApp()
    expect(state()).toBe('folded')
    act(() => { screen.getByText('top bar').focus() })
    expect(state()).toBe('open')
  })

  it('waits as the composer does before it moves anything under a mouse', () => {
    touch.on = false
    show()
    act(() => {
      screen.getByTestId('frame').focus()
      window.dispatchEvent(new Event('blur'))
      vi.advanceTimersByTime(100)
    })
    expect(state()).toBe('open')
    act(() => { vi.advanceTimersByTime(500) })
    expect(state()).toBe('folded')
  })

  it('a screen with room never folds', () => {
    Object.assign(vv, { width: 1536, height: 760 })
    show()
    tapIntoApp()
    expect(state()).toBe('open')
  })

  it('the app\'s own controls, what they open over the page and the page\'s body keep it folded', () => {
    show()
    tapIntoApp()
    act(() => { screen.getByText('app menu').focus() })
    act(() => { screen.getByText('over the page').focus() })
    act(() => { window.dispatchEvent(new Event('focus')) })
    act(() => { screen.getByText('pill').focus() })
    expect(state()).toBe('folded')
  })

  it('a keyboard folds it while the app has the focus, and after the pill it waits for the next tap', () => {
    Object.assign(vv, { width: 820, height: 1100 })
    show()
    tapIntoApp()
    expect(state()).toBe('open')
    viewport(820, 720)
    expect(state()).toBe('folded')
    viewport(820, 1100)
    expect(state()).toBe('folded')             // the room growing opens nothing
    act(() => { screen.getByText('pill').click() })
    expect(state()).toBe('open')
    viewport(820, 720)
    expect(state()).toBe('open')               // no flapping
    tapIntoApp()
    expect(state()).toBe('folded')
  })

  it('a pinch zoom folds nothing', () => {
    Object.assign(vv, { width: 900, height: 1000 })
    show()
    tapIntoApp()
    viewport(360, 400, 2.5)
    expect(state()).toBe('open')
  })

  it('something to see in the panel holds it open, and a dictation that records keeps it open', () => {
    const { rerender } = show({ hold: true })
    tapIntoApp()
    expect(state()).toBe('open')
    rerender(<Page />)
    tapIntoApp()
    expect(state()).toBe('folded')
    rerender(<Page hold />)
    expect(state()).toBe('open')
    rerender(<Page />)
    setDictationActive(true)
    tapIntoApp()
    expect(state()).toBe('open')
  })

  it('the overlay closing and another chat open it', () => {
    const { rerender } = show()
    tapIntoApp()
    rerender(<Page shown={false} />)
    expect(state()).toBe('open')
    rerender(<Page />)
    tapIntoApp()
    rerender(<Page chat="c2" />)
    expect(state()).toBe('open')
  })

  it('a reply that arrives while folded marks the pill', () => {
    const { rerender } = show({ reply: 'r1' })
    tapIntoApp()
    rerender(<Page reply="r2" />)
    expect(state()).toBe('folded new')
  })

  it('the window losing the focus to another window folds nothing', () => {
    show()
    act(() => {
      window.dispatchEvent(new Event('blur'))
      vi.advanceTimersByTime(600)
    })
    expect(state()).toBe('open')
  })

  it('a reply that arrived while folded keeps its mark through a resize (a keyboard in the app)', () => {
    Object.assign(vv, { width: 820, height: 1100 })
    const { rerender } = show({ reply: 'r1' })
    tapIntoApp()
    viewport(820, 720)
    expect(state()).toBe('folded')
    rerender(<Page reply="r2" />)
    expect(state()).toBe('folded new')
    viewport(820, 1100)
    viewport(820, 700)
    expect(state()).toBe('folded new')
  })

  it('something the person must see once opens it, and it may fold again', () => {
    const { rerender } = show()
    tapIntoApp()
    rerender(<Page opensOn="m9:2" />)
    expect(state()).toBe('open')
    tapIntoApp()
    expect(state()).toBe('folded')
    rerender(<Page opensOn="m9:2" />)
    expect(state()).toBe('folded')
  })
})

describe('the pill\'s Stop with the real hook', () => {
  function Chat({ onStop }: { onStop: () => void }) {
    const f = useDockedAppFocus({ appShown: true, chatId: 'c1', replyKey: 'r1', hold: false })
    return (
      <div>
        <div data-app-dock=""><iframe title="app" data-testid="frame" /></div>
        <ChatBottomPanel fold={{ folded: f.folded, onOpen: f.open, draft: '', turn: 'working', newReply: false, notice: false, onStop }}>
          <div data-composer-bar=""><textarea aria-label="box" /></div>
        </ChatBottomPanel>
      </div>
    )
  }

  it('a press that focuses Stop first (Chromium) stops the turn and keeps the panel folded', () => {
    const onStop = vi.fn()
    const root = document.body.appendChild(Object.assign(document.createElement('div'), { id: 'root' }))
    render(<Chat onStop={onStop} />, { container: root })
    tapIntoApp()
    act(() => { vi.advanceTimersByTime(250) })    // the fade, then the pill
    const stop = screen.getByRole('button', { name: 'Stop' })
    act(() => { stop.focus() })
    act(() => { stop.click() })
    expect(onStop).toHaveBeenCalledTimes(1)
    expect(screen.getByRole('button', { name: /^Open the message box/ })).toBeTruthy()
  })
})

describe('the New reply mark, from the page\'s own messages', () => {
  // The page's messages: a finished reply, and what each action adds to them.
  const text = (content: string) => ({ type: 'text', content }) as DisplayMessage['blocks'][number]
  const metadata = { type: 'metadata', cost_usd: 0 } as unknown as DisplayMessage['blocks'][number]
  const msg = (id: string, role: 'user' | 'assistant', blocks: DisplayMessage['blocks']): DisplayMessage =>
    ({ id, role, blocks, createdAt: '' })
  const before = [msg('u1', 'user', [text('hello')]), msg('db-2', 'assistant', [text('Hi.'), metadata])]
  const sent = (blocks: DisplayMessage['blocks']) =>
    [...before, msg('u2', 'user', [text('book it')]), msg('stream-9', 'assistant', blocks)]
  // An app's send_prompt pressed in the chat: its chip, then an empty bubble.
  const pressed = (blocks: DisplayMessage['blocks']) => [...before,
    msg('app-1', 'assistant', [{ type: 'app_action', appId: 'a', actionId: 'x' } as unknown as DisplayMessage['blocks'][number]]),
    msg('stream-9', 'assistant', blocks)]

  function Chat({ messages }: { messages: DisplayMessage[] }) {
    return <Page reply={newestReplyKey(messages)} />
  }
  function open(messages: DisplayMessage[]) {
    const root = document.body.appendChild(Object.assign(document.createElement('div'), { id: 'root' }))
    const view = render(<Chat messages={messages} />, { container: root })
    return (next: DisplayMessage[]) => view.rerender(<Chat messages={next} />)
  }

  it('comes when a reply lands, for a person who sends, opens the app and taps in it', () => {
    const show = open(sent([]))
    tapIntoApp()
    expect(state()).toBe('folded')
    show(sent([text('Booked: ')]))
    expect(state()).toBe('folded')           // still streaming: not a reply yet
    show(sent([text('Booked: Friday.'), metadata]))
    expect(state()).toBe('folded new')
  })

  it('shows none at a send_prompt pressed while folded, until its reply lands', () => {
    const show = open(before)
    tapIntoApp()
    show(pressed([]))
    expect(state()).toBe('folded')
    show(pressed([text('Working')]))
    expect(state()).toBe('folded')
    show(pressed([text('Done.'), metadata]))
    expect(state()).toBe('folded new')
  })

  it('counts only a finished reply of the agent with words', () => {
    expect(newestReplyKey(before)).toBe('db-2')
    expect(newestReplyKey(sent([]))).toBe('db-2')
    expect(newestReplyKey(sent([text('Half')]))).toBe('db-2')
    expect(newestReplyKey(sent([{ type: 'tool', name: 'Bash', toolId: 't', summary: '', status: 'done' } as DisplayMessage['blocks'][number], metadata]))).toBe('db-2')
    expect(newestReplyKey(sent([text('Done.'), metadata]))).toBe('stream-9')
    const card = (kind: string) => ({ ...msg('c', 'assistant', [text('x'), metadata]), delegateCard: { kind, key: 'k' } as unknown as DisplayMessage['delegateCard'] })
    expect(newestReplyKey([...before, card('wake')])).toBe('db-2')
    expect(newestReplyKey([...before, card('result')])).toBe('db-2')
    expect(newestReplyKey([])).toBeNull()
  })

  it('names a bubble by the key it is drawn under, so a rebuild is no new reply', () => {
    expect(newestReplyKey([{ ...before[1], renderKey: 'stream-1' }])).toBe('stream-1')
  })

  it('is what the chat page gives the hook', () => {
    const here = path.dirname(fileURLToPath(import.meta.url))
    const page = readFileSync(path.resolve(here, '..', '..', 'pages', 'agent', 'AgentChat.tsx'), 'utf8')
    expect(page).toContain('const replyKey = useMemo(() => newestReplyKey(messages), [messages])')
    expect(page).toMatch(/chatId, replyKey,\s+hold:/)
  })
})

describe('lastRefusalKey', () => {
  const msg = (id: string, blocks: DisplayMessage['blocks']): DisplayMessage => ({ id, role: 'assistant', blocks, createdAt: '' })
  it('names the newest card of a refused send, and nothing without one', () => {
    expect(lastRefusalKey([msg('a', [{ type: 'text', content: 'hi' }])])).toBe('')
    expect(lastRefusalKey([
      msg('a', [{ type: 'system', subtype: 'queue_refused', message: 'no' }]),
      msg('b', [{ type: 'text', content: 'x' }, { type: 'system', subtype: 'queue_refused', message: 'again' }]),
    ])).toBe('b:1')
  })
})

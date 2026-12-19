/**
 * The list follows the bottom while a reply streams, and lets go at a move of
 * the person: any scroll up, however small and whatever made it. It follows
 * again only when they come back down to the bottom or press the arrow. What
 * the content does (a picture that loads, a reseed, growing text) is never a
 * move.
 */
import { createRef } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ChatMessages from '@/components/chat/ChatMessages'
import type { ChatMessagesHandle, DisplayMessage } from '@/components/chat/types'
import { SearchContext } from '@/contexts/useSearch'

const h = vi.hoisted(() => ({ atBottom: vi.fn() }))
vi.mock('@/lib/device/storeReview', async (real) => ({
  ...(await real<typeof import('@/lib/device/storeReview')>()),
  noteChatAtBottom: h.atBottom,
}))

let resized: Array<() => void> = []

beforeEach(() => {
  resized = []
  h.atBottom.mockClear()
  vi.stubGlobal('ResizeObserver', class {
    constructor(cb: () => void) { resized.push(cb) }
    observe() {}
    unobserve() {}
    disconnect() {}
  })
  vi.stubGlobal('IntersectionObserver', class {
    observe() {}
    unobserve() {}
    disconnect() {}
  })
  HTMLElement.prototype.scrollTo = vi.fn() as unknown as typeof HTMLElement.prototype.scrollTo
})

afterEach(() => { vi.unstubAllGlobals() })

const msg = (text: string): DisplayMessage => ({
  id: 'm1', role: 'assistant', blocks: [{ type: 'text', content: text }], createdAt: '2026-10-16T09:00:00+00:00',
})

/** The list with a browser's scroll box: 2000 px of content in a view of 600. */
function list({ streaming = true, query = '' } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const ref = createRef<ChatMessagesHandle>()
  const props = { streaming, query }
  let frames = 0
  const load = vi.fn(() => new Promise<'landed'>(() => {}))
  const ui = (older = {}) => (
    <QueryClientProvider client={qc}>
      <SearchContext.Provider value={{
        query: props.query, currentMatch: 0, totalMatches: 0, setCurrentMatch() {}, nextMatch() {}, prevMatch() {},
        registerMatches() {}, unregisterMatches() {}, getGlobalOffset: () => 0,
      }}>
        <ChatMessages ref={ref} chatId="c1" messages={[msg(`text ${frames}`)]} agentName="a" onPermissionRespond={() => {}}
                      streaming={props.streaming} {...older} />
      </SearchContext.Provider>
    </QueryClientProvider>
  )
  const view = render(ui())
  const root = view.container.querySelector('.overflow-y-auto') as HTMLElement
  const box = { top: 0, height: 2000 }
  Object.defineProperty(root, 'scrollTop', { configurable: true, get: () => box.top, set: (v: number) => { box.top = v } })
  Object.defineProperty(root, 'scrollHeight', { configurable: true, get: () => box.height })
  Object.defineProperty(root, 'clientHeight', { configurable: true, get: () => 600 })
  const resize = () => act(() => resized.forEach((cb) => cb()))
  resize()
  return {
    box, root, ref, load, resize,
    /** The view moves to each place in turn, as a scroll reports it. */
    scroll: (...tops: number[]) => { for (const t of tops) { box.top = t; fireEvent.scroll(root) } },
    /** The content grows (or shrinks) and the engine leaves the view at `top`. */
    grow: (by: number, top: number) => { box.height += by; box.top = top; fireEvent.scroll(root) },
    /** One more piece of the reply. */
    frame: () => { frames += 1; view.rerender(ui()) },
    set: (p: Partial<typeof props>, older = {}) => { Object.assign(props, p); frames += 1; view.rerender(ui(older)) },
    /** Whether the list brings back a view the content moved off the bottom. */
    follows: () => { box.top = -25; frames += 1; view.rerender(ui()); return box.top === 0 },
    arrow: () => view.container.querySelector('.scroll-to-bottom-btn'),
  }
}

describe('a move up lets go of the bottom', () => {
  it('nobody touches: the view follows', () => {
    const l = list()
    expect(l.follows()).toBe(true)
    expect(l.arrow()).toBeNull()
  })

  it('one px of scroll up is enough, and the arrow shows at once', () => {
    const l = list()
    l.scroll(-1)
    l.frame()
    expect(l.box.top).toBe(-1)
    expect(l.arrow()).not.toBeNull()
  })

  it('a move up that ends near the bottom stays there, whatever comes after it', () => {
    const l = list()
    l.scroll(-4, -14, -30)
    l.frame()
    l.resize()
    l.frame()
    expect(l.box.top).toBe(-30)
  })

  it('a finger that lifts with a jitter down has not come back', () => {
    const l = list()
    l.scroll(-20, -17)
    l.frame()
    expect(l.box.top).toBe(-17)
    // Nor do two jitters with a move up between them.
    l.scroll(-40, -34, -36, -30)
    l.frame()
    expect(l.box.top).toBe(-30)
  })

  it('a move in the same frame as a new line of text counts', () => {
    const l = list()
    l.grow(23, -7)
    l.frame()
    expect(l.box.top).toBe(-7)
    // One px of it, with the new line's height added by the browser.
    const held = list()
    held.grow(23, -24)
    held.frame()
    expect(held.box.top).toBe(-24)
  })

  it.each(['ArrowUp', 'PageUp', 'Home'])('the key %s leaves the bottom by itself, wherever the browser\'s own scroll goes', (key) => {
    const l = list()
    fireEvent.keyDown(document.body, { key })
    expect(l.box.top).toBe(-1)
    // Further up it is the browser's alone.
    l.box.top = -300
    fireEvent.keyDown(l.root.querySelector('p')!, { key })
    expect(l.box.top).toBe(-300)
    l.box.top = 0
    fireEvent.keyDown(l.root.querySelector('p')!, { key })
    expect(l.box.top).toBe(-1)
  })

  it('a key down, one typed in a field or a menu, one taken, and one with no reply are left alone', () => {
    const l = list()
    const field = document.body.appendChild(document.createElement('textarea'))
    const menu = document.body.appendChild(document.createElement('button'))
    const inList = l.root.appendChild(document.createElement('textarea'))
    for (const [on, key] of [[document.body, 'ArrowDown'], [document.body, 'a'], [field, 'ArrowUp'], [inList, 'ArrowUp'], [menu, 'ArrowUp']] as const) {
      fireEvent.keyDown(on, { key })
    }
    const take = (e: Event) => e.preventDefault()
    l.root.addEventListener('keydown', take)
    fireEvent.keyDown(l.root, { key: 'ArrowUp' })
    l.set({ streaming: false })
    fireEvent.keyDown(document.body, { key: 'ArrowUp' })
    expect(l.box.top).toBe(0)
    field.remove()
    menu.remove()
  })

  it('a place under one px is the bottom, and nothing is written there', () => {
    const l = list()
    l.scroll(-0.5)
    l.frame()
    expect(l.box.top).toBe(-0.5)
    expect(l.arrow()).toBeNull()
    expect(l.follows()).toBe(true)
  })
})

describe('the person comes back to the bottom', () => {
  it('a move down that ends near it follows again', () => {
    const l = list()
    l.scroll(-300)
    l.scroll(-150, -30)
    l.frame()
    expect(l.box.top).toBe(0)
    expect(l.arrow()).toBeNull()
  })

  it('the bottom itself follows again after any move down', () => {
    const l = list()
    l.scroll(-5, 0)
    expect(l.follows()).toBe(true)
  })

  it('a move down that stops short of it does not', () => {
    const l = list()
    l.scroll(-300, -60)
    l.frame()
    expect(l.box.top).toBe(-60)
    expect(l.arrow()).not.toBeNull()
  })

  it('the arrow follows again', () => {
    const l = list()
    l.scroll(-300)
    fireEvent.click(l.arrow()!)
    expect(l.arrow()).toBeNull()
    expect(l.follows()).toBe(true)
  })

  it('a send follows again', () => {
    const l = list()
    l.scroll(-300)
    act(() => l.ref.current?.pinToBottom())
    expect(l.follows()).toBe(true)
  })
})

describe('the content is no move', () => {
  it('a reading view held at its place as text grows is not brought down', () => {
    const l = list()
    l.scroll(-200)
    l.grow(23, -223)
    l.frame()
    expect(l.box.top).toBe(-223)
  })

  it('a shrinking content that leaves the view near the bottom does not follow again', () => {
    const l = list()
    l.scroll(-200)
    l.grow(-1300, -40)
    l.frame()
    expect(l.box.top).toBe(-40)
    // Seen first by the size, then by the scroll it makes.
    l.scroll(-200)
    l.box.height -= 10
    l.box.top = -12
    l.resize()
    l.scroll(-12)
    l.frame()
    expect(l.box.top).toBe(-12)
  })

  it('text that grew under a following view does not let go', () => {
    const l = list()
    l.grow(23, -23)
    l.frame()
    expect(l.box.top).toBe(0)
  })

  it('the bounce past the bottom does not let go, and is left to end', () => {
    const l = list()
    l.scroll(40, 18)
    l.frame()
    expect(l.box.top).toBe(18)
    l.scroll(0)
    expect(l.follows()).toBe(true)
  })
})

describe('one rule, with or without a reply', () => {
  it('a view let go before the reply stays, and the arrow shows once it streams', () => {
    const l = list({ streaming: false })
    l.scroll(-60)
    expect(l.arrow()).toBeNull()
    l.set({ streaming: true })
    l.frame()
    expect(l.box.top).toBe(-60)
    expect(l.arrow()).not.toBeNull()
    l.set({ streaming: false })
    expect(l.arrow()).toBeNull()
  })

  it('a view a link moved up stays while the person reads down from there', () => {
    const l = list({ streaming: false })
    l.scroll(-1200, -900)
    l.set({ streaming: true })
    expect(l.box.top).toBe(-900)
  })

  it('a search holds the view where it is', () => {
    const l = list({ query: 'word' })
    expect(l.follows()).toBe(false)
  })

  it('the arrow shows from 100 px with no reply, and the store review has that same end', () => {
    const l = list()
    l.scroll(-20)
    expect(l.arrow()).not.toBeNull()
    expect(h.atBottom.mock.lastCall).toEqual(['c1', true])
    l.scroll(-100)
    expect(h.atBottom.mock.lastCall).toEqual(['c1', false])
    l.set({ streaming: false })
    expect(l.arrow()).not.toBeNull()
    l.scroll(-99)
    expect(l.arrow()).toBeNull()
    expect(h.atBottom.mock.lastCall).toEqual(['c1', true])
  })
})

describe('the scroll-back still reads the gestures', () => {
  it.each(['wheel', 'touchMove'] as const)('a %s while an older page loads keeps the place it made', (kind) => {
    const l = list({ streaming: false })
    l.set({}, { onLoadOlder: l.load, hasMoreOlder: true })
    expect(l.load).toHaveBeenCalledTimes(1)
    l.scroll(-400)
    fireEvent[kind](l.root, kind === 'wheel' ? { deltaX: 40 } : { touches: [{ clientX: 10, clientY: 10 }] })
    l.scroll(-10)
    const older = { ...msg('older'), id: 'm0' }
    l.set({}, { messages: [older, msg('x')], onLoadOlder: l.load, hasMoreOlder: true })
    expect(l.box.top).toBe(-400)
  })
})

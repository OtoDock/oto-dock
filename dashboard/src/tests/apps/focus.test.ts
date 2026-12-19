import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'

import {
  _resetFocusForTests, appMounted, appUnmounted, currentFocus, focusPreludeLine,
  formatFocusLine, resendFocus, setFocusSender, setFocusSharing, setPageFocus,
} from '@/lib/focus'
import { stripInjectedPreludes } from '@/lib/transcriptCleanup'

describe('viewer focus', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    _resetFocusForTests()
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('debounces a fast toggle into one frame carrying the last selection', () => {
    const sent: Record<string, unknown>[] = []
    setFocusSender((f) => sent.push(f))
    setPageFocus({ surface: 'chat', chat_id: 'c1' })
    appMounted({ id: 'a1', title: 'One', slug: 'one' })
    appUnmounted('a1')
    appMounted({ id: 'a2', title: 'Two', slug: 'two' })
    expect(sent).toEqual([])
    vi.advanceTimersByTime(260)
    expect(sent).toEqual([{ type: 'focus', surface: 'app', app_id: 'a2', chat_id: 'c1' }])
    expect(currentFocus()).toEqual({ surface: 'app', app_id: 'a2', chat_id: 'c1' })
  })

  it('falls back to the page when the last frame unmounts, and never repeats a value', () => {
    const sent: Record<string, unknown>[] = []
    setFocusSender((f) => sent.push(f))
    setPageFocus({ surface: 'home' })
    vi.advanceTimersByTime(260)
    appMounted({ id: 'a1', title: 'One', slug: 'one' })
    vi.advanceTimersByTime(260)
    appUnmounted('a1')
    vi.advanceTimersByTime(260)
    setPageFocus({ surface: 'home' })
    vi.advanceTimersByTime(260)
    expect(sent).toEqual([
      { type: 'focus', surface: 'home' },
      { type: 'focus', surface: 'app', app_id: 'a1' },
      { type: 'focus', surface: 'home' },
    ])
  })

  it('prefers the chat-scoped board when the Dock mounts two apps at once', () => {
    setPageFocus({ surface: 'chat', chat_id: 'c9' })
    appMounted({ id: 'chat-board', title: 'Plan', slug: 'plan' }, true)
    appMounted({ id: 'project-board', title: 'Lanes', slug: 'lanes' }, false)
    expect(currentFocus().app_id).toBe('chat-board')
    appUnmounted('chat-board')
    expect(currentFocus().app_id).toBe('project-board')
  })

  it('resends the current value on a reconnect and holds it while no socket is open', () => {
    const first: Record<string, unknown>[] = []
    setFocusSender((f) => first.push(f))
    appMounted({ id: 'a1', title: 'One', slug: 'one' })
    vi.advanceTimersByTime(260)
    expect(first).toHaveLength(1)
    setFocusSender(null)
    appUnmounted('a1')
    setPageFocus({ surface: 'chat', chat_id: 'c9' })
    vi.advanceTimersByTime(260)
    expect(first).toHaveLength(1)
    const second: Record<string, unknown>[] = []
    setFocusSender((f) => second.push(f))
    resendFocus()
    expect(second).toEqual([{ type: 'focus', surface: 'chat', chat_id: 'c9' }])
  })

  it('builds the interactive prelude the way the server does, and honours the setting', () => {
    expect(focusPreludeLine()).toBe('')
    appMounted({ id: 'a1', title: 'Ops [live] \n board', slug: 'ops' })
    expect(focusPreludeLine()).toBe('[The user is looking at the app "Ops live board" (ops) right now.]')
    setFocusSharing(false)
    expect(focusPreludeLine()).toBe('')
    setFocusSharing(true)
    expect(formatFocusLine('', 'ab')).toBe('[The user is looking at the app "ab" (ab) right now.]')
    expect(formatFocusLine('t'.repeat(500), 's').length).toBeLessThan(200)
  })

  it('names a placed app\'s home agent when it is not the turn\'s, inside the matchers\' bound', () => {
    appMounted({ id: 'p1', title: 'Ledger', slug: 'ledger', agent: 'sales' })
    expect(focusPreludeLine('support')).toBe('[The user is looking at the app "Ledger" (ledger, from sales) right now.]')
    expect(focusPreludeLine('sales')).toBe('[The user is looking at the app "Ledger" (ledger) right now.]')
    expect(focusPreludeLine()).toBe('[The user is looking at the app "Ledger" (ledger, from sales) right now.]')
    const longest = formatFocusLine('t'.repeat(500), 's'.repeat(40), 'a'.repeat(64))
    expect(longest).toContain(`from ${'a'.repeat(64)}`)
    expect(stripInjectedPreludes(`${longest}\n\nhello`)).toBe('hello')
    expect(formatFocusLine('Ops', 's'.repeat(40), 'a'.repeat(200))).toBe(formatFocusLine('Ops', 's'.repeat(40)))
    // An emoji title is cut by units, never inside a character.
    const emoji = formatFocusLine('\u{1F680}'.repeat(150), 's'.repeat(40), 'a'.repeat(64))
    expect(stripInjectedPreludes(`${emoji}\n\nhello`)).toBe('hello')
    expect(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])/.test(emoji)).toBe(false)
  })
})

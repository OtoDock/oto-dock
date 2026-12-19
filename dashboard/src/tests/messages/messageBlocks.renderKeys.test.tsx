// A page of older rows merged into the oldest bubble on screen keeps that
// bubble mounted: the rebuilt bubble holds the row the bubble was keyed by,
// and keeps its key; a bubble no key reaches keys by its own id. A group of
// steps the person opened stays open when an older page puts steps in front
// of it or new rows add steps after it.
import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import ChatMessages from '@/components/chat/ChatMessages'
import { dbMessagesToDisplay } from '@/lib/messageBlocks'
import { carryRenderKeys } from '@/lib/chat/storedBubbles'
import { carryGroupKeys } from '@/lib/activityGroups'
import type { DisplayMessage } from '@/components/chat/types'

function row(id: number, role: string, content: string, eventType = '', eventData: object | null = null) {
  return { id, role, content, event_type: eventType, event_data: eventData ? JSON.stringify(eventData) : '',
    created_at: '2026-11-24T01:00:00+00:00' }
}
const tool = (id: number, toolId: string) => row(id, 'event', '', 'tool', { type: 'tool', name: 'Bash', tool_id: toolId, summary: '' })

const older = [row(1, 'user', 'build it'), row(3, 'assistant', 'Starting.')]
const window = [row(5, 'assistant', 'Going on.'), tool(6, 't6'), tool(7, 't7')]

describe('carryRenderKeys', () => {
  it('keeps the key of the bubble a page merged into, and keeps it on the next rebuild', () => {
    const before = dbMessagesToDisplay(window, [])
    expect(before.map((m) => m.id)).toEqual(['db-5'])
    const after = carryRenderKeys(before, dbMessagesToDisplay([...older, ...window], []))
    expect(after.map((m) => [m.id, m.renderKey])).toEqual([['db-1', undefined], ['db-3', 'db-5']])
    const again = carryRenderKeys(after, dbMessagesToDisplay([row(0, 'user', 'hello'), ...older, ...window], []))
    expect(again.map((m) => m.renderKey ?? m.id)).toEqual(['db-0', 'db-1', 'db-5'])
  })

  it('carries no key another rebuilt bubble has as its id, nor one no row reaches', () => {
    const prev: DisplayMessage[] = [{ id: 'db-3', role: 'assistant', blocks: [], createdAt: '' }]
    const next = dbMessagesToDisplay([...older, ...window], [])
    expect(carryRenderKeys(prev, next)).toBe(next)
    const live: DisplayMessage[] = [{ id: 'stream-1', role: 'assistant', blocks: [], createdAt: '' }]
    expect(carryRenderKeys(live, next)).toBe(next)
  })
})

describe('carryGroupKeys', () => {
  const steps = (...ids: string[]) => dbMessagesToDisplay([row(2, 'assistant', 'Go.'), ...ids.map((id, i) => tool(10 + i, id))], [])[0].blocks

  it('keys a group by what it holds, never two groups by one key', () => {
    const blocks = steps('t1', 't2')
    const first = carryGroupKeys(undefined, blocks, [{ start: 1, end: 2 }])
    expect(first).toEqual([{ key: 't1', steps: ['t1', 't2'] }])
    const grown = steps('t0', 't1', 't2')
    expect(carryGroupKeys(first, grown, [{ start: 1, end: 3 }])[0].key).toBe('t1')
    const split = carryGroupKeys(first, grown, [{ start: 1, end: 1 }, { start: 2, end: 3 }])
    expect(split.map((g) => g.key)).toEqual(['t0', 't1'])
    expect(carryGroupKeys(undefined, [{ type: 'thinking', content: '', done: true, collapsed: true }], [{ start: 0, end: 0 }])[0].key).toBe('@0')
  })
})

class ObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

describe('the list', () => {
  it('keeps the bubble an older page merged into mounted', () => {
    vi.stubGlobal('ResizeObserver', ObserverStub)
    vi.stubGlobal('IntersectionObserver', ObserverStub)
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const ui = (messages: DisplayMessage[]) => (
      <QueryClientProvider client={qc}>
        <ChatMessages messages={messages} agentName="a" onPermissionRespond={() => {}} />
      </QueryClientProvider>
    )
    const before = dbMessagesToDisplay(window, [])
    const view = render(ui(before))
    const bubble = view.container.querySelector('[data-msg-id="db-5"]')
    expect(bubble).not.toBeNull()
    view.rerender(ui(carryRenderKeys(before, dbMessagesToDisplay([...older, ...window], []))))
    expect(view.container.querySelector('[data-msg-id="db-3"]')).toBe(bubble)
    view.unmount()
    vi.unstubAllGlobals()
  })

  function list() {
    vi.stubGlobal('ResizeObserver', ObserverStub)
    vi.stubGlobal('IntersectionObserver', ObserverStub)
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    return (messages: DisplayMessage[]) => (
      <QueryClientProvider client={qc}>
        <ChatMessages messages={messages} agentName="a" onPermissionRespond={() => {}} />
      </QueryClientProvider>
    )
  }
  const steps = [row(2, 'assistant', 'Working on it.'), tool(6, 't6'), tool(7, 't7')]

  it('keeps an open group open when an older page puts steps in front of it', () => {
    const ui = list()
    const before = dbMessagesToDisplay(steps.slice(1), [])
    const view = render(ui(before))
    fireEvent.click(screen.getByTestId('activity-chip'))
    expect(screen.getByTestId('activity-group-expanded')).toBeTruthy()
    const older = [row(1, 'user', 'build it'), steps[0], tool(4, 't4'), tool(5, 't5')]
    view.rerender(ui(carryRenderKeys(before, dbMessagesToDisplay([...older, ...steps.slice(1)], []))))
    expect(screen.getByTestId('activity-chip').textContent).toContain('4 steps')
    expect(screen.getByTestId('activity-group-expanded')).toBeTruthy()
    view.unmount()
    vi.unstubAllGlobals()
  })

  it('keeps an open group open when new rows add steps after it', () => {
    const ui = list()
    const before = dbMessagesToDisplay(steps, [])
    const view = render(ui(before))
    fireEvent.click(screen.getByTestId('activity-chip'))
    view.rerender(ui(carryRenderKeys(before, dbMessagesToDisplay([...steps, tool(8, 't8')], []))))
    expect(screen.getByTestId('activity-chip').textContent).toContain('3 steps')
    expect(screen.getByTestId('activity-group-expanded')).toBeTruthy()
    view.unmount()
    vi.unstubAllGlobals()
  })
})

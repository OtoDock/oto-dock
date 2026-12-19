import { describe, it, expect, vi, afterEach } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'

// ─── ScrollableTabs: the active tab stays in view once the arrows appear ───
// The arrows mount only after the row measures its overflow, and they take
// width from the row: a tab scrolled into view before then (a cold
// `/admin/platform?tab=security` on a phone) would sit clipped at the edge.
// So the keep-in-view runs again when the overflow is found.

import { ScrollableTabs } from '@/components/ScrollableTabs'

type Tab = 'general' | 'engines' | 'audio' | 'security' | 'system'
const TABS: { id: Tab; label: string }[] = [
  { id: 'general', label: 'General' },
  { id: 'engines', label: 'AI Engines' },
  { id: 'audio', label: 'Audio' },
  { id: 'security', label: 'Security' },
  { id: 'system', label: 'System Settings' },
]

class ObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}

const original = Element.prototype.scrollIntoView

afterEach(() => {
  Element.prototype.scrollIntoView = original
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

// jsdom lays nothing out: the scrolling row reports more tabs than room, its
// box narrows by the arrows' width once they mount, and a tab's box moves
// with the row's scroll.
function layOut() {
  const scrolls = new WeakMap<Element, number>()
  vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(function (this: HTMLElement) {
    return this.className.includes('overflow-x-auto') ? 600 : 0
  })
  vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(200)
  vi.spyOn(HTMLElement.prototype, 'scrollLeft', 'get').mockImplementation(function (this: HTMLElement) {
    return scrolls.get(this) ?? 0
  })
  vi.spyOn(HTMLElement.prototype, 'scrollLeft', 'set').mockImplementation(function (this: HTMLElement, v: number) {
    scrolls.set(this, v)
  })
  vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
    const arrows = document.querySelector('[aria-label="Scroll tabs right"]') !== null
    if (this.className.toString().includes('overflow-x-auto')) {
      return DOMRect.fromRect({ x: 0, y: 0, width: arrows ? 144 : 200, height: 32 })
    }
    if (this.textContent === 'Security') {
      const row = this.parentElement as HTMLElement
      return DOMRect.fromRect({ x: 260 - row.scrollLeft, y: 0, width: 70, height: 32 })
    }
    return DOMRect.fromRect({ x: 0, y: 0, width: 0, height: 0 })
  })
}

describe('ScrollableTabs', () => {
  it('scrolls the active tab into view again after the arrows appear', () => {
    vi.stubGlobal('ResizeObserver', ObserverStub)
    Element.prototype.scrollIntoView = () => {}
    layOut()

    render(<ScrollableTabs tabs={TABS} active="security" onChange={() => {}} label="Sections" idBase="t" />)

    expect(screen.getByRole('button', { name: 'Scroll tabs right' })).toBeTruthy()
    // Clear of the 20 px fade inside the 200 px row (150), then of the fade
    // again once the arrows took 56 px of it (206).
    const row = screen.getByRole('tab', { name: 'Security' }).parentElement as HTMLElement
    expect(row.scrollLeft).toBe(206)
  })

  it('never scrolls the page', () => {
    vi.stubGlobal('ResizeObserver', ObserverStub)
    const intoView = vi.fn()
    Element.prototype.scrollIntoView = intoView
    const scrollTo = vi.fn()
    vi.stubGlobal('scrollTo', scrollTo)
    layOut()

    render(<ScrollableTabs tabs={TABS} active="security" onChange={() => {}} label="Sections" idBase="t" />)

    expect(intoView).not.toHaveBeenCalled()
    expect(scrollTo).not.toHaveBeenCalled()
  })
})

// ─── A tab list a screen reader and a keyboard know ─────────────────────────
function Host({ onChange = () => {} }: { onChange?: (id: Tab) => void }) {
  const [tab, setTab] = useState<Tab>('general')
  return (
    <>
      <ScrollableTabs tabs={TABS} active={tab} onChange={(id) => { setTab(id); onChange(id) }} label="Sections" idBase="t" />
      <div role="tabpanel" id={`t-panel-${tab}`} aria-labelledby={`t-tab-${tab}`}>{tab} page</div>
    </>
  )
}

describe('ScrollableTabs as a tab list', () => {
  it('is a named tab list whose chosen tab is selected and names its panel', () => {
    vi.stubGlobal('ResizeObserver', ObserverStub)
    render(<Host />)
    const list = screen.getByRole('tablist', { name: 'Sections' })
    const tabs = screen.getAllByRole('tab')
    expect(tabs.map((t) => t.textContent)).toEqual(TABS.map((t) => t.label))
    for (const t of tabs) expect(list).toContainElement(t)
    const chosen = screen.getByRole('tab', { selected: true })
    expect(chosen).toHaveTextContent('General')
    expect(screen.getByRole('tabpanel', { name: 'General' })).toHaveTextContent('general page')
    expect(chosen.getAttribute('aria-controls')).toBe('t-panel-general')
    // One tab in the Tab order: the chosen one.
    expect(tabs.filter((t) => t.tabIndex === 0)).toEqual([chosen])
  })

  it('moves the focus with the arrows, wrapping, and Home and End, and chooses with Enter alone', () => {
    vi.stubGlobal('ResizeObserver', ObserverStub)
    const changed = vi.fn()
    render(<Host onChange={changed} />)
    const tab = (name: string) => screen.getByRole('tab', { name })
    tab('General').focus()
    fireEvent.keyDown(tab('General'), { key: 'ArrowRight' })
    expect(tab('AI Engines')).toHaveFocus()
    expect(tab('AI Engines').tabIndex).toBe(0)
    expect(tab('General').tabIndex).toBe(-1)
    expect(changed).not.toHaveBeenCalled()
    fireEvent.keyDown(tab('AI Engines'), { key: 'ArrowLeft' })
    fireEvent.keyDown(tab('General'), { key: 'ArrowLeft' })
    expect(tab('System Settings')).toHaveFocus()
    fireEvent.keyDown(tab('System Settings'), { key: 'Home' })
    expect(tab('General')).toHaveFocus()
    fireEvent.keyDown(tab('General'), { key: 'End' })
    expect(tab('System Settings')).toHaveFocus()
    // Right on the last tab wraps to the first, as Left on the first does.
    fireEvent.keyDown(tab('System Settings'), { key: 'ArrowRight' })
    expect(tab('General')).toHaveFocus()
    fireEvent.keyDown(tab('General'), { key: 'End' })
    expect(screen.getByRole('tab', { selected: true })).toHaveTextContent('General')
    // A button's Enter is its click: it chooses the focused tab.
    fireEvent.click(tab('System Settings'))
    expect(changed).toHaveBeenCalledWith('system')
    expect(screen.getByRole('tab', { selected: true })).toHaveTextContent('System Settings')
    expect(screen.getByRole('tabpanel', { name: 'System Settings' })).toBeInTheDocument()
  })

  it('gives the Tab order back to the chosen tab when the focus leaves', () => {
    vi.stubGlobal('ResizeObserver', ObserverStub)
    render(<><Host /><button>After</button></>)
    const tab = (name: string) => screen.getByRole('tab', { name })
    tab('General').focus()
    fireEvent.keyDown(tab('General'), { key: 'ArrowRight' })
    fireEvent.blur(tab('AI Engines'), { relatedTarget: screen.getByRole('button', { name: 'After' }) })
    expect(tab('General').tabIndex).toBe(0)
    expect(tab('AI Engines').tabIndex).toBe(-1)
  })

  it('keeps the focus ring inside the scrolling row', () => {
    vi.stubGlobal('ResizeObserver', ObserverStub)
    render(<Host />)
    expect(screen.getByRole('tablist').className.split(' ')).toContain('p-0.5')
  })
})

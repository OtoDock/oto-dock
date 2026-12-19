// The jobs badge's list: the design system's panel (usePortalMenu), so it
// stays on the screen and in the chat column, a menu by its roles, and gone
// with the last job.

import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

import ToolJobsBadge from '@/components/chat/ToolJobsBadge'
import type { ToolJobView } from '@/lib/toolJobs'

const job = (id: string, title: string, person = 'ana'): ToolJobView =>
  ({ id, title, state: 'handed_on', fraction: null, message: '', person, setUpBy: '' })

interface Box { left: number; top: number; width: number; height: number }

const rect = ({ left, top, width, height }: Box) => ({
  left, top, width, height, right: left + width, bottom: top + height, x: left, y: top, toJSON: () => ({}),
}) as DOMRect

/** jsdom lays nothing out: the badge's box, the list's size and the window
 *  are set here. */
function lay(button: Box, panel: { width: number; height: number }, viewport: { width: number; height: number }) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: viewport.width })
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: viewport.height })
  vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
    if (this.getAttribute('role') === 'menu') return rect({ left: 0, top: 0, ...panel })
    if (this.getAttribute('aria-haspopup') === 'menu') return rect(button)
    return rect({ left: 0, top: 0, width: 0, height: 0 })
  })
}

const width = window.innerWidth
const height = window.innerHeight
afterEach(() => {
  vi.restoreAllMocks()
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width })
  Object.defineProperty(window, 'innerHeight', { configurable: true, value: height })
})

async function opened(): Promise<HTMLElement> {
  fireEvent.click(screen.getByRole('button', { name: /Job/ }))
  const menu = await screen.findByRole('menu')
  await waitFor(() => expect(menu.style.visibility).toBe('visible'))
  return menu
}

const at = (menu: HTMLElement) => ({ left: parseFloat(menu.style.left), top: parseFloat(menu.style.top) })
const focused = () => document.activeElement

describe('ToolJobsBadge', () => {
  it('opens into the chat column from the badge at 1360 px with the sidebar open', async () => {
    // The sidebar ends at 256 px; the badge sits in the status row after it.
    lay({ left: 270, top: 840, width: 60, height: 22 }, { width: 256, height: 80 }, { width: 1360, height: 900 })
    render(<ToolJobsBadge jobs={[job('a', 'video render')]} cancel={async () => {}} mySub="ana" canManage={false} />)
    const menu = await opened()
    expect(at(menu)).toEqual({ left: 270, top: 840 - 4 - 80 })      // never left of the badge, above it
    expect(menu.style.position).toBe('fixed')
    expect(menu.parentElement).toBe(document.body)                  // no column clips it
  })

  it.each([
    ['the floated pill', true, 300],
    ['the phone row', false, 300],
    ['a floated pill at the left', true, 20],
  ])('%s at 390 px stays 8 px inside the screen', async (_name, float, left) => {
    lay({ left, top: 700, width: 52, height: 22 }, { width: 256, height: 80 }, { width: 390, height: 844 })
    render(<ToolJobsBadge jobs={[job('a', 'video render')]} cancel={async () => {}} mySub="ana" canManage={false}
      float={float} compact={false} />)
    const place = at(await opened())
    expect(place.left).toBeGreaterThanOrEqual(8)
    expect(place.left + 256).toBeLessThanOrEqual(390 - 8)
  })

  it('is a menu named by the badge: the titles first, a Cancel named by its job', async () => {
    lay({ left: 270, top: 840, width: 60, height: 22 }, { width: 256, height: 80 }, { width: 1360, height: 900 })
    const cancel = vi.fn(async () => {})
    render(<ToolJobsBadge jobs={[job('a', 'video render'), job('b', 'footage log', 'nikos')]} cancel={cancel}
      mySub="ana" canManage={false} />)
    expect(screen.getByRole('button', { name: '2 Jobs' })).toHaveAttribute('aria-haspopup', 'menu')
    const menu = await opened()
    expect(menu).toHaveAccessibleName('2 Jobs')
    const items = within(menu).getAllByRole('menuitem')
    expect(items.map((i) => i.getAttribute('aria-label') ?? i.textContent))
      .toEqual(['video render', 'Cancel video render', 'footage log'])   // Nikos's job: no Cancel for Ana
    await waitFor(() => expect(focused()).toBe(items[0]))             // a title, never a Cancel
    fireEvent.keyDown(menu, { key: 'ArrowDown' })
    expect(focused()).toBe(items[1])
    fireEvent.click(items[1])
    expect(cancel).toHaveBeenCalledWith('a')
    expect(screen.getByRole('menu')).toBeTruthy()                     // the list stays open
  })

  it('a viewer who may cancel nothing reaches every title by the arrows', async () => {
    lay({ left: 270, top: 840, width: 60, height: 22 }, { width: 256, height: 80 }, { width: 1360, height: 900 })
    render(<ToolJobsBadge jobs={[job('a', 'video render', 'nikos'), job('b', 'footage log', 'nikos')]}
      cancel={async () => {}} mySub="ana" canManage={false} />)
    const menu = await opened()
    const items = within(menu).getAllByRole('menuitem')
    expect(items.map((i) => i.textContent)).toEqual(['video render', 'footage log'])
    await waitFor(() => expect(focused()).toBe(items[0]))
    fireEvent.keyDown(menu, { key: 'ArrowDown' })
    expect(focused()).toBe(items[1])
  })

  it('Escape and a press outside close it', async () => {
    lay({ left: 270, top: 840, width: 60, height: 22 }, { width: 256, height: 80 }, { width: 1360, height: 900 })
    render(<ToolJobsBadge jobs={[job('a', 'video render')]} cancel={async () => {}} mySub="ana" canManage={false} />)
    await opened()
    fireEvent.keyDown(document, { key: 'Escape' })
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
    await opened()
    fireEvent.mouseDown(document.body)
    await waitFor(() => expect(screen.queryByRole('menu')).toBeNull())
  })

  it('a job after the last one ended finds the list closed and leaves the focus where it is', async () => {
    lay({ left: 270, top: 840, width: 60, height: 22 }, { width: 256, height: 80 }, { width: 1360, height: 900 })
    const badge = (jobs: ToolJobView[]) => (
      <>
        <textarea aria-label="Message" />
        <ToolJobsBadge jobs={jobs} cancel={async () => {}} mySub="ana" canManage={false} />
      </>
    )
    const { rerender } = render(badge([job('a', 'video render')]))
    await opened()
    rerender(badge([]))                                   // the last job ended with the list open
    const composer = screen.getByRole('textbox', { name: 'Message' })
    composer.focus()
    rerender(badge([job('b', 'footage log')]))            // a new job comes while the person types
    await act(async () => { await new Promise((r) => setTimeout(r, 0)) })
    expect(screen.queryByRole('menu')).toBeNull()
    expect(screen.getByRole('button', { name: '1 Job' })).toHaveAttribute('aria-expanded', 'false')
    expect(focused()).toBe(composer)
  })
})

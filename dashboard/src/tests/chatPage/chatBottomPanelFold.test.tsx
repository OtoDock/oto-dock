// The chat's bottom panel folded while a docked app has the focus: its
// content stays mounted and inert, the pill comes once the content has left
// the layout, it says what the turn does as the message box does, carries the
// box's Stop only where the box offers one, marks a reply and a notice, keeps
// above a phone's home indicator, and opens with the focus in the box within
// the tap. At rest nothing between the composer's menus and the panel makes a
// stacking context, and the panel reports what the banners draw.

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, act } from '@testing-library/react'
import { useState, type ReactNode } from 'react'
import { ChatBottomPanel, type PanelFold, type PillTurn } from '@/pages/agent/chat/ChatComposerBar'
import { DURATION } from '@/components/chat/artifacts/motion'
import { STACKING } from '../ui/stacking'

type Over = Partial<Omit<PanelFold, 'folded' | 'onOpen'>> & { start?: boolean; onOpen?: () => void; banners?: ReactNode }

function Panel({ start = true, banners = null, ...fold }: Over) {
  const [folded, setFolded] = useState(start)
  return (
    <>
      <ChatBottomPanel fold={{
        draft: '', newReply: false, notice: false, ...fold, folded,
        onOpen: () => { fold.onOpen?.(); setFolded(false) },
      }}>
        <div data-chat-banners="">{banners}</div>
        <div data-composer-bar="">
          <div className="relative z-40" data-testid="composer">
            <textarea aria-label="box" defaultValue="" />
          </div>
        </div>
      </ChatBottomPanel>
      <button type="button" onClick={() => setFolded(true)}>fold</button>
    </>
  )
}

const pill = () => screen.getByRole('button', { name: /^Open the message box/ })

beforeEach(() => { vi.useFakeTimers() })
afterEach(() => { vi.useRealTimers() })

describe('ChatBottomPanel folded', () => {
  it('keeps the composer mounted, and the pill comes in the render the composer leaves', () => {
    render(<Panel start={false} />)
    const box = screen.getByLabelText('box') as HTMLTextAreaElement
    fireEvent.change(box, { target: { value: 'half a thought' } })
    fireEvent.click(screen.getByText('fold'))
    expect(box.closest('[inert]')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /^Open the message box/ })).toBeNull()   // fading in place
    act(() => { vi.advanceTimersByTime(DURATION.base) })
    expect(pill()).toBeTruthy()
    expect(box.closest('[data-fold]')!.className).toContain('h-0')
    expect(screen.getByLabelText('box')).toBe(box)
    expect(box.value).toBe('half a thought')
  })

  it('at rest nothing between the composer\'s layer and the panel makes a stacking context', () => {
    render(<Panel start={false} />)
    const panel = document.querySelector('[data-chat-bottom]')!
    for (let el = screen.getByTestId('composer').parentElement; el && el !== panel; el = el.parentElement) {
      expect(el.className).not.toMatch(STACKING)
    }
    // The panel itself: positioned without a layer of its own.
    expect(panel.className).not.toMatch(STACKING)
  })

  it('shows the draft\'s first line, else the box\'s words, inside its name', () => {
    const { unmount } = render(<Panel />)
    expect(pill().textContent).toContain('Type a message')
    unmount()
    render(<Panel draft={'first line\nsecond line'} />)
    expect(pill().textContent).toContain('first line')
    expect(pill().textContent).not.toContain('second line')
    expect(pill().getAttribute('aria-label')).toBeNull()
    expect(pill().getAttribute('aria-expanded')).toBeNull()
  })

  it.each<[PillTurn, string, boolean]>([
    ['working', 'Working', true],
    ['waiting', 'Needs you', false],
    ['stopping', 'Stopping…', false],
  ])('says what the turn does (%s) and offers Stop only while it works', (turn, words, stop) => {
    const onStop = vi.fn()
    render(<Panel turn={turn} onStop={onStop} />)
    expect(pill().textContent).toContain(words)
    expect(!!screen.queryByRole('button', { name: 'Stop' })).toBe(stop)
  })

  it('offers no Stop when the message box offers none', () => {
    render(<Panel turn="working" />)
    expect(screen.queryByRole('button', { name: 'Stop' })).toBeNull()
  })

  it('marks a reply that arrived and a notice above the box, and the status line says so', () => {
    render(<Panel turn="working" newReply notice />)
    expect(pill().textContent).toContain('New reply')
    expect(pill().textContent).toContain('Notice')
    expect(screen.getByRole('status').textContent)
      .toBe('A turn is running. A new reply arrived. A notice shows above the message box.')
  })

  it('mounts its status line before it has words, so the first state is heard', () => {
    render(<Panel start={false} turn="working" />)
    const status = screen.getByRole('status')
    expect(status.textContent).toBe('')
    fireEvent.click(screen.getByText('fold'))
    act(() => { vi.advanceTimersByTime(DURATION.base) })
    expect(screen.getByRole('status')).toBe(status)
    expect(status.textContent).toBe('A turn is running.')
  })

  it('keeps above a phone\'s home indicator', () => {
    render(<Panel />)
    expect(pill().closest('[data-composer-pill]')!.parentElement!.className)
      .toContain('pb-[max(0.5rem,env(safe-area-inset-bottom))]')
  })

  it('a tap opens it and puts the focus in the box within the tap', () => {
    const onOpen = vi.fn()
    render(<Panel onOpen={onOpen} />)
    fireEvent.click(pill())
    expect(onOpen).toHaveBeenCalledTimes(1)
    expect(document.activeElement).toBe(screen.getByLabelText('box'))
    expect(screen.getByLabelText('box').closest('[inert]')).toBeNull()
  })

  it('reports what the banners draw: a notice, and one with a button', async () => {
    const seen: Array<{ shown: boolean; asks: boolean }> = []
    const onNotices = (n: { shown: boolean; asks: boolean }) => { seen.push(n) }
    const { rerender } = render(<Panel start={false} onNotices={onNotices} />)
    // The observer reports after each change has landed.
    const step = (banners: ReactNode) => act(async () => {
      rerender(<Panel start={false} onNotices={onNotices} banners={banners} />)
      await Promise.resolve()
    })
    await step(<p>OtoDock is updating.</p>)
    await step(<div><p>Run it here?</p><button type="button">Move</button></div>)
    await step(null)
    expect(seen).toEqual([
      { shown: true, asks: false },
      { shown: true, asks: true },
      { shown: false, asks: false },
    ])
  })

  it('without a fold the panel draws as it always did', () => {
    render(<ChatBottomPanel><div data-composer-bar=""><textarea aria-label="box" /></div></ChatBottomPanel>)
    expect(screen.queryByRole('button', { name: /^Open the message box/ })).toBeNull()
    expect(screen.queryByRole('status')).toBeNull()
    expect(screen.getByLabelText('box').closest('[inert]')).toBeNull()
  })
})

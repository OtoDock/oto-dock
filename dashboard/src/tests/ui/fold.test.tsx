// The Fold (components/ui/Fold.tsx): at rest its content carries nothing that
// makes a stacking context, so the composer's menus rank above the document
// pane, the terminal's bar and the artifact windows beside the panel; the
// layout changes once each way (the stand-in comes in the render the content
// leaves, and goes in the render it returns); folded content stays mounted
// and inert. The content fades in from nothing: it is transparent with no
// transition first, and the transition arrives with its opacity (a transition
// in the first step eases down from opaque, and the content dips).

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, act } from '@testing-library/react'
import Fold from '@/components/ui/Fold'
import { DURATION } from '@/components/chat/artifacts/motion'
import { STACKING } from './stacking'

const content = () => screen.getByText('box').parentElement!

function Panel({ folded }: { folded: boolean }) {
  return <Fold folded={folded} standIn={<p>pill</p>}><span>box</span></Fold>
}

beforeEach(() => { vi.useFakeTimers() })
afterEach(() => { vi.useRealTimers() })

describe('Fold', () => {
  it('carries nothing that makes a stacking context at rest, before and after a fold', () => {
    const { rerender } = render(<Panel folded={false} />)
    const boxes = () => [content(), content().parentElement!]
    for (const el of boxes()) expect(el.className).not.toMatch(STACKING)
    rerender(<Panel folded />)
    act(() => { vi.advanceTimersByTime(DURATION.base) })
    rerender(<Panel folded={false} />)
    act(() => { vi.advanceTimersByTime(100) })     // the two frames of the fade in
    for (const el of boxes()) expect(el.className).not.toMatch(STACKING)
  })

  it('fades in place, then the content leaves the layout as the stand-in comes, in one render', () => {
    const { rerender } = render(<Panel folded={false} />)
    rerender(<Panel folded />)
    expect(screen.queryByText('pill')).toBeNull()                  // fading: the layout holds
    expect(content().parentElement!.className).not.toContain('h-0')
    expect(content().className).toContain('opacity-0')
    act(() => { vi.advanceTimersByTime(DURATION.base) })
    expect(screen.getByText('pill')).toBeTruthy()                  // one change: both at once
    expect(content().parentElement!.className).toContain('h-0')
  })

  it('opening takes the stand-in away as the content returns, focusable at once', () => {
    const { rerender } = render(<Panel folded />)
    expect(screen.getByText('pill')).toBeTruthy()
    expect(content().closest('[inert]')).toBeTruthy()
    rerender(<Panel folded={false} />)
    expect(screen.queryByText('pill')).toBeNull()
    expect(content().parentElement!.className).not.toContain('h-0')
    expect(content().closest('[inert]')).toBeNull()
  })

  it('opens transparent with no transition, then fades in with one', () => {
    const { rerender } = render(<Panel folded />)
    rerender(<Panel folded={false} />)
    expect(content().className).toContain('opacity-0')
    expect(content().className).not.toContain('transition')
    act(() => { vi.advanceTimersByTime(100) })     // the two frames
    expect(content().className).toContain('transition-[opacity,translate]')
    expect(content().className).not.toContain('opacity-0')
  })

  it('folds with the transition and its opacity together', () => {
    const { rerender } = render(<Panel folded={false} />)
    rerender(<Panel folded />)
    expect(content().className).toContain('transition-[opacity,translate]')
    expect(content().className).toContain('opacity-0')
  })

  it('reopened in the middle of its fade, goes on from where it is', () => {
    const { rerender } = render(<Panel folded={false} />)
    rerender(<Panel folded />)
    act(() => { vi.advanceTimersByTime(DURATION.base / 2) })
    rerender(<Panel folded={false} />)
    expect(content().className).not.toContain('opacity-0')
    expect(screen.queryByText('pill')).toBeNull()
  })

  it('keeps its content mounted while folded', () => {
    const { rerender } = render(<Panel folded={false} />)
    const before = screen.getByText('box')
    rerender(<Panel folded />)
    act(() => { vi.advanceTimersByTime(DURATION.base) })
    expect(screen.getByText('box')).toBe(before)
  })
})

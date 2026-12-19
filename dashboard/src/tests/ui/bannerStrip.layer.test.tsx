import { describe, it, expect } from 'vitest'
import { render } from '@testing-library/react'
import ResponsiveDrawer from '@/components/ui/ResponsiveDrawer'
import { BANNER_STRIP } from '@/components/admin/bannerStrip'

// The level a class list puts an element at (`z-30`), or NaN without one.
function level(className: string): number {
  const m = /(?:^|\s)z-(\d+)(?:\s|$)/.exec(className)
  return m ? Number(m[1]) : NaN
}

describe('the admin strip and the phone drawer', () => {
  it('an open drawer and its scrim sit over the strip, so the chat list top stays reachable', () => {
    const { container } = render(
      <ResponsiveDrawer open onClose={() => {}}>
        <button type="button">New Chat</button>
      </ResponsiveDrawer>,
    )
    const [scrim, panel] = Array.from(container.children) as HTMLElement[]
    const strip = level(BANNER_STRIP)
    expect(strip).toBeGreaterThan(20)
    expect(level(scrim.className)).toBeGreaterThan(strip)
    expect(level(panel.className)).toBeGreaterThan(level(scrim.className))
  })
})

/**
 * The set-aside line (`system` row, subtype `set_aside`): at a boot that did
 * not catch up, what waited in the chat was not sent, and the server's
 * sentence says why.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import SystemEvent from '@/components/chat/SystemEvent'
import { SYSTEM_SUBTYPE } from '@/api/wireEvents'

describe('the set-aside line', () => {
  it('says what was not sent and why', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.SET_ASIDE}
                        message="The platform was restored from a backup. A result that waited here was not sent." />)
    expect(screen.getByTestId('set-aside')).toBeTruthy()
    expect(screen.getByText('Not sent')).toBeTruthy()
    expect(screen.getByText(/restored from a backup/)).toBeTruthy()
  })

  it('takes the amber of the other cards of what was not sent', () => {
    const { container } = render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT} reason="queued" message="hi" />)
    const undelivered = (container.firstElementChild as HTMLElement).className
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.SET_ASIDE} message="A result that waited here was not sent." />)
    expect(screen.getByTestId('set-aside').className).toBe(undelivered)
    expect(undelivered).toContain('bg-status-warning-bg')
  })
})

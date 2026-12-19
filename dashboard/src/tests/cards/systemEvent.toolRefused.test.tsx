/**
 * The refused-key line (`system` row, subtype `tool_refused`): a tool's
 * server refused the key or the account the platform added, and the
 * server's sentence names the tool and who can fix it.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import SystemEvent from '@/components/chat/SystemEvent'
import { SYSTEM_SUBTYPE } from '@/api/wireEvents'

describe('the refused-key line', () => {
  it('says a tool could not sign in, with the sentence beneath', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.TOOL_REFUSED}
                        message="Ledger refused the saved key. The person who saved it can paste a new one in User Settings, Integrations." />)
    expect(screen.getByTestId('tool-refused')).toBeTruthy()
    expect(screen.getByText('A tool could not sign in')).toBeTruthy()
    expect(screen.getByText(/Ledger refused the saved key/)).toBeTruthy()
  })

  it('takes the amber of a notice that asks someone to act', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.TOOL_REFUSED} message="Ledger refused its key." />)
    expect(screen.getByTestId('tool-refused').className).toContain('bg-status-warning-bg')
  })
})

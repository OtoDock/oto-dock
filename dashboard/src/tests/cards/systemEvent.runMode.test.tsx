/**
 * The run's mode line (`system` row, subtype `run_mode`): a task on Auto
 * whose engine has no reviewer, so anything that is not clearly safe is refused, and
 * the server's sentence says why.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import SystemEvent from '@/components/chat/SystemEvent'
import { SYSTEM_SUBTYPE } from '@/api/wireEvents'

describe("the run's mode line", () => {
  it('says the run has no review and why', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.RUN_MODE}
                        message="Auto needs an engine with its own review, and Direct LLM API has none. Anything that is not clearly safe is refused." />)
    expect(screen.getByTestId('run-mode')).toBeTruthy()
    expect(screen.getByText('This run has no review')).toBeTruthy()
    expect(screen.getByText(/Direct LLM API has none/)).toBeTruthy()
  })
})

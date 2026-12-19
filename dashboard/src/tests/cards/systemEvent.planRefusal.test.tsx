/**
 * A hosted install's plan refuses a start (a paused agent, a person with no
 * seat): the chat shows the server's own sentence, the only thing a person
 * sees of the refusal, under the start's card and never a setup card.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import SystemEvent from '@/components/chat/SystemEvent'
import { warmupFailSubtype } from '@/hooks/useChatStream'

const PAUSED = 'This agent is paused: the current plan allows fewer agents than this OtoDock has. '
  + 'The owner changes the plan on the OtoDock website.'
const NO_SEAT = 'The person this belongs to has no seat on the current plan, so it does not run.'

describe("a plan's refusal of a start", () => {
  it.each([['agent_paused', PAUSED], ['no_seat', NO_SEAT]])('shows the sentence of %s', (reason, sentence) => {
    render(<SystemEvent subtype={warmupFailSubtype(reason)} reason={reason} message={sentence} />)
    expect(screen.getByText('Couldn’t start the session')).toBeTruthy()
    expect(screen.getByText(sentence)).toBeTruthy()
    expect(screen.queryByText('Connect an AI engine')).toBeNull()
  })
})

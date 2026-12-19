/**
 * Whose turn runs on a shared chat, as the composer shows it: the line and
 * Send off for everyone else, Stop for the turn's person, the person who set
 * up a turn of no person, and a manager. The server refuses either way: this
 * only says so before anyone tries.
 */
import { describe, it, expect, beforeEach } from 'vitest'
import { act, renderHook } from '@testing-library/react'

import { turnHold, useTurnHolder } from './useTurnHolder'
import { useTurnHolderStore } from '../../store/turnHolderStore'

const MARIA = { sub: 'sub-maria', name: 'Maria', by: '',
  line: 'Maria is working in this chat. Please wait until the agent has finished.' }
const AGENTS_OWN = { sub: '', name: 'Front Desk', by: 'sub-nikos',
  line: 'Front Desk is working in this chat. Please wait until the agent has finished.' }

describe('turnHold', () => {
  it('shows nothing when no turn runs, on a chat nobody shares, or on the person\'s own turn', () => {
    const free = { line: null, sendLocked: false, mayStop: true }
    expect(turnHold(undefined, 'sub-nikos', false, true)).toEqual(free)
    expect(turnHold(MARIA, 'sub-nikos', false, false)).toEqual(free)
    expect(turnHold(MARIA, 'sub-maria', false, true)).toEqual(free)
  })

  it('names the person for everyone else, with Send off and no Stop', () => {
    expect(turnHold(MARIA, 'sub-nikos', false, true)).toEqual({
      line: 'Maria is working in this chat. Please wait until the agent has finished.',
      sendLocked: true, mayStop: false,
    })
  })

  it('shows the server\'s sentence as it is, a meeting\'s included', () => {
    const said = 'Maria is running a meeting in this chat. Please wait until the meeting has ended.'
    expect(turnHold({ ...MARIA, meeting: true, line: said }, 'sub-nikos', false, true).line).toBe(said)
    expect(turnHold({ ...MARIA, line: 'Any words the server sends.' }, 'sub-nikos', false, true).line)
      .toBe('Any words the server sends.')
  })

  it('shows a refusal in place of the line, with Send still off', () => {
    const said = 'Maria is working in this chat. Only Maria or a manager of this agent can stop the agent.'
    expect(turnHold(MARIA, 'sub-nikos', false, true, said)).toEqual({
      line: said, sendLocked: true, mayStop: false,
    })
  })

  it('lets a manager stop a turn that hangs, and nothing more', () => {
    const held = turnHold(MARIA, 'sub-root', true, true)
    expect(held.mayStop).toBe(true)
    expect(held.sendLocked).toBe(true)
    expect(held.line).toBe('Maria is working in this chat. Please wait until the agent has finished.')
  })

  it('names the agent on its own turn, and leaves the person who set it up their composer and Stop', () => {
    expect(turnHold(AGENTS_OWN, 'sub-maria', false, true)).toEqual({
      line: 'Front Desk is working in this chat. Please wait until the agent has finished.',
      sendLocked: true, mayStop: false,
    })
    expect(turnHold(AGENTS_OWN, 'sub-nikos', false, true)).toEqual({
      line: null, sendLocked: false, mayStop: true,
    })
  })
})

describe('useTurnHolder', () => {
  beforeEach(() => { useTurnHolderStore.setState({ byChat: {}, refusals: {} }) })

  it('follows the store: a turn start names the person, its end clears it', () => {
    const { result } = renderHook(() => useTurnHolder('c1', 'sub-nikos', false, true))
    expect(result.current.line).toBeNull()
    act(() => useTurnHolderStore.getState().note('c1', MARIA))
    expect(result.current.line).toBe('Maria is working in this chat. Please wait until the agent has finished.')
    act(() => useTurnHolderStore.getState().clear('c1'))
    expect(result.current.line).toBeNull()
  })

  it('a history with no turn_for clears the chat (no turn runs, or a chat nobody shares)', () => {
    useTurnHolderStore.getState().note('c2', MARIA)
    useTurnHolderStore.getState().note('c2', undefined)
    expect(useTurnHolderStore.getState().byChat).toEqual({})
    useTurnHolderStore.getState().note('', MARIA)
    expect(useTurnHolderStore.getState().byChat).toEqual({})
  })
})

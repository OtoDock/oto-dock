/**
 * The undelivered-input card (`system` row, subtype `undelivered_input`):
 * a message from the chat's queue (any reason) says it was not sent and
 * why; a starting terminal's abandoned text keeps the cautious wording. A
 * long text folds to its first three lines and opens with the chat's own
 * fold, and Copy takes it whole, folded or not.
 */
import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import SystemEvent from '@/components/chat/SystemEvent'
import { SYSTEM_SUBTYPE, UNDELIVERED_REASON, type SystemFrame } from '@/api/wireEvents'
import { eventToBlock, liveBlockToMessageBlock } from '@/lib/messageBlocks'

describe('the undelivered-input card', () => {
  it('says a queued message was not sent', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT} reason={UNDELIVERED_REASON.QUEUED}
                        message={'first\n\nsecond'} />)
    expect(screen.getByText('This message was not sent')).toBeTruthy()
    expect(screen.getByText('The agent did not get it. Copy it and send it again.')).toBeTruthy()
    expect(screen.getByText(/first\s+second/)).toBeTruthy()
  })

  it('says why a message behind a failed or stopped turn was not sent', () => {
    const { unmount } = render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT}
                                            reason={UNDELIVERED_REASON.TURN_FAILED} message="one" />)
    expect(screen.getByText('This message was not sent')).toBeTruthy()
    expect(screen.getByText(/queued behind a turn that ended early/)).toBeTruthy()
    unmount()
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT}
                        reason={UNDELIVERED_REASON.STOPPED} message="two" />)
    expect(screen.getByText('This message was not sent')).toBeTruthy()
    expect(screen.getByText(/queued when the turn was stopped/)).toBeTruthy()
    expect(screen.queryByText(/typed while the session was starting/)).toBeNull()
  })

  it('says a steered message may not have been read when the agent stopped after it', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT} reason={UNDELIVERED_REASON.NOT_READ}
                        message="steer me" />)
    expect(screen.getByText('This message may not have reached the agent')).toBeTruthy()
    expect(screen.getByText(
      'The agent stopped before answering it. Send it again if you still need it.')).toBeTruthy()
    expect(screen.queryByText(/typed while the session was starting/)).toBeNull()
    expect(screen.getByText('steer me')).toBeTruthy()
  })

  it("keeps the terminal's cautious wording without a reason", () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT} message="lost prompt" />)
    expect(screen.getByText('This message may not have reached the agent')).toBeTruthy()
    expect(screen.getByText(/typed while the session was starting/)).toBeTruthy()
  })

  it('keeps its reason through a history row and a live block, so a reload says the same', () => {
    const evt: SystemFrame = { type: 'system', subtype: SYSTEM_SUBTYPE.UNDELIVERED_INPUT,
                  reason: UNDELIVERED_REASON.QUEUED, message: 'hello' }
    expect(eventToBlock(evt)).toMatchObject({ type: 'system', reason: UNDELIVERED_REASON.QUEUED })
    expect(liveBlockToMessageBlock(evt)).toMatchObject({ type: 'system', reason: UNDELIVERED_REASON.QUEUED })
  })
})

const LINE = 20
let contentHeight = 0

const realStyle = window.getComputedStyle
beforeEach(() => {
  contentHeight = 0
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.spyOn(window, 'getComputedStyle').mockImplementation((el, pseudo) => {
    const style = realStyle(el, pseudo)
    if ((el as HTMLElement).dataset?.testid === 'undelivered-text') {
      return { ...style, lineHeight: `${LINE}px` } as CSSStyleDeclaration
    }
    return style
  })
  Object.defineProperty(HTMLElement.prototype, 'scrollHeight', {
    configurable: true,
    get(this: HTMLElement) { return this.dataset.testid === 'undelivered-text' ? contentHeight : 0 },
  })
})
afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const LONG = Array.from({ length: 12 }, (_, i) => `step ${i + 1} of the long request`).join('\n')
const textBox = () => screen.getByTestId('undelivered-text')

describe("the undelivered-input card's text", () => {
  it('past four lines shows three under Show more, and opens and folds again', () => {
    contentHeight = 12 * LINE
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT} reason={UNDELIVERED_REASON.QUEUED} message={LONG} />)
    expect(textBox().style.maxHeight).toBe(`${3 * LINE}px`)
    fireEvent.click(screen.getByRole('button', { name: 'Show more' }))
    expect(textBox().style.maxHeight).toBe('')
    const less = screen.getByRole('button', { name: 'Show less' })
    expect(less).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(less)
    expect(textBox().style.maxHeight).toBe(`${3 * LINE}px`)
  })

  it('four lines or fewer show whole, with no control', () => {
    contentHeight = 4 * LINE
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT} message="lost prompt" />)
    expect(textBox().style.maxHeight).toBe('')
    expect(screen.queryByRole('button', { name: /Show/ })).toBeNull()
  })

  it('Copy hands over the whole text while it is folded', async () => {
    contentHeight = 12 * LINE
    const writeText = vi.fn().mockResolvedValue(undefined)
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } })
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.UNDELIVERED_INPUT} reason={UNDELIVERED_REASON.STOPPED} message={LONG} />)
    expect(screen.getByRole('button', { name: 'Show more' })).toBeTruthy()
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Copy' })) })
    expect(writeText).toHaveBeenCalledWith(LONG)
    expect(screen.getByRole('button', { name: 'Copied' })).toBeTruthy()
  })
})

describe('the machine-reconnecting line', () => {
  it('names why the turn was not sent', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.MACHINE_RECONNECTING}
                        message="Not sent: the machine running this chat is reconnecting. Send it again once it is back." />)
    expect(screen.getByTestId('machine-reconnecting')).toBeTruthy()
    expect(screen.getByText('The machine is reconnecting')).toBeTruthy()
    expect(screen.getByText(/Send it again once it is back/)).toBeTruthy()
  })

  it('tells a machine that is not answering from one that is reconnecting', () => {
    render(<SystemEvent subtype={SYSTEM_SUBTYPE.MACHINE_NOT_ANSWERING}
                        message="Not sent: the machine running this chat is not answering. Send it again in a moment." />)
    expect(screen.getByTestId('machine-not-answering')).toBeTruthy()
    expect(screen.getByText('The machine is not answering')).toBeTruthy()
    expect(screen.queryByText('The machine is reconnecting')).toBeNull()
  })
})

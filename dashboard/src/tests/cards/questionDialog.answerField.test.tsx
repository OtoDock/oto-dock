// The question card's free answer: a box that grows with its text to six
// lines, with the composer's own dictation button (VoiceControl, its language
// hold aside here) for a signed-in person who may send, where dictation is
// available; dictated words land in the box, a tap in the box stops the
// dictation and keeps its words until the person edits (then the late words
// drop), the next question or a Submit closes the microphone and drops its
// tail, words that arrive after the box left are dropped, and a dropped
// connection takes the button's taps, never the dictation.

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, act } from '@testing-library/react'

type Handlers = {
  onInterim?: (t: string) => void
  onFinal?: (t: string) => void
  onActive?: (active: boolean) => void
}

const h = vi.hoisted(() => ({
  user: { sub: 'u1' } as Record<string, unknown> | null,
  available: true,
  handlers: {} as Handlers,
  stop: vi.fn(),
}))

vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: h.user }) }))
vi.mock('@/components/chat/SttLanguageMenu', () => ({ SttLanguageMenu: () => null }))
vi.mock('@/hooks/useSpeechSession', () => ({
  useSpeechSession: (handlers: Handlers) => {
    h.handlers = handlers
    return { status: 'idle', available: h.available, start: vi.fn(), stop: h.stop, toggle: vi.fn() }
  },
}))

import QuestionDialog from '@/components/chat/plan/QuestionDialog'
import QuestionAnswerField from '@/components/chat/plan/QuestionAnswerField'
import { rowsPx } from '@/hooks/useComposerHeight'

const ONE = { questions: [{ id: 'why', question: 'Why?', isOther: true }] }
const TWO = {
  questions: [
    { id: 'a', header: 'First', question: 'First?', isOther: true },
    { id: 'b', header: 'Second', question: 'Second?', isOther: true },
  ],
}

const box = () => screen.getByLabelText('Your answer') as HTMLTextAreaElement

const MIC = 'Dictate. Hold to pick the language.'

function card(input: unknown = ONE, micLocked = false, micDisabled = false) {
  return render(<QuestionDialog toolInput={input} requestId="req-1" onAnswer={vi.fn()} onAnswerStructured={vi.fn()} micLocked={micLocked} micDisabled={micDisabled} />)
}

describe('QuestionDialog answer field', () => {
  beforeEach(() => {
    h.user = { sub: 'u1' }
    h.available = true
    h.handlers = {}
    h.stop = vi.fn()
  })

  it('grows with its text to six lines, then scrolls', () => {
    // jsdom lays nothing out: rowsPx's 20 px lines, a scroll height from the
    // text's lines.
    const lines = (ta: HTMLTextAreaElement) => ta.value.split('\n').length
    const spy = vi.spyOn(HTMLTextAreaElement.prototype, 'scrollHeight', 'get')
      .mockImplementation(function (this: HTMLTextAreaElement) { return lines(this) * 20 + 16 })
    card()
    expect(box().tagName).toBe('TEXTAREA')
    fireEvent.change(box(), { target: { value: 'one\ntwo' } })
    expect(box().style.height).toBe('56px')
    expect(box().style.overflowY).toBe('hidden')
    fireEvent.change(box(), { target: { value: Array.from({ length: 10 }, (_, i) => `line ${i}`).join('\n') } })
    expect(box().style.height).toBe(`${rowsPx(box(), 6)}px`)
    expect(box().style.overflowY).toBe('auto')
    spy.mockRestore()
  })

  it('puts dictated words in the box, after what was typed', () => {
    card()
    fireEvent.change(box(), { target: { value: 'Note:' } })
    expect(screen.getByTitle(MIC)).toBeTruthy()
    act(() => { h.handlers.onActive?.(true) })
    act(() => { h.handlers.onInterim?.('blue') })
    expect(box().value).toBe('Note: blue')
    act(() => { h.handlers.onFinal?.('blue and green') })
    expect(box().value).toBe('Note: blue and green')
  })

  it('a tap in the box stops the dictation and keeps its words', () => {
    card()
    act(() => { box().focus() })
    expect(h.stop).toHaveBeenCalled()
    const calls = h.stop.mock.calls
    expect(calls[calls.length - 1]?.[0]).not.toBe(true)
  })

  it('drops the stopped dictation\'s late words once the person edited the box', () => {
    card()
    act(() => { h.handlers.onActive?.(true) })
    act(() => { h.handlers.onInterim?.('the blue on') })
    act(() => { box().focus() })
    act(() => { h.handlers.onActive?.(false) })            // the stop the tap made
    fireEvent.change(box(), { target: { value: 'the blue one' } })
    act(() => { h.handlers.onFinal?.('the blue on please') })
    expect(box().value).toBe('the blue one')
  })

  it('writes nothing once the box has left', () => {
    const onChange = vi.fn()
    const view = render(<QuestionAnswerField value="" onChange={onChange} placeholder="" fieldKey="req-1:0" stopSignal={0} />)
    act(() => { h.handlers.onActive?.(true) })
    act(() => { h.handlers.onInterim?.('late') })
    expect(onChange).toHaveBeenLastCalledWith('late')
    const { onFinal } = h.handlers
    view.unmount()
    onChange.mockClear()
    act(() => { onFinal?.('late words') })
    expect(onChange).not.toHaveBeenCalled()
  })

  it('takes no tap on the microphone while the connection is down, and keeps it shown', () => {
    card(ONE, false, true)
    const mic = screen.getByTitle(MIC) as HTMLButtonElement
    expect(mic.disabled).toBe(true)
    expect(h.stop).not.toHaveBeenCalled()
  })

  it('shows no microphone to someone who may not send in the chat now', () => {
    card(ONE, true)
    expect(box()).toBeTruthy()
    expect(screen.queryByTitle(MIC)).toBeNull()
  })

  it('shows no microphone to someone not signed in, or where dictation is not available', () => {
    h.user = null
    const first = card()
    expect(screen.queryByTitle(MIC)).toBeNull()
    first.unmount()
    h.user = { sub: 'u1' }
    h.available = false
    card()
    expect(screen.queryByTitle(MIC)).toBeNull()
    expect(box()).toBeTruthy()
  })

  it('keeps a secret masked on one line, with no microphone', () => {
    card({ questions: [{ id: 'pin', question: 'PIN?', isSecret: true }] })
    expect(screen.queryByLabelText('Your answer')).toBeNull()
    expect(document.querySelector('input[type="password"]')).toBeTruthy()
    expect(screen.queryByTitle(MIC)).toBeNull()
  })

  it('closes the microphone and drops its tail on the next question and on Submit', () => {
    card(TWO)
    const drops = () => h.stop.mock.calls.filter((c) => c[0] === true).length
    expect(drops()).toBe(0)
    fireEvent.change(box(), { target: { value: 'first' } })
    fireEvent.click(screen.getByText('Next'))
    expect(drops()).toBe(1)
    fireEvent.click(screen.getByText('Back'))
    expect(drops()).toBe(2)
    fireEvent.click(screen.getByText('Next'))
    fireEvent.change(box(), { target: { value: 'second' } })
    fireEvent.click(screen.getByText('Submit'))
    expect(drops()).toBe(4)
  })
})

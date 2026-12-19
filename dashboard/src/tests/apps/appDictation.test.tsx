import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import AppFrame from '@/components/apps/AppFrame'
import { DICTATION_BUSY, DICTATION_FOCUS_CHECK_MS, DICTATION_STILL_MS, dictationKey } from '@/components/apps/useAppDictation'
import type { PinnedApp } from '@/api/apps'

// Dictation into an app's field (components/apps/useAppDictation.tsx): the
// microphone is the platform's own button over a still field in a focused
// frame, the first use asks, and it ends on the host's own facts.

// The speech session: a start records, a stop goes idle at once; the test
// hands words in through the handlers the host passed.
const speech = vi.hoisted(() => ({
  available: true,
  handlers: null as null | { onFinal?: (t: string) => void; onInterim?: (t: string) => void },
  starts: 0,
  stops: [] as boolean[],
}))
vi.mock('@/hooks/useSpeechSession', async () => {
  const React = await vi.importActual<typeof import('react')>('react')
  return {
    SPEECH_IDLE: 'idle',
    useSpeechSession: (handlers: typeof speech.handlers) => {
      const [status, setStatus] = React.useState('idle')
      speech.handlers = handlers
      return {
        status,
        available: speech.available,
        start: async () => { speech.starts += 1; setStatus('recording') },
        stop: (discard?: boolean) => { speech.stops.push(!!discard); setStatus('idle') },
        toggle: () => {},
      }
    },
  }
})
// Another dictation of the page (the composer's) runs when `on`.
const composer = vi.hoisted(() => ({ on: false }))
vi.mock('@/audio/speechActivity', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/audio/speechActivity')>()),
  isDictationActive: () => composer.on,
}))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { sub: 'alice-sub', role: 'member', agent_roles: {} }, authConfig: { cloud: false } }),
}))
vi.mock('@/api/apps', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/apps')>()),
  useAppState: () => ({ data: undefined }),
}))
vi.mock('@/hooks/useActiveChats', () => ({ useActiveChats: () => [] }))

const app: PinnedApp = {
  id: 'app-1', slug: 'notes', title: 'Notes', scope: 'shared', position: 0,
  rel_path: 'workspace/apps/notes.html', updated_at: 't', actions: [], actions_sig: 'sig',
  actions_approved: true, approval_stale: false, can_approve: true, can_manage: true, hidden_for_me: false,
}

function renderFrame(props: Partial<Parameters<typeof AppFrame>[0]> = {}) {
  const qc = new QueryClient()
  const out = render(
    <QueryClientProvider client={qc}>
      <MemoryRouter><AppFrame app={app} agent="a1" {...props} /></MemoryRouter>
    </QueryClientProvider>,
  )
  const frame = out.container.querySelector('iframe') as HTMLIFrameElement
  const sent: Record<string, unknown>[] = []
  ;(frame.contentWindow as unknown as { postMessage: (m: Record<string, unknown>) => void }).postMessage = (m) => { sent.push(m) }
  return { ...out, frame, sent }
}

const post = (frame: HTMLIFrameElement, data: Record<string, unknown>) => act(() => {
  window.dispatchEvent(new MessageEvent('message', {
    data: { source: 'otodock-artifact', v: 1, ...data }, source: frame.contentWindow,
  }))
})
const RECT = { x: 10, y: 20, w: 200, h: 40 }

// The frame holds the focus while `focused` says so.
let focused: HTMLElement | null = null
const tick = (ms: number) => act(() => { vi.advanceTimersByTime(ms) })
const sentOf = (sent: Record<string, unknown>[], type: string) => sent.filter((m) => m.type === type)

describe('Dictation in an app field', () => {
  beforeEach(() => {
    vi.useFakeTimers()
    speech.available = true
    speech.starts = 0
    speech.stops = []
    composer.on = false
    focused = null
    window.localStorage.clear()
    vi.spyOn(document, 'activeElement', 'get').mockImplementation(() => focused ?? document.body)
    vi.spyOn(document, 'hasFocus').mockImplementation(() => true)
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('is offered after the page is ready, never read only, in a render, in a preview or with no speech', () => {
    const { frame, sent, unmount } = renderFrame()
    post(frame, { type: 'ready' })
    expect(sentOf(sent, 'dictation')).toEqual([{ source: 'otodock-host', type: 'dictation', available: true }])
    unmount()
    for (const props of [{ readOnly: true }, { renderSha: 'abc' }, { preview: true }]) {
      const r = renderFrame(props)
      post(r.frame, { type: 'ready' })
      expect(sentOf(r.sent, 'dictation')).toEqual([])
      r.unmount()
    }
    speech.available = false
    const r = renderFrame()
    post(r.frame, { type: 'ready' })
    expect(sentOf(r.sent, 'dictation')).toEqual([])
  })

  it('draws its button only over a field that stands still in a focused frame', () => {
    const { frame } = renderFrame()
    post(frame, { type: 'ready' })
    post(frame, { type: 'dictation_field', rect: RECT })
    tick(DICTATION_STILL_MS)
    expect(screen.queryByTestId('app-dictate-button')).toBeNull()
    focused = frame
    post(frame, { type: 'dictation_field', rect: RECT })
    tick(DICTATION_STILL_MS - 50)
    expect(screen.queryByTestId('app-dictate-button')).toBeNull()
    post(frame, { type: 'dictation_field', rect: { ...RECT, y: 60 } })
    tick(DICTATION_STILL_MS - 50)
    expect(screen.queryByTestId('app-dictate-button')).toBeNull()
    tick(60)
    expect(screen.getByTestId('app-dictate-button')).toBeTruthy()
    post(frame, { type: 'dictation_field', rect: null })
    expect(screen.queryByTestId('app-dictate-button')).toBeNull()
  })

  it('asks the first time, then starts at once, and the words go to the page that asked', () => {
    const { frame, sent } = renderFrame()
    focused = frame
    post(frame, { type: 'ready' })
    post(frame, { type: 'dictation_field', rect: RECT })
    tick(DICTATION_STILL_MS)
    fireEvent.click(screen.getByTestId('app-dictate-button'))
    expect(speech.starts).toBe(0)
    expect(screen.getByTestId('app-dictation-bar').textContent).toContain('Dictate into Notes?')
    fireEvent.click(screen.getByTestId('app-dictation-start'))
    expect(speech.starts).toBe(1)
    expect(window.localStorage.getItem(dictationKey('alice-sub', 'app-1'))).toBe('1')
    act(() => { speech.handlers?.onFinal?.('hello there') })
    expect(sentOf(sent, 'dictation_text')).toEqual([{ source: 'otodock-host', type: 'dictation_text', text: 'hello there', final: true }])
    fireEvent.click(screen.getByTestId('app-dictation-stop'))
    expect(speech.stops).toEqual([false])
    expect(sentOf(sent, 'dictation_end')).toHaveLength(1)
    // Later presses start at once.
    fireEvent.click(screen.getByTestId('app-dictate-button'))
    expect(speech.starts).toBe(2)
    expect(screen.queryByText('Dictate into Notes?')).toBeNull()
  })

  it('places no button for a window it never offered dictation to', () => {
    const { frame } = renderFrame()
    focused = frame
    post(frame, { type: 'dictation_field', rect: RECT })
    tick(DICTATION_STILL_MS)
    expect(screen.queryByTestId('app-dictate-button')).toBeNull()
  })

  it('sends no word to the frame once it loaded again, and ends the dictation', () => {
    window.localStorage.setItem(dictationKey('alice-sub', 'app-1'), '1')
    const { frame, sent } = renderFrame()
    focused = frame
    post(frame, { type: 'ready' })
    post(frame, { type: 'dictation_field', rect: RECT })
    tick(DICTATION_STILL_MS)
    fireEvent.click(screen.getByTestId('app-dictate-button'))
    act(() => { speech.handlers?.onFinal?.('before') })
    act(() => { fireEvent.load(frame) })
    act(() => { speech.handlers?.onFinal?.('after the reload') })
    expect(sentOf(sent, 'dictation_text').map((m) => m.text)).toEqual(['before'])
    expect(speech.stops).toEqual([true])
  })

  it('does nothing while another dictation runs, and no page message starts one', () => {
    window.localStorage.setItem(dictationKey('alice-sub', 'app-1'), '1')
    const { frame } = renderFrame()
    focused = frame
    post(frame, { type: 'ready' })
    post(frame, { type: 'dictate', start: true })
    post(frame, { type: 'dictation_start' })
    expect(speech.starts).toBe(0)
    post(frame, { type: 'dictation_field', rect: RECT })
    tick(DICTATION_STILL_MS)
    composer.on = true
    fireEvent.click(screen.getByTestId('app-dictate-button'))
    expect(speech.starts).toBe(0)
    expect(screen.getByTestId('app-dictation-bar').textContent).toContain(DICTATION_BUSY)
  })

  it('ends when the frame loses the focus, when the page is hidden and when the frame loads again', () => {
    window.localStorage.setItem(dictationKey('alice-sub', 'app-1'), '1')
    const { frame } = renderFrame()
    const begin = () => {
      focused = frame
      post(frame, { type: 'ready' })
      post(frame, { type: 'dictation_field', rect: RECT })
      tick(DICTATION_STILL_MS)
      fireEvent.click(screen.getByTestId('app-dictate-button'))
    }
    begin()
    focused = null
    tick(DICTATION_FOCUS_CHECK_MS)
    expect(speech.stops).toEqual([false])
    begin()
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(speech.stops).toEqual([false, false])
    vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('visible')
    begin()
    act(() => { fireEvent.load(frame) })
    tick(DICTATION_FOCUS_CHECK_MS)
    expect(speech.stops).toEqual([false, false, true])
  })
})

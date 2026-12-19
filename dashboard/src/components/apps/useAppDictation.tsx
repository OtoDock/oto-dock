import { useCallback, useEffect, useRef, useState, type ReactNode, type RefObject } from 'react'
import { isDictationActive } from '../../audio/speechActivity'
import { SPEECH_IDLE, useSpeechSession } from '../../hooks/useSpeechSession'
import { MicGlyph } from '../chat/MicGlyph'
import AppDictationBar from './AppDictationBar'
import { DICTATION_BAR, type DictationBarState } from './AppDictationBar.helpers'

/**
 * Dictation into an app's text field, for a person in the dashboard's own
 * host (`AppFrame`; a link's page never offers it). The page never starts the
 * microphone: a click inside the frame cannot be told from any other, so the
 * microphone button is the platform's own, drawn here over the field the page
 * reports, only while the frame holds the focus and that field stands still.
 *
 * Host → page: `dictation` {available} after the page's `ready`;
 * `dictation_text` {text, final, replace?} as the words come; `dictation_end`.
 * Page → host: `dictation_field` {rect} on focus of a text field and when it
 * moves, {rect: null} when none is focused. No message of the page starts or
 * keeps a dictation: it ends on the host's own facts (the bar's Stop, a second
 * press, the frame losing the focus, the page hidden, the frame loading again
 * or its window replaced, the speech service's limit).
 */

/** How long a reported field stands still before the button shows on it. */
export const DICTATION_STILL_MS = 300
/** How often a running dictation checks that its frame still holds the focus. */
export const DICTATION_FOCUS_CHECK_MS = 400
export const DICTATION_BUSY = 'Another dictation is on. Stop it first.'
const BUSY_SHOWN_MS = 4000
const BUTTON_PX = 28

/** The first use in an app asks once per person and app, kept in this browser
 *  (the frame's opaque origin cannot write it). */
export const dictationKey = (sub: string, appId: string) => `otodock-app-dictate:${sub}:${appId}`

interface Box { x: number; y: number; w: number; h: number }
/** Where the button sits over the frame, inside its box. */
interface Spot { left: number; top: number }

function asBox(v: unknown): Box | null {
  if (!v || typeof v !== 'object') return null
  const r = v as Record<string, unknown>
  const n = [r.x, r.y, r.w, r.h].map(Number)
  return n.every(Number.isFinite) && n[2] > 0 && n[3] > 0 ? { x: n[0], y: n[1], w: n[2], h: n[3] } : null
}

function remembered(key: string): boolean {
  try { return window.localStorage.getItem(key) === '1' } catch { return false }
}

function remember(key: string): void {
  try { window.localStorage.setItem(key, '1') } catch { /* asked again next time */ }
}

function postTo(win: Window, msg: Record<string, unknown>) {
  try { win.postMessage({ source: 'otodock-host', ...msg }, '*') } catch { /* frame gone */ }
}

export function useAppDictation({ iframeRef, loadsRef, appId, title, sub, allowed }: {
  iframeRef: RefObject<HTMLIFrameElement | null>
  /** The frame's load count: a session is bound to the load it began on. */
  loadsRef: RefObject<number>
  appId: string
  title: string
  sub: string
  /** A signed-in person's own host, not read only, not a render or a preview. */
  allowed: boolean
}): { handle: (win: Window, d: Record<string, unknown>) => boolean; offer: (win: Window) => void; node: ReactNode } {
  const [spot, setSpot] = useState<Spot | null>(null)
  // Whether a session of this frame runs (the ref is the callbacks' copy).
  const [bound, setBound] = useState(false)
  const [bar, setBar] = useState<{ state: DictationBarState; text?: string } | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const stillRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const busyRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const boundRef = useRef<{ win: Window; load: number } | null>(null)
  const readyWinRef = useRef<Window | null>(null)
  const offeredWinRef = useRef<Window | null>(null)

  const frameHolds = useCallback(
    () => !!iframeRef.current && document.activeElement === iframeRef.current && document.hasFocus(),
    [iframeRef],
  )
  // The window and the load a session began on, or null when the frame was
  // replaced or loaded again since.
  const boundWin = useCallback((): Window | null => {
    const b = boundRef.current
    if (!b || b.win !== iframeRef.current?.contentWindow || b.load !== loadsRef.current) return null
    return b.win
  }, [iframeRef, loadsRef])

  const speechRef = useRef<ReturnType<typeof useSpeechSession> | null>(null)
  const deliver = (msg: Record<string, unknown>) => {
    const win = boundWin()
    if (win) postTo(win, msg)
    else if (boundRef.current) speechRef.current?.stop(true)
  }
  const speech = useSpeechSession({
    onInterim: (text) => deliver({ type: 'dictation_text', text, final: false }),
    onFinal: (text) => deliver({ type: 'dictation_text', text, final: true }),
    onReplace: (text) => deliver({ type: 'dictation_text', text, final: false, replace: true }),
    onError: (message) => setBar({ state: DICTATION_BAR.ERROR, text: message }),
    onNotice: setNotice,
  })
  useEffect(() => { speechRef.current = speech })
  const running = speech.status !== SPEECH_IDLE && bound

  // The session went idle (stopped, its last words in): the page hears the end.
  useEffect(() => {
    if (speech.status !== SPEECH_IDLE || !boundRef.current) return
    const win = boundWin()
    boundRef.current = null
    setBound(false)
    setNotice(null)
    setBar((b) => (b?.state === DICTATION_BAR.LISTENING ? null : b))
    if (win) postTo(win, { type: 'dictation_end' })
  }, [speech.status, boundWin])

  // While it runs: the frame keeps the focus and the same document, and the
  // page stays shown, or the dictation ends.
  useEffect(() => {
    if (!running) return
    const check = () => {
      if (!boundWin()) speechRef.current?.stop(true)
      else if (!frameHolds() || document.visibilityState === 'hidden') speechRef.current?.stop()
    }
    const timer = setInterval(check, DICTATION_FOCUS_CHECK_MS)
    document.addEventListener('visibilitychange', check)
    return () => {
      clearInterval(timer)
      document.removeEventListener('visibilitychange', check)
    }
  }, [running, boundWin, frameHolds])

  useEffect(() => () => {
    if (stillRef.current) clearTimeout(stillRef.current)
    if (busyRef.current) clearTimeout(busyRef.current)
    if (boundRef.current) speechRef.current?.stop(true)
  }, [])

  const offerable = allowed && speech.available
  const offer = useCallback((win: Window) => {
    readyWinRef.current = win
    offeredWinRef.current = null
    setSpot(null)
    if (!offerable) return
    offeredWinRef.current = win
    postTo(win, { type: 'dictation', available: true })
  }, [offerable])
  // Speech that became available after the page said `ready`.
  useEffect(() => {
    const win = readyWinRef.current
    if (offerable && win && win === iframeRef.current?.contentWindow && offeredWinRef.current !== win) offer(win)
  }, [offerable, offer, iframeRef])

  const handle = useCallback((win: Window, d: Record<string, unknown>): boolean => {
    if (d.type !== 'dictation_field') return false
    if (!offerable || win !== offeredWinRef.current) return true
    if (stillRef.current) clearTimeout(stillRef.current)
    setSpot(null)
    const next = asBox(d.rect)
    if (!next) return true
    stillRef.current = setTimeout(() => {
      stillRef.current = null
      const frame = iframeRef.current
      if (!frame || !frameHolds() || win !== frame.contentWindow) return
      // At the field's end, kept inside the frame's box.
      setSpot({
        left: Math.max(0, Math.min(next.x + next.w - BUTTON_PX - 2, frame.clientWidth - BUTTON_PX)),
        top: Math.max(0, Math.min(next.y + (next.h - BUTTON_PX) / 2, frame.clientHeight - BUTTON_PX)),
      })
    }, DICTATION_STILL_MS)
    return true
  }, [offerable, frameHolds, iframeRef])

  const start = () => {
    const win = iframeRef.current?.contentWindow
    if (!win || !frameHolds()) return
    boundRef.current = { win, load: loadsRef.current ?? 0 }
    setBound(true)
    setBar({ state: DICTATION_BAR.LISTENING })
    void speech.start()
  }
  const press = () => {
    if (running) return speech.stop()
    if (isDictationActive()) {
      setBar({ state: DICTATION_BAR.BUSY, text: DICTATION_BUSY })
      if (busyRef.current) clearTimeout(busyRef.current)
      busyRef.current = setTimeout(() => setBar((b) => (b?.state === DICTATION_BAR.BUSY ? null : b)), BUSY_SHOWN_MS)
      return
    }
    if (remembered(dictationKey(sub, appId))) return start()
    setBar({ state: DICTATION_BAR.ASK })
  }

  const node = (
    <>
      {spot && offerable && (
        <button
          type="button"
          tabIndex={-1}
          onMouseDown={(e) => e.preventDefault()}
          onClick={press}
          aria-label={running ? 'Stop dictation' : 'Dictate into this field'}
          title={running ? 'Stop dictation' : 'Dictate'}
          data-testid="app-dictate-button"
          className={`absolute z-10 flex items-center justify-center rounded-control shadow-elevation-2 ${running
            ? 'bg-status-danger-bg text-status-danger-fg' : 'bg-surface-overlay text-secondary hover:text-primary'}`}
          style={{ left: spot.left, top: spot.top, width: BUTTON_PX, height: BUTTON_PX }}
        >
          <MicGlyph className="h-4 w-4" filled={running} />
        </button>
      )}
      {bar && (
        <AppDictationBar
          state={bar.state}
          title={title}
          text={bar.state === DICTATION_BAR.LISTENING ? notice : bar.text}
          onStart={() => { remember(dictationKey(sub, appId)); start() }}
          onNotNow={() => setBar(null)}
          onStop={() => speech.stop()}
        />
      )}
    </>
  )
  return { handle, offer, node }
}

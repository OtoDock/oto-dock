import Button from '../ui/Button'
import { POPOVER } from '../ui/classes'
import { DICTATION_BAR, type DictationBarState } from './AppDictationBar.helpers'

/**
 * The platform's own bar over an app's foot while a person dictates into one
 * of its fields (`useAppDictation`): the first time in an app it asks, then it
 * says that it listens, with the speech service's passing notice (the time
 * left near the limit) and Stop. Its buttons never take the focus from the
 * app's field.
 */

/** A press of one of the bar's buttons leaves the focus in the app's field. */
const keepFocus = (e: { preventDefault: () => void }) => e.preventDefault()

export default function AppDictationBar({ state, title, text, onStart, onNotNow, onStop }: {
  state: DictationBarState
  title: string
  /** The notice while listening, or the sentence of a refusal or an error. */
  text?: string | null
  onStart: () => void
  onNotNow: () => void
  onStop: () => void
}) {
  return (
    <div className="absolute inset-x-2 bottom-2 z-10" data-testid="app-dictation-bar">
      <div className={`flex flex-wrap items-center gap-2 px-3 py-2 text-xs ${POPOVER}`} role="status">
        {state === DICTATION_BAR.ASK && (
          <>
            <span className="text-secondary">
              Dictate into <span className="font-medium text-primary">{title}</span>? The app receives the words as you
              speak them.
            </span>
            <span className="ml-auto flex gap-1.5">
              <Button variant="primary" size="xs" onMouseDown={keepFocus} onClick={onStart} data-testid="app-dictation-start">
                Start
              </Button>
              <Button size="xs" onMouseDown={keepFocus} onClick={onNotNow}>
                Not now
              </Button>
            </span>
          </>
        )}
        {state === DICTATION_BAR.LISTENING && (
          <>
            <span className="flex items-center gap-1.5 text-primary">
              <span className="h-2 w-2 animate-pulse rounded-full bg-status-danger-fg motion-reduce:animate-none" aria-hidden />
              Listening
            </span>
            {text && <span className="text-secondary" data-testid="app-dictation-notice">{text}</span>}
            <Button className="ml-auto" size="xs" onMouseDown={keepFocus} onClick={onStop} data-testid="app-dictation-stop">
              Stop
            </Button>
          </>
        )}
        {(state === DICTATION_BAR.BUSY || state === DICTATION_BAR.ERROR) && (
          <>
            <span className={state === DICTATION_BAR.ERROR ? 'text-status-danger-fg' : 'text-secondary'}>{text}</span>
            <Button className="ml-auto" size="xs" onMouseDown={keepFocus} onClick={onNotNow} aria-label="Dismiss">
              ×
            </Button>
          </>
        )}
      </div>
    </div>
  )
}

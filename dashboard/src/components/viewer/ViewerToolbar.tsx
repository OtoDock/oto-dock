import { useState, type FormEvent, type ReactNode } from 'react'
import { BUTTON_BASE } from '../ui/classes'
import { zoomPercent, type FitMode } from './zoomMath'

// The viewer's buttons: zoom out and in, the zoom itself (a press fits), fit
// to the width and to the page, a quarter turn and, for a PDF, the page with
// a jump to another one, find and, on a computer, Print. A pill floating at the bottom centre, on
// the card surface in both themes; 44 px targets on a phone. In a viewer too
// narrow for all of them the two fits are the zoom's own press.

function Glyph({ d }: { d: string[] }) {
  return (
    <svg className="h-5 w-5" fill="none" stroke="currentColor" viewBox="0 0 24 24" strokeWidth={2}
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      {d.map((p) => <path key={p} d={p} />)}
    </svg>
  )
}

const ICON = {
  out: ['M5 12h14'],
  in: ['M12 5v14', 'M5 12h14'],
  width: ['M3 12h18', 'M7 8l-4 4 4 4', 'M17 8l4 4-4 4'],
  page: ['M8 3H5a2 2 0 00-2 2v3', 'M21 8V5a2 2 0 00-2-2h-3', 'M3 16v3a2 2 0 002 2h3', 'M16 21h3a2 2 0 002-2v-3'],
  turn: ['M20 11a8 8 0 10-2.3 5.7', 'M20 4v7h-7'],
  find: ['M11 18a7 7 0 100-14 7 7 0 000 14z', 'M21 21l-4.35-4.35'],
  print: ['M6 9V3h12v6', 'M6 18H4a1 1 0 01-1-1v-6a2 2 0 012-2h14a2 2 0 012 2v6a1 1 0 01-1 1h-2', 'M6 14h12v7H6z'],
}

/** Shown from the viewer's width that holds every button (the viewer is the
 * container). */
const WIDE = '@max-[27rem]:hidden'

const BTN = `${BUTTON_BASE} h-11 min-w-11 sm:h-9 sm:min-w-9 rounded-full text-secondary hover:bg-surface-hover hover:text-primary px-1`

function Btn({ label, title = label, onClick, children, pressed, disabled, wide }: {
  label: string; title?: string; onClick: () => void; children: ReactNode; pressed?: boolean; disabled?: boolean; wide?: boolean
}) {
  return (
    <button type="button" className={`${BTN} ${wide ? WIDE : ''} ${pressed ? 'bg-surface-hover text-primary' : ''}`}
      aria-label={label} title={title} aria-pressed={pressed} disabled={disabled} onClick={onClick}>
      {children}
    </button>
  )
}

export interface ViewerToolbarProps {
  zoom: number
  canZoomOut: boolean
  canZoomIn: boolean
  onZoomOut: () => void
  onZoomIn: () => void
  /** The fit a press on the zoom goes to. */
  nextFit: FitMode
  onFit: (mode: FitMode) => void
  onTurn: () => void
  /** A PDF: the page in view (1 based), their count, a jump, find. */
  pages?: { current: number; count: number; onGo: (page: number) => void }
  findOpen?: boolean
  onFind?: () => void
  /** A PDF on a computer: the browser's own viewer prints it. */
  onPrint?: () => void
}

const FIT_WORDS: Record<FitMode, string> = { width: 'Fit to the width', page: 'Fit to the page' }

export default function ViewerToolbar(p: ViewerToolbarProps) {
  return (
    <div
      role="toolbar"
      aria-label="Viewer"
      className="pointer-events-auto flex max-w-full items-center gap-0.5 rounded-full border border-default bg-surface-card/95 p-1 shadow-elevation-3"
    >
      <Btn label="Zoom out" onClick={p.onZoomOut} disabled={!p.canZoomOut}><Glyph d={ICON.out} /></Btn>
      <button type="button" className={`${BTN} min-w-12 @min-[27rem]:min-w-14 text-xs font-medium tabular-nums`}
        aria-label={`Zoom ${zoomPercent(p.zoom)} percent. ${FIT_WORDS[p.nextFit]}`} title={FIT_WORDS[p.nextFit]} onClick={() => p.onFit(p.nextFit)}>
        {zoomPercent(p.zoom)}%
      </button>
      <Btn label="Zoom in" onClick={p.onZoomIn} disabled={!p.canZoomIn}><Glyph d={ICON.in} /></Btn>
      <Btn wide label={FIT_WORDS.width} onClick={() => p.onFit('width')}><Glyph d={ICON.width} /></Btn>
      <Btn wide label={FIT_WORDS.page} onClick={() => p.onFit('page')}><Glyph d={ICON.page} /></Btn>
      <Btn label="Turn a quarter" onClick={p.onTurn}><Glyph d={ICON.turn} /></Btn>
      {p.pages && <PageJump {...p.pages} />}
      {p.onFind && <Btn label="Find in the PDF" onClick={p.onFind} pressed={p.findOpen}><Glyph d={ICON.find} /></Btn>}
      {p.onPrint && <Btn label="Print" title="Print. Opens the PDF in a new tab." onClick={p.onPrint}><Glyph d={ICON.print} /></Btn>}
    </div>
  )
}

/** The page in view; a press turns it into a field that jumps to a page. */
function PageJump({ current, count, onGo }: { current: number; count: number; onGo: (page: number) => void }) {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState('')
  const submit = (e: FormEvent) => {
    e.preventDefault()
    const n = Number.parseInt(value, 10)
    if (Number.isFinite(n)) onGo(Math.min(count, Math.max(1, n)))
    setEditing(false)
  }
  if (editing) {
    return (
      <form onSubmit={submit} className="flex items-center gap-1 px-1 text-xs text-secondary">
        <input
          autoFocus
          inputMode="numeric"
          aria-label={`Go to page, 1 to ${count}`}
          className="h-8 w-12 rounded-control border border-default bg-surface-page px-1 text-center text-primary"
          value={value}
          onChange={(e) => setValue(e.target.value.replace(/\D/g, ''))}
          onBlur={() => setEditing(false)}
          onKeyDown={(e) => { if (e.key === 'Escape') { e.preventDefault(); setEditing(false) } }}
        />
        <span>/ {count}</span>
      </form>
    )
  }
  return (
    <button type="button" className={`${BTN} min-w-14 @min-[27rem]:min-w-16 whitespace-nowrap text-xs font-medium tabular-nums`}
      aria-label={`Page ${current} of ${count}. Go to a page`} title="Go to a page"
      onClick={() => { setValue(String(current)); setEditing(true) }}>
      {current} / {count}
    </button>
  )
}

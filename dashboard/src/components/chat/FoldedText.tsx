import { type ReactNode, useLayoutEffect, useRef, useState } from 'react'
import { observeResize } from '../../lib/ui/sharedResize'

/** How a text folds: past `over` rendered lines (wrapped lines count) to its
 *  first `to`. */
export interface Fold {
  over: number
  to: number
}

interface Props {
  /** The text the fold measures, again on each change of it or of the width. */
  text: string
  fold: Fold
  /** Kept open whatever the reader chose: a find-in-chat match in it. */
  keepOpen?: boolean
  /** The fade's start: the fill of the box the text sits in. */
  fadeFrom: string
  /** The toggle's focus ring, on that fill. */
  focusRing: string
  /** The text element's own classes. */
  className: string
  testId: string
  /** Before the text folds again: the box's top back in view, not the place
   *  the long text left the reader at. */
  onFold?: (el: HTMLElement | null) => void
  /** What is drawn: the text, linked or plain. */
  children: ReactNode
}

/** A text folded when long: measured against its own line height on every
 *  change of text or width, under a fade in its box's fill, with Show more at
 *  the bottom. An unknown line height (a layout-free test) never folds; an
 *  empty text draws nothing. A person's message and the card of a message
 *  that was not sent fold by it. */
export default function FoldedText({ text, fold, keepOpen = false, fadeFrom, focusRing, className, testId, onFold, children }: Props) {
  const textRef = useRef<HTMLParagraphElement>(null)
  const [open, setOpen] = useState(false)
  // The folded height in px when the text is long enough to fold, else null.
  const [foldPx, setFoldPx] = useState<number | null>(null)
  const expanded = open || keepOpen
  const { over, to } = fold

  useLayoutEffect(() => {
    const el = textRef.current
    if (!el) return
    const measure = () => {
      const line = parseFloat(getComputedStyle(el).lineHeight)
      if (!Number.isFinite(line) || line <= 0) {
        setFoldPx(null)
        return
      }
      setFoldPx(el.scrollHeight > over * line + 1 ? Math.round(to * line) : null)
    }
    measure()
    return observeResize(el, measure)
  }, [text, over, to])

  if (!text) return null
  const folded = foldPx !== null && !expanded
  const toggle = () => {
    if (open) onFold?.(textRef.current)
    setOpen(!open)
  }
  return (
    <div>
      <div className="relative">
        <p
          ref={textRef}
          className={className}
          style={folded ? { maxHeight: foldPx, overflow: 'hidden' } : undefined}
          data-testid={testId}
        >
          {children}
        </p>
        {folded && (
          <div aria-hidden="true" className={`pointer-events-none absolute inset-x-0 bottom-0 h-8 bg-linear-to-t ${fadeFrom} to-transparent`} />
        )}
      </div>
      {foldPx !== null && (
        <button
          type="button"
          onClick={toggle}
          aria-expanded={expanded}
          className={`mt-1.5 rounded-sm text-xs font-medium underline-offset-2 hover:underline
                     focus-visible:outline-none focus-visible:ring-2 ${focusRing}`}
        >
          {expanded ? 'Show less' : 'Show more'}
        </button>
      )}
    </div>
  )
}

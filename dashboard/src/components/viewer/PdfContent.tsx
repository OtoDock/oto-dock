import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import type { PDFDocumentProxy, PDFPageProxy } from 'pdfjs-dist/legacy/build/pdf.mjs'
import { pushEscHandler } from '../../lib/escStack'
import type { PromptOptions } from '../ui/dialogs'
import './viewer.css'
import { openPdf, PdfOpenError, type OpenedPdf } from './pdfEngine'
import { findInPages, indexPage, matchSpans, stepMatch, type FindMatch, type PageIndex, type TextItem } from './pdfFind'
import { MAX_DRAWN_PAGES, MAX_MOUNTED_PAGES, PageLayout, pageSize, type PageFact } from './pdfLayout'
import PdfPage from './PdfPage'
import { CAP_DESKTOP, CAP_TOUCH, needsSharpPart, wholeScale } from './partialDraw'
import { PDF_UNIT, type PdfContentProps } from './pdfTypes'
import { SAY } from './viewerSource'

const touchDevice = () => typeof window !== 'undefined'
  && (window.matchMedia?.('(pointer: coarse)').matches || navigator.maxTouchPoints > 0)

/** A page's size as the engine lays it out: its own unit is in the viewport. */
function factOf(page: PDFPageProxy): PageFact {
  const vp = page.getViewport({ scale: 1, rotation: 0 })
  return { w: vp.width, h: vp.height, rotate: page.rotate }
}

interface Opened {
  doc: PDFDocumentProxy
  ended: Promise<never>
  revision: number
  count: number
  base: PageFact
  /** The pages that differ from the first one, learned near the view. */
  known: ReadonlyMap<number, PageFact>
}

/**
 * A PDF inside the viewer: opened through the engine (`pdfEngine.ts`), laid
 * out one page under the other, with the pages near the view mounted and
 * drawn, and find. A new revision (the file changed) closes the old document
 * first; the pages on show keep their drawings until the new ones replace
 * them.
 */
export default function PdfContent(p: PdfContentProps) {
  const { link, file, revision, zoom, visible, gesturing, turns, prompt, scrollToPage, onLayout, onReady, onBytes, onProblem } = p
  const [opened, setOpened] = useState<Opened | null>(null)
  // The document open for this revision; another revision's is not asked.
  const doc = opened?.revision === revision ? opened.doc : null
  const ended = opened?.ended
  const password = useRef<string | undefined>(undefined)
  const cap = useMemo(() => (touchDevice() ? CAP_TOUCH : CAP_DESKTOP), [])

  // One question at a time: a file that changes while its password is asked
  // is opened with that same answer, and a question nobody needs any more is
  // withdrawn.
  const asking = useRef<{ answer: Promise<string | null>; withdraw: AbortController } | null>(null)
  const ask = useCallback((options: PromptOptions) => {
    if (asking.current && !options.note) return asking.current.answer
    const ended = new AbortController()
    const mine = { answer: prompt({ ...options, signal: ended.signal }), withdraw: ended }
    asking.current = mine
    void mine.answer.then(() => { if (asking.current === mine) asking.current = null })
    return mine.answer
  }, [prompt])
  const withdraw = useCallback(() => asking.current?.withdraw.abort(), [])
  useEffect(() => withdraw, [withdraw])

  // Open, and open again on a new revision: one opening at a time, the old
  // document closed first (two copies of a large drawing would not fit a
  // phone). A viewer that leaves ends what it opened.
  const closing = useRef<Promise<void>>(Promise.resolve())
  useEffect(() => {
    const leave = new AbortController()
    let mine: OpenedPdf | null = null
    const before = closing.current
    const opening = (async () => {
      await before
      if (leave.signal.aborted) return
      try {
        mine = await openPdf({ link, file, password: password.current, prompt: ask, signal: leave.signal })
        password.current = mine.password
        withdraw()
        const first = await Promise.race([mine.doc.getPage(1), mine.ended])
        if (leave.signal.aborted) return
        setOpened({ doc: mine.doc, ended: mine.ended, revision, count: mine.doc.numPages, base: factOf(first), known: new Map() })
        // A page drawn later may ask for a part that does not come.
        await mine.ended
      } catch (e) {
        if (leave.signal.aborted) return
        const problem = e instanceof PdfOpenError ? e.problem : 'unread'
        // A file read again is opened with the answer given meanwhile.
        if (problem !== 'changed') withdraw()
        onProblem(problem)
      }
    })()
    return () => {
      leave.abort()
      closing.current = (mine ? mine.close() : opening.then(() => mine?.close())).catch(() => {})
    }
  }, [link, file, revision, ask, withdraw, onProblem])

  // The layout at zoom 1, turned.
  const layout = useMemo(() => {
    if (!opened) return null
    const known = new Map([...opened.known].map(([i, f]) => [i, pageSize(f, turns)] as const))
    return new PageLayout(opened.count, pageSize(opened.base, turns), known)
  }, [opened, turns])
  // Before a paint: the pages are at their new places already.
  useLayoutEffect(() => { if (layout) onLayout(layout) }, [layout, onLayout])

  const mounted = useMemo(() => (layout ? layout.near(visible, MAX_MOUNTED_PAGES) : []), [layout, visible])
  const drawn = new Set(mounted.slice(0, MAX_DRAWN_PAGES))
  const inOrder = [...mounted].sort((a, b) => a - b)

  // A mounted page's own size, asked once a document.
  const asked = useRef<{ doc: PDFDocumentProxy; pages: Set<number> } | null>(null)
  const near = inOrder.join(',')
  useEffect(() => {
    if (!doc) return
    if (asked.current?.doc !== doc) asked.current = { doc, pages: new Set([0]) }
    const { pages } = asked.current
    const wanted = near.split(',').filter(Boolean).map(Number).filter((i) => !pages.has(i))
    if (!wanted.length) return
    wanted.forEach((i) => pages.add(i))
    void Promise.allSettled(wanted.map((i) => doc.getPage(i + 1))).then((got) => {
      setOpened((cur) => {
        if (!cur || cur.doc !== doc) return cur
        const known = new Map(cur.known)
        got.forEach((r, k) => {
          if (r.status !== 'fulfilled') return
          const f = factOf(r.value)
          if (f.w !== cur.base.w || f.h !== cur.base.h || f.rotate !== cur.base.rotate) known.set(wanted[k], f)
        })
        return known.size === cur.known.size ? cur : { ...cur, known }
      })
    })
  }, [doc, near])

  const readyOnce = useRef(false)
  useEffect(() => {
    if (doc && !readyOnce.current) { readyOnce.current = true; onReady() }
  }, [doc, onReady])

  // A print reads the document on show, through the engine's own road to it.
  useEffect(() => {
    if (!doc || !ended || !onBytes) return
    onBytes(() => Promise.race([doc.getData(), ended]))
    return () => onBytes(null)
  }, [doc, ended, onBytes])

  // Find: the text of each page from the engine, the matches, the spans.
  const spans = useRef(new Map<number, HTMLElement[]>())
  const [spansVersion, setSpansVersion] = useState(0)
  const onText = useCallback((index: number, els: HTMLElement[] | null) => {
    if (els) spans.current.set(index, els)
    else spans.current.delete(index)
    setSpansVersion((v) => v + 1)
  }, [])
  const layoutRef = useRef(layout)
  useLayoutEffect(() => { layoutRef.current = layout })
  const goToPage = useCallback((page: number) => {
    const l = layoutRef.current
    if (l && page >= 0 && page < l.count) scrollToPage(l.box(page))
  }, [scrollToPage])

  const want = zoom * PDF_UNIT * (typeof window !== 'undefined' ? window.devicePixelRatio || 1 : 1)
  return (
    <>
      {layout && inOrder.map((i) => {
        const box = layout.box(i)
        // Only a page that shows a sharp part follows the view.
        const sharp = drawn.has(i) && needsSharpPart(want, wholeScale(want, box.w / PDF_UNIT, box.h / PDF_UNIT, cap))
        return (
          <PdfPage
            key={i}
            doc={doc}
            index={i}
            box={box}
            zoom={zoom}
            view={sharp ? visible : null}
            gesturing={gesturing}
            turns={turns}
            drawn={drawn.has(i)}
            cap={cap}
            onText={onText}
            onGoToPage={goToPage}
          />
        )
      })}
      {p.findOpen && p.findSlot && doc && createPortal(
        <FindBar doc={doc} spans={spans} spansVersion={spansVersion} onClose={p.onCloseFind}
          goToPage={goToPage} />,
        p.findSlot,
      )}
    </>
  )
}

type HighlightRegistry = { set: (name: string, h: unknown) => void; delete: (name: string) => void }
const highlights = (): HighlightRegistry | null => {
  const css = (globalThis as { CSS?: { highlights?: HighlightRegistry } }).CSS
  return css?.highlights && typeof (globalThis as { Highlight?: unknown }).Highlight === 'function' ? css.highlights : null
}

function FindBar({ doc, spans, spansVersion, onClose, goToPage }: {
  doc: PDFDocumentProxy
  spans: React.RefObject<Map<number, HTMLElement[]>>
  spansVersion: number
  onClose: () => void
  goToPage: (page: number) => void
}) {
  const [query, setQuery] = useState('')
  const [matches, setMatches] = useState<FindMatch[]>([])
  const [more, setMore] = useState(false)
  const [current, setCurrent] = useState(-1)
  const [noText, setNoText] = useState(false)
  const index = useRef<PageIndex[] | null>(null)
  // The document whose text was read: until then no count is true.
  const [read, setRead] = useState<PDFDocumentProxy | null>(null)
  // The latest query and search, for the text read in the background.
  const queryRef = useRef('')
  const runRef = useRef<(q: string) => void>(() => {})
  // The match to bring into view once its page's text is laid out.
  const toShow = useRef(-1)
  const barRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)

  useEffect(() => { inputRef.current?.focus() }, [])
  useEffect(() => pushEscHandler(onClose, () => barRef.current), [onClose])

  // The text of every page, once.
  useEffect(() => {
    let alive = true
    void (async () => {
      const pages: PageIndex[] = []
      for (let i = 1; i <= doc.numPages && alive; i++) {
        const pg = await doc.getPage(i)
        const content = await pg.getTextContent()
        pages.push(indexPage((content.items as Array<TextItem | object>).filter((it): it is TextItem => 'str' in it)))
      }
      if (!alive) return
      index.current = pages
      setRead(doc)
      setNoText(pages.every((pg) => !pg.text.trim()))
      // A word typed while the text was read is found now.
      if (queryRef.current) runRef.current(queryRef.current)
    })()
    return () => { alive = false }
  }, [doc])

  const run = useCallback((q: string) => {
    const pages = index.current
    if (!pages) return
    const { found, more } = findInPages(pages, q)
    setMatches(found)
    setMore(more)
    setCurrent(found.length ? 0 : -1)
    toShow.current = found.length ? 0 : -1
    if (found.length) goToPage(found[0].page)
  }, [goToPage])
  useLayoutEffect(() => {
    queryRef.current = query
    runRef.current = run
  })

  const step = (dir: 1 | -1) => {
    const next = stepMatch(current, matches.length, dir)
    setCurrent(next)
    toShow.current = next
    if (next >= 0) goToPage(matches[next].page)
  }

  // The matches of each page, so a page's paint reads its own only.
  const byPage = useMemo(() => {
    const out = new Map<number, number[]>()
    matches.forEach((m, k) => {
      const list = out.get(m.page)
      if (list) list.push(k)
      else out.set(m.page, [k])
    })
    return out
  }, [matches])

  // Paint the matches on the pages whose text is laid out, and bring the
  // current one into view.
  useEffect(() => {
    const reg = highlights()
    const all: Range[] = []
    const cur: Range[] = []
    const marked: HTMLElement[] = []
    spans.current?.forEach((els, page) => {
      const here = byPage.get(page)
      if (!here) return
      const lengths = els.map((el) => el.textContent?.length ?? 0)
      for (const k of here) for (const s of matchSpans(matches[k], lengths)) {
        const el = els[s.item]
        const node = el?.firstChild
        if (!el || !node) continue
        if (reg) {
          const r = document.createRange()
          r.setStart(node, s.from)
          r.setEnd(node, s.to)
          ;(k === current ? cur : all).push(r)
        } else {
          el.classList.add(k === current ? 'viewer-find-mark-current' : 'viewer-find-mark')
          marked.push(el)
        }
        if (k === current && k === toShow.current && s.item === matches[k].start.item) {
          toShow.current = -1
          el.scrollIntoView({ block: 'center', inline: 'center' })
        }
      }
    })
    const H = (globalThis as { Highlight?: new (...r: Range[]) => unknown }).Highlight
    if (reg && H) {
      reg.set('viewer-find', new H(...all))
      reg.set('viewer-find-current', new H(...cur))
    }
    return () => {
      if (reg) { reg.delete('viewer-find'); reg.delete('viewer-find-current') }
      for (const el of marked) el.classList.remove('viewer-find-mark', 'viewer-find-mark-current')
    }
  }, [matches, byPage, current, spans, spansVersion])

  return (
    <div ref={barRef} role="search" className="pointer-events-auto flex items-center gap-1 rounded-full border border-default bg-surface-card/95 py-1 pl-3 pr-1 shadow-elevation-3">
      <input
        ref={inputRef}
        type="text"
        role="searchbox"
        enterKeyHint="search"
        aria-label="Find in the PDF"
        placeholder="Find"
        className="h-9 w-40 bg-transparent text-sm text-primary outline-none sm:w-56"
        value={query}
        onChange={(e) => { setQuery(e.target.value); run(e.target.value) }}
        onKeyDown={(e) => {
          if (e.key === 'Enter') { e.preventDefault(); step(e.shiftKey ? -1 : 1) }
        }}
      />
      <span className="min-w-12 text-center text-xs tabular-nums text-tertiary" aria-live="polite">
        {noText ? SAY.noText : query && read !== doc ? SAY.reading : query ? `${matches.length ? current + 1 : 0} / ${matches.length}${more ? '+' : ''}` : ''}
      </span>
      <button type="button" className="h-9 w-9 rounded-full text-secondary hover:bg-surface-hover" aria-label="Previous match" title="Previous match" onClick={() => step(-1)} disabled={!matches.length}>‹</button>
      <button type="button" className="h-9 w-9 rounded-full text-secondary hover:bg-surface-hover" aria-label="Next match" title="Next match" onClick={() => step(1)} disabled={!matches.length}>›</button>
      <button type="button" className="h-9 w-9 rounded-full text-secondary hover:bg-surface-hover" aria-label="Close find" title="Close find" onClick={onClose}>×</button>
    </div>
  )
}

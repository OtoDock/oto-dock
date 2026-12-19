import { memo, useEffect, useMemo, useRef, useState } from 'react'
import type { PDFDocumentProxy, PDFPageProxy, RenderTask } from 'pdfjs-dist/legacy/build/pdf.mjs'
import { openExternalUrl, validateBridgedUrl } from '../../lib/openExternal'
import { pdfjs } from './pdfEngine'
import { capPart, needsSharpPart, partFilter, toRecorded, visiblePart, wholeScale, type Part } from './partialDraw'
import { PDF_UNIT, type PdfPageBox } from './pdfTypes'
import { coveredBy, findTextAddresses, partRect, type MeasureText, type PlacedItem } from './pdfTextLinks'
import type { VisibleRect } from './useZoomPan'

/** A PDF page is paper: white in both themes. */
// A PDF page is paper, white in both themes.
const PAPER = 'bg-surface-white'

/** How long after the view rests the sharp draws start. */
const DRAW_DELAY_MS = 120

export interface PageLink {
  /** Percent of the page box. */
  left: number; top: number; width: number; height: number
  url?: string
  page?: number
}

interface Props {
  doc: PDFDocumentProxy | null
  index: number
  box: PdfPageBox
  zoom: number
  /** The view, for a page drawn sharp in part; null for every other page. */
  view: VisibleRect | null
  gesturing: boolean
  /** Quarter turns the person added (the page's own turn comes on top). */
  turns: number
  /** Keep a whole draw (near the view). */
  drawn: boolean
  cap: number
  /** The text layer's spans, once laid out (find reads them). */
  onText: (index: number, spans: HTMLElement[] | null) => void
  onGoToPage: (page: number) => void
}

/** A page's text as the engine reads it. */
type PageText = Awaited<ReturnType<PDFPageProxy['getTextContent']>>

/** The turn each page's operations were recorded in. The engine records a
 * page once and keeps it with the page, which outlives its component. */
const recordedIn = new WeakMap<PDFPageProxy, number>()

/** A canvas the draw fills, then put on show. pdf.js hands each canvas to
 * its renderer worker, so a canvas is never drawn twice. */
function freshCanvas(w: number, h: number): HTMLCanvasElement {
  const c = document.createElement('canvas')
  c.width = Math.max(1, Math.floor(w))
  c.height = Math.max(1, Math.floor(h))
  c.setAttribute('aria-hidden', 'true')
  c.style.position = 'absolute'
  c.style.display = 'block'
  return c
}

function release(c: HTMLCanvasElement | null) {
  if (!c) return
  c.remove()
  try { c.width = 0; c.height = 0 } catch { /* handed to a worker */ }
}

/** One page: its whole draw up to the cap, the sharp draw of its visible part
 * past it, the text layer for selection and find, and its links. */
function PdfPage({ doc, index, box, zoom, view, gesturing, turns, drawn, cap, onText, onGoToPage }: Props) {
  const hostRef = useRef<HTMLDivElement | null>(null)
  const textRef = useRef<HTMLDivElement | null>(null)
  // A page of a closed document throws on every call: a new document drops
  // the old page in the same render, before any effect can ask it.
  const [held, setHeld] = useState<{ doc: PDFDocumentProxy; page: PDFPageProxy } | null>(null)
  const page = held && held.doc === doc ? held.page : null
  // The page's text, read once for the text layer and the typed links: null
  // when it cannot be read, absent until it is.
  const [text, setText] = useState<{ page: PDFPageProxy; content: PageText | null } | null>(null)
  const content = text && text.page === page ? text.content : undefined
  // The PDF's own links, drawn as soon as they are read: they never wait
  // for the text.
  const [own, setOwn] = useState<{ page: PDFPageProxy; links: PageLink[] } | null>(null)
  const ownLinks = own && own.page === page ? own.links : null
  const whole = useRef<{ canvas: HTMLCanvasElement; scale: number; turns: number; page: PDFPageProxy } | null>(null)
  const sharp = useRef<HTMLCanvasElement | null>(null)
  const dpr = typeof window !== 'undefined' ? window.devicePixelRatio || 1 : 1

  useEffect(() => {
    if (!doc || !drawn) return
    let alive = true
    doc.getPage(index + 1).then((p) => {
      if (!alive) return
      setHeld({ doc, page: p })
    }).catch(() => {})
    return () => { alive = false }
  }, [doc, index, drawn])

  // A page far from the view gives its canvases back, and the engine what it
  // kept to draw it.
  useEffect(() => {
    if (drawn) return
    release(whole.current?.canvas ?? null)
    whole.current = null
    release(sharp.current)
    sharp.current = null
  }, [drawn])
  useEffect(() => {
    if (!page || !drawn) return
    return () => { page.cleanup() }
  }, [page, drawn])
  useEffect(() => () => {
    release(whole.current?.canvas ?? null)
    release(sharp.current)
  }, [])

  const rotation = page ? (page.rotate + turns * 90) % 360 : 0
  // `box` is in CSS pixels at zoom 1 (a point is PDF_UNIT of them); the
  // scales are device pixels per PDF point.
  const want = zoom * PDF_UNIT * dpr
  // By the page's own size: its box may be the first page's until the layout
  // knows it, and a canvas past the cap is drawn by no phone.
  const wholeAt = useMemo(() => {
    const own = page?.getViewport({ scale: 1, rotation })
    return own ? wholeScale(want, own.width, own.height, cap) : 0
  }, [page, rotation, want, cap])
  const pxPerUnit = want / PDF_UNIT

  // The whole draw: at the wanted sharpness up to the cap, drawn again when
  // the zoom changed it by more than a tenth, or the page turned.
  useEffect(() => {
    if (!page || !drawn || gesturing) return
    const cur = whole.current
    if (cur && cur.page === page && cur.turns === turns && Math.abs(cur.scale - wholeAt) / wholeAt < 0.1) return
    let task: RenderTask | null = null
    const timer = setTimeout(() => {
      const host = hostRef.current
      if (!host) return
      const vp = page.getViewport({ scale: wholeAt, rotation })
      const canvas = freshCanvas(vp.width, vp.height)
      canvas.style.inset = '0'
      canvas.style.width = '100%'
      canvas.style.height = '100%'
      const record = !recordedIn.has(page)
      task = page.render({
        canvas,
        viewport: vp,
        recordOperations: record,
        annotationMode: pdfjs.AnnotationMode.ENABLE,
      })
      task.promise.then(() => {
        if (record) recordedIn.set(page, turns)
        host.prepend(canvas)
        const old = whole.current
        whole.current = { canvas, scale: wholeAt, turns, page }
        release(old?.canvas ?? null)
      }).catch(() => release(canvas))
    }, cur ? DRAW_DELAY_MS : 0)
    return () => { clearTimeout(timer); task?.cancel() }
  }, [page, drawn, gesturing, wholeAt, rotation, turns])

  // The sharp draw of the visible part, when the zoom asks for more than the
  // whole draw holds.
  const part: Part | null = drawn && view && needsSharpPart(want, wholeAt) ? visiblePart(box, view) : null
  const partKey = part ? `${Math.round(part.x)}:${Math.round(part.y)}:${Math.round(part.w)}:${Math.round(part.h)}` : ''
  useEffect(() => {
    if (!page || !part || gesturing) {
      if (!part) { release(sharp.current); sharp.current = null }
      return
    }
    let task: RenderTask | null = null
    const timer = setTimeout(() => {
      const host = hostRef.current
      if (!host) return
      const kept = capPart(part, pxPerUnit, cap)
      const vp = page.getViewport({ scale: want, rotation })
      const canvas = freshCanvas(kept.w * pxPerUnit, kept.h * pxPerUnit)
      canvas.style.left = `${(kept.x / box.w) * 100}%`
      canvas.style.top = `${(kept.y / box.h) * 100}%`
      canvas.style.width = `${(kept.w / box.w) * 100}%`
      canvas.style.height = `${(kept.h / box.h) * 100}%`
      const boxes = page.recordedBBoxes
      const norm = { x0: kept.x / box.w, y0: kept.y / box.h, x1: (kept.x + kept.w) / box.w, y1: (kept.y + kept.h) / box.h }
      const recorded = recordedIn.get(page)
      const filter = boxes && recorded != null
        ? partFilter(boxes, toRecorded(norm, turns, recorded))
        : null
      task = page.render({
        canvas,
        viewport: vp,
        transform: [1, 0, 0, 1, -kept.x * pxPerUnit, -kept.y * pxPerUnit],
        annotationMode: pdfjs.AnnotationMode.ENABLE,
        ...(filter ? { operationsFilter: filter } : {}),
      })
      task.promise.then(() => {
        host.append(canvas)
        const old = sharp.current
        sharp.current = canvas
        release(old)
      }).catch(() => release(canvas))
    }, DRAW_DELAY_MS)
    return () => { clearTimeout(timer); task?.cancel() }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, partKey, gesturing, want, pxPerUnit, rotation, turns])

  useEffect(() => {
    if (!page || !drawn) return
    let alive = true
    page.getTextContent().then(
      (c) => { if (alive) setText({ page, content: c }) },
      () => { if (alive) setText({ page, content: null }) },
    )
    return () => { alive = false }
  }, [page, drawn])

  // The text layer, laid out once per turn at 100 % and sized by the zoom
  // through `--total-scale-factor`.
  useEffect(() => {
    const el = textRef.current
    if (!page || !drawn || !el || !content) return
    el.replaceChildren()
    const layer = new pdfjs.TextLayer({
      textContentSource: content,
      container: el,
      viewport: page.getViewport({ scale: PDF_UNIT, rotation }),
    })
    let alive = true
    layer.render().then(() => {
      if (alive) onText(index, layer.textDivs as HTMLElement[])
    }).catch(() => {})
    return () => {
      alive = false
      layer.cancel()
      onText(index, null)
    }
  }, [page, drawn, rotation, index, onText, content])

  // Links: the page's link annotations by the engine's checked address, the
  // outside ones http and https only and never the install's own; then,
  // once the text is read, the web addresses typed in it, checked the same
  // way, where no link of the PDF covers them.
  useEffect(() => {
    if (!page || !drawn) return
    let alive = true
    page.getAnnotations({ intent: 'display' }).then(async (annots) => {
      const vp = page.getViewport({ scale: 1, rotation })
      const out: PageLink[] = []
      for (const a of annots as Array<{ subtype?: string; rect?: number[]; url?: string; dest?: unknown }>) {
        if (a.subtype !== 'Link' || !a.rect) continue
        const [x0, y0] = vp.convertToViewportPoint(a.rect[0], a.rect[1])
        const [x1, y1] = vp.convertToViewportPoint(a.rect[2], a.rect[3])
        const rect = {
          left: (Math.min(x0, x1) / vp.width) * 100,
          top: (Math.min(y0, y1) / vp.height) * 100,
          width: (Math.abs(x1 - x0) / vp.width) * 100,
          height: (Math.abs(y1 - y0) / vp.height) * 100,
        }
        const outside = a.url ? validateBridgedUrl(a.url) : null
        if (outside && 'url' in outside) out.push({ ...rect, url: outside.url })
        else if (a.dest && doc) {
          const target = await pageOfDest(doc, a.dest)
          if (target != null) out.push({ ...rect, page: target })
        }
      }
      if (alive) setOwn({ page, links: out })
    }).catch(() => {})
    return () => { alive = false }
  }, [page, drawn, rotation, doc])
  const typed = useMemo(
    () => (page && content && ownLinks ? typedLinks(content, page.getViewport({ scale: 1, rotation }), ownLinks) : []),
    [page, content, ownLinks, rotation],
  )
  const links = ownLinks ? [...ownLinks, ...typed] : []

  return (
    <div
      ref={hostRef}
      className={`viewer-page absolute overflow-hidden shadow-elevation-2 ${PAPER}`}
      style={{
        left: box.left * zoom,
        top: box.top * zoom,
        width: box.w * zoom,
        height: box.h * zoom,
        ['--total-scale-factor' as string]: String(zoom * PDF_UNIT * (page?.userUnit ?? 1)),
      }}
      data-page={index + 1}
    >
      <div ref={textRef} className="viewer-text" data-viewer-text="" />
      {links.map((l, i) => (
        <a
          key={i}
          href={l.url ?? '#'}
          target={l.url ? '_blank' : undefined}
          rel="noopener noreferrer"
          aria-label={l.url ? `Open ${l.url}` : `Go to page ${(l.page ?? 0) + 1}`}
          className="absolute z-[2]"
          style={{ left: `${l.left}%`, top: `${l.top}%`, width: `${l.width}%`, height: `${l.height}%` }}
          onClick={(e) => {
            e.preventDefault()
            if (l.url) void openExternalUrl(l.url)
            else if (l.page != null) onGoToPage(l.page)
          }}
        />
      ))}
    </div>
  )
}

/** A scroll renders the pages it changes, never the rest. */
export default memo(PdfPage)

/** The web addresses typed in a page's text, each checked as the PDF's own
 *  links are; an address a link of the PDF covers is left to that link. */
function typedLinks(
  content: PageText, vp: ReturnType<PDFPageProxy['getViewport']>, annotated: PageLink[],
): PageLink[] {
  const items: PlacedItem[] = []
  for (const it of content.items) if ('str' in it) items.push(it)
  const addresses = findTextAddresses(items)
  const measure = addresses.length ? textMeasure(content.styles) : undefined
  const out: PageLink[] = []
  for (const address of addresses) {
    const checked = validateBridgedUrl(address.url)
    if (!('url' in checked)) continue
    for (const part of address.parts) {
      const rect = partRect(items, part, (x, y) => vp.convertToViewportPoint(x, y), vp.width, vp.height, measure)
      if (rect && !annotated.some((l) => coveredBy(rect, l))) out.push({ ...rect, url: checked.url })
    }
  }
  return out
}

/** Text widths in each item's font as the text layer measures them (its
 *  font family through the engine's own map), so an address's box sits on
 *  its letters; none without a canvas, and the boxes go by characters. */
function textMeasure(styles: Record<string, { fontFamily?: string }>): MeasureText | undefined {
  let ctx: CanvasRenderingContext2D | null = null
  try {
    ctx = document.createElement('canvas').getContext('2d')
  } catch {
    return undefined
  }
  if (!ctx) return undefined
  const fonts = (pdfjs.TextLayer as unknown as { fontFamilyMap?: Map<string, string> }).fontFamilyMap
  return (item, text) => {
    const family = styles[item.fontName ?? '']?.fontFamily || 'sans-serif'
    ctx.font = `100px ${fonts?.get(family) || family}`
    return ctx.measureText(text).width
  }
}

/** The page index a link's destination names, or null. */
async function pageOfDest(doc: PDFDocumentProxy, dest: unknown): Promise<number | null> {
  try {
    const explicit = typeof dest === 'string' ? await doc.getDestination(dest) : dest
    if (!Array.isArray(explicit) || !explicit[0]) return null
    const ref = explicit[0] as unknown
    if (typeof ref === 'number') return ref
    return await doc.getPageIndex(ref as Parameters<PDFDocumentProxy['getPageIndex']>[0])
  } catch {
    return null
  }
}

// Where a PDF's pages sit, pure. Each page counts as large as the first one
// until its own size is known, and only pages that differ are kept: a page's
// place is arithmetic over those, so the work follows the view and never the
// file's page count.

import { PDF_UNIT, type PdfPageBox } from './pdfTypes'
import type { VisibleRect } from './useZoomPan'
import type { Size } from './zoomMath'

/** The gap between two pages, in units at zoom 1 (it scales with the zoom). */
export const PAGE_GAP = 10

/** A PDF of more pages than this is not shown: the person downloads it. */
export const MAX_PAGES = 5000

/** At most this many pages are mounted, the nearest to the view. */
export const MAX_MOUNTED_PAGES = 24

/** At most this many pages keep a whole draw. */
export const MAX_DRAWN_PAGES = 8

/** A page as the file gives it: its size in points (its own unit applied)
 * and its own turn. */
export interface PageFact { w: number; h: number; rotate: number }

/** A page's size at zoom 1, turned by its own turn and the person's. */
export function pageSize(f: PageFact, turns: number): Size {
  const quarter = (((f.rotate / 90 + turns) % 2) + 2) % 2 === 1
  return { w: (quarter ? f.h : f.w) * PDF_UNIT, h: (quarter ? f.w : f.h) * PDF_UNIT }
}

/** Pages one under the other, centred across. */
export class PageLayout {
  readonly size: Size
  /** The pages that differ from the first one, in order, and how much taller
   * the pages up to each one are together. */
  private readonly at: number[]
  private readonly taller: number[]
  private readonly boxes = new Map<number, PdfPageBox>()

  constructor(
    readonly count: number,
    private readonly base: Size,
    private readonly known: ReadonlyMap<number, Size> = new Map(),
  ) {
    this.at = [...known.keys()].filter((i) => i < count).sort((a, b) => a - b)
    let sum = 0
    let w = base.w
    this.taller = this.at.map((i) => {
      const s = known.get(i)!
      w = Math.max(w, s.w)
      sum += s.h - base.h
      return sum
    })
    this.size = { w: count > 0 ? w : 0, h: count > 0 ? this.top(count) - PAGE_GAP : 0 }
  }

  /** A page's own size at zoom 1 (the first page's until it is known). */
  pageSize(i: number): Size {
    return this.known.get(i) ?? this.base
  }

  /** Where page `i` starts, from 0. */
  private top(i: number): number {
    let lo = 0
    let hi = this.at.length
    while (lo < hi) {
      const mid = (lo + hi) >> 1
      if (this.at[mid] < i) lo = mid + 1
      else hi = mid
    }
    return i * (this.base.h + PAGE_GAP) + (lo > 0 ? this.taller[lo - 1] : 0)
  }

  /** A page's box, the same object for as long as this layout lives. */
  box(i: number): PdfPageBox {
    const cached = this.boxes.get(i)
    if (cached) return cached
    const s = this.pageSize(i)
    const box = { top: this.top(i), left: (this.size.w - s.w) / 2, w: s.w, h: s.h }
    this.boxes.set(i, box)
    return box
  }

  /** The page at a height: the last one that starts at or above it. */
  pageAt(y: number): number {
    let lo = 0
    let hi = Math.max(0, this.count - 1)
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1
      if (this.top(mid) <= y) lo = mid
      else hi = mid - 1
    }
    return lo
  }

  /** The pages within a screen of the view, nearest first, at most `max`. */
  near(view: VisibleRect, max: number): number[] {
    if (this.count <= 0) return []
    const from = view.y - view.h
    const to = view.y + 2 * view.h
    const mid = view.y + view.h / 2
    const start = this.pageAt(mid)
    const out: number[] = []
    const off = (i: number) => {
      const b = this.box(i)
      return Math.abs(b.top + b.h / 2 - mid)
    }
    const within = (i: number) => {
      if (i < 0 || i >= this.count) return false
      const b = this.box(i)
      return b.top + b.h >= from && b.top <= to
    }
    let up = start
    let down = start + 1
    while (out.length < max) {
      const a = within(up)
      const b = within(down)
      if (!a && !b) break
      if (a && (!b || off(up) <= off(down))) out.push(up--)
      else out.push(down++)
    }
    return out
  }

  /** Where a height of another layout of the same pages lands in this one:
   * the same page, the same part of it. */
  place(x: number, y: number, from: PageLayout): { x: number; y: number } {
    const i = from.pageAt(y)
    const a = from.box(i)
    const b = this.box(Math.min(i, this.count - 1))
    const into = a.h > 0 ? (y - a.top) / a.h : 0
    const across = a.w > 0 ? (x - a.left) / a.w : 0
    return { x: b.left + across * b.w, y: b.top + into * b.h }
  }
}

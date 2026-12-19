// How a PDF page is drawn sharp at any zoom, pure. A page is drawn whole up
// to a cap of pixels; past it the whole draw stays at the cap and only the
// visible part of the page is drawn sharp on top, with every drawing
// operation outside that part skipped. The first draw records where each
// operation lands (normalised to that draw's canvas); a later turn of the
// page maps the visible part back into that first orientation.

import type { PdfPageBox } from './pdfTypes'
import type { VisibleRect } from './useZoomPan'

/** Pixels per canvas: a touch device's (pdf.js's own mobile cap), and the
 * rest's (under iOS's 16.7 million per canvas). */
export const CAP_TOUCH = 5_242_880
export const CAP_DESKTOP = 16_777_216

/** A part of a page, in its box's units at zoom 1 (left, top, width, height). */
export interface Part { x: number; y: number; w: number; h: number }

/** A rectangle normalised to a page's canvas (0 to 1). */
export interface NormRect { x0: number; y0: number; x1: number; y1: number }

/** The whole draw's scale: device pixels per box unit, the wanted one or
 * the largest the cap allows for a box of `w` by `h` units. */
export function wholeScale(want: number, w: number, h: number, cap: number): number {
  if (w <= 0 || h <= 0) return want
  return Math.min(want, Math.sqrt(cap / (w * h)))
}

/** The zoom asks for more than the whole draw holds. */
export function needsSharpPart(want: number, whole: number): boolean {
  return want > whole * 1.02
}

/** The part of a page in view, with a margin, in the page's own units; null
 * when the page is out of view. */
export function visiblePart(page: PdfPageBox, view: VisibleRect, margin = 0.1): Part | null {
  const mx = view.w * margin
  const my = view.h * margin
  const x0 = Math.max(page.left, view.x - mx)
  const y0 = Math.max(page.top, view.y - my)
  const x1 = Math.min(page.left + page.w, view.x + view.w + mx)
  const y1 = Math.min(page.top + page.h, view.y + view.h + my)
  if (x1 <= x0 || y1 <= y0) return null
  return { x: x0 - page.left, y: y0 - page.top, w: x1 - x0, h: y1 - y0 }
}

/** A part kept under the cap at a scale: shrunk about its centre. */
export function capPart(part: Part, scale: number, cap: number): Part {
  const px = part.w * part.h * scale * scale
  if (px <= cap) return part
  const k = Math.sqrt(cap / px)
  const w = part.w * k
  const h = part.h * k
  return { x: part.x + (part.w - w) / 2, y: part.y + (part.h - h) / 2, w, h }
}

/** A point turned a quarter counter-clockwise inside a unit square. */
const back = (u: number, v: number): [number, number] => [v, 1 - u]

/** A part of the page as shown now (turned `turnsNow` quarters clockwise),
 * normalised, mapped into the orientation of the recording draw. */
export function toRecorded(r: NormRect, turnsNow: number, turnsRecorded: number): NormRect {
  const d = (((turnsNow - turnsRecorded) % 4) + 4) % 4
  let corners: Array<[number, number]> = [[r.x0, r.y0], [r.x1, r.y0], [r.x0, r.y1], [r.x1, r.y1]]
  for (let i = 0; i < d; i++) corners = corners.map(([u, v]) => back(u, v))
  const xs = corners.map((c) => c[0])
  const ys = corners.map((c) => c[1])
  return { x0: Math.min(...xs), y0: Math.min(...ys), x1: Math.max(...xs), y1: Math.max(...ys) }
}

/** The recorded positions pdf.js keeps for a page's operations. */
export interface RecordedBoxes {
  isEmpty(i: number): boolean
  minX(i: number): number
  maxX(i: number): number
  minY(i: number): number
  maxY(i: number): number
}

/** The filter of the sharp draw: an operation runs when it lands in the part
 * (pdf.js's own detail view test, with the recorded orientation). */
export function partFilter(boxes: RecordedBoxes, r: NormRect): (i: number) => boolean {
  return (i) => !boxes.isEmpty(i)
    && boxes.minX(i) <= r.x1 && boxes.maxX(i) >= r.x0
    && boxes.minY(i) <= r.y1 && boxes.maxY(i) >= r.y0
}

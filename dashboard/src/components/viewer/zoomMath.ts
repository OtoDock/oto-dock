// The viewer's zoom arithmetic, pure. A zoom is CSS pixels per unit of the
// content: a picture's pixel, a PDF's 1/96 inch (100 % is the printed size).
// Everything the content draws scales by it, its gaps included, so the
// transform a gesture shows is exactly the layout its commit makes.

import { VIEWER_KIND, type ViewerKind } from './viewerSource'

export interface Size { w: number; h: number }

/** A fit: the whole width, or the whole page in view. */
export type FitMode = 'width' | 'page'

/** A zoom a fit gives, or a zoom the person chose. */
export type ZoomMode = FitMode | 'free'

/** One step of the buttons, the keys and the wheel's line. */
export const ZOOM_STEP = 1.25

/** How far below the fit and above it a zoom may go. */
const BELOW_FIT = 4
const ABOVE_FIT = 8
/** A PDF may always reach 800 % of its printed size. */
const PDF_MAX = 8

/** The zoom that fits a page across `box`, or the whole of it into `box`. A
 * picture is never enlarged by a fit (a small one stays at its own size). */
export function fitZoom(mode: FitMode, page: Size, box: Size, kind: ViewerKind): number {
  if (page.w <= 0 || page.h <= 0 || box.w <= 0 || box.h <= 0) return 1
  const across = box.w / page.w
  const z = mode === 'width' ? across : Math.min(across, box.h / page.h)
  return kind === VIEWER_KIND.picture ? Math.min(1, z) : z
}

/** Browsers lay nothing out past this many CSS pixels (Firefox's limit is the
 * lowest, at 17.9 million): a zoom keeps the content's height under it. The
 * width has no such limit: pages lie one under the other, never side by side. */
const TALLEST = 16_000_000

/** The tallest zoom of a content `height` units tall (a fit too: the last
 * page is always within reach). */
export function tallestZoom(height: number): number {
  return height > 0 ? TALLEST / height : Infinity
}

export interface ZoomBounds { min: number; max: number }

/** The zoom's limits around a fit, for a content `height` units tall. Below,
 * the widest page counts too: `lowest` is the fit of the content's width. */
export function zoomBounds(fit: number, kind: ViewerKind, height = 0, lowest = fit): ZoomBounds {
  const far = kind === VIEWER_KIND.pdf ? Math.max(fit * ABOVE_FIT, PDF_MAX) : Math.max(fit * ABOVE_FIT, 2)
  const max = Math.max(fit, Math.min(far, tallestZoom(height)))
  return { min: Math.min(fit, lowest) / BELOW_FIT, max }
}

export function clampZoom(z: number, b: ZoomBounds): number {
  return Math.min(b.max, Math.max(b.min, z))
}

/** The double tap's and double click's steps: the fit, twice it, four times
 * it, then back to the fit. */
export function nextStep(z: number, fit: number): number {
  if (z < fit * 1.9) return fit * 2
  if (z < fit * 3.9) return fit * 4
  return fit
}

/** Zoom for a button or a key: one step in or out. */
export function stepZoom(z: number, dir: 1 | -1): number {
  return dir > 0 ? z * ZOOM_STEP : z / ZOOM_STEP
}

/** The factor a wheel event zooms by, Ctrl held or a trackpad's pinch: one
 * step at most. A trackpad's small pixel deltas zoom smoothly, a mouse
 * wheel's notch (about 100 pixels, or a line) by one step. */
export function wheelFactor(deltaY: number, deltaMode: number): number {
  if (deltaY === 0) return 1
  if (deltaMode !== 0) return deltaY < 0 ? ZOOM_STEP : 1 / ZOOM_STEP
  return Math.min(ZOOM_STEP, Math.max(1 / ZOOM_STEP, Math.exp(-deltaY * 0.01)))
}

/** Two fingers: the distance and the midpoint of two points. */
export function pinchOf(a: { x: number; y: number }, b: { x: number; y: number }) {
  return { d: Math.hypot(a.x - b.x, a.y - b.y) || 1, x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 }
}

/** The room around the content, in CSS pixels. */
export interface Pads { l: number; t: number; r: number; b: number }

/** At least this much of the content stays in the view. */
const IN_VIEW = 48

/** The room the content needs so that its box can sit at `at` (from the
 * view's top left corner): a gesture keeps its point even where the content
 * ends or is smaller than the view. Some of the content stays in view. */
export function padsFor(args: { at: { x: number; y: number }; content: Size; view: Size; base: Pads }): Pads {
  const { at, content, view, base } = args
  const x = Math.min(view.w - IN_VIEW, Math.max(IN_VIEW - content.w, at.x))
  const y = Math.min(view.h - IN_VIEW, Math.max(IN_VIEW - content.h, at.y))
  return {
    l: Math.max(base.l, x),
    t: Math.max(base.t, y),
    r: Math.max(base.r, view.w - x - content.w),
    b: Math.max(base.b, view.h - y - content.h),
  }
}

/** Where the content rests on one axis with no room around it: all of it at
 * its place while it fits between `from` and `to`, else no edge of it inside
 * them. `at` is where it would start. */
export function restsAt(at: number, length: number, from: number, to: number, place: 'start' | 'middle'): number {
  const spare = to - from - length
  if (spare >= 0) return place === 'start' ? from : from + spare / 2
  return Math.min(from, Math.max(to - length, at))
}

/** Where to scroll after a zoom by `k` so the content point that sat at
 * `local` (content pixels before the zoom) lands under the screen point
 * `target`, given where the content's box now starts on screen (`boxLeft`,
 * `boxTop`, read after the new layout) and the current scroll. */
export function scrollAfterZoom(args: {
  local: { x: number; y: number }
  k: number
  target: { x: number; y: number }
  box: { left: number; top: number }
  scroll: { left: number; top: number }
}): { left: number; top: number } {
  const { local, k, target, box, scroll } = args
  return {
    left: scroll.left + (box.left + local.x * k - target.x),
    top: scroll.top + (box.top + local.y * k - target.y),
  }
}

/** The zoom shown as a person reads it. */
export function zoomPercent(z: number): number {
  return Math.round(z * 100)
}

/** A quarter turn of a box. */
export function turned(size: Size, quarterTurns: number): Size {
  return quarterTurns % 2 === 0 ? size : { w: size.h, h: size.w }
}

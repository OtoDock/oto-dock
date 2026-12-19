import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { flushSync } from 'react-dom'
import { blockedByModal } from '../../lib/ui/modalLayers'
import { isEditable } from '../../lib/ui/editable'
import {
  clampZoom, fitZoom, nextStep, padsFor, pinchOf, restsAt, scrollAfterZoom, stepZoom, tallestZoom, wheelFactor, zoomBounds,
  type FitMode, type Pads, type Size, type ZoomMode,
} from './zoomMath'
import { VIEWER_KIND, type ViewerKind } from './viewerSource'

/**
 * The viewer's one zoom and pan engine, for a picture and a PDF alike.
 *
 * The content sits in a native scroll container and is laid out at the
 * committed zoom, so scrolling is the browser's own (a finger's fling, the
 * scrollbar, a selection dragged past the edge, a match brought into view).
 * A gesture (two fingers, Ctrl with the wheel, a trackpad's pinch, a step)
 * only transforms what is drawn around its point, at once; when it rests the
 * zoom is committed: the content is laid out at the new size, the scroll
 * keeps the gesture's point where it was and the transform goes. Where the
 * content ends, or is smaller than the view, the room around it grows so the
 * point still stays. A step of a button or a key and a fit name no point:
 * they rest with no room, and are shown going there.
 *
 * One finger scrolls (`touch-action: pan-x pan-y`); a mouse drag that starts
 * away from text pans; a press on text keeps the browser's own selection,
 * since the pointer is captured only after it moved.
 */

/** Space around the content inside the view, in CSS pixels. */
export const VIEW_PAD = 12
/** A gesture rests this long after its last event before it is committed. */
const REST_MS = 150
/** A step's animation (none under reduced motion). */
const STEP_MS = 160
/** A mouse drag pans once it moved this far. */
const DRAG_SLOP = 6
/** Two fingers that rest on a screen are never quite still: a touch whose
 * zoom changed by less than this, and whose middle moved less than these
 * pixels, chose nothing. */
const TOUCH_ZOOM = 0.01
const TOUCH_SLOP = 4
/** A wheel and a trackpad tell what they mean: only a zoom that came back is none. */
const SAME_ZOOM = 1e-6
/** Two taps this close in time and place are a double tap. */
const TAP_MS = 300
const TAP_PX = 40

/** Text the person may select: a drag that starts on it selects. */
export const TEXT_SELECTOR = 'div[data-viewer-text] span'

/** The pointer that drags the view: a finger pans it natively. */
const MOUSE = 'mouse'

/** Whether an event is the view's own. React also hands it the events of what
 * a child draws elsewhere (the find bar). */
const inside = (e: React.SyntheticEvent, c: HTMLElement | null): c is HTMLElement => !!c && c.contains(e.target as Node)

/** Whether a press pans: the main button, away from text, from a control and
 * from the view's own scrollbars. */
function pans(e: React.MouseEvent, c: HTMLElement): boolean {
  if (e.button !== 0) return false
  if ((e.target as Element).closest?.(`${TEXT_SELECTOR}, button, input, a, textarea, select`)) return false
  const r = c.getBoundingClientRect()
  return e.clientX < r.left + c.clientLeft + c.clientWidth && e.clientY < r.top + c.clientTop + c.clientHeight
}

export interface ZoomPanOptions {
  kind: ViewerKind
  /** The content's size at zoom 1, turned; zero until it is known. */
  size: Size
  /** A PDF's page at a height of the content (zoom 1), a page's size and where
   * it starts: a fit fits the page in view when the person asks for it, and a
   * fit to the page shows the whole of it. */
  pageAt?: (y: number) => number
  pageSize?: (page: number) => Size
  pageTop?: (page: number) => number
  /** Space kept free at the view's top and bottom for the bars over it, in
   * CSS pixels (the padding the host gives the content). */
  topSpace?: number
  bottomSpace?: number
  /** Whether the view sits at the fit (a gallery's swipe and arrows). */
  onAtFit?: (atFit: boolean) => void
  /** A gallery's previous and next, for the arrow keys at the fit. */
  onPrev?: () => void
  onNext?: () => void
}

/** The view's size without the space kept free around the content. */
const inPads = (view: Size, bottom: number): Size => ({ w: Math.max(0, view.w - 2 * VIEW_PAD), h: Math.max(0, view.h - VIEW_PAD - bottom) })

export interface VisibleRect { x: number; y: number; w: number; h: number }

/** A scroll before the browser cut it to what is left of smaller content. */
const uncut = (now: number, was: number, room: number) => (was > now && now >= room - 1 ? was : now)

interface Live {
  /** The content point the gesture holds, in content pixels at the committed zoom. */
  local: { x: number; y: number }
  /** Where that point sat on screen when the gesture started. */
  start: { x: number; y: number }
  k: number
  dx: number
  dy: number
  /** Made by fingers on the screen. */
  touch?: boolean
}

const reducedMotion = () =>
  typeof window !== 'undefined' && !!window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

export function useZoomPan({
  kind, size, pageAt, pageSize, pageTop, topSpace = VIEW_PAD, bottomSpace = VIEW_PAD, onAtFit, onPrev, onNext,
}: ZoomPanOptions) {
  // The scroll container and the content, as callback refs: the listeners
  // attach when the container mounts.
  const containerRef = useRef<HTMLDivElement | null>(null)
  const contentRef = useRef<HTMLDivElement | null>(null)
  const [containerEl, setContainerEl] = useState<HTMLDivElement | null>(null)
  const setContainer = useCallback((el: HTMLDivElement | null) => { containerRef.current = el; setContainerEl(el) }, [])
  const setContent = useCallback((el: HTMLDivElement | null) => { contentRef.current = el }, [])
  const [view, setView] = useState<Size>({ w: 0, h: 0 })
  const box: Size = useMemo(() => inPads(view, bottomSpace), [view, bottomSpace])
  const [mode, setMode] = useState<ZoomMode>(kind === VIEWER_KIND.pdf ? 'width' : 'page')
  const [chosen, setZoom] = useState(1)
  // Content that grew past what a browser lays out is shown smaller.
  const zoom = Math.min(chosen, tallestZoom(size.h))
  const [gesturing, setGesturing] = useState(false)
  const [pads, setPads] = useState<Pads | null>(null)
  // Counts the gestures that came to rest: each is settled, changed zoom or not.
  const [rests, setRests] = useState(0)
  const [visible, setVisible] = useState<VisibleRect>({ x: 0, y: 0, w: 0, h: 0 })

  const zoomRef = useRef(zoom)
  // What the view showed last: its top left and its middle across in zoom 1
  // units, where the content started across the scroller (its own place while
  // it is narrower than the view), the scroll, the zoom, and the view's whole
  // size on screen.
  const seen = useRef({ x: 0, y: 0, middle: 0, left: 0, scrollLeft: 0, scrollTop: 0, zoom: 1, w: 0, h: 0 })
  // The view's size the layout knows (a resize is heard after the scroll it
  // may cause).
  const viewRef = useRef(view)
  const live = useRef<Live | null>(null)
  const pending = useRef<{ local: { x: number; y: number }; k: number; target: { x: number; y: number } } | null>(null)
  const restTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  // A step's zoom until it is laid out: the next step (a key held, a quick
  // second press) builds on it, and a step in flight is cut short.
  const stepTarget = useRef<number | null>(null)
  const stepTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const stepFinish = useRef<(() => void) | null>(null)
  const stepLive = useRef<Live | null>(null)
  // Two fingers on the view, from where they landed.
  const pinch = useRef<{ d: number; x: number; y: number } | null>(null)

  const sizeOk = size.w > 0 && size.h > 0
  // The page a fit fits, chosen when the person asks for it (a PDF's pages
  // may differ: scrolling never changes the zoom).
  const [fitPage, setFitPage] = useState(0)
  const fitOf = useCallback((m: FitMode, page = fitPage, inBox = box) => (
    Math.min(fitZoom(m, pageSize ? pageSize(page) : size, inBox, kind), tallestZoom(size.h))
  ), [size, pageSize, fitPage, box, kind])
  const defaultFit: FitMode = kind === VIEWER_KIND.pdf ? 'width' : 'page'
  const fit = fitOf(defaultFit)
  const bounds = zoomBounds(fit, kind, size.h, fitZoom('width', size, box, kind))
  const boundsRef = useRef(bounds)
  const roomRef = useRef({ size, fitOf, pageAt, pageTop, pads, top: topSpace, bottom: bottomSpace })
  const onAtFitRef = useRef(onAtFit)
  // The latest values for the handlers, which outlive a render.
  useLayoutEffect(() => {
    zoomRef.current = zoom
    boundsRef.current = bounds
    roomRef.current = { size, fitOf, pageAt, pageTop, pads, top: topSpace, bottom: bottomSpace }
    onAtFitRef.current = onAtFit
  })

  // A fit follows the view and the content: a resize, a turn, a PDF loaded.
  // A free zoom stays, with the point at the view's top left. A gesture is
  // not disturbed: it ends in a zoom of the person's own.
  const fitNow = mode === 'free' ? null : fitOf(mode)
  // A fit on its way to the layout: what the view shows is not read until then.
  const following = useRef(false)
  useLayoutEffect(() => {
    if (fitNow == null || !sizeOk || box.w <= 0 || gesturing) return
    following.current = Math.abs(fitNow - zoomRef.current) > 1e-6
    if (following.current) setZoom(fitNow)
  }, [fitNow, sizeOk, box.w, gesturing])

  const readVisible = useCallback(() => {
    const c = containerRef.current
    const el = contentRef.current
    if (!c || !el) return
    const z = zoomRef.current || 1
    const next = {
      x: (c.scrollLeft - el.offsetLeft) / z,
      y: (c.scrollTop - el.offsetTop) / z,
      w: c.clientWidth / z,
      h: c.clientHeight / z,
    }
    const whole = c.getBoundingClientRect()
    seen.current = {
      x: next.x, y: next.y, middle: next.x + next.w / 2, left: el.offsetLeft,
      scrollLeft: c.scrollLeft, scrollTop: c.scrollTop, zoom: z, w: whole.width, h: whole.height,
    }
    setVisible((v) => {
      return v.x === next.x && v.y === next.y && v.w === next.w && v.h === next.h ? v : next
    })
  }, [])

  /** The view after a scroll the viewer did not make. A resize the layout has
   * not heard of may have made it: the room is laid out again, or a fit
   * follows, for the place from before. */
  const readScrolled = useCallback(() => {
    const c = containerRef.current
    const { w, h } = viewRef.current
    if (c && (c.clientWidth !== w || c.clientHeight !== h)) return
    readVisible()
  }, [readVisible])

  const setTransform = useCallback((l: Live | null, animate = false) => {
    const el = contentRef.current
    if (!el) return
    if (!l) {
      el.style.transition = ''
      el.style.transform = ''
      el.style.transformOrigin = ''
      return
    }
    el.style.transition = animate ? `transform ${STEP_MS}ms ease-out` : ''
    el.style.transformOrigin = `${l.local.x}px ${l.local.y}px`
    el.style.transform = `translate(${l.dx}px, ${l.dy}px) scale(${l.k})`
  }, [])

  // The commit's second half, after the new layout: scroll so the held point
  // sits where the gesture left it, with the transform dropped in the same
  // frame.
  useLayoutEffect(() => {
    const p = pending.current
    const c = containerRef.current
    const el = contentRef.current
    following.current = false
    if (!c || !el) return
    if (!p) {
      // A fit that followed a resize or a turn: the view stays on its place,
      // by its middle across (a page narrower than others is in the middle).
      const { y, middle, zoom: was } = seen.current
      if (was === zoom) return
      c.scrollLeft = el.offsetLeft + middle * zoom - c.clientWidth / 2
      if (y > 0) c.scrollTop = el.offsetTop + y * zoom
      readVisible()
      return
    }
    pending.current = null
    stepTarget.current = null
    // A box on screen includes the transform: it goes before the box is read.
    setTransform(null)
    const r = el.getBoundingClientRect()
    const s = scrollAfterZoom({
      local: p.local, k: p.k, target: p.target,
      box: { left: r.left, top: r.top },
      scroll: { left: c.scrollLeft, top: c.scrollTop },
    })
    c.scrollLeft = s.left
    c.scrollTop = s.top
    readVisible()
  }, [zoom, pads, rests, setTransform, readVisible])

  /** Hold the content point under a screen point for a gesture. */
  const hold = useCallback((x: number, y: number): Live | null => {
    const el = contentRef.current
    if (!el) return null
    const r = el.getBoundingClientRect()
    return { local: { x: x - r.left, y: y - r.top }, start: { x, y }, k: 1, dx: 0, dy: 0 }
  }, [])

  /** The room the content needs for its box to sit at `at` (from the view's
   * top left corner): none at the page's fit or under it, where a page goes
   * back to its place. `held` are heights of the content (zoom 1 units)
   * whose pages count, beside the page last fitted. */
  const roomAt = useCallback((z: number, at: { x: number; y: number }, held: number[]): Pads | null => {
    const c = containerRef.current
    if (!c) return null
    const { size: s, fitOf: fits, pageAt: page, top, bottom } = roomRef.current
    const now = { w: c.clientWidth, h: c.clientHeight }
    const inBox = inPads(now, bottom)
    const lowest = Math.min(fits('page', undefined, inBox), ...(page ? held.map((y) => fits('page', page(y), inBox)) : []))
    if (z <= lowest * 1.001) return null
    return padsFor({
      at,
      content: { w: s.w * z, h: s.h * z },
      view: now,
      base: { l: VIEW_PAD, t: top, r: VIEW_PAD, b: bottom },
    })
  }, [])

  /** The room for a gesture that rests with its point at `target`. */
  const roomFor = useCallback((z: number, local: { x: number; y: number }, k: number, target: { x: number; y: number }): Pads | null => {
    const c = containerRef.current
    if (!c) return null
    const r = c.getBoundingClientRect()
    const z0 = z / k
    const middle = (r.top + r.height / 2 - (target.y - local.y * k)) / z
    return roomAt(
      z, { x: target.x - local.x * k - r.left - c.clientLeft, y: target.y - local.y * k - r.top - c.clientTop },
      [local.y / z0, middle],
    )
  }, [roomAt])

  /** Lay the room out again for the content's box at `at` (from the view's top
   * left corner), where there is room. A gesture and a step lay it out when
   * they rest, a gesture that chose nothing as well. */
  const roomOwed = useRef(false)
  const layRoomAt = useCallback((c: HTMLElement, at: { x: number; y: number }) => {
    if (!roomRef.current.pads || stepFinish.current) return
    if (live.current) { roomOwed.current = true; return }
    const z = zoomRef.current
    const r = c.getBoundingClientRect()
    pending.current = { local: { x: 0, y: 0 }, k: 1, target: { x: r.left + c.clientLeft + at.x, y: r.top + c.clientTop + at.y } }
    setPads(roomAt(z, at, [(c.clientHeight / 2 - at.y) / z]))
  }, [roomAt])

  // Content that changed its size (a picture's quarter turn; a PDF's pages
  // follow the view themselves): its middle stays where it was.
  const sized = useRef(size)
  useLayoutEffect(() => {
    const was = sized.current
    sized.current = { w: size.w, h: size.h }
    const c = containerRef.current
    if (!c) return
    const z = zoomRef.current
    layRoomAt(c, { x: ((was.w - size.w) / 2 - seen.current.x) * z, y: ((was.h - size.h) / 2 - seen.current.y) * z })
  }, [size.w, size.h, layRoomAt])

  // The view's size. A room is laid out again for the content's place in a
  // view that changed: what was at its middle stays there.
  const layRoomAgain = useCallback((c: HTMLElement) => {
    const was = seen.current
    const z = zoomRef.current
    const r = c.getBoundingClientRect()
    layRoomAt(c, { x: (r.width - was.w) / 2 - was.x * z, y: (r.height - was.h) / 2 - was.y * z })
  }, [layRoomAt])
  useLayoutEffect(() => {
    const el = containerEl
    if (!el) return
    const read = () => {
      const now = { w: el.clientWidth, h: el.clientHeight }
      if (now.w === viewRef.current.w && now.h === viewRef.current.h) return
      viewRef.current = now
      layRoomAgain(el)
      setView(now)
    }
    read()
    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(read)
    ro.observe(el)
    return () => ro.disconnect()
  }, [containerEl, layRoomAgain])

  const commit = useCallback(() => {
    if (restTimer.current) { clearTimeout(restTimer.current); restTimer.current = null }
    const l = live.current
    live.current = null
    stepTarget.current = null
    setGesturing(false)
    const owed = roomOwed.current
    roomOwed.current = false
    if (!l) return
    const z0 = zoomRef.current
    const z1 = clampZoom(z0 * l.k, boundsRef.current)
    // Fingers that touched and left, a wheel that came back: nothing is chosen.
    if (Math.abs(z1 / z0 - 1) < (l.touch ? TOUCH_ZOOM : SAME_ZOOM) && Math.hypot(l.dx, l.dy) < TOUCH_SLOP) {
      setTransform(null)
      const c = containerRef.current
      const el = contentRef.current
      if (owed && c && el) {
        const a = c.getBoundingClientRect()
        const b = el.getBoundingClientRect()
        layRoomAt(c, { x: b.left - a.left - c.clientLeft, y: b.top - a.top - c.clientTop })
      }
      return
    }
    const target = { x: l.start.x + l.dx, y: l.start.y + l.dy }
    pending.current = { local: l.local, k: z1 / z0, target }
    setMode('free')
    setPads(roomFor(z1, l.local, z1 / z0, target))
    setZoom(z1)
    setRests((n) => n + 1)
  }, [roomFor, setTransform, layRoomAt])

  /** Change the live gesture's factor (relative to the gesture's start) and
   * its pan, kept inside the bounds. */
  const moveLive = useCallback((k: number, dx = 0, dy = 0) => {
    const l = live.current
    if (!l) return
    const z0 = zoomRef.current
    l.k = clampZoom(z0 * k, boundsRef.current) / z0
    l.dx = dx
    l.dy = dy
    setTransform(l)
  }, [setTransform])

  const restSoon = useCallback(() => {
    if (restTimer.current) clearTimeout(restTimer.current)
    restTimer.current = setTimeout(commit, REST_MS)
  }, [commit])

  /** Lay out what is still only shown (a step's animation, a wheel's rest),
   * so the next gesture holds a point of the real layout. */
  const settle = useCallback(() => {
    const finish = stepFinish.current
    if (finish) flushSync(finish)
    if (restTimer.current) flushSync(commit)
  }, [commit])

  /** Zoom to `z` around a screen point, or around the view's centre to where
   * the content rests with no room, animated unless the person asked for less
   * motion. The page a fit fits is the fit's from where the step is laid out:
   * the fit that holds until then is another page's. Two fingers on the view
   * come first. */
  const zoomTo = useCallback((z: number, at?: { x: number; y: number }, nextMode: ZoomMode = 'free', page?: number) => {
    const c = containerRef.current
    if (!c || pinch.current) return
    settle()
    const r = c.getBoundingClientRect()
    const keeps = !!at && nextMode === 'free'
    const pt = at ?? { x: r.left + r.width / 2, y: r.top + r.height / 2 }
    const l = hold(pt.x, pt.y)
    if (!l) return
    const z0 = zoomRef.current
    const z1 = nextMode === 'free' ? clampZoom(z, boundsRef.current) : z
    stepTarget.current = z1
    l.k = z1 / z0
    if (!keeps) {
      const { size: s, pageTop: topOf, top, bottom } = roomRef.current
      const left = r.left + c.clientLeft
      const above = r.top + c.clientTop
      const raw = { x: pt.x - l.local.x * l.k, y: pt.y - l.local.y * l.k }
      // A page fitted whole starts at the view's top.
      const down = nextMode === 'page' && page != null && topOf ? above + top - topOf(page) * z1 : raw.y
      // A fit's page is in the middle of the pages, as wide as they may be.
      l.dx = (nextMode === 'free'
        ? restsAt(raw.x, s.w * z1, left + VIEW_PAD, left + c.clientWidth - VIEW_PAD, 'middle')
        : left + (c.clientWidth - s.w * z1) / 2) - raw.x
      l.dy = restsAt(down, s.h * z1, above + top, above + c.clientHeight - bottom, kind === VIEWER_KIND.pdf ? 'start' : 'middle') - raw.y
    }
    const target = { x: l.start.x + l.dx, y: l.start.y + l.dy }
    const finish = () => {
      if (stepTimer.current) clearTimeout(stepTimer.current)
      stepTimer.current = null
      stepFinish.current = null
      stepLive.current = null
      pending.current = { local: l.local, k: l.k, target }
      if (page != null) setFitPage(page)
      setMode(nextMode)
      setPads(keeps ? roomFor(z1, l.local, l.k, target) : null)
      setZoom(z1)
      setRests((n) => n + 1)
    }
    if (reducedMotion() || (Math.abs(l.k - 1) < 1e-9 && !l.dx && !l.dy)) { finish(); return }
    setTransform(l, true)
    stepLive.current = l
    stepFinish.current = finish
    stepTimer.current = setTimeout(finish, STEP_MS)
  }, [hold, setTransform, settle, roomFor, kind])
  // A step's timer ends with the viewer.
  useEffect(() => () => {
    if (stepTimer.current) clearTimeout(stepTimer.current)
    stepTimer.current = null
    stepFinish.current = null
    stepLive.current = null
  }, [])

  const zoomIn = useCallback(() => zoomTo(stepZoom(stepTarget.current ?? zoomRef.current, 1)), [zoomTo])
  const zoomOut = useCallback(() => zoomTo(stepZoom(stepTarget.current ?? zoomRef.current, -1)), [zoomTo])
  const fitTo = useCallback((m: FitMode) => {
    let page: number | undefined
    if (pageAt) {
      const c = containerRef.current
      const el = contentRef.current
      const top = c && el ? (c.scrollTop - el.offsetTop + c.clientHeight / 2) / (zoomRef.current || 1) : 0
      page = pageAt(top)
    }
    const z = fitOf(m, page)
    const c = containerRef.current
    if (!c) return
    // A fit keeps the content's top in view: hold the point at the view's top centre.
    const r = c.getBoundingClientRect()
    zoomTo(z, { x: r.left + r.width / 2, y: r.top + topSpace }, m, page)
  }, [fitOf, zoomTo, pageAt, topSpace])
  const stepAt = useCallback((x: number, y: number) => {
    const z = nextStep(stepTarget.current ?? zoomRef.current, fit)
    zoomTo(z, { x, y }, Math.abs(z - fit) < 1e-9 ? defaultFit : 'free')
  }, [fit, defaultFit, zoomTo])

  // Wheel, touch and Safari's gesture events need listeners that may cancel.
  useEffect(() => {
    const c = containerEl
    if (!c) return
    // A finger's end is told to what it landed on, which a page drawn again
    // under it may have taken out of the view.
    let landed: EventTarget[] = []
    const onWheel = (e: WheelEvent) => {
      if (pinch.current) { e.preventDefault(); return }
      const zoomWheel = e.ctrlKey || e.metaKey || kind === VIEWER_KIND.picture
      if (!zoomWheel) return
      e.preventDefault()
      if (!live.current) {
        settle()
        live.current = hold(e.clientX, e.clientY)
        setGesturing(true)
      }
      const l = live.current
      if (!l) return
      moveLive(l.k * wheelFactor(e.deltaY, e.deltaMode))
      restSoon()
    }
    const onTouchStart = (e: TouchEvent) => {
      if (e.touches.length !== 2) return
      if (e.cancelable) e.preventDefault()
      const [a, b] = [e.touches[0], e.touches[1]]
      const fingers = pinchOf({ x: a.clientX, y: a.clientY }, { x: b.clientX, y: b.clientY })
      settle()
      pinch.current = fingers
      const l = hold(fingers.x, fingers.y)
      live.current = l && { ...l, touch: true }
      watch([a.target, b.target])
      setGesturing(true)
    }
    const onTouchMove = (e: TouchEvent) => {
      const from = pinch.current
      if (!from || e.touches.length < 2) return
      if (e.cancelable) e.preventDefault()
      const [a, b] = [e.touches[0], e.touches[1]]
      const now = pinchOf({ x: a.clientX, y: a.clientY }, { x: b.clientX, y: b.clientY })
      moveLive(now.d / from.d, now.x - from.x, now.y - from.y)
    }
    const onTouchEnd = (e: Event) => {
      if (!pinch.current || (e as TouchEvent).touches.length >= 2) return
      pinch.current = null
      commit()
    }
    const watch = (targets: EventTarget[]) => {
      for (const t of landed) for (const k of ['touchend', 'touchcancel']) t.removeEventListener(k, onTouchEnd)
      landed = targets.filter((t) => t && t !== c)
      for (const t of landed) for (const k of ['touchend', 'touchcancel']) t.addEventListener(k, onTouchEnd)
    }
    // Safari: a trackpad's pinch arrives as gesture events alone; on a phone
    // they come beside the touches, which the pinch above already reads.
    type GestureEvent = Event & { scale: number; clientX: number; clientY: number }
    let gestureBase = 1
    const onGestureStart = (e: Event) => {
      e.preventDefault()
      if (pinch.current) return
      settle()
      const g = e as GestureEvent
      live.current = hold(g.clientX, g.clientY)
      gestureBase = 1
      setGesturing(true)
    }
    const onGestureChange = (e: Event) => {
      e.preventDefault()
      if (pinch.current || !live.current) return
      moveLive(gestureBase * (e as GestureEvent).scale)
    }
    const onGestureEnd = (e: Event) => {
      e.preventDefault()
      if (pinch.current) return
      commit()
    }
    c.addEventListener('wheel', onWheel, { passive: false })
    c.addEventListener('touchstart', onTouchStart, { passive: false })
    c.addEventListener('touchmove', onTouchMove, { passive: false })
    c.addEventListener('touchend', onTouchEnd)
    c.addEventListener('touchcancel', onTouchEnd)
    c.addEventListener('gesturestart', onGestureStart)
    c.addEventListener('gesturechange', onGestureChange)
    c.addEventListener('gestureend', onGestureEnd)
    return () => {
      c.removeEventListener('wheel', onWheel)
      c.removeEventListener('touchstart', onTouchStart)
      c.removeEventListener('touchmove', onTouchMove)
      c.removeEventListener('touchend', onTouchEnd)
      c.removeEventListener('touchcancel', onTouchEnd)
      c.removeEventListener('gesturestart', onGestureStart)
      c.removeEventListener('gesturechange', onGestureChange)
      c.removeEventListener('gestureend', onGestureEnd)
      watch([])
      pinch.current = null
      if (restTimer.current) clearTimeout(restTimer.current)
    }
  }, [containerEl, kind, hold, moveLive, restSoon, commit, settle])

  // A mouse drag away from text pans; a double tap or a double click away
  // from text steps the zoom.
  const drag = useRef<{ id: number; x: number; y: number; left: number; top: number; moving: boolean } | null>(null)
  const lastTap = useRef({ t: 0, x: 0, y: 0 })
  // A double tap's own double click, which some browsers send after it.
  const tapStepAt = useRef(0)
  const onPointerDown = useCallback((e: React.PointerEvent) => {
    const c = containerRef.current
    if (!inside(e, c)) return
    if (e.pointerType === 'touch') {
      const now = Date.now()
      const t = lastTap.current
      if (e.isPrimary && now - t.t < TAP_MS && Math.hypot(e.clientX - t.x, e.clientY - t.y) < TAP_PX) {
        lastTap.current = { t: 0, x: 0, y: 0 }
        tapStepAt.current = now
        e.preventDefault()
        stepAt(e.clientX, e.clientY)
        return
      }
      lastTap.current = { t: now, x: e.clientX, y: e.clientY }
      return
    }
    if (e.pointerType !== MOUSE || !pans(e, c)) return
    drag.current = { id: e.pointerId, x: e.clientX, y: e.clientY, left: c.scrollLeft, top: c.scrollTop, moving: false }
  }, [stepAt])
  // A press that pans selects nothing on its way (pdf.js's own hand does the
  // same): the default it would have is the keyboard's, without its ring.
  const onMouseDown = useCallback((e: React.MouseEvent) => {
    const c = containerRef.current
    if (!inside(e, c) || !pans(e, c)) return
    e.preventDefault()
    const s = window.getSelection()
    if (s && !s.isCollapsed && c.contains(s.anchorNode)) s.removeAllRanges()
    c.focus({ preventScroll: true, focusVisible: false } as FocusOptions)
  }, [])
  const onPointerMove = useCallback((e: React.PointerEvent) => {
    const d = drag.current
    const c = containerRef.current
    if (!d || !c || e.pointerId !== d.id) return
    const dx = e.clientX - d.x
    const dy = e.clientY - d.y
    if (!d.moving) {
      if (Math.hypot(dx, dy) < DRAG_SLOP) return
      d.moving = true
      try { c.setPointerCapture(e.pointerId) } catch { /* the pointer is gone */ }
      c.dataset.dragging = ''
    }
    e.preventDefault()
    c.scrollLeft = d.left - dx
    c.scrollTop = d.top - dy
  }, [])
  const onPointerEnd = useCallback((e: React.PointerEvent) => {
    const d = drag.current
    if (!d || e.pointerId !== d.id) return
    drag.current = null
    const c = containerRef.current
    if (c) delete c.dataset.dragging
  }, [])
  const onDoubleClick = useCallback((e: React.MouseEvent) => {
    if (!inside(e, containerRef.current)) return
    const target = e.target as Element
    // A double click on a word selects it, as anywhere on a page.
    if (target.closest?.(`${TEXT_SELECTOR}, button, input, a, textarea, select`)) return
    if (Date.now() - tapStepAt.current < 600) return
    stepAt(e.clientX, e.clientY)
  }, [stepAt])

  const atFit = zoom <= fit + 1e-6
  useEffect(() => { onAtFitRef.current?.(atFit) }, [atFit])

  // Keys on the viewer's own element: never the window, never a field.
  const onKeyDown = useCallback((e: React.KeyboardEvent) => {
    if (!inside(e, containerRef.current)) return
    if (e.defaultPrevented || blockedByModal(e.nativeEvent) || isEditable(e.target)) return
    if (e.ctrlKey || e.metaKey || e.altKey) return
    if (e.key === '+' || e.key === '=') { e.preventDefault(); zoomIn(); return }
    if (e.key === '-' || e.key === '_') { e.preventDefault(); zoomOut(); return }
    if (e.key === '0') { e.preventDefault(); fitTo(defaultFit); return }
    if (atFit && e.key === 'ArrowLeft' && onPrev) { e.preventDefault(); onPrev(); return }
    if (atFit && e.key === 'ArrowRight' && onNext) { e.preventDefault(); onNext() }
  }, [zoomIn, zoomOut, fitTo, defaultFit, atFit, onPrev, onNext])

  // What the content shows, for the draws that follow the view.
  useEffect(() => {
    const c = containerEl
    if (!c) return
    let frame = 0
    const onScroll = () => {
      if (frame) return
      frame = requestAnimationFrame(() => { frame = 0; readScrolled() })
    }
    c.addEventListener('scroll', onScroll, { passive: true })
    // The fit that follows a new view starts from what the old one showed.
    if (!following.current) readScrolled()
    return () => {
      c.removeEventListener('scroll', onScroll)
      if (frame) cancelAnimationFrame(frame)
    }
  }, [containerEl, readScrolled, zoom, box])

  /** Scroll so a page (its box in zoom 1 units) starts at the view's top.
   * Across the view stays, unless it would show less than half of the page:
   * then the page is in its middle. */
  const scrollToPage = useCallback((page: { top: number; left: number; w: number }) => {
    const c = containerRef.current
    const el = contentRef.current
    if (!c || !el) return
    const z = zoomRef.current || 1
    c.scrollTop = el.offsetTop + page.top * z - topSpace
    const x = (c.scrollLeft - el.offsetLeft) / z
    const w = c.clientWidth / z
    const shown = Math.min(page.left + page.w, x + w) - Math.max(page.left, x)
    if (shown < Math.min(page.w, w) / 2) c.scrollLeft = el.offsetLeft + (page.left + page.w / 2) * z - c.clientWidth / 2
    readVisible()
  }, [readVisible, topSpace])

  // A bar that opens or closes over the top moves the content by what the
  // space above it grew (a room there may hold the bar already): the view stays.
  const spaced = useRef(topSpace)
  useLayoutEffect(() => {
    const c = containerRef.current
    const room = roomRef.current.pads?.t ?? 0
    const by = Math.max(room, topSpace) - Math.max(room, spaced.current)
    spaced.current = topSpace
    if (c && by && c.scrollTop > 0) c.scrollTop += by
  }, [topSpace])

  /** Move the view with what it shows (zoom 1 units) when the content's parts
   * move: `to` says where a point of it is now. Across, the view's middle is
   * kept: content that fitted the view was in its middle, and one that no
   * longer fits starts at the view's left. The point a gesture or a step holds
   * moves with its part. */
  const follow = useCallback((to: (x: number, y: number) => { x: number; y: number }) => {
    const c = containerRef.current
    const el = contentRef.current
    if (!c || !el) return
    const z = zoomRef.current || 1
    const half = c.clientWidth / 2
    const was = seen.current
    const x = (uncut(c.scrollLeft, was.scrollLeft, c.scrollWidth - c.clientWidth) - was.left + half) / z
    const y = (uncut(c.scrollTop, was.scrollTop, c.scrollHeight - c.clientHeight) - el.offsetTop) / z
    const now = to(x, Math.max(0, y))
    c.scrollLeft = el.offsetLeft + now.x * z - half
    if (y > 0) c.scrollTop = el.offsetTop + now.y * z
    const l = live.current ?? stepLive.current
    if (l) {
      const held = to(l.local.x / z, l.local.y / z)
      l.local = { x: held.x * z, y: held.y * z }
      setTransform(l, l === stepLive.current)
    }
    readVisible()
    layRoomAt(c, { x: half - now.x * z, y: -(y > 0 ? now.y : y) * z })
  }, [readVisible, setTransform, layRoomAt])

  return {
    setContainer, setContent, zoom, mode, fit, bounds, atFit, gesturing, visible, pads,
    zoomIn, zoomOut, fitTo, stepAt, scrollToPage, follow,
    onPointerDown, onPointerMove, onPointerEnd, onMouseDown, onDoubleClick, onKeyDown,
  }
}

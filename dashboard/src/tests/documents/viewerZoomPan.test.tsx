// The viewer's one zoom and pan engine (useZoomPan): the fits, a gesture
// shown as a transform and committed at rest with its point kept, the plain
// wheel per kind, two fingers, a double tap or click (never on text), a
// mouse drag after it moved, keys on the viewer's own element only, and the
// gallery's fit. jsdom lays nothing out: the view is 424 by 624 with a 12 px
// padding, and the content starts at the padding.
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import { useCallback, useImperativeHandle, useLayoutEffect, useRef, forwardRef } from 'react'
import { createPortal } from 'react-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { PageLayout } from '@/components/viewer/pdfLayout'
import { useZoomPan, type ZoomPanOptions } from '@/components/viewer/useZoomPan'
import type { Size } from '@/components/viewer/zoomMath'

type Engine = ReturnType<typeof useZoomPan>

function layOut(container: HTMLDivElement) {
  for (const [k, v, side] of [['clientWidth', 424, 'w'], ['clientHeight', 624, 'h']] as const) {
    Object.defineProperty(container, k, { configurable: true, get: () => (container.dataset.bars ? barred(container)[side] : v) })
  }
  let left = 0
  let top = 0
  // A browser scrolls no further than the content and its padding reach.
  const room = (side: 'x' | 'y') => {
    const d = (container.firstElementChild as HTMLElement | null)?.dataset
    if (!d) return Infinity
    return side === 'x'
      ? Math.max(0, Number(d.l) + Number(d.w) + Number(d.r) - container.clientWidth)
      : Math.max(0, Number(d.t) + Number(d.h) + Number(d.b) - container.clientHeight)
  }
  Object.defineProperty(container, 'scrollLeft', { configurable: true, get: () => Math.min(left, room('x')), set: (v: number) => { left = Math.max(0, Math.min(v, room('x'))) } })
  Object.defineProperty(container, 'scrollTop', { configurable: true, get: () => Math.min(top, room('y')), set: (v: number) => { top = Math.max(0, Math.min(v, room('y'))) } })
  Object.defineProperty(container, 'scrollWidth', { configurable: true, get: () => container.clientWidth + room('x') })
  Object.defineProperty(container, 'scrollHeight', { configurable: true, get: () => container.clientHeight + room('y') })
  // The whole view on screen: a scrollbar takes from the client size alone.
  container.getBoundingClientRect = () => {
    const width = Number(container.dataset.wide ?? container.clientWidth)
    const height = Number(container.dataset.tall ?? container.clientHeight)
    return { left: 0, top: 0, width, height, right: width, bottom: height, x: 0, y: 0, toJSON: () => ({}) }
  }
}

/** The view inside classic scrollbars: each takes 15 px of the other side, and
 * is there while the content with its padding does not fit. */
function barred(container: HTMLElement) {
  const d = (container.firstElementChild as HTMLElement | null)?.dataset
  const size = { w: Number(container.dataset.wide), h: Number(container.dataset.tall) }
  if (!d) return size
  const across = Number(d.l) + Number(d.w) + Number(d.r)
  const down = Number(d.t) + Number(d.h) + Number(d.b)
  const inside = { ...size }
  for (let i = 0; i < 2; i++) {
    if (across > inside.w + 1e-6) inside.h = size.h - 15
    if (down > inside.h + 1e-6) inside.w = size.w - 15
  }
  return inside
}

/** Where the content is laid out in the scroller: after its padding, centred
 * across while it is narrower than the view, a picture down too (unless a
 * gesture placed it). */
function laidAt(el: HTMLElement) {
  const { l, r, t, b, w, h, placed, kind } = el.dataset
  const across = el.parentElement!.clientWidth - Number(l) - Number(w) - Number(r)
  const down = kind === 'picture' ? el.parentElement!.clientHeight - Number(t) - Number(h) - Number(b) : 0
  return { x: Number(l) + (placed ? 0 : Math.max(0, across / 2)), y: Number(t) + (placed ? 0 : Math.max(0, down / 2)) }
}

/** The content's box on screen as a browser reads it: where it is laid out,
 * moved and scaled by the inline transform it carries at that moment. */
function boxOf(el: HTMLElement) {
  const c = el.parentElement!
  const t = /translate\((-?[\d.e-]+)px, (-?[\d.e-]+)px\) scale\(([\d.e-]+)\)/.exec(el.style.transform)
  const [dx, dy, k] = t ? [Number(t[1]), Number(t[2]), Number(t[3])] : [0, 0, 1]
  const [ox, oy] = el.style.transformOrigin ? el.style.transformOrigin.split(' ').map(Number.parseFloat) : [0, 0]
  const at = laidAt(el)
  const left = at.x - c.scrollLeft + dx + ox * (1 - k)
  const top = at.y - c.scrollTop + dy + oy * (1 - k)
  return { left, top, width: 0, height: 0, right: left, bottom: top, x: left, y: top, toJSON: () => ({}) }
}

/** Where a content point (its pixels at the opening zoom, `zoom` 0.5) is now. */
const onScreen = (content: HTMLElement, zoom: number, at: { x: number; y: number }) => {
  const r = boxOf(content)
  return { x: r.left + (at.x * zoom) / 0.5, y: r.top + (at.y * zoom) / 0.5 }
}

/** The content point under a screen point (zoom 1 units), and where it is. */
const pointAt = (content: HTMLElement, zoom: number, at: { x: number; y: number }) => {
  const r = boxOf(content)
  return { x: (at.x - r.left) / zoom, y: (at.y - r.top) / zoom }
}
const screenOf = (content: HTMLElement, zoom: number, p: { x: number; y: number }) => {
  const r = boxOf(content)
  return { x: r.left + p.x * zoom, y: r.top + p.y * zoom }
}

const wheel = (view: HTMLElement, at: { x: number; y: number }, deltaY: number, more: WheelEventInit = {}) => {
  const e = new WheelEvent('wheel', { deltaY, deltaMode: 0, ctrlKey: true, clientX: at.x, clientY: at.y, bubbles: true, cancelable: true, ...more })
  act(() => { view.dispatchEvent(e) })
  return e
}
const fingers = (a: { x: number; y: number }, b: { x: number; y: number }) => ({
  touches: [{ clientX: a.x, clientY: a.y }, { clientX: b.x, clientY: b.y }],
})
/** Two fingers from `from` px apart to `to` around `at`, moved by `by`. */
const pinch = (view: HTMLElement, at: { x: number; y: number }, from: number, to: number, by = { x: 0, y: 0 }) => {
  fireEvent.touchStart(view, fingers({ x: at.x - from / 2, y: at.y }, { x: at.x + from / 2, y: at.y }))
  fireEvent.touchMove(view, fingers({ x: at.x + by.x - to / 2, y: at.y + by.y }, { x: at.x + by.x + to / 2, y: at.y + by.y }))
  act(() => { fireEvent.touchEnd(view, { touches: [] }) })
}

const Harness = forwardRef<Engine, { opts: ZoomPanOptions; layout?: PageLayout }>(function Harness({ opts, layout }, ref) {
  const zp = useZoomPan(opts)
  useImperativeHandle(ref, () => zp, [zp])
  const { setContainer, setContent, zoom, pads, follow } = zp
  // As the viewer does when a page's size is learned, or the pages turn.
  const laid = useRef<PageLayout | null>(null)
  useLayoutEffect(() => {
    const before = laid.current
    laid.current = layout ?? null
    if (before && layout && before !== layout) follow((x, y) => layout.place(x, y, before))
  }, [layout, follow])
  const container = useCallback((el: HTMLDivElement | null) => {
    if (el) layOut(el)
    setContainer(el)
  }, [setContainer])
  const content = useCallback((el: HTMLDivElement | null) => {
    if (el) {
      Object.defineProperty(el, 'offsetLeft', { configurable: true, get: () => laidAt(el).x })
      Object.defineProperty(el, 'offsetTop', { configurable: true, get: () => laidAt(el).y })
      el.getBoundingClientRect = () => boxOf(el)
    }
    setContent(el)
  }, [setContent])
  return (
    <div
      data-testid="view"
      ref={container}
      tabIndex={0}
      onPointerDown={zp.onPointerDown}
      onPointerMove={zp.onPointerMove}
      onPointerUp={zp.onPointerEnd}
      onMouseDown={zp.onMouseDown}
      onDoubleClick={zp.onDoubleClick}
      onKeyDown={zp.onKeyDown}
    >
      <div
        data-testid="content" ref={content} data-placed={pads ? '1' : ''} data-kind={opts.kind}
        data-l={pads?.l ?? 12} data-t={Math.max(pads?.t ?? 0, opts.topSpace ?? 12)}
        data-r={pads?.r ?? 12} data-b={Math.max(pads?.b ?? 0, opts.bottomSpace ?? 12)}
        data-w={opts.size.w * zoom} data-h={opts.size.h * zoom} style={{ width: opts.size.w * zoom }}
      >
        <div data-viewer-text=""><span data-testid="word">word</span></div>
        <input data-testid="field" />
      </div>
      {createPortal(<div data-testid="elsewhere">1 / 3</div>, document.body)}
    </div>
  )
})

function mount(opts: Partial<ZoomPanOptions> & { size: ZoomPanOptions['size'] }) {
  const engine = { current: null as Engine | null }
  const show = (o: typeof opts) => <Harness ref={(e) => { engine.current = e }} opts={{ kind: 'pdf', ...o }} />
  const r = render(show(opts))
  const q = within(r.container)
  return {
    ...r, ...q, again: (o: typeof opts) => r.rerender(show(o)), engine: () => engine.current!,
    view: q.getByTestId('view'), content: q.getByTestId('content'),
  }
}

/** A PDF's pages, and where one is on screen across. */
function mountPages(first: PageLayout) {
  const engine = { current: null as Engine | null }
  const show = (l: PageLayout) => (
    <Harness ref={(e) => { engine.current = e }} layout={l}
      opts={{ kind: 'pdf', size: l.size, pageAt: (y) => l.pageAt(y), pageSize: (i) => l.pageSize(Math.min(i, l.count - 1)), pageTop: (i) => l.box(i).top }} />
  )
  const r = render(show(first))
  const q = within(r.container)
  const view = q.getByTestId('view')
  const content = q.getByTestId('content')
  let now = first
  return {
    view, content, engine: () => engine.current!,
    learn: (l: PageLayout) => { now = l; r.rerender(show(l)) },
    /** A page's top and bottom edge on screen. */
    down: (i: number) => {
      const { top, h } = now.box(i)
      const z = engine.current!.zoom
      const at = boxOf(content).top + top * z
      return { top: at, bottom: at + h * z }
    },
    /** A page's left and right edge on screen. */
    across: (i: number) => {
      const { left, w } = now.box(i)
      const z = engine.current!.zoom
      const at = boxOf(content).left + left * z
      return { left: at, right: at + w * z, middle: at + (w * z) / 2 }
    },
  }
}

/** Change the view's client size, and tell its observer. */
function resize(view: HTMLElement, size: { w?: number; h?: number }) {
  if (size.w != null) Object.defineProperty(view, 'clientWidth', { configurable: true, value: size.w })
  if (size.h != null) Object.defineProperty(view, 'clientHeight', { configurable: true, value: size.h })
  act(() => { resized.forEach((tell) => tell()) })
}

let reduce = false
let resized: Array<() => void> = []
beforeEach(() => {
  reduce = false
  resized = []
  vi.stubGlobal('ResizeObserver', class {
    constructor(cb: () => void) { resized.push(cb) }
    observe() {}
    disconnect() {}
  })
  vi.stubGlobal('matchMedia', (q: string) => ({ matches: reduce && q.includes('reduce'), media: q, addEventListener() {}, removeEventListener() {} }))
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('the fits', () => {
  it('opens a PDF fitted to the width', () => {
    const { engine } = mount({ size: { w: 800, h: 2000 } })
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(engine().mode).toBe('width')
  })

  it('keeps a content of many pages under the tallest a browser lays out', () => {
    const { engine } = mount({ size: { w: 800, h: 8_000_000 }, pageAt: () => 0, pageSize: () => ({ w: 800, h: 1000 }) })
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(engine().bounds.max).toBeCloseTo(2)
    const taller = mount({ size: { w: 800, h: 80_000_000 }, pageAt: () => 0, pageSize: () => ({ w: 800, h: 20_000 }) })
    expect(taller.engine().zoom).toBeCloseTo(0.2)
  })

  it('opens a picture fitted to the page, never enlarged', () => {
    expect(mount({ kind: 'picture', size: { w: 200, h: 100 } }).engine().zoom).toBe(1)
    expect(mount({ kind: 'picture', size: { w: 1600, h: 1200 } }).engine().zoom).toBeCloseTo(0.25)
  })

  it('fits to the page and back to the width from the buttons', () => {
    reduce = true
    const { engine } = mount({ size: { w: 800, h: 2000 }, pageAt: () => 0, pageSize: () => ({ w: 800, h: 1000 }) })
    act(() => engine().fitTo('page'))
    expect(engine().zoom).toBeCloseTo(0.5)
    act(() => engine().zoomIn())
    expect(engine().zoom).toBeCloseTo(0.625)
    act(() => engine().fitTo('width'))
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(engine().mode).toBe('width')
  })
})

describe('a view that changes size, and one that leaves', () => {
  it('fits the page in view when asked, and a scroll onto another page changes no zoom', () => {
    reduce = true
    const sizes = [{ w: 800, h: 1000 }, { w: 1600, h: 1000 }]
    const { engine, view } = mount({ size: { w: 1600, h: 2010 }, pageAt: (y) => (y < 1005 ? 0 : 1), pageSize: (i) => sizes[i] })
    expect(engine().zoom).toBeCloseTo(0.5)
    act(() => { view.scrollTop = 700; fireEvent.scroll(view) })
    expect(engine().zoom).toBeCloseTo(0.5)
    act(() => engine().fitTo('width'))
    expect(engine().zoom).toBeCloseTo(0.25)
  })

  it('stays on its place when the fit follows a resize, and when the pages move', () => {
    reduce = true
    const { engine, view } = mount({ size: { w: 800, h: 20000 } })
    act(() => { view.scrollTop = 1012; fireEvent.scroll(view) })
    act(() => engine().follow((x, y) => ({ x, y: y + 100 })))
    // 1000 px down at zoom 0.5 is 2000 units; 100 units further is 50 px.
    expect(view.scrollTop).toBeCloseTo(1062)
    resize(view, { w: 824 })
    expect(engine().zoom).toBeCloseTo(1)
    expect(view.scrollTop).toBeCloseTo(12 + 2100)
  })

  it('keeps the fit through a resize, and a zoom the person chose', () => {
    reduce = true
    const { engine, view } = mount({ size: { w: 800, h: 2000 } })
    resize(view, { w: 824 })
    expect(engine().zoom).toBeCloseTo(1)
    expect(engine().mode).toBe('width')
    act(() => engine().zoomIn())
    expect(engine().zoom).toBeCloseTo(1.25)
    resize(view, { w: 424 })
    expect(engine().zoom).toBeCloseTo(1.25)
  })

  it('keeps a zoom made with two fingers or the wheel through a resize', () => {
    vi.useFakeTimers()
    const two = mount({ size: { w: 800, h: 2000 } })
    pinch(two.view, { x: 200, y: 300 }, 100, 150)
    expect(two.engine().mode).toBe('free')
    resize(two.view, { w: 824 })
    expect(two.engine().zoom).toBeCloseTo(0.75)
    two.unmount()
    const one = mount({ size: { w: 800, h: 2000 } })
    wheel(one.view, { x: 200, y: 300 }, -100)
    act(() => { vi.advanceTimersByTime(200) })
    resize(one.view, { w: 824 })
    expect(one.engine().zoom).toBeCloseTo(0.625)
  })

  it('lays the room out again for a view that shrinks, around its middle, with the picture in it', () => {
    const { engine, view, content } = mount({ kind: 'picture', size: { w: 200, h: 100 } })
    // A quarter larger and moved 150 px to the right.
    const at = { x: 212, y: 312 }
    pinch(view, at, 100, 125, { x: 150, y: 0 })
    expect(engine().zoom).toBeCloseTo(1.25)
    const before = boxOf(content)
    resize(view, { w: 224 })
    expect(engine().zoom).toBeCloseTo(1.25)
    // The view lost 100 px on each side of its middle.
    expect(boxOf(content).left).toBeCloseTo(Math.min(224 - 48, before.left - 100), 3)
    expect(boxOf(content).top).toBeCloseTo(before.top, 3)
    expect(view.scrollLeft).toBe(0)
    // And down: a phone turned.
    resize(view, { h: 424 })
    expect(boxOf(content).top).toBeCloseTo(before.top - 100, 3)
    // Much narrower still: some of it stays in view.
    resize(view, { w: 100 })
    expect(boxOf(content).left).toBeLessThanOrEqual(100 - 48)
    expect(boxOf(content).left + 250).toBeGreaterThanOrEqual(48)
  })

  it('lays the room out again for a view that grows, from the place before the browser moved its scroll', () => {
    const { engine, view, content } = mount({ kind: 'picture', size: { w: 200, h: 100 } })
    pinch(view, { x: 212, y: 312 }, 100, 125, { x: -250, y: 0 })
    const before = boxOf(content)
    expect(before.left).toBeLessThan(0)
    expect(view.scrollLeft).toBeGreaterThan(0)
    // A wider view scrolls nothing: the browser moved the scroll, and says
    // so, before the view's size is heard.
    vi.stubGlobal('requestAnimationFrame', (f: () => void) => { f(); return 1 })
    Object.defineProperty(view, 'clientWidth', { configurable: true, value: 824 })
    act(() => { fireEvent.scroll(view) })
    expect(view.scrollLeft).toBe(0)
    resize(view, { w: 824 })
    expect(engine().pads).not.toBeNull()
    expect(boxOf(content).left).toBeCloseTo(before.left + 200, 3)
    expect(boxOf(content).top).toBeCloseTo(before.top, 3)
  })

  it('lays the room out again for a scrollbar, with the content where it was and nothing over nothing', () => {
    reduce = true
    const size = { w: 800, h: 2000 }
    const { engine, view, content } = mount({ size, pageAt: () => 0, pageSize: () => size })
    act(() => engine().fitTo('page'))
    pinch(view, { x: 150, y: 300 }, 100, 130)
    const before = boxOf(content)
    expect(engine().pads).not.toBeNull()
    const across = () => ['l', 'w', 'r'].reduce((sum, k) => sum + Number(content.dataset[k]), 0)
    expect(across()).toBeCloseTo(424)
    // The scrollbar takes 15 px of the view, and not of its place on screen.
    view.dataset.wide = '424'
    view.dataset.tall = '624'
    resize(view, { w: 409 })
    expect(boxOf(content).left).toBeCloseTo(before.left, 3)
    expect(boxOf(content).top).toBeCloseTo(before.top, 3)
    expect(across()).toBeCloseTo(409)
  })

  it('lays the room out again for a picture that is turned, with its middle where it was', () => {
    const { engine, view, content, again } = mount({ kind: 'picture', size: { w: 300, h: 100 } })
    pinch(view, { x: 212, y: 312 }, 100, 125, { x: 120, y: 60 })
    expect(engine().pads).not.toBeNull()
    const mid = () => ({ x: boxOf(content).left + Number(content.dataset.w) / 2, y: boxOf(content).top + Number(content.dataset.h) / 2 })
    const before = mid()
    again({ kind: 'picture', size: { w: 100, h: 300 } })
    expect(mid().x).toBeCloseTo(before.x, 3)
    expect(mid().y).toBeCloseTo(before.y, 3)
    const n = (k: string) => Number(content.dataset[k])
    expect(n('l') + n('w') + n('r')).toBeCloseTo(424)
    expect(n('t') + n('h') + n('b')).toBeCloseTo(624)
    // Turned back, and once more.
    again({ kind: 'picture', size: { w: 300, h: 100 } })
    expect(mid().x).toBeCloseTo(before.x, 3)
    expect(mid().y).toBeCloseTo(before.y, 3)
    again({ kind: 'picture', size: { w: 100, h: 300 } })
    expect(mid().y).toBeCloseTo(before.y, 3)
  })

  it('leaves a gesture over a room alone, and a step on its way', () => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ kind: 'picture', size: { w: 200, h: 100 } })
    pinch(view, { x: 212, y: 312 }, 100, 125, { x: 100, y: 0 })
    expect(engine().pads).not.toBeNull()
    const p = pointAt(content, 1.25, { x: 300, y: 312 })
    fireEvent.touchStart(view, fingers({ x: 250, y: 312 }, { x: 350, y: 312 }))
    fireEvent.touchMove(view, fingers({ x: 245, y: 312 }, { x: 355, y: 312 }))
    const shown = content.style.transform
    resize(view, { w: 400 })
    expect(content.style.transform).toBe(shown)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(screenOf(content, engine().zoom, p).x).toBeCloseTo(300, 3)
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    const going = content.style.transform
    expect(going).not.toBe('')
    resize(view, { w: 380 })
    expect(content.style.transform).toBe(going)
    act(() => { vi.advanceTimersByTime(200) })
    expect(content.style.transform).toBe('')
  })

  it.each([
    ['a page at the page\'s fit', { w: 800, h: 2000 }, { x: 150, y: 300 }],
    ['a wide drawing', { w: 1600, h: 1000 }, { x: 80, y: 200 }],
    ['a drawing as the view', { w: 800, h: 1190 }, { x: 300, y: 500 }],
  ])('keeps its point when scrollbars come and go with the zoom: %s', (_n, size, at) => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ size, pageAt: () => 0, pageSize: () => size })
    Object.assign(view.dataset, { bars: '1', wide: '424', tall: '624' })
    // The observer is told until the view's size stays, a few frames at most.
    const settled = () => {
      for (let i = 0; i < 4; i++) {
        const before = barred(view)
        act(() => { resized.forEach((tell) => tell()) })
        const now = barred(view)
        if (now.w === before.w && now.h === before.h) return
      }
      throw new Error('the scrollbars never rest')
    }
    settled()
    act(() => engine().fitTo('page'))
    act(() => { vi.advanceTimersByTime(200) })
    settled()
    for (const d of [-10, -10, -10, -20, -20, -40, 20, 20, 20]) {
      const p = pointAt(content, engine().zoom, at)
      wheel(view, at, d)
      act(() => { vi.advanceTimersByTime(200) })
      settled()
      const held = screenOf(content, engine().zoom, p)
      expect(Math.abs(held.x - at.x)).toBeLessThan(0.5)
      expect(Math.abs(held.y - at.y)).toBeLessThan(0.5)
      // No scrollbar over nothing: the room ends where the view does, when a
      // page is inside it on that side.
      const r = boxOf(content)
      const { w, h } = barred(view)
      const n = (k: string) => Number(content.dataset[k])
      if (r.left >= 12 && r.left + n('w') <= w - 12) expect(n('l') + n('w') + n('r')).toBeLessThanOrEqual(w + 1e-6)
      if (r.top >= 12 && r.top + n('h') <= h - 12) expect(n('t') + n('h') + n('b')).toBeLessThanOrEqual(h + 1e-6)
    }
  })

  it('takes the room away when the view grew so that the zoom is the page\'s fit or under it', () => {
    const { engine, view } = mount({ size: { w: 800, h: 200 } })
    pinch(view, { x: 150, y: 60 }, 40, 60)
    expect(engine().pads).not.toBeNull()
    resize(view, { w: 1224 })
    expect(engine().zoom).toBeCloseTo(0.75)
    expect(engine().pads).toBeNull()
  })

  it('never shows a chosen zoom past the tallest a browser lays out when the content grows', () => {
    reduce = true
    const page = { pageAt: () => 0, pageSize: () => ({ w: 800, h: 1000 }) }
    const { engine, view, again } = mount({ size: { w: 800, h: 8_000_000 }, ...page })
    for (let i = 0; i < 8; i++) act(() => { fireEvent.keyDown(view, { key: '+' }) })
    expect(engine().zoom).toBeCloseTo(2)
    again({ size: { w: 800, h: 32_000_000 }, ...page })
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(engine().zoom).toBeLessThanOrEqual(engine().bounds.max)
    expect(engine().mode).toBe('free')
    // And the person's own zoom again once the content is shorter.
    again({ size: { w: 800, h: 8_000_000 }, ...page })
    expect(engine().zoom).toBeCloseTo(2)
  })

  it('keeps its place when the content that grew is shown smaller', () => {
    reduce = true
    const page = { pageAt: () => 0, pageSize: () => ({ w: 800, h: 1000 }) }
    const { engine, view, content, again } = mount({ size: { w: 800, h: 8_000_000 }, ...page })
    for (let i = 0; i < 8; i++) act(() => { fireEvent.keyDown(view, { key: '+' }) })
    act(() => { view.scrollTop = 2_000_012; fireEvent.scroll(view); engine().follow((x, y) => ({ x, y })) })
    const p = pointAt(content, 2, { x: 212, y: 0 })
    again({ size: { w: 800, h: 32_000_000 }, ...page })
    expect(screenOf(content, engine().zoom, p).y).toBeCloseTo(0, 0)
  })

  it('leaves a fit alone while two fingers are on it', () => {
    const { engine, view } = mount({ size: { w: 800, h: 2000 } })
    fireEvent.touchStart(view, fingers({ x: 150, y: 300 }, { x: 250, y: 300 }))
    fireEvent.touchMove(view, fingers({ x: 160, y: 300 }, { x: 260, y: 300 }))
    resize(view, { w: 824 })
    expect(engine().zoom).toBeCloseTo(0.5)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().mode).toBe('free')
  })

  it('leaves no timer behind when it goes inside a step or a wheel\'s rest', () => {
    vi.useFakeTimers()
    const step = mount({ size: { w: 800, h: 2000 } })
    act(() => { fireEvent.keyDown(step.view, { key: '+' }) })
    expect(vi.getTimerCount()).toBe(1)
    step.unmount()
    expect(vi.getTimerCount()).toBe(0)
    const wheel = mount({ size: { w: 800, h: 2000 } })
    act(() => { wheel.view.dispatchEvent(new WheelEvent('wheel', { deltaY: -100, ctrlKey: true, bubbles: true, cancelable: true })) })
    expect(vi.getTimerCount()).toBe(1)
    wheel.unmount()
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe('what the view shows', () => {
  it('is known from the start, and again when a zoom the person chose meets a view of another size', () => {
    reduce = true
    const { engine, view } = mount({ size: { w: 800, h: 2000 } })
    expect(engine().visible).toEqual({ x: -24, y: -24, w: 848, h: 1248 })
    act(() => engine().zoomIn())
    resize(view, { w: 624, h: 324 })
    expect(engine().zoom).toBeCloseTo(0.625)
    expect(engine().visible.w).toBeCloseTo(624 / 0.625)
    expect(engine().visible.h).toBeCloseTo(324 / 0.625)
  })

  it('keeps its fit while the view or the content has no size', () => {
    reduce = true
    const size = { w: 800, h: 2000 }
    const { engine, view, again } = mount({ size })
    resize(view, { w: 0, h: 0 })
    expect(engine().zoom).toBeCloseTo(0.5)
    resize(view, { w: 424, h: 624 })
    expect(engine().zoom).toBeCloseTo(0.5)
    again({ size: { w: 0, h: 0 } })
    expect(engine().zoom).toBeCloseTo(0.5)
    again({ size: { w: 1600, h: 2000 } })
    expect(engine().zoom).toBeCloseTo(0.25)
  })
})

describe('pages of different widths', () => {
  const A4 = { w: 800, h: 1000 }
  const WIDE = { w: 2400, h: 1600 }
  const pages = (known: Array<[number, Size]> = [], first: Size = A4) => new PageLayout(4, first, new Map(known))

  it('keeps the page it opened on in view when wider ones under it are learned', () => {
    const { engine, view, content, learn, across } = mountPages(pages())
    expect(across(0)).toEqual({ left: 12, right: 412, middle: 212 })
    learn(pages([[1, WIDE]]))
    // As wide as three views: the first page is in the middle of it.
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(Number(content.dataset.w)).toBe(1200)
    expect(across(0)).toEqual({ left: 12, right: 412, middle: 212 })
    expect(view.scrollTop).toBe(0)
    // A wider one still, and the file read again from its first page.
    learn(pages([[1, WIDE], [2, { w: 3200, h: 1600 }]]))
    expect(across(0).middle).toBeCloseTo(212)
    learn(pages())
    expect(across(0).middle).toBeCloseTo(212)
    learn(pages([[3, WIDE]]))
    expect(across(0).middle).toBeCloseTo(212)
  })

  it('keeps a page that is narrower than the view where it is, and in the middle when the view grows', () => {
    reduce = true
    const tall = { w: 800, h: 2000 }
    const { engine, view, learn, across } = mountPages(pages([], tall))
    act(() => engine().fitTo('page'))
    expect(engine().zoom).toBeCloseTo(0.3)
    expect(across(0)).toEqual({ left: 92, right: 332, middle: 212 })
    // The wide page still fits the view at this zoom, and no longer at the next.
    learn(pages([[1, { w: 1200, h: 1600 }]], tall))
    expect(across(0).left).toBeCloseTo(92)
    resize(view, { h: 1224 })
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(view.scrollLeft).toBeGreaterThan(0)
    expect(across(0).middle).toBeCloseTo(212)
  })

  it('keeps a page that was in the middle of the view when a page no longer fits it', () => {
    reduce = true
    const { engine, learn, across } = mountPages(pages([], { w: 800, h: 2000 }))
    act(() => engine().fitTo('page'))
    learn(pages([[1, WIDE]], { w: 800, h: 2000 }))
    expect(across(0).left).toBeCloseTo(92)
    expect(across(0).right).toBeCloseTo(332)
  })

  it('keeps the page in the middle when a phone is turned and turned back, also when the scroll is told first', () => {
    reduce = true
    vi.stubGlobal('requestAnimationFrame', (f: () => void) => { f(); return 1 })
    const { engine, view, learn, across } = mountPages(pages())
    learn(pages([[1, WIDE]]))
    for (const [w, h, zoom] of [[824, 324, 1], [424, 624, 0.5], [1224, 624, 1.5], [424, 624, 0.5]]) {
      // The browser keeps or cuts the scroll in the new view, and says so before its size is heard.
      Object.defineProperty(view, 'clientWidth', { configurable: true, value: w })
      Object.defineProperty(view, 'clientHeight', { configurable: true, value: h })
      act(() => { fireEvent.scroll(view) })
      resize(view, { w, h })
      expect(engine().zoom).toBeCloseTo(zoom)
      expect(across(0).left).toBeCloseTo(12)
      expect(across(0).right).toBeCloseTo(w - 12)
    }
  })

  it('stays on the page it shows when the pages turn, the last one too, where the browser cuts the scroll', () => {
    reduce = true
    const upright = new PageLayout(40, { w: 800, h: 2000 })
    const turned = new PageLayout(40, { w: 2000, h: 800 })
    const { engine, content, learn } = mountPages(upright)
    const inView = (l: PageLayout, page: number) => {
      const top = boxOf(content).top + l.box(page).top * engine().zoom
      return top < 624 && top + l.box(page).h * engine().zoom > 0
    }
    for (const page of [20, 39]) {
      act(() => { engine().scrollToPage(upright.box(page)) })
      expect(inView(upright, page)).toBe(true)
      // Turned pages are shorter: at the old zoom there is less to scroll than before.
      learn(turned)
      expect(engine().zoom).toBeCloseTo(0.2)
      expect(inView(turned, page)).toBe(true)
      learn(upright)
    }
  })

  it('keeps the place a person moved it to, also before a scroll is heard', () => {
    reduce = true
    vi.stubGlobal('requestAnimationFrame', (f: () => void) => { f(); return 1 })
    const { engine, view, content, learn, across } = mountPages(pages())
    act(() => engine().zoomIn())
    act(() => { view.scrollTop = 900; fireEvent.scroll(view) })
    // Moved to one side and back up, not told yet, then to the other.
    for (const [left, top] of [[10, 500], [70, 600]]) {
      view.scrollLeft = left
      view.scrollTop = top
      const before = { ...across(0), top: boxOf(content).top }
      expect(before.middle).not.toBeCloseTo(212)
      learn(pages([[3, { w: 2400 + left, h: 1600 }]]))
      expect(across(0).left).toBeCloseTo(before.left)
      expect(across(0).right).toBeCloseTo(before.right)
      expect(boxOf(content).top).toBeCloseTo(before.top)
      learn(pages())
    }
  })

  it('keeps its place when the file is read again and there is less to scroll than before', () => {
    reduce = true
    vi.stubGlobal('requestAnimationFrame', (f: () => void) => { f(); return 1 })
    const { engine, view, learn, across } = mountPages(pages())
    for (let i = 0; i < 5; i++) act(() => engine().zoomIn())
    learn(pages([[1, WIDE]]))
    // On the first page's right part, past all there is to scroll without the wide page.
    act(() => { view.scrollLeft += 300; fireEvent.scroll(view) })
    const before = across(0)
    expect(view.scrollLeft).toBeGreaterThan(800 * engine().zoom + 24 - 424)
    learn(pages())
    expect(across(0).left).toBeCloseTo(before.left)
    // At the end, not told yet: a last page that is shorter than it was taken for.
    act(() => { view.scrollTop = 100; fireEvent.scroll(view) })
    view.scrollTop = 1e6
    learn(pages([[3, { w: 800, h: 900 }]]))
    const end = view.scrollTop
    view.scrollTop = 1e6
    expect(end).toBeGreaterThan(view.scrollTop - 100 * engine().zoom - 1)
  })

  it('keeps the point of the page it shows when the pages turn', () => {
    reduce = true
    const { learn, across } = mountPages(pages())
    learn(pages([[1, WIDE]]))
    learn(new PageLayout(4, { w: 1000, h: 800 }, new Map([[1, { w: 1600, h: 2400 }]])))
    expect(across(0).left).toBeCloseTo(12)
    expect(across(0).right).toBeCloseTo(412)
  })

  it('keeps the point two fingers hold when a wider page is learned under them', () => {
    const { engine, view, content, learn } = mountPages(pages())
    const p = pointAt(content, 0.5, { x: 100, y: 300 })
    fireEvent.touchStart(view, fingers({ x: 50, y: 300 }, { x: 150, y: 300 }))
    fireEvent.touchMove(view, fingers({ x: 0, y: 300 }, { x: 200, y: 300 }))
    learn(pages([[2, WIDE]]))
    // The page starts 800 units further in, and its point is under the fingers.
    const shown = { x: boxOf(content).left + (p.x + 800), y: boxOf(content).top + p.y }
    expect(shown.x).toBeCloseTo(100, 3)
    expect(shown.y).toBeCloseTo(300, 3)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().zoom).toBeCloseTo(1)
    const held = screenOf(content, 1, { x: p.x + 800, y: p.y })
    expect(held.x).toBeCloseTo(100, 3)
    expect(held.y).toBeCloseTo(300, 3)
  })

  it('keeps the point of a step on its way when a wider page is learned', () => {
    vi.useFakeTimers()
    const { engine, view, content, learn, across } = mountPages(pages())
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    act(() => { vi.advanceTimersByTime(50) })
    learn(pages([[2, WIDE]]))
    // Shown where it was, still on its way.
    expect(content.style.transition).not.toBe('')
    // 400 px of the wide page's side, half of the 400 px page.
    expect(boxOf(content).left + (400 + 200) * 1.25).toBeCloseTo(212)
    act(() => { vi.advanceTimersByTime(200) })
    expect(engine().zoom).toBeCloseTo(0.625)
    expect(across(0).middle).toBeCloseTo(212)
    // Nothing of the step is left for the next page.
    learn(pages([[2, WIDE], [3, { w: 3200, h: 1600 }]]))
    expect(content.style.transform).toBe('')
    expect(across(0).middle).toBeCloseTo(212)
  })

  it.each(['width', 'page'] as const)('brings the page into the middle of the view with the %s fit, from its side', (fit) => {
    vi.useFakeTimers()
    const { engine, view, across } = mountPages(pages([[1, WIDE]]))
    act(() => { view.scrollLeft = 0; fireEvent.scroll(view) })
    expect(across(0).left).toBeGreaterThan(400)
    act(() => engine().fitTo(fit))
    act(() => { vi.advanceTimersByTime(200) })
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(across(0).middle).toBeCloseTo(212)
  })

  it.each([
    ['width', 'width', 600], ['width', 'page', 600], ['page', 'width', 600], ['page', 'page', 600], ['width', 'width', 1500], ['width', 'page', 1500],
  ] as const)('goes from the %s fit to the %s fit of a page of another size with nothing else shown on its way (%i units down it)', (first, next, down) => {
    vi.useFakeTimers()
    const l = pages([[1, WIDE]])
    const { engine, view, content } = mountPages(l)
    if (first === 'page') { act(() => engine().fitTo('page')); act(() => { vi.advanceTimersByTime(200) }) }
    const was = engine().zoom
    // Onto the wide page, whose fit is a third of the first one's.
    act(() => { view.scrollTop = 12 + (l.box(1).top + down) * was - 312; fireEvent.scroll(view) })
    act(() => engine().fitTo(next))
    // The pages are still laid out at the fit that holds, and the step goes from there.
    expect(engine().zoom).toBeCloseTo(was)
    const k = Number(/scale\(([\d.e-]+)\)/.exec(content.style.transform)![1])
    const shown = { ...boxOf(content), zoom: engine().zoom * k }
    act(() => { vi.advanceTimersByTime(200) })
    const rest = boxOf(content)
    expect(engine().mode).toBe(next)
    expect(engine().zoom).toBeCloseTo(400 / 2400)
    expect(shown.zoom).toBeCloseTo(engine().zoom)
    expect(rest.left).toBeCloseTo(shown.left, 3)
    expect(rest.top).toBeCloseTo(shown.top, 3)
  })

  it('keeps its fit and its limits when another page\'s fit is asked for under two fingers', () => {
    reduce = true
    const l = pages([[1, WIDE]])
    const { engine, view } = mountPages(l)
    act(() => { view.scrollTop = (l.box(1).top + 600) * 0.5; fireEvent.scroll(view) })
    const before = { fit: engine().fit, bounds: engine().bounds }
    fireEvent.touchStart(view, fingers({ x: 150, y: 300 }, { x: 250, y: 300 }))
    act(() => engine().fitTo('width'))
    expect({ fit: engine().fit, bounds: engine().bounds }).toEqual(before)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    act(() => engine().fitTo('width'))
    expect(engine().fit).toBeCloseTo(400 / 2400)
  })

  it('lays the room out again when wider pages are learned, with the page where it was and no scroll over nothing', () => {
    reduce = true
    const tall = { w: 800, h: 2000 }
    const { engine, view, content, learn, across, down } = mountPages(pages([], tall))
    act(() => engine().fitTo('page'))
    for (const by of [{ x: 40, y: 0 }, { x: -60, y: 30 }, { x: 10, y: -50 }, { x: 0, y: 120 }]) {
      act(() => engine().fitTo('page'))
      learn(pages([], tall))
      pinch(view, { x: 212, y: 300 }, 90, 120, by)
      expect(engine().pads).not.toBeNull()
      const before = { across: across(0), down: down(0) }
      for (const [w, h] of [[2400, 1600], [900, 2600], [3200, 2000]]) {
        learn(pages([[1, { w, h }]], tall))
        expect(across(0).left).toBeCloseTo(before.across.left, 3)
        expect(down(0).top).toBeCloseTo(before.down.top, 3)
        // The room reaches as far as the view does, and no further.
        const n = (k: string) => Number(content.dataset[k])
        const r = boxOf(content)
        expect(n('l')).toBeCloseTo(Math.max(12, r.left), 3)
        expect(n('r')).toBeCloseTo(Math.max(12, 424 - r.left - n('w')), 3)
        expect(n('t')).toBeCloseTo(Math.max(12, r.top), 3)
        expect(n('b')).toBeCloseTo(Math.max(12, 624 - r.top - n('h')), 3)
      }
    }
  })

  it('keeps the page it shows when a taller and wider one above it is learned while there is room', () => {
    reduce = true
    const { engine, view, learn, across, down } = mountPages(pages())
    act(() => { view.scrollTop = 12 + 2 * 1010 * 0.5; fireEvent.scroll(view) })
    pinch(view, { x: 212, y: 300 }, 100, 105, { x: 30, y: 0 })
    expect(engine().pads).not.toBeNull()
    const before = { left: across(2).left, top: down(2).top }
    learn(pages([[1, { w: 1200, h: 1700 }]]))
    expect(across(2).left).toBeCloseTo(before.left, 3)
    expect(down(2).top).toBeCloseTo(before.top, 3)
  })

  it.each(['a wider page is learned', 'the view changes size'])('lays the room out again when fingers that moved nothing leave, if %s meanwhile', (what) => {
    reduce = true
    const tall = { w: 800, h: 2000 }
    const { engine, view, content, learn, across, down } = mountPages(pages([], tall))
    act(() => engine().fitTo('page'))
    pinch(view, { x: 212, y: 300 }, 90, 120, { x: 40, y: 0 })
    const room = engine().pads
    expect(room).not.toBeNull()
    const rest = { left: across(0).left, top: down(0).top }
    const touch = (moves: boolean) => {
      fireEvent.touchStart(view, fingers({ x: 150, y: 300 }, { x: 250, y: 300 }))
      if (moves) {
        if (what.startsWith('a wider')) learn(pages([[1, { w: 2400, h: 1600 }]], tall))
        else resize(view, { w: 300, h: 700 })
      }
      act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    }
    // Nothing changed: the room is the one it had.
    touch(false)
    expect(engine().pads).toBe(room)
    touch(true)
    const at = { left: across(0).left, top: down(0).top }
    if (what.startsWith('a wider')) expect(at).toEqual({ left: expect.closeTo(rest.left, 3), top: expect.closeTo(rest.top, 3) })
    const n = (k: string) => Number(content.dataset[k])
    const r = boxOf(content)
    expect(n('l')).toBeCloseTo(Math.max(12, r.left), 3)
    expect(n('r')).toBeCloseTo(Math.max(12, view.clientWidth - r.left - n('w')), 3)
    expect(n('t')).toBeCloseTo(Math.max(12, r.top), 3)
    expect(n('b')).toBeCloseTo(Math.max(12, view.clientHeight - r.top - n('h')), 3)
    // And once only.
    const laid = engine().pads
    touch(false)
    expect(engine().pads).toBe(laid)
  })

  it('leaves the room to a gesture and to a step when wider pages are learned under them', () => {
    vi.useFakeTimers()
    const tall = { w: 800, h: 2000 }
    const { engine, view, content, learn } = mountPages(pages([], tall))
    pinch(view, { x: 212, y: 300 }, 100, 110, { x: 60, y: 0 })
    const room = engine().pads
    expect(room).not.toBeNull()
    fireEvent.touchStart(view, fingers({ x: 150, y: 300 }, { x: 250, y: 300 }))
    fireEvent.touchMove(view, fingers({ x: 140, y: 300 }, { x: 260, y: 300 }))
    learn(pages([[1, WIDE]], tall))
    expect(engine().pads).toBe(room)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    const after = engine().pads
    expect(after).not.toBe(room)
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    const going = content.style.transform
    learn(pages([[1, { w: 3200, h: 1600 }]], tall))
    expect(engine().pads).toBe(after)
    expect(going).not.toBe('')
    expect(content.style.transform).not.toBe('')
  })

  it.each([['shown going there', false], ['at once', true]])('shows the whole page with a fit to the page, from any part of it: %s', (_n, still) => {
    reduce = still
    vi.useFakeTimers()
    const l = new PageLayout(4, A4, new Map([[1, WIDE]]))
    const { engine, view, content, down, across } = mountPages(l)
    for (const page of [0, 1, 2, 3]) {
      for (const part of [0.05, 0.5, 0.95]) {
        act(() => engine().fitTo('width'))
        act(() => { vi.advanceTimersByTime(200) })
        act(() => engine().zoomIn())
        act(() => { vi.advanceTimersByTime(200) })
        const z = engine().zoom
        act(() => { view.scrollTop = 12 + (l.box(page).top + l.box(page).h * part) * z - 312; fireEvent.scroll(view) })
        if (l.pageAt((312 - boxOf(content).top) / z) !== page) continue
        act(() => engine().fitTo('page'))
        const going = boxOf(content)
        act(() => { vi.advanceTimersByTime(200) })
        expect(engine().mode).toBe('page')
        expect(boxOf(content).top).toBeCloseTo(going.top, 3)
        const at = down(page)
        expect(at.top).toBeGreaterThanOrEqual(12 - 1e-6)
        expect(at.bottom).toBeLessThanOrEqual(624 - 12 + 1e-6)
        // At the view's top, but for the last page, under which there is nothing.
        if (page < 2) expect(at.top).toBeCloseTo(12)
        expect(across(page).middle).toBeCloseTo(212)
      }
    }
  })

  it('keeps the place down the page with a fit to the width', () => {
    reduce = true
    const l = new PageLayout(4, A4)
    const { engine, view, content } = mountPages(l)
    act(() => engine().zoomIn())
    act(() => { view.scrollTop = 12 + (l.box(1).top + 400) * engine().zoom; fireEvent.scroll(view) })
    const p = pointAt(content, engine().zoom, { x: 212, y: 12 })
    act(() => engine().fitTo('width'))
    expect(screenOf(content, engine().zoom, p).y).toBeCloseTo(12, 3)
  })

  it('zooms out to a quarter of the widest page\'s fit, and in as far as before it was known', () => {
    reduce = true
    vi.useFakeTimers()
    const first = new PageLayout(3, { w: 400, h: 500 })
    const { engine, view, learn, across } = mountPages(first)
    expect(engine().bounds.min).toBeCloseTo(0.25)
    const { max } = engine().bounds
    learn(new PageLayout(3, { w: 400, h: 500 }, new Map([[1, { w: 2000, h: 1400 }]])))
    expect(engine().zoom).toBeCloseTo(1)
    expect(engine().bounds.min).toBeCloseTo(0.2 / 4)
    expect(engine().bounds.max).toBeCloseTo(max)
    act(() => { view.scrollTop = 12 + 510 + 200; fireEvent.scroll(view) })
    const rest = () => act(() => { vi.advanceTimersByTime(200) })
    for (let i = 0; i < 8; i++) { wheel(view, { x: 212, y: 300 }, 120); rest() }
    expect(engine().zoom).toBeCloseTo(0.8 ** 8)
    expect(across(1).right - across(1).left).toBeLessThan(424)
    for (let i = 0; i < 12; i++) { wheel(view, { x: 212, y: 300 }, 120); rest() }
    expect(engine().zoom).toBeCloseTo(0.05)
    // And the same limit whichever page was fitted last.
    act(() => engine().fitTo('width'))
    expect(engine().bounds.min).toBeCloseTo(0.05)
    // A narrow page alone: a quarter of its own fit, as before. A tall picture too.
    learn(first)
    act(() => engine().fitTo('width'))
    expect(engine().bounds.min).toBeCloseTo(0.25)
    expect(mount({ kind: 'picture', size: { w: 800, h: 4000 } }).engine().bounds.min).toBeCloseTo(0.15 / 4)
  })

  it('brings a page it jumps to into view when it is out of it across, and stays where it is else', () => {
    reduce = true
    const l = pages([[1, WIDE], [2, WIDE]])
    const { engine, view, across } = mountPages(l)
    // On a wide page's left part: the next wide page starts there as well.
    act(() => { view.scrollTop = l.box(1).top * 0.5; view.scrollLeft = 30; fireEvent.scroll(view) })
    act(() => engine().scrollToPage(l.box(2)))
    expect(view.scrollLeft).toBe(30)
    expect(boxOf(screen.getByTestId('content')).top + l.box(2).top * 0.5).toBeCloseTo(12)
    // A strip of the first page alone would be in view.
    expect(across(0).left).toBeCloseTo(382)
    act(() => engine().scrollToPage(l.box(0)))
    expect(across(0).middle).toBeCloseTo(212)
    expect(view.scrollTop).toBe(0)
    // Half of it in view is enough, less is not, from either side.
    for (const [by, stays] of [[205, true], [220, false], [-205, true], [-220, false]] as const) {
      act(() => { view.scrollLeft = 400 + by; fireEvent.scroll(view) })
      act(() => engine().scrollToPage(l.box(0)))
      expect(view.scrollLeft).toBeCloseTo(stays ? 400 + by : 400)
    }
  })
})

describe('a gesture', () => {
  it('zooms with Ctrl and the wheel around the pointer, shown at once and committed at rest', () => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    const ev = wheel(view, { x: 212, y: 312 }, -100)
    expect(ev.defaultPrevented).toBe(true)
    expect(content.style.transform).toMatch(/scale\(1\.25/)
    wheel(view, { x: 212, y: 312 }, -100)
    expect(engine().zoom).toBeCloseTo(0.5)
    act(() => { vi.advanceTimersByTime(200) })
    // Two notches of a mouse wheel: two steps.
    expect(engine().zoom).toBeCloseTo(0.5 * 1.25 ** 2)
    expect(content.style.transform).toBe('')
    // The point under the pointer stayed: 200 px across and 300 px down the content.
    const held = onScreen(content, engine().zoom, { x: 200, y: 300 })
    expect(held.x).toBeCloseTo(212, 3)
    expect(held.y).toBeCloseTo(312, 3)
    expect(view.scrollLeft).toBeGreaterThan(0)
  })

  it('keeps its point at every rest from the page\'s fit up, under the width\'s fit and over it', () => {
    vi.useFakeTimers()
    // The width's fit is 0.5, the page's 0.3.
    const size = { w: 800, h: 2000 }
    const { engine, view, content } = mount({ size, pageAt: () => 0, pageSize: () => size })
    act(() => engine().fitTo('page'))
    act(() => { vi.advanceTimersByTime(200) })
    expect(engine().zoom).toBeCloseTo(0.3)
    const at = { x: boxOf(content).left + 28, y: 212 }
    const p = pointAt(content, 0.3, at)
    const passed: number[] = []
    // In to over the width's fit, and out again to just over the page's.
    for (const dir of [-1, -1, -1, -1, 1, 1, 1]) {
      wheel(view, at, dir * 20)
      act(() => { vi.advanceTimersByTime(200) })
      passed.push(engine().zoom)
      const held = screenOf(content, engine().zoom, p)
      expect(Math.abs(held.x - at.x)).toBeLessThan(0.01)
      expect(Math.abs(held.y - at.y)).toBeLessThan(0.01)
    }
    expect(passed.some((z) => z < 0.5) && passed.some((z) => z > 0.5)).toBe(true)
    // Two fingers as well, moved on their way.
    const q = pointAt(content, engine().zoom, { x: 150, y: 260 })
    pinch(view, { x: 150, y: 260 }, 100, 115, { x: 20, y: -10 })
    expect(engine().zoom).toBeLessThan(0.5)
    const held = screenOf(content, engine().zoom, q)
    expect(held.x).toBeCloseTo(170, 2)
    expect(held.y).toBeCloseTo(250, 2)
    // At the page's fit and under it the page is in the middle again.
    for (let i = 0; i < 3; i++) wheel(view, at, 100)
    act(() => { vi.advanceTimersByTime(200) })
    expect(engine().zoom).toBeLessThan(0.3)
    expect(engine().pads).toBeNull()
    expect(boxOf(content).left + (800 * engine().zoom) / 2).toBeCloseTo(212, 2)
  })

  it('keeps its point on a tall picture from the page\'s fit up', () => {
    vi.useFakeTimers()
    // The page's fit is 0.15, the width's 0.5.
    const { engine, view, content } = mount({ kind: 'picture', size: { w: 800, h: 4000 } })
    expect(engine().zoom).toBeCloseTo(0.15)
    const at = { x: boxOf(content).left + 10, y: 200 }
    const p = pointAt(content, 0.15, at)
    for (let i = 0; i < 3; i++) {
      wheel(view, at, -100)
      act(() => { vi.advanceTimersByTime(200) })
      const held = screenOf(content, engine().zoom, p)
      expect(held.x).toBeCloseTo(at.x, 2)
      expect(held.y).toBeCloseTo(at.y, 2)
    }
    expect(engine().zoom).toBeLessThan(0.5)
  })

  it.each(['width', 'page', 'free'] as const)('keeps the %s zoom and its room when two fingers touch and leave, or the wheel comes back', (mode) => {
    reduce = true
    vi.useFakeTimers()
    const size = { w: 800, h: 2000 }
    const { engine, view, content } = mount({ size, pageAt: () => 0, pageSize: () => size })
    if (mode !== 'width') act(() => (mode === 'page' ? engine().fitTo('page') : engine().zoomIn()))
    if (mode === 'free') pinch(view, { x: 212, y: 300 }, 100, 110, { x: 30, y: 0 })
    const before = { mode: engine().mode, zoom: engine().zoom, pads: engine().pads, box: boxOf(content) }
    expect(before.mode).toBe(mode)
    const same = () => {
      expect(engine().gesturing).toBe(false)
      expect(content.style.transform).toBe('')
      expect({ mode: engine().mode, zoom: engine().zoom, pads: engine().pads, box: boxOf(content) }).toMatchObject({ ...before, box: { left: before.box.left, top: before.box.top } })
      expect(engine().pads).toBe(before.pads)
    }
    // What resting fingers tell on a real screen: their distance and their middle, a little.
    for (const [to, by] of [
      [100, { x: 0, y: 0 }], [100.3, { x: 0, y: 0 }], [100.9, { x: 0, y: 0 }], [99.1, { x: 0, y: 0 }],
      [100, { x: 0.3, y: 0.2 }], [100, { x: 3.9, y: 0 }], [100, { x: 0, y: -3.9 }], [100.9, { x: 2, y: 3 }],
    ] as const) {
      pinch(view, { x: 200, y: 300 }, 100, to, by)
      same()
    }
    for (const d of [-100, 100]) wheel(view, { x: 200, y: 300 }, d)
    act(() => { vi.advanceTimersByTime(200) })
    same()
    if (mode === 'free') return
    // The fit still follows the view.
    resize(view, { w: 824, h: 1224 })
    expect(engine().zoom).toBeCloseTo(mode === 'width' ? 1 : 0.6)
    // A move, or a zoom, is the person's own.
    const fit = engine().zoom
    for (const [to, by] of [
      [100, { x: 4.1, y: 0 }], [100, { x: -3, y: 3 }], [101.1, { x: 0, y: 0 }], [98.9, { x: 0, y: 0 }], [104, { x: 1, y: 1 }],
    ] as const) {
      act(() => engine().fitTo(mode))
      expect(engine().mode).toBe(mode)
      pinch(view, { x: 200, y: 300 }, 100, to, by)
      expect(engine().mode).toBe('free')
      expect(engine().zoom).toBeCloseTo((fit * to) / 100)
    }
  })

  it('takes every small step of a wheel and a trackpad as its own', () => {
    vi.useFakeTimers()
    const { engine, view } = mount({ size: { w: 800, h: 2000 } })
    // A trackpad's slow pinch: a fifth of a hundredth at a time, each at rest.
    for (let i = 0; i < 5; i++) { wheel(view, { x: 200, y: 300 }, -0.2); act(() => { vi.advanceTimersByTime(200) }) }
    expect(engine().mode).toBe('free')
    expect(engine().zoom).toBeCloseTo(0.5 * Math.exp(0.01), 6)
  })

  it.each([
    ['a ten-thousandth of zoom', -0.01, 'free'], ['two millionths', -0.0002, 'free'], ['two millionths out', 0.0002, 'free'],
    ['half a millionth, which is none', -0.00005, 'width'], ['half a millionth out', 0.00005, 'width'],
  ] as const)('takes a wheel by its own limit, from both sides: %s', (_n, delta, mode) => {
    vi.useFakeTimers()
    const { engine, view } = mount({ size: { w: 800, h: 2000 } })
    wheel(view, { x: 200, y: 300 }, delta)
    act(() => { vi.advanceTimersByTime(200) })
    expect(engine().mode).toBe(mode)
    expect(engine().gesturing).toBe(false)
    resize(view, { w: 824 })
    expect(engine().zoom).toBeCloseTo(mode === 'free' ? 0.5 : 1)
  })

  it('keeps the fit a resize asked for while two fingers touched the view', () => {
    const { engine, view } = mount({ size: { w: 800, h: 2000 } })
    fireEvent.touchStart(view, fingers({ x: 150, y: 300 }, { x: 250, y: 300 }))
    resize(view, { w: 824 })
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().mode).toBe('width')
    expect(engine().zoom).toBeCloseTo(1)
  })

  it('keeps a two finger move at the width\'s fit where the fingers left it', () => {
    const size = { w: 800, h: 2000 }
    const { engine, view, content } = mount({ size, pageAt: () => 0, pageSize: () => size })
    const before = boxOf(content).left
    pinch(view, { x: 200, y: 300 }, 100, 100, { x: 70, y: 0 })
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(boxOf(content).left).toBeCloseTo(before + 70, 3)
  })

  it('keeps its point over the fit of the page under it, of the page in view and of the page last fitted', () => {
    vi.useFakeTimers()
    // A tall page (its fit 0.06), then forty short ones (theirs 0.5).
    const size = { w: 800, h: 10000 + 40 * 1010 }
    const pages = {
      pageAt: (y: number) => (y < 10010 ? 0 : 1 + Math.floor((y - 10010) / 1010)),
      pageSize: (i: number) => (i === 0 ? { w: 800, h: 10000 } : { w: 800, h: 1000 }),
    }
    const rest = (v: HTMLElement, at: { x: number; y: number }) => { wheel(v, at, -10); act(() => { vi.advanceTimersByTime(200) }) }
    const holds = (m: ReturnType<typeof mount>, at: { x: number; y: number }) => {
      const p = pointAt(m.content, m.engine().zoom, at)
      rest(m.view, at)
      expect(m.engine().zoom).toBeLessThan(0.5)
      const held = screenOf(m.content, m.engine().zoom, p)
      expect(Math.abs(held.x - at.x)).toBeLessThan(0.01)
      expect(pages.pageAt(p.y)).toBeGreaterThan(0)
    }
    // Fitted to the tall page, then scrolled to the short ones.
    const last = mount({ size, ...pages })
    act(() => last.engine().fitTo('page'))
    act(() => { vi.advanceTimersByTime(200) })
    expect(last.engine().zoom).toBeCloseTo(0.06)
    act(() => { last.view.scrollTop = 1500; fireEvent.scroll(last.view) })
    holds(last, { x: 190, y: 610 })
    last.unmount()
    // Zoomed out on the short pages, the pointer on the tall one's end.
    const under = mount({ size, ...pages })
    act(() => { under.view.scrollTop = 5300; fireEvent.scroll(under.view) })
    act(() => under.engine().fitTo('page'))
    act(() => { vi.advanceTimersByTime(200) })
    expect(under.engine().zoom).toBeCloseTo(0.5)
    act(() => { under.view.scrollTop = 10010 * 0.5 + 12 - 100; fireEvent.scroll(under.view) })
    // Out by a little, at a point near the page's edge: the tall page's fit is far under it.
    const p = pointAt(under.content, 0.5, { x: 60, y: 60 })
    wheel(under.view, { x: 60, y: 60 }, 10)
    act(() => { vi.advanceTimersByTime(200) })
    expect(under.engine().zoom).toBeLessThan(0.5)
    expect(screenOf(under.content, under.engine().zoom, p).x).toBeCloseTo(60, 2)
    under.unmount()
    // The pointer on a short page, the tall one in the middle of the view.
    const middle = mount({ size, ...pages })
    act(() => { middle.view.scrollTop = 5300; fireEvent.scroll(middle.view) })
    act(() => middle.engine().fitTo('width'))
    act(() => { vi.advanceTimersByTime(200) })
    act(() => { middle.view.scrollTop = 10010 * 0.5 + 12 - 500; fireEvent.scroll(middle.view) })
    const q = pointAt(middle.content, 0.5, { x: 60, y: 560 })
    expect(pages.pageAt(q.y)).toBe(1)
    wheel(middle.view, { x: 60, y: 560 }, 10)
    act(() => { vi.advanceTimersByTime(200) })
    expect(screenOf(middle.content, middle.engine().zoom, q).x).toBeCloseTo(60, 2)
  })

  it('keeps the point between two fingers under them when they let go, moved or not', () => {
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    view.scrollTop = 200
    fireEvent.touchStart(view, { touches: [{ clientX: 150, clientY: 300 }, { clientX: 250, clientY: 300 }] })
    fireEvent.touchMove(view, { touches: [{ clientX: 130, clientY: 280 }, { clientX: 330, clientY: 280 }] })
    // Between the fingers: 200 - 12 across and 300 - 12 + 200 down.
    const shown = boxOf(content)
    expect(shown.left + 188 * 2).toBeCloseTo(230, 3)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().zoom).toBeCloseTo(1)
    const held = onScreen(content, 1, { x: 188, y: 488 })
    expect(held.x).toBeCloseTo(230, 3)
    expect(held.y).toBeCloseTo(280, 3)
  })

  it.each([
    ['a page shorter than the view, as a wide drawing at its fit', { w: 800, h: 200 }, { x: 150, y: 90 }],
    ['a page far from where it grows to', { w: 800, h: 200 }, { x: 380, y: 100 }],
    ['the last page\'s end', { w: 800, h: 900 }, { x: 200, y: 440 }],
  ])('keeps the point of %s, and the fit takes the room away again', (_name, size, at) => {
    reduce = true
    const { engine, view, content } = mount({ size })
    const local = { x: at.x - boxOf(content).left, y: at.y - boxOf(content).top }
    fireEvent.touchStart(view, { touches: [{ clientX: at.x - 20, clientY: at.y }, { clientX: at.x + 20, clientY: at.y }] })
    fireEvent.touchMove(view, { touches: [{ clientX: at.x - 50, clientY: at.y }, { clientX: at.x + 50, clientY: at.y }] })
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().zoom).toBeCloseTo(1.25)
    const held = onScreen(content, 1.25, local)
    expect(held.x).toBeCloseTo(at.x, 3)
    expect(held.y).toBeCloseTo(at.y, 3)
    expect(engine().pads).not.toBeNull()
    act(() => engine().fitTo('width'))
    expect(engine().pads).toBeNull()
    expect(engine().zoom).toBeCloseTo(0.5)
  })

  it('keeps a two finger move at the same zoom where the fingers left it, some of the page in view', () => {
    reduce = true
    const { engine, view, content } = mount({ size: { w: 800, h: 200 } })
    act(() => engine().zoomIn())
    const top = boxOf(content).top
    fireEvent.touchStart(view, { touches: [{ clientX: 100, clientY: 60 }, { clientX: 200, clientY: 60 }] })
    fireEvent.touchMove(view, { touches: [{ clientX: 130, clientY: 260 }, { clientX: 230, clientY: 260 }] })
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().zoom).toBeCloseTo(0.625)
    expect(boxOf(content).top).toBeCloseTo(top + 200, 3)
    // Far past the view: a part of the page stays in it.
    fireEvent.touchStart(view, { touches: [{ clientX: 100, clientY: 60 }, { clientX: 200, clientY: 60 }] })
    fireEvent.touchMove(view, { touches: [{ clientX: 2100, clientY: 3060 }, { clientX: 2200, clientY: 3060 }] })
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(boxOf(content).left).toBeLessThanOrEqual(424 - 40)
    expect(boxOf(content).top).toBeLessThanOrEqual(624 - 40)
  })

  it('takes the room away for a fit above the one it opened with', () => {
    reduce = true
    const { engine } = mount({ kind: 'picture', size: { w: 800, h: 4000 } })
    expect(engine().mode).toBe('page')
    act(() => engine().zoomIn())
    act(() => engine().fitTo('width'))
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(engine().zoom).toBeGreaterThan(engine().fit * 1.01)
    expect(engine().pads).toBeNull()
  })

  it('keeps the point of a step on a page shorter than the view', () => {
    reduce = true
    const { engine, content } = mount({ size: { w: 800, h: 200 } })
    const at = { x: 150, y: 90 }
    const local = { x: at.x - boxOf(content).left, y: at.y - boxOf(content).top }
    act(() => { fireEvent.doubleClick(content, { clientX: at.x, clientY: at.y }) })
    expect(engine().zoom).toBeCloseTo(1)
    const held = onScreen(content, 1, local)
    expect(held.x).toBeCloseTo(at.x, 3)
    expect(held.y).toBeCloseTo(at.y, 3)
  })

  it('puts the page back after a two finger move at the fit, with nothing of the move left', () => {
    const { engine, view, content } = mount({ size: { w: 800, h: 200 } })
    const before = boxOf(content)
    fireEvent.touchStart(view, { touches: [{ clientX: 100, clientY: 60 }, { clientX: 200, clientY: 60 }] })
    fireEvent.touchMove(view, { touches: [{ clientX: 130, clientY: 260 }, { clientX: 230, clientY: 260 }] })
    expect(content.style.transform).toMatch(/translate\(30px, 200px\)/)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(content.style.transform).toBe('')
    expect(engine().pads).toBeNull()
    expect(boxOf(content).top).toBeCloseTo(before.top)
  })

  it('leaves no room behind when a zoom goes back to the fit or under it', () => {
    reduce = true
    const { engine, view } = mount({ size: { w: 800, h: 200 } })
    const pinchTo = (from: number, to: number) => {
      fireEvent.touchStart(view, { touches: [{ clientX: 200 - from, clientY: 60 }, { clientX: 200 + from, clientY: 60 }] })
      fireEvent.touchMove(view, { touches: [{ clientX: 200 - to, clientY: 60 }, { clientX: 200 + to, clientY: 60 }] })
      act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    }
    pinchTo(20, 60)
    expect(engine().pads).not.toBeNull()
    pinchTo(90, 20)
    expect(engine().zoom).toBeLessThan(0.5)
    expect(engine().pads).toBeNull()
  })

  it('keeps the point of an animated double click and of a button\'s step', () => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    act(() => { fireEvent.doubleClick(content, { clientX: 112, clientY: 212 }) })
    expect(content.style.transform).toMatch(/scale\(2\)/)
    act(() => { vi.advanceTimersByTime(200) })
    expect(engine().zoom).toBeCloseTo(1)
    const held = onScreen(content, 1, { x: 100, y: 200 })
    expect(held.x).toBeCloseTo(112, 3)
    expect(held.y).toBeCloseTo(212, 3)
    const before = { x: (212 - boxOf(content).left) * 0.5, y: (312 - boxOf(content).top) * 0.5 }
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    act(() => { vi.advanceTimersByTime(200) })
    const after = onScreen(content, engine().zoom, before)
    expect(after.x).toBeCloseTo(212, 3)
    expect(after.y).toBeCloseTo(312, 3)
  })

  it('never zooms past its limits, shown or laid out, by a gesture or a step', () => {
    reduce = true
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    const { min, max } = engine().bounds
    fireEvent.touchStart(view, fingers({ x: 150, y: 300 }, { x: 152, y: 300 }))
    fireEvent.touchMove(view, fingers({ x: 0, y: 300 }, { x: 400, y: 300 }))
    const shown = Number(/scale\(([\d.]+)\)/.exec(content.style.transform)![1])
    expect(shown * 0.5).toBeCloseTo(max)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().zoom).toBeCloseTo(max)
    act(() => engine().zoomIn())
    expect(engine().zoom).toBeCloseTo(max)
    for (let i = 0; i < 40; i++) act(() => engine().zoomOut())
    expect(engine().zoom).toBeCloseTo(min)
    pinch(view, { x: 150, y: 300 }, 200, 2)
    expect(engine().zoom).toBeCloseTo(min)
    for (let i = 0; i < 40; i++) act(() => engine().zoomIn())
    expect(engine().zoom).toBeCloseTo(max)
  })

  it('zooms by one step a notch of a mouse wheel at most, and smoothly with a trackpad', () => {
    vi.useFakeTimers()
    const zoomOf = (deltaY: number, deltaMode: number) => {
      const m = mount({ size: { w: 800, h: 2000 } })
      wheel(m.view, { x: 212, y: 312 }, deltaY, { deltaMode })
      act(() => { vi.advanceTimersByTime(200) })
      const z = m.engine().zoom / 0.5
      m.unmount()
      return z
    }
    for (const [delta, mode] of [[-100, 0], [-120, 0], [-1000, 0], [-3, 1], [-1, 2]]) expect(zoomOf(delta, mode)).toBeCloseTo(1.25)
    for (const [delta, mode] of [[100, 0], [1000, 0], [3, 1]]) expect(zoomOf(delta, mode)).toBeCloseTo(0.8)
    expect(zoomOf(-2, 0)).toBeCloseTo(Math.exp(0.02), 6)
    expect(zoomOf(5, 0)).toBeCloseTo(Math.exp(-0.05), 6)
  })

  it('leaves a plain wheel to scroll a PDF, and zooms a picture with it', () => {
    vi.useFakeTimers()
    const pdf = mount({ size: { w: 800, h: 2000 } })
    const scroll = new WheelEvent('wheel', { deltaY: 100, bubbles: true, cancelable: true })
    act(() => { pdf.view.dispatchEvent(scroll) })
    expect(scroll.defaultPrevented).toBe(false)
    pdf.unmount()
    const pic = mount({ kind: 'picture', size: { w: 1600, h: 1200 } })
    const zoom = new WheelEvent('wheel', { deltaY: -3, deltaMode: 1, bubbles: true, cancelable: true })
    act(() => { pic.view.dispatchEvent(zoom) })
    expect(zoom.defaultPrevented).toBe(true)
    act(() => { vi.advanceTimersByTime(200) })
    expect(pic.engine().zoom).toBeCloseTo(0.25 * 1.25)
  })

  it('zooms with two fingers and leaves one finger to the browser', () => {
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    const one = fireEvent.touchStart(view, { touches: [{ clientX: 100, clientY: 100 }] })
    expect(one).toBe(true)
    const two = fireEvent.touchStart(view, { touches: [{ clientX: 100, clientY: 100 }, { clientX: 200, clientY: 100 }] })
    expect(two).toBe(false)
    fireEvent.touchMove(view, { touches: [{ clientX: 50, clientY: 100 }, { clientX: 250, clientY: 100 }] })
    expect(content.style.transform).toMatch(/scale\(2\)/)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().zoom).toBeCloseTo(1)
    expect(content.style.transform).toBe('')
  })

  it('holds the point of a pinch that starts inside a step\'s animation', () => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    expect(content.style.transform).toMatch(/scale\(1\.25\)/)
    act(() => { fireEvent.touchStart(view, { touches: [{ clientX: 150, clientY: 300 }, { clientX: 250, clientY: 300 }] }) })
    // The step is laid out first, then the pinch holds a point of that layout.
    expect(engine().zoom).toBeCloseTo(0.625)
    const at = { x: ((200 - boxOf(content).left) * 0.5) / 0.625, y: ((300 - boxOf(content).top) * 0.5) / 0.625 }
    act(() => { fireEvent.touchMove(view, { touches: [{ clientX: 100, clientY: 300 }, { clientX: 300, clientY: 300 }] }) })
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    act(() => { vi.advanceTimersByTime(400) })
    expect(engine().zoom).toBeCloseTo(1.25)
    const held = onScreen(content, 1.25, at)
    expect(held.x).toBeCloseTo(200, 3)
    expect(held.y).toBeCloseTo(300, 3)
  })

  it.each(['the finger first', 'the mouse first'])('never pinches with a mouse and a finger (%s)', (order) => {
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    const mouse = () => fireEvent.pointerDown(content, { pointerType: 'mouse', button: 0, pointerId: 2, clientX: 200, clientY: 100 })
    const finger = () => {
      fireEvent.pointerDown(content, { pointerType: 'touch', isPrimary: true, pointerId: 1, clientX: 100, clientY: 100 })
      fireEvent.touchStart(view, { touches: [{ clientX: 100, clientY: 100 }] })
    }
    if (order === 'the mouse first') { mouse(); finger() } else { finger(); mouse() }
    fireEvent.pointerMove(content, { pointerType: 'mouse', pointerId: 2, clientX: 320, clientY: 100 })
    fireEvent.touchMove(view, { touches: [{ clientX: 20, clientY: 100 }] })
    expect(content.style.transform).toBe('')
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().zoom).toBeCloseTo(0.5)
  })

  it('holds the point of a wheel that starts inside a step\'s animation', () => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    act(() => { vi.advanceTimersByTime(60) })
    const at = { x: 100, y: 200 }
    wheel(view, at, -100)
    // The step is laid out first: the wheel holds a point of the real layout.
    expect(engine().zoom).toBeCloseTo(0.625)
    const p = pointAt(content, 0.625 * 1.25, at)
    act(() => { vi.advanceTimersByTime(300) })
    expect(engine().zoom).toBeCloseTo(0.625 * 1.25)
    const held = screenOf(content, engine().zoom, p)
    expect(held.x).toBeCloseTo(at.x, 3)
    expect(held.y).toBeCloseTo(at.y, 3)
  })

  it('is not disturbed by a wheel, a step, a fit or a double click while two fingers are on it', () => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 }, pageAt: () => 0, pageSize: () => ({ w: 800, h: 2000 }) })
    const p = pointAt(content, 0.5, { x: 200, y: 300 })
    fireEvent.touchStart(view, fingers({ x: 150, y: 300 }, { x: 250, y: 300 }))
    fireEvent.touchMove(view, fingers({ x: 140, y: 300 }, { x: 260, y: 300 }))
    const shown = content.style.transform
    expect(shown).toMatch(/scale\(1\.2\)/)
    expect(wheel(view, { x: 30, y: 30 }, -100).defaultPrevented).toBe(true)
    expect(wheel(view, { x: 30, y: 30 }, 40, { ctrlKey: false }).defaultPrevented).toBe(true)
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    act(() => engine().zoomOut())
    act(() => engine().fitTo('page'))
    act(() => { fireEvent.doubleClick(content, { clientX: 30, clientY: 30 }) })
    act(() => { vi.advanceTimersByTime(400) })
    expect(content.style.transform).toBe(shown)
    expect(engine().zoom).toBeCloseTo(0.5)
    act(() => { fireEvent.touchEnd(view, { touches: [] }) })
    expect(engine().zoom).toBeCloseTo(0.6)
    const held = screenOf(content, 0.6, p)
    expect(held.x).toBeCloseTo(200, 3)
    expect(held.y).toBeCloseTo(300, 3)
    // The fingers are up: a step is one again.
    act(() => { fireEvent.keyDown(view, { key: '+' }); vi.advanceTimersByTime(200) })
    expect(engine().zoom).toBeCloseTo(0.75)
  })

  it('ends with its fingers when what they landed on has left the view', () => {
    reduce = true
    const { engine, view, content } = mount({ size: { w: 800, h: 2000 } })
    const word = document.createElement('i')
    content.append(word)
    const start = new Event('touchstart', { bubbles: true, cancelable: true })
    Object.assign(start, { touches: [{ clientX: 150, clientY: 300, target: word }, { clientX: 250, clientY: 300, target: word }] })
    act(() => { word.dispatchEvent(start) })
    const move = new Event('touchmove', { bubbles: true, cancelable: true })
    Object.assign(move, { touches: [{ clientX: 140, clientY: 300 }, { clientX: 260, clientY: 300 }] })
    act(() => { word.dispatchEvent(move) })
    word.remove()
    const end = new Event('touchend', { bubbles: true })
    Object.assign(end, { touches: [] })
    act(() => { word.dispatchEvent(end) })
    expect(engine().zoom).toBeCloseTo(0.6)
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    expect(engine().zoom).toBeCloseTo(0.75)
    // A later touch of that element alone ends nothing.
    act(() => { word.dispatchEvent(end) })
    expect(engine().zoom).toBeCloseTo(0.75)
  })

  it('leaves nothing on what its fingers landed on, and no pinch, when the view goes', () => {
    const size = { w: 800, h: 2000 }
    const { view, content, engine, again, unmount } = mount({ size })
    const left = { touchend: 0, touchcancel: 0 } as Record<string, number>
    const heard = (by: number) => (real: typeof content.addEventListener) => function (this: EventTarget, k: string, ...rest: unknown[]) {
      if (k in left) left[k] += by
      return (real as (...a: unknown[]) => void).call(this, k, ...rest)
    }
    const word = document.createElement('i')
    content.append(word)
    word.addEventListener = heard(1)(word.addEventListener) as never
    word.removeEventListener = heard(-1)(word.removeEventListener) as never
    const land = () => {
      const start = new Event('touchstart', { bubbles: true, cancelable: true })
      Object.assign(start, { touches: [{ clientX: 150, clientY: 300, target: word }, { clientX: 250, clientY: 300, target: word }] })
      act(() => { word.dispatchEvent(start) })
      expect(left).toEqual({ touchend: 2, touchcancel: 2 })
    }
    reduce = true
    land()
    // The view is set up again (another file): its pinch is not counted on.
    again({ kind: 'picture', size })
    expect(left).toEqual({ touchend: 0, touchcancel: 0 })
    const z = engine().zoom
    act(() => engine().zoomIn())
    expect(engine().zoom).toBeGreaterThan(z)
    land()
    unmount()
    expect(left).toEqual({ touchend: 0, touchcancel: 0 })
    expect(view.isConnected).toBe(false)
  })

  it('shows a small picture going to the middle, where it rests', () => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ kind: 'picture', size: { w: 100, h: 60 } })
    for (const key of ['+', '+', '-', '+']) {
      act(() => { fireEvent.keyDown(view, { key }) })
      const shown = boxOf(content)
      act(() => { vi.advanceTimersByTime(200) })
      expect(boxOf(content).left).toBeCloseTo(shown.left, 3)
      expect(boxOf(content).top).toBeCloseTo(shown.top, 3)
      expect(boxOf(content).left + 50 * engine().zoom).toBeCloseTo(212, 3)
      expect(boxOf(content).top + 30 * engine().zoom).toBeCloseTo(312, 3)
    }
  })

  it('steps a short page where it lies, and shows a step and a fit going where they rest', () => {
    vi.useFakeTimers()
    const { engine, view, content } = mount({ size: { w: 800, h: 560 }, pageAt: () => 0, pageSize: () => ({ w: 800, h: 560 }) })
    expect(boxOf(content).top).toBe(12)
    const rest = () => {
      const shown = boxOf(content)
      const k = Number(/scale\(([\d.]+)\)/.exec(content.style.transform)?.[1] ?? 1)
      const right = shown.left + 800 * engine().zoom * k
      act(() => { vi.advanceTimersByTime(200) })
      expect(boxOf(content).left).toBeCloseTo(shown.left, 3)
      expect(boxOf(content).top).toBeCloseTo(shown.top, 3)
      expect(boxOf(content).left + 800 * engine().zoom).toBeCloseTo(right, 3)
    }
    // As long as it fits down the view its top stays at its place.
    for (let i = 0; i < 3; i++) {
      act(() => { fireEvent.keyDown(view, { key: '+' }) })
      rest()
      expect(engine().pads).toBeNull()
      expect(boxOf(content).top).toBe(12)
    }
    // Then no edge of it is inside the view.
    for (let i = 0; i < 3; i++) {
      act(() => { fireEvent.keyDown(view, { key: '+' }) })
      rest()
      expect(boxOf(content).top).toBeLessThanOrEqual(12)
      expect(boxOf(content).top + 560 * engine().zoom).toBeGreaterThanOrEqual(612 - 1e-6)
    }
    // Out again from its top: shown at the top, where it rests.
    act(() => { view.scrollTop = 0; fireEvent.scroll(view) })
    act(() => { fireEvent.keyDown(view, { key: '-' }) })
    rest()
    expect(boxOf(content).top).toBe(12)
    // A room two fingers made: a step and the fit leave it, and go there.
    pinch(view, { x: 200, y: 300 }, 100, 110, { x: 90, y: 260 })
    act(() => { fireEvent.keyDown(view, { key: '-' }) })
    rest()
    pinch(view, { x: 200, y: 300 }, 100, 60, { x: 20, y: 160 })
    act(() => engine().fitTo('width'))
    rest()
    expect(boxOf(content).top).toBe(12)
    // At the largest zoom a step zooms nothing, and still glides.
    pinch(view, { x: 200, y: 200 }, 2, 400)
    expect(engine().zoom).toBeCloseTo(engine().bounds.max)
    pinch(view, { x: 200, y: 200 }, 100, 100, { x: 9000, y: 9000 })
    expect(boxOf(content).top).toBeGreaterThan(500)
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    expect(content.style.transform).toMatch(/scale\(1\)/)
    rest()
    expect(boxOf(content).top).toBe(12)
    expect(engine().pads).toBeNull()
  })

  it('keeps the content\'s top in view for a fit', () => {
    reduce = true
    const size = { w: 800, h: 20000 }
    const { engine, view, content } = mount({ size, pageAt: () => 0, pageSize: () => ({ w: 800, h: 1000 }) })
    for (let i = 0; i < 4; i++) act(() => engine().zoomIn())
    act(() => { view.scrollTop = 4000; fireEvent.scroll(view) })
    const p = pointAt(content, engine().zoom, { x: 212, y: 12 })
    act(() => engine().fitTo('width'))
    expect(engine().zoom).toBeCloseTo(0.5)
    expect(screenOf(content, 0.5, p).y).toBeCloseTo(12, 3)
  })

  it('moves the view by what a bar over the top really takes, never by room that was there', () => {
    const size = { w: 800, h: 2000 }
    const { engine, view, content, again } = mount({ size })
    reduce = true
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    const settled = (topSpace: number) => {
      const before = boxOf(content).top
      again({ size, topSpace })
      expect(boxOf(content).top).toBeCloseTo(before, 3)
    }
    // With no room the padding grows by the bar.
    act(() => { view.scrollTop = 300; fireEvent.scroll(view) })
    settled(64)
    settled(12)
    // Room above the page that holds the bar already: nothing moves.
    pinch(view, { x: 150, y: 60 }, 100, 101, { x: 0, y: 500 })
    expect(engine().pads!.t).toBeGreaterThan(64)
    act(() => { view.scrollTop = 100; fireEvent.scroll(view) })
    settled(64)
    expect(view.scrollTop).toBe(100)
    settled(12)
    // Room that holds a part of it: the view moves by the rest.
    pinch(view, { x: 150, y: 300 }, 100, 101, { x: 0, y: -400 })
    pinch(view, { x: 150, y: 300 }, 100, 100.5, { x: 0, y: 40 - boxOf(content).top })
    expect(engine().pads!.t).toBeGreaterThan(12)
    expect(engine().pads!.t).toBeLessThan(64)
    act(() => { view.scrollTop = 20; fireEvent.scroll(view) })
    settled(64)
    settled(12)
  })

  it('steps with a double click away from text, never on a word', () => {
    reduce = true
    const { engine, content, getByTestId } = mount({ size: { w: 800, h: 2000 } })
    fireEvent.doubleClick(getByTestId('word'), { clientX: 50, clientY: 50 })
    expect(engine().zoom).toBeCloseTo(0.5)
    act(() => { fireEvent.doubleClick(content, { clientX: 50, clientY: 50 }) })
    expect(engine().zoom).toBeCloseTo(1)
  })

  it('steps with a double tap, and ignores the browser\'s own double click after it', () => {
    reduce = true
    const { engine, content } = mount({ size: { w: 800, h: 2000 } })
    const tap = () => fireEvent.pointerDown(content, { pointerType: 'touch', isPrimary: true, clientX: 60, clientY: 60 })
    tap()
    act(() => { tap() })
    expect(engine().zoom).toBeCloseTo(1)
    act(() => { fireEvent.doubleClick(content, { clientX: 60, clientY: 60 }) })
    expect(engine().zoom).toBeCloseTo(1)
  })

  it('is no double tap when a second finger lands beside the first', () => {
    reduce = true
    const { engine, content } = mount({ size: { w: 800, h: 2000 } })
    const tap = (isPrimary: boolean, x: number) => act(() => {
      fireEvent.pointerDown(content, { pointerType: 'touch', isPrimary, clientX: x, clientY: 300 })
    })
    tap(true, 200)
    tap(false, 220)
    expect(engine().zoom).toBeCloseTo(0.5)
  })

  it('pans with a mouse drag only once it moved 6 px, and never from a word', () => {
    const { view, content, getByTestId } = mount({ size: { w: 800, h: 2000 } })
    view.scrollTop = 100
    fireEvent.pointerDown(content, { pointerType: 'mouse', button: 0, pointerId: 1, clientX: 100, clientY: 100 })
    fireEvent.pointerMove(content, { pointerType: 'mouse', pointerId: 1, clientX: 100, clientY: 103 })
    expect(view.scrollTop).toBe(100)
    fireEvent.pointerMove(content, { pointerType: 'mouse', pointerId: 1, clientX: 100, clientY: 60 })
    expect(view.scrollTop).toBe(140)
    fireEvent.pointerUp(content, { pointerType: 'mouse', pointerId: 1 })
    fireEvent.pointerDown(getByTestId('word'), { pointerType: 'mouse', button: 0, pointerId: 2, clientX: 100, clientY: 100 })
    fireEvent.pointerMove(getByTestId('word'), { pointerType: 'mouse', pointerId: 2, clientX: 100, clientY: 40 })
    expect(view.scrollTop).toBe(140)
  })
})

describe('a press that pans', () => {
  it('selects nothing, clears an earlier selection and takes the keys without a ring', () => {
    const { view, content, getByTestId } = mount({ size: { w: 800, h: 2000 } })
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    // jsdom's focus clears a selection by itself, a browser's does not.
    const clear = vi.spyOn(Selection.prototype, 'removeAllRanges')
    window.getSelection()!.selectAllChildren(getByTestId('word'))
    clear.mockClear()
    expect(fireEvent.mouseDown(content, { button: 0, clientX: 100, clientY: 100 })).toBe(false)
    expect(clear).toHaveBeenCalledTimes(1)
    clear.mockRestore()
    expect(document.activeElement).toBe(view)
    expect(focus.mock.calls[focus.mock.calls.length - 1]?.[0]).toMatchObject({ focusVisible: false, preventScroll: true })
    focus.mockRestore()
  })

  it('is not one on a word, a field, another button or the view\'s own scrollbars', () => {
    const { view, content, getByTestId } = mount({ size: { w: 800, h: 2000 } })
    window.getSelection()!.selectAllChildren(getByTestId('word'))
    expect(fireEvent.mouseDown(getByTestId('word'), { button: 0, clientX: 100, clientY: 100 })).toBe(true)
    expect(fireEvent.mouseDown(getByTestId('field'), { button: 0, clientX: 100, clientY: 100 })).toBe(true)
    expect(fireEvent.mouseDown(content, { button: 2, clientX: 100, clientY: 100 })).toBe(true)
    expect(window.getSelection()!.isCollapsed).toBe(false)
    // The scrollbars sit past the view's own box, 424 by 624.
    expect(fireEvent.mouseDown(view, { button: 0, clientX: 430, clientY: 100 })).toBe(true)
    expect(fireEvent.mouseDown(view, { button: 0, clientX: 100, clientY: 630 })).toBe(true)
    fireEvent.pointerDown(view, { pointerType: 'mouse', button: 0, pointerId: 4, clientX: 430, clientY: 100 })
    fireEvent.pointerMove(view, { pointerType: 'mouse', pointerId: 4, clientX: 430, clientY: 40 })
    expect(view.scrollTop).toBe(0)
  })
})

describe('what a child draws outside the view (the find bar)', () => {
  it('is no press, no double click, no double tap and no key of the view', () => {
    reduce = true
    const m = mount({ size: { w: 800, h: 2000 } })
    const bar = screen.getByTestId('elsewhere')
    expect(m.view.contains(bar)).toBe(false)
    expect(fireEvent.mouseDown(bar, { button: 0, clientX: 5, clientY: 5 })).toBe(true)
    fireEvent.pointerDown(bar, { pointerType: 'mouse', button: 0, clientX: 5, clientY: 5, pointerId: 1 })
    m.view.scrollTop = 100
    fireEvent.pointerMove(bar, { pointerType: 'mouse', clientX: 5, clientY: 95, pointerId: 1 })
    expect(m.view.scrollTop).toBe(100)
    act(() => { fireEvent.doubleClick(bar, { clientX: 5, clientY: 5 }) })
    for (let i = 0; i < 2; i++) act(() => { fireEvent.pointerDown(bar, { pointerType: 'touch', isPrimary: true, clientX: 5, clientY: 5 }) })
    act(() => { fireEvent.keyDown(bar, { key: '+' }) })
    expect(m.engine().zoom).toBeCloseTo(0.5)
  })
})

describe('keys and the gallery', () => {
  it('takes + - and 0 on the viewer itself, never from a field', () => {
    reduce = true
    const { engine, view, getByTestId } = mount({ size: { w: 800, h: 2000 } })
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    expect(engine().zoom).toBeCloseTo(0.625)
    act(() => { fireEvent.keyDown(getByTestId('field'), { key: '+' }) })
    expect(engine().zoom).toBeCloseTo(0.625)
    act(() => { fireEvent.keyDown(view, { key: '-' }) })
    expect(engine().zoom).toBeCloseTo(0.5)
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    act(() => { fireEvent.keyDown(view, { key: '0' }) })
    expect(engine().zoom).toBeCloseTo(0.5)
  })

  it('adds up quick steps: a second press builds on the first one\'s zoom', () => {
    vi.useFakeTimers()
    const { engine, view } = mount({ size: { w: 800, h: 2000 } })
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    act(() => { fireEvent.keyDown(view, { key: '+' }) })
    act(() => { vi.advanceTimersByTime(400) })
    expect(engine().zoom).toBeCloseTo(0.5 * 1.25 * 1.25)
  })

  it('says when it sits at the fit, where the arrows change the picture', () => {
    reduce = true
    const atFit: boolean[] = []
    const onNext = vi.fn()
    const { engine, view } = mount({ kind: 'picture', size: { w: 1600, h: 1200 }, onAtFit: (b) => atFit.push(b), onNext })
    expect(atFit[atFit.length - 1]).toBe(true)
    fireEvent.keyDown(view, { key: 'ArrowRight' })
    expect(onNext).toHaveBeenCalledTimes(1)
    act(() => engine().zoomIn())
    expect(atFit[atFit.length - 1]).toBe(false)
    fireEvent.keyDown(view, { key: 'ArrowRight' })
    expect(onNext).toHaveBeenCalledTimes(1)
  })
})

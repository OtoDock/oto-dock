// The viewer's pure parts: the zoom arithmetic, the partial draw of a PDF
// page (its cap, the visible part, a turned page's filter), where the pages
// sit (arithmetic over the few that differ, whatever the count) and find.
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  clampZoom, fitZoom, nextStep, pinchOf, scrollAfterZoom, stepZoom, turned, wheelFactor, zoomBounds, zoomPercent,
} from '@/components/viewer/zoomMath'
import {
  CAP_TOUCH, capPart, needsSharpPart, partFilter, toRecorded, visiblePart, wholeScale,
} from '@/components/viewer/partialDraw'
import { MAX_DRAWN_PAGES, MAX_MOUNTED_PAGES, PAGE_GAP, PageLayout, pageSize } from '@/components/viewer/pdfLayout'
import { MAX_MATCHES, findInPage, findInPages, indexPage, matchSpans, normalizeQuery, posOf, stepMatch } from '@/components/viewer/pdfFind'

describe('the zoom arithmetic', () => {
  const page = { w: 800, h: 1000 }
  const box = { w: 400, h: 600 }

  it('fits the width or the whole page; a picture is never enlarged by a fit', () => {
    expect(fitZoom('width', page, box, 'pdf')).toBeCloseTo(0.5)
    expect(fitZoom('page', page, box, 'pdf')).toBeCloseTo(0.5)
    expect(fitZoom('page', page, { w: 1600, h: 600 }, 'pdf')).toBeCloseTo(0.6)
    expect(fitZoom('page', { w: 64, h: 64 }, box, 'picture')).toBe(1)
    expect(fitZoom('width', { w: 0, h: 0 }, box, 'pdf')).toBe(1)
  })

  it('keeps the zoom between a quarter of the fit and eight times it, a PDF to 800 % at least', () => {
    expect(zoomBounds(0.5, 'pdf')).toEqual({ min: 0.125, max: 8 })
    expect(zoomBounds(2, 'pdf')).toEqual({ min: 0.5, max: 16 })
    expect(zoomBounds(0.1, 'picture')).toEqual({ min: 0.025, max: 2 })
    // A tall content stays under what a browser lays out, its fit always reached.
    expect(zoomBounds(0.5, 'pdf', 8_000_000).max).toBeCloseTo(2)
    expect(zoomBounds(0.5, 'pdf', 80_000_000).max).toBeCloseTo(0.5)
    expect(clampZoom(100, { min: 0.1, max: 8 })).toBe(8)
    expect(clampZoom(0.01, { min: 0.1, max: 8 })).toBe(0.1)
  })

  it('steps a double tap from the fit to twice, four times, and back', () => {
    expect(nextStep(1, 1)).toBe(2)
    expect(nextStep(2, 1)).toBe(4)
    expect(nextStep(4, 1)).toBe(1)
    expect(nextStep(1.5, 1)).toBe(2)
    expect(stepZoom(1, 1)).toBeCloseTo(1.25)
    expect(stepZoom(1, -1)).toBeCloseTo(0.8)
  })

  it('zooms a trackpad smoothly and a mouse wheel by one step a notch', () => {
    expect(wheelFactor(-100, 0)).toBeGreaterThan(1)
    expect(wheelFactor(100, 0)).toBeLessThan(1)
    expect(wheelFactor(-3, 1)).toBeCloseTo(1.25)
    expect(wheelFactor(3, 1)).toBeCloseTo(0.8)
    expect(wheelFactor(0, 0)).toBe(1)
  })

  it('reads two fingers as a distance and a midpoint', () => {
    expect(pinchOf({ x: 0, y: 0 }, { x: 30, y: 40 })).toEqual({ d: 50, x: 15, y: 20 })
    expect(pinchOf({ x: 5, y: 5 }, { x: 5, y: 5 }).d).toBe(1)
  })

  it('scrolls after a zoom so the held point stays under the fingers', () => {
    // A point 100 px into the content, doubled, under the screen point 300,
    // with the content now starting at 50 on screen and scrolled 10.
    const s = scrollAfterZoom({
      local: { x: 100, y: 40 }, k: 2, target: { x: 300, y: 200 },
      box: { left: 50, top: 20 }, scroll: { left: 10, top: 5 },
    })
    // After scrolling by the difference the point sits at the target.
    expect(50 - (s.left - 10) + 100 * 2).toBe(300)
    expect(20 - (s.top - 5) + 40 * 2).toBe(200)
  })

  it('turns a box and reads the zoom as a person does', () => {
    expect(turned({ w: 3, h: 2 }, 1)).toEqual({ w: 2, h: 3 })
    expect(turned({ w: 3, h: 2 }, 2)).toEqual({ w: 3, h: 2 })
    expect(zoomPercent(1.234)).toBe(123)
  })
})

describe('the partial draw of a PDF page', () => {
  it('draws a page whole up to the cap and asks for a sharp part past it', () => {
    // An A1 sheet, 5953 by 2384 points, at 3 device pixels a point.
    const s = wholeScale(3, 5953, 2384, CAP_TOUCH)
    expect(5953 * 2384 * s * s).toBeLessThanOrEqual(CAP_TOUCH + 1)
    expect(needsSharpPart(3, s)).toBe(true)
    expect(wholeScale(0.2, 5953, 2384, CAP_TOUCH)).toBe(0.2)
    expect(needsSharpPart(0.2, 0.2)).toBe(false)
  })

  it('takes the part of a page in view, with a margin, and nothing for a page out of view', () => {
    const page = { top: 100, left: 0, w: 1000, h: 500 }
    expect(visiblePart(page, { x: 200, y: 200, w: 100, h: 100 }, 0)).toEqual({ x: 200, y: 100, w: 100, h: 100 })
    expect(visiblePart(page, { x: 0, y: 900, w: 100, h: 100 }, 0)).toBeNull()
    expect(visiblePart(page, { x: -50, y: 0, w: 2000, h: 2000 }, 0)).toEqual({ x: 0, y: 0, w: 1000, h: 500 })
  })

  it('keeps a sharp part under the cap, about its centre', () => {
    const part = { x: 0, y: 0, w: 1000, h: 1000 }
    const kept = capPart(part, 4, 4_000_000)
    expect(kept.w * kept.h * 16).toBeCloseTo(4_000_000)
    expect(kept.x + kept.w / 2).toBeCloseTo(500)
    expect(capPart(part, 1, CAP_TOUCH)).toEqual(part)
  })

  it('maps the part of a turned page back into the orientation of the recording', () => {
    const r = { x0: 0.1, y0: 0.2, x1: 0.3, y1: 0.4 }
    expect(toRecorded(r, 0, 0)).toEqual(r)
    expect(toRecorded(r, 2, 2)).toEqual(r)
    // A quarter turn clockwise: the shown top left corner was the recorded bottom left.
    const q = toRecorded(r, 1, 0)
    expect(q.x0).toBeCloseTo(0.2)
    expect(q.y0).toBeCloseTo(0.7)
    expect(q.x1).toBeCloseTo(0.4)
    expect(q.y1).toBeCloseTo(0.9)
    // A half turn: mirrored both ways.
    const h = toRecorded(r, 2, 0)
    expect(h.x0).toBeCloseTo(0.7)
    expect(h.y0).toBeCloseTo(0.6)
    // Turning back is the inverse.
    const back = toRecorded(toRecorded(r, 1, 0), 0, 1)
    expect(back.x0).toBeCloseTo(r.x0)
    expect(back.y1).toBeCloseTo(r.y1)
  })

  it('runs an operation only when it lands in the part', () => {
    const boxes = {
      isEmpty: (i: number) => i === 2,
      minX: (i: number) => [0.0, 0.5, 0, 0.15][i],
      maxX: (i: number) => [0.1, 0.6, 0, 0.25][i],
      minY: (i: number) => [0.0, 0.5, 0, 0.15][i],
      maxY: (i: number) => [0.1, 0.6, 0, 0.25][i],
    }
    const keep = partFilter(boxes, { x0: 0.12, y0: 0.12, x1: 0.3, y1: 0.3 })
    expect([0, 1, 2, 3].map(keep)).toEqual([false, false, false, true])
  })
})

describe('where the pages sit', () => {
  afterEach(() => vi.restoreAllMocks())
  const step = 100 + PAGE_GAP

  it('lays pages one under the other, centred across, with the ones that differ', () => {
    const l = new PageLayout(4, { w: 100, h: 100 }, new Map([[1, { w: 60, h: 40 }], [2, { w: 140, h: 200 }]]))
    expect([0, 1, 2, 3].map((i) => l.box(i).top)).toEqual([0, 110, 160, 370])
    expect([0, 1, 2, 3].map((i) => l.box(i).left)).toEqual([20, 40, 0, 20])
    expect(l.size).toEqual({ w: 140, h: 470 })
    expect([0, 99, 109, 110, 159, 160, 369, 370, 9999].map((y) => l.pageAt(y))).toEqual([0, 0, 0, 1, 1, 2, 2, 3, 3])
    expect(l.box(2)).toBe(l.box(2))
  })

  it('turns a page by its own turn and the person\'s', () => {
    expect(pageSize({ w: 72, h: 144, rotate: 0 }, 0)).toEqual({ w: 96, h: 192 })
    expect(pageSize({ w: 72, h: 144, rotate: 90 }, 0)).toEqual({ w: 192, h: 96 })
    expect(pageSize({ w: 72, h: 144, rotate: 90 }, 1)).toEqual({ w: 96, h: 192 })
  })

  it('names the pages within a screen of the view, nearest first, up to a number', () => {
    const l = new PageLayout(40, { w: 100, h: 100 })
    const near = l.near({ x: 0, y: 10 * step, w: 100, h: 100 }, MAX_DRAWN_PAGES)
    expect(near[0]).toBe(10)
    expect([...near].sort((a, b) => a - b)).toEqual([9, 10, 11])
    expect(l.near({ x: 0, y: 0, w: 100, h: 40 * step }, MAX_DRAWN_PAGES)).toHaveLength(MAX_DRAWN_PAGES)
    expect(l.near({ x: 0, y: -500, w: 100, h: 0 }, 5)).toEqual([])
    expect(new PageLayout(0, { w: 100, h: 100 }).near({ x: 0, y: 0, w: 10, h: 10 }, 5)).toEqual([])
  })

  it.each([100, 50_000, 5_000_000])('asks for the same few boxes at %i pages', (count) => {
    const box = vi.spyOn(PageLayout.prototype, 'box')
    const l = new PageLayout(count, { w: 600, h: 800 }, new Map([[3, { w: 600, h: 700 }]]))
    const near = l.near({ x: 0, y: (count - 5) * 810, w: 600, h: 900 }, MAX_MOUNTED_PAGES)
    expect(near.length).toBeGreaterThan(2)
    expect(near.length).toBeLessThanOrEqual(MAX_MOUNTED_PAGES)
    expect(box.mock.calls.length).toBeLessThan(MAX_MOUNTED_PAGES * 8)
    // Pages a pixel tall, the whole of them in the view: still a few.
    const thin = new PageLayout(count, { w: 600, h: 1 }).near({ x: 0, y: 0, w: 600, h: count * 11 }, MAX_MOUNTED_PAGES)
    expect(thin).toHaveLength(MAX_MOUNTED_PAGES)
  })

  it('keeps a place on its page when the sizes around it change', () => {
    const before = new PageLayout(10, { w: 100, h: 100 })
    const after = new PageLayout(10, { w: 100, h: 100 }, new Map([[2, { w: 100, h: 300 }], [4, { w: 100, h: 50 }]]))
    expect(after.place(10, 3 * step + 25, before)).toEqual({ x: 10, y: after.box(3).top + 25 })
    expect(after.place(10, 4 * step + 50, before)).toEqual({ x: 10, y: after.box(4).top + 25 })
  })
})

describe('find in a PDF', () => {
  const items = [{ str: 'Η ' }, { str: 'πόλη', hasEOL: true }, { str: 'Hello' }, { str: 'World' }]
  const page = indexPage(items)

  it('matches without case and without accents, across items and lines', () => {
    expect(normalizeQuery('  ΠΟΛΗ ')).toBe('πολη')
    expect(findInPage(page, 0, 'πολη')).toEqual([{ page: 0, start: { item: 1, offset: 0 }, end: { item: 1, offset: 4 } }])
    expect(findInPage(page, 0, 'POLH')).toEqual([])
    expect(findInPage(page, 0, 'πόλη hello')).toHaveLength(1)
    expect(findInPage(page, 0, 'loWor')[0]).toEqual({ page: 0, start: { item: 2, offset: 3 }, end: { item: 3, offset: 3 } })
    expect(findInPage(page, 0, '')).toEqual([])
  })

  it('finds a Greek word whatever its case, its accents and its last sigma', () => {
    const page = indexPage([{ str: 'ΠΟΛΗΣ ΑΘΗΝΑ' }, { str: 'της πόλης στην Αθήνα' }])
    const count = (q: string) => findInPage(page, 0, q).length
    for (const q of ['πόλης', 'ΠΟΛΗΣ', 'πολησ', 'πόλης ', 'Πόλης']) expect(count(q)).toBe(2)
    for (const q of ['αθήνα', 'ΑΘΗΝΑ', 'Αθηνα']) expect(count(q)).toBe(2)
    expect(count('πολη')).toBe(2)
    expect(normalizeQuery('ΟΔΟΣ')).toBe(normalizeQuery('οδός'))
  })

  it('knows where each character came from, in an entry per run and not per character', () => {
    const items = [{ str: 'Αθήνα  plan' }, { str: 'of the ﬁne harbour', hasEOL: true }, { str: 'x' }]
    const page = indexPage(items)
    const of = (word: string) => {
      const m = findInPage(page, 0, word)[0]
      return items[m.start.item].str.slice(m.start.offset, m.end.offset)
    }
    for (const word of ['Αθήνα', 'plan', 'harbour', 'the']) expect(of(word)).toBe(word)
    expect(posOf(page, 0)).toEqual({ item: 0, offset: 0 })
    expect(posOf(page, page.text.length - 1)).toEqual({ item: 2, offset: 0 })
    expect(indexPage([{ str: 'a'.repeat(100_000) }]).runs).toHaveLength(3)
  })

  it('lists a bounded number of matches inside one page', () => {
    const page = indexPage([{ str: 'e'.repeat(500), hasEOL: true }])
    expect(findInPage(page, 0, 'e', 7)).toHaveLength(7)
    expect(findInPage(page, 0, 'e')).toHaveLength(500)
    expect(findInPage(indexPage([{ str: 'e'.repeat(MAX_MATCHES + 500), hasEOL: true }]), 0, 'e')).toHaveLength(MAX_MATCHES)
  })

  it('lists a bounded number of matches, and says there are more', () => {
    const page = indexPage([{ str: 'a '.repeat(MAX_MATCHES / 2) }])
    expect(findInPages([page, page], 'a')).toMatchObject({ more: false })
    expect(findInPages([page, page], 'a').found).toHaveLength(MAX_MATCHES)
    const over = findInPages([page, page, page], 'a')
    expect(over.more).toBe(true)
    expect(over.found).toHaveLength(MAX_MATCHES)
    expect(over.found[MAX_MATCHES - 1].page).toBe(1)
  })

  it('steps through the matches and wraps', () => {
    expect(stepMatch(-1, 3, 1)).toBe(0)
    expect(stepMatch(-1, 3, -1)).toBe(2)
    expect(stepMatch(2, 3, 1)).toBe(0)
    expect(stepMatch(0, 3, -1)).toBe(2)
    expect(stepMatch(0, 0, 1)).toBe(-1)
  })

  it('splits a match into the spans it covers', () => {
    const m = findInPage(page, 0, 'loWor')[0]
    expect(matchSpans(m, [2, 4, 5, 5])).toEqual([{ item: 2, from: 3, to: 5 }, { item: 3, from: 0, to: 3 }])
  })
})

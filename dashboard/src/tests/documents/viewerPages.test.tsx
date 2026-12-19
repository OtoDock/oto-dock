// The PDF half with its real pages (PdfContent, PdfPage) over a fake
// document: only the pages near the view are mounted and drawn, a page's size
// is asked when it is near, and a scroll renders the pages it changes, for a
// thousand pages and for the most the viewer shows. One opening at a time,
// the old document closed first, one password question for two openings.
import { createElement, memo, useLayoutEffect, type ComponentType } from 'react'
import { act, fireEvent, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PdfContentProps } from '@/components/viewer/pdfTypes'
import type { PromptOptions } from '@/components/ui/dialogs'

let renders: number[] = []
vi.mock('@/components/viewer/PdfPage', async (original) => {
  const real = (await original<{ default: unknown }>()).default as {
    type: (p: { index: number }) => React.ReactNode
    compare: null
    $$typeof: symbol
  }
  // The page as it ships, memo and all, with its renders counted.
  if (real.$$typeof !== Symbol.for('react.memo')) throw new Error('a page renders on every scroll frame')
  const Counted = (p: { index: number }) => { renders.push(p.index); return real.type(p) }
  return { default: memo(Counted, real.compare ?? undefined) }
})

interface Open { link: string; signal: AbortSignal; prompt: (o: PromptOptions) => Promise<string | null>; password?: string }
const opens: Open[] = []
let openWith: (o: Open) => Promise<unknown>
vi.mock('@/components/viewer/pdfEngine', () => ({
  pdfjs: {
    AnnotationMode: { ENABLE: 1 },
    TextLayer: class { textDivs = []; render() { return Promise.resolve() } cancel() {} },
  },
  PdfOpenError: class extends Error { constructor(readonly problem: string) { super(problem) } },
  openPdf: (o: Open) => { opens.push(o); return openWith(o) },
}))

import PdfContent from '@/components/viewer/PdfContent'
import { MAX_DRAWN_PAGES, MAX_MOUNTED_PAGES, MAX_PAGES, type PageLayout } from '@/components/viewer/pdfLayout'
import { CAP_DESKTOP, CAP_TOUCH } from '@/components/viewer/partialDraw'
import { PdfOpenError } from '@/components/viewer/pdfEngine'

const never = new Promise<never>(() => {})

function fakeDoc(count: number, size: (i: number) => { width: number; height: number } = () => ({ width: 600, height: 800 })) {
  const pages = new Map<number, { cleanup: ReturnType<typeof vi.fn> }>()
  const drawn = new Set<number>()
  const doc = {
    numPages: count,
    getPage: vi.fn(async (n: number) => {
      if (!pages.has(n)) {
        pages.set(n, {
          rotate: 0, userUnit: 1, recordedBBoxes: null,
          getViewport: () => size(n - 1),
          render: () => { drawn.add(n); return { promise: new Promise(() => {}), cancel() {} } },
          getTextContent: async () => ({ items: [], styles: {} }),
          getAnnotations: async () => [],
          cleanup: vi.fn(),
        } as never)
      }
      return pages.get(n)!
    }),
  }
  return { doc, pages, drawn }
}

const layouts: PageLayout[] = []
const base: PdfContentProps = {
  link: '/x.pdf', file: null, name: 'x.pdf', revision: 1, zoom: 0.75, visible: { x: 0, y: 0, w: 800, h: 1000 },
  gesturing: false, turns: 0, findOpen: false, onCloseFind: () => {}, findSlot: null,
  prompt: async () => null,
  onLayout: (l) => { layouts.push(l) }, onReady: vi.fn(), onProblem: vi.fn(), scrollToPage: vi.fn(),
}
const Content = PdfContent as ComponentType<PdfContentProps>
const show = (p: Partial<PdfContentProps> = {}) => createElement(Content, { ...base, ...p })
const at = (y: number) => ({ x: 0, y, w: 800, h: 1000 })
/** Do something, let what it asked answer, and move the clock the pages draw
 * by (what an answer starts is rendered, and timed, after it). */
const settle = async (ms = 10, then: () => void = () => {}) => {
  act(then)
  for (const by of [0, ms, ms]) await act(async () => { await vi.advanceTimersByTimeAsync(by) })
}
const mountedPages = () => [...document.querySelectorAll<HTMLElement>('.viewer-page')].map((e) => Number(e.dataset.page))

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  renders = []
  opens.length = 0
  layouts.length = 0
  vi.mocked(base.onReady).mockClear()
  vi.mocked(base.onProblem).mockClear()
})

afterEach(() => { vi.useRealTimers() })

async function opened(count: number, size?: Parameters<typeof fakeDoc>[1]) {
  const f = fakeDoc(count, size)
  openWith = async () => ({ doc: f.doc, password: undefined, ended: never, close: async () => {} })
  const r = render(show())
  await settle()
  expect(mountedPages().length).toBeGreaterThan(0)
  return { ...f, ...r }
}

describe.each([1000, MAX_PAGES])('a document of %i pages', (count) => {
  it('mounts and asks only what is near the view', async () => {
    const { doc, drawn } = await opened(count)
    expect(mountedPages().length).toBeLessThanOrEqual(MAX_MOUNTED_PAGES)
    expect(mountedPages()).toContain(1)
    expect(doc.getPage.mock.calls.length).toBeLessThan(MAX_MOUNTED_PAGES * 3)
    expect(drawn.size).toBeLessThanOrEqual(MAX_DRAWN_PAGES)
    expect(layouts[layouts.length - 1].count).toBe(count)
  })

  it('renders nothing on a scroll that brings no page near, and only the new pages when one does', async () => {
    const { rerender } = await opened(count)
    renders = []
    rerender(show({ visible: at(4) }))
    expect(renders).toEqual([])
    rerender(show({ visible: at(40_000) }))
    const there = mountedPages()
    expect(there.length).toBeLessThanOrEqual(MAX_MOUNTED_PAGES)
    expect(Math.min(...there)).toBeGreaterThan(30)
    expect(renders.length).toBeLessThanOrEqual(MAX_MOUNTED_PAGES * 2)
  })
})

describe('a document of short pages, many of them near the view', () => {
  it('mounts and draws no more than the numbers, the nearest first', async () => {
    const { drawn, rerender } = await opened(400, () => ({ width: 600, height: 20 }))
    await settle(20, () => { rerender(show({ visible: at(5000) })) })
    expect(mountedPages()).toHaveLength(MAX_MOUNTED_PAGES)
    drawn.clear()
    await settle(200, () => { rerender(show({ visible: at(9000) })) })
    expect(drawn.size).toBe(MAX_DRAWN_PAGES)
    // A page is 20 points and the gap, the view's middle is at 9,500.
    const middle = 9500 / (20 * (96 / 72) + 10)
    for (const n of drawn) expect(Math.abs(n - middle)).toBeLessThan(MAX_DRAWN_PAGES)
  })
})

describe('a file of mixed page sizes', () => {
  afterEach(() => vi.unstubAllGlobals())

  /** Pages in points, the last one's answer late. */
  async function mixed(sizes: Array<[number, number]>, touch: boolean) {
    vi.stubGlobal('matchMedia', (q: string) => ({ matches: touch && q.includes('coarse'), media: q, addEventListener() {}, removeEventListener() {} }))
    const canvases: Array<{ page: number; pixels: number }> = []
    let late: () => void = () => {}
    const answered = new Promise<void>((r) => { late = r })
    const pages = sizes.map(([w, h], i) => ({
      rotate: 0, userUnit: 1, recordedBBoxes: null,
      getViewport: ({ scale, rotation = 0 }: { scale: number; rotation?: number }) => ({
        width: (rotation % 180 ? h : w) * scale, height: (rotation % 180 ? w : h) * scale,
      }),
      render: ({ canvas }: { canvas: HTMLCanvasElement }) => {
        canvases.push({ page: i + 1, pixels: canvas.width * canvas.height })
        return { promise: new Promise(() => {}), cancel() {} }
      },
      getTextContent: async () => ({ items: [], styles: {} }), getAnnotations: async () => [], cleanup() {},
    }))
    const doc = { numPages: pages.length, getPage: async (n: number) => { if (n === pages.length) await answered; return pages[n - 1] } }
    openWith = async () => ({ doc, password: undefined, ended: never, close: async () => {} })
    const all = { x: 0, y: 0, w: 800, h: 4000 }
    const { rerender } = render(show({ visible: all }))
    await settle()
    expect(canvases.some((c) => c.page === 2)).toBe(true)
    return { canvases, late, again: (p: Partial<PdfContentProps>) => rerender(show({ visible: all, ...p })) }
  }
  const A4: [number, number] = [595, 842]
  const A1: [number, number] = [1684, 2384]

  it.each([[true, CAP_TOUCH], [false, CAP_DESKTOP]])('draws no canvas past the cap, also before the layout knows a page (touch %s)', async (touch, cap) => {
    const { canvases, late, again } = await mixed([A4, A1, [A1[0] * 4, A1[1] * 4], A4], touch)
    // The last page has not answered: the layout still gives every page the first one's size.
    expect(layouts[layouts.length - 1].pageSize(1).w).toBeCloseTo(595 * (96 / 72))
    for (const zoom of [0.75, 3, 8]) await settle(200, () => { again({ zoom }) })
    expect(canvases.filter((c) => c.page === 3).length).toBeGreaterThan(0)
    await settle(200, () => { again({ zoom: 3, turns: 1 }) })
    await settle(50, () => { late() })
    expect(layouts[layouts.length - 1].pageSize(1).w).toBeGreaterThan(1700)
    await settle(200, () => { again({ zoom: 8, turns: 1 }) })
    expect(Math.max(...canvases.map((c) => c.pixels))).toBeLessThanOrEqual(cap)
  })
})

describe('a document that cannot be read to its end', () => {
  /** An open document, and what ends it. */
  async function ending() {
    const f = fakeDoc(3)
    const getData = vi.fn(() => new Promise<Uint8Array>(() => {}))
    Object.assign(f.doc, { getData })
    let lose: (e: unknown) => void = () => {}
    const ended = new Promise<never>((_, reject) => { lose = reject })
    ended.catch(() => {})
    openWith = async () => ({ doc: f.doc, password: undefined, ended, close: async () => {} })
    const given: Array<(() => Promise<Uint8Array>) | null> = []
    const r = render(show({ onBytes: (b) => { given.push(b) } }))
    await settle()
    expect(mountedPages()).toEqual([1, 2])
    return { ...r, given, lose }
  }

  it.each(['changed', 'gone', 'denied', 'unread'] as const)('says so, once: %s', async (problem) => {
    const { lose } = await ending()
    expect(base.onProblem).not.toHaveBeenCalled()
    await settle(0, () => { lose(new PdfOpenError(problem)) })
    expect(vi.mocked(base.onProblem).mock.calls).toEqual([[problem]])
    expect(mountedPages()).toEqual([1, 2])
  })

  it('says so when its first page does not come', async () => {
    const f = fakeDoc(3)
    f.doc.getPage.mockImplementation(() => new Promise(() => {}))
    let lose: (e: unknown) => void = () => {}
    const ended = new Promise<never>((_, reject) => { lose = reject })
    ended.catch(() => {})
    openWith = async () => ({ doc: f.doc, password: undefined, ended, close: async () => {} })
    render(show())
    await settle()
    expect(f.doc.getPage).toHaveBeenCalledWith(1)
    await settle(0, () => { lose(new PdfOpenError('changed')) })
    expect(vi.mocked(base.onProblem).mock.calls).toEqual([['changed']])
    expect(mountedPages()).toEqual([])
  })

  it('says nothing once the viewer left it', async () => {
    const { lose, unmount } = await ending()
    unmount()
    await settle(0, () => { lose(new PdfOpenError('gone')) })
    expect(base.onProblem).not.toHaveBeenCalled()
  })

  it('gives a print nothing', async () => {
    const { lose, given } = await ending()
    expect(given).toHaveLength(1)
    const printed = given[0]!()
    const refused = expect(printed).rejects.toMatchObject({ problem: 'changed' })
    await settle(0, () => { lose(new PdfOpenError('changed')) })
    await refused
  })

  it('keeps a password question that its next reading answers, and withdraws one it does not need', async () => {
    const questions: PromptOptions[] = []
    const prompt = (o: PromptOptions) => { questions.push(o); return new Promise<string | null>(() => {}) }
    let refuse: (e: unknown) => void = () => {}
    openWith = (o) => { void o.prompt({ title: 't', label: 'l' }); return new Promise((_, reject) => { refuse = reject }) }
    const { rerender } = render(show({ prompt }))
    await settle()
    await settle(0, () => { refuse(new PdfOpenError('changed')) })
    expect(questions[0].signal?.aborted).toBe(false)
    rerender(show({ prompt, revision: 2 }))
    await settle()
    expect(opens).toHaveLength(2)
    expect(questions).toHaveLength(1)
    await settle(0, () => { refuse(new PdfOpenError('gone')) })
    expect(questions[0].signal?.aborted).toBe(true)
  })
})

describe('a link inside the PDF', () => {
  it('moves the view to its page, and a page the file does not have moves nothing', async () => {
    const links = (page: number) => ({ subtype: 'Link', rect: [60, 700, 160, 740], dest: [{ num: page, gen: 0 }] })
    const f = fakeDoc(4)
    const first = await f.doc.getPage(1)
    Object.assign(first, {
      getAnnotations: async () => [links(2), links(9)],
      getViewport: () => ({ width: 600, height: 800, convertToViewportPoint: (x: number, y: number) => [x, 800 - y] }),
    })
    Object.assign(f.doc, { getPageIndex: async (ref: { num: number }) => ref.num })
    openWith = async () => ({ doc: f.doc, password: undefined, ended: never, close: async () => {} })
    const scrollToPage = vi.fn()
    const { getByRole } = render(show({ scrollToPage }))
    await settle()
    fireEvent.click(getByRole('link', { name: 'Go to page 3' }))
    expect(scrollToPage.mock.calls).toEqual([[layouts[layouts.length - 1].box(2)]])
    fireEvent.click(getByRole('link', { name: 'Go to page 10' }))
    expect(scrollToPage).toHaveBeenCalledTimes(1)
  })
})

describe('a print of the document', () => {
  it('reads the document on show through the engine, and nothing once it is closed', async () => {
    const given: Array<(() => Promise<Uint8Array>) | null> = []
    const onBytes = (r: (() => Promise<Uint8Array>) | null) => { given.push(r) }
    const first = fakeDoc(2)
    const second = fakeDoc(2)
    Object.assign(first.doc, { getData: async () => new Uint8Array([1]) })
    Object.assign(second.doc, { getData: async () => new Uint8Array([2]) })
    openWith = async () => ({ doc: opens.length === 1 ? first.doc : second.doc, password: undefined, ended: never, close: async () => {} })
    const { rerender, unmount } = render(show({ onBytes }))
    await settle()
    expect(given).toHaveLength(1)
    expect(await given[0]!()).toEqual(new Uint8Array([1]))
    await act(async () => { rerender(show({ onBytes, revision: 2 })) })
    await settle()
    expect(given).toHaveLength(3)
    expect(given[1]).toBeNull()
    expect(await given[2]!()).toEqual(new Uint8Array([2]))
    unmount()
    expect(given[given.length - 1]).toBeNull()
  })
})

describe('the layout', () => {
  it('is handed up with the pages it placed, before they are painted', async () => {
    const f = fakeDoc(4)
    openWith = async () => ({ doc: f.doc, password: undefined, ended: never, close: async () => {} })
    const told: Array<{ turns: number; w: number | undefined }> = []
    function Host({ turns }: { turns: number }) {
      useLayoutEffect(() => { told.push({ turns, w: layouts[layouts.length - 1]?.size.w }) })
      return show({ turns })
    }
    const r = render(createElement(Host, { turns: 0 }))
    await settle()
    told.length = 0
    r.rerender(createElement(Host, { turns: 1 }))
    expect(told).toEqual([{ turns: 1, w: 800 * (96 / 72) }])
  })
})

describe('a page', () => {
  it('follows the view only when it is drawn sharp in part', async () => {
    const { rerender } = await opened(200)
    rerender(show({ zoom: 8 }))
    renders = []
    rerender(show({ zoom: 8, visible: { x: 0, y: 200, w: 100, h: 125 } }))
    expect(new Set(renders).size).toBeLessThanOrEqual(3)
    expect(renders.length).toBeGreaterThan(0)
  })

  it('takes the size its own viewport has, learned when it is near', async () => {
    const { rerender } = await opened(50, (i) => (i === 30 ? { width: 1200, height: 800 } : { width: 600, height: 800 }))
    expect(layouts[layouts.length - 1].pageSize(30).w).toBe(800)
    const top = layouts[layouts.length - 1].box(30).top
    await settle(10, () => { rerender(show({ visible: at(top) })) })
    expect(layouts[layouts.length - 1].pageSize(30).w).toBe(1600)
  })

  it('gives the engine back what it kept once it is far from the view', async () => {
    const { rerender, pages } = await opened(1000)
    await settle(10, () => { rerender(show({ visible: at(60_000) })) })
    expect(mountedPages()).not.toContain(1)
    expect(pages.get(1)!.cleanup).toHaveBeenCalled()
  })
})

describe('an opening', () => {
  it('is ended when the viewer leaves', async () => {
    openWith = () => new Promise(() => {})
    const { unmount } = render(show())
    await settle()
    expect(opens).toHaveLength(1)
    expect(opens[0].signal.aborted).toBe(false)
    unmount()
    expect(opens[0].signal.aborted).toBe(true)
  })

  it('comes one at a time, the old document closed before the new one is read', async () => {
    const order: string[] = []
    let released: () => void = () => {}
    const f = fakeDoc(3)
    openWith = async (o) => {
      order.push(`open ${opens.length}`)
      return { doc: f.doc, password: undefined, ended: never, close: () => new Promise<void>((r) => { order.push('close'); released = () => { order.push('closed'); r() } }), o }
    }
    const { rerender } = render(show())
    await settle()
    expect(mountedPages().length).toBeGreaterThan(0)
    rerender(show({ revision: 2 }))
    rerender(show({ revision: 3 }))
    await settle(10)
    expect(order).toEqual(['open 1', 'close'])
    // The pages on show stay while the new document is read.
    expect(mountedPages()).toEqual([1, 2])
    await settle(10, () => { released() })
    expect(order).toEqual(['open 1', 'close', 'closed', 'open 2'])
  })

  it('asks the password once when the file changes while it is asked, and withdraws a question nobody needs', async () => {
    const asked: PromptOptions[] = []
    let answer: (v: string | null) => void = () => {}
    const prompt = (o: PromptOptions) => { asked.push(o); return new Promise<string | null>((r) => { answer = r }) }
    const answers: Array<string | null> = []
    const f = fakeDoc(2)
    const question = { title: 'This PDF has a password.', label: 'Password', secret: true }
    openWith = (o) => new Promise((resolve, reject) => {
      o.signal.addEventListener('abort', () => reject(o.signal.reason))
      void o.prompt(question).then((v) => { answers.push(v); if (!o.signal.aborted) resolve({ doc: f.doc, password: v ?? undefined, ended: never, close: async () => {} }) })
    })
    const { rerender, unmount } = render(show({ prompt }))
    await settle()
    expect(asked).toHaveLength(1)
    rerender(show({ prompt, revision: 2 }))
    await settle()
    expect(opens).toHaveLength(2)
    expect(opens[0].signal.aborted).toBe(true)
    expect(asked).toHaveLength(1)
    await settle(10, () => { answer('right') })
    expect(answers).toEqual(['right', 'right'])
    expect(mountedPages()).toEqual([1, 2])
    // A wrong password is a new question, never the old answer.
    void opens[1].prompt({ ...question, note: 'That password is not right.' })
    expect(asked).toHaveLength(2)
    expect(asked[1].signal?.aborted).toBe(false)
    unmount()
    expect(asked[1].signal?.aborted).toBe(true)
  })

  it('opens the changed file with the password that opened it', async () => {
    const f = fakeDoc(2)
    openWith = async () => ({ doc: f.doc, password: 'the one', ended: never, close: async () => {} })
    const { rerender } = render(show())
    await settle()
    rerender(show({ revision: 2 }))
    await settle()
    expect(opens.map((o) => o.password)).toEqual([undefined, 'the one'])
  })

  it('withdraws the question when the changed file needs no password', async () => {
    let question: PromptOptions | null = null
    const prompt = (o: PromptOptions) => { question = o; return new Promise<string | null>(() => {}) }
    const f = fakeDoc(2)
    openWith = (o) => (opens.length === 1
      ? new Promise((_, reject) => { o.signal.addEventListener('abort', () => reject(o.signal.reason)); void o.prompt({ title: 't', label: 'l' }) })
      : Promise.resolve({ doc: f.doc, password: undefined, ended: never, close: async () => {} }))
    const { rerender } = render(show({ prompt }))
    await settle()
    expect(question).not.toBeNull()
    rerender(show({ prompt, revision: 2 }))
    await settle()
    expect(mountedPages()).toEqual([1, 2])
    expect(question!.signal?.aborted).toBe(true)
  })

  it('says what went wrong, and nothing once it left', async () => {
    openWith = () => Promise.reject(new PdfOpenError('tooLarge'))
    render(show())
    await settle()
    expect(base.onProblem).toHaveBeenCalledWith('tooLarge')
    expect(mountedPages()).toEqual([])
    vi.mocked(base.onProblem).mockClear()
    let fail: (e: unknown) => void = () => {}
    openWith = () => new Promise((_, reject) => { fail = reject })
    const { unmount } = render(show({ link: '/y.pdf' }))
    await settle()
    expect(opens).toHaveLength(2)
    unmount()
    await settle(5, () => { fail(new PdfOpenError('unread')) })
    expect(base.onProblem).not.toHaveBeenCalled()
  })
})

// One PDF page in the viewer (PdfPage): its links are drawn by the viewer
// from the page's link annotations, an outside one only to http or https and
// opened through the one opener (a new tab with no opener and no referrer,
// the system browser in the apps), one to a page of the same PDF moving the
// view there; a web address typed in the page's text is a link too, checked
// the same way, unless a link of the PDF covers it; the PDF's own links never
// wait for the text, which is read once for the text layer and the typed
// links; a page far from the view asks the engine for nothing; a new document
// (the file changed) never asks the closed one's page anything.
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const opened: string[] = []
const layers: Array<{ textContentSource: unknown }> = []
vi.mock('@/lib/openExternal', async (original) => ({
  ...(await original<typeof import('@/lib/openExternal')>()),
  openExternalUrl: vi.fn(async (u: string) => { opened.push(u); return 'opened' }),
}))
vi.mock('@/components/viewer/pdfEngine', () => ({
  pdfjs: {
    AnnotationMode: { ENABLE: 1 },
    TextLayer: class {
      textDivs: HTMLElement[] = []
      constructor(o: { textContentSource: unknown }) { layers.push(o) }
      render() { return Promise.resolve() }
      cancel() {}
    },
  },
}))

import PdfPage from '@/components/viewer/PdfPage'

const viewport = {
  width: 600, height: 800,
  convertToViewportPoint: (x: number, y: number) => [x, 800 - y],
}
/** A text item of the engine: 5 units a character wide, 10 high, at `x`, `y`. */
const textItem = (str: string, x = 60, y = 700) =>
  ({ str, dir: 'ltr', hasEOL: true, transform: [10, 0, 0, 10, x, y], width: str.length * 5, height: 10, fontName: 'f' })
function fakeDoc(annots: unknown[], text: unknown[] = []) {
  const page = {
    rotate: 0,
    getViewport: () => viewport,
    render: () => ({ promise: new Promise(() => {}), cancel() {} }),
    streamTextContent: vi.fn(() => new ReadableStream()),
    getAnnotations: vi.fn(async () => annots),
    getTextContent: vi.fn(async () => ({ items: text, styles: {} })),
    recordedBBoxes: null,
    userUnit: 1,
    cleanup: vi.fn(),
  }
  const doc = {
    getPage: vi.fn(async () => page),
    getDestination: vi.fn(async () => [{ num: 9, gen: 0 }]),
    getPageIndex: vi.fn(async () => 4),
  }
  return { doc, page }
}

const box = { top: 0, left: 0, w: 600, h: 800 }


beforeEach(() => {
  opened.length = 0
  layers.length = 0
  // jsdom draws nothing: a typed address's box goes by characters, as with no canvas.
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('a page\'s links', () => {
  it('draws an outside link to http or https only, opened by the one opener', async () => {
    const { doc } = fakeDoc([
      { subtype: 'Link', rect: [60, 700, 160, 740], url: 'https://example.com/spec' },
      { subtype: 'Link', rect: [60, 600, 160, 640], url: 'javascript:alert(1)' },
      { subtype: 'Link', rect: [60, 500, 160, 540], url: 'file:///etc/passwd' },
      { subtype: 'Widget', rect: [0, 0, 10, 10] },
    ])
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    const link = await screen.findByRole('link', { name: 'Open https://example.com/spec' })
    expect(link).toHaveAttribute('rel', 'noopener noreferrer')
    expect(link).toHaveAttribute('target', '_blank')
    expect(screen.getAllByRole('link')).toHaveLength(1)
    act(() => { fireEvent.click(link) })
    expect(opened).toEqual(['https://example.com/spec'])
  })

  it('never opens an address of this install, whatever the file names', async () => {
    const own = window.location.origin
    const { doc } = fakeDoc([
      { subtype: 'Link', rect: [60, 700, 160, 740], url: `${own}/chat/a?voice=1` },
      { subtype: 'Link', rect: [60, 600, 160, 640], url: `${own.toUpperCase()}/v1/x` },
      { subtype: 'Link', rect: [60, 500, 160, 540], url: '/v1/agents' },
      { subtype: 'Link', rect: [60, 400, 160, 440], url: 'https://example.com/ok' },
    ])
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    await screen.findByRole('link', { name: 'Open https://example.com/ok' })
    expect(screen.getAllByRole('link')).toHaveLength(1)
  })

  it('reads the engine\'s checked address of a link only', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { doc, page } = fakeDoc([{ subtype: 'Link', rect: [60, 700, 160, 740], unsafeUrl: 'https://example.com/unchecked' }])
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    for (let i = 0; i < 3; i++) await act(async () => { await vi.advanceTimersByTimeAsync(10) })
    expect(page.getAnnotations).toHaveBeenCalled()
    expect(screen.queryByRole('link')).toBeNull()
  })

  it('moves the view to the page a link inside the PDF names', async () => {
    const { doc } = fakeDoc([{ subtype: 'Link', rect: [60, 700, 160, 740], dest: 'chapter-2' }])
    const go = vi.fn()
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={go} />)
    const link = await screen.findByRole('link', { name: 'Go to page 5' })
    fireEvent.click(link)
    expect(go).toHaveBeenCalledWith(4)
    expect(opened).toEqual([])
  })

  it('asks a closed document\'s page nothing once the file changed, and draws the new one', async () => {
    const before = fakeDoc([{ subtype: 'Link', rect: [60, 700, 160, 740], url: 'https://example.com/old' }])
    let closed = false
    const dead = () => { if (closed) throw new TypeError("Cannot read properties of null (reading 'sendWithPromise')") }
    before.page.getAnnotations.mockImplementation(async () => { dead(); return [{ subtype: 'Link', rect: [60, 700, 160, 740], url: 'https://example.com/old' }] })
    const page = (d: unknown) => (
      <PdfPage doc={d as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
        drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />
    )
    const r = render(page(before.doc))
    await screen.findByRole('link', { name: 'Open https://example.com/old' })
    // The viewer closes the old document, then shows no document while the
    // new one opens.
    closed = true
    for (const k of ['getAnnotations', 'getTextContent', 'getViewport', 'render', 'streamTextContent'] as const) {
      const was = before.page[k] as (...a: unknown[]) => unknown
      ;(before.page as Record<string, unknown>)[k] = (...a: unknown[]) => { dead(); return was(...a) }
    }
    r.rerender(page(null))
    const after = fakeDoc([{ subtype: 'Link', rect: [60, 700, 160, 740], url: 'https://example.com/new' }])
    r.rerender(page(after.doc))
    await screen.findByRole('link', { name: 'Open https://example.com/new' })
    expect(after.doc.getPage).toHaveBeenCalledWith(1)
  })

  it('draws a web address typed in the text as a link, opened by the one opener', async () => {
    const { doc } = fakeDoc([], [textItem('Our quote: www.supplier.gr today')])
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    const link = await screen.findByRole('link', { name: 'Open https://www.supplier.gr/' })
    expect(link).toHaveAttribute('rel', 'noopener noreferrer')
    // "Our quote: " is 11 characters: the box starts 55 units in.
    expect(parseFloat(link.style.left)).toBeCloseTo((115 / 600) * 100)
    act(() => { fireEvent.click(link) })
    expect(opened).toEqual(['https://www.supplier.gr/'])
  })

  it('never links a typed address of this install', async () => {
    const own = window.location.origin
    const { doc } = fakeDoc([], [textItem(`Open ${own}/v1/agents now`, 60, 700), textItem('or https://example.com/ok', 60, 600)])
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    await screen.findByRole('link', { name: 'Open https://example.com/ok' })
    expect(screen.getAllByRole('link')).toHaveLength(1)
  })

  it('leaves a typed address a link of the PDF covers to that link', async () => {
    const { doc } = fakeDoc(
      [{ subtype: 'Link', rect: [55, 695, 300, 715], url: 'https://example.com/real' }],
      [textItem('https://example.com/typed')],
    )
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    await screen.findByRole('link', { name: 'Open https://example.com/real' })
    expect(screen.getAllByRole('link')).toHaveLength(1)
  })

  it("draws the PDF's own links while the page's text is still being read", async () => {
    const { doc, page } = fakeDoc([{ subtype: 'Link', rect: [60, 700, 160, 740], url: 'https://example.com/spec' }])
    page.getTextContent.mockImplementation(() => new Promise(() => {}))
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    expect(await screen.findByRole('link', { name: 'Open https://example.com/spec' })).toBeInTheDocument()
  })

  it("keeps the PDF's own links on a page whose text cannot be read", async () => {
    const { doc, page } = fakeDoc([{ subtype: 'Link', rect: [60, 700, 160, 740], url: 'https://example.com/spec' }])
    page.getTextContent.mockImplementation(async () => { throw new Error('bad text') })
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    await screen.findByRole('link', { name: 'Open https://example.com/spec' })
    await act(async () => { await Promise.resolve() })
    expect(screen.getAllByRole('link')).toHaveLength(1)
    expect(layers).toHaveLength(0)
  })

  it("reads a page's text once, for the text layer and the typed links", async () => {
    const { doc, page } = fakeDoc([], [textItem('Our quote: www.supplier.gr today')])
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    await screen.findByRole('link', { name: 'Open https://www.supplier.gr/' })
    await waitFor(() => expect(layers).toHaveLength(1))
    expect(page.getTextContent).toHaveBeenCalledTimes(1)
    expect(page.streamTextContent).not.toHaveBeenCalled()
    expect(layers[0].textContentSource).toBe(await page.getTextContent.mock.results[0].value)
  })

  it('lays a typed address on a turned page where its text is', async () => {
    const { doc, page } = fakeDoc([], [textItem('https://example.com/a', 50, 700)])
    // A quarter turn: the view is 800 wide and 600 high, the page's x runs down it.
    page.getViewport = (({ rotation }: { rotation?: number }) => rotation === 90
      ? { width: 800, height: 600, convertToViewportPoint: (x: number, y: number) => [y, x] }
      : viewport) as never
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1} view={null} gesturing={false} turns={1}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    const link = await screen.findByRole('link', { name: 'Open https://example.com/a' })
    expect(parseFloat(link.style.left)).toBeCloseTo((698 / 800) * 100)
    expect(parseFloat(link.style.top)).toBeCloseTo((50 / 600) * 100)
  })

  it('sizes the text layer by the page\'s own unit, as its viewport does', async () => {
    const { doc, page } = fakeDoc([])
    page.userUnit = 2
    render(<PdfPage doc={doc as never} index={0} box={box} zoom={1.5} view={null} gesturing={false} turns={0}
      drawn cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    const el = document.querySelector<HTMLElement>('[data-page="1"]')!
    await waitFor(() => expect(Number(el.style.getPropertyValue('--total-scale-factor'))).toBeCloseTo(1.5 * (96 / 72) * 2))
  })

  it('draws by its own size, whatever the box it was given, as sharp as the cap allows', async () => {
    const canvases: Array<{ w: number; h: number; scale: number }> = []
    // 1800 by 2400 points in the box of a page of 450 by 600.
    const { doc, page } = fakeDoc([])
    Object.assign(page, {
      getViewport: ({ scale }: { scale: number }) => ({ width: 1800 * scale, height: 2400 * scale, scale, convertToViewportPoint: (x: number, y: number) => [x, y] }),
      render: ({ canvas, viewport: vp }: { canvas: HTMLCanvasElement; viewport: { scale: number } }) => {
        canvases.push({ w: canvas.width, h: canvas.height, scale: vp.scale })
        return { promise: new Promise(() => {}), cancel() {} }
      },
    })
    const cap = 1_000_000
    const at = (b: typeof box, zoom = 1) => (
      <PdfPage doc={doc as never} index={7} box={b} zoom={zoom} view={null} gesturing={false} turns={0}
        drawn cap={cap} onText={() => {}} onGoToPage={() => {}} />
    )
    const { rerender } = render(at(box))
    await waitFor(() => expect(canvases).toHaveLength(1))
    const [first] = canvases
    expect(first.w * first.h).toBeLessThanOrEqual(cap)
    expect(first.w * first.h).toBeGreaterThan(cap * 0.99)
    // Its own box, learned, and a zoom that asks for less than the cap.
    rerender(at({ ...box, w: 2400, h: 3200 }, 0.1))
    await waitFor(() => expect(canvases).toHaveLength(2))
    expect(canvases[1].scale).toBeCloseTo(0.1 * (96 / 72))
  })

  it('asks the engine for nothing while the page is far from the view', async () => {
    const { doc } = fakeDoc([])
    render(<PdfPage doc={doc as never} index={3} box={box} zoom={1} view={null} gesturing={false} turns={0}
      drawn={false} cap={1e6} onText={() => {}} onGoToPage={() => {}} />)
    await waitFor(() => expect(document.querySelector('[data-page="4"]')).not.toBeNull())
    expect(doc.getPage).not.toHaveBeenCalled()
  })
})

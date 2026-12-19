// The viewer's page over the REAL engine (pdf.js's legacy build), opened with
// the viewer's own settings constant: a PDF made here whose text looks like
// markup and whose links name a site, a script, a relative address and a
// page. The text reaches the page as text nodes, the links as the engine
// checked them. No canvas draws in jsdom, so the draw itself is
// viewerPartialDraw.test.ts's (the real engine in Node).
import { createElement, type ComponentType } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest'

// The opening has tests of its own: the document here is the real engine's.
vi.mock('@/components/viewer/pdfEngine', async (original) => ({
  ...(await original<typeof import('@/components/viewer/pdfEngine')>()),
  openPdf: async () => ({ doc, password: undefined, ended: new Promise<never>(() => {}), close: async () => {} }),
}))

import PdfContent from '@/components/viewer/PdfContent'
import PdfPage from '@/components/viewer/PdfPage'
import { ENGINE_SETTINGS, pdfjs } from '@/components/viewer/pdfEngine'
import type { PageLayout } from '@/components/viewer/pdfLayout'
import type { PdfContentProps } from '@/components/viewer/pdfTypes'

const WORDS = 'Winter <b>plan</b> <img src=x onerror=alert>'

/** A two-page PDF: one line of text, four links on the first page. */
function linkedPdf(): Uint8Array {
  const content = `BT /F1 18 Tf 60 700 Td (${WORDS}) Tj 0 -30 Td (A second plan, the last plan) Tj ET`
  const link = (y: number, action: string) =>
    `<< /Type /Annot /Subtype /Link /Rect [60 ${y} 260 ${y + 30}] /Border [0 0 0] ${action} >>`
  const objs = [
    '<< /Type /Catalog /Pages 2 0 R >>',
    '<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents 5 0 R /Resources << /Font << /F1 6 0 R >> >> /Annots [7 0 R 8 0 R 9 0 R 10 0 R] >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /UserUnit 2 /Resources << >> >>',
    `<< /Length ${content.length} >>\nstream\n${content}\nendstream`,
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    link(600, '/A << /S /URI /URI (https://example.com/spec) >>'),
    link(500, '/A << /S /URI /URI (javascript:0) >>'),
    link(400, '/A << /S /URI /URI (/v1/agents) >>'),
    link(300, '/Dest [4 0 R /Fit]'),
  ]
  let out = '%PDF-1.7\n'
  const offsets: number[] = []
  objs.forEach((o, i) => { offsets.push(out.length); out += `${i + 1} 0 obj\n${o}\nendobj\n` })
  const xref = out.length
  out += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n`
  out += offsets.map((o) => `${String(o).padStart(10, '0')} 00000 n \n`).join('')
  out += `trailer\n<< /Size ${objs.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`
  return new TextEncoder().encode(out)
}

let task: pdfjs.PDFDocumentLoadingTask
let doc: pdfjs.PDFDocumentProxy
beforeAll(async () => {
  // The text layer measures its runs on a canvas, which jsdom has not.
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(function (this: HTMLCanvasElement) {
    const parts: Record<string, unknown> = {
      canvas: this,
      measureText: () => ({ width: 100, fontBoundingBoxAscent: 8, fontBoundingBoxDescent: 2 }),
      getTransform: () => ({ a: 1, b: 0, c: 0, d: 1, e: 0, f: 0 }),
    }
    return new Proxy(parts, { get: (t, k) => t[k as string] ?? (() => {}), set: () => true }) as never
  })
  task = pdfjs.getDocument({ ...ENGINE_SETTINGS, data: linkedPdf() })
  doc = await task.promise
})
afterAll(async () => {
  await task.destroy()
  vi.restoreAllMocks()
})

const show = (onGoToPage = vi.fn()) => render(
  <PdfPage doc={doc} index={0} box={{ top: 0, left: 0, w: 800, h: 800 * 4 / 3 }} zoom={1} view={null} gesturing={false}
    turns={0} drawn cap={1e6} onText={() => {}} onGoToPage={onGoToPage} />,
)

describe('a page of the real engine', () => {
  it('puts the file\'s text in the page as text, never as markup', async () => {
    show()
    const layer = document.querySelector('[data-viewer-text]')!
    await waitFor(() => expect(layer.textContent).toContain('Winter'))
    expect(layer.textContent).toContain(WORDS)
    expect(layer.textContent).toContain('A second plan, the last plan')
    expect(layer.querySelector('b, img, script, a')).toBeNull()
    for (const el of layer.querySelectorAll('span')) {
      for (const node of el.childNodes) expect([Node.TEXT_NODE, Node.ELEMENT_NODE]).toContain(node.nodeType)
    }
  })

  it('draws the links the engine checked: a site and a page, no script and no address of the install', async () => {
    const go = vi.fn()
    show(go)
    const site = await screen.findByRole('link', { name: 'Open https://example.com/spec' })
    expect(site).toHaveAttribute('href', 'https://example.com/spec')
    const links = screen.getAllByRole('link')
    expect(links.map((l) => l.getAttribute('aria-label'))).toEqual(['Open https://example.com/spec', 'Go to page 2'])
    act(() => { links[1].click() })
    expect(go).toHaveBeenCalledWith(1)
  })

  it('hands the engine the addresses it refuses apart from the ones it checked', async () => {
    // What the rule above rests on: an unchecked address has no `url`.
    const annots = await (await doc.getPage(1)).getAnnotations({ intent: 'display' }) as Array<{ url?: string; unsafeUrl?: string }>
    expect(annots.map((a) => a.url)).toEqual(['https://example.com/spec', undefined, undefined, undefined])
    expect(annots[1].unsafeUrl).toBe('javascript:0')
  })

  it('gives a viewport in a page\'s own unit', async () => {
    // What the layout rests on.
    const page = await doc.getPage(2)
    expect(page.userUnit).toBe(2)
    const vp = page.getViewport({ scale: 1, rotation: 0 })
    expect([vp.width, vp.height]).toEqual([1200, 1600])
  })
})

describe('a document of the real engine', () => {
  const layouts: PageLayout[] = []
  const brought: Element[] = []
  const slot = document.createElement('div')
  document.body.append(slot)
  beforeAll(() => {
    Element.prototype.scrollIntoView = function (this: Element, how) {
      expect(how).toEqual({ block: 'center', inline: 'center' })
      brought.push(this)
    }
  })
  afterEach(() => {
    layouts.length = 0
    brought.length = 0
    vi.unstubAllGlobals()
  })

  async function open() {
    const props: PdfContentProps = {
      link: '/x.pdf', file: null, name: 'x.pdf', revision: 1, zoom: 0.5, visible: { x: 0, y: 0, w: 800, h: 3000 },
      gesturing: false, turns: 0, findOpen: true, onCloseFind: () => {}, findSlot: slot, prompt: async () => null,
      onLayout: (l) => { layouts.push(l) }, onReady: () => {}, onProblem: () => {}, scrollToPage: () => {},
    }
    render(createElement(PdfContent as ComponentType<PdfContentProps>, props))
    const field = await screen.findByRole('searchbox', { name: 'Find in the PDF' })
    await waitFor(() => expect(document.querySelector('[data-viewer-text]')?.textContent).toContain('Winter'))
    return (value: string) => fireEvent.change(field, { target: { value } })
  }

  it('lays each page out at its own size, its own unit applied', async () => {
    await open()
    await waitFor(() => expect(layouts[layouts.length - 1].pageSize(1).w).toBeCloseTo(1200 * (96 / 72)))
    const l = layouts[layouts.length - 1]
    expect(l.pageSize(1).h).toBeCloseTo(1600 * (96 / 72))
    expect(l.pageSize(0).w).toBeCloseTo(800)
    const el = document.querySelector<HTMLElement>('[data-page="2"]')!
    expect(Number.parseFloat(el.style.width)).toBeCloseTo(1600 * 0.5)
  })

  it('paints each match on the words it is, brings the current one into view, and takes its paint away', async () => {
    class Painted { ranges: Range[]; constructor(...r: Range[]) { this.ranges = r } }
    const painted = new Map<string, Painted>()
    vi.stubGlobal('Highlight', Painted)
    vi.stubGlobal('CSS', { highlights: { set: (k: string, v: Painted) => painted.set(k, v), delete: (k: string) => painted.delete(k) } })
    const find = await open()
    find('PLAN')
    await screen.findByText('1 / 3')
    const words = (name: string) => (painted.get(name)?.ranges ?? []).map((r) => r.toString())
    await waitFor(() => expect(words('viewer-find-current')).toEqual(['plan']))
    expect(words('viewer-find')).toEqual(['plan', 'plan'])
    const current = painted.get('viewer-find-current')!.ranges[0]
    expect(current.startContainer.textContent).toBe(WORDS)
    expect(current.startOffset).toBe(WORDS.indexOf('plan'))
    expect(brought.map((el) => el.textContent)).toEqual([WORDS])
    fireEvent.click(screen.getByRole('button', { name: 'Previous match' }))
    await screen.findByText('3 / 3')
    const last = painted.get('viewer-find-current')!.ranges[0]
    expect(last.startOffset).toBe('A second plan, the last plan'.lastIndexOf('plan'))
    expect(brought[brought.length - 1].textContent).toBe('A second plan, the last plan')
    // A match across markup that is text, and none.
    find('plan</b> <img')
    await screen.findByText('1 / 1')
    expect(words('viewer-find-current')).toEqual(['plan</b> <img'])
    find('lighthouse')
    await screen.findByText('0 / 0')
    expect(words('viewer-find').concat(words('viewer-find-current'))).toEqual([])
    // Find closed: nothing of it stays on the page.
    find('plan')
    await screen.findByText('1 / 3')
    expect(painted.size).toBe(2)
    cleanup()
    expect(painted.size).toBe(0)
  })

  it('marks the words\' own spans where a browser paints no ranges', async () => {
    const find = await open()
    find('second')
    await screen.findByText('1 / 1')
    await waitFor(() => expect(document.querySelector('.viewer-find-mark-current')?.textContent).toBe('A second plan, the last plan'))
    expect(document.querySelectorAll('.viewer-find-mark')).toHaveLength(0)
    find('lighthouse')
    await waitFor(() => expect(document.querySelector('.viewer-find-mark-current')).toBeNull())
  })
})

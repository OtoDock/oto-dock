// The viewer as a place uses it, under StrictMode: a picture by address is
// drawn as it is, a picture behind a link is asked for one byte first, then
// read and drawn as its name's type; a link that answers 404, 403 or a size
// past the limit says so in a sentence; a PDF reaches its half with the
// link and a revision, which a reload moves only when the file changed; a
// PDF's password asked again from the sentence; the toolbar's labels.
import { StrictMode, useEffect } from 'react'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PdfContentProps } from '@/components/viewer/pdfTypes'

const pdfCalls: PdfContentProps[] = []
const laidOut = new Set<string>()
let firstLayout = new PageLayout(1, { w: 800, h: 1000 })
let mounts = 0
let holdLayout = false
let pdfProblem: PdfContentProps['onProblem'] extends (p: infer P) => void ? P | null : never = null
vi.mock('@/components/viewer/PdfContent', () => ({
  default: function FakePdf(p: PdfContentProps) {
    useEffect(() => { mounts++ }, [])
    if (p.link === '/throws.pdf') throw new Error('the engine chunk did not load')
    pdfCalls.push(p)
    const key = `${p.link}|${p.revision}`
    if (!laidOut.has(key)) {
      laidOut.add(key)
      const problem = pdfProblem
      if (problem) queueMicrotask(() => p.onProblem(problem))
      else if (!holdLayout) queueMicrotask(() => { p.onLayout(firstLayout); p.onReady() })
    }
    return <div data-testid="pdf" data-revision={p.revision} data-link={p.link} />
  },
}))

import { PageLayout } from '@/components/viewer/pdfLayout'
import Viewer from '@/components/viewer/Viewer'
import { MAX_PDF_BYTES, MAX_PICTURE_BYTES } from '@/components/viewer/viewerSource'
import { MAX_SVG_BYTES } from '@/lib/media/svg'

interface Answer { status: number; total?: number; etag?: string; noRanges?: boolean }
let answers: Record<string, Answer>
let fetched: Array<{ url: string; range: string | null }>
let caches: string[]

beforeEach(() => {
  pdfCalls.length = 0
  laidOut.clear()
  firstLayout = new PageLayout(1, { w: 800, h: 1000 })
  mounts = 0
  holdLayout = false
  pdfProblem = null
  fetched = []
  caches = []
  answers = {}
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const range = new Headers(init?.headers).get('Range')
    fetched.push({ url, range })
    caches.push(`${range ? 'a byte' : 'whole'} ${init?.cache}`)
    const a = answers[url] ?? { status: 404 }
    const headers = new Headers()
    if (a.total != null && range && !a.noRanges) headers.set('Content-Range', `bytes 0-0/${a.total}`)
    if (a.noRanges) headers.set('Content-Length', String(a.total))
    if (a.etag) headers.set('ETag', a.etag)
    const status = range && a.status === 200 && !a.noRanges ? 206 : a.status
    return new Response(status === 206 || status === 200 ? 'x' : '{"detail":"no"}', { status, headers })
  }))
  let n = 0
  vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: vi.fn(() => `blob:pic-${++n}`), revokeObjectURL: vi.fn() }))
})
afterEach(() => vi.unstubAllGlobals())

const mount = (ui: React.ReactElement) => render(<StrictMode>{ui}</StrictMode>)

describe('a picture', () => {
  it('by address is drawn as it is, with nothing read first', async () => {
    mount(<Viewer item={{ name: 'cat.png', kind: 'picture', src: 'https://cdn.example.com/cat.png' }} />)
    expect(await screen.findByAltText('cat.png')).toHaveAttribute('src', 'https://cdn.example.com/cat.png')
    expect(fetched).toEqual([])
  })

  it('behind a link is asked for one byte, then read and drawn as the type its name gives', async () => {
    answers['/v1/agents/a/files/plan.png?download=true'] = { status: 200, total: 2000 }
    mount(<Viewer item={{ name: 'plan.png', kind: 'picture', link: '/v1/agents/a/files/plan.png?download=true' }} />)
    const img = await screen.findByAltText('plan.png')
    expect(img.getAttribute('src')).toMatch(/^blob:pic-/)
    expect(fetched[0]).toEqual({ url: '/v1/agents/a/files/plan.png?download=true', range: 'bytes=0-0' })
    const madeCalls = vi.mocked(URL.createObjectURL).mock.calls
    const made = madeCalls[madeCalls.length - 1]?.[0] as Blob
    expect(made.type).toBe('image/png')
    // No copy the browser keeps is used unasked.
    expect(new Set(caches)).toEqual(new Set(['a byte no-store', 'whole no-cache']))
  })

  it('that is an SVG is drawn from an address of no origin, never from one of this origin', async () => {
    answers['/plan.svg'] = { status: 200, total: 2000 }
    mount(<Viewer item={{ name: 'plan.SVG', kind: 'picture', link: '/plan.svg' }} />)
    const img = await screen.findByAltText('plan.SVG')
    expect(img.getAttribute('src')).toBe('data:image/svg+xml;base64,eA==')
    expect(URL.createObjectURL).not.toHaveBeenCalled()
  })

  it('that is an SVG past its own limit is too large, and is not read', async () => {
    answers['/plan.svg'] = { status: 200, total: MAX_SVG_BYTES + 1 }
    mount(<Viewer item={{ name: 'plan.svg', kind: 'picture', link: '/plan.svg' }} />)
    expect(await screen.findByText('This file is too large to show here.')).toBeInTheDocument()
    expect(fetched.filter((f) => !f.range)).toEqual([])
  })

  it('that is an SVG past its limit by its bytes alone is too large too', async () => {
    answers['/plan.svg'] = { status: 200 }
    vi.spyOn(Response.prototype, 'blob').mockResolvedValue({ size: MAX_SVG_BYTES + 1 } as Blob)
    mount(<Viewer item={{ name: 'plan.svg', kind: 'picture', link: '/plan.svg' }} />)
    expect(await screen.findByText('This file is too large to show here.')).toBeInTheDocument()
    vi.restoreAllMocks()
  })

  it.each(['https://other.example/a.png', '//other.example/a.png', 'data:image/png;base64,AA', 'javascript:0', `blob:${window.location.origin}/x`])(
    'behind %s is not read: the viewer reads this install\'s links only', async (link) => {
      for (const item of [{ name: 'a.png', kind: 'picture', link }, { name: 'a.pdf', kind: 'pdf', link }] as const) {
        const r = mount(<Viewer item={item} />)
        expect(await screen.findByText('The file could not be read.')).toBeInTheDocument()
        r.unmount()
      }
      expect(fetched).toEqual([])
      expect(pdfCalls).toEqual([])
    })

  it('says it is gone, or not for this person, in one sentence', async () => {
    const onGone = vi.fn()
    const r = mount(<Viewer item={{ name: 'a.png', kind: 'picture', link: '/gone' }} onGone={onGone} />)
    expect(await screen.findByText('This file is no longer there.')).toBeInTheDocument()
    expect(onGone).toHaveBeenCalled()
    r.unmount()
    answers['/hidden'] = { status: 403 }
    mount(<Viewer item={{ name: 'a.png', kind: 'picture', link: '/hidden' }} />)
    expect(await screen.findByText('You cannot open this file.')).toBeInTheDocument()
  })

  it.each([['a.png', 'picture'], ['a.pdf', 'pdf']] as const)('that the server says is too large says so, with no Retry (%s)', async (name, kind) => {
    answers['/heavy'] = { status: 413 }
    mount(<Viewer item={{ name, kind, link: '/heavy' }} onDownload={() => {}} />)
    expect(await screen.findByText('This file is too large to show here.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Download' })).toBeInTheDocument()
  })

  it('says a picture past the limit is too large, before reading it, with Download', async () => {
    answers['/big'] = { status: 200, total: MAX_PICTURE_BYTES + 1 }
    const onDownload = vi.fn()
    mount(<Viewer item={{ name: 'big.jpg', kind: 'picture', link: '/big' }} onDownload={onDownload} />)
    expect(await screen.findByText('This file is too large to show here.')).toBeInTheDocument()
    expect(fetched.filter((f) => !f.range)).toEqual([])
    fireEvent.click(screen.getByRole('button', { name: 'Download' }))
    expect(onDownload).toHaveBeenCalled()
  })

  it('says a picture the browser cannot draw is not shown here, a broken one that it could not be shown', async () => {
    const r = mount(<Viewer item={{ name: 'scan.tiff', kind: 'picture', src: 'data:image/tiff;base64,AA' }} />)
    fireEvent.error(await screen.findByAltText('scan.tiff'))
    expect(await screen.findByText('This picture cannot be shown here.')).toBeInTheDocument()
    r.unmount()
    mount(<Viewer item={{ name: 'x.png', kind: 'picture', src: 'data:image/png;base64,AA' }} />)
    fireEvent.error(await screen.findByAltText('x.png'))
    expect(await screen.findByText('This picture could not be shown.')).toBeInTheDocument()
  })

  it('has the toolbar once it is drawn, and no page or find for a picture', async () => {
    mount(<Viewer item={{ name: 'cat.png', kind: 'picture', src: 'data:image/png;base64,AA' }} />)
    const img = await screen.findByAltText('cat.png')
    expect(screen.queryByRole('toolbar')).toBeNull()
    Object.defineProperty(img, 'naturalWidth', { value: 40 })
    Object.defineProperty(img, 'naturalHeight', { value: 30 })
    fireEvent.load(img)
    expect(screen.getByRole('button', { name: 'Zoom 100 percent. Fit to the width' })).toBeInTheDocument()
    for (const name of ['Zoom out', 'Zoom in', 'Fit to the width', 'Fit to the page', 'Turn a quarter']) {
      expect(screen.getByRole('button', { name })).toBeInTheDocument()
    }
    expect(screen.queryByRole('button', { name: 'Find in the PDF' })).toBeNull()
  })
})

describe('a PDF', () => {
  it('reaches its half with the link, and a reload reads it again only when it changed', async () => {
    answers['/doc.pdf'] = { status: 200, total: 5000, etag: '"v1"' }
    const r = mount(<Viewer item={{ name: 'doc.pdf', kind: 'pdf', link: '/doc.pdf' }} reloadKey={0} />)
    const pdf = await screen.findByTestId('pdf')
    expect(pdf.dataset.link).toBe('/doc.pdf')
    expect(pdf.dataset.revision).toBe('1')
    expect(await screen.findByRole('button', { name: 'Find in the PDF' })).toBeInTheDocument()
    expect(await screen.findByRole('button', { name: /Page 1 of 1/ })).toBeInTheDocument()

    const probes = () => fetched.filter((f) => f.range).length
    const before = probes()
    const mounted = mounts
    r.rerender(<StrictMode><Viewer item={{ name: 'doc.pdf', kind: 'pdf', link: '/doc.pdf' }} reloadKey={1} /></StrictMode>)
    await waitFor(() => expect(probes()).toBeGreaterThan(before))
    await act(async () => { await Promise.resolve() })
    expect(screen.getByTestId('pdf').dataset.revision).toBe('1')
    // The pages stayed on show while the reload asked: nothing mounted again.
    expect(mounts).toBe(mounted)

    answers['/doc.pdf'] = { status: 200, total: 5000, etag: '"v2"' }
    r.rerender(<StrictMode><Viewer item={{ name: 'doc.pdf', kind: 'pdf', link: '/doc.pdf' }} reloadKey={2} /></StrictMode>)
    await waitFor(() => expect(screen.getByTestId('pdf').dataset.revision).toBe('2'))
  })

  const shown = () => pdfCalls[pdfCalls.length - 1]
  const mark = (validator: string, size = 5000) => ({ size, validator })

  it.each([
    ['the file its first byte named', { total: 5000, etag: '"v1"' }, { size: 5000, validator: '"v1"' }],
    ['no file, when it names no validator', { total: 5000 }, null],
    ['no file, when it names no size', { etag: '"v1"' }, null],
    ['no file, when the link answers in no parts', { total: 5000, etag: '"v1"', noRanges: true }, null],
  ])('is read in ranges of %s', async (_n, answer, file) => {
    answers['/doc.pdf'] = { status: 200, ...answer }
    mount(<Viewer item={{ name: 'doc.pdf', kind: 'pdf', link: '/doc.pdf' }} />)
    await screen.findByTestId('pdf')
    expect(shown().file).toEqual(file)
  })

  it('that is a short-lived copy is never read in ranges', async () => {
    answers['/copy.pdf'] = { status: 200, total: 5000, etag: '"v1"' }
    mount(<Viewer item={{ name: 'copy.pdf', kind: 'pdf', link: '/copy.pdf', whole: true }} />)
    await screen.findByTestId('pdf')
    expect(shown().file).toBeNull()
  })

  it('that changed under its ranges is read again with no word, and whole when it keeps changing', async () => {
    answers['/doc.pdf'] = { status: 200, total: 5000, etag: '"v1"' }
    const at = (reloadKey: number) => <StrictMode><Viewer item={{ name: 'doc.pdf', kind: 'pdf', link: '/doc.pdf' }} reloadKey={reloadKey} /></StrictMode>
    const r = render(at(0))
    await screen.findByRole('button', { name: /Page 1 of 1/ })
    expect(shown()).toMatchObject({ revision: 1, file: mark('"v1"') })
    const mounted = mounts
    const changes = async (etag: string, revision: number, file: object | null) => {
      answers['/doc.pdf'] = { status: 200, total: 5000, etag }
      act(() => { shown().onProblem('changed') })
      await waitFor(() => expect(shown().revision).toBe(revision))
      expect(shown().file).toEqual(file)
    }
    await changes('"v2"', 2, mark('"v2"'))
    await changes('"v3"', 3, null)
    // Also where something between says it changed when it did not.
    await changes('"v3"', 4, null)
    expect(screen.queryByRole('alert')).toBeNull()
    expect(mounts).toBe(mounted)
    // The host's own reload, of a file that changed for good.
    answers['/doc.pdf'] = { status: 200, total: 6000, etag: '"v4"' }
    r.rerender(at(1))
    await waitFor(() => expect(shown().revision).toBe(5))
    expect(shown().file).toEqual(mark('"v4"', 6000))
    await changes('"v5"', 6, mark('"v5"'))
  })

  it('that is given another link is opened as itself, once its own first byte answered', async () => {
    answers['/a.pdf'] = { status: 200, total: 5000, etag: '"a"' }
    answers['/b.pdf'] = { status: 200, total: 700, etag: '"b"' }
    const at = (link: string, whole: boolean, reloadKey = 0) => (
      <StrictMode><Viewer item={{ name: 'doc.pdf', kind: 'pdf', link, whole }} reloadKey={reloadKey} /></StrictMode>)
    const r = render(at('/a.pdf', true))
    await screen.findByRole('button', { name: /Page 1 of 1/ })
    expect(shown()).toMatchObject({ link: '/a.pdf', revision: 1, file: null })
    const mounted = mounts
    // From a copy read whole to a file in ranges, and to another file.
    for (const [link, file, revision] of [['/b.pdf', mark('"b"', 700), 2], ['/a.pdf', mark('"a"'), 3]] as const) {
      pdfCalls.length = 0
      r.rerender(at(link, false))
      await waitFor(() => expect(shown()?.link).toBe(link))
      // No opening of one link under another one's mark, and none before its own.
      expect(new Set(pdfCalls.map((c) => `${c.link} ${c.revision}`)).size).toBeLessThanOrEqual(2)
      for (const c of pdfCalls.filter((x) => x.link === link)) expect(c).toMatchObject({ file, revision })
      for (const c of pdfCalls.filter((x) => x.link !== link)) expect(c.revision).toBe(revision - 1)
    }
    expect(mounts).toBe(mounted)
    // Its first change is its first.
    answers['/a.pdf'] = { status: 200, total: 5000, etag: '"a2"' }
    act(() => { shown().onProblem('changed') })
    await waitFor(() => expect(shown()).toMatchObject({ revision: 4, file: mark('"a2"') }))
  })

  const given = (link: string, onGone?: () => void, reloadKey = 0) => (
    <StrictMode><Viewer item={{ name: 'doc.pdf', kind: 'pdf', link }} onGone={onGone} reloadKey={reloadKey} /></StrictMode>)

  it('opens no other link again when the first byte of its own failed and a person tries again', async () => {
    answers['/a.pdf'] = { status: 200, total: 5000, etag: '"a"' }
    answers['/b.pdf'] = { status: 500 }
    const onGone = vi.fn()
    const r = render(given('/a.pdf', onGone))
    await screen.findByRole('button', { name: /Page 1 of 1/ })
    const last = shown()
    r.rerender(given('/b.pdf', onGone))
    const retry = await screen.findByRole('button', { name: 'Try again' })
    expect(screen.queryByTestId('pdf')).toBeNull()
    pdfCalls.length = 0
    answers['/b.pdf'] = { status: 500 }
    fireEvent.click(retry)
    // Its own first byte is asked, and nothing is on show meanwhile.
    expect(screen.getByText('Opening…')).toBeInTheDocument()
    expect(screen.queryByTestId('pdf')).toBeNull()
    expect(await screen.findByRole('button', { name: 'Try again' })).toBeInTheDocument()
    expect(pdfCalls).toEqual([])
    // What the last link answers by then is not this one's.
    act(() => { last.onProblem('gone') })
    expect(onGone).not.toHaveBeenCalled()
    expect(screen.getByRole('alert').textContent).toBe('The file could not be read.')
    // And it opens as itself once its first byte answers.
    answers['/b.pdf'] = { status: 200, total: 700, etag: '"b"' }
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(shown()).toMatchObject({ link: '/b.pdf', file: mark('"b"', 700) }))
    expect(new Set(pdfCalls.map((c) => c.link))).toEqual(new Set(['/b.pdf']))
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('is shown again when the viewer is given its link back after another one failed', async () => {
    answers['/a.pdf'] = { status: 200, total: 5000, etag: '"a"' }
    answers['/b.pdf'] = { status: 500 }
    const r = render(given('/a.pdf'))
    await screen.findByRole('button', { name: /Page 1 of 1/ })
    r.rerender(given('/b.pdf'))
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }))
    await screen.findByRole('button', { name: 'Try again' })
    r.rerender(given('/a.pdf'))
    await waitFor(() => expect(screen.getByTestId('pdf')).toHaveAttribute('data-link', '/a.pdf'))
    expect(shown().file).toEqual(mark('"a"'))
  })

  it.each(['changed', 'gone', 'denied', 'unread', 'brokenPdf'] as const)('takes no problem of the last link\'s document while its own first byte is asked (%s)', async (problem) => {
    answers['/a.pdf'] = { status: 200, total: 5000, etag: '"a"' }
    answers['/b.pdf'] = { status: 200, total: 700, etag: '"b"' }
    const onGone = vi.fn()
    const r = render(given('/a.pdf', onGone))
    await screen.findByRole('button', { name: /Page 1 of 1/ })
    const mounted = mounts
    const real = globalThis.fetch
    let open: () => void = () => {}
    const held = new Promise<void>((res) => { open = res })
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
      if (url === '/b.pdf') await held
      return real(url, init)
    }))
    r.rerender(given('/b.pdf', onGone))
    await act(async () => { await Promise.resolve() })
    // The last pages stay, as at a reload, and are its own in nothing.
    const last = shown()
    expect(last.link).toBe('/a.pdf')
    act(() => { last.onProblem(problem) })
    expect(screen.queryByRole('alert')).toBeNull()
    expect(onGone).not.toHaveBeenCalled()
    open()
    await waitFor(() => expect(shown()).toMatchObject({ link: '/b.pdf', file: mark('"b"', 700) }))
    // Told late, it is still not its own.
    act(() => { last.onProblem(problem) })
    expect(screen.queryByRole('alert')).toBeNull()
    // Its first change is its first: read in ranges again.
    answers['/b.pdf'] = { status: 200, total: 800, etag: '"b2"' }
    act(() => { shown().onProblem('changed') })
    await waitFor(() => expect(shown()).toMatchObject({ link: '/b.pdf', file: mark('"b2"', 800) }))
    expect(onGone).not.toHaveBeenCalled()
    expect(mounts).toBe(mounted)
  })

  it('that changed under its ranges and is gone by then says so', async () => {
    answers['/doc.pdf'] = { status: 200, total: 5000, etag: '"v1"' }
    const onGone = vi.fn()
    mount(<Viewer item={{ name: 'doc.pdf', kind: 'pdf', link: '/doc.pdf' }} onGone={onGone} />)
    await screen.findByRole('button', { name: /Page 1 of 1/ })
    delete answers['/doc.pdf']
    act(() => { shown().onProblem('changed') })
    expect(await screen.findByText('This file is no longer there.')).toBeInTheDocument()
    expect(onGone).toHaveBeenCalledTimes(1)
  })

  it.each([['denied', 'You cannot open this file.', false], ['unread', 'The file could not be read.', true]] as const)(
    'says what a part of it answers later (%s), and a retry opens it again', async (problem, sentence, again) => {
      answers['/doc.pdf'] = { status: 200, total: 5000, etag: '"v1"' }
      mount(<Viewer item={{ name: 'doc.pdf', kind: 'pdf', link: '/doc.pdf' }} />)
      await screen.findByRole('button', { name: /Page 1 of 1/ })
      act(() => { shown().onProblem(problem) })
      expect(await screen.findByText(sentence)).toBeInTheDocument()
      const retry = screen.queryByRole('button', { name: 'Try again' })
      expect(!!retry).toBe(again)
      if (!retry) return
      fireEvent.click(retry)
      await waitFor(() => expect(shown()).toMatchObject({ revision: 2, file: mark('"v1"') }))
      expect(screen.queryByText(sentence)).toBeNull()
    })

  it('stays on the page it shows when the size of one above it is learned, and jumps to a page', async () => {
    answers['/long.pdf'] = { status: 200, total: 100 }
    firstLayout = new PageLayout(50, { w: 800, h: 1000 })
    mount(<Viewer item={{ name: 'long.pdf', kind: 'pdf', link: '/long.pdf' }} />)
    await screen.findByRole('button', { name: /^Page 1 of 50/ })
    const view = screen.getByRole('region', { name: 'long.pdf' })
    act(() => { fireEvent.click(screen.getByRole('button', { name: /^Page 1 of 50/ })) })
    fireEvent.change(screen.getByRole('textbox', { name: 'Go to page, 1 to 50' }), { target: { value: '11' } })
    act(() => { fireEvent.submit(screen.getByRole('textbox', { name: 'Go to page, 1 to 50' }).closest('form')!) })
    expect(view.scrollTop).toBe(10 * 1010 - 12)
    view.scrollTop = 10 * 1010 + 300
    const learned = new PageLayout(50, { w: 800, h: 1000 }, new Map([[4, { w: 800, h: 1400 }]]))
    act(() => { pdfCalls[pdfCalls.length - 1]!.onLayout(learned) })
    expect(view.scrollTop).toBe(10 * 1010 + 400 + 300)
  })

  it('goes to the top of the page in view with a fit to the page', async () => {
    answers['/long.pdf'] = { status: 200, total: 100 }
    firstLayout = new PageLayout(50, { w: 800, h: 1000 })
    mount(<Viewer item={{ name: 'long.pdf', kind: 'pdf', link: '/long.pdf' }} />)
    await screen.findByRole('button', { name: /^Page 1 of 50/ })
    const view = screen.getByRole('region', { name: 'long.pdf' })
    view.scrollTop = 10 * 1010 + 300
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Fit to the page' })) })
    // Shown going there: nothing is laid out in jsdom, so the page's own place is the whole way.
    expect(view.querySelector<HTMLElement>('.relative.shrink-0')!.style.transform).toContain(`${12 - 10 * 1010}px) scale(1)`)
  })

  it('asks for the password again from its sentence', async () => {
    answers['/locked.pdf'] = { status: 200, total: 100, etag: '"a"' }
    pdfProblem = 'needsPassword'
    mount(<Viewer item={{ name: 'locked.pdf', kind: 'pdf', link: '/locked.pdf' }} />)
    expect(await screen.findByText('This PDF needs its password.')).toBeInTheDocument()
    pdfProblem = null
    const before = pdfCalls[pdfCalls.length - 1]!.revision
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Enter the password' })) })
    await waitFor(() => expect(pdfCalls[pdfCalls.length - 1]!.revision).toBeGreaterThan(before))
  })

  it('says a PDF half that does not load or throws in its sentence, outside the zoomed pages', async () => {
    answers['/throws.pdf'] = { status: 200, total: 100 }
    const quiet = vi.spyOn(console, 'error').mockImplementation(() => {})
    mount(<Viewer item={{ name: 'x.pdf', kind: 'pdf', link: '/throws.pdf' }} onDownload={() => {}} />)
    const said = await screen.findByText('The viewer could not start. Reload the page.')
    expect(said.closest('[role=region]')).toBeNull()
    expect(screen.getByRole('button', { name: 'Download' })).toBeInTheDocument()
    expect(screen.queryByText(/The PDF viewer/)).toBeNull()
    quiet.mockRestore()
  })

  it('has no toolbar before it opened', async () => {
    answers['/slow.pdf'] = { status: 200, total: 100 }
    holdLayout = true
    mount(<Viewer item={{ name: 'slow.pdf', kind: 'pdf', link: '/slow.pdf' }} />)
    await screen.findByTestId('pdf')
    expect(screen.getByText('Opening…')).toBeInTheDocument()
    expect(screen.queryByRole('toolbar')).toBeNull()
    act(() => { const p = pdfCalls[pdfCalls.length - 1]!; p.onLayout(firstLayout); p.onReady() })
    expect(screen.getByRole('toolbar')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Zoom \d+ percent\. Fit to the page$/ })).toBeInTheDocument()
    // In a viewer under 27 rem the two fits are the zoom's own press.
    expect(document.querySelector('[data-viewer]')).toHaveClass('@container')
    const narrow = (b: HTMLElement) => b.className.includes('@max-[27rem]:hidden')
    const hidden = screen.getAllByRole('button').filter(narrow).map((b) => b.getAttribute('aria-label'))
    expect(hidden).toEqual(['Fit to the width', 'Fit to the page'])
  })

  it('past the limit is too large, before anything of it is read', async () => {
    answers['/big.pdf'] = { status: 200, total: MAX_PDF_BYTES + 1 }
    mount(<Viewer item={{ name: 'big.pdf', kind: 'pdf', link: '/big.pdf' }} onDownload={() => {}} />)
    expect(await screen.findByText('This file is too large to show here.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Download' })).toBeInTheDocument()
    expect(pdfCalls).toEqual([])
    expect(fetched.filter((f) => !f.range)).toEqual([])
  })

  it('at the limit is opened', async () => {
    answers['/edge.pdf'] = { status: 200, total: MAX_PDF_BYTES }
    mount(<Viewer item={{ name: 'edge.pdf', kind: 'pdf', link: '/edge.pdf' }} />)
    expect(await screen.findByTestId('pdf')).toBeInTheDocument()
  })

  it('keeps room at its ends for the bars over it, and its view still when the find bar opens', async () => {
    answers['/doc.pdf'] = { status: 200, total: 100 }
    mount(<Viewer item={{ name: 'doc.pdf', kind: 'pdf', link: '/doc.pdf' }} />)
    const button = await screen.findByRole('button', { name: 'Find in the PDF' })
    const view = screen.getByRole('region', { name: 'doc.pdf' })
    const room = () => (view.firstElementChild as HTMLElement).style
    expect(room().paddingTop).toBe('12px')
    expect(Number.parseInt(room().paddingBottom, 10)).toBeGreaterThanOrEqual(76)
    view.scrollTop = 300
    act(() => { fireEvent.click(button) })
    const opened = Number.parseInt(room().paddingTop, 10)
    expect(opened).toBeGreaterThanOrEqual(60)
    expect(view.scrollTop).toBe(300 + opened - 12)
  })

  it('says a broken PDF could not be opened, with Download', async () => {
    answers['/bad.pdf'] = { status: 200, total: 100 }
    pdfProblem = 'brokenPdf'
    mount(<Viewer item={{ name: 'bad.pdf', kind: 'pdf', link: '/bad.pdf' }} onDownload={() => {}} />)
    expect(await screen.findByText('This file could not be opened as a PDF.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Download' })).toBeInTheDocument()
  })
})

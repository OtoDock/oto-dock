// Print in the viewer: a PDF on a computer whose browser shows a PDF by
// itself, never on a phone, in an app or for a picture. The press opens a tab
// with no opener, the bytes are the open document's, the tab is a PDF and
// nothing else, and a tab that does not open, bytes that do not come and a
// tab the person closed are each handled.
import { useEffect, useRef } from 'react'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PdfContentProps } from '@/components/viewer/pdfTypes'

let pdf: PdfContentProps | null = null
let read: () => Promise<Uint8Array> = async () => new Uint8Array()
vi.mock('@/components/viewer/PdfContent', () => ({
  default: function FakePdf(p: PdfContentProps) {
    pdf = p
    const { onBytes } = p
    const first = useRef(p)
    useEffect(() => { first.current.onLayout(new PageLayout(1, { w: 800, h: 1000 })); first.current.onReady() }, [])
    useEffect(() => { onBytes?.(() => read()); return () => onBytes?.(null) }, [onBytes])
    return <div data-testid="pdf" />
  },
}))
let shell = false
vi.mock('@/lib/nativeBridge', async (original) => ({
  ...(await original<typeof import('@/lib/nativeBridge')>()), inAppShell: () => shell,
}))
import { PageLayout } from '@/components/viewer/pdfLayout'
import Viewer from '@/components/viewer/Viewer'
import { findAlertDialog, renderWithDialogs } from '../dialogsHarness'

interface Tab {
  opener: unknown
  closed: boolean
  close: () => void
  document: { title: string; body: { textContent: string } }
  location: { href: string; replace: (url: string) => void }
}
let tab: Tab
let made: Blob[] = []
let revoked: string[] = []
let opened: unknown[][] = []

function machine({ fine = true, shows = true as boolean | undefined } = {}) {
  vi.stubGlobal('matchMedia', (q: string) => ({ matches: q.includes('fine') ? fine : q.includes('coarse') ? !fine : false, media: q, addEventListener() {}, removeEventListener() {} }))
  Object.defineProperty(navigator, 'pdfViewerEnabled', { configurable: true, value: shows })
}

beforeEach(() => {
  shell = false
  pdf = null
  made = []
  revoked = []
  opened = []
  read = async () => new Uint8Array([37, 80, 68, 70])
  machine()
  tab = {
    opener: window, closed: false, close() { this.closed = true },
    document: { title: '', body: { textContent: '' } },
    location: { href: 'about:blank', replace(url: string) { this.href = url } },
  }
  vi.spyOn(window, 'open').mockImplementation((...a: unknown[]) => { opened.push(a); return tab as never })
  vi.stubGlobal('fetch', vi.fn(async () => new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100' } })))
  vi.stubGlobal('URL', Object.assign(URL, {
    createObjectURL: vi.fn((b: Blob) => { made.push(b); return `blob:made-${made.length}` }),
    revokeObjectURL: vi.fn((u: string) => { revoked.push(u) }),
  }))
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

const show = async (name = 'plan.pdf', kind: 'pdf' | 'picture' = 'pdf') => {
  const r = renderWithDialogs(<Viewer item={{ name, kind, link: `/v1/media/${name}` }} />)
  if (kind === 'pdf') await screen.findByTestId('pdf')
  return r
}
const button = () => screen.queryByRole('button', { name: 'Print' })
const press = () => act(async () => { fireEvent.click(button()!); await Promise.resolve() })

describe('the print button', () => {
  it('is there for a PDF on a computer whose browser shows one', async () => {
    await show()
    await waitFor(() => expect(button()).not.toBeNull())
    expect(button()).toHaveAttribute('title', 'Print. Opens the PDF in a new tab.')
  })

  it.each([
    ['on a touch screen', { fine: false }, false],
    ['in an app', {}, true],
    ['in a browser that shows no PDF', { shows: false }, false],
    ['in a browser that does not say', { shows: undefined }, false],
  ])('is not there %s', async (_n, m, app) => {
    machine(m)
    if (_n.includes('does not say')) Object.defineProperty(navigator, 'pdfViewerEnabled', { configurable: true, value: undefined })
    shell = app
    await show()
    await screen.findByRole('button', { name: 'Find in the PDF' })
    expect(button()).toBeNull()
    expect(pdf!.onBytes).toBeUndefined()
  })

  it('is not there for a picture, nor before the PDF is open, nor once it is closed', async () => {
    const picture = await show('a.png', 'picture')
    expect(button()).toBeNull()
    picture.unmount()
    await show()
    await waitFor(() => expect(button()).not.toBeNull())
    act(() => pdf!.onBytes!(null))
    expect(button()).toBeNull()
  })
})

describe('a print', () => {
  it('opens a tab from the press itself, with no opener, and shows the open PDF there as a PDF', async () => {
    let give: (b: Uint8Array) => void = () => {}
    read = () => new Promise((r) => { give = r })
    await show()
    await waitFor(() => expect(button()).not.toBeNull())
    fireEvent.click(button()!)
    // Before anything was read: a tab opened later is a pop-up.
    expect(opened).toEqual([['', '_blank']])
    expect(tab.opener).toBeNull()
    expect(tab.document.body.textContent).toBe('Opening…')
    expect(made).toHaveLength(0)
    await act(async () => { give(new Uint8Array([37, 80, 68, 70, 45])) })
    expect(made).toHaveLength(1)
    expect(made[0].type).toBe('application/pdf')
    expect(made[0].size).toBe(5)
    expect(tab.location.href).toBe('blob:made-1')
    expect(screen.queryByRole('alertdialog')).toBeNull()
  })

  it('takes nothing from the network but what the engine reads', async () => {
    await show()
    await waitFor(() => expect(button()).not.toBeNull())
    const calls = vi.mocked(fetch).mock.calls.length
    await press()
    expect(vi.mocked(fetch).mock.calls.length).toBe(calls)
  })

  it('says so when the browser opens no tab, and reads nothing', async () => {
    vi.mocked(window.open).mockReturnValue(null)
    const reads = vi.fn(async () => new Uint8Array())
    read = reads
    await show()
    await waitFor(() => expect(button()).not.toBeNull())
    await press()
    expect(await findAlertDialog('Not printed')).toHaveAccessibleDescription('The browser did not open a tab. Allow pop-ups here to print.')
    expect(reads).not.toHaveBeenCalled()
    expect(made).toHaveLength(0)
  })

  it('closes its tab and says so when the bytes do not come', async () => {
    read = async () => { throw new Error('closed') }
    await show()
    await waitFor(() => expect(button()).not.toBeNull())
    await press()
    expect(await findAlertDialog('Not printed')).toHaveAccessibleDescription('The PDF could not be opened for printing.')
    expect(tab.closed).toBe(true)
    expect(made).toHaveLength(0)
  })

  it.each([
    ['closed', () => { tab.closed = true }],
    ['took to another page', () => { tab.location.href = 'https://example.com/' }],
    ['took to another site', () => { Object.defineProperty(tab, 'location', { get: () => { throw new DOMException('denied', 'SecurityError') } }) }],
  ])('leaves a tab the person %s meanwhile', async (_n, meanwhile) => {
    let give: (b: Uint8Array) => void = () => {}
    read = () => new Promise((r) => { give = r })
    await show()
    await waitFor(() => expect(button()).not.toBeNull())
    fireEvent.click(button()!)
    meanwhile()
    await act(async () => { give(new Uint8Array([1])) })
    expect(made).toHaveLength(0)
    expect(screen.queryByRole('alertdialog')).toBeNull()
  })

  it('keeps the tab\'s address for ten minutes, then gives the memory back', async () => {
    await show()
    await waitFor(() => expect(button()).not.toBeNull())
    vi.useFakeTimers()
    await press()
    expect(tab.location.href).toBe('blob:made-1')
    act(() => { vi.advanceTimersByTime(9 * 60_000) })
    expect(revoked).toEqual([])
    act(() => { vi.advanceTimersByTime(2 * 60_000) })
    expect(revoked).toEqual(['blob:made-1'])
  })
})

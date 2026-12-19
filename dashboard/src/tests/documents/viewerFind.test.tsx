// Find in a PDF (PdfContent's find bar): while the text is read the bar says
// so, and a word typed meanwhile is found once it is read; the count says
// where the person is, and that there are more matches than it lists; a PDF
// with no text says it; Enter steps through the matches. Where a match is
// painted is viewerRealEngine.test.tsx's (the real text layer).
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

let textReady: Promise<void> = Promise.resolve()
let pages: string[][] = []
const makeDoc = () => ({
  numPages: pages.length,
  getPage: vi.fn(async (n: number) => ({
    rotate: 0,
    getViewport: () => ({ width: 600, height: 800 }),
    getTextContent: async () => { await textReady; return { items: pages[n - 1].map((str) => ({ str, hasEOL: true })) } },
  })),
})
let doc = makeDoc()
vi.mock('@/components/viewer/pdfEngine', () => ({
  openPdf: vi.fn(async () => ({ doc, password: undefined, ended: new Promise<never>(() => {}), close: async () => {} })),
  PdfOpenError: class extends Error {},
}))
vi.mock('@/components/viewer/PdfPage', () => ({ default: () => null }))

import PdfContent from '@/components/viewer/PdfContent'
import { MAX_MATCHES } from '@/components/viewer/pdfFind'

const HARBOUR = [['The winter plan', 'of the harbour'], ['Harbour fees', 'and the harbour master']]

beforeEach(() => { textReady = Promise.resolve() })

async function bar(text: string[][]) {
  pages = text
  doc = makeDoc()
  const slot = document.createElement('div')
  document.body.appendChild(slot)
  const at = (link: string) => (
    <PdfContent link={link} file={null} name="x.pdf" revision={1} zoom={1} visible={{ x: 0, y: 0, w: 600, h: 800 }}
      gesturing={false} turns={0} findOpen onCloseFind={() => {}} findSlot={slot} prompt={async () => null}
      onLayout={() => {}} onReady={() => {}} onProblem={() => {}} scrollToPage={() => {}} />
  )
  const r = render(at('/x.pdf'))
  const field = await screen.findByRole('searchbox', { name: 'Find in the PDF' })
  return { field, find: (value: string) => fireEvent.change(field, { target: { value } }), again: (link: string) => r.rerender(at(link)) }
}

describe('find in a PDF', () => {
  it('says that the text is being read, finds a word typed before it was, and steps through the matches', async () => {
    let releaseText: () => void = () => {}
    textReady = new Promise<void>((r) => { releaseText = r })
    const { field, find } = await bar(HARBOUR)
    expect(screen.queryByText('Reading…')).toBeNull()
    find('HARBOUR')
    expect(screen.getByText('Reading…')).toBeInTheDocument()
    expect(screen.queryByText('0 / 0')).toBeNull()
    await act(async () => { releaseText() })
    await waitFor(() => expect(screen.getByText('1 / 3')).toBeInTheDocument())
    expect(screen.queryByText('Reading…')).toBeNull()
    fireEvent.keyDown(field, { key: 'Enter' })
    expect(screen.getByText('2 / 3')).toBeInTheDocument()
    fireEvent.keyDown(field, { key: 'Enter', shiftKey: true })
    expect(screen.getByText('1 / 3')).toBeInTheDocument()
    find('lighthouse')
    expect(screen.getByText('0 / 0')).toBeInTheDocument()
  })

  it('reads another file\'s text, and says so', async () => {
    const { find, again } = await bar(HARBOUR)
    find('harbour')
    await waitFor(() => expect(screen.getByText('1 / 3')).toBeInTheDocument())
    let releaseText: () => void = () => {}
    textReady = new Promise<void>((r) => { releaseText = r })
    pages = [['One harbour']]
    doc = makeDoc()
    again('/y.pdf')
    expect(await screen.findByText('Reading…')).toBeInTheDocument()
    await act(async () => { releaseText() })
    await screen.findByText('1 / 1')
  })

  it('says when there are more matches than it lists', async () => {
    const { find } = await bar([['e'.repeat(MAX_MATCHES)], ['e']])
    find('e')
    expect(await screen.findByText(`1 / ${MAX_MATCHES}+`)).toBeInTheDocument()
    find('ee')
    expect(await screen.findByText(`1 / ${MAX_MATCHES / 2}`)).toBeInTheDocument()
  })

  it('says when a PDF holds no text', async () => {
    await bar([['  '], [], ['']])
    expect(await screen.findByText('No text to find in this PDF.')).toBeInTheDocument()
  })

  it('has one cross, its own: the field is a text field', async () => {
    const { field } = await bar(HARBOUR)
    expect(field).toHaveAttribute('type', 'text')
    expect(screen.getAllByRole('button', { name: 'Close find' })).toHaveLength(1)
  })
})

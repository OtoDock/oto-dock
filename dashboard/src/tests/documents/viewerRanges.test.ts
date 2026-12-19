// @vitest-environment node
// A PDF read in ranges is one file (pdfRanges.ts, and the REAL engine over
// it): every range asks for a part of the file the link's first byte named,
// and an answer of another file, of another part or of no part is thrown away
// and said, never handed to the engine. An answer that does not come is asked
// for once more, a refusal is said, and a close ends every range at once.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ENGINE_SETTINGS, FileRanges, pdfjs } from '@/components/viewer/pdfEngine'
import type { FileMark } from '@/components/viewer/pdfRanges'

const LINK = '/v1/media/t?download=1'

/** A two-page PDF of one edition, the second page in a range of its own. */
function pdf(edition: string): Uint8Array {
  const words = (n: number) => `BT /F1 18 Tf 60 700 Td (${edition} edition, page ${n}) Tj ET`
  const page = (content: number) => `<< /Type /Page /Parent 2 0 R /MediaBox [0 0 600 800] /Contents ${content} 0 R /Resources << /Font << /F1 6 0 R >> >> >>`
  const stream = (s: string) => `<< /Length ${s.length} >>\nstream\n${s}\nendstream`
  const far = stream('x'.repeat(1 << 21))
  const objs = [
    '<< /Type /Catalog /Pages 2 0 R >>', '<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>', page(5), page(8), stream(words(1)),
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>', far, stream(words(2)), far,
  ]
  let out = '%PDF-1.7\n'
  const offsets: number[] = []
  objs.forEach((o, i) => { offsets.push(out.length); out += `${i + 1} 0 obj\n${o}\nendobj\n` })
  const xref = out.length
  out += `xref\n0 ${objs.length + 1}\n0000000000 65535 f \n${offsets.map((o) => `${String(o).padStart(10, '0')} 00000 n \n`).join('')}`
  return new TextEncoder().encode(`${out}trailer\n<< /Size ${objs.length + 1} /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF\n`)
}
const OLD = pdf('First')
const NOW = pdf('Other')

interface Asked { range: string; ifRange: string | null; cache: RequestCache | undefined; signal: AbortSignal }
let asked: Asked[] = []
/** The file behind the link, and whether the server heeds `If-Range`. */
let there: { bytes: Uint8Array; tag: string | null; modified?: string }
let heeds = true
/** Instead of the server's own answer. */
let instead: ((range: string, n: number) => Response | Promise<Response> | null) | null = null

function answer(range: string, ifRange: string | null): Response {
  const { bytes, tag, modified } = there
  const headers: Record<string, string> = { 'Content-Type': 'application/pdf', ...(tag ? { ETag: tag } : {}), ...(modified ? { 'Last-Modified': modified } : {}) }
  if (heeds && ifRange && ifRange !== tag) return new Response(bytes as BodyInit, { status: 200, headers })
  const [b, e] = range.slice(6).split('-').map(Number)
  if (b >= bytes.length) return new Response('', { status: 416 })
  const end = Math.min(e, bytes.length - 1)
  return new Response(bytes.slice(b, end + 1) as BodyInit, { status: 206, headers: { ...headers, 'Content-Range': `bytes ${b}-${end}/${bytes.length}` } })
}

beforeEach(() => {
  asked = []
  heeds = true
  instead = null
  there = { bytes: OLD, tag: '"old"' }
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    // The engine's own fonts: none here.
    if (url !== LINK) return new Response('', { status: 404 })
    const h = new Headers(init?.headers)
    const a = { range: h.get('Range') ?? '', ifRange: h.get('If-Range'), cache: init?.cache, signal: init!.signal! }
    asked.push(a)
    a.signal.throwIfAborted()
    return (await instead?.(a.range, asked.length)) ?? answer(a.range, a.ifRange)
  }))
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const MARK: FileMark = { size: OLD.length, validator: '"old"' }

function ranges(mark = MARK) {
  const lost = vi.fn()
  const given: Array<{ begin: number; bytes: Uint8Array }> = []
  const r = new FileRanges(LINK, mark, lost)
  return { r, lost, given }
}
/** The ranges alone, without an engine: what they hand over. */
function alone(mark = MARK) {
  const it = ranges(mark)
  it.r.onDataRange = (begin: number, bytes: Uint8Array | null) => { it.given.push({ begin, bytes: bytes! }) }
  return it
}

describe('the real engine over a file read in ranges', () => {
  async function open() {
    const it = ranges()
    const hand = it.r.onDataRange.bind(it.r)
    it.r.onDataRange = (begin: number, bytes: Uint8Array | null) => { it.given.push({ begin, bytes: bytes!.slice() }); hand(begin, bytes) }
    const task = pdfjs.getDocument({ ...ENGINE_SETTINGS, range: it.r })
    const doc = await task.promise
    const text = async (n: number) => (await (await doc.getPage(n)).getTextContent()).items.map((i) => ('str' in i ? i.str : '')).join('')
    return { ...it, task, doc, text }
  }

  it('reads it, a part at a time, each asked as a part of that file and from no cache', async () => {
    const { doc, text, lost, task } = await open()
    expect(await text(1)).toBe('First edition, page 1')
    expect(asked.length).toBeLessThan(5)
    expect(await text(2)).toBe('First edition, page 2')
    expect(Buffer.compare(await doc.getData(), OLD)).toBe(0)
    expect(asked.every((a) => a.ifRange === '"old"' && a.cache === 'no-store' && /^bytes=\d+-\d+$/.test(a.range))).toBe(true)
    expect(lost).not.toHaveBeenCalled()
    await task.destroy()
  })

  it.each([['heeds If-Range', true], ['does not', false]])('never mixes two files: one that changed after its first page is said (a server that %s)', async (_n, does) => {
    heeds = does
    const { doc, text, lost, given, task } = await open()
    expect(await text(1)).toBe('First edition, page 1')
    there = { bytes: NOW, tag: '"now"' }
    void text(2).catch(() => {})
    void doc.getData().catch(() => {})
    await vi.waitFor(() => expect(lost).toHaveBeenCalled())
    expect(new Set(lost.mock.calls.flat())).toEqual(new Set(['changed']))
    expect(asked.length).toBeGreaterThan(2)
    await new Promise((r) => setTimeout(r))
    // What the engine was handed is the old file's, every byte.
    for (const { begin, bytes } of given) expect(Buffer.compare(bytes, OLD.slice(begin, begin + bytes.length))).toBe(0)
    expect(given.length).toBe(2)
    await task.destroy()
  })
})

describe('a range', () => {
  const other = (headers: Record<string, string>, status = 206, body: BodyInit = new Uint8Array(10)) => () => new Response(body, { status, headers })
  const whole = { 'Content-Range': `bytes 0-9/${OLD.length}`, ETag: '"old"' }

  it('is handed over when it is the part that was asked for', async () => {
    const { r, given, lost } = alone()
    instead = other(whole)
    r.requestDataRange(0, 10)
    await vi.waitFor(() => expect(given).toEqual([{ begin: 0, bytes: new Uint8Array(10) }]))
    expect(lost).not.toHaveBeenCalled()
  })

  it.each([
    ['of another file', other({ ...whole, ETag: '"now"' })],
    ['of no file it names', other({ 'Content-Range': whole['Content-Range'] })],
    ['of a file of another size', other({ ...whole, 'Content-Range': 'bytes 0-9/77' })],
    ['of another part', other({ ...whole, 'Content-Range': `bytes 10-19/${OLD.length}` })],
    ['of a shorter part', other({ ...whole, 'Content-Range': `bytes 0-8/${OLD.length}` })],
    ['of no part it names', other({ ETag: '"old"' })],
    ['of the whole file', other({ ETag: '"old"' }, 200)],
    ['of the whole file that names a part', other(whole, 200)],
    ['of a file that ends before it', other({}, 416)],
  ])('is thrown away when the answer is %s, and said as a change', async (_n, made) => {
    const { r, given, lost } = alone()
    instead = made
    r.requestDataRange(0, 10)
    await vi.waitFor(() => expect(lost.mock.calls).toEqual([['changed']]))
    expect(given).toEqual([])
    expect(asked).toHaveLength(1)
  })

  it.each([[200, 'changed'], [206, 'changed'], [404, 'gone'], [503, 'unread']])('reads no more of an answer it throws away (%i)', async (status, problem) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { r, lost } = alone()
    const ended = vi.fn()
    let made = 0
    instead = () => { made++; return new Response(new ReadableStream({ pull: (c) => c.enqueue(new Uint8Array(1 << 16)), cancel: ended }), { status, headers: { ETag: '"now"' } }) }
    r.requestDataRange(0, 10)
    await vi.advanceTimersByTimeAsync(1100)
    expect(lost.mock.calls).toEqual([[problem]])
    expect(ended).toHaveBeenCalledTimes(made)
  })

  it.each([[404, 'gone'], [403, 'denied'], [500, 'unread'], [501, 'unread'], [505, 'unread']])('says why a link of status %i gives nothing', async (status, problem) => {
    const { r, lost } = alone()
    instead = () => new Response('{}', { status })
    r.requestDataRange(0, 10)
    await vi.waitFor(() => expect(lost.mock.calls).toEqual([[problem]]))
    expect(asked).toHaveLength(1)
  })

  it('asks with no validator a server may not compare, and compares it itself', async () => {
    for (const [validator, headers] of [['W/"old"', { ETag: 'W/"old"' }], ['Tue, 24 Nov 2026 10:00:00 GMT', { 'Last-Modified': 'Tue, 24 Nov 2026 10:00:00 GMT' }]] as const) {
      const { r, given, lost } = alone({ size: OLD.length, validator })
      instead = other({ 'Content-Range': whole['Content-Range'], ...headers })
      r.requestDataRange(0, 10)
      await vi.waitFor(() => expect(given).toHaveLength(1))
      expect(asked[asked.length - 1].ifRange).toBeNull()
      instead = other({ 'Content-Range': whole['Content-Range'], ETag: 'W/"now"', 'Last-Modified': 'Tue, 24 Nov 2026 10:00:01 GMT' })
      r.requestDataRange(0, 10)
      await vi.waitFor(() => expect(lost.mock.calls).toEqual([['changed']]))
    }
  })

  it.each([
    ['no answer came', () => { throw new TypeError('Failed to fetch') }],
    ['it was cut off', other(whole, 206, new Uint8Array(4))],
    ['a 502 came', other({}, 502, '{}')],
    ['a 503 came', other({}, 503, '{}')],
    ['a 504 came', other({}, 504, '{}')],
  ])('is asked for once more after a second when %s, and said when it does not come again', async (_n, made) => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const { r, given, lost } = alone()
    instead = (_range, n) => (n === 1 || n >= 3 ? made() : other(whole)())
    r.requestDataRange(0, 10)
    await vi.advanceTimersByTimeAsync(900)
    expect(asked).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(200)
    expect(given).toHaveLength(1)
    expect(lost).not.toHaveBeenCalled()
    r.requestDataRange(0, 10)
    await vi.advanceTimersByTimeAsync(1100)
    expect(asked).toHaveLength(4)
    expect(lost.mock.calls).toEqual([['unread']])
    expect(given).toHaveLength(1)
  })

  it('ends at once with the document, and says nothing after it', async () => {
    const { r, given, lost } = alone()
    const open: Array<{ stop: () => void }> = []
    instead = () => new Promise<Response>((_, reject) => {
      const { signal } = asked[asked.length - 1]
      signal.addEventListener('abort', () => reject(signal.reason))
      open.push({ stop: () => {} })
    })
    r.requestDataRange(0, 10)
    r.requestDataRange(10, 20)
    await vi.waitFor(() => expect(open).toHaveLength(2))
    r.abort()
    expect(asked.map((a) => a.signal.aborted)).toEqual([true, true])
    await new Promise((res) => setTimeout(res))
    expect(given).toEqual([])
    expect(lost).not.toHaveBeenCalled()
    expect(asked).toHaveLength(2)
  })

  it('hands nothing over once the document ended, whatever came', async () => {
    const { r, given, lost } = alone()
    let come: (x: Response) => void = () => {}
    instead = () => new Promise<Response>((res) => { come = res })
    r.requestDataRange(0, 10)
    await vi.waitFor(() => expect(asked).toHaveLength(1))
    r.abort()
    come(other(whole)())
    await new Promise((res) => setTimeout(res))
    expect(given).toEqual([])
    expect(lost).not.toHaveBeenCalled()
  })
})

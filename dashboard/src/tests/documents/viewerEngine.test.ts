// The PDF engine at its boundary (pdfEngine.ts): every opening uses the safe
// settings (no WebAssembly, no forms, ranges only, the data files from the
// install's own address), runs on a worker the viewer created and handed
// over (so the engine never reads on the main thread), asks a password
// through the platform's prompt, and turns the engine's refusals into the
// viewer's sentences. A viewer that leaves ends the read, the task and both
// workers at once; a close waits a second at most; a PDF of too many pages is
// refused before it is shown.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { PromptOptions } from '@/components/ui/dialogs'

const calls: { getDocument: Array<Record<string, unknown>>; workers: Array<{ port: unknown }> } = { getDocument: [], workers: [] }
let behaviour: 'ok' | 'password' | 'invalid' | 'reading' | 'many' = 'ok'
/** Whether the engine's own end answers. */
let answersEnd = true
const drawing: Array<{ destroy: ReturnType<typeof vi.fn> }> = []
const tasks: Array<{ destroy: ReturnType<typeof vi.fn> }> = []
/** The passwords the engine was given. */
const given: string[] = []

vi.mock('pdfjs-dist/legacy/build/pdf.mjs', () => {
  class PDFWorker {
    destroyed = false
    constructor(o: { port: unknown }) { calls.workers.push(o) }
    destroy() { this.destroyed = true }
  }
  class PDFDataRangeTransport {
    given: Array<{ begin: number; bytes: Uint8Array }> = []
    constructor(readonly length: number) {}
    onDataRange(begin: number, bytes: Uint8Array) { this.given.push({ begin, bytes }) }
  }
  return {
    version: '6.5.438',
    PDFDataRangeTransport,
    GlobalWorkerOptions: { workerSrc: '', rendererSrc: '' },
    PasswordResponses: { NEED_PASSWORD: 1, INCORRECT_PASSWORD: 2 },
    AnnotationMode: { ENABLE: 1 },
    PDFWorker,
    getDocument: (params: Record<string, unknown>) => {
      calls.getDocument.push(params)
      let resolve!: (d: unknown) => void
      let reject!: (e: unknown) => void
      const promise = new Promise((res, rej) => { resolve = res; reject = rej })
      const task = {
        promise,
        onPassword: null as null | ((update: (pw: string) => void, reason: number) => void),
        _rendererWorker: { destroy: vi.fn() },
        destroy: vi.fn(() => {
          if (!answersEnd) return new Promise<void>(() => {})
          reject(new Error('Worker was destroyed'))
          return Promise.resolve()
        }),
      }
      tasks.push(task)
      drawing.push(task._rendererWorker)
      queueMicrotask(() => {
        if (behaviour === 'invalid') { const e = new Error('Invalid PDF structure.'); e.name = 'InvalidPDFException'; reject(e) }
        else if (behaviour === 'password') {
          const ask = (reason: number) => task.onPassword?.((pw) => { given.push(pw); if (pw === 'right') resolve({ numPages: 1 }); else ask(2) }, reason)
          ask(1)
        } else if (behaviour === 'many') resolve({ numPages: MAX_PAGES + 1 })
        else if (behaviour === 'ok') resolve({ numPages: MAX_PAGES })
      })
      return task
    },
  }
})

import { DATA_DIR, ENGINE_SETTINGS, openPdf as openWith, toOpenError } from '@/components/viewer/pdfEngine'
import { MAX_PAGES } from '@/components/viewer/pdfLayout'
import { pdfjs } from '@/components/viewer/pdfEngine'

class FakeWorker extends EventTarget {
  terminated = false
  constructor(readonly url: string, readonly opts: unknown) { super() }
  terminate() { this.terminated = true }
}

type Opening = Parameters<typeof openWith>[0]
const openPdf = (o: Omit<Opening, 'signal'> & { signal?: AbortSignal }) => openWith({ signal: new AbortController().signal, ...o })

let made: FakeWorker[] = []
beforeEach(() => {
  calls.getDocument.length = 0
  calls.workers.length = 0
  behaviour = 'ok'
  answersEnd = true
  drawing.length = 0
  tasks.length = 0
  given.length = 0
  made = []
  vi.stubGlobal('Worker', class extends FakeWorker {
    constructor(url: string, opts: unknown) { super(url, opts); made.push(this) }
  })
})
afterEach(() => { vi.useRealTimers(); vi.unstubAllGlobals() })

const noPrompt = vi.fn(async () => null)
/** The file a link's first byte named. */
const FILE = { size: 3000, validator: '"one"' }

describe('the engine opens a PDF', () => {
  it('with the safe settings and the data files from the install', async () => {
    const o = await openPdf({ link: '/v1/agents/a/files/x.pdf?download=true', file: FILE, prompt: noPrompt })
    const p = calls.getDocument[0]
    expect(p.url).toBeUndefined()
    expect(p.range).toMatchObject({ length: FILE.size })
    expect(p).toMatchObject({
      useWasm: false,
      enableXfa: false,
      disableStream: true,
      disableAutoFetch: true,
      maxImageSize: 2 ** 26,
      cMapUrl: '/assets/pdfjs-6.5.438/cmaps/',
      standardFontDataUrl: '/assets/pdfjs-6.5.438/standard_fonts/',
      wasmUrl: '/assets/pdfjs-6.5.438/wasm/',
    })
    expect(DATA_DIR).toBe('/assets/pdfjs-6.5.438/')
    expect(ENGINE_SETTINGS.useWasm).toBe(false)
    expect(Object.values(p).some((v) => typeof v === 'string' && /^https?:\/\//.test(v))).toBe(false)
    expect(pdfjs.GlobalWorkerOptions.rendererSrc).toMatch(/pdf\.renderer/)
    await o.close()
  })

  it('on a worker it created and handed over, closed with the document', async () => {
    const o = await openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })
    expect(made).toHaveLength(1)
    expect(made[0].url).toMatch(/pdf\.worker/)
    expect(made[0].opts).toEqual({ type: 'module' })
    expect(calls.workers[0].port).toBe(made[0])
    expect(calls.getDocument[0].worker).toBeTruthy()
    await o.close()
    expect(made[0].terminated).toBe(true)
  })

  it('refuses to go on when its worker does not start', async () => {
    behaviour = 'password'
    const opening = openPdf({ link: '/x.pdf', file: FILE, prompt: () => new Promise(() => {}) })
    made[0].dispatchEvent(new Event('error'))
    await expect(opening).rejects.toMatchObject({ problem: 'noStart' })
    expect(made[0].terminated).toBe(true)
  })

  it('asks a password through the platform prompt, and again when it is wrong', async () => {
    behaviour = 'password'
    const asked: PromptOptions[] = []
    const answers = ['wrong', 'right']
    const prompt = vi.fn(async (o: PromptOptions) => { asked.push(o); return answers.shift() ?? null })
    const o = await openPdf({ link: '/x.pdf', file: FILE, prompt })
    expect(o.password).toBe('right')
    expect(asked[0]).toMatchObject({ secret: true, title: 'This PDF has a password.' })
    expect(asked[0].note).toBeUndefined()
    expect(asked[1]).toMatchObject({ note: 'That password is not right.' })
    await o.close()
  })

  it('says a cancelled password needs its password', async () => {
    behaviour = 'password'
    await expect(openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })).rejects.toMatchObject({ problem: 'needsPassword' })
  })

  it('says a broken file is broken', async () => {
    behaviour = 'invalid'
    await expect(openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })).rejects.toMatchObject({ problem: 'brokenPdf' })
  })

  it('reads a short-lived copy whole, and says when it is gone', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(new Uint8Array([37, 80, 68, 70]), { status: 200 })))
    const o = await openPdf({ link: '/v1/media/t?download=1', file: null, prompt: noPrompt })
    expect(calls.getDocument[0].data).toBeInstanceOf(Uint8Array)
    expect(calls.getDocument[0].url).toBeUndefined()
    // No copy the browser keeps is used unasked.
    expect(vi.mocked(fetch).mock.calls[0][1]?.cache).toBe('no-cache')
    await o.close()
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status: 404 })))
    await expect(openPdf({ link: '/v1/media/t?download=1', file: null, prompt: noPrompt })).rejects.toMatchObject({ problem: 'gone' })
  })

  it.each([[413, 'tooLarge'], [500, 'unread']])('says why a short-lived copy of status %i is not read', async (status, problem) => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('{}', { status })))
    await expect(openPdf({ link: '/v1/media/t?download=1', file: null, prompt: noPrompt })).rejects.toMatchObject({ problem })
  })
})

describe('a document read in ranges', () => {
  interface Ranges { requestDataRange(b: number, e: number): void; given: Array<{ begin: number }> }
  const rangesOf = () => calls.getDocument[0].range as Ranges
  const answers = (status: number, headers: Record<string, string> = {}) =>
    vi.stubGlobal('fetch', vi.fn(async () => new Response(new Uint8Array(10), { status, headers })))

  it('reads the parts of the file it was given', async () => {
    const o = await openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })
    answers(206, { 'Content-Range': 'bytes 0-9/3000', ETag: '"one"' })
    rangesOf().requestDataRange(0, 10)
    await vi.waitFor(() => expect(rangesOf().given).toEqual([{ begin: 0, bytes: new Uint8Array(10) }]))
    const call = vi.mocked(fetch).mock.calls[0]
    expect(call[0]).toBe('/x.pdf')
    expect(new Headers(call[1]?.headers).get('If-Range')).toBe('"one"')
    await o.close()
  })

  it.each([[200, 'changed'], [404, 'gone'], [403, 'denied']])('does not open when a part is lost meanwhile (%i)', async (status, problem) => {
    behaviour = 'reading'
    answers(status)
    const opening = openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })
    const refused = expect(opening).rejects.toMatchObject({ problem })
    await vi.waitFor(() => expect(calls.getDocument).toHaveLength(1))
    rangesOf().requestDataRange(0, 10)
    await refused
    expect(made[0].terminated).toBe(true)
  })

  it('tells who holds it when a part is lost later, and once it is closed', async () => {
    const o = await openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })
    answers(206, { 'Content-Range': 'bytes 0-9/3000', ETag: '"two"' })
    rangesOf().requestDataRange(0, 10)
    await expect(o.ended).rejects.toMatchObject({ problem: 'changed' })
    expect(made[0].terminated).toBe(false)
    await o.close()
    answers(200)
    const whole = await openPdf({ link: '/y.pdf', file: null, prompt: noPrompt })
    await whole.close()
    await expect(whole.ended).rejects.toMatchObject({ name: 'AbortError' })
  })

  it('is told nothing of its worker once it is open', async () => {
    const o = await openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })
    made[0].dispatchEvent(new Event('error'))
    answers(404)
    rangesOf().requestDataRange(0, 10)
    await expect(o.ended).rejects.toMatchObject({ problem: 'gone' })
    await o.close()
  })

  it.each(['close', 'abort'])('ends every part that is asked for at once: %s', async (how) => {
    const signals: AbortSignal[] = []
    vi.stubGlobal('fetch', vi.fn((_u: string, init?: RequestInit) => { signals.push(init!.signal!); return new Promise<Response>(() => {}) }))
    const leave = new AbortController()
    if (how === 'abort') behaviour = 'reading'
    answersEnd = false
    const opening = openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt, signal: leave.signal })
    opening.catch(() => {})
    await vi.waitFor(() => expect(calls.getDocument).toHaveLength(1))
    rangesOf().requestDataRange(0, 10)
    rangesOf().requestDataRange(10, 20)
    expect(signals.map((s) => s.aborted)).toEqual([false, false])
    if (how === 'abort') leave.abort()
    else void (await opening).close()
    expect(signals.map((s) => s.aborted)).toEqual([true, true])
  })
})

describe('a viewer that leaves', () => {
  it('ends the task and both workers at once while the PDF is still opening', async () => {
    behaviour = 'reading'
    answersEnd = false
    const leave = new AbortController()
    const opening = openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt, signal: leave.signal })
    await Promise.resolve()
    expect(tasks).toHaveLength(1)
    leave.abort()
    expect(made[0].terminated).toBe(true)
    expect(tasks[0].destroy).toHaveBeenCalled()
    expect(drawing[0].destroy).toHaveBeenCalled()
    await expect(opening).rejects.toMatchObject({ name: 'AbortError' })
  })

  it('ends the read of a whole copy, and opens nothing after it', async () => {
    let read: AbortSignal | null | undefined
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_, reject) => {
      read = init?.signal
      read?.addEventListener('abort', () => reject(read?.reason))
    })))
    const leave = new AbortController()
    const opening = openPdf({ link: '/v1/media/t?download=1', file: null, prompt: noPrompt, signal: leave.signal })
    await Promise.resolve()
    expect(read?.aborted).toBe(false)
    leave.abort()
    expect(read?.aborted).toBe(true)
    expect(made[0].terminated).toBe(true)
    await expect(opening).rejects.toMatchObject({ name: 'AbortError' })
    expect(tasks).toHaveLength(0)
  })

  it('starts no worker when it has left already', async () => {
    const leave = new AbortController()
    leave.abort()
    await expect(openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt, signal: leave.signal })).rejects.toMatchObject({ name: 'AbortError' })
    expect(made).toHaveLength(0)
  })

  it('takes no answer to the password once it left', async () => {
    behaviour = 'password'
    let answer: (v: string | null) => void = () => {}
    const leave = new AbortController()
    const opening = openPdf({ link: '/x.pdf', file: FILE, prompt: () => new Promise((r) => { answer = r }), signal: leave.signal })
    await new Promise((r) => setTimeout(r))
    leave.abort()
    answer('right')
    await expect(opening).rejects.toMatchObject({ name: 'AbortError' })
    await new Promise((r) => setTimeout(r))
    expect(given).toEqual([])
  })

  it('waits a second at most for a busy engine to end, then ends both workers itself', async () => {
    const o = await openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })
    vi.useFakeTimers()
    answersEnd = false
    let closed = false
    void o.close().then(() => { closed = true })
    await vi.advanceTimersByTimeAsync(900)
    expect(closed).toBe(false)
    expect(made[0].terminated).toBe(false)
    await vi.advanceTimersByTimeAsync(200)
    expect(closed).toBe(true)
    expect(made[0].terminated).toBe(true)
    expect(drawing[0].destroy).toHaveBeenCalled()
  })

  it('leaves no timer when the engine ends by itself', async () => {
    const o = await openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })
    vi.useFakeTimers()
    await o.close()
    expect(vi.getTimerCount()).toBe(0)
  })
})

describe('a PDF of too many pages', () => {
  it('is refused before it is shown, and its worker ends', async () => {
    behaviour = 'many'
    await expect(openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })).rejects.toMatchObject({ problem: 'tooLarge' })
    expect(made[0].terminated).toBe(true)
  })

  it('opens at the limit', async () => {
    const o = await openPdf({ link: '/x.pdf', file: FILE, prompt: noPrompt })
    expect(o.doc.numPages).toBe(MAX_PAGES)
    await o.close()
  })
})

describe('an engine refusal as the viewer says it', () => {
  it('maps the engine errors', () => {
    const named = (name: string) => Object.assign(new Error('x'), { name })
    expect(toOpenError(named('InvalidPDFException')).problem).toBe('brokenPdf')
    expect(toOpenError(named('PasswordException')).problem).toBe('needsPassword')
    expect(toOpenError(Object.assign(new Error('Missing PDF'), { status: 404 })).problem).toBe('gone')
    expect(toOpenError(new Error('network')).problem).toBe('unread')
  })
})

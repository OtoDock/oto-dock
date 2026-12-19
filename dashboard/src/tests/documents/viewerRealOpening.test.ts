// An opening over the REAL engine, as a browser runs it, with workers that
// only record what they are sent: the engine speaks to the worker the viewer
// made and to no other for the file, sends it the viewer's own settings, and
// an abort or a bounded close ends that worker and the drawing worker the
// engine made itself (a field of the engine's own, read by `pdfEngine.ts`).
import { afterAll, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

interface Sent { action?: string; data?: Record<string, unknown> }
class RecordingWorker extends EventTarget {
  static made: RecordingWorker[] = []
  readonly sent: Sent[] = []
  terminated = false
  constructor(readonly url: string | URL) { super(); RecordingWorker.made.push(this) }
  postMessage(m: Sent) { this.sent.push(m) }
  terminate() { this.terminated = true }
}

let openPdf: typeof import('@/components/viewer/pdfEngine').openPdf
let settings: typeof import('@/components/viewer/pdfEngine').ENGINE_SETTINGS
const nodeProcess = globalThis.process
beforeAll(async () => {
  // The engine reads once, when it loads, whether it runs in a browser.
  globalThis.process = Object.create(nodeProcess, { [Symbol.toStringTag]: { value: 'page' } }) as typeof process
  vi.stubGlobal('OffscreenCanvas', class {})
  vi.stubGlobal('DOMMatrix', class {})
  vi.stubGlobal('Path2D', class {})
  Object.defineProperty(document, 'fonts', { configurable: true, value: new Set() })
  vi.stubGlobal('Worker', RecordingWorker)
  vi.stubGlobal('fetch', vi.fn(async () => new Response(new Uint8Array([37, 80, 68, 70, 45]), { status: 200 })))
  ;({ openPdf, ENGINE_SETTINGS: settings } = await import('@/components/viewer/pdfEngine'))
})
afterAll(() => {
  globalThis.process = nodeProcess
  vi.unstubAllGlobals()
})
beforeEach(() => { RecordingWorker.made = [] })

const reader = () => RecordingWorker.made.find((w) => String(w.url).includes('pdf.worker'))!
const drawer = () => RecordingWorker.made.find((w) => String(w.url).includes('pdf.renderer'))!
const request = () => reader().sent.find((m) => m.action === 'GetDocRequest')?.data as {
  enableXfa: boolean; disableAutoFetch: boolean; rangeChunkSize: number; docBaseUrl?: unknown
  evaluatorOptions: Record<string, unknown>
}

describe('an opening of the real engine', () => {
  it('reads in the worker the viewer made, with the viewer\'s own settings', async () => {
    const leave = new AbortController()
    const opening = openPdf({ link: '/v1/media/t?download=1', file: null, prompt: async () => null, signal: leave.signal })
    await vi.waitFor(() => expect(request()).toBeTruthy())
    expect(RecordingWorker.made.filter((w) => String(w.url).includes('pdf.worker'))).toHaveLength(1)
    const sent = request()
    expect(sent.enableXfa).toBe(settings.enableXfa)
    expect(sent.disableAutoFetch).toBe(settings.disableAutoFetch)
    expect(sent.rangeChunkSize).toBe(settings.rangeChunkSize)
    expect(sent.docBaseUrl ?? null).toBeNull()
    expect(sent.evaluatorOptions).toMatchObject({
      useWasm: false, maxImageSize: settings.maxImageSize, cMapUrl: settings.cMapUrl,
      standardFontDataUrl: settings.standardFontDataUrl, wasmUrl: settings.wasmUrl,
    })
    expect(sent.evaluatorOptions.iccUrl ?? null).toBeNull()
    leave.abort()
    await expect(opening).rejects.toMatchObject({ name: 'AbortError' })
  })

  it('ends with both workers at once when the viewer leaves', async () => {
    const leave = new AbortController()
    const opening = openPdf({ link: '/v1/media/t?download=1', file: null, prompt: async () => null, signal: leave.signal })
    await vi.waitFor(() => expect(request()).toBeTruthy())
    expect(drawer()).toBeTruthy()
    expect([reader().terminated, drawer().terminated]).toEqual([false, false])
    leave.abort()
    expect([reader().terminated, drawer().terminated]).toEqual([true, true])
    await expect(opening).rejects.toMatchObject({ name: 'AbortError' })
  })

  it('says it could not start when the worker\'s script does not load', async () => {
    const opening = openPdf({ link: '/v1/media/t?download=1', file: null, prompt: async () => null, signal: new AbortController().signal })
    await vi.waitFor(() => expect(request()).toBeTruthy())
    reader().dispatchEvent(new Event('error'))
    await expect(opening).rejects.toMatchObject({ problem: 'noStart' })
    expect([reader().terminated, drawer().terminated]).toEqual([true, true])
    // Nothing read the file in the page instead.
    expect(RecordingWorker.made).toHaveLength(2)
  })
})

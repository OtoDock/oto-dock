import * as pdfjs from 'pdfjs-dist/legacy/build/pdf.mjs'
import type { PDFDocumentLoadingTask, PDFDocumentProxy } from 'pdfjs-dist/legacy/build/pdf.mjs'
import workerUrl from 'pdfjs-dist/legacy/build/pdf.worker.min.mjs?url'
import rendererUrl from 'pdfjs-dist/legacy/build/pdf.renderer.min.mjs?url'
import { apiFetch } from '../../api/auth'
import type { PromptOptions } from '../ui/dialogs'
import { MAX_PAGES } from './pdfLayout'
import { RangeLost, readRange, type FileMark } from './pdfRanges'
import type { PdfProblem } from './pdfTypes'

/**
 * The PDF engine (pdfjs-dist's legacy build, which the iOS 16 web view can
 * run), loaded only with the viewer's PDF half. A PDF may come from
 * anywhere, so the engine reads in a worker of the install's own address
 * (and draws in a second one where the browser can), builds no code from the
 * file (its scripts hold no call that does, and `useWasm: false`, since with
 * it pdf.js compiles a PDF's calculator functions into WebAssembly from the
 * file's bytes), runs no script of the file (its scripting sandbox is never
 * shipped) and fetches nothing from another host: its data files come from
 * `/assets/pdfjs-<version>/` (build/pdfjsData.ts).
 */

// The draw runs in pdf.js's renderer worker. With no OffscreenCanvas in a
// worker (iOS 16), or when that worker fails, pdf.js draws on the main thread
// in slices, without a word.
pdfjs.GlobalWorkerOptions.rendererSrc = rendererUrl

/** Where the engine's data files are served. */
export const DATA_DIR = `/assets/pdfjs-${pdfjs.version}/`

/** The settings every opening uses. */
export const ENGINE_SETTINGS = {
  cMapUrl: `${DATA_DIR}cmaps/`,
  cMapPacked: true,
  standardFontDataUrl: `${DATA_DIR}standard_fonts/`,
  wasmUrl: `${DATA_DIR}wasm/`,
  useWasm: false,
  enableXfa: false,
  // Ranges only: a large PDF shows its first page without being read whole.
  disableStream: true,
  disableAutoFetch: true,
  rangeChunkSize: 1 << 20,
  // An embedded picture larger than this is skipped, not decoded.
  maxImageSize: 2 ** 26,
} as const

export { pdfjs }

// The published types say a worker's port is null; the code takes a Worker
// (the port the engine then speaks to instead of starting its own).
const WorkerOnPort = pdfjs.PDFWorker as unknown as new (o: { port: Worker }) => InstanceType<typeof pdfjs.PDFWorker>

/** The engine's ranges, each of the file the opening began with. */
export class FileRanges extends pdfjs.PDFDataRangeTransport {
  private readonly leave = new AbortController()
  constructor(private readonly link: string, private readonly file: FileMark, private readonly lost: (problem: PdfProblem) => void) {
    super(file.size, null)
  }

  requestDataRange(begin: number, end: number) {
    const { signal } = this.leave
    readRange(this.link, this.file, begin, end, signal).then(
      (bytes) => { if (!signal.aborted) this.onDataRange(begin, bytes) },
      (e: unknown) => { if (!signal.aborted) this.lost(e instanceof RangeLost ? e.problem : 'unread') },
    )
  }

  abort() {
    this.leave.abort()
  }
}

export interface OpenedPdf {
  doc: PDFDocumentProxy
  /** The password that opened it, kept by the viewer for a reload. */
  password: string | undefined
  /** Rejects when the document cannot be read to its end: a range that did not
   * come (a `PdfOpenError`), or the close. */
  ended: Promise<never>
  close: () => Promise<void>
}

export class PdfOpenError extends Error {
  constructor(readonly problem: PdfProblem) {
    super(problem)
  }
}

/** How long a close waits for the engine's own end: a worker inside one long
 * step answers only when that step is done. */
const CLOSE_WAIT_MS = 1000

/** The engine ends the drawing worker it made only after the reading worker
 * answered, so a close that does not wait ends it itself. */
const drawingWorker = (task: PDFDocumentLoadingTask | null) =>
  (task as unknown as { _rendererWorker?: { destroy(): void } | null } | null)?._rendererWorker

/**
 * Open a PDF from a same-origin link with the person's own sign-in: in
 * ranges of one file, or whole, in one answer, where `file` is null. The
 * worker is created here and handed to the engine, so it never falls back
 * to reading the file on the main thread; a worker that does not start is
 * the viewer's "could not start". A password is asked through the
 * platform's prompt. An abort during the opening ends the read and both
 * workers at once, and the opening throws.
 */
export async function openPdf({ link, file, password, prompt, signal }: {
  link: string
  file: FileMark | null
  password?: string
  prompt: (options: PromptOptions) => Promise<string | null>
  signal: AbortSignal
}): Promise<OpenedPdf> {
  signal.throwIfAborted()
  let webWorker: Worker
  try {
    webWorker = new Worker(workerUrl, { type: 'module' })
  } catch {
    throw new PdfOpenError('noStart')
  }
  const worker = new WorkerOnPort({ port: webWorker })
  let task: PDFDocumentLoadingTask | null = null
  let ranges: FileRanges | null = null
  const end = () => {
    ranges?.abort()
    const drawing = drawingWorker(task)
    void task?.destroy().catch(() => {})
    drawing?.destroy()
    worker.destroy()
    webWorker.terminate()
  }
  const close = async () => {
    ranges?.abort()
    stop(new DOMException('The document was closed.', 'AbortError'))
    let timer: ReturnType<typeof setTimeout> | undefined
    const waited = new Promise<void>((resolve) => { timer = setTimeout(resolve, CLOSE_WAIT_MS) })
    try { await Promise.race([task?.destroy(), waited]) } catch { /* already gone */ }
    clearTimeout(timer)
    end()
  }
  let stop!: (e: unknown) => void
  const stopped = new Promise<never>((_, reject) => { stop = reject })
  stopped.catch(() => { /* read through the race */ })
  const onAbort = () => { end(); stop(signal.reason) }
  signal.addEventListener('abort', onAbort, { once: true })
  const notStarted = () => stop(new PdfOpenError('noStart'))
  webWorker.addEventListener('error', notStarted, { once: true })
  const open = async (): Promise<OpenedPdf> => {
    let data: Uint8Array | undefined
    if (file) ranges = new FileRanges(link, file, (problem) => stop(new PdfOpenError(problem)))
    else {
      // A copy the browser keeps from before is asked about first.
      const res = await apiFetch(link, { cache: 'no-cache', signal })
      if (!res.ok) throw new PdfOpenError(res.status === 404 ? 'gone' : res.status === 413 ? 'tooLarge' : 'unread')
      data = new Uint8Array(await res.arrayBuffer())
    }
    signal.throwIfAborted()
    let used = password
    task = pdfjs.getDocument({
      ...ENGINE_SETTINGS,
      ...(ranges ? { range: ranges } : { data }),
      password,
      worker,
    })
    task.onPassword = (update: (pw: string) => void, reason: number) => {
      const wrong = reason === pdfjs.PasswordResponses.INCORRECT_PASSWORD
      void prompt({
        title: 'This PDF has a password.',
        label: 'Password',
        secret: true,
        confirmLabel: 'Open',
        note: wrong ? 'That password is not right.' : undefined,
      }).then((value) => {
        if (signal.aborted) return
        if (value == null) { stop(new PdfOpenError('needsPassword')); return }
        used = value
        update(value)
      })
    }
    const doc = await task.promise
    if (doc.numPages > MAX_PAGES) throw new PdfOpenError('tooLarge')
    return { doc, password: used, ended: stopped, close }
  }
  try {
    return await Promise.race([open(), stopped])
  } catch (e) {
    if (signal.aborted) throw signal.reason
    end()
    throw toOpenError(e)
  } finally {
    signal.removeEventListener('abort', onAbort)
    webWorker.removeEventListener('error', notStarted)
  }
}

/** The viewer's problem for an engine's refusal. */
export function toOpenError(e: unknown): PdfOpenError {
  if (e instanceof PdfOpenError) return e
  const name = e instanceof Error ? e.name : ''
  if (name === 'InvalidPDFException') return new PdfOpenError('brokenPdf')
  if (name === 'PasswordException') return new PdfOpenError('needsPassword')
  const status = (e as { status?: number } | null)?.status
  if (status === 404) return new PdfOpenError('gone')
  return new PdfOpenError('unread')
}

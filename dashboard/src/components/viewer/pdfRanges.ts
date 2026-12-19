import { apiFetch } from '../../api/auth'
import { validatorOf } from '../chat/media/documentDownloads'
import type { PdfProblem } from './pdfTypes'

// A PDF's ranges, read by the viewer itself: the engine would put a range of
// a file that changed meanwhile beside the ranges of the old one. Every range
// of an opening is asked as a part of the file its link's first byte named,
// and an answer of any other file is thrown away.

/** A file as its link's first byte named it: its whole size and its
 * validator. Only a link that names both, and answers in parts, is read in
 * ranges. */
export interface FileMark { size: number; validator: string }

/** Why a range did not come, as the viewer's problem. */
export class RangeLost extends Error {
  constructor(readonly problem: PdfProblem) {
    super(problem)
  }
}

/** An answer that did not come (a phone that woke, a network that changed, a
 * server that starts again behind its proxy) is asked for once more after
 * this long. */
const AGAIN_MS = 1000
const NOT_THERE_YET: readonly number[] = [502, 503, 504]

/** Whether an answer is this part of this file, whole. */
function isPart(res: Response, file: FileMark, begin: number, end: number): boolean {
  return res.status === 206
    && res.headers.get('Content-Range') === `bytes ${begin}-${end - 1}/${file.size}`
    && validatorOf(res) === file.validator
}

/** The bytes `begin` to `end` (not included) of a file, with the person's own
 * sign-in. Throws `RangeLost`: `changed` for an answer of another file. */
export async function readRange(link: string, file: FileMark, begin: number, end: number, signal: AbortSignal): Promise<Uint8Array> {
  const headers: Record<string, string> = { Range: `bytes=${begin}-${end - 1}` }
  // A weak validator never matches here by the protocol's own rule; the
  // answer's is compared either way.
  if (file.validator.startsWith('"')) headers['If-Range'] = file.validator
  for (let again = false; ; again = true) {
    try {
      const res = await apiFetch(link, { headers, cache: 'no-store', signal })
      if (!isPart(res, file, begin, end)) {
        void res.body?.cancel().catch(() => {})
        if (NOT_THERE_YET.includes(res.status)) throw new Error('not there yet')
        throw new RangeLost(
          res.ok || res.status === 416 ? 'changed' : res.status === 404 ? 'gone' : res.status === 403 ? 'denied' : 'unread')
      }
      const bytes = new Uint8Array(await res.arrayBuffer())
      if (bytes.length !== end - begin) throw new Error('cut')
      return bytes
    } catch (e) {
      if (signal.aborted || e instanceof RangeLost) throw e
      if (again) throw new RangeLost('unread')
      await new Promise((r) => setTimeout(r, AGAIN_MS))
    }
  }
}

// The document pane's downloads: the live file as it is through its own
// link, everything else (a version as it is, a conversion of the live file
// or of a version) prepared by the proxy (`POST /v1/documents/download`) and
// started from the media link it answers. Both start through
// `clickDownload`, so the phone apps take them as every other download. A
// file card asks its link first (`checkedDownload`) and says on the card why
// it did not start.

import { apiJson, apiResponse, errorText, raiseApiError } from '@/lib/http/apiJson'
import { clickDownload } from '@/lib/http/download'

/** A download of the pane's menu: "" is the file as it is. */
export type DownloadFormat = '' | 'pdf' | 'csv'

/** The word a person reads for a format. */
export const FORMAT_WORD: Record<'pdf' | 'csv', string> = { pdf: 'PDF', csv: 'CSV' }

/** The conversions the listing offers for a document, the two the menu
 * knows, in its order. */
export function offeredConversions(downloads: readonly string[] | undefined): Array<'pdf' | 'csv'> {
  const offered = new Set(downloads ?? [])
  return (['pdf', 'csv'] as const).filter((f) => offered.has(f))
}

/** A link with the name the phone apps save it under (`fn`). */
export function withName(url: string, filename: string): string {
  return `${url}${url.includes('?') ? '&' : '?'}fn=${encodeURIComponent(filename)}`
}

/** The sentence a failed preparation shows. */
export function failureSentence(e: unknown, format: DownloadFormat): string {
  const said = errorText(e)
  if (said) return said
  return format ? `The ${FORMAT_WORD[format]} could not be made. Try again in a moment.` : 'The download could not be prepared. Try again in a moment.'
}

/** Ask the proxy for a prepared download and start it. Throws an ApiError
 * whose message is the person's sentence. */
export async function prepareAndDownload(req: {
  chatId: string
  fileId: string
  snapshotId: string | null
  format: DownloadFormat
}): Promise<void> {
  const answer = await apiJson<{ download_url: string; filename: string }>('/v1/documents/download', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    json: { chat_id: req.chatId, file_id: req.fileId, snapshot_id: req.snapshotId ?? '', format: req.format },
  })
  clickDownload(withName(answer.download_url, answer.filename), answer.filename)
}

/** What a file card says when its file is no longer behind its link. */
export const FILE_GONE = 'This file is no longer there. Ask the agent to send it again.'

/** What a file card says when its link gave no usable answer. */
export const DOWNLOAD_NOT_STARTED = 'The download did not start. Try again in a moment.'

/** What one byte of a same-origin link answered with the person's own
 * sign-in: its status, the file's whole size when the answer names it, and
 * its validator (`ETag`, else `Last-Modified`). A file card's download and
 * the viewer's opening ask it. Throws an ApiError when no answer came back. */
export interface LinkProbe {
  ok: boolean
  status: number
  size: number | null
  validator: string
  response: Response
}

/** What tells an answer's file from another one: its `ETag`, else its
 * `Last-Modified`. */
export function validatorOf(res: Response): string {
  return res.headers.get('ETag') || res.headers.get('Last-Modified') || ''
}

export async function probeLink(href: string): Promise<LinkProbe> {
  const res = await apiResponse(href, { headers: { Range: 'bytes=0-0' }, cache: 'no-store' })
  if (res.ok) void res.body?.cancel().catch(() => {})
  const range = res.headers.get('Content-Range')
  const whole = range ? Number(range.split('/')[1]) : res.status === 200 ? Number(res.headers.get('Content-Length')) : NaN
  return {
    ok: res.ok,
    status: res.status,
    size: Number.isFinite(whole) && whole >= 0 ? whole : null,
    validator: validatorOf(res),
    response: res,
  }
}

/** Start a file card's download once its media link (`/v1/media/<token>`)
 * answers its first byte, with the person's own sign-in. Answers '' when the
 * download started, else the sentence the card shows. The Android app's web
 * view hands the app only a download whose answer succeeded: a file no
 * longer behind its link ends inside the web view with no word to anyone.
 * The players and the document pane say so themselves (a playback error,
 * the pane's band). */
export async function checkedDownload(href: string, filename: string): Promise<string> {
  let probe: LinkProbe
  try {
    probe = await probeLink(href)
  } catch {
    return DOWNLOAD_NOT_STARTED
  }
  if (probe.ok) {
    clickDownload(href, filename)
    return ''
  }
  if (probe.status === 404) return FILE_GONE
  if (probe.status === 503) return (await raiseApiError(probe.response).catch(errorText)) || DOWNLOAD_NOT_STARTED
  return DOWNLOAD_NOT_STARTED
}

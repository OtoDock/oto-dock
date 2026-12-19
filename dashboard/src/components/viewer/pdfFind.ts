// Find in a PDF, pure: the text of each page from the engine's text items,
// matched without case and without accents ("πολη" finds "πόλη"), each match
// mapped back to the items it covers, so the text layer's spans (one per
// item) carry its highlight.

import { foldChar } from '../../lib/searchFold'

/** A text item of the engine: a run of text, and whether a line ends after it. */
export interface TextItem { str: string; hasEOL?: boolean }

/** Where a match starts or ends: an item and a character offset in it. */
export interface TextPos { item: number; offset: number }

export interface FindMatch { page: number; start: TextPos; end: TextPos }

/** A page's searchable text and where its characters came from: one entry
 * (place in the text, item, offset) wherever the next character is not the
 * next one of its item, since a page's characters are many. */
export interface PageIndex { text: string; runs: number[] }

/** The item and offset a character of the text came from. */
export function posOf({ runs }: PageIndex, i: number): TextPos {
  let lo = 0
  let hi = runs.length / 3 - 1
  while (lo < hi) {
    const mid = (lo + hi + 1) >> 1
    if (runs[mid * 3] <= i) lo = mid
    else hi = mid - 1
  }
  return { item: runs[lo * 3 + 1], offset: runs[lo * 3 + 2] + (i - runs[lo * 3]) }
}

/** At most this many matches are listed: a file's text decides no more. */
export const MAX_MATCHES = 10_000

/** A query as find compares it: folded, its spaces as one. */
export function normalizeQuery(q: string): string {
  return Array.from(q.trim()).map(foldChar).join('').replace(/\s+/g, ' ')
}

/** A page's searchable text. A line's end and a run of spaces are one
 * space, so words across items and lines are found. */
export function indexPage(items: TextItem[]): PageIndex {
  let text = ''
  const runs: number[] = []
  let next = { item: -1, offset: -1 }
  const put = (c: string, item: number, offset: number) => {
    if (next.item !== item || next.offset !== offset) runs.push(text.length, item, offset)
    text += c
    next = { item, offset: offset + 1 }
  }
  const space = (item: number, offset: number) => {
    if (text.length && !text.endsWith(' ')) put(' ', item, offset)
  }
  items.forEach((it, item) => {
    let offset = 0
    for (const ch of it.str) {
      if (/\s/.test(ch)) space(item, offset)
      else for (const f of foldChar(ch)) put(f, item, offset)
      offset += ch.length
    }
    if (it.hasEOL) space(item, offset)
  })
  return { text, runs }
}

/** The matches of a query on a page, in reading order, at most `most`. */
export function findInPage(index: PageIndex, page: number, query: string, most = MAX_MATCHES): FindMatch[] {
  const q = normalizeQuery(query)
  if (!q) return []
  const out: FindMatch[] = []
  for (let i = index.text.indexOf(q); i >= 0 && out.length < most; i = index.text.indexOf(q, i + q.length)) {
    const first = posOf(index, i)
    const last = posOf(index, i + q.length - 1)
    out.push({ page, start: first, end: { item: last.item, offset: last.offset + 1 } })
  }
  return out
}

/** The matches of a query on every page, at most `MAX_MATCHES`, and whether
 * there may be more. */
export function findInPages(pages: PageIndex[], query: string): { found: FindMatch[]; more: boolean } {
  const found: FindMatch[] = []
  for (let i = 0; i < pages.length; i++) {
    for (const m of findInPage(pages[i], i, query, MAX_MATCHES + 1 - found.length)) found.push(m)
    if (found.length > MAX_MATCHES) return { found: found.slice(0, MAX_MATCHES), more: true }
  }
  return { found, more: false }
}

/** The next match's place, wrapping, forward or back. */
export function stepMatch(current: number, count: number, dir: 1 | -1): number {
  if (count <= 0) return -1
  if (current < 0) return dir > 0 ? 0 : count - 1
  return (current + dir + count) % count
}

/** The spans' text ranges a match covers: one per item, offsets clamped to
 * the span's text. */
export function matchSpans(m: FindMatch, lengths: number[]): Array<{ item: number; from: number; to: number }> {
  const out: Array<{ item: number; from: number; to: number }> = []
  for (let k = m.start.item; k <= m.end.item; k++) {
    const len = lengths[k] ?? 0
    const from = k === m.start.item ? Math.min(m.start.offset, len) : 0
    const to = k === m.end.item ? Math.min(m.end.offset, len) : len
    if (to > from) out.push({ item: k, from, to })
  }
  return out
}

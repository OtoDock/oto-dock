// The one rule for a web address typed in free text: where it starts, where
// it ends and what it opens. Notification bodies, a person's chat message and
// the text of a PDF page all read addresses by it. Pure, so the table test
// reads every caller through the same texts.

export type LinkPart = { text: string } | { text: string; url: string }

/** Where an address may start: `http://`, `https://` or `www.`, in any case. */
const START = /(?:https?:\/\/|www\.)/gi
/** A letter or digit just before a start makes it part of a word, no address. */
const WORD = /[\p{L}\p{N}]/u
/** A character no typed address holds: the address ends before it. */
const STOP = /[\s<>"]/
/** Punctuation that ends a sentence, not the address, when it comes last. */
const TRAILING = new Set(['.', ',', ':', ';', '!', '?', "'"])
const CLOSERS: Record<string, string> = { ')': '(', ']': '[', '}': '{' }
const BRACKETS = new Set([...Object.keys(CLOSERS), ...Object.values(CLOSERS)])

/** Where the next address typed in `text` starts, at `from` or after; -1 when none. */
export function nextAddressStart(text: string, from = 0): number {
  START.lastIndex = from
  for (let m = START.exec(text); m; m = START.exec(text)) {
    if (m.index === 0 || !WORD.test(text[m.index - 1])) return m.index
  }
  return -1
}

/** The end of the run an address starting at `start` may take: before the
 *  first space or character no address holds. */
export function addressRunEnd(text: string, start: number): number {
  let i = start
  while (i < text.length && !STOP.test(text[i])) i++
  return i
}

/** The length of a run once the punctuation that ends a sentence is dropped:
 *  a full stop, a comma, a colon, a semicolon, a mark or a quote, and a
 *  closing bracket the address does not open (`Foo_(bar)` keeps its own).
 *  One pass: each bracket of the run is counted once, and a dropped closer
 *  leaves the count as its end moves left. */
export function addressLength(run: string): number {
  const count = new Map<string, number>()
  for (const c of run) if (BRACKETS.has(c)) count.set(c, (count.get(c) ?? 0) + 1)
  let end = run.length
  while (end > 0) {
    const c = run[end - 1]
    const opener = CLOSERS[c]
    const unopened = opener !== undefined && (count.get(opener) ?? 0) < (count.get(c) ?? 0)
    if (!TRAILING.has(c) && !unopened) break
    if (opener !== undefined) count.set(c, (count.get(c) ?? 0) - 1)
    end -= 1
  }
  return end
}

/** What a typed address opens: a `www.` address as https; null when what is
 *  left is no address (a scheme with no host). */
export function addressUrl(typed: string): string | null {
  const url = /^www\./i.test(typed) ? `https://${typed}` : typed
  return /^https?:\/\/[\p{L}\p{N}]/iu.test(url) ? url : null
}

/** `text` as plain parts and address parts, each address with what was typed
 *  and what it opens. */
export function linkifyParts(text: string): LinkPart[] {
  if (!text) return []
  const parts: LinkPart[] = []
  let last = 0
  let s = nextAddressStart(text)
  while (s >= 0) {
    const end = addressRunEnd(text, s)
    const typed = text.slice(s, s + addressLength(text.slice(s, end)))
    const url = addressUrl(typed)
    if (url) {
      if (s > last) parts.push({ text: text.slice(last, s) })
      parts.push({ text: typed, url })
      last = s + typed.length
    }
    s = nextAddressStart(text, end)
  }
  if (last < text.length) parts.push({ text: text.slice(last) })
  return parts
}

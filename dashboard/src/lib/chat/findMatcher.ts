// The find bar's matcher: each word of the query is found where a word of
// the text starts, as the sidebar's search finds every word as the start of
// a word, and a match runs to that word's end. Both sides are folded as the
// search folds them (no accent, any case, a final sigma as any sigma), and a
// match is cut from the text as it is written. One owner for every place the
// find bar looks (the messages, the thinking blocks, the cards that open on
// a match), so they all count the same matches.
//
// No lookbehind: a WebKit before 16.4 (the iOS app runs from 16.0) cannot
// build one, so a word's start is read from the character before each
// match. Nothing here throws: a pattern that cannot be built finds nothing.

import { SNIPPET_MARK_END, SNIPPET_MARK_START } from '../../api/chats'
import { fold, foldIndexed, originalSpan } from '../searchFold'

const WORD_CHAR = /[\p{L}\p{N}_]/u
const WORD_RUN = /[\p{L}\p{N}_]+/uy

function escapeRegex(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/** The query's words, each to the end of the word it starts, or null for a
 *  query with no word (or a pattern this browser cannot build). */
function wordsPattern(query: string): RegExp | null {
  const words = fold(query).trim().split(/\s+/).filter(Boolean).map(escapeRegex)
  if (words.length === 0) return null
  try {
    return new RegExp(`(?:${words.join('|')})[\\p{L}\\p{N}_]*`, 'giu')
  } catch {
    return null
  }
}

/** The whole character that ends just before `at` (a pair of surrogates
 *  is one). */
function charBefore(text: string, at: number): string {
  const low = text.charCodeAt(at - 1)
  return low >= 0xdc00 && low <= 0xdfff && at >= 2 ? text.slice(at - 2, at) : text.charAt(at - 1)
}

/** Where the word that holds the character at `at` ends: past a place a
 *  match starts inside a word, no other start of one can come before it. */
function wordEnd(text: string, at: number): number {
  WORD_RUN.lastIndex = at
  const run = WORD_RUN.exec(text)
  return at + (run ? run[0].length : (text.codePointAt(at) ?? 0) > 0xffff ? 2 : 1)
}

/** The text cut around the query's matches: the pieces between them at even
 *  places and every match at an odd one, as `split` with one capture group
 *  cuts. The text whole for a query with no word. */
export function splitFinds(text: string, query: string): string[] {
  const pattern = wordsPattern(query)
  if (!pattern) return [text]
  const folded = foldIndexed(text)
  const seen = folded.text
  const parts: string[] = []
  let from = 0
  for (let m = pattern.exec(seen); m; m = pattern.exec(seen)) {
    const at = m.index
    if (at > 0 && WORD_CHAR.test(charBefore(seen, at))) {
      // Inside a word: look again at the word's end, so a long run with no
      // break is read once.
      pattern.lastIndex = wordEnd(seen, at)
      continue
    }
    const [start, end] = originalSpan(folded, at, at + m[0].length)
    parts.push(text.slice(from, start), text.slice(start, end))
    from = end
  }
  parts.push(text.slice(from))
  return parts
}

/** How many matches of the query a text holds. */
export function countFinds(text: string, query: string): number {
  return (splitFinds(text, query).length - 1) / 2
}

/** The find bar's words for a chat opened from a search result: the query,
 *  and each word the result's snippet marked that no word of the query
 *  starts (the search finds a word's other forms, so it marks "run" for
 *  "running", which the find bar would not find). */
export function findTermsFor(query: string, snippet: string | undefined): string {
  const words = query.trim().split(/\s+/).filter(Boolean)
  const keys = words.map(fold)
  for (const chunk of (snippet ?? '').split(SNIPPET_MARK_START).slice(1)) {
    const end = chunk.indexOf(SNIPPET_MARK_END)
    for (const raw of (end < 0 ? chunk : chunk.slice(0, end)).split(/\s+/)) {
      const word = raw.replace(/^[^\p{L}\p{N}_]+|[^\p{L}\p{N}_]+$/gu, '')
      const key = fold(word)
      if (word && !keys.some((w) => key.startsWith(w))) {
        words.push(word)
        keys.push(key)
      }
    }
  }
  return words.join(' ')
}

// Text as a search compares it: no accent, lower case, a final sigma as any
// sigma ("πολη" finds "πόλη", "cafe" finds "Café", "σοφος" finds "ΣΟΦΟΣ").
// One owner for every box a person searches with on the dashboard (the PDF
// find, the chat's find bar, a search result's title, the workspace files,
// the Users list), close to what the server's chat search folds.

// The diacritics a search drops, by code point: the combining marks of
// Latin, Greek and Cyrillic, Hebrew points and Arabic vowel marks. The vowel
// signs of Indic and other scripts are parts of their letters and stay.
const DIACRITICS: [number, number][] = [
  [0x0300, 0x036f], [0x1ab0, 0x1aff], [0x1dc0, 0x1dff], [0x20d0, 0x20ff], [0xfe20, 0xfe2f],
  [0x0591, 0x05bd], [0x05bf, 0x05bf], [0x05c1, 0x05c2], [0x05c4, 0x05c5], [0x05c7, 0x05c7],
  [0x064b, 0x065f], [0x0670, 0x0670],
]

function isDiacritic(c: string): boolean {
  const cp = c.codePointAt(0) ?? 0
  return DIACRITICS.some(([lo, hi]) => cp >= lo && cp <= hi)
}

// Letters with no decomposition that the server's unaccent writes plainly.
const PLAIN: Record<string, string> = { œ: 'oe', æ: 'ae', ß: 'ss', ø: 'o', ł: 'l', đ: 'd' }
const PLAIN_LETTERS = /[œæßøłđ]/g

const folded = new Map<string, string>()

/** A character (one code point) as a search compares it. */
export function foldChar(c: string): string {
  if (c.length === 1 && c.charCodeAt(0) < 128) return c.toLowerCase()
  let f = folded.get(c)
  if (f === undefined) {
    f = Array.from(c.normalize('NFD')).filter((x) => !isDiacritic(x)).join('').toLowerCase()
      .replace(/ς/g, 'σ').replace(PLAIN_LETTERS, (x) => PLAIN[x])
    folded.set(c, f)
  }
  return f
}

function isAscii(text: string): boolean {
  for (let i = 0; i < text.length; i++) if (text.charCodeAt(i) > 127) return false
  return true
}

/** A text as a search compares it. */
export function fold(text: string): string {
  if (isAscii(text)) return text.toLowerCase()
  let out = ''
  for (const c of text) out += foldChar(c)
  return out
}

/** A folded text and where each of its units came from in the original:
 *  `from[i]` and `to[i]` are the start and the end of the original character
 *  that gave unit `i`. A mark that folds to nothing joins the character
 *  before it. Null maps: the text is ASCII, and every unit is its own. */
export interface FoldedText {
  text: string
  from: number[] | null
  to: number[] | null
}

// The find bar folds every message again at each step through its matches:
// the texts folded last are kept, up to about this many units in all.
const KEPT_UNITS = 1_000_000
const kept = new Map<string, FoldedText>()
let keptUnits = 0

export function foldIndexed(text: string): FoldedText {
  if (isAscii(text)) return { text: text.toLowerCase(), from: null, to: null }
  const hit = kept.get(text)
  if (hit) return hit
  let out = ''
  const from: number[] = []
  const to: number[] = []
  let at = 0
  for (const c of text) {
    const end = at + c.length
    const f = foldChar(c)
    if (!f && to.length) to[to.length - 1] = end
    for (let k = 0; k < f.length; k++) {
      from.push(at)
      to.push(end)
    }
    out += f
    at = end
  }
  const result = { text: out, from, to }
  if (text.length <= KEPT_UNITS) {
    kept.set(text, result)
    keptUnits += text.length
    for (const [old] of kept) {
      if (keptUnits <= KEPT_UNITS) break
      kept.delete(old)
      keptUnits -= old.length
    }
  }
  return result
}

/** The stretch of the original text that the folded units `start` to `end`
 *  (end excluded, `end > start`) came from. */
export function originalSpan(folded: FoldedText, start: number, end: number): [number, number] {
  if (!folded.from || !folded.to) return [start, end]
  return [folded.from[start], folded.to[end - 1]]
}

// Web addresses typed in a PDF's text, pure: found on find's own page index
// (pdfFind's `indexPage`, so the text is read the way find reads it) by the
// one rule of a typed address (`lib/linkify`: where it starts, where it ends,
// what it opens), read back from the items' own characters with their
// capitals, joined across one line's end, and boxed on the page from each
// item's place. The caller checks each address the way it checks the PDF's
// own links, and drops one a link of the PDF already covers.

import { addressLength, addressRunEnd, addressUrl, nextAddressStart } from '../../lib/linkify'
import { indexPage, posOf, type PageIndex, type TextItem, type TextPos } from './pdfFind'

/** A text item as the engine lays it on the page (pdf.js `TextItem`). */
export interface PlacedItem extends TextItem {
  transform: number[]
  width: number
  height: number
  fontName?: string
}

/** The width of a run of an item's text in the item's font, any unit: the
 *  share of the item an address covers, as the text layer lays it out. */
export type MeasureText = (item: PlacedItem, text: string) => number

/** One line's run of an address: its first character and the one after its last. */
export interface AddressPart { start: TextPos; end: TextPos }

/** An address typed in the text: one part, or two when it wraps at a line's end. */
export interface TextAddress { url: string; parts: AddressPart[] }

/** A box in percent of the page, as the link layer lays its anchors. */
export interface PageRect { left: number; top: number; width: number; height: number }

/** An address so far that ends in one of these goes on after a line's end. */
const GOES_ON = new Set(['/', '-', '_', '?', '=', '&', '#', '%', '~'])
/** A next line's first word that holds one of these, or a dot and two
 *  letters or digits (a file's or a domain's ending), is the address's rest. */
const REST = /[/?=&#]|\.[\p{L}\p{N}]{2,}/u
/** Below a glyph's baseline, the share of its height a link's box takes in. */
const DESCENT = 0.2

/** The addresses typed on a page, in reading order. */
export function findTextAddresses(items: TextItem[], index: PageIndex = indexPage(items)): TextAddress[] {
  const { text } = index
  const out: TextAddress[] = []
  // A space of the index that is a line's end with nothing typed before it.
  const lineEnd = (i: number) => {
    if (text[i] !== ' ') return false
    const at = posOf(index, i)
    const item = items[at.item]
    return !!item?.hasEOL && at.offset === item.str.length
  }
  // The next line goes on with the address: not a word with a capital
  // (a new sentence), and either the address so far asks for more or the
  // word looks like a path's rest.
  const goesOn = (end: number) => {
    if (end >= text.length || !lineEnd(end)) return false
    const next = text.slice(end + 1, addressRunEnd(text, end + 1))
    if (!next) return false
    const at = posOf(index, end + 1)
    const first = items[at.item]?.str[at.offset] ?? ''
    if (first !== first.toLowerCase()) return false
    return GOES_ON.has(text[end - 1]) || REST.test(next)
  }
  // The runs' text with the punctuation that ends a sentence dropped from
  // the end, by the one rule; a second line that held nothing else goes.
  const read = (runs: Array<[number, number]>): TextAddress | null => {
    const whole = runs.map(([a, b]) => text.slice(a, b)).join('')
    let cut = whole.length - addressLength(whole)
    for (let i = runs.length - 1; cut > 0; i--) {
      const take = Math.min(cut, runs[i][1] - runs[i][0])
      runs[i][1] -= take
      cut -= take
    }
    const parts = runs.filter(([a, b]) => b > a).map(([a, b]) => partOf(index, items, a, b))
    const url = parts.length ? addressUrl(parts.map((p) => original(items, p)).join('')) : null
    return url ? { url, parts } : null
  }

  let s = nextAddressStart(text)
  while (s >= 0) {
    const runs: Array<[number, number]> = [[s, addressRunEnd(text, s)]]
    const first = runs[0][1]
    if (goesOn(first)) runs.push([first + 1, addressRunEnd(text, first + 1)])
    const end = runs[runs.length - 1][1]
    s = nextAddressStart(text, end)
    // An address over three lines or more is not read as one: it stays text.
    if (runs.length > 1 && goesOn(end)) continue
    const found = read(runs)
    if (found) out.push(found)
  }
  return out
}

/** The items and offsets an index range [a, b) covers. */
function partOf(index: PageIndex, items: TextItem[], a: number, b: number): AddressPart {
  const start = posOf(index, a)
  const last = posOf(index, b - 1)
  const str = items[last.item].str
  const width = (str.codePointAt(last.offset) ?? 0) > 0xffff ? 2 : 1
  return { start, end: { item: last.item, offset: last.offset + width } }
}

/** A part's characters as the file has them. */
function original(items: TextItem[], { start, end }: AddressPart): string {
  let s = ''
  for (let i = start.item; i <= end.item; i++) {
    const str = items[i].str
    s += str.slice(i === start.item ? start.offset : 0, i === end.item ? end.offset : str.length)
  }
  return s
}

/** A part's box on the page, from each item's place: its run along the
 *  item's own direction (each end at the share of the item's width its text
 *  before it takes in the item's font, or its share of the characters with
 *  no measure), the item's height above the baseline and a little below it,
 *  through the viewport's own transform (its turn and its box). */
export function partRect(
  items: PlacedItem[],
  { start, end }: AddressPart,
  toView: (x: number, y: number) => number[],
  viewWidth: number,
  viewHeight: number,
  measure?: MeasureText,
): PageRect | null {
  const xs: number[] = []
  const ys: number[] = []
  for (let i = start.item; i <= end.item; i++) {
    const it = items[i]
    const len = it.str.length
    if (!len || !it.transform) continue
    const whole = measure?.(it, it.str) ?? 0
    const share = (offset: number) => offset <= 0 ? 0 : offset >= len ? 1
      : whole > 0 ? measure!(it, it.str.slice(0, offset)) / whole : offset / len
    const from = share(i === start.item ? start.offset : 0)
    const to = share(i === end.item ? end.offset : len)
    const [a, b, , , x, y] = it.transform
    const angle = Math.atan2(b, a)
    const cos = Math.cos(angle)
    const sin = Math.sin(angle)
    for (const t of [from * it.width, to * it.width]) {
      for (const h of [-DESCENT * it.height, it.height]) {
        const [vx, vy] = toView(x + cos * t - sin * h, y + sin * t + cos * h)
        xs.push(vx)
        ys.push(vy)
      }
    }
  }
  if (!xs.length) return null
  const left = Math.min(...xs)
  const top = Math.min(...ys)
  return {
    left: (left / viewWidth) * 100,
    top: (top / viewHeight) * 100,
    width: ((Math.max(...xs) - left) / viewWidth) * 100,
    height: ((Math.max(...ys) - top) / viewHeight) * 100,
  }
}

/** Most of `r` lies inside `under`: a link of the PDF covers this address. */
export function coveredBy(r: PageRect, under: PageRect): boolean {
  const w = Math.min(r.left + r.width, under.left + under.width) - Math.max(r.left, under.left)
  const h = Math.min(r.top + r.height, under.top + under.height) - Math.max(r.top, under.top)
  return w > 0 && h > 0 && w * h >= 0.5 * r.width * r.height
}

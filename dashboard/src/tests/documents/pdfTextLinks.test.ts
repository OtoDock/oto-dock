// Web addresses typed in a PDF's text (components/viewer/pdfTextLinks): found
// on find's page index, read back with the file's own capitals, joined across
// one line's end when the next line goes on with the address, cut of trailing
// punctuation, and boxed on the page through the viewport's own transform.
import { describe, expect, it } from 'vitest'

import { findTextAddresses, partRect, type PlacedItem } from '@/components/viewer/pdfTextLinks'

/** A text item 5 units a character wide and 10 high, on the line at `y`. */
const item = (str: string, y = 700, x = 50, hasEOL = false): PlacedItem =>
  ({ str, hasEOL, transform: [10, 0, 0, 10, x, y], width: str.length * 5, height: 10 })
const line = (str: string, y = 700) => item(str, y, 50, true)
const urls = (items: PlacedItem[]) => findTextAddresses(items).map((a) => a.url)

describe('typed addresses in a page', () => {
  it('finds one in a line and one in the middle of a longer item, with their capitals', () => {
    expect(urls([line('See https://example.com/spec for it')])).toEqual(['https://example.com/spec'])
    expect(urls([line('Visit HTTPS://Example.com/Path?Q=1 today')])).toEqual(['HTTPS://Example.com/Path?Q=1'])
  })

  it('opens a www. address as https', () => {
    expect(urls([line('Our quote: www.supplier.gr')])).toEqual(['https://www.supplier.gr'])
  })

  it('drops a full stop, comma, colon, semicolon or a bracket it did not open', () => {
    expect(urls([line('See (https://example.com/a), then https://example.com/b.')]))
      .toEqual(['https://example.com/a', 'https://example.com/b'])
    expect(urls([line('Read https://example.com/wiki/Foo_(bar): it helps;')]))
      .toEqual(['https://example.com/wiki/Foo_(bar)'])
  })

  it('joins an address that wraps at one line end, in two parts', () => {
    const found = findTextAddresses([line('Read https://example.com/some/lo'), line('ng/path to learn', 680)])
    expect(found.map((a) => a.url)).toEqual(['https://example.com/some/long/path'])
    expect(found[0].parts).toHaveLength(2)
    expect(urls([line('Docs at https://example.com/docs/'), line('intro.html for you', 680)]))
      .toEqual(['https://example.com/docs/intro.html'])
  })

  it('joins nothing that starts a new word: a lower word, a capital, a sentence', () => {
    expect(urls([line('Go to https://example.com'), line('for details', 680)])).toEqual(['https://example.com'])
    expect(urls([line('Go to https://example.com/'), line('Contact us', 680)])).toEqual(['https://example.com/'])
    expect(urls([line('Go to https://example.com/a'), line('e.g. this', 680)])).toEqual(['https://example.com/a'])
  })

  it('leaves an address split over three lines as text', () => {
    expect(urls([line('At https://example.com/a/'), line('b/c/', 680), line('d/e', 660)])).toEqual([])
  })

  it('reads no scheme but http and https, and no www. inside a word', () => {
    expect(urls([line('javascript:alert(1) file:///etc/passwd ftp://example.com awww.example.com')])).toEqual([])
  })
})

describe("a typed address's box", () => {
  const view = (x: number, y: number) => [x, 800 - y]

  it('covers the address alone on its item, above the baseline and a little below', () => {
    const items = [line('See https://example.com/spec for it')]
    const [{ parts }] = findTextAddresses(items)
    // "See " is 4 characters of 35, the address 24: 50 + 20 to 50 + 140 units.
    const r = partRect(items, parts[0], view, 600, 800)!
    expect(r.left).toBeCloseTo((70 / 600) * 100)
    expect(r.width).toBeCloseTo((120 / 600) * 100)
    expect(r.top).toBeCloseTo(((800 - 710) / 800) * 100)
    expect(r.height).toBeCloseTo((12 / 800) * 100)
  })

  it("places its ends by the measured width of the text before them, in the item's font", () => {
    const items = [line('WWW at www.x.gr')]
    const [{ parts }] = findTextAddresses(items)
    // A wide capital: "WWW at " measures 3 * 3 + 4 = 13 of the item's 15 + 6 = 21.
    const measure = (_it: PlacedItem, t: string) => Array.from(t).reduce((w, c) => w + (c === 'W' ? 3 : 1), 0)
    const r = partRect(items, parts[0], view, 600, 800, measure)!
    const width = items[0].width
    expect(r.left).toBeCloseTo(((50 + (13 / 21) * width) / 600) * 100)
    expect(r.width).toBeCloseTo((((8 / 21) * width) / 600) * 100)
  })

  it('lands right on a turned page, through the viewport', () => {
    const items = [line('https://example.com/a')]
    const [{ parts }] = findTextAddresses(items)
    // A quarter turn: the page's x runs down the view, its y across.
    const turned = (x: number, y: number) => [y, x]
    const r = partRect(items, parts[0], turned, 800, 600)!
    expect(r.left).toBeCloseTo((698 / 800) * 100)
    expect(r.top).toBeCloseTo((50 / 600) * 100)
    expect(r.width).toBeCloseTo((12 / 800) * 100)
    expect(r.height).toBeCloseTo((105 / 600) * 100)
  })
})

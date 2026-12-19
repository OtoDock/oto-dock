// The one rule of a typed web address (lib/linkify): where it starts, where
// it ends and what it opens. One table of typed texts, read through every
// caller of the rule: the parts a notification and a chat message are built
// from, a notification's body, a person's message in the chat, and the
// finder of a PDF page's text. Each gives the same addresses.
import { render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import BlockRenderer from '@/components/chat/ChatBlockRenderer'
import NotificationBody from '@/components/chat/notifications/NotificationBody'
import { findTextAddresses } from '@/components/viewer/pdfTextLinks'
import { SearchProvider } from '@/contexts/SearchContext'
import { addressLength, linkifyParts } from '@/lib/linkify'

type Found = Array<{ typed: string; url: string }>

/** Each text, and the addresses it holds as typed and as opened. */
const TABLE: Array<[string, Found]> = [
  ['Prices: https://example.gr/list.', [{ typed: 'https://example.gr/list', url: 'https://example.gr/list' }]],
  ['See https://example.com/a, then https://example.com/b; done', [
    { typed: 'https://example.com/a', url: 'https://example.com/a' },
    { typed: 'https://example.com/b', url: 'https://example.com/b' },
  ]],
  ['Is it https://example.com/faq? Or https://example.com/help!', [
    { typed: 'https://example.com/faq', url: 'https://example.com/faq' },
    { typed: 'https://example.com/help', url: 'https://example.com/help' },
  ]],
  ['Read https://en.wikipedia.org/wiki/Foo_(bar).', [
    { typed: 'https://en.wikipedia.org/wiki/Foo_(bar)', url: 'https://en.wikipedia.org/wiki/Foo_(bar)' },
  ]],
  ['(see https://en.wikipedia.org/wiki/Foo_(bar)).', [
    { typed: 'https://en.wikipedia.org/wiki/Foo_(bar)', url: 'https://en.wikipedia.org/wiki/Foo_(bar)' },
  ]],
  ['(see https://example.com/a) and [https://example.com/b]', [
    { typed: 'https://example.com/a', url: 'https://example.com/a' },
    { typed: 'https://example.com/b', url: 'https://example.com/b' },
  ]],
  ['Our quote: www.supplier.gr.', [{ typed: 'www.supplier.gr', url: 'https://www.supplier.gr' }]],
  ['Visit HTTPS://Example.com/Path?Q=1 today', [{ typed: 'HTTPS://Example.com/Path?Q=1', url: 'HTTPS://Example.com/Path?Q=1' }]],
  ['"https://example.com/q" or <https://example.com/a?b=1&c=2#top>', [
    { typed: 'https://example.com/q', url: 'https://example.com/q' },
    { typed: 'https://example.com/a?b=1&c=2#top', url: 'https://example.com/a?b=1&c=2#top' },
  ]],
  ["It is https://example.com/it's, it's there", [{ typed: "https://example.com/it's", url: "https://example.com/it's" }]],
  ['javascript:alert(1) file:///etc/passwd ftp://example.com awww.example.com xhttps://example.com https://.', []],
]

const fromParts = (text: string): Found =>
  linkifyParts(text).flatMap((p) => ('url' in p ? [{ typed: p.text, url: p.url }] : []))

const fromAnchors = (root: HTMLElement): Found =>
  [...root.querySelectorAll('a')].map((a) => ({ typed: a.textContent ?? '', url: a.getAttribute('href') ?? '' }))

const fromPdf = (text: string) =>
  findTextAddresses([{ str: text, hasEOL: true }]).map((a) => a.url)

beforeEach(() => {
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.stubGlobal('IntersectionObserver', class { observe() {} unobserve() {} disconnect() {} })
})
afterEach(() => {
  vi.unstubAllGlobals()
})

describe('a typed web address, by the one rule', () => {
  it.each(TABLE)('%s', (text, want) => {
    expect(fromParts(text)).toEqual(want)

    const note = render(<NotificationBody body={text} />)
    expect(fromAnchors(note.container)).toEqual(want)
    note.unmount()

    const chat = render(
      <SearchProvider query="">
        <BlockRenderer block={{ type: 'text', content: text }} blockId="m1-b0" blockOrder={0} isUserMessage
          onPermissionRespond={() => {}} />
      </SearchProvider>,
    )
    expect(fromAnchors(chat.container)).toEqual(want)
    chat.unmount()

    expect(fromPdf(text)).toEqual(want.map((f) => f.url))
  })

  it('reads a long run of closing brackets or full stops after an address in one pass', () => {
    const address = 'https://example.com/a'
    const closers = address + ')'.repeat(200_000)
    const mixed = address + ').]'.repeat(66_667)
    const started = performance.now()
    expect(addressLength(closers)).toBe(address.length)
    expect(addressLength(mixed)).toBe(address.length)
    expect(fromParts(`${mixed} next`)).toEqual([{ typed: address, url: address }])
    expect(fromPdf(closers)).toEqual([address])
    expect(performance.now() - started).toBeLessThan(1000)
  })

  it('keeps every character of the text, in order, across its parts', () => {
    for (const [text] of TABLE) expect(linkifyParts(text).map((p) => p.text).join('')).toBe(text)
  })
})

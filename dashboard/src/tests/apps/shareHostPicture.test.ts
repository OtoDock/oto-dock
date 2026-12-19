// A picture on an external link's page opens at full size in a new tab, on
// the address the page draws it from and behind the same gate, with no
// opener and no referrer; nothing else becomes a link, and never another
// page of the install. The helper, and the page itself drawing a snapshot.
import { beforeAll, describe, expect, it, vi } from 'vitest'
import { fullSizeLink } from '@/sharehost/host'

const OWN = 'https://dock.example'

describe('a picture on a link page', () => {
  it('opens its own address at full size, in a new tab with no opener', () => {
    expect(fullSizeLink('/s/tok/media/img-1', OWN)).toEqual({
      href: '/s/tok/media/img-1', target: '_blank', rel: 'noopener noreferrer', title: 'Open the picture at full size',
    })
    expect(fullSizeLink('https://cdn.example.com/a.png', OWN)?.href).toBe('https://cdn.example.com/a.png')
  })

  it('makes no link of an empty or another kind of address, or of a page of this install', () => {
    for (const src of ['', 'javascript:alert(1)', 'data:image/png;base64,AA', '/v1/agents/a/files/x.png', `${OWN}/v1/x`, `${OWN}/s/other`, `${OWN.toUpperCase()}/x`]) {
      expect(fullSizeLink(src, OWN), src).toBeNull()
    }
  })
})

describe('the link page itself', () => {
  beforeAll(async () => {
    const snapshot = {
      title: 'A chat',
      messages: [{
        role: 'event', event_type: 'images',
        data: { images: [
          { token: 'img-1', caption: 'ours' },
          { url: 'https://cdn.example.com/a.png', caption: 'theirs' },
          { url: `${location.origin}/v1/agents`, caption: 'install' },
        ] },
      }],
    }
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify(snapshot), { status: 200, headers: { 'Content-Type': 'application/json' } })))
    vi.stubGlobal('matchMedia', () => ({ matches: false, addEventListener() {}, removeEventListener() {} }))
    window.history.pushState({}, '', '/s/tok')
    document.body.innerHTML = '<div id="root"></div>'
      + `<script id="share-config" type="application/json">${JSON.stringify({ share_id: 'sh1', kind: 'chat', title: 'A chat', needs_password: false })}</script>`
    await import('@/sharehost/main')
  })

  it('draws each picture inside its link, and one of the install\'s own pages with none', async () => {
    await vi.waitFor(() => expect(document.querySelectorAll('figure img')).toHaveLength(3))
    const link = (alt: string) => document.querySelector<HTMLImageElement>(`img[alt="${alt}"]`)!.closest('a')
    expect(link('ours')!.getAttribute('href')).toBe('/s/tok/media/img-1')
    expect(link('theirs')!.getAttribute('href')).toBe('https://cdn.example.com/a.png')
    for (const alt of ['ours', 'theirs']) {
      expect(link(alt)!.target).toBe('_blank')
      expect(link(alt)!.rel).toBe('noopener noreferrer')
    }
    expect(link('install')).toBeNull()
  })
})

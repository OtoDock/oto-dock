// An SVG can carry script, so its bytes never get a `blob:` address of this
// origin typed as one, in any place that draws or saves a picture: the grid's
// thumbnails draw it from a `data:` address, the lightbox's Download saves
// it as plain bytes. (The viewer's own is in viewer.test.tsx.)
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useFileThumbnail } from '@/hooks/useFileThumbnail'
import { triggerDownload } from '@/components/chat/media/imageDownload'
import { MAX_SVG_BYTES, isSvgType, savedBytes, svgAddress } from '@/lib/media/svg'

const made: Blob[] = []
let served = 'image/svg+xml'
beforeEach(() => {
  made.length = 0
  vi.stubGlobal('fetch', vi.fn(async () => new Response('<svg/>', { status: 200, headers: { 'Content-Type': served } })))
  vi.stubGlobal('URL', Object.assign(URL, {
    createObjectURL: vi.fn((b: Blob) => { made.push(b); return 'blob:made' }),
    revokeObjectURL: vi.fn(),
  }))
})
afterEach(() => vi.unstubAllGlobals())

function Thumb({ name }: { name: string }) {
  const { src } = useFileThumbnail('a1', name, true)
  return src ? <img alt={name} src={src} /> : null
}
const show = (name: string) => render(
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}><Thumb name={name} /></QueryClientProvider>,
)

describe('an SVG', () => {
  it.each(['image/svg+xml', 'image/svg+xml; charset=utf-8', 'IMAGE/SVG+XML'])('in the grid (%s) is drawn from an address of no origin', async (type) => {
    served = type
    show('logo.svg')
    expect((await screen.findByAltText('logo.svg')).getAttribute('src')).toMatch(/^data:image\/svg\+xml;base64,/)
    expect(made).toEqual([])
  })

  it('leaves another picture of the grid as it was', async () => {
    served = 'image/png'
    show('photo.png')
    expect(await screen.findByAltText('photo.png')).toHaveAttribute('src', 'blob:made')
    expect(made[0].type).toBe('image/png')
  })

  it('is saved as plain bytes, from the chat and from an address', async () => {
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    served = 'image/svg+xml'
    await triggerDownload({ imageData: btoa('<svg/>'), mimeType: 'image/svg+xml', caption: 'logo' }, 0)
    await triggerDownload({ url: 'https://cdn.example.com/logo.svg' }, 0)
    await waitFor(() => expect(made).toHaveLength(2))
    expect(made.map((b) => b.type)).toEqual(['application/octet-stream', 'application/octet-stream'])
    expect(made.some((b) => isSvgType(b.type))).toBe(false)
  })

  it('past its limit is not drawn', async () => {
    await expect(svgAddress({ size: MAX_SVG_BYTES + 1 } as Blob)).rejects.toThrow('too large')
    expect(await svgAddress(new Blob(['<svg/>']))).toMatch(/^data:image\/svg\+xml;base64,/)
  })

  it('is told by its type alone', () => {
    expect(isSvgType('image/svg+xml; charset=utf-8')).toBe(true)
    expect(isSvgType('image/svg')).toBe(false)
  })
})

describe('a file to save', () => {
  it.each(['image/png', 'image/svg+xml', 'text/html', 'application/xhtml+xml', 'application/pdf', ''])('has no type of its own, whatever its host named (%s)', async (type) => {
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const saved = savedBytes(new Blob(['x'], { type }))
    expect(saved.type).toBe('application/octet-stream')
    expect(await saved.text()).toBe('x')
    served = type
    await triggerDownload({ url: 'https://cdn.example.com/picture' }, 0)
    await triggerDownload({ imageData: btoa('x'), mimeType: type || 'image/jpeg', caption: 'a' }, 0)
    await waitFor(() => expect(made).toHaveLength(2))
    expect(made.map((b) => b.type)).toEqual(['application/octet-stream', 'application/octet-stream'])
  })
})

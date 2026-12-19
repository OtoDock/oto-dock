// ImageLightbox must survive host re-renders with unstable `onClose`
// identities. The history/Android/esc integrations mount ONCE and read the
// latest onClose through a ref — with `[onClose]` deps they re-armed on every
// host re-render (dictation interims, streaming turns), and the history
// effect's cleanup back() raced its own re-pushed entry: one popstate later
// the viewer closed "by itself" (a single synthetic input event is enough).

import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { render } from '@testing-library/react'

import ImageLightbox from '@/components/chat/media/ImageLightbox'
import { triggerDownload } from '@/components/chat/media/imageDownload'
import { onAppToast } from '@/lib/appToasts'
import { STAGE_FRAME } from '@/components/chat/media/stage'
import { installFakeNativeChannel } from '../fixtures/nativeChannel'

describe('ImageLightbox stability under host re-renders', () => {
  it('unstable onClose identity cannot self-close it (one history entry, ever)', async () => {
    const pushSpy = vi.spyOn(window.history, 'pushState')
    const backSpy = vi.spyOn(window.history, 'back').mockImplementation(() => {})
    const closes: number[] = []
    const images = [{ url: 'data:image/png;base64,iVBORw0KGgo=' }]

    const { rerender, unmount } = render(
      <ImageLightbox images={images} onClose={() => closes.push(-1)} />,
    )
    expect(pushSpy).toHaveBeenCalledTimes(1) // the mount entry

    for (let i = 0; i < 25; i++) {
      rerender(<ImageLightbox images={images} onClose={() => closes.push(i)} />)
    }
    await new Promise((r) => setTimeout(r, 20))

    expect(pushSpy).toHaveBeenCalledTimes(1) // NO re-pushes across re-renders
    expect(backSpy).not.toHaveBeenCalled()   // NO cleanup churn while open
    expect(closes).toHaveLength(0)           // never self-closed

    // popstate still closes it — and through the LATEST onClose identity.
    window.dispatchEvent(new PopStateEvent('popstate'))
    expect(closes).toEqual([24])

    unmount()
    pushSpy.mockRestore()
    backSpy.mockRestore()
  })
})

describe('ImageLightbox behind its picture', () => {
  it('is one solid stage, with nothing of the page seen through it', () => {
    const { unmount } = render(<ImageLightbox images={[{ url: 'data:image/png;base64,iVBORw0KGgo=' }]} onClose={() => {}} />)
    const viewer = document.querySelector<HTMLElement>('[data-viewer]')!
    const around = viewer.closest<HTMLElement>('.fixed')!
    for (const el of [viewer, around]) expect(el.className.split(/\s+/).filter((c) => c.startsWith('bg-'))).toEqual([STAGE_FRAME])
    expect(STAGE_FRAME).not.toContain('/')
    unmount()
  })
})

// In the Android app an inline image is saved through the app's channel
// (blob: URLs cannot reach the DownloadManager): the header names the file and
// its type, the base64 rides as the body.
describe('ImageLightbox download in the Android app', () => {
  it('posts the image on the channel instead of a blob download', async () => {
    const ch = installFakeNativeChannel()
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    try {
      await triggerDownload({ imageData: 'iVBORw0KGgo=', mimeType: 'image/png', caption: 'Site plan' }, 0)
      expect(ch.posted).toEqual([
        { m: 'saveImageFromBase64', a: ['Site_plan.png', 'image/png'], body: 'iVBORw0KGgo=' },
      ])
      expect(click).not.toHaveBeenCalled()
    } finally {
      click.mockRestore()
      ch.uninstall()
    }
  })
})

// When the fetch fails the download opens the address in a new window: only an
// address the dashboard's own link check passes, never one a session chose
// with another scheme.
describe('a picture download whose fetch fails', () => {
  const said: string[] = []
  let stop = () => {}
  beforeEach(() => { said.length = 0; stop = onAppToast((t) => said.push(t.title)) })
  afterEach(() => stop())

  async function fallback(img: { url?: string; downloadUrl?: string }) {
    vi.stubGlobal('fetch', vi.fn(() => Promise.reject(new Error('blocked'))))
    const open = vi.spyOn(window, 'open').mockImplementation(() => null)
    try {
      await triggerDownload(img, 0)
      return open.mock.calls
    } finally {
      open.mockRestore()
      vi.unstubAllGlobals()
    }
  }

  it('opens a web address', async () => {
    expect(await fallback({ url: 'https://cdn.example.com/a.png' })).toEqual([
      ['https://cdn.example.com/a.png', '_blank', 'noopener'],
    ])
    expect(said).toEqual([])
  })

  it('opens nothing for an address of another scheme, and says so', async () => {
    expect(await fallback({ url: 'javascript:alert(1)' })).toEqual([])
    expect(await fallback({ url: 'https://cdn.example.com/a.png', downloadUrl: 'javascript:alert(1)' })).toEqual([])
    expect(await fallback({ url: 'data:text/html,hi' })).toEqual([])
    expect(said).toEqual(Array(3).fill('The picture could not be downloaded.'))
  })
})

// Every place shows a picture or a PDF in the viewer, through the link its
// own Download uses, and an Office file still in the editor: the workspace
// preview (also a file an app opens and a file chip), the document pane's
// frame (Live by the push's link, a version by the link "Download this
// version" prepares, Refresh, a file or a version gone), and the chat's
// gallery. A PDF is its own kind, not an Office document.
import { createRef, useEffect } from 'react'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

/** What the PDF half was handed, each once, and how often it was set up. */
const handed: string[] = []
let setUp = 0
vi.mock('@/components/viewer/PdfContent', () => ({
  default: function FakePdf(p: { link: string; revision: number; file: { validator: string } | null }) {
    useEffect(() => { setUp++ }, [])
    const now = `${p.link} ${p.file?.validator ?? 'whole'}`
    if (handed[handed.length - 1] !== now) handed.push(now)
    return <div data-testid="pdf" data-link={p.link} data-revision={p.revision} data-whole={String(p.file === null)} />
  },
}))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ authConfig: null, user: { sub: 'me' } }) }))

import ChatFilePreview from '@/components/chat/media/ChatFilePreview'
import FilePreviewBody from '@/components/workspace/FilePreviewBody'
import DisplayFile from '@/components/chat/media/DisplayFile'
import DocumentFrame, { type DocumentFrameHandle } from '@/components/chat/media/DocumentFrame'
import ImageLightbox from '@/components/chat/media/ImageLightbox'
import { IMAGE_EXTENSIONS, PDF_EXTENSIONS, getFileKind } from '@/lib/fileTypes'
import { PICTURE_TYPES, RARE_PICTURES, viewerKind } from '@/components/viewer/viewerSource'
import { matchesFile } from '@/lib/fileUpdates'

let fetched: Array<{ url: string; method: string; range: string | null; body: string }>
let answer: (url: string, method: string) => Response

beforeEach(() => {
  handed.length = 0
  setUp = 0
  fetched = []
  answer = (_url, _method) => new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100', ETag: '"one"' } })
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    fetched.push({ url, method, range: new Headers(init?.headers).get('Range'), body: String(init?.body ?? '') })
    return answer(url, method)
  }))
  vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:x'), revokeObjectURL: vi.fn() }))
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

const node = (name: string, path = `workspace/${name}`) => ({ name, path, type: 'file' as const, size: 10, modified: '' })

describe('the file kinds', () => {
  it('gives a PDF a kind of its own, and keeps Office files for the editor', () => {
    expect(getFileKind('plan.PDF')).toBe('pdf')
    expect(getFileKind('photo.jpg')).toBe('image')
    expect(getFileKind('report.docx')).toBe('document')
    expect(getFileKind('sheet.xlsx')).toBe('document')
  })

  it('shows every picture ending it has a type for, the PDF, and nothing else', () => {
    expect(Object.keys(PICTURE_TYPES).sort()).toEqual([...IMAGE_EXTENSIONS].sort())
    for (const ext of IMAGE_EXTENSIONS) expect(viewerKind(`a${ext}`)).toBe('picture')
    for (const ext of PDF_EXTENSIONS) expect(viewerKind(`a${ext.toUpperCase()}`)).toBe('pdf')
    for (const name of ['a.avif', 'a.heic', 'a.ico', 'a.docx', 'a.mp4', 'pdf']) expect(viewerKind(name)).toBeNull()
    for (const ext of RARE_PICTURES) expect(IMAGE_EXTENSIONS.has(ext)).toBe(true)
  })

  it('matches a change by the file id, else by its agent and path', () => {
    expect(matchesFile({ agent_slug: 'a', rel_path: 'x', file_id: 'f1' }, { fileId: 'f1' })).toBe(true)
    expect(matchesFile({ agent_slug: 'a', rel_path: 'x', file_id: 'f2' }, { fileId: 'f1', agentSlug: 'a', relPath: 'x' })).toBe(false)
    expect(matchesFile({ agent_slug: 'a', rel_path: 'workspace/p.pdf' }, { agentSlug: 'a', relPath: 'workspace/p.pdf' })).toBe(true)
    expect(matchesFile({ agent_slug: 'b', rel_path: 'workspace/p.pdf' }, { agentSlug: 'a', relPath: 'workspace/p.pdf' })).toBe(false)
  })
})

describe('the workspace preview (also a file an app opens, a file chip)', () => {
  it.each([['plan.pdf', 'pdf'], ['photo.png', 'picture'], ['logo.svg', 'picture']])(
    'shows %s in the viewer through the preview\'s own Download link', async (name, kind) => {
      render(<FilePreviewBody agent="a1" node={node(name)} canWrite onClose={() => {}} />)
      await waitFor(() => expect(document.querySelector(`[data-viewer="${kind}"]`)).not.toBeNull())
      await waitFor(() => expect(fetched[0]).toMatchObject({ url: `/v1/agents/a1/files/workspace/${name}?download=true`, range: 'bytes=0-0' }))
      expect(fetched.some((f) => f.url.includes('wopi-url'))).toBe(false)
    })

  it('shows a knowledge PDF too, through the same link and its check', async () => {
    render(<FilePreviewBody agent="a1" node={node('guide.pdf', 'knowledge/guide.pdf')} canWrite={false} onClose={() => {}} />)
    await waitFor(() => expect(fetched[0]?.url).toBe('/v1/agents/a1/files/knowledge/guide.pdf?download=true'))
  })

  it('shows a file chip\'s PDF in the viewer, the one that was download only too', async () => {
    const resolved = { agent: 'a1', path: 'knowledge/guide.pdf', filename: 'guide.pdf', size: 10, previewable: false }
    render(<ChatFilePreview resolved={resolved as never} onClose={() => {}} />)
    expect(await screen.findByTestId('pdf')).toHaveAttribute('data-link', '/v1/agents/a1/files/knowledge/guide.pdf?download=true')
    expect(fetched.some((f) => f.url.includes('wopi-url'))).toBe(false)
  })

  it('keeps a Word file in the editor', async () => {
    answer = () => new Response(JSON.stringify({ wopi_url: 'http://localhost/collabora/x', access_token: 't', access_token_ttl: 1 }), { status: 200 })
    render(<FilePreviewBody agent="a1" node={node('memo.docx')} canWrite onClose={() => {}} />)
    await waitFor(() => expect(fetched.some((f) => f.url === '/v1/documents/wopi-url' && f.method === 'POST')).toBe(true))
    expect(document.querySelector('[data-viewer]')).toBeNull()
  })
})

describe('a file card in the chat', () => {
  const TOK = 'A'.repeat(20) + 'b_-'.repeat(7) + 'z'.repeat(2)
  const LINK = `/v1/media/${TOK}?download=1`
  const card = (name: string, link = LINK) => render(<DisplayFile filename={name} downloadUrl={link} description="For the crew" />)
  const opener = (name: string) => screen.queryByRole('link', { name: `Open ${name}` })

  it.each([['plan.pdf', 'pdf'], ['Photo.JPG', 'picture'], ['logo.svg', 'picture']])('opens %s in the viewer on the card\'s own link, and reads nothing else', async (name, kind) => {
    card(name)
    expect(opener(name)).toHaveAccessibleDescription('For the crew')
    expect(document.querySelector('[data-viewer]')).toBeNull()
    expect(fetched).toEqual([])
    expect(fireEvent.click(opener(name)!)).toBe(false)
    await waitFor(() => expect(document.querySelector(`[data-viewer="${kind}"]`)).not.toBeNull())
    await waitFor(() => expect(fetched.length).toBeGreaterThan(0))
    if (kind === 'pdf') expect(await screen.findByTestId('pdf')).toHaveAttribute('data-link', LINK)
    expect(new Set(fetched.map((f) => f.url))).toEqual(new Set([LINK]))
    expect(fetched.every((f) => f.method === 'GET')).toBe(true)
    // Its Download is in the preview's head, and closing leaves the card.
    const head = screen.getByTitle('Download')
    expect(head).toHaveAttribute('href', `${LINK}&fn=${name}`)
    fireEvent.click(screen.getByTitle('Close'))
    expect(document.querySelector('[data-viewer]')).toBeNull()
    expect(opener(name)).not.toBeNull()
  })

  it.each([
    ['an Office file', 'budget.xlsx', LINK],
    ['a file of no kind', 'notes', LINK],
    ['a picture only some browsers could show', 'photo.avif', LINK],
    ['a shared chat\'s copy', 'plan.pdf', '/v1/shares/s1/media/abc'],
    ['an address that is no file of this install', 'plan.pdf', 'https://example.com/plan.pdf'],
    ['a script', 'plan.pdf', 'javascript:alert(1)'],
  ])('is a download alone for %s', (_n, name, link) => {
    card(name, link)
    expect(opener(name)).toBeNull()
    expect(screen.getAllByText(/Download/)).toHaveLength(1)
    fireEvent.click(document.querySelector('[data-file-card] a, a[data-file-card]')!)
    expect(document.querySelector('[data-viewer]')).toBeNull()
  })

  it('leaves a click with a key held, and a middle click, to the browser', () => {
    card('plan.pdf')
    for (const more of [{ ctrlKey: true }, { metaKey: true }, { shiftKey: true }, { altKey: true }, { button: 1 }]) {
      expect(fireEvent.click(opener('plan.pdf')!, more)).toBe(true)
    }
    expect(document.querySelector('[data-viewer]')).toBeNull()
  })

  it('closes with Back, the browser\'s and the apps\', and holds Back only while it is open', async () => {
    const w = window as unknown as { __otodockLightboxActive?: boolean; __otodockLightboxClose?: () => void }
    card('plan.pdf')
    expect(w.__otodockLightboxActive).not.toBe(true)
    fireEvent.click(opener('plan.pdf')!)
    expect(await screen.findByTestId('pdf')).toBeInTheDocument()
    act(() => { window.dispatchEvent(new PopStateEvent('popstate')) })
    expect(document.querySelector('[data-viewer]')).toBeNull()
    expect(w.__otodockLightboxActive).toBe(false)
    fireEvent.click(opener('plan.pdf')!)
    await screen.findByTestId('pdf')
    expect(w.__otodockLightboxActive).toBe(true)
    act(() => w.__otodockLightboxClose!())
    expect(document.querySelector('[data-viewer]')).toBeNull()
    expect(w.__otodockLightboxActive).toBe(false)
  })

  it('says in the viewer what its link answers, and offers the download', async () => {
    answer = () => new Response('{"detail":"gone"}', { status: 404 })
    card('plan.pdf')
    fireEvent.click(opener('plan.pdf')!)
    expect(await screen.findByText('This file is no longer there.')).toBeInTheDocument()
    expect(screen.queryByTestId('pdf')).toBeNull()
  })
})

describe('the document pane\'s frame', () => {
  const frame = (over: Partial<React.ComponentProps<typeof DocumentFrame>> = {}) => {
    const ref = createRef<DocumentFrameHandle>()
    const at = (more: Partial<React.ComponentProps<typeof DocumentFrame>> = {}) => (
      <DocumentFrame ref={ref} chatId="c1" fileId="f1" filename="drawing.pdf" snapshotId={null} shown
        downloadUrl="/v1/media/live" {...over} {...more} />
    )
    const r = render(at())
    return { ref, ...r, again: (more: Partial<React.ComponentProps<typeof DocumentFrame>>) => r.rerender(at(more)) }
  }

  it('shows a live PDF in the viewer through the push\'s own link, view only, and mints no editor token', async () => {
    const onPermissions = vi.fn()
    frame({ onPermissions })
    expect(await screen.findByTestId('pdf')).toHaveAttribute('data-link', '/v1/media/live')
    expect(onPermissions).toHaveBeenCalledWith('view')
    expect(fetched.some((f) => f.url.includes('wopi-url'))).toBe(false)
  })

  it('leaves and saves at once, and Refresh reads the file again', async () => {
    const { ref } = frame()
    await screen.findByTestId('pdf')
    expect(await ref.current!.leave()).toBe(true)
    expect(await ref.current!.save()).toBe(true)
    const probes = fetched.filter((f) => f.range).length
    act(() => ref.current!.refresh())
    await waitFor(() => expect(fetched.filter((f) => f.range).length).toBeGreaterThan(probes))
  })

  it('shows a version through the link "Download this version" prepares, read whole', async () => {
    answer = (url, method) => url === '/v1/documents/download' && method === 'POST'
      ? new Response(JSON.stringify({ download_url: '/v1/media/v1copy?download=1', filename: 'drawing.pdf' }), { status: 200 })
      : new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100', ETag: '"one"' } })
    frame({ snapshotId: 's1' })
    expect(await screen.findByTestId('pdf')).toHaveAttribute('data-link', '/v1/media/v1copy?download=1')
    const post = fetched.find((f) => f.url === '/v1/documents/download')!
    expect(JSON.parse(post.body)).toEqual({ chat_id: 'c1', file_id: 'f1', snapshot_id: 's1', format: '' })
    expect(screen.getByTestId('pdf')).toHaveAttribute('data-whole', 'true')
  })

  it('opens the live file as itself when it comes back from a version', async () => {
    answer = (url, method) => url === '/v1/documents/download' && method === 'POST'
      ? new Response(JSON.stringify({ download_url: '/v1/media/v1copy?download=1', filename: 'drawing.pdf' }), { status: 200 })
      : new Response('x', { status: 206, headers: url.includes('v1copy')
        ? { 'Content-Range': 'bytes 0-0/100', ETag: '"version"' } : { 'Content-Range': 'bytes 0-0/900', ETag: '"live"' } })
    const { again } = frame({ snapshotId: 's1' })
    expect(await screen.findByTestId('pdf')).toHaveAttribute('data-link', '/v1/media/v1copy?download=1')
    act(() => again({ snapshotId: null }))
    await waitFor(() => expect(screen.getByTestId('pdf')).toHaveAttribute('data-link', '/v1/media/live'))
    expect(handed).toEqual(['/v1/media/v1copy?download=1 whole', '/v1/media/live "live"'])
  })

  it('keeps its pages, find and the password typed over a push, whose link is always a new one', async () => {
    answer = (url) => new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/900', ETag: `"${url}"` } })
    const { again } = frame({ downloadUrl: '/v1/media/push-1' })
    await screen.findByTestId('pdf')
    for (const n of [2, 3]) {
      act(() => again({ downloadUrl: `/v1/media/push-${n}` }))
      // Never taken down: what it holds (find, the password) goes on.
      expect(screen.getByTestId('pdf')).toBeInTheDocument()
      await waitFor(() => expect(screen.getByTestId('pdf')).toHaveAttribute('data-link', `/v1/media/push-${n}`))
    }
    expect(setUp).toBe(1)
    expect(handed).toEqual([1, 2, 3].map((n) => `/v1/media/push-${n} "/v1/media/push-${n}"`))
  })

  it('reads a live file by ranges, never whole', async () => {
    frame()
    expect(await screen.findByTestId('pdf')).toHaveAttribute('data-whole', 'false')
  })

  it('withdraws a version it no longer shows: another one picked, Live, and the pane gone', async () => {
    const signals = new Map<string, AbortSignal>()
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => {
      if (init?.method !== 'POST') return Promise.resolve(new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100', ETag: '"one"' } }))
      signals.set((JSON.parse(String(init.body)) as { snapshot_id: string }).snapshot_id, init.signal!)
      return new Promise((_, reject) => { init.signal!.addEventListener('abort', () => reject(init.signal!.reason)) })
    }))
    const onVersionGone = vi.fn()
    const { again, unmount } = frame({ snapshotId: 's1', onVersionGone })
    await waitFor(() => expect(signals.get('s1')).toBeDefined())
    act(() => again({ snapshotId: 's2' }))
    await waitFor(() => expect(signals.get('s2')).toBeDefined())
    expect(signals.get('s1')!.aborted).toBe(true)
    expect(signals.get('s2')!.aborted).toBe(false)
    act(() => again({ snapshotId: null }))
    expect(signals.get('s2')!.aborted).toBe(true)
    act(() => again({ snapshotId: 's3' }))
    await waitFor(() => expect(signals.get('s3')).toBeDefined())
    unmount()
    expect(signals.get('s3')!.aborted).toBe(true)
  })

  it('says nothing of a version that was withdrawn', async () => {
    let fail: (e: unknown) => void = () => {}
    vi.stubGlobal('fetch', vi.fn((_url: string, init?: RequestInit) => (init?.method === 'POST'
      ? new Promise((_, reject) => { fail = reject })
      : Promise.resolve(new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100', ETag: '"one"' } })))))
    const { again } = frame({ snapshotId: 's1' })
    act(() => again({ snapshotId: null }))
    await screen.findByTestId('pdf')
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await act(async () => { fail(new DOMException('left', 'AbortError')); await vi.advanceTimersByTimeAsync(5) })
    act(() => again({ snapshotId: 's1' }))
    expect(screen.queryByText('The document could not be opened.')).toBeNull()
  })

  it('shows a live file behind a new link, whatever stopped the last one', async () => {
    answer = (url) => (url === '/v1/media/live' ? new Response('{"detail":"gone"}', { status: 404 })
      : new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100', ETag: '"one"' } }))
    const { again } = frame()
    expect(await screen.findByText('This file is no longer there.')).toBeInTheDocument()
    act(() => again({ downloadUrl: '/v1/media/live-2' }))
    expect(await screen.findByTestId('pdf')).toHaveAttribute('data-link', '/v1/media/live-2')
    expect(screen.queryByText('This file is no longer there.')).toBeNull()
  })

  it('says a live file is gone, and a version is gone', async () => {
    answer = () => new Response('{"detail":"gone"}', { status: 404 })
    const onLiveGone = vi.fn()
    const r = frame({ onLiveGone })
    await waitFor(() => expect(onLiveGone).toHaveBeenCalled())
    r.unmount()
    const onVersionGone = vi.fn()
    frame({ snapshotId: 's9', onVersionGone })
    await waitFor(() => expect(onVersionGone).toHaveBeenCalled())
  })

  it('shows a picture a turn shows in the viewer, through the push\'s own link', async () => {
    frame({ filename: 'photo.jpg' })
    const img = await screen.findByAltText('photo.jpg')
    expect(img).toHaveAttribute('src', 'blob:x')
    expect(fetched.map((f) => f.url)).toEqual(['/v1/media/live', '/v1/media/live'])
    expect(document.querySelector('[data-viewer="picture"]')).not.toBeNull()
  })

  it('shows a live file again once it is back: a push after it was gone, and Refresh', async () => {
    answer = () => new Response('{"detail":"gone"}', { status: 404 })
    const onLiveGone = vi.fn()
    const { ref, again } = frame({ onLiveGone })
    expect(await screen.findByText('This file is no longer there.')).toBeInTheDocument()
    answer = () => new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100', ETag: '"one"' } })
    act(() => again({ pushed: { generation: Date.now() + 1000 } as never }))
    expect(await screen.findByTestId('pdf')).toBeInTheDocument()
    expect(screen.queryByText('This file is no longer there.')).toBeNull()
    answer = () => new Response('{"detail":"gone"}', { status: 404 })
    act(() => ref.current!.refresh())
    expect(await screen.findByText('This file is no longer there.')).toBeInTheDocument()
    answer = () => new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100', ETag: '"one"' } })
    act(() => ref.current!.refresh())
    expect(await screen.findByTestId('pdf')).toBeInTheDocument()
  })

  it('shows a version after Retry when it could not be prepared, and prepares it again when its copy is gone', async () => {
    const prepared = () => new Response(JSON.stringify({ download_url: '/v1/media/v1copy?download=1', filename: 'drawing.pdf' }), { status: 200 })
    const bytes = () => new Response('x', { status: 206, headers: { 'Content-Range': 'bytes 0-0/100', ETag: '"one"' } })
    answer = (_url, method) => (method === 'POST' ? new Response('{"detail":"busy"}', { status: 503 }) : bytes())
    const { again } = frame({ snapshotId: 's1' })
    expect(await screen.findByText('The document could not be opened.')).toBeInTheDocument()
    answer = (_url, method) => (method === 'POST' ? prepared() : bytes())
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Retry' })) })
    expect(await screen.findByTestId('pdf')).toBeInTheDocument()
    expect(screen.queryByText('The document could not be opened.')).toBeNull()
    // The copy of another version went before it was read: Retry makes another.
    answer = (_url, method) => (method === 'POST' ? prepared() : new Response('{}', { status: 404 }))
    act(() => again({ snapshotId: 's2' }))
    expect(await screen.findByText('The document could not be opened.')).toBeInTheDocument()
    answer = (_url, method) => (method === 'POST' ? prepared() : bytes())
    act(() => { fireEvent.click(screen.getByRole('button', { name: 'Retry' })) })
    expect(await screen.findByTestId('pdf')).toBeInTheDocument()
  })

  it('says a version over the limit is too large, with no Retry', async () => {
    answer = (_url, method) => (method === 'POST' ? new Response('{"detail":"too large"}', { status: 413 }) : new Response('x'))
    const onVersionGone = vi.fn()
    frame({ snapshotId: 's1', onVersionGone })
    expect(await screen.findByText('This file is too large to show here.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Retry' })).toBeNull()
    expect(onVersionGone).not.toHaveBeenCalled()
  })

  it('keeps an Excel file in the editor', async () => {
    answer = () => new Response(JSON.stringify({ wopi_url: 'http://localhost/collabora/x', access_token: 't', access_token_ttl: 1 }), { status: 200 })
    frame({ filename: 'budget.xlsx' })
    await waitFor(() => expect(fetched.some((f) => f.url.startsWith('/v1/documents/preview-wopi-url'))).toBe(true))
    expect(document.querySelector('[data-viewer]')).toBeNull()
  })
})

describe('the chat\'s gallery', () => {
  const pics = [{ url: 'https://cdn.example.com/a.png', caption: 'First' }, { url: 'https://cdn.example.com/b.png', caption: 'Second' }]

  it('shows the picture in the viewer with its zoom, and changes it at the fit', async () => {
    render(<ImageLightbox images={pics} onClose={() => {}} />)
    const first = await screen.findByAltText('First')
    expect(first).toHaveAttribute('src', 'https://cdn.example.com/a.png')
    Object.defineProperty(first, 'naturalWidth', { value: 40 })
    Object.defineProperty(first, 'naturalHeight', { value: 30 })
    fireEvent.load(first)
    expect(screen.getByRole('button', { name: 'Zoom in' })).toBeInTheDocument()
    expect(document.activeElement).toBe(screen.getByRole('region', { name: 'First' }))
    fireEvent.keyDown(screen.getByRole('region', { name: 'First' }), { key: 'ArrowRight' })
    expect(await screen.findByAltText('Second')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Previous picture' }))
    expect(await screen.findByAltText('First')).toBeInTheDocument()
    expect(fetched).toEqual([])
  })

  it('gives the focus back to what opened it, and keeps the keys on each picture', async () => {
    const opener = document.createElement('button')
    document.body.appendChild(opener)
    opener.focus()
    const r = render(<ImageLightbox images={pics} onClose={() => {}} />)
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('region', { name: 'First' })))
    fireEvent.keyDown(screen.getByRole('region', { name: 'First' }), { key: 'ArrowRight' })
    await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('region', { name: 'Second' })))
    r.unmount()
    await waitFor(() => expect(document.activeElement).toBe(opener))
    opener.remove()
  })

  it('draws the ring around the picture only when a key opened it', async () => {
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    const ringOn = (el: HTMLElement) => {
      const call = focus.mock.calls.findIndex((_, i) => focus.mock.contexts[i] === el)
      return (focus.mock.calls[call]?.[0] as FocusOptions & { focusVisible?: boolean } | undefined)?.focusVisible
    }
    for (const byKey of [false, true]) {
      focus.mockClear()
      const opener = document.createElement('button')
      document.body.appendChild(opener)
      opener.focus()
      vi.spyOn(opener, 'matches').mockImplementation((sel: string) => (sel === ':focus-visible' ? byKey : false))
      const r = render(<ImageLightbox images={pics} onClose={() => {}} />)
      const region = await screen.findByRole('region', { name: 'First' })
      await waitFor(() => expect(document.activeElement).toBe(region))
      expect(ringOn(region)).toBe(byKey)
      r.unmount()
      opener.remove()
    }
    focus.mockRestore()
  })
})

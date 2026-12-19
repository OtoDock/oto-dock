import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { createRef, type ReactElement } from 'react'

// The document pane's editor (DocumentFrame): where each load gets its
// token (a pushed one traded at the renewal route, else a mint; never persisted),
// what it says when nothing can open, the editor-origin notice, the save a
// leave waits for, the focus a booting editor hands back, and (with the
// real reload hook) what a change of the file does to the document on show.

const h = vi.hoisted(() => ({
  authConfig: null as null | { collabora_origin?: string },
  user: null as null | { sub: string },
  modified: false,
  reloadAvailable: false,
  frameWindow: null as Window | null,
  /** The real useCollaboraLiveReload for this test. */
  realHook: false,
  /** The renewal route: a pushed pass comes back as itself unless a test says. */
  renew: (token: string): Promise<unknown> => Promise.resolve({ token, ttl: 9, permissions: 'edit' }),
}))

vi.mock('@/hooks/useCollaboraIdle', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/hooks/useCollaboraIdle')>()
  return { ...real, renewPass: (token: string) => h.renew(token) }
})

vi.mock('@/hooks/useCollaboraLiveReload', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/hooks/useCollaboraLiveReload')>()
  return {
    useCollaboraLiveReload: (args: { fileId?: string; reload: () => void }) => (h.realHook
      ? real.useCollaboraLiveReload(args)
      : fakeReloadHook(args)),
  }
})

function fakeReloadHook(args: { reload: () => void }) {
  return {
    iframeRef: {
      el: null as unknown,
      get current() { return h.frameWindow ? { contentWindow: h.frameWindow } : this.el },
      set current(v: unknown) { this.el = v },
    },
    get reloadAvailable() { return h.reloadAvailable },
    doReload: () => args.reload(),
    clearReload: () => { h.reloadAvailable = false },
    modifiedRef: { get current() { return h.modified }, set current(v: boolean) { h.modified = v } },
  }
}
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ authConfig: h.authConfig, user: h.user }) }))

import DocumentFrame, {
  FOCUS_AFTER_LOAD_MS, LEAVE_SAVE_TIMEOUT_MS, RELOAD_DEDUPE_MS, SEND_SAVE_TIMEOUT_MS, type DocumentFrameHandle,
} from '@/components/chat/media/DocumentFrame'
import { IDLE_ANSWER_TIMEOUT_MS, RENEW_RETRY_MS } from '@/hooks/useCollaboraIdle'
import type { PushedDocument } from '@/store/documentPaneStore'
import { emitFileUpdate, emitRefusedSave } from '@/lib/fileUpdates'
import {
  BAR_KEPT, BAR_NOT_KEPT, BAR_OPEN_NEW, BAR_OVERWRITE, BAR_SAVE_OVERWRITE, BAR_SAYS, RENEW_REFUSED, useDocumentChanged,
} from '@/components/chat/media/documentChanged'
import { canReloadNow } from '@/lib/buildId'

const ORIGIN = window.location.origin
/** A pushed WOPI token minted for ``sub`` (the claims the pane reads), its
 * payload base64url without padding as the server writes it. */
const pushToken = (sub: string, n = '') => {
  const payload = btoa(JSON.stringify({ user_sub: sub, permissions: 'edit' }))
    .replace(/=+$/, '').replace(/\+/g, '-').replace(/\//g, '_')
  return `h.${payload}.s${n}`
}
const PUSH_TOK = pushToken('me')
const PUSH_TOK_2 = pushToken('me', '2')
const PUSH_TOK_3 = pushToken('me', '3')
const pushedDoc = (over: Partial<PushedDocument> = {}): PushedDocument => ({
  fileId: 'f1', filename: 'report.docx', wopiUrl: `${ORIGIN}/collabora/browser/dist/cool.html?WOPISrc=x`,
  accessToken: PUSH_TOK, accessTokenTtl: 9, downloadUrl: '/v1/media/f1', generation: Date.now(), ...over,
})

function renderFrame(props: Partial<Parameters<typeof DocumentFrame>[0]> = {}) {
  const ref = createRef<DocumentFrameHandle>()
  const utils = render(
    <DocumentFrame ref={ref} chatId="c1" fileId="f1" filename="report.docx" snapshotId={null} shown {...props} />,
  )
  return { ...utils, ref }
}

/** The pushed pass's trade at the renewal route, and the load after it. */
const settle = () => act(async () => { for (let i = 0; i < 4; i++) await Promise.resolve() })

const fetchOk = (body: object) => vi.fn(async (_url: string) => ({ ok: true, status: 200, json: async () => body }))
const fetchStatus = (status: number) => vi.fn(async () => ({ ok: false, status, json: async () => ({}) }))
const posted = () => (document.querySelector('form input[name="access_token"]') as HTMLInputElement | null)?.value

beforeEach(() => {
  h.authConfig = null
  h.user = { sub: 'me' }
  h.modified = false
  h.reloadAvailable = false
  h.frameWindow = null
  h.realHook = false
  h.renew = (token: string) => Promise.resolve({ token, ttl: 9, permissions: 'edit' })
  vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(() => {})
})
afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('DocumentFrame: the token of each load', () => {
  it('a pushed pass is traded at the renewal route before its load, never posted as it came', async () => {
    const fetchMock = fetchOk({})
    vi.stubGlobal('fetch', fetchMock)
    const traded: string[] = []
    h.renew = (token) => { traded.push(token); return Promise.resolve({ token: 'traded', ttl: 9, permissions: 'view' }) }
    const onPermissions = vi.fn()
    renderFrame({ pushed: pushedDoc(), onPermissions })
    expect(posted()).toBeUndefined()
    await settle()
    expect(traded).toEqual([PUSH_TOK])
    expect(fetchMock).not.toHaveBeenCalled()
    expect(posted()).toBe('traded')
    expect(onPermissions).toHaveBeenLastCalledWith('view')
  })

  it('a push of any age is traded; a load with no push mints through the chat-scoped route', async () => {
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'minted' })
    vi.stubGlobal('fetch', fetchMock)
    const { unmount } = renderFrame({ pushed: pushedDoc({ generation: Date.now() - 16 * 60 * 60 * 1000 }) })
    await settle()
    expect(posted()).toBe(PUSH_TOK)
    expect(fetchMock).not.toHaveBeenCalled()
    unmount()
    renderFrame()
    await vi.waitFor(() => expect(posted()).toBe('minted'))
    expect(String(fetchMock.mock.calls[0][0])).toContain('/v1/documents/preview-wopi-url?chat_id=c1&file_id=f1')
  })

  it('a refused trade opens what the person may do now; one with no answer is asked again', async () => {
    h.renew = () => Promise.resolve('refused')
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'reader', permissions: 'view' })
    vi.stubGlobal('fetch', fetchMock)
    const onPermissions = vi.fn()
    const first = renderFrame({ pushed: pushedDoc(), onPermissions })
    await vi.waitFor(() => expect(posted()).toBe('reader'))
    expect(String(fetchMock.mock.calls[0][0])).toContain('/v1/documents/preview-wopi-url?chat_id=c1&file_id=f1')
    expect(onPermissions).toHaveBeenLastCalledWith('view')
    first.unmount()
    vi.stubGlobal('fetch', fetchStatus(403))
    const second = renderFrame({ pushed: pushedDoc() })
    await vi.waitFor(() => expect(screen.getByText(RENEW_REFUSED)).toBeInTheDocument())
    expect(posted()).toBeUndefined()
    second.unmount()
    vi.useFakeTimers()
    const answers: unknown[] = [null, { token: 'second-try', ttl: 9, permissions: 'edit' }]
    h.renew = () => Promise.resolve(answers.shift())
    renderFrame({ pushed: pushedDoc() })
    await settle()
    expect(posted()).toBeUndefined()
    await act(async () => { await vi.advanceTimersByTimeAsync(RENEW_RETRY_MS) })
    await settle()
    expect(posted()).toBe('second-try')
  })

  it('a document over one save opens to read only and the pane says why, minted or traded', async () => {
    const said = 'This document is larger than 1 GB. You can read it, but not edit it.'
    vi.stubGlobal('fetch', fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'reader', permissions: 'view',
      read_only_over: 1024 ** 3 }))
    const minted = renderFrame()
    await vi.waitFor(() => expect(screen.getByText(said)).toBeInTheDocument())
    minted.unmount()
    h.renew = () => Promise.resolve({ token: 'traded', ttl: 9, permissions: 'view', readOnlyOver: 1024 * 1024 })
    renderFrame({ pushed: pushedDoc() })
    await vi.waitFor(() => expect(screen.getByText('This document is larger than 1.0 MB. You can read it, but not edit it.')).toBeInTheDocument())
  })

  it("a pushed token whose payload needs base64url's own letters still names its person", async () => {
    // This sub's payload encodes with both "-" and "_" in base64url.
    const sub = 'local:a?>b~'
    const token = pushToken(sub)
    expect(token).toMatch(/-/)
    expect(token).toMatch(/_/)
    h.user = { sub }
    const fetchMock = fetchOk({})
    vi.stubGlobal('fetch', fetchMock)
    renderFrame({ pushed: pushedDoc({ accessToken: token }) })
    await settle()
    expect(fetchMock).not.toHaveBeenCalled()
    expect(posted()).toBe(token)
  })

  it('a pushed token that names another person, or nobody, is never posted: the load mints', async () => {
    // The editor relay admits only a token minted for the signed-in
    // person: a teammate's token, the agent's, an agent-scope run's push
    // (none), a signed-out page.
    for (const [token, user] of [
      [pushToken('someone-else'), { sub: 'me' }], [pushToken('agent'), { sub: 'me' }],
      [undefined, { sub: 'me' }], ['not-a-jwt', { sub: 'me' }], [PUSH_TOK, null],
      [`h.${btoa('{"permissions":"edit"}').replace(/=+$/, '')}.s`, { sub: 'me' }],
    ] as const) {
      h.user = user
      const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'minted' })
      vi.stubGlobal('fetch', fetchMock)
      const { unmount } = renderFrame({ pushed: pushedDoc({ accessToken: token }) })
      await settle()
      await vi.waitFor(() => expect(posted()).toBe('minted'))
      expect(fetchMock).toHaveBeenCalledTimes(1)
      unmount()
    }
    // A failed mint never falls back to a token for someone else.
    h.user = { sub: 'me' }
    vi.stubGlobal('fetch', fetchStatus(500))
    renderFrame({ pushed: pushedDoc({ accessToken: pushToken('someone-else') }) })
    await settle()
    await vi.waitFor(() => expect(screen.getByText('The document could not be opened.')).toBeInTheDocument())
    expect(posted()).toBeUndefined()
  })

  it('a version mints a read-only snapshot token', async () => {
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'view' })
    vi.stubGlobal('fetch', fetchMock)
    renderFrame({ snapshotId: 's9', pushed: pushedDoc() })
    await settle()
    await vi.waitFor(() => expect(posted()).toBe('view'))
    expect(String(fetchMock.mock.calls[0][0])).toContain('/v1/documents/snapshot-wopi-url?chat_id=c1&snapshot_id=s9')
  })

  it('a failed mint falls back to a pushed token, else says so with Retry', async () => {
    vi.stubGlobal('fetch', fetchStatus(500))
    const old = pushedDoc({ generation: Date.now() - 60 * 60 * 1000 })
    const { unmount } = renderFrame({ pushed: old })
    await settle()
    await vi.waitFor(() => expect(posted()).toBe(PUSH_TOK))
    unmount()
    renderFrame()
    await settle()
    await vi.waitFor(() => expect(screen.getByText('The document could not be opened.')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument()
  })

  it('a Live 404 and a version 404 report the file or the copy gone', async () => {
    vi.stubGlobal('fetch', fetchStatus(404))
    const onLiveGone = vi.fn()
    const { unmount } = renderFrame({ onLiveGone })
    await settle()
    await vi.waitFor(() => expect(onLiveGone).toHaveBeenCalled())
    expect(screen.getByText('This file is no longer there.')).toBeInTheDocument()
    unmount()
    const onVersionGone = vi.fn()
    renderFrame({ snapshotId: 's1', onVersionGone })
    await settle()
    await vi.waitFor(() => expect(onVersionGone).toHaveBeenCalled())
  })

  it('a refresh loads again and re-decides the source', async () => {
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'minted' })
    vi.stubGlobal('fetch', fetchMock)
    const { ref } = renderFrame()
    await settle()
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
    act(() => ref.current!.refresh())
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(2))
  })
})

describe('DocumentFrame: the editor origin', () => {
  it('a foreign-origin URL renders the fix-it notice, not an iframe', async () => {
    h.authConfig = { collabora_origin: '' }
    renderFrame({ pushed: pushedDoc({ wopiUrl: 'http://localhost:8410/collabora/browser/dist/cool.html?WOPISrc=x' }) })
    await settle()
    expect(screen.getByText(/can't load from this address/)).toBeInTheDocument()
    expect(screen.getByText(new RegExp(`DASHBOARD_PUBLIC_URL=${ORIGIN}`))).toBeInTheDocument()
    expect(document.querySelector('iframe')).toBeNull()
  })

  it('a same-origin URL renders the iframe; no verdict before the server answers', async () => {
    renderFrame({ pushed: pushedDoc() })
    await settle()
    expect(document.querySelector('iframe')).toBeTruthy()
    expect(screen.queryByText(/can't load from this address/)).toBeNull()
  })

  it('an editor on its own host names its configured address', async () => {
    h.authConfig = { collabora_origin: 'https://collabora.example.com' }
    renderFrame({ pushed: pushedDoc({ wopiUrl: 'https://old-collabora.example.com/browser/dist/cool.html?WOPISrc=x' }) })
    await settle()
    expect(screen.getByText('https://collabora.example.com')).toBeInTheDocument()
    expect(screen.getByText(/Reload the page/)).toBeInTheDocument()
    expect(screen.queryByText(/DASHBOARD_PUBLIC_URL/)).toBeNull()
  })
})

describe('DocumentFrame: leaving a document with unsaved edits', () => {
  const answer = (success: boolean) => act(() => {
    window.dispatchEvent(new MessageEvent('message', {
      data: JSON.stringify({ MessageId: 'Action_Save_Resp', Values: { success } }), source: window,
    }))
  })

  it('a clean document leaves at once', async () => {
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    await expect(ref.current!.leave()).resolves.toBe(true)
  })

  it('a dirty one asks Collabora to save and leaves when it confirms', async () => {
    h.modified = true
    h.frameWindow = window
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    const leaving = ref.current!.leave()
    expect(JSON.parse(String(post.mock.calls[0][0]))).toMatchObject({
      MessageId: 'Action_Save', Values: { Notify: true, DontTerminateEdit: true },
    })
    answer(true)
    await expect(leaving).resolves.toBe(true)
    post.mockRestore()
  })

  it('no answer in time keeps the document on show with a note', async () => {
    vi.useFakeTimers()
    h.modified = true
    h.frameWindow = window
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    let result: boolean | undefined
    const leaving = ref.current!.leave().then((v) => { result = v })
    await act(async () => {
      vi.advanceTimersByTime(LEAVE_SAVE_TIMEOUT_MS + 10)
      await leaving
    })
    expect(result).toBe(false)
    expect(screen.getByText(/Not saved yet: the editor has not confirmed the save/)).toBeInTheDocument()
    post.mockRestore()
  })
})

describe('DocumentFrame: saving without leaving (Minimize, an overlay, a send)', () => {
  const answer = (success: boolean) => act(() => {
    window.dispatchEvent(new MessageEvent('message', {
      data: JSON.stringify({ MessageId: 'Action_Save_Resp', Values: { success } }), source: window,
    }))
  })

  it('a clean document has nothing to save', async () => {
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    await expect(ref.current!.save()).resolves.toBe(true)
    expect(post).not.toHaveBeenCalled()
    post.mockRestore()
  })

  it('posts Action_Save, keeps editing, and resolves on the answer with the dirty flag cleared', async () => {
    h.modified = true
    h.frameWindow = window
    const onDirtyChange = vi.fn()
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ pushed: pushedDoc(), onDirtyChange })
    await settle()
    const saving = ref.current!.save()
    expect(JSON.parse(String(post.mock.calls[0][0]))).toEqual({
      MessageId: 'Action_Save',
      Values: { DontTerminateEdit: true, DontSaveIfUnmodified: true, Notify: true },
    })
    answer(true)
    await expect(saving).resolves.toBe(true)
    expect(onDirtyChange).toHaveBeenCalledWith(false)
    expect(screen.queryByText(/Not saved yet/)).toBeNull()
    post.mockRestore()
  })

  it('no answer in time resolves false and leaves no note in the pane', async () => {
    vi.useFakeTimers()
    h.modified = true
    h.frameWindow = window
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    let result: boolean | undefined
    const saving = ref.current!.save().then((v) => { result = v })
    await act(async () => {
      vi.advanceTimersByTime(LEAVE_SAVE_TIMEOUT_MS + 10)
      await saving
    })
    expect(result).toBe(false)
    expect(screen.queryByText(/Not saved yet/)).toBeNull()
    post.mockRestore()
  })

  it("a send's save gives up sooner, at its own wait", async () => {
    vi.useFakeTimers()
    h.modified = true
    h.frameWindow = window
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    let result: boolean | undefined
    const saving = ref.current!.save(SEND_SAVE_TIMEOUT_MS).then((v) => { result = v })
    await act(async () => { vi.advanceTimersByTime(SEND_SAVE_TIMEOUT_MS - 10) })
    expect(result).toBeUndefined()
    await act(async () => {
      vi.advanceTimersByTime(20)
      await saving
    })
    expect(result).toBe(false)
    expect(SEND_SAVE_TIMEOUT_MS).toBeLessThan(LEAVE_SAVE_TIMEOUT_MS)
    post.mockRestore()
  })

  it('a file changed under the edits is not saved (the server would refuse it)', async () => {
    h.modified = true
    h.reloadAvailable = true
    h.frameWindow = window
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    await expect(ref.current!.save()).resolves.toBe(false)
    expect(post).not.toHaveBeenCalled()
    post.mockRestore()
  })

  it('a version has nothing to save', async () => {
    h.modified = true
    h.frameWindow = window
    vi.stubGlobal('fetch', fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'view' }))
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ snapshotId: 's1' })
    await settle()
    await expect(ref.current!.save()).resolves.toBe(true)
    expect(post).not.toHaveBeenCalled()
    post.mockRestore()
  })
})

describe('DocumentFrame: leaving a document the file changed under', () => {
  it('holds the leave without a save: Collabora would confirm a save the server refuses', async () => {
    h.modified = true
    h.reloadAvailable = true
    h.frameWindow = window
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    let result: boolean | undefined
    await act(async () => { result = await ref.current!.leave() })
    expect(result).toBe(false)
    expect(post).not.toHaveBeenCalled()
    expect(screen.getByText(BAR_SAYS.changed)).toBeInTheDocument()
    expect(screen.getByText(BAR_SAVE_OVERWRITE)).toBeInTheDocument()
    post.mockRestore()
  })

  it('still holds it once a refused save has cleared the dirty flag', async () => {
    // Collabora reports the document unmodified after its own save, whatever
    // the upload answered: the banner is what tells.
    h.modified = false
    h.reloadAvailable = true
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    let result: boolean | undefined
    await act(async () => { result = await ref.current!.leave() })
    expect(result).toBe(false)
    expect(screen.getByText(BAR_SAYS.changed)).toBeInTheDocument()
  })
})

describe('DocumentFrame: a booting editor does not take the keyboard', () => {
  it('hands focus back to the field that held it while the document loads', async () => {
    const composer = document.createElement('textarea')
    document.body.appendChild(composer)
    composer.focus()
    renderFrame({ pushed: pushedDoc() })
    await settle()
    const back = vi.spyOn(composer, 'focus')
    const iframe = document.querySelector('iframe')!
    act(() => { iframe.focus() })
    expect(back).toHaveBeenCalled()
    expect(document.activeElement).toBe(composer)
    composer.remove()
  })

  it('also when the frame takes focus with no focusin, only a window blur (Chrome)', async () => {
    const composer = document.createElement('textarea')
    document.body.appendChild(composer)
    composer.focus()
    renderFrame({ pushed: pushedDoc() })
    await settle()
    const back = vi.spyOn(composer, 'focus')
    const iframe = document.querySelector('iframe')!
    const active = vi.spyOn(document, 'activeElement', 'get').mockReturnValue(iframe)
    await act(async () => {
      window.dispatchEvent(new Event('blur'))
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(back).toHaveBeenCalledTimes(1)
    active.mockRestore()
    composer.remove()
  })

  it('the editor focusing itself again just after "document loaded" is handed back too', async () => {
    vi.useFakeTimers()
    h.frameWindow = window
    const composer = document.createElement('textarea')
    document.body.appendChild(composer)
    composer.focus()
    renderFrame({ pushed: pushedDoc() })
    await settle()
    const back = vi.spyOn(composer, 'focus')
    const iframe = document.querySelector('iframe')!
    act(() => {
      window.dispatchEvent(new MessageEvent('message', {
        data: JSON.stringify({ MessageId: 'App_LoadingStatus', Values: { Status: 'Document_Loaded' } }), source: window,
      }))
    })
    act(() => { vi.advanceTimersByTime(500) })
    act(() => { iframe.focus() })
    expect(back).toHaveBeenCalledTimes(1)
    act(() => { vi.advanceTimersByTime(FOCUS_AFTER_LOAD_MS) })
    act(() => { iframe.focus() })
    expect(back).toHaveBeenCalledTimes(1)
    composer.remove()
  })

  it('a pane sliding under a resting pointer keeps the guard; a real move ends it', async () => {
    const composer = document.createElement('textarea')
    document.body.appendChild(composer)
    composer.focus()
    const { container } = renderFrame({ pushed: pushedDoc() })
    await settle()
    const host = container.querySelector('[data-collabora-host]')!
    const move = (dx: number) => {
      const e = new Event('pointermove', { bubbles: true })
      Object.defineProperty(e, 'movementX', { value: dx })
      Object.defineProperty(e, 'movementY', { value: 0 })
      host.dispatchEvent(e)
    }
    const back = vi.spyOn(composer, 'focus')
    const iframe = document.querySelector('iframe')!
    act(() => { move(0) })
    act(() => { iframe.focus() })
    expect(back).toHaveBeenCalledTimes(1)
    act(() => { move(4) })
    act(() => { iframe.focus() })
    expect(back).toHaveBeenCalledTimes(1)
    composer.remove()
  })

  it('a pointer moving straight into the editor ends it', async () => {
    const composer = document.createElement('textarea')
    document.body.appendChild(composer)
    composer.focus()
    renderFrame({ pushed: pushedDoc() })
    await settle()
    const iframe = document.querySelector('iframe')!
    const over = new Event('pointerover', { bubbles: true })
    Object.defineProperty(over, 'movementX', { value: 3 })
    Object.defineProperty(over, 'movementY', { value: 0 })
    act(() => { iframe.dispatchEvent(over) })
    const back = vi.spyOn(composer, 'focus')
    act(() => { iframe.focus() })
    expect(back).not.toHaveBeenCalled()
    composer.remove()
  })

  it('on a touch screen hands the focus back once, then lets the editor keep it', async () => {
    const had = Object.getOwnPropertyDescriptor(window, 'matchMedia')
    Object.defineProperty(window, 'matchMedia', {
      configurable: true, writable: true,
      value: (q: string) => ({ matches: q === '(pointer: coarse)', media: q, addEventListener() {}, removeEventListener() {} }),
    })
    try {
      const composer = document.createElement('textarea')
      document.body.appendChild(composer)
      composer.focus()
      renderFrame({ pushed: pushedDoc() })
      await settle()
      const back = vi.spyOn(composer, 'focus')
      const iframe = document.querySelector('iframe')!
      act(() => { iframe.focus() })
      expect(back).toHaveBeenCalledTimes(1)
      act(() => { iframe.focus() })
      expect(back).toHaveBeenCalledTimes(1)
      composer.remove()
    } finally {
      if (had) Object.defineProperty(window, 'matchMedia', had)
      else delete (window as Partial<Window>).matchMedia
    }
  })

  it('a press on the pane first lets the editor keep it', async () => {
    const composer = document.createElement('textarea')
    document.body.appendChild(composer)
    composer.focus()
    const { container } = renderFrame({ pushed: pushedDoc() })
    await settle()
    const host = container.querySelector('[data-collabora-host]')!
    act(() => { host.dispatchEvent(new Event('pointerdown', { bubbles: true })) })
    const blur = vi.spyOn(composer, 'focus')
    const iframe = document.querySelector('iframe')!
    act(() => { iframe.focus() })
    expect(blur).not.toHaveBeenCalled()
    composer.remove()
  })
})

describe('DocumentFrame: a change of the file on show (the real reload hook)', () => {
  // The hidden form's posts: one per load of the editor.
  let base = 0
  const loads = () => vi.mocked(HTMLFormElement.prototype.submit).mock.calls.length - base
  beforeEach(() => { base = vi.mocked(HTMLFormElement.prototype.submit).mock.calls.length })
  const editInFrame = () => act(() => {
    const win = document.querySelector('iframe')!.contentWindow!
    window.dispatchEvent(new MessageEvent('message', {
      data: JSON.stringify({ MessageId: 'Doc_ModifiedStatus', Values: { Modified: true } }), source: win,
    }))
  })

  it('a new push of the file under unsaved edits shows the bar and keeps the edits', async () => {
    h.realHook = true
    const first = pushedDoc()
    const { rerender } = renderFrame({ pushed: first })
    await settle()
    expect(loads()).toBe(1)
    editInFrame()
    rerender(<DocumentFrame chatId="c1" fileId="f1" filename="report.docx" snapshotId={null} shown
      pushed={pushedDoc({ generation: first.generation + 1000, accessToken: PUSH_TOK_2, wopiUrl: `${ORIGIN}/collabora/browser/dist/cool.html?WOPISrc=y` })} />)
    await settle()
    expect(screen.getByText(BAR_SAYS.changed)).toBeInTheDocument()
    expect(loads()).toBe(1)
    fireEvent.click(screen.getByRole('button', { name: BAR_OPEN_NEW }))
    await settle()
    expect(loads()).toBeGreaterThan(1)
    // "Open the new version" opens the push the bar was shown for.
    expect(posted()).toBe(PUSH_TOK_2)
    expect(screen.queryByText(BAR_SAYS.changed)).toBeNull()
  })

  const src = (gen: number) => `${ORIGIN}/collabora/browser/dist/cool.html?WOPISrc=${encodeURIComponent(`https://w/wopi/files/f1-${gen}`)}`
  const disk = () => act(() => emitFileUpdate({ agent_slug: 'a', rel_path: 'w/r.docx', file_id: 'f1', source: 'disk' }))
  const show = (pushed: PushedDocument, rerender: (ui: ReactElement) => void) =>
    rerender(<DocumentFrame chatId="c1" fileId="f1" filename="report.docx" snapshotId={null} shown pushed={pushed} />)

  it('in a terminal chat the push comes first: its write\'s file_updated does not load again', async () => {
    h.realHook = true
    const fetchMock = fetchOk({ wopi_url: src(9), access_token: 'minted' })
    vi.stubGlobal('fetch', fetchMock)
    const first = pushedDoc({ wopiUrl: src(1) })
    const { rerender } = renderFrame({ pushed: first })
    await settle()
    expect(loads()).toBe(1)
    show(pushedDoc({ wopiUrl: src(2), generation: first.generation + 1, accessToken: PUSH_TOK_2 }), rerender)
    await settle()
    expect(loads()).toBe(2)
    expect(posted()).toBe(PUSH_TOK_2)
    disk()
    expect(loads()).toBe(2)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('in a headless turn the write comes first: it mints the newest document, the push then loads nothing', async () => {
    h.realHook = true
    const fetchMock = fetchOk({ wopi_url: src(2), access_token: 'minted' })
    vi.stubGlobal('fetch', fetchMock)
    const first = pushedDoc({ wopiUrl: src(1) })
    const { rerender } = renderFrame({ pushed: first })
    await settle()
    expect(loads()).toBe(1)
    // Mid-turn, a while after the pane opened: the pushed frame in memory is
    // the previous push's, so the reload mints instead of reopening that
    // push's document.
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(Date.now() + RELOAD_DEDUPE_MS + 10)
    disk()
    await vi.waitFor(() => expect(loads()).toBe(2))
    expect(posted()).toBe('minted')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    // The turn's flush: the push of the document already open.
    show(pushedDoc({ wopiUrl: src(2), generation: first.generation + 1, accessToken: PUSH_TOK_2 }), rerender)
    await settle()
    expect(loads()).toBe(2)
    // A later push of another document loads it.
    show(pushedDoc({ wopiUrl: src(3), generation: first.generation + 2, accessToken: PUSH_TOK_3 }), rerender)
    await settle()
    expect(loads()).toBe(3)
    expect(posted()).toBe(PUSH_TOK_3)
  })

  it('the person\'s Refresh loads the newest document right after a load', async () => {
    h.realHook = true
    const fetchMock = fetchOk({ wopi_url: src(5), access_token: 'minted' })
    vi.stubGlobal('fetch', fetchMock)
    const { ref } = renderFrame({ pushed: pushedDoc({ wopiUrl: src(5) }) })
    await settle()
    expect(loads()).toBe(1)
    act(() => ref.current!.refresh())
    await vi.waitFor(() => expect(loads()).toBe(2))
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('a change that arrives while the pane is hidden waits until it shows', async () => {
    h.realHook = true
    vi.stubGlobal('fetch', fetchOk({ wopi_url: src(4), access_token: 'minted' }))
    const doc = pushedDoc()
    const { rerender } = renderFrame({ pushed: doc, shown: false })
    await settle()
    expect(loads()).toBe(1)
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(Date.now() + RELOAD_DEDUPE_MS + 10)
    disk()
    expect(loads()).toBe(1)
    expect(screen.queryByText(BAR_SAYS.changed)).toBeNull()
    show(doc, rerender)
    await settle()
    await vi.waitFor(() => expect(loads()).toBe(2))
  })

  it("a push that arrives while a file update's mint is in flight posts once, the push", async () => {
    h.realHook = true
    let land: (v: unknown) => void = () => {}
    const fetchMock = vi.fn(() => new Promise((r) => { land = r }))
    vi.stubGlobal('fetch', fetchMock)
    const first = pushedDoc({ wopiUrl: src(1) })
    const { rerender } = renderFrame({ pushed: first })
    await settle()
    expect(loads()).toBe(1)
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(Date.now() + RELOAD_DEDUPE_MS + 10)
    disk()
    expect(fetchMock).toHaveBeenCalledTimes(1)          // the mint is in flight
    show(pushedDoc({ wopiUrl: src(2), generation: first.generation + 1, accessToken: PUSH_TOK_2 }), rerender)
    await settle()
    await vi.waitFor(() => expect(loads()).toBe(2))
    expect(posted()).toBe(PUSH_TOK_2)
    await act(async () => {
      land({ ok: true, status: 200, json: async () => ({ wopi_url: src(2), access_token: 'minted' }) })
    })
    expect(loads()).toBe(2)
    expect(posted()).toBe(PUSH_TOK_2)
  })
})

describe("DocumentFrame: Collabora's idle end", () => {
  const fromFrame = (data: object) => act(() => {
    window.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(data), source: window }))
  })
  const returnTo = () => act(() => {
    document.querySelector('[data-collabora-host]')!.dispatchEvent(new Event('pointerover', { bubbles: true }))
  })
  const ids = (post: { mock: { calls: unknown[][] } }) => post.mock.calls.map((c) => JSON.parse(String(c[0])).MessageId)

  it('an editor that cannot resume loads again with a fresh token', async () => {
    vi.useFakeTimers()
    h.frameWindow = window
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'fresh' })
    vi.stubGlobal('fetch', fetchMock)
    renderFrame({ pushed: pushedDoc() })
    await settle()
    expect(posted()).toBe(PUSH_TOK)
    fromFrame({ MessageId: 'User_Idle' })
    returnTo()
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_ANSWER_TIMEOUT_MS + 10) })
    expect(ids(post)).toEqual(['Get_User_State'])
    expect(String(fetchMock.mock.calls[0][0])).toContain('/v1/documents/preview-wopi-url')
    await act(async () => { await vi.runOnlyPendingTimersAsync() })
    expect(posted()).toBe('fresh')
    post.mockRestore()
  })

  it('unsaved edits are saved before the reload; the Reload banner holds it', async () => {
    vi.useFakeTimers()
    h.frameWindow = window
    h.modified = true
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'fresh' })
    vi.stubGlobal('fetch', fetchMock)
    const { unmount } = renderFrame({ pushed: pushedDoc() })
    await settle()
    fromFrame({ MessageId: 'Session_Closed', Values: { Reason: 'DocumentIdle' } })
    returnTo()
    expect(ids(post)).toEqual(['Action_Save'])
    fromFrame({ MessageId: 'Action_Save_Resp', Values: { success: true } })
    await act(async () => { await vi.runOnlyPendingTimersAsync() })
    expect(String(fetchMock.mock.calls[0][0])).toContain('/v1/documents/preview-wopi-url')
    unmount()

    fetchMock.mockClear()
    post.mockClear()
    h.reloadAvailable = true
    renderFrame({ pushed: pushedDoc() })
    await settle()
    fromFrame({ MessageId: 'Session_Closed', Values: { Reason: 'DocumentIdle' } })
    returnTo()
    await act(async () => { await vi.runOnlyPendingTimersAsync() })
    expect(fetchMock).not.toHaveBeenCalled()
    expect(ids(post)).toEqual([])
    post.mockRestore()
  })

  it('a version recovers by minting its read-only frame again', async () => {
    vi.useFakeTimers()
    h.frameWindow = window
    const post = vi.spyOn(window, 'postMessage').mockImplementation(() => {})
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'version-tok' })
    vi.stubGlobal('fetch', fetchMock)
    renderFrame({ snapshotId: 'snap-1' })
    await settle()
    await act(async () => { await vi.runOnlyPendingTimersAsync() })
    expect(fetchMock).toHaveBeenCalledTimes(1)
    fromFrame({ MessageId: 'Session_Closed', Values: { Reason: 'DocumentIdle' } })
    returnTo()
    await act(async () => { await vi.runOnlyPendingTimersAsync() })
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(String(fetchMock.mock.calls[1][0])).toContain('/v1/documents/snapshot-wopi-url')
    expect(ids(post)).toEqual([])
    post.mockRestore()
  })
})


describe('DocumentFrame: the bar of a refused save', () => {
  // The pushed frame's document is the WOPISrc "x".
  const refuse = (why: string, wopiId = 'x', kept = true) => act(() => {
    emitRefusedSave({ file_id: 'f1', wopi_id: wopiId, why, kept, agent_slug: 'a', rel_path: 'w/r.docx' })
  })

  it.each([
    ['computer', BAR_SAYS.computer, true],
    ['changed', BAR_SAYS.changed, true],
    ['unknown', BAR_SAYS.unknown, true],
    ['no_room', BAR_SAYS.no_room, false],
  ])('a refused save (%s) shows why, where the refused version is, and how to keep it', async (why, says, overwrite) => {
    renderFrame({ pushed: pushedDoc() })
    await settle()
    refuse(why)
    expect(screen.getByText(says)).toBeInTheDocument()
    expect(screen.getByText(BAR_KEPT)).toBeInTheDocument()
    expect(!!screen.queryByText(BAR_OVERWRITE)).toBe(overwrite)
  })

  it('the bar says the version is kept only when the bin holds it', async () => {
    renderFrame({ pushed: pushedDoc() })
    await settle()
    refuse('changed', 'x', false)
    expect(screen.getByText(BAR_NOT_KEPT)).toBeInTheDocument()
    expect(screen.queryByText(BAR_KEPT)).toBeNull()
    refuse('changed', 'x', true)
    expect(screen.getByText(BAR_KEPT)).toBeInTheDocument()
    expect(screen.queryByText(BAR_NOT_KEPT)).toBeNull()
  })

  it("another document's refusal of the same file shows no bar and holds no leave", async () => {
    const { ref } = renderFrame({ pushed: pushedDoc() })
    await settle()
    refuse('changed', 'x-other-document')
    expect(screen.queryByText(BAR_SAYS.changed)).toBeNull()
    let result: boolean | undefined
    await act(async () => { result = await ref.current!.leave() })
    expect(result).toBe(true)
  })

  it('a change under unsaved edits shows the bar, how to keep the edits, and no kept line', async () => {
    h.reloadAvailable = true
    renderFrame({ pushed: pushedDoc() })
    await settle()
    expect(screen.getByText(BAR_SAYS.changed)).toBeInTheDocument()
    expect(screen.getByText(BAR_SAVE_OVERWRITE)).toBeInTheDocument()
    expect(screen.queryByText(BAR_KEPT)).toBeNull()
    expect(screen.queryByText(BAR_NOT_KEPT)).toBeNull()
  })

  it('while the bar shows, a new write of the file reloads nothing by itself', async () => {
    // Collabora reports a document unmodified after a refused save.
    h.realHook = true
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/browser/dist/cool.html?WOPISrc=x`, access_token: 'minted' })
    vi.stubGlobal('fetch', fetchMock)
    vi.useFakeTimers()
    const quiet = () => act(async () => { await vi.advanceTimersByTimeAsync(100) })
    renderFrame({ pushed: pushedDoc() })
    await quiet()
    const loadsBefore = vi.mocked(HTMLFormElement.prototype.submit).mock.calls.length
    refuse('changed')
    // Past the window in which a write is the push's own news.
    vi.setSystemTime(Date.now() + RELOAD_DEDUPE_MS + 10)
    act(() => { emitFileUpdate({ agent_slug: 'a', rel_path: 'w/r.docx', file_id: 'f1', source: 'disk' }) })
    await quiet()
    expect(vi.mocked(HTMLFormElement.prototype.submit).mock.calls.length).toBe(loadsBefore)
    expect(fetchMock).not.toHaveBeenCalled()
    expect(screen.getByText(BAR_SAYS.changed)).toBeInTheDocument()
  })

  it('"Open the new version" mints a new document of the file as it is now', async () => {
    const fetchMock = fetchOk({ wopi_url: `${ORIGIN}/collabora/x`, access_token: 'newest' })
    vi.stubGlobal('fetch', fetchMock)
    renderFrame({ pushed: pushedDoc() })
    await settle()
    refuse('computer')
    fireEvent.click(screen.getByRole('button', { name: BAR_OPEN_NEW }))
    await vi.waitFor(() => expect(posted()).toBe('newest'))
    expect(String(fetchMock.mock.calls[0][0])).toContain('/v1/documents/preview-wopi-url?chat_id=c1&file_id=f1&fresh=1')
    expect(screen.queryByText(BAR_SAYS.computer)).toBeNull()
  })

  it('the person\'s version landing over the change takes the bar away', async () => {
    renderFrame({ pushed: pushedDoc() })
    await settle()
    refuse('computer')
    expect(screen.getByText(BAR_SAYS.computer)).toBeInTheDocument()
    refuse('saved', 'x-other-document')
    expect(screen.getByText(BAR_SAYS.computer)).toBeInTheDocument()
    refuse('saved')
    expect(screen.queryByText(BAR_SAYS.computer)).toBeNull()
  })

  it('the page asks before it goes while the bar shows', async () => {
    renderFrame({ pushed: pushedDoc() })
    await settle()
    const asked = () => {
      const e = new Event('beforeunload', { cancelable: true })
      window.dispatchEvent(e)
      return e.defaultPrevented
    }
    expect(asked()).toBe(false)
    refuse('changed')
    expect(asked()).toBe(true)
  })
})

describe("a document's bar and the update's reload", () => {
  it('holds the reload while the bar shows, and lets go when the pane goes', () => {
    const holdRef = { current: false }
    const { unmount } = renderHook(() => useDocumentChanged({
      loadKey: 1, url: null, reloadAvailable: true, clearReload: () => {}, holdRef,
    }))
    expect(holdRef.current).toBe(true)
    expect(canReloadNow()).toBe(false)
    unmount()
    expect(canReloadNow()).toBe(true)
  })
})

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, render } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import type { AppActionCall, AppActionResult, PinnedApp } from '@/api/apps'
import type { User } from '@/api/auth'

// The host side of an app's media: a media link stays in the app, a workspace file opens over the
// app, a refused platform call says how long to wait, and a prompt button
// that starts a new chat is a person's real click.
const method = vi.hoisted(() => ({
  calls: [] as unknown[][],
  result: { ok: true, result: {} } as { ok: boolean; result?: unknown; reason?: string; retry_after_ms?: number },
  // Answers taken in turn before `result` (a copy's put, then its waits).
  queue: [] as { ok: boolean; result?: unknown; reason?: string; retry_after_ms?: number }[],
}))
const clicked = vi.hoisted(() => vi.fn())
vi.mock('@/lib/http/download', () => ({ clickDownload: clicked }))
const fireAppActions = vi.hoisted(() => vi.fn(
  async (_appId: string, calls: AppActionCall[], onResult: (id: string, r: AppActionResult) => void) => {
    for (const c of calls) onResult(c.call_id, { status: 'sent' })
  },
))
vi.mock('@/api/apps', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/apps')>()),
  useAppState: () => ({ data: undefined }),
  warmApp: vi.fn(),
  fireAppActions,
  callPlatformMethod: vi.fn(async (...args: unknown[]) => {
    method.calls.push(args)
    return method.queue.length ? method.queue.shift()! : method.result
  }),
}))
// The platform's own preview: a stub that shows what it was given.
vi.mock('@/components/workspace/FilePreviewBody', () => ({
  default: (p: { agent: string; node: { path: string; name: string }; canWrite: boolean; onClose: () => void }) => (
    <div data-testid="file-preview" data-agent={p.agent} data-path={p.node.path} data-name={p.node.name}
      data-write={String(p.canWrite)}>
      <button onClick={p.onClose}>Close preview</button>
    </div>
  ),
}))

// The platform's Share dialog: a stub that makes a link when asked and
// says whether it was opened for the app's own ask.
vi.mock('@/components/sharing/SharePopover', () => ({
  default: (p: { initialTab?: string; handOver?: (url: string) => void; onClose: () => void }) => (
    <div data-testid="share-dialog" data-tab={p.initialTab} data-asked={String(!!p.handOver)}>
      <button onClick={() => p.handOver?.('https://ex.test/s/made-link')}>Make the link</button>
      <button onClick={p.onClose}>Close the dialog</button>
    </div>
  ),
}))

import AppFrame from '@/components/apps/AppFrame'
import DialogsHost from '@/components/ui/DialogsHost'
import { MEDIA_OWN_ROAD, shownPath } from '@/components/apps/appMediaAsk'
import { MEDIA_STAYS, carriesMediaSecret, fileCanWrite, rememberMediaSecrets } from '@/lib/media/appMedia'

// Built, not written out: a long random-looking literal reads as a key to the secret scan.
const SECRET = 'link-part-'.repeat(4)
const LINK = `/v1/apps/app-1/client/media?t=${SECRET}`

function mkApp(over: Partial<PinnedApp> = {}): PinnedApp {
  return {
    id: 'app-1', slug: 'studio', title: 'Studio', scope: 'shared', position: 0,
    rel_path: 'workspace/apps/studio', updated_at: '',
    actions: [
      { id: 'media', label: 'Show', type: 'platform', method: 'files.media' },
      { id: 'write', label: 'Save', type: 'platform', method: 'files.write' },
      { id: 'tool', label: 'Tool', type: 'mcp_tool', mcp: 'video-tools', tool: 'probe_media' },
      { id: 'ask', label: 'Ask', type: 'send_prompt', prompt: 'Look at {{what}}' },
      { id: 'edit', label: 'Edit a new video', type: 'send_prompt', prompt: 'Start a video edit', new_chat: true },
    ],
    actions_sig: 'sig', actions_approved: true, approval_stale: false,
    can_approve: true, can_manage: true, hidden_for_me: false, viewer_role: 'manager', ...over,
  }
}

function Loc() {
  const loc = useLocation()
  return <div data-testid="loc">{loc.pathname + loc.search}</div>
}

function renderFrame(props: Partial<Parameters<typeof AppFrame>[0]> = {}) {
  const utils = render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/chat/a1/c-1']}>
        <AppFrame app={mkApp()} agent="a1" {...props} />
        <Loc />
        <DialogsHost />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  const frame = () => utils.container.querySelector('iframe') as HTMLIFrameElement
  const posted: Record<string, unknown>[] = []
  ;(frame().contentWindow as any).postMessage = (m: Record<string, unknown>) => { posted.push(m) }
  const post = (data: Record<string, unknown>) =>
    window.dispatchEvent(new MessageEvent('message', { data: { source: 'otodock-artifact', v: 1, ...data }, source: frame().contentWindow }))
  return { ...utils, frame, posted, post }
}

const flush = async () => { await act(async () => { await Promise.resolve(); await Promise.resolve() }) }
const setActivation = (active: boolean | null) => {
  if (active === null) { delete (navigator as any).userActivation; return }
  Object.defineProperty(navigator, 'userActivation', { value: { isActive: active }, configurable: true })
}
const results = (posted: Record<string, unknown>[], type: string) => posted.filter((m) => m.type === type)

/** Hand the frame a link, as a `files.media` answer does. */
async function handLink(t: ReturnType<typeof renderFrame>) {
  method.result = { ok: true, result: { path: 'workspace/media/a.mp4', url: LINK, expires_in: 120, kind: 'video' } }
  await act(async () => { t.post({ type: 'platform_call', call_id: 'p1', method: 'files.media', args: { path: 'workspace/media/a.mp4' } }) })
  await flush()
  expect(results(t.posted, 'platform_result')[0]).toMatchObject({ call_id: 'p1', ok: true, result: { url: LINK } })
  t.posted.length = 0
  method.calls.length = 0
}

describe('AppFrame: media links and files over the app', () => {
  beforeEach(() => {
    method.calls.length = 0
    method.result = { ok: true, result: {} }
    fireAppActions.mockClear()
    localStorage.clear()
    setActivation(true)
  })
  afterEach(() => setActivation(null))

  it('opens a workspace file over the app and closes back to it, with no navigation', async () => {
    const t = renderFrame()
    await act(async () => { t.post({ type: 'open_target', target: { kind: 'file', path: 'workspace/media/brief.pdf' } }) })
    const preview = t.getByTestId('file-preview')
    expect(preview.dataset).toMatchObject({ agent: 'a1', path: 'workspace/media/brief.pdf', name: 'brief.pdf' })
    expect(t.getByTestId('loc').textContent).toBe('/chat/a1/c-1')       // the person stayed where they were
    expect(results(t.posted, 'open_ack')[0]).toMatchObject({ status: 'opened' })
    const before = t.frame()
    await act(async () => { t.getByText('Close preview').click() })
    expect(t.queryByTestId('file-preview')).toBeNull()
    expect(t.frame()).toBe(before)                                      // the app was never reloaded
    // The same gates as every move: a real click, a checked path, a host that can open.
    setActivation(false)
    await act(async () => { t.post({ type: 'open_target', target: { kind: 'file', path: 'workspace/x.pdf' } }) })
    setActivation(true)
    await act(async () => { t.post({ type: 'open_target', target: { kind: 'file', path: '../x.pdf' } }) })
    expect(t.queryByTestId('file-preview')).toBeNull()
    const readOnly = renderFrame({ readOnly: true })
    await act(async () => { readOnly.post({ type: 'open_target', target: { kind: 'file', path: 'workspace/x.pdf' } }) })
    expect(readOnly.queryByTestId('file-preview')).toBeNull()
  })

  it('closes the preview on Back, the browser\'s and the phone apps\', and keeps the app', async () => {
    const w = window as unknown as { __otodockLightboxActive?: boolean; __otodockLightboxClose?: () => void }
    const t = renderFrame()
    t.frame().focus()
    await act(async () => { t.post({ type: 'open_target', target: { kind: 'file', path: 'workspace/media/brief.pdf' } }) })
    expect(t.getByTestId('file-preview')).toBeTruthy()
    // Focus left the frame, so an Escape reaches the preview.
    expect(document.activeElement).not.toBe(t.frame())
    expect(w.__otodockLightboxActive).toBe(true)
    expect((window.history.state as Record<string, unknown>)?.otoLightbox).toBe(true)
    // The Android app's back button and the iOS swipe call the close.
    await act(async () => { w.__otodockLightboxClose?.() })
    expect(t.queryByTestId('file-preview')).toBeNull()
    expect(w.__otodockLightboxActive).toBe(false)
    expect(t.getByTestId('loc').textContent).toBe('/chat/a1/c-1')
    // The browser's Back pops the entry the preview pushed.
    await act(async () => { t.post({ type: 'open_target', target: { kind: 'file', path: 'workspace/media/brief.pdf' } }) })
    expect(t.getByTestId('file-preview')).toBeTruthy()
    await act(async () => { window.dispatchEvent(new PopStateEvent('popstate')) })
    expect(t.queryByTestId('file-preview')).toBeNull()
    expect(t.getByTestId('loc').textContent).toBe('/chat/a1/c-1')
    expect(w.__otodockLightboxClose).toBeUndefined()
  })

  it('passes on no page text that carries a link it handed the frame', async () => {
    const onSendPrompt = vi.fn(async () => ({ status: 'sent' }))
    const t = renderFrame({ onSendPrompt })
    await handLink(t)
    const elsewhere = `https://other.example/get?u=${encodeURIComponent('x')}&v=${SECRET}`
    await act(async () => { t.post({ type: 'open_url', url: elsewhere, call_id: 'o1' }) })
    await act(async () => { t.post({ type: 'open_url', url: `${window.location.origin}${LINK}`, call_id: 'o2' }) })
    expect(results(t.posted, 'open_url_ack')).toEqual([
      expect.objectContaining({ call_id: 'o1', status: 'denied', reason: MEDIA_STAYS }),
      expect.objectContaining({ call_id: 'o2', status: 'denied' }),
    ])
    await act(async () => {
      t.post({ type: 'platform_call', call_id: 'p2', method: 'files.write', args: { path: 'workspace/n.txt', content: `see ${LINK}` } })
    })
    await flush()
    expect(results(t.posted, 'platform_result')[0]).toMatchObject({ call_id: 'p2', ok: false, reason: MEDIA_STAYS })
    expect(method.calls).toEqual([])
    await act(async () => {
      t.post({ type: 'app_actions', calls: [
        { call_id: 'c1', id: 'tool', args: { path: LINK } },
        { call_id: 'c2', id: 'ask', args: { what: SECRET } },
        { call_id: 'c3', id: 'tool', args: { path: 'workspace/media/a.mp4' } },
      ] })
    })
    await act(async () => { await new Promise((r) => setTimeout(r, 10)) })   // the batch goes out a tick later
    const acks = results(t.posted, 'action_ack')
    expect(acks.find((a) => a.call_id === 'c1')).toMatchObject({ status: 'denied', reason: MEDIA_STAYS })
    expect(acks.find((a) => a.call_id === 'c2')).toMatchObject({ status: 'denied', reason: MEDIA_STAYS })
    expect(results(t.posted, 'action_result').find((a) => a.call_id === 'c1')).toMatchObject({ ok: false })
    expect(onSendPrompt).not.toHaveBeenCalled()
    expect(fireAppActions).toHaveBeenCalledTimes(1)                     // the honest call still goes
    expect(fireAppActions.mock.calls[0][1].map((c) => c.call_id)).toEqual(['c3'])
  })

  it('opens no target that carries a link, and refuses a value it cannot read', async () => {
    const onSendPrompt = vi.fn(async () => ({ status: 'sent' }))
    const t = renderFrame({ onSendPrompt })
    await handLink(t)
    // A target's path reaches the dashboard's own address and a files request: checked like the rest.
    await act(async () => { t.post({ type: 'open_target', target: { kind: 'file', path: `workspace/media/${SECRET}.pdf` } }) })
    expect(results(t.posted, 'open_ack')).toEqual([expect.objectContaining({ status: 'denied', reason: MEDIA_STAYS })])
    expect(t.queryByTestId('file-preview')).toBeNull()
    await act(async () => { t.post({ type: 'open_target', target: { kind: 'file', path: 'workspace/media/brief.pdf' } }) })
    expect(t.getByTestId('file-preview').dataset.path).toBe('workspace/media/brief.pdf')   // an honest one still opens
    // A value JSON cannot write may hold a link the host cannot see: it is refused, never passed on.
    const loop: Record<string, unknown> = { what: SECRET }
    loop.self = loop
    await act(async () => { t.post({ type: 'app_actions', calls: [{ call_id: 'c1', id: 'ask', args: loop }] }) })
    await act(async () => { await new Promise((r) => setTimeout(r, 10)) })
    expect(results(t.posted, 'action_ack').find((a) => a.call_id === 'c1')).toMatchObject({ status: 'denied', reason: MEDIA_STAYS })
    expect(onSendPrompt).not.toHaveBeenCalled()
  })

  it('answers files.media itself in the rendered check, with no request', async () => {
    const t = renderFrame({ renderSha: 'abc123' })
    await act(async () => { t.post({ type: 'platform_call', call_id: 'p1', method: 'files.media', args: { path: 'workspace/a.mp4' } }) })
    await flush()
    expect(results(t.posted, 'platform_result')[0]).toMatchObject({ ok: false, reason: 'not available in the rendered check' })
    expect(method.calls).toEqual([])
  })

  it('tells the page how long to wait when the second try is refused too', async () => {
    const t = renderFrame()
    method.result = { ok: false, reason: 'Too fast — try again in a moment', retry_after_ms: 750 }
    await act(async () => { t.post({ type: 'platform_call', call_id: 'p1', method: 'files.media', args: { path: 'workspace/a.mp4' } }) })
    await flush()
    expect(results(t.posted, 'platform_result')[0]).toMatchObject({ ok: false, retry_after_ms: 750 })
  })

  it('posts no result into a frame that navigated since the call', async () => {
    const t = renderFrame()
    let answer: (v: typeof method.result) => void = () => {}
    const { callPlatformMethod } = await import('@/api/apps')
    vi.mocked(callPlatformMethod).mockImplementationOnce(() => new Promise((r) => { answer = r }))
    await act(async () => { fireEvent.load(t.frame()) })                 // the load the host caused
    await act(async () => { t.post({ type: 'platform_call', call_id: 'p1', method: 'files.media', args: { path: 'workspace/a.mp4' } }) })
    await act(async () => { fireEvent.load(t.frame()) })                 // one nobody asked for
    expect(t.container.querySelector('[data-testid="app-navigated-away"]')).not.toBeNull()
    await act(async () => { answer({ ok: true, result: { url: LINK } }) })
    await flush()
    expect(results(t.posted, 'platform_result')).toEqual([])
  })

  it('takes a real click and the burst window for a button that starts a new chat', async () => {
    const onSendPrompt = vi.fn(async (_app: PinnedApp, _action: unknown, _args: unknown) => ({ status: 'sent' }))
    const t = renderFrame({ onSendPrompt })
    const press = async (id: string, callId: string) => {
      await act(async () => { t.post({ type: 'app_actions', calls: [{ call_id: callId, id, args: null }] }) })
      await flush()
      return results(t.posted, 'action_ack').find((a) => a.call_id === callId)
    }
    setActivation(false)
    expect(await press('edit', 'n1')).toMatchObject({ status: 'denied', reason: 'no user gesture' })
    setActivation(null)                                                 // a browser that cannot vouch refuses
    expect(await press('edit', 'n2')).toMatchObject({ status: 'denied', reason: 'no user gesture' })
    expect(onSendPrompt).not.toHaveBeenCalled()
    setActivation(true)
    vi.useFakeTimers()
    try {
      const sent: unknown[] = []
      for (let i = 0; i < 4; i++) {
        sent.push((await press('edit', `b${i}`))?.status)
        vi.advanceTimersByTime(1100)
      }
      expect(sent).toEqual(['sent', 'sent', 'sent', 'denied'])          // three in ten seconds, as every move
      expect(onSendPrompt).toHaveBeenCalledTimes(3)
      expect(onSendPrompt.mock.calls[0][1]).toEqual({ id: 'edit', label: 'Edit a new video', prompt: 'Start a video edit', new_chat: true })
      // A plain prompt button asks for neither and carries no flag.
      setActivation(false)
      vi.advanceTimersByTime(1100)
      expect(await press('ask', 'a1')).toMatchObject({ status: 'sent' })
      expect(onSendPrompt.mock.calls[3][1]).toEqual({ id: 'ask', label: 'Ask', prompt: 'Look at {{what}}' })
    } finally {
      vi.useRealTimers()
    }
  })
  it("takes the same click for a button that goes to its item's chat, and hands its argument on", async () => {
    const onSendPrompt = vi.fn(async (_app: PinnedApp, _action: unknown, _args: unknown) => ({ status: 'sent' }))
    const app = mkApp()
    const note = { id: 'note', label: 'Send note', type: 'send_prompt' as const, prompt: 'About {{cand}}', chat_of: 'cand' }
    const t = renderFrame({ onSendPrompt, app: { ...app, actions: [...(app.actions || []), note] } })
    const press = async (callId: string) => {
      await act(async () => { t.post({ type: 'app_actions', calls: [{ call_id: callId, id: 'note', args: { cand: 'c-7' } }] }) })
      await flush()
      return results(t.posted, 'action_ack').find((a) => a.call_id === callId)
    }
    setActivation(false)
    expect(await press('i1')).toMatchObject({ status: 'denied', reason: 'no user gesture' })
    expect(onSendPrompt).not.toHaveBeenCalled()
    setActivation(true)
    expect(await press('i2')).toMatchObject({ status: 'sent' })
    expect(onSendPrompt.mock.calls[0][1]).toEqual({ id: 'note', label: 'Send note', prompt: 'About {{cand}}', chat_of: 'cand' })
    expect(onSendPrompt.mock.calls[0][2]).toEqual({ cand: 'c-7' })
  })
})

describe('lib/media/appMedia', () => {
  it('remembers a link or a batch of them, and forgets the oldest past its bound', () => {
    const held = new Set<string>()
    rememberMediaSecrets(held, { url: LINK })
    rememberMediaSecrets(held, { links: [{ url: `/v1/apps/x/client/media?t=${'b'.repeat(43)}` }, { path: 'p', error: 'not a file' }] })
    rememberMediaSecrets(held, null)
    rememberMediaSecrets(held, { url: '/v1/apps/x/client/media?t=short' })
    expect([...held]).toEqual([SECRET, 'b'.repeat(43)])
    for (let i = 0; i < 600; i++) rememberMediaSecrets(held, { url: `/m?t=${String(i).padStart(30, 'x')}` })
    expect(held.size).toBe(512)
    expect(held.has(SECRET)).toBe(false)
  })

  it('finds a secret in a string or in anything JSON writes, and trusts no value it cannot read', () => {
    const held = new Set([SECRET])
    expect(carriesMediaSecret(held, `https://x.example/?a=${SECRET}`)).toBe(true)
    expect(carriesMediaSecret(held, { deep: [{ v: LINK }] })).toBe(true)
    expect(carriesMediaSecret(held, { path: 'workspace/media/a.mp4' })).toBe(false)
    expect(carriesMediaSecret(held, null)).toBe(false)
    expect(carriesMediaSecret(new Set(), LINK)).toBe(false)
    // A value JSON cannot write is not read, so it counts as carrying one. With no link handed out, nothing can.
    const loop: Record<string, unknown> = {}
    loop.self = loop
    expect(carriesMediaSecret(held, loop)).toBe(true)
    expect(carriesMediaSecret(held, { n: 10n })).toBe(true)
    expect(carriesMediaSecret(new Set(), loop)).toBe(false)
  })

  it('gives the preview the viewer\'s own write right for the path', () => {
    const person = (roles: Record<string, string>, role = 'member') =>
      ({ sub: 's', email: 'e', name: 'n', role, username: 'alice', agent_roles: roles }) as unknown as User
    expect(fileCanWrite(person({ a1: 'contributor' }), 'a1', 'workspace/media/a.pdf')).toBe(true)
    expect(fileCanWrite(person({ a1: 'viewer' }), 'a1', 'workspace/media/a.pdf')).toBe(false)
    expect(fileCanWrite(person({ a1: 'viewer' }), 'a1', 'users/alice/workspace/a.pdf')).toBe(true)
    expect(fileCanWrite(person({ a1: 'manager' }), 'a1', 'users/bob/workspace/a.pdf')).toBe(false)
    expect(fileCanWrite(person({ a1: 'editor' }), 'a1', 'knowledge/a.pdf')).toBe(false)
    expect(fileCanWrite(person({ a1: 'manager' }), 'a1', 'knowledge/a.pdf')).toBe(true)
    expect(fileCanWrite(null, 'a1', 'workspace/a.pdf')).toBe(false)
    expect(fileCanWrite(person({ a1: 'manager' }), 'a1', 'config/agent.md')).toBe(false)
  })
})

// A dialog's button counts a click that began on it.
function answer(t: ReturnType<typeof renderFrame>, name: string) {
  const button = t.getByRole('button', { name })
  fireEvent.pointerDown(button)
  fireEvent.click(button, { detail: 1 })
}

// The host's question resolves a few promises after the click.
const settle = async () => { await act(async () => { await new Promise((r) => setTimeout(r, 0)) }) }

describe('AppFrame: a copy into the app\'s own media asks the person first', () => {
  const PUTTING = [
    { id: 'put', label: 'Copy', type: 'platform' as const, method: 'media.put', min_role: 'editor' as const },
    { id: 'rm', label: 'Remove', type: 'platform' as const, method: 'media.remove', min_role: 'editor' as const },
  ]
  const DRY = { path: 'workspace/films/cut-final.mp4', name: 'cut-final.mp4', size: 212 * 1024 * 1024, kind: 'video', version: 'v-1' }

  beforeEach(() => {
    method.calls.length = 0
    setActivation(true)
  })
  afterEach(() => setActivation(null))

  it('never sends a copy or a removal on the road of platform calls', async () => {
    const t = renderFrame({ app: mkApp({ actions: PUTTING }) })
    for (const m of ['media.put', 'media.remove']) {
      await act(async () => { t.post({ type: 'platform_call', call_id: m, method: m, args: { path: 'workspace/films/a.mp4', dry: false, version: 'v-1', name: 'x' } }) })
    }
    await settle()
    expect(results(t.posted, 'platform_result').map((r) => r.reason)).toEqual([MEDIA_OWN_ROAD['media.put'], MEDIA_OWN_ROAD['media.remove']])
    expect(method.calls).toEqual([])
  })

  it('shows the path as resolved and its size, copies nothing on Cancel and the dry run\'s version on Copy', async () => {
    const t = renderFrame({ app: mkApp({ actions: PUTTING }) })
    method.result = { ok: true, result: DRY }
    await act(async () => { t.post({ type: 'media_share', call_id: 'm1', path: 'films/cut-final.mp4' }) })
    await settle()
    expect(t.getByText('Copy films/cut-final.mp4 (212.0 MB) into Studio?')).toBeTruthy()
    expect(t.getByText('The app keeps its own copy. People outside OtoDock may see it if the app is shared with a link.')).toBeTruthy()
    expect(method.calls).toEqual([['app-1', 'media.put', { path: 'films/cut-final.mp4', dry: true }]])
    await act(async () => { answer(t, 'Cancel') })
    await settle()
    expect(results(t.posted, 'media_result')[0]).toMatchObject({ call_id: 'm1', ok: false, reason: 'cancelled' })
    expect(method.calls.length).toBe(1)
    await act(async () => { t.post({ type: 'media_share', call_id: 'm2', path: 'films/cut-final.mp4' }) })
    await settle()
    method.result = { ok: true, result: { name: 'n.mp4', kind: 'video', size: DRY.size, title: 'cut-final.mp4' } }
    await act(async () => { answer(t, 'Copy') })
    await settle()
    expect(method.calls[2]).toEqual(['app-1', 'media.put', { path: 'workspace/films/cut-final.mp4', version: 'v-1' }])
    expect(results(t.posted, 'media_result')[1]).toMatchObject({ call_id: 'm2', ok: true, result: { name: 'n.mp4' } })
  })

  it('opens the copy\'s question on Cancel, so a key meant for the app answers no', async () => {
    // The dialog moves its focus a frame after it opens: the frames run on a
    // clock the test moves, the rest of the page on the real one.
    vi.useFakeTimers({ toFake: ['requestAnimationFrame', 'cancelAnimationFrame'] })
    try {
      const t = renderFrame({ app: mkApp({ actions: PUTTING }) })
      method.result = { ok: true, result: DRY }
      await act(async () => { t.post({ type: 'media_share', call_id: 'm1', path: 'films/cut-final.mp4' }) })
      await settle()
      await act(async () => { await vi.advanceTimersByTimeAsync(50) })
      expect(document.activeElement?.textContent).toBe('Cancel')
      await act(async () => { answer(t, 'Cancel') })
      await settle()
      expect(method.calls.filter((c) => !(c[2] as { dry?: boolean }).dry)).toEqual([])
    } finally {
      vi.useRealTimers()
    }
  })

  it('removes a copy from a click with no question, and refuses without one', async () => {
    const t = renderFrame({ app: mkApp({ actions: PUTTING }) })
    method.result = { ok: true, result: { removed: 'abc.mp4' } }
    await act(async () => { t.post({ type: 'media_remove', call_id: 'r1', name: 'abc.mp4' }) })
    await settle()
    expect(t.queryByRole('alertdialog')).toBeNull()
    expect(method.calls).toEqual([['app-1', 'media.remove', { name: 'abc.mp4' }]])
    expect(results(t.posted, 'media_result')[0]).toMatchObject({ call_id: 'r1', ok: true })
    setActivation(false)
    await act(async () => { t.post({ type: 'media_remove', call_id: 'r2', name: 'abc.mp4' }) })
    expect(results(t.posted, 'media_result')[1]).toMatchObject({ call_id: 'r2', ok: false, reason: 'no user gesture' })
    setActivation(true)
  })

  it('asks nothing with no click, in a read-only view, below the floor or for a name it does not declare', async () => {
    const cases: [Partial<Parameters<typeof AppFrame>[0]>, string, boolean][] = [
      [{ app: mkApp({ actions: PUTTING }) }, 'no user gesture', false],
      [{ app: mkApp({ actions: PUTTING }), readOnly: true }, 'not available in this view', true],
      [{ app: mkApp({ actions: PUTTING, viewer_role: 'viewer' }) }, 'needs the editor role', true],
      [{ app: mkApp() }, 'not declared by this app', true],
      [{ app: mkApp({ actions: PUTTING, actions_approved: false }) }, 'actions not approved', true],
    ]
    for (const [props, reason, active] of cases) {
      setActivation(active)
      const t = renderFrame(props)
      await act(async () => { t.post({ type: 'media_share', call_id: 'm', path: 'films/a.mp4' }) })
      await settle()
      expect(results(t.posted, 'media_result')[0]).toMatchObject({ ok: false, reason })
      t.unmount()
    }
    expect(method.calls).toEqual([])
  })

  it('reads a path from where its owner starts', () => {
    expect(shownPath('workspace/films/a.mp4')).toBe('films/a.mp4')
    expect(shownPath('users/ann/workspace/films/a.mp4')).toBe('films/a.mp4')
    expect(shownPath('knowledge/films/a.mp4')).toBe('knowledge/films/a.mp4')
  })
})

describe('AppFrame: a link the app asked for', () => {
  beforeEach(() => setActivation(true))
  afterEach(() => setActivation(null))

  it('opens the Share dialog on its Link tab and hands the made link to the page that asked, once', async () => {
    const t = renderFrame()
    await act(async () => { t.post({ type: 'share_link', call_id: 's1' }) })
    const dialog = t.getByTestId('share-dialog')
    expect(dialog.dataset).toMatchObject({ tab: 'link', asked: 'true' })
    await act(async () => { fireEvent.click(t.getByText('Make the link')) })
    expect(results(t.posted, 'share_link_result')).toEqual([
      { source: 'otodock-host', type: 'share_link_result', call_id: 's1', ok: true, url: 'https://ex.test/s/made-link' }])
    await act(async () => { fireEvent.click(t.getByText('Make the link')) })
    expect(results(t.posted, 'share_link_result').length).toBe(1)
  })

  it('hands nothing to a page that loaded again since it asked, and says cancelled on a close', async () => {
    const t = renderFrame()
    await act(async () => { t.post({ type: 'share_link', call_id: 's1' }) })
    await act(async () => { fireEvent.load(t.frame()) })                 // the host's own load, then the page's again
    await act(async () => { fireEvent.click(t.getByText('Make the link')) })
    expect(results(t.posted, 'share_link_result').filter((r) => r.ok)).toEqual([])
    await act(async () => { t.post({ type: 'share_link', call_id: 's2' }) })
    await act(async () => { fireEvent.click(t.getByText('Close the dialog')) })
    const answers = results(t.posted, 'share_link_result')
    expect(answers[answers.length - 1]).toMatchObject({ call_id: 's2', ok: false, reason: 'cancelled' })
  })

  it('opens nothing with no click, in a read-only view or for an app not approved', async () => {
    const cases: [Partial<Parameters<typeof AppFrame>[0]>, string, boolean][] = [
      [{}, 'no user gesture', false],
      [{ readOnly: true }, 'not available in this view', true],
      [{ app: mkApp({ actions_approved: false }) }, 'actions not approved', true],
    ]
    for (const [props, reason, active] of cases) {
      setActivation(active)
      const t = renderFrame(props)
      await act(async () => { t.post({ type: 'share_link', call_id: 's' }) })
      expect(t.queryByTestId('share-dialog')).toBeNull()
      expect(results(t.posted, 'share_link_result')[0]).toMatchObject({ ok: false, reason })
      t.unmount()
    }
  })

  it('posts a link\'s address into a frame from one place of the dashboard\'s host', async () => {
    // The share host (sharehost/) gives a visitor's page its own link's
    // address and is no part of this host.
    const sources = import.meta.glob(['/src/**/*.{ts,tsx}', '!/src/tests/**', '!/src/sharehost/**', '!/src/uikit/**'],
      { query: '?raw', import: 'default', eager: true }) as Record<string, string>
    const posting = Object.entries(sources).filter(([, text]) => text.includes("'share_link_result'"))
    expect(posting.map(([path]) => path)).toEqual(['/src/components/apps/AppFrame.tsx'])
    const frame = posting[0][1]
    const okPosts = frame.match(/share_link_result', call_id: [^,]+, ok: true/g) ?? []
    expect(okPosts.length).toBe(1)
    const owner = frame.slice(frame.indexOf('const handLinkToApp'), frame.indexOf('const closeShareAsk'))
    expect(owner).toContain("share_link_result', call_id: ask.callId, ok: true, url")
    // Under any message name: what holds a made link's address posts nothing
    // into a frame, and only the frame's host is handed one.
    const posts = (text: string) => /\bpostTo\(|\.postMessage\(/.test(text)
    const holders = Object.entries(sources).filter(([, text]) => /useCreateShare\b|CreateShareResult\b/.test(text))
    expect(holders.length).toBeGreaterThan(0)
    expect(holders.filter(([, text]) => posts(text)).map(([path]) => path)).toEqual([])
    const handing = Object.entries(sources).filter(([, text]) => /\bhandOver=\{/.test(text)).map(([path]) => path)
    expect(handing).toEqual(['/src/components/apps/AppFrame.tsx'])
  })
})

describe('AppFrame: a document of the app\'s own media is saved by the host', () => {
  const DOC = `/v1/apps/app-1/client/media?v=0a1b2c&t=${'doc-part-'.repeat(4)}`
  beforeEach(() => {
    clicked.mockClear()
    method.calls.length = 0
    setActivation(true)
  })
  afterEach(() => setActivation(null))

  it('saves it from a click under the server\'s name, and nothing else', async () => {
    const t = renderFrame()
    await act(async () => { t.post({ type: 'media_download', call_id: 'd1', url: DOC }) })
    expect(clicked).toHaveBeenCalledWith(`${window.location.origin}${DOC}`, '')
    expect(results(t.posted, 'media_result')[0]).toMatchObject({ call_id: 'd1', ok: true })
    await act(async () => { t.post({ type: 'media_download', call_id: 'd2', url: `${DOC}&fn=report.apk` }) })
    expect(results(t.posted, 'media_result')[1]).toMatchObject({ call_id: 'd2', ok: false, reason: 'not a document of this app' })
    setActivation(false)
    await act(async () => { t.post({ type: 'media_download', call_id: 'd3', url: DOC }) })
    expect(results(t.posted, 'media_result')[2]).toMatchObject({ call_id: 'd3', ok: false, reason: 'no user gesture' })
    expect(clicked).toHaveBeenCalledTimes(1)
  })

  it('saves nothing in a read-only view, in the render, for an app not approved, or past the burst', async () => {
    const cases: [Partial<Parameters<typeof AppFrame>[0]>, string][] = [
      [{ readOnly: true }, 'not available in this view'],
      [{ renderSha: 'sha-1' }, 'not available in this view'],
      [{ app: mkApp({ actions_approved: false }) }, 'actions not approved'],
    ]
    for (const [props, reason] of cases) {
      const t = renderFrame(props)
      await act(async () => { t.post({ type: 'media_download', call_id: 'd', url: DOC }) })
      expect(results(t.posted, 'media_result')[0]).toMatchObject({ ok: false, reason })
      t.unmount()
    }
    expect(clicked).not.toHaveBeenCalled()
    const t = renderFrame()
    for (const id of ['d1', 'd2', 'd3', 'd4']) {
      await act(async () => { t.post({ type: 'media_download', call_id: id, url: DOC }) })
    }
    expect(results(t.posted, 'media_result').map((r) => r.ok)).toEqual([true, true, true, false])
    expect(results(t.posted, 'media_result')[3]).toMatchObject({ reason: 'rate limited' })
    expect(clicked).toHaveBeenCalledTimes(3)
  })

  it('never saves a workspace address it handed the frame', async () => {
    const t = renderFrame()
    const workspace = `/v1/apps/app-1/client/media?v=0a1b2c&t=${SECRET}`
    method.result = { ok: true, result: { path: 'workspace/media/a.pdf', url: workspace, expires_in: 120, kind: 'video' } }
    await act(async () => { t.post({ type: 'platform_call', call_id: 'p1', method: 'files.media', args: { path: 'workspace/media/a.pdf' } }) })
    await act(async () => { t.post({ type: 'media_download', call_id: 'd1', url: workspace }) })
    expect(results(t.posted, 'media_result')[0]).toMatchObject({ ok: false, reason: 'not a document of this app' })
    expect(clicked).not.toHaveBeenCalled()
  })
})

describe('askCopy: a long copy, asked again until it is whole', () => {
  it('asks at once and every two seconds, shows the toast after two seconds, lets the question go at its close', async () => {
    const { askCopy, COPY_WAIT_MS } = await import('@/components/apps/appMediaAsk')
    const { onAppToast } = await import('@/lib/appToasts')
    const toasts: string[] = []
    const off = onAppToast((t) => { toasts.push(`${t.title} ${t.body}`) })
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    try {
      method.calls.length = 0
      method.queue = [
        { ok: true, result: { path: 'workspace/films/cut.mp4', size: 3, version: 'v-1' } },
        { ok: true, result: { name: 'n.mp4', kind: 'video', size: 3, title: 'cut.mp4', copying: true } },
        { ok: true, result: { state: 'copying' } },
        { ok: true, result: { state: 'copying' } },
        { ok: true, result: { state: 'whole', name: 'n.mp4', kind: 'video', size: 3, title: 'cut.mp4' } },
      ]
      const released: number[] = []
      const dialogs = { confirm: vi.fn(async () => true), alert: vi.fn(), prompt: vi.fn() }
      const slept: number[] = []
      const done = askCopy('app-1', 'Studio', 'films/cut.mp4', dialogs as never, {
        asked: () => { released.push(method.calls.length) },
        sleep: async (ms) => { slept.push(ms); await vi.advanceTimersByTimeAsync(ms) },
      })
      const answer = await done
      expect(answer).toEqual({ ok: true, result: { name: 'n.mp4', kind: 'video', size: 3, title: 'cut.mp4' } })
      expect(released).toEqual([1])                       // after the dry run, when the question closed
      expect(slept).toEqual([COPY_WAIT_MS, COPY_WAIT_MS])
      expect(method.calls.slice(2).map((c) => c[2])).toEqual([
        { name: 'n.mp4', wait: true }, { name: 'n.mp4', wait: true }, { name: 'n.mp4', wait: true }])
      expect(toasts).toEqual(['Copying cut.mp4 into Studio. This can take a minute.'])
    } finally {
      vi.useRealTimers()
      off()
      method.queue = []
    }
  })

  it('asks no more and shows no notice once the frame that asked is gone', async () => {
    const { onAppToast } = await import('@/lib/appToasts')
    const toasts: string[] = []
    const off = onAppToast((n) => { toasts.push(n.title) })
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const step = async (ms = 0) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms) }) }
    try {
      setActivation(true)
      method.calls.length = 0
      method.queue = [
        { ok: true, result: { path: 'workspace/films/cut.mp4', name: 'cut.mp4', size: 3, kind: 'video', version: 'v-1' } },
        { ok: true, result: { name: 'n.mp4', kind: 'video', size: 3, title: 'cut.mp4', copying: true } },
      ]
      method.result = { ok: true, result: { state: 'copying' } }
      const putting = [{ id: 'put', label: 'Copy', type: 'platform' as const, method: 'media.put', min_role: 'editor' as const }]
      const t = renderFrame({ app: mkApp({ actions: putting }) })
      await act(async () => { t.post({ type: 'media_share', call_id: 'm', path: 'films/cut.mp4' }) })
      await step()
      await act(async () => { answer(t, 'Copy') })
      await step()
      await step()
      expect(method.calls.map((c) => c[2])).toEqual([
        { path: 'films/cut.mp4', dry: true }, { path: 'workspace/films/cut.mp4', version: 'v-1' },
        { name: 'n.mp4', wait: true }])
      t.unmount()
      await step(10_000)
      expect(method.calls.length).toBe(3)
      expect(toasts).toEqual([])
    } finally {
      vi.useRealTimers()
      off()
      method.queue = []
      method.result = { ok: true, result: {} }
      setActivation(null)
    }
  })

  it('answers still copying after three network errors, never that the copy failed', async () => {
    const { askCopy } = await import('@/components/apps/appMediaAsk')
    const { callPlatformMethod } = await import('@/api/apps')
    method.queue = [
      { ok: true, result: { path: 'workspace/films/cut.mp4', size: 3, version: 'v-1' } },
      { ok: true, result: { name: 'n.mp4', kind: 'video', size: 3, title: 'cut.mp4', copying: true } },
    ]
    const real = vi.mocked(callPlatformMethod).getMockImplementation()!
    vi.mocked(callPlatformMethod).mockImplementation(async (...args: unknown[]) => {
      if ((args[2] as { wait?: boolean }).wait) throw new TypeError('network')
      return real(...(args as Parameters<typeof real>))
    })
    try {
      const dialogs = { confirm: vi.fn(async () => true), alert: vi.fn(), prompt: vi.fn() }
      const answer = await askCopy('app-1', 'Studio', 'films/cut.mp4', dialogs as never, { sleep: async () => {} })
      expect(answer).toEqual({ ok: false, reason: 'still copying' })
    } finally {
      vi.mocked(callPlatformMethod).mockImplementation(real)
      method.queue = []
    }
  })
})

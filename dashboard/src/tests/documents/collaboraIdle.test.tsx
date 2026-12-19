import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { useRef } from 'react'

// Collabora's idle end (useCollaboraIdle): a view dimmed after the frame
// lost the focus is asked its state on the person's return and given a
// moment to resume by itself (a pointer over its overlay), and is loaded
// again with a fresh token when it does not (a server-side end, a token
// near its end, a page that no longer answers, a load that failed after
// the document had loaded). The host never posts Grab_Focus.

import {
  IDLE_ANSWER_TIMEOUT_MS, IDLE_RESUME_GRACE_MS, RENEW_RETRY_MS, TOKEN_END_MARGIN_MS, useCollaboraIdle,
} from '@/hooks/useCollaboraIdle'

const frameWin = { postMessage: vi.fn() } as unknown as Window & { postMessage: ReturnType<typeof vi.fn> }

const EDITOR_URL = 'https://collabora.example/browser/dist/cool.html?WOPISrc=x'

function Harness({ loadKey, token, shown, recover, onRenewRefused, editorUrl = EDITOR_URL }: {
  loadKey: number; token?: string; shown?: boolean; recover: () => void; onRenewRefused?: () => void; editorUrl?: string
}) {
  const iframeRef = useRef<HTMLIFrameElement | null>({ contentWindow: frameWin } as unknown as HTMLIFrameElement)
  const hostRef = useRef<HTMLDivElement | null>(null)
  useCollaboraIdle({ iframeRef, hostRef, loadKey, token, editorUrl, shown, recover, onRenewRefused })
  return <div ref={hostRef} data-testid="host"><input data-testid="composer" /></div>
}

const jwtWithExp = (expSeconds: number) =>
  `h.${btoa(JSON.stringify({ exp: expSeconds })).replace(/=+$/, '')}.s`

const fromFrame = (data: object, source: unknown = frameWin) => act(() => {
  window.dispatchEvent(new MessageEvent('message', { data: JSON.stringify(data), source: source as Window }))
})

const posted = () => frameWin.postMessage.mock.calls.map((c) => JSON.parse(String(c[0])).MessageId)

const returnTo = (host: HTMLElement) => act(() => {
  host.dispatchEvent(new Event('pointerover', { bubbles: true }))
})

function setup(props: { token?: string } = {}) {
  const recover = vi.fn()
  const utils = render(<Harness loadKey={0} recover={recover} {...props} />)
  const host = utils.getByTestId('host')
  return { ...utils, recover, host }
}

beforeEach(() => {
  vi.useFakeTimers()
  frameWin.postMessage.mockReset()
})
afterEach(() => {
  vi.useRealTimers()
})

describe('useCollaboraIdle', () => {
  it('does nothing on a return while the editor is active', () => {
    const { host, recover } = setup()
    returnTo(host)
    expect(posted()).toEqual([])
    expect(recover).not.toHaveBeenCalled()
  })

  it('an editor that resumed by itself (a pointer over its overlay) is left as it is', async () => {
    const { host, recover } = setup()
    fromFrame({ MessageId: 'User_Idle' })
    returnTo(host)
    returnTo(host)
    expect(posted()).toEqual(['Get_User_State'])   // several signals, one resume
    fromFrame({ MessageId: 'Get_User_State_Resp', Values: { State: 'active' } })
    await act(async () => { await vi.runAllTimersAsync() })
    expect(recover).not.toHaveBeenCalled()
    returnTo(host)
    expect(posted()).toEqual(['Get_User_State'])   // noted active: no new question
  })

  it('an idle editor gets a moment to resume and is asked again; resumed, it stays', async () => {
    const { host, recover } = setup()
    fromFrame({ MessageId: 'User_Idle' })
    returnTo(host)
    fromFrame({ MessageId: 'Get_User_State_Resp', Values: { State: 'idle' } })
    await act(async () => { await Promise.resolve() })
    expect(posted()).toEqual(['Get_User_State'])
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_RESUME_GRACE_MS) })
    expect(posted()).toEqual(['Get_User_State', 'Get_User_State'])
    fromFrame({ MessageId: 'Get_User_State_Resp', Values: { State: 'active' } })
    await act(async () => { await vi.runAllTimersAsync() })
    expect(recover).not.toHaveBeenCalled()
  })

  it('still idle after the moment recovers once', async () => {
    const { host, recover } = setup()
    fromFrame({ MessageId: 'User_Idle' })
    returnTo(host)
    fromFrame({ MessageId: 'Get_User_State_Resp', Values: { State: 'idle' } })
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_RESUME_GRACE_MS) })
    fromFrame({ MessageId: 'Get_User_State_Resp', Values: { State: 'idle' } })
    await act(async () => { await Promise.resolve() })
    expect(recover).toHaveBeenCalledTimes(1)
    returnTo(host)
    expect(recover).toHaveBeenCalledTimes(1)
  })

  it('an editor whose page no longer answers recovers', async () => {
    const { host, recover } = setup()
    fromFrame({ MessageId: 'User_Idle' })
    returnTo(host)
    await act(async () => { await vi.advanceTimersByTimeAsync(IDLE_ANSWER_TIMEOUT_MS + 10) })
    expect(recover).toHaveBeenCalledTimes(1)
  })

  it('a server-side end recovers at the first return, without asking', async () => {
    const { host, recover } = setup()
    fromFrame({ MessageId: 'Session_Closed', Values: { Reason: 'DocumentIdle' } })
    returnTo(host)
    expect(posted()).toEqual([])
    expect(recover).toHaveBeenCalledTimes(1)
  })

  it('a token near its end is not kept by an in-place resume', () => {
    const soon = Math.floor((Date.now() + TOKEN_END_MARGIN_MS / 2) / 1000)
    const { host, recover } = setup({ token: jwtWithExp(soon) })
    fromFrame({ MessageId: 'User_Idle' })
    returnTo(host)
    expect(posted()).toEqual([])
    expect(recover).toHaveBeenCalledTimes(1)
  })

  it('a load cancels a resume in flight', async () => {
    const recover = vi.fn()
    const { getByTestId, rerender } = render(<Harness loadKey={0} recover={recover} />)
    fromFrame({ MessageId: 'User_Idle' })
    returnTo(getByTestId('host'))
    rerender(<Harness loadKey={1} recover={recover} />)
    await act(async () => { await vi.runAllTimersAsync() })
    expect(recover).not.toHaveBeenCalled()
    returnTo(getByTestId('host'))
    expect(posted()).toEqual(['Get_User_State'])   // the new load starts active
  })

  it("another window's messages are not the editor's", () => {
    const { host, recover } = setup()
    fromFrame({ MessageId: 'Session_Closed' }, window)
    returnTo(host)
    expect(recover).not.toHaveBeenCalled()
  })

  it('a load that fails after the document had loaded recovers once; before, it does not', () => {
    const { recover } = setup()
    fromFrame({ MessageId: 'Action_Load_Resp', Values: { success: false } })
    expect(recover).not.toHaveBeenCalled()
    fromFrame({ MessageId: 'App_LoadingStatus', Values: { Status: 'Document_Loaded' } })
    fromFrame({ MessageId: 'Action_Load_Resp', Values: { success: false } })
    fromFrame({ MessageId: 'App_LoadingStatus', Values: { Status: 'Failed' } })
    expect(recover).toHaveBeenCalledTimes(1)
  })

  it('a return never posts Grab_Focus and the composer keeps the keyboard', async () => {
    const { getByTestId, host } = setup()
    fromFrame({ MessageId: 'User_Idle' })
    act(() => getByTestId('composer').focus())
    returnTo(host)
    await act(async () => { await vi.runAllTimersAsync() })
    expect(posted()).not.toContain('Grab_Focus')
    expect(document.activeElement).toBe(getByTestId('composer'))
  })

  it('closing the pane mid-resume recovers nothing', async () => {
    const recover = vi.fn()
    const { getByTestId, unmount } = render(<Harness loadKey={0} recover={recover} />)
    fromFrame({ MessageId: 'User_Idle' })
    returnTo(getByTestId('host'))
    unmount()
    await act(async () => { await vi.runAllTimersAsync() })
    expect(recover).not.toHaveBeenCalled()
  })

  it('a server-side end recovers when the pane is shown again or the focus moves in', () => {
    const recover = vi.fn()
    const { rerender } = render(<Harness loadKey={0} shown={false} recover={recover} />)
    fromFrame({ MessageId: 'Session_Closed', Values: { Reason: 'DocumentIdle' } })
    rerender(<Harness loadKey={0} shown recover={recover} />)
    expect(recover).toHaveBeenCalledTimes(1)

    const other = vi.fn()
    const { getAllByTestId } = render(<Harness loadKey={0} recover={other} />)
    act(() => getAllByTestId('composer')[1].focus())
    expect(other).not.toHaveBeenCalled()     // noted active: nothing to do
    expect(posted()).toEqual([])
  })

  it('the page visible again asks an idle editor too', () => {
    setup()
    fromFrame({ MessageId: 'User_Idle' })
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    expect(posted()).toEqual(['Get_User_State'])
  })

  it("Collabora's own successful reload after a server-side end clears it", () => {
    const { host, recover } = setup()
    fromFrame({ MessageId: 'Session_Closed', Values: { Reason: 'DocumentIdle' } })
    fromFrame({ MessageId: 'User_Active' })
    returnTo(host)
    expect(recover).not.toHaveBeenCalled()
    fromFrame({ MessageId: 'Session_Closed', Values: { Reason: 'DocumentIdle' } })
    fromFrame({ MessageId: 'App_LoadingStatus', Values: { Status: 'Document_Loaded' } })
    returnTo(host)
    expect(recover).not.toHaveBeenCalled()
  })

  it('the pane shown again asks an idle editor', () => {
    const recover = vi.fn()
    const { rerender } = render(<Harness loadKey={0} shown={false} recover={recover} />)
    fromFrame({ MessageId: 'User_Idle' })
    rerender(<Harness loadKey={0} shown recover={recover} />)
    expect(posted()).toEqual(['Get_User_State'])
  })
})

// The pass's renewal: Collabora asks before the pass ends (App_TokenExpiring)
// and after a save it refused for an ended pass (App_TokenExpired); the
// route judges the pass, and the new one goes to the editor's own origin.
describe('useCollaboraIdle renews the pass', () => {
  const EDITOR = 'https://collabora.example'
  const fromEditor = (MessageId: string, source: unknown = frameWin, origin = EDITOR) => act(() => {
    window.dispatchEvent(new MessageEvent('message', {
      data: JSON.stringify({ MessageId, Values: { Timeout: 900000 } }), source: source as Window, origin,
    }))
  })
  const answer = (status: number, body: object = {}) => new Response(JSON.stringify(body), { status })
  const renewed = (token: string) => answer(200, { access_token: token, access_token_ttl: 1700000000000, permissions: 'edit' })
  const resets = () => frameWin.postMessage.mock.calls
    .filter((c) => JSON.parse(String(c[0])).MessageId === 'Reset_Access_Token')
  const flush = () => act(async () => { for (let i = 0; i < 5; i++) await Promise.resolve() })
  let fetchMock: ReturnType<typeof vi.fn>

  beforeEach(() => {
    fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it.each(['App_TokenExpiring', 'App_TokenExpired'])('%s renews the pass and posts it to the editor alone', async (id) => {
    fetchMock.mockResolvedValueOnce(renewed('new-pass'))
    setup({ token: 'old-pass' })
    fromEditor(id)
    await flush()
    expect(fetchMock).toHaveBeenCalledTimes(1)
    const [url, init] = fetchMock.mock.calls[0]
    expect(url).toBe('/v1/documents/wopi-renew')
    expect(JSON.parse(init.body)).toEqual({ access_token: 'old-pass' })
    expect(resets()).toHaveLength(1)
    const [data, target] = resets()[0]
    expect(JSON.parse(String(data)).Values).toEqual({ token: 'new-pass', ttl: 1700000000000 })
    expect(target).toBe(EDITOR)
  })

  it("another window's warning renews nothing", async () => {
    setup({ token: 'old-pass' })
    fromEditor('App_TokenExpiring', {} as Window)
    await flush()
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('a warning from another address than the editor the frame loaded renews nothing', async () => {
    setup({ token: 'old-pass' })
    fromEditor('App_TokenExpiring', frameWin, 'https://elsewhere.example')
    await flush()
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('a render between two renewals keeps the renewed pass, and a return keeps the editor', async () => {
    const now = Math.floor(Date.now() / 1000)
    const ending = jwtWithExp(now + 60)
    const fresh = jwtWithExp(now + 4 * 3600)
    fetchMock.mockResolvedValueOnce(renewed(fresh))
    const recover = vi.fn()
    const utils = render(<Harness loadKey={0} token={ending} recover={recover} />)
    fromEditor('App_TokenExpiring')
    await flush()
    utils.rerender(<Harness loadKey={0} token={ending} recover={recover} shown />)
    fromFrame({ MessageId: 'User_Idle' })
    returnTo(utils.getByTestId('host'))
    expect(recover).not.toHaveBeenCalled()
    expect(posted()).toContain('Get_User_State')
    fetchMock.mockResolvedValueOnce(renewed('third-pass'))
    fromEditor('App_TokenExpiring')
    await flush()
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ access_token: fresh })
  })

  it('a renewal answered after a new load posts nothing into it', async () => {
    let release: (r: Response) => void = () => {}
    fetchMock.mockReturnValueOnce(new Promise<Response>((r) => { release = r }))
    const recover = vi.fn()
    const utils = render(<Harness loadKey={0} token="old-pass" recover={recover} />)
    fromEditor('App_TokenExpiring')
    utils.rerender(<Harness loadKey={1} token="next-load-pass" recover={recover} />)
    release(renewed('late-pass'))
    await flush()
    expect(resets()).toHaveLength(0)
  })

  it('one renewal at a time, and the next one starts from the renewed pass', async () => {
    let release: (r: Response) => void = () => {}
    fetchMock.mockReturnValueOnce(new Promise<Response>((r) => { release = r }))
    setup({ token: 'old-pass' })
    fromEditor('App_TokenExpiring')
    fromEditor('App_TokenExpiring')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    release(renewed('second-pass'))
    await flush()
    fetchMock.mockResolvedValueOnce(renewed('third-pass'))
    fromEditor('App_TokenExpiring')
    await flush()
    expect(JSON.parse(fetchMock.mock.calls[1][1].body)).toEqual({ access_token: 'second-pass' })
  })

  it('a refused renewal tells the pane and posts nothing', async () => {
    fetchMock.mockResolvedValueOnce(answer(403, { detail: 'no' }))
    const onRenewRefused = vi.fn()
    render(<Harness loadKey={0} token="old-pass" recover={vi.fn()} onRenewRefused={onRenewRefused} />)
    fromEditor('App_TokenExpiring')
    await flush()
    expect(onRenewRefused).toHaveBeenCalledTimes(1)
    expect(resets()).toHaveLength(0)
  })

  it('a renewal that got no answer is asked again', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('offline')).mockResolvedValueOnce(renewed('new-pass'))
    setup({ token: jwtWithExp(Math.floor(Date.now() / 1000) + 600) })
    fromEditor('App_TokenExpiring')
    await flush()
    expect(resets()).toHaveLength(0)
    await act(async () => { vi.advanceTimersByTime(RENEW_RETRY_MS) })
    await flush()
    expect(fetchMock).toHaveBeenCalledTimes(2)
    expect(resets()).toHaveLength(1)
  })
})

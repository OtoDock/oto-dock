import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen, waitFor, fireEvent } from '@testing-library/react'

// ─── The editor frame takes its WOPI token by a form post, never on its URL
//     (proxy F57): the workspace preview and the frame component. ──────────────

const live = vi.hoisted(() => ({
  reload: null as null | (() => void), banner: false, ref: { current: null as unknown },
}))
vi.mock('@/hooks/useCollaboraLiveReload', () => ({
  useCollaboraLiveReload: ({ reload }: { reload: () => void }) => {
    live.reload = reload
    return { iframeRef: live.ref, reloadAvailable: live.banner, doReload: reload, modifiedRef: { current: false } }
  },
}))
vi.mock('@/components/workspace/FilePreviewPortal', () => ({
  default: ({ children, onReload }: { children: React.ReactNode; onReload?: () => void }) => (
    <div>
      <button title="Reload" onClick={onReload} />
      {children}
    </div>
  ),
}))

const apiFetchMock = vi.fn()
vi.mock('@/api/auth', async (orig) => ({
  ...(await orig<typeof import('@/api/auth')>()),
  apiFetch: (...args: unknown[]) => apiFetchMock(...args),
}))

import CollaboraFrame from '@/components/chat/media/CollaboraFrame'
import { EDITOR_DARK_PAGE_KEY, EDITOR_DARK_THEME_KEY } from '@/components/chat/media/editorPrefs'
import FilePreviewBody from '@/components/workspace/FilePreviewBody'
import { BAR_KEPT, BAR_SAYS, RENEW_REFUSED } from '@/components/chat/media/documentChanged'
import { ThemeContext } from '@/contexts/useTheme'
import { emitRefusedSave } from '@/lib/fileUpdates'

const submitMock = vi.fn()

beforeEach(() => {
  live.banner = false
  live.ref.current = null
  apiFetchMock.mockReset()
  submitMock.mockReset()
  vi.spyOn(HTMLFormElement.prototype, 'submit').mockImplementation(submitMock)
  localStorage.clear()
})

const themed = (theme: 'light' | 'dark', node: React.ReactNode) => (
  <ThemeContext.Provider value={{ theme, setTheme: () => {}, resolvedTheme: theme }}>{node}</ThemeContext.Provider>
)

describe('CollaboraFrame and the editor\'s theme', () => {
  it('seeds the theme and a white page before the post', () => {
    submitMock.mockImplementation(() => {
      expect(localStorage.getItem(EDITOR_DARK_THEME_KEY)).toBe('true')
      expect(localStorage.getItem(EDITOR_DARK_PAGE_KEY)).toBe('false')
    })
    render(themed('dark', <CollaboraFrame url="/collabora/cool.html?WOPISrc=x" accessToken="tok" />))
    expect(submitMock).toHaveBeenCalledTimes(1)
  })

  it('seeds them before a frame that loads its address as it is', () => {
    render(themed('light', <CollaboraFrame url="/collabora/cool.html?WOPISrc=x&access_token=old" />))
    expect(localStorage.getItem(EDITOR_DARK_THEME_KEY)).toBe('false')
    expect(localStorage.getItem(EDITOR_DARK_PAGE_KEY)).toBe('false')
  })

  it('keeps a page the person inverted', () => {
    localStorage.setItem(EDITOR_DARK_PAGE_KEY, 'true')
    render(themed('dark', <CollaboraFrame url="/collabora/cool.html?WOPISrc=x" accessToken="tok" />))
    expect(localStorage.getItem(EDITOR_DARK_PAGE_KEY)).toBe('true')
  })

  it('a theme switch does not post the frame again', () => {
    const view = render(themed('light', <CollaboraFrame url="/collabora/cool.html?WOPISrc=x" accessToken="tok" />))
    view.rerender(themed('dark', <CollaboraFrame url="/collabora/cool.html?WOPISrc=x" accessToken="tok" />))
    expect(submitMock).toHaveBeenCalledTimes(1)
    view.rerender(themed('dark', <CollaboraFrame url="/collabora/cool.html?WOPISrc=x" accessToken="tok" frameKey={1} />))
    expect(submitMock).toHaveBeenCalledTimes(2)
    expect(localStorage.getItem(EDITOR_DARK_THEME_KEY)).toBe('true')
  })
})

describe('CollaboraFrame', () => {
  it('posts the token into a blank, named frame', () => {
    render(<CollaboraFrame url="/collabora/cool.html?WOPISrc=x" accessToken="tok" accessTokenTtl={5} />)
    const form = document.querySelector('form')!
    const frame = document.querySelector('iframe')!
    expect(form.getAttribute('method')).toBe('post')
    expect(form.getAttribute('action')).toBe('/collabora/cool.html?WOPISrc=x')
    expect(form.getAttribute('target')).toBe(frame.getAttribute('name'))
    expect((form.querySelector('input[name="access_token"]') as HTMLInputElement).value).toBe('tok')
    expect((form.querySelector('input[name="access_token_ttl"]') as HTMLInputElement).value).toBe('5')
    expect(frame.getAttribute('src')).toBeNull()
    expect(submitMock).toHaveBeenCalledTimes(1)
  })

  it('a URL that still carries its token loads as it is', () => {
    render(<CollaboraFrame url="/collabora/cool.html?WOPISrc=x&access_token=old" />)
    expect(document.querySelector('form')).toBeNull()
    expect(document.querySelector('iframe')!.getAttribute('src')).toContain('access_token=old')
    expect(submitMock).not.toHaveBeenCalled()
  })
})

const header = () => (document.querySelector('input[name="access_token"]') as HTMLInputElement | null)?.value

const doc = { name: 'a.docx', path: 'workspace/a.docx', type: 'file' } as never
const minted = (tok: string) => ({
    ok: true,
  json: async () => ({ wopi_url: `/collabora/cool.html?WOPISrc=${tok}`, access_token: tok, access_token_ttl: 1 }),
})

describe('the workspace document preview', () => {
  it('mints on each load: the first, Reload, a file update', async () => {
    apiFetchMock.mockResolvedValueOnce(minted('ws-1')).mockResolvedValueOnce(minted('ws-2'))
      .mockResolvedValueOnce(minted('ws-3'))
    render(<FilePreviewBody agent="pa" node={doc} canWrite onClose={() => {}} />)
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1))
    expect(String(apiFetchMock.mock.calls[0][0])).toBe('/v1/documents/wopi-url')
    expect(header()).toBe('ws-1')
    expect(document.querySelector('iframe')!.getAttribute('src')).toBeNull()
    fireEvent.click(screen.getByTitle('Reload'))
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(2))
    expect(header()).toBe('ws-2')
    act(() => live.reload!())
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(3))
    expect(header()).toBe('ws-3')
    expect(apiFetchMock).toHaveBeenCalledTimes(3)
  })

  it('a document over one save opens to read only, and the preview says why', async () => {
    apiFetchMock.mockResolvedValueOnce({ ok: true, json: async () => ({ ...await minted('ws-1').json(), read_only_over: 2 * 1024 ** 3 }) })
    render(<FilePreviewBody agent="pa" node={doc} canWrite onClose={() => {}} />)
    await waitFor(() => expect(screen.getByText('This document is larger than 2 GB. You can read it, but not edit it.')).toBeInTheDocument())
  })

  it('a reload posts once, when its mint lands, never the previous token first', async () => {
    let land: (v: unknown) => void = () => {}
    apiFetchMock.mockResolvedValueOnce(minted('ws-1'))
      .mockReturnValueOnce(new Promise((r) => { land = r }))
    render(<FilePreviewBody agent="pa" node={doc} canWrite onClose={() => {}} />)
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByTitle('Reload'))
    await act(async () => { await Promise.resolve() })
    expect(submitMock).toHaveBeenCalledTimes(1)          // the old frame stays, nothing posted
    expect(header()).toBe('ws-1')
    await act(async () => { land(minted('ws-2')) })
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(2))
    expect(header()).toBe('ws-2')
  })

  it('a failed re-mint shows the error with Retry, not a token that may be past its end', async () => {
    apiFetchMock.mockResolvedValueOnce(minted('ws-1'))
      .mockResolvedValueOnce({ ok: false, status: 404, text: async () => JSON.stringify({ detail: 'Preview not found' }) })
      .mockResolvedValueOnce(minted('ws-3'))
    render(<FilePreviewBody agent="pa" node={doc} canWrite onClose={() => {}} />)
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1))
    fireEvent.click(screen.getByTitle('Reload'))
    await waitFor(() => expect(screen.getByText('Preview not found.')).toBeInTheDocument())
    expect(document.querySelector('iframe')).toBeNull()
    fireEvent.click(screen.getByText('Retry'))
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(2))
    expect(header()).toBe('ws-3')
  })

  it("recovers from Collabora's server-side idle end by minting again, unless its banner is up", async () => {
    apiFetchMock.mockResolvedValueOnce(minted('ws-1')).mockResolvedValueOnce(minted('ws-2'))
    const { unmount } = render(<FilePreviewBody agent="pa" node={doc} canWrite onClose={() => {}} />)
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1))
    const closed = () => act(() => {
      window.dispatchEvent(new MessageEvent('message', {
        data: JSON.stringify({ MessageId: 'Session_Closed', Values: { Reason: 'DocumentIdle' } }),
        source: document.querySelector('iframe')!.contentWindow,
      }))
    })
    const back = () => act(() => {
      document.querySelector('iframe')!.dispatchEvent(new Event('pointerover', { bubbles: true }))
    })
    closed()
    back()
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(2))
    expect(header()).toBe('ws-2')
    unmount()

    live.banner = true
    submitMock.mockReset()
    apiFetchMock.mockReset()
    apiFetchMock.mockResolvedValue(minted('ws-3'))
    render(<FilePreviewBody agent="pa" node={doc} canWrite onClose={() => {}} />)
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1))
    closed()
    back()
    await act(async () => { await Promise.resolve() })
    expect(apiFetchMock).toHaveBeenCalledTimes(1)
  })

  const fromEditor = (MessageId: string, origin = '') => act(() => {
    window.dispatchEvent(new MessageEvent('message', {
      data: JSON.stringify({ MessageId, Values: { Reason: 'DocumentIdle' } }),
      source: document.querySelector('iframe')!.contentWindow, origin,
    }))
  })
  const refuse = (wopiId: string) => act(() => {
    emitRefusedSave({ file_id: 'f', wopi_id: wopiId, why: 'changed', kept: true, agent_slug: 'pa', rel_path: 'workspace/a.docx' })
  })

  it("shows the bar of this document's refused save, and while it shows nothing reloads by itself", async () => {
    apiFetchMock.mockResolvedValue(minted('ws-1'))
    render(<FilePreviewBody agent="pa" node={doc} canWrite onClose={() => {}} />)
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1))
    refuse('ws-other')
    expect(screen.queryByText(BAR_SAYS.changed)).toBeNull()
    refuse('ws-1')
    expect(screen.getByText(BAR_SAYS.changed)).toBeInTheDocument()
    expect(screen.getByText(BAR_KEPT)).toBeInTheDocument()
    const asked = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(asked)
    expect(asked.defaultPrevented).toBe(true)
    fromEditor('Session_Closed')
    act(() => { document.querySelector('iframe')!.dispatchEvent(new Event('pointerover', { bubbles: true })) })
    await act(async () => { await Promise.resolve() })
    expect(apiFetchMock).toHaveBeenCalledTimes(1)
  })

  it("says so when the renewal of the editor's pass is refused", async () => {
    apiFetchMock.mockResolvedValueOnce(minted('ws-1'))
      .mockResolvedValueOnce({ ok: false, status: 403, json: async () => ({}) })
    render(<FilePreviewBody agent="pa" node={doc} canWrite onClose={() => {}} />)
    await waitFor(() => expect(submitMock).toHaveBeenCalledTimes(1))
    fromEditor('App_TokenExpiring', window.location.origin)
    await waitFor(() => expect(screen.getByText(RENEW_REFUSED)).toBeInTheDocument())
    expect(String(apiFetchMock.mock.calls[1][0])).toBe('/v1/documents/wopi-renew')
  })
})

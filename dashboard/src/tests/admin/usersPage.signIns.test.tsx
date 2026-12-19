import { describe, it, expect, vi } from 'vitest'
import { act, screen, fireEvent, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { answerDialog, findAlertDialog, renderWithDialogs } from '../dialogsHarness'

// ─── The Users page: where a person is signed in, "Sign out" on one row
//     with a question that says only that device ends ───

const h = vi.hoisted(() => ({ ended: [] as string[], rows: [] as any[], gone: false, toast: vi.fn() }))

vi.mock('@/lib/http/apiJson', async (orig) => ({
  ...(await orig<typeof import('@/lib/http/apiJson')>()),
  apiJson: vi.fn(async (path: string) => {
    if (path === '/v1/admin/users/pm/sign-ins') return { sign_ins: h.rows }
    const one = path.match(/^\/v1\/admin\/users\/pm\/sign-ins\/([^/]+)\/sign-out$/)
    if (one && h.gone) {
      const { ApiError } = await import('@/lib/http/apiJson')
      throw new ApiError(404, 'This browser or app was already signed out.', null, null)
    }
    if (one) { h.ended.push(decodeURIComponent(one[1])); return { status: 'ok' } }
    throw new Error(`unexpected ${path}`)
  }),
}))

vi.mock('@/lib/appToasts', () => ({ emitAppToast: h.toast, onAppToast: () => () => {} }))

import { PersonSignIns } from '@/pages/admin/UsersPage.signIns'

const PHONE = { id: 'phone', device: 'OtoDock app on Android', last_used_at: '2026-01-02T10:00:00+00:00', current: false }

function show() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderWithDialogs(<QueryClientProvider client={qc}><PersonSignIns sub="pm" name="Site PM" /></QueryClientProvider>)
}

describe('A person\'s sign-ins on the Users page', () => {
  it('signs one device out after a question that names it', async () => {
    h.rows = [PHONE]; h.gone = false; h.ended = []
    show()
    await screen.findByText('Where the user is signed in')
    fireEvent.click(await screen.findByRole('button', { name: 'Sign out' }))
    const dialog = await findAlertDialog('Sign Site PM out of OtoDock app on Android?')
    expect(dialog.textContent).toContain('Only this browser or app is signed out.')
    expect(h.ended).toEqual([])
    await act(async () => { await answerDialog('Sign out') })
    await waitFor(() => expect(h.ended).toEqual(['phone']))
  })

  it('says no browser or app is listed, never that the user is signed in nowhere', async () => {
    h.rows = []
    show()
    await screen.findByText('No browser or app is listed.')
    expect(screen.queryByText(/Not signed in anywhere/)).toBeNull()
  })

  it('says a row that was already signed out is, and reads the list again', async () => {
    h.rows = [PHONE]; h.gone = true; h.toast.mockClear()
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Sign out' }))
    await act(async () => { await answerDialog('Sign out') })
    await waitFor(() => expect(h.toast).toHaveBeenCalledWith(expect.objectContaining({
      title: 'Already signed out', body: 'This browser or app was already signed out.' })))
  })
})

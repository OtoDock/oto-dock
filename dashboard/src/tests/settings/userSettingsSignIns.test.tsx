import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, screen, fireEvent, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { answerDialog, findAlertDialog, renderWithDialogs } from '../dialogsHarness'

// ─── User Settings, Security: where the person is signed in, "Sign out" on
//     each other device, "Sign out everywhere else" with words that say what
//     ends, and the box under the password form ───

const h = vi.hoisted(() => ({
  list: { sign_ins: [] as any[] },
  signedOut: [] as string[],
  others: 0,
  provider: 'local',
  puts: [] as any[],
}))

vi.mock('@/api/auth', () => ({
  MY_SIGN_INS_KEY: ['my-sign-ins'],
  fetchCurrentUser: vi.fn(async () => null),
}))
vi.mock('@/lib/http/apiJson', async (orig) => ({
  ...(await orig<typeof import('@/lib/http/apiJson')>()),
  apiJson: vi.fn(async (path: string) => {
    if (path === '/v1/users/me/sign-ins') return h.list
    if (path === '/v1/users/me/sign-out-others') { h.others += 1; return { status: 'ok' } }
    const one = path.match(/^\/v1\/users\/me\/sign-ins\/([^/]+)\/sign-out$/)
    if (one) { h.signedOut.push(decodeURIComponent(one[1])); return { status: 'ok' } }
    throw new Error(`unexpected ${path}`)
  }),
  apiOk: vi.fn(async (_path: string, init: RequestInit) => { h.puts.push(JSON.parse(String(init.body))) }),
}))
vi.mock('@/hooks/useFlag', () => ({ useFlag: () => true }))
vi.mock('@/api/webauthn', () => ({
  listPasskeys: vi.fn(async () => ({ enabled: false, rp_host: '', passkeys: [] })),
  passkeySupported: () => false,
  registerPasskey: vi.fn(), renamePasskey: vi.fn(), deletePasskey: vi.fn(),
}))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { role: 'member', email: 'me@x', auth_provider: h.provider }, setUser: vi.fn() }),
}))

import { MySignInsCard } from '@/pages/UserSettings.signIns'
import { SecuritySection } from '@/pages/UserSettings.general'

const NOW = new Date().toISOString()

function show(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return renderWithDialogs(<QueryClientProvider client={qc}><MemoryRouter>{ui}</MemoryRouter></QueryClientProvider>)
}

beforeEach(() => {
  h.list = {
    sign_ins: [
      { id: 'here', device: 'Chrome on Windows', last_used_at: NOW, current: true },
      { id: 'phone', device: 'OtoDock app on Android', last_used_at: '2026-01-02T10:00:00+00:00', current: false },
    ],
  }
  h.signedOut = []; h.others = 0; h.provider = 'local'; h.puts = []
})

describe('Where you are signed in', () => {
  it('marks this device and offers "Sign out" on each other one', async () => {
    show(<MySignInsCard />)
    await screen.findByText('OtoDock app on Android')
    expect(screen.getByText('This device')).toBeTruthy()
    expect(screen.getByText('Active now')).toBeTruthy()
    const buttons = screen.getAllByRole('button', { name: 'Sign out' })
    expect(buttons).toHaveLength(1)
    fireEvent.click(buttons[0])
    await waitFor(() => expect(h.signedOut).toEqual(['phone']))
  })

  it('asks before "Sign out everywhere else", in words that say what ends', async () => {
    show(<MySignInsCard />)
    await screen.findByText('OtoDock app on Android')
    fireEvent.click(screen.getByRole('button', { name: 'Sign out everywhere else' }))
    const dialog = await findAlertDialog('Sign out everywhere else?')
    expect(dialog.textContent).toContain(
      'Every other browser and app signed in to your account is signed out. '
      + 'Your API keys, your computers and your running chats keep working.')
    expect(h.others).toBe(0)
    await act(async () => { await answerDialog('Sign out', 'Sign out everywhere else?') })
    await waitFor(() => expect(h.others).toBe(1))
  })

  it('says where computers and keys go, and carries no note about an update', async () => {
    show(<MySignInsCard />)
    await screen.findByText('OtoDock app on Android')
    expect(screen.queryByText(/before the last update/)).toBeNull()
    expect(screen.getByText(/Signing out does not remove your computers or your API keys/)).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Remote Machines' }).getAttribute('href')).toBe('/user-settings/remote-machines')
    expect(screen.getByRole('link', { name: 'Integrations' }).getAttribute('href')).toBe('/user-settings/integrations')
  })
})

describe('Security for every person', () => {
  it('shows a single sign-on person the list and no password card', async () => {
    h.provider = 'oidc:company'
    show(<SecuritySection />)
    await screen.findByText('Where you are signed in')
    expect(screen.queryByText('Change Password')).toBeNull()
  })

  it('a password change ends nothing unless the box is ticked', async () => {
    show(<SecuritySection />)
    await screen.findByText('Where you are signed in')
    const fill = () => {
      fireEvent.change(screen.getByPlaceholderText('Current password'), { target: { value: 'old one 1' } })
      fireEvent.change(screen.getByPlaceholderText('New password'), { target: { value: 'new one 2' } })
      fireEvent.change(screen.getByPlaceholderText('Confirm new password'), { target: { value: 'new one 2' } })
    }
    expect(screen.getByText(/Tick this if someone else may know your password/)).toBeTruthy()
    fill()
    fireEvent.click(screen.getByRole('button', { name: 'Change Password' }))
    await waitFor(() => expect(h.puts).toHaveLength(1))
    expect(h.puts[0].sign_out_others).toBe(false)
    fill()
    fireEvent.click(screen.getByLabelText('Also sign out of your other devices'))
    fireEvent.click(screen.getByRole('button', { name: 'Change Password' }))
    await waitFor(() => expect(h.puts).toHaveLength(2))
    expect(h.puts[1].sign_out_others).toBe(true)
  })
})

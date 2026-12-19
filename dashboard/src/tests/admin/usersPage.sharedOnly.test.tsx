import { describe, it, expect, vi, beforeEach } from 'vitest'
import { act, render, screen, fireEvent, within, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { answerDialog, findAlertDialog, renderWithDialogs } from '../dialogsHarness'

// ─── A Shared-only agent takes editor or manager assignments only: the
//     admin Users page offers no viewer or contributor role there, starts a
//     newly ticked Shared-only agent at editor, and shows a lower row an
//     older install holds as a disabled, marked option. ───────────────────

const h = vi.hoisted(() => ({
  users: [] as any[],
  puts: [] as any[],
  signedOut: [] as string[],
  resets: [] as any[],
  listReads: 0,
}))

vi.mock('@/api/auth', () => ({
  signInsOfKey: (sub: string) => ['sign-ins-of', sub],
  apiFetch: vi.fn(async (url: string, init?: RequestInit) => {
    if (url === '/v1/admin/users') return new Response(JSON.stringify({ users: h.users }))
    if (url === '/v1/admin/users/pm/sign-ins') {
      h.listReads += 1
      return new Response(JSON.stringify({ sign_ins: [] }))
    }
    if (url === '/v1/agents?all=true') {
      return new Response(JSON.stringify({ agents: [
        { name: 'office', collaborative: false, default_scope: 'agent' },
        { name: 'site', collaborative: true, default_scope: 'user' },
        { name: 'solo', collaborative: false, default_scope: 'user' },
        { name: 'desk', collaborative: true, default_scope: 'agent' },
      ] }))
    }
    if (url.endsWith('/reset-password')) {
      h.resets.push(JSON.parse(String(init?.body ?? '{}')))
      return new Response(JSON.stringify({ temp_password: 'tmp-pass-42' }))
    }
    if (url.endsWith('/agents') && init?.method === 'PUT') {
      h.puts.push(JSON.parse(String(init.body)))
      return new Response('{}')
    }
    return new Response('{}')
  }),
  fetchAuthConfig: vi.fn(async () => ({})),
  signOutEverywhere: vi.fn(async (sub: string) => { h.signedOut.push(sub); return { status: 'ok' } }),
}))
vi.mock('@/api/executionLayers', () => ({ useSetPlatformAuth: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve()), isPending: false }) }))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { role: 'admin', sub: 'admin', agent_roles: {} }, refreshUser: vi.fn() }),
}))

import UsersPage from '@/pages/admin/UsersPage'

function person(agentRoles: Record<string, string>) {
  return {
    sub: 'pm', email: 'pm@x', name: 'Site PM', role: 'member', agents: Object.keys(agentRoles),
    agent_roles: agentRoles, default_agent: '', allow_platform_auth: 0, created_at: '', last_login: '',
  }
}

async function openEditor() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  renderWithDialogs(<QueryClientProvider client={qc}><UsersPage /></QueryClientProvider>)
  const edit = await screen.findAllByRole('button', { name: 'Edit' })
  fireEvent.click(edit[0])
  await screen.findAllByText('office')
}

function roleSelectOf(agent: string): HTMLSelectElement {
  const label = screen.getAllByText(agent).map((el) => el.closest('label')).find(Boolean)!
  return within(label as HTMLElement).getByRole('combobox') as HTMLSelectElement
}

describe('Users page on a Shared-only agent', () => {
  beforeEach(() => { h.puts = [] })

  it('offers editor and manager only, and starts a ticked Shared-only agent at editor', async () => {
    h.users = [person({ site: 'viewer' })]
    await openEditor()
    const officeBox = screen.getAllByText('office').map((el) => el.closest('label')).find(Boolean)!
    fireEvent.click(within(officeBox as HTMLElement).getByRole('checkbox'))
    const select = roleSelectOf('office')
    expect(select.value).toBe('editor')
    const values = Array.from(select.options).map((o) => o.value)
    expect(values).toEqual(['editor', 'manager'])
    // The collaborative agent still offers every role.
    expect(Array.from(roleSelectOf('site').options).map((o) => o.value))
      .toEqual(['viewer', 'contributor', 'editor', 'manager'])
    fireEvent.click(screen.getByRole('button', { name: /Save/ }))
    await waitFor(() => expect(h.puts).toHaveLength(1))
    expect(h.puts[0].agent_roles).toEqual({ site: 'viewer', office: 'editor' })
  })

  it('shows a lower row an older install holds as a disabled option', async () => {
    h.users = [person({ office: 'contributor' })]
    await openEditor()
    const select = roleSelectOf('office')
    expect(select.value).toBe('contributor')
    const legacy = Array.from(select.options).find((o) => o.value === 'contributor')!
    expect(legacy.disabled).toBe(true)
    expect(Array.from(select.options).map((o) => o.value)).toEqual(['contributor', 'editor', 'manager'])
  })

  it('signs a person out of every device after a confirm', async () => {
    h.users = [person({ site: 'viewer' })]
    h.signedOut = []
    await openEditor()
    await waitFor(() => expect(h.listReads).toBeGreaterThan(0))
    const reads = h.listReads
    fireEvent.click(screen.getByRole('button', { name: 'Sign Out Everywhere' }))
    expect(h.signedOut).toEqual([])
    const dialog = await findAlertDialog(/out everywhere\?/)
    expect(dialog.textContent).toContain('The user is signed out of every browser and app, and their API keys stop working. '
      + 'Their running chats restart at their next message. Their computers and tasks stay.')
    await act(async () => { await answerDialog('Sign out everywhere', /out everywhere\?/) })
    await waitFor(() => expect(h.signedOut).toEqual(['pm']))
    // The list on the page is read again: no row stays with its "Sign out".
    await waitFor(() => expect(h.listReads).toBeGreaterThan(reads))
  })
})

// ─── A reset password shows in the card of the user it was reset for, not
//     at the top of the page above a long list ───

describe('Users page: the one-time password after a reset', () => {
  it("shows inside that user's card, under the Account actions, Copy focused", async () => {
    h.users = [
      { ...person({ site: 'viewer' }), sub: 'a', name: 'Alice', email: 'a@x' },
      { ...person({ site: 'viewer' }), sub: 'b', name: 'Bob', email: 'b@x' },
      { ...person({ site: 'viewer' }), sub: 'c', name: 'Carol', email: 'c@x' },
    ]
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderWithDialogs(<QueryClientProvider client={qc}><UsersPage /></QueryClientProvider>)
    const edits = await screen.findAllByRole('button', { name: 'Edit' })
    fireEvent.click(edits[1])
    fireEvent.click(await screen.findByRole('button', { name: 'Reset Password' }))
    await act(async () => { await answerDialog('Reset password', /Reset the password of b@x\?/) })
    const result = await screen.findByTestId('reset-password-result')
    expect(result).toHaveTextContent('tmp-pass-42')
    const follows = (a: Node, b: Node) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)
    // Under the Account actions, where Reset Password was pressed.
    expect(follows(screen.getByRole('button', { name: 'Reset Password' }), result)).toBe(true)
    expect(follows(screen.getByText('Bob'), result)).toBe(true)
    expect(follows(result, screen.getByText('Carol'))).toBe(true)
    expect(within(result).getByRole('button', { name: 'Copy' })).toHaveFocus()
    // Dismiss takes its own button away: the focus goes back to Reset Password.
    fireEvent.click(within(result).getByRole('button', { name: 'Dismiss' }))
    expect(screen.queryByTestId('reset-password-result')).toBeNull()
    expect(screen.getByRole('button', { name: 'Reset Password' })).toHaveFocus()
  })

  it('signs the person out with the reset only when its box is ticked', async () => {
    h.users = [person({ site: 'viewer' })]
    h.resets = []
    await openEditor()
    fireEvent.click(screen.getByRole('button', { name: 'Reset Password' }))
    await act(async () => { await answerDialog('Reset password', /Reset the password of pm@x\?/) })
    await waitFor(() => expect(h.resets).toEqual([{ sign_out: false }]))
    const reads = h.listReads
    fireEvent.click(screen.getByRole('button', { name: 'Reset Password' }))
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog.textContent).toContain('Without this, the user stays signed in. Every browser and app asks them for the temporary password and a new one.')
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /Also sign the user out of every browser and app/ }))
    await act(async () => { await answerDialog('Reset password', /Reset the password of pm@x\?/) })
    await waitFor(() => expect(h.resets).toEqual([{ sign_out: false }, { sign_out: true }]))
    await waitFor(() => expect(h.listReads).toBeGreaterThan(reads))
  })

  it('shows when each person last signed in, and Never signed in for an unused account', async () => {
    h.users = [
      { ...person({ site: 'viewer' }), sub: 'a', email: 'a@x', name: 'Ann', last_login: '2026-10-27T10:00:00+00:00' },
      { ...person({ site: 'viewer' }), sub: 'b', email: 'b@x', name: 'Bob', last_login: '' },
    ]
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderWithDialogs(<QueryClientProvider client={qc}><UsersPage /></QueryClientProvider>)
    expect(await screen.findByText(/^Last login /)).toBeInTheDocument()
    expect(screen.getAllByText(/^Last login /)).toHaveLength(1)
    expect(screen.getByText('Never signed in')).toBeInTheDocument()
  })
})

// ─── A ticked agent that works personal-first tells the admin what the new
//     person will see (and will not): their own space and the shared one ───

describe('Users page: the sentence under a personal-first agent', () => {
  it('shows it for a ticked Personal + shared agent and never for a Shared-only one', async () => {
    h.users = [person({ office: 'editor' })]
    await openEditor()
    expect(screen.queryByTestId('personal-first-hint-site')).toBeNull()
    const siteBox = screen.getAllByText('site').map((el) => el.closest('label')).find(Boolean)!
    fireEvent.click(within(siteBox as HTMLElement).getByRole('checkbox'))
    expect(screen.getByTestId('personal-first-hint-site').textContent)
      .toBe('They will see the shared space and their own, not yours.')
    expect(screen.queryByTestId('personal-first-hint-office')).toBeNull()
  })

  it('names the own space alone under Personal only, says nothing under Shared + personal, and goes on untick', async () => {
    h.users = [person({ office: 'editor' })]
    await openEditor()
    const box = (agent: string) => within(screen.getAllByText(agent).map((el) => el.closest('label')).find(Boolean) as HTMLElement)
      .getByRole('checkbox')
    fireEvent.click(box('solo'))
    expect(screen.getByTestId('personal-first-hint-solo').textContent).toBe('They will see their own space only, not yours.')
    fireEvent.click(box('desk'))
    expect(screen.queryByTestId('personal-first-hint-desk')).toBeNull()
    fireEvent.click(box('site'))
    expect(screen.getByTestId('personal-first-hint-site')).toBeTruthy()
    fireEvent.click(box('site'))
    expect(screen.queryByTestId('personal-first-hint-site')).toBeNull()
    expect(screen.getByTestId('personal-first-hint-solo')).toBeTruthy()
  })
})

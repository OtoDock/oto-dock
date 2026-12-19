import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor, act, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join, relative, resolve } from 'node:path'

// ─── Connecting a ChatGPT account in the one sign-in window, opened from
//     each AI Engines page: Admin's for the account the agents share,
//     Settings' for the person's own. The start names whose it is, the
//     finish carries the start's own login, Copy copies and says so, a
//     refused finish and a failed sign-in keep the window open with the
//     server's sentence, a sign-in the server no longer holds says it ended
//     and offers the start again, and a stored account the page did not
//     promise is named, read from the finish's own answer ───

const h = vi.hoisted(() => ({
  finishImpl: { current: async (_v: unknown): Promise<unknown> => ({}) },
  statusImpl: { current: async (): Promise<unknown> => ({ status: 'completed' }) },
  statusCalls: { current: 0 },
  finishCalls: { current: 0 },
  startArgs: [] as unknown[],
  finishArgs: [] as unknown[],
  copied: [] as string[],
  native: [] as boolean[],
  role: { current: 'admin' },
  page: { current: 'admin' as 'admin' | 'settings' },
  layersRef: { current: [] as unknown[] },
  adminLayers: { current: [] as unknown[] },
}))

vi.mock('@/lib/nativeBridge', () => ({ setNativeAuthInProgress: (on: boolean) => { h.native.push(on) } }))
vi.mock('@/lib/copyText', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/copyText')>()),
  copyOrSay: async (text: string) => { h.copied.push(text); return true },
}))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { role: h.role.current }, setUser: vi.fn() }),
}))
vi.mock('@/api/auth', () => ({ fetchCurrentUser: vi.fn(async () => null) }))
vi.mock('@/pages/admin/ExecutionLayersTab.sections', () => ({
  SetupBanner: () => null,
  ConnectOtodockPrompt: () => null,
  HostedRelaySection: () => null,
}))
vi.mock('@/pages/admin/ExecutionLayersTab.local', () => ({ LocalModelsSection: () => null }))
vi.mock('@/api/executionLayers', async (importOriginal) => {
  const mod = await importOriginal<typeof import('@/api/executionLayers')>()
  const idle = () => ({ mutate: () => {}, mutateAsync: async () => ({}), isPending: false, isError: false, error: null })
  const start = { mutateAsync: async (vars: unknown) => { h.startArgs.push(vars); return { url: 'https://auth.openai.com/device', user_code: 'ABCD-EFGH', login_id: 'login-1' } }, isPending: false }
  const status = { mutateAsync: () => { h.statusCalls.current += 1; return h.statusImpl.current() }, isPending: false }
  const finish = { mutateAsync: (vars: unknown) => { h.finishCalls.current += 1; h.finishArgs.push(vars); return h.finishImpl.current(vars) }, isPending: false }
  return {
    ...mod,
    // The list's own reads need a query client this test does not mount: answered as a list at rest.
    useListReading: () => ({ pending: false, reread: () => {} }),
    useAccountsLive: () => ({ data: undefined }),
    useStartOpenAIOAuth: () => start,
    useOpenAIOAuthStatus: () => status,
    useFinishOpenAIOAuth: () => finish,
    useStartClaudeOAuth: idle,
    useExchangeClaudeOAuth: idle,
    useAddSubscription: idle,
    useUpdateSubscription: idle,
    useDeleteSubscription: idle,
    useBulkAddModels: idle,
    useAddModel: idle,
    useUpdateModel: idle,
    useDeleteModel: idle,
    useDiscoverModels: idle,
    useAdminExecutionLayers: () => ({ data: h.adminLayers.current, isLoading: false, error: null }),
    useUserExecutionLayers: () => ({ data: h.layersRef.current, isLoading: false }),
    useUserAddSubscription: idle,
    useUserDeleteSubscription: idle,
    useUserUpdateSubscription: idle,
  }
})

import ExecutionLayersTab from '@/pages/admin/ExecutionLayersTab'
import { ExecutionLayersSection } from '@/pages/UserSettings.aiEngines'
import { ApiError } from '@/lib/http/apiJson'
import { codexLike } from '../fixtures/engines'

/** The server's answer for a sign-in it no longer holds. */
const ENDED = 'This sign-in has ended. Start it again.'
const ended = () => new ApiError(404, ENDED, ENDED, { detail: ENDED })
/** An older server's words for the same: a 404 is never read as done, whatever it says. */
const NOT_FOUND = 'Login session not found or already finished'
const notFound = () => new ApiError(404, NOT_FOUND, NOT_FOUND, { detail: NOT_FOUND })
/** The server's sentence for a code that passed its 15 minutes. */
const EXPIRED = 'The code expired after 15 minutes. Please start again.'
/** What the window says of an account already connected (Claude's sentence, without its advice). */
const ALREADY = 'a@example.com is already connected. Its login was refreshed. No new account was added.'
/** The same, for a row that names its account by an id: the usual ChatGPT row. */
const ALREADY_NO_EMAIL = 'This account is already connected. Its login was refreshed. No new account was added.'

const codex = codexLike()

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  // As the server answers: a new row, shared with the agents on Admin, the
  // person's own and not shared in Settings.
  h.finishImpl.current = async () => (h.page.current === 'admin' ? stored() : { subscription: sub(), created: true })
  h.statusImpl.current = async () => ({ status: 'completed' })
  h.statusCalls.current = 0
  h.finishCalls.current = 0
  h.startArgs.length = 0
  h.finishArgs.length = 0
  h.copied.length = 0
  h.native.length = 0
  h.role.current = 'admin'
  h.adminLayers.current = [{
    name: 'codex-cli', display_name: 'OpenAI Codex', capabilities: codex,
    subscriptions: { platform: [], user_count: 0 }, models: [], pool_stats: {},
  }]
})

/** Admin, AI Engines: the Codex engine's "+ Connect Account" opens the one window. */
function openAdmin() {
  h.page.current = 'admin'
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(<QueryClientProvider client={qc}><MemoryRouter><ExecutionLayersTab /></MemoryRouter></QueryClientProvider>)
  fireEvent.click(screen.getAllByText('Codex')[0])
  fireEvent.click(screen.getByRole('button', { name: '+ Connect Account' }))
  return screen.getByRole('dialog', { name: 'Connect a ChatGPT account' })
}

async function startAndComplete() {
  fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
  await screen.findByText('ABCD-EFGH')
  // The status poll runs every two seconds; the first tick answers completed.
  await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
}

const stored = (over: object = {}, created = true) => ({
  subscription: {
    id: 'p1', label: 'ChatGPT (subscription)', oauth_email: 'a@example.com', auth_type: 'oauth',
    status: 'active', use_personal: true, contribute_platform: true, ...over,
  },
  created,
})

describe('Admin, AI Engines: the one window, for the account the agents share', () => {
  it('starts a sign-in for the platform and says whose account it is', async () => {
    const dialog = openAdmin()
    expect(dialog).toHaveTextContent(
      'Click below to sign in with a ChatGPT account. Your agents will use it. Your own chats can use it too.')
    expect(dialog).not.toHaveTextContent('To stop that')
    await startAndComplete()
    expect(h.startArgs).toEqual([{ layer: 'codex-cli', ownerType: 'platform' }])
    expect(h.finishArgs).toEqual([{ loginId: 'login-1', layer: 'codex-cli' }])
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  })

  it('copies the code with Copy and says it copied', async () => {
    h.statusImpl.current = async () => ({ status: 'pending' })
    openAdmin()
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    expect(screen.getByRole('status')).toHaveTextContent('Waiting for you to sign in...')
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()
    expect(h.copied).toEqual(['ABCD-EFGH'])
  })

  it('holds the native sign-in flag while the code is out, and lets it go on close', async () => {
    h.statusImpl.current = async () => ({ status: 'pending' })
    openAdmin()
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    expect(h.native[h.native.length - 1]).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(h.native[h.native.length - 1]).toBe(false)
  })

  it('a refused finish keeps the window open with the server sentence', async () => {
    const refusal = 'This login did not identify a ChatGPT account, so it was not stored.'
    h.finishImpl.current = async () => { throw new Error(refusal) }
    openAdmin()
    await startAndComplete()
    expect(await screen.findByText(refusal)).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it("a finish answered 404 says the server's words and offers the start again, never done", async () => {
    h.finishImpl.current = async () => { throw notFound() }
    openAdmin()
    await startAndComplete()
    expect(await screen.findByText(NOT_FOUND)).toBeInTheDocument()
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Connect' })).toBeInTheDocument()
  })

  it('a poll of a sign-in that ended stops, says so and offers the start again', async () => {
    h.statusImpl.current = async () => { throw ended() }
    openAdmin()
    await startAndComplete()
    expect(await screen.findByText(ENDED)).toBeInTheDocument()
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Connect' })).toBeInTheDocument()
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(h.statusCalls.current).toBe(1)
    expect(h.finishCalls.current).toBe(0)
  })

  it("a poll answered failed stops, shows the server's sentence and offers the start again", async () => {
    h.statusImpl.current = async () => ({ status: 'failed', message: EXPIRED })
    openAdmin()
    await startAndComplete()
    expect(await screen.findByText(EXPIRED)).toBeInTheDocument()
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Connect' })).toBeInTheDocument()
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(h.statusCalls.current).toBe(1)
    expect(h.finishCalls.current).toBe(0)
  })

  it('a poll answered failed with no sentence says Login failed', async () => {
    h.statusImpl.current = async () => ({ status: 'failed' })
    openAdmin()
    await startAndComplete()
    expect(await screen.findByText('Login failed')).toBeInTheDocument()
    expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Connect' })).toBeInTheDocument()
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(h.statusCalls.current).toBe(1)
    expect(h.finishCalls.current).toBe(0)
  })

  it('says so when the sign-in renewed an account already connected', async () => {
    h.finishImpl.current = async () => stored({}, false)
    openAdmin()
    await startAndComplete()
    expect((await screen.findByTestId('device-code-notice')).textContent).toBe(ALREADY)
    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it("says so when the sign-in renewed the admin's own account the agents do not share", async () => {
    h.finishImpl.current = async () => stored({ contribute_platform: false }, false)
    openAdmin()
    await startAndComplete()
    expect((await screen.findByTestId('device-code-notice')).textContent).toBe(
      `${ALREADY} Your agents do not use it. To share it, tick Shared with agents on its row in Settings, AI Engines.`)
    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it("says so for the admin's own row the agents do not share, named by an id", async () => {
    h.finishImpl.current = async () => stored({ contribute_platform: false, oauth_email: 'acct-9f2c' }, false)
    openAdmin()
    await startAndComplete()
    expect((await screen.findByTestId('device-code-notice')).textContent).toBe(
      `${ALREADY_NO_EMAIL} Your agents do not use it. To share it, tick Shared with agents on its row in Settings, AI Engines.`)
  })

  it('says so when the account it renewed is disabled', async () => {
    h.finishImpl.current = async () => stored({ status: 'disabled' }, false)
    openAdmin()
    await startAndComplete()
    expect((await screen.findByTestId('device-code-notice')).textContent)
      .toBe('Its login was refreshed. The account is still disabled.')
  })
})

// ─── The same login from User Settings, AI Engines: the steps live in a
//     dialog, and closing it ends the wait for good ───

const sub = (over: object = {}) => ({
  id: 's1', label: 'ChatGPT Plus', oauth_email: 'a@example.com', auth_type: 'oauth',
  status: 'active', use_personal: true, contribute_platform: false, ...over,
})

function renderCodexCard(subs: object[]) {
  h.page.current = 'settings'
  h.layersRef.current = [{
    name: 'codex-cli', display_name: 'OpenAI Codex', user_subscriptions: subs,
    platform_available: true, allow_platform_auth: true, capabilities: codex,
  }]
  render(<MemoryRouter><ExecutionLayersSection /></MemoryRouter>)
  fireEvent.click(screen.getByText('Codex', { selector: 'span' }))
}

describe('User Settings: Connect ChatGPT in a dialog', () => {
  it('the device code shows in the dialog, a finished login closes it', async () => {
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    const dialog = screen.getByRole('dialog', { name: 'Connect your ChatGPT account' })
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    expect(await screen.findByText('ABCD-EFGH')).toBeInTheDocument()
    expect(dialog).toContainElement(screen.getByText('ABCD-EFGH'))
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(h.finishCalls.current).toBe(1)
  })

  it("the verification page opens without a handle back to this page", async () => {
    h.statusImpl.current = async () => ({ status: 'pending' })
    const open = vi.spyOn(window, 'open').mockReturnValue(null)
    try {
      renderCodexCard([])
      fireEvent.click(screen.getByText('Connect your ChatGPT account'))
      fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
      await screen.findByText('ABCD-EFGH')
      fireEvent.click(screen.getByRole('button', { name: 'Open' }))
      expect(open).toHaveBeenCalledWith('https://auth.openai.com/device', '_blank', 'noopener,noreferrer')
    } finally {
      open.mockRestore()
    }
  })

  it('a status call slower than the poll is never overlapped, so the login finishes once', async () => {
    let answer: (v: unknown) => void = () => {}
    h.statusImpl.current = () => new Promise((resolve) => { answer = resolve })
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    // Three periods pass while the first status call is still out.
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(h.statusCalls.current).toBe(1)
    await act(async () => { answer({ status: 'completed' }) })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(h.finishCalls.current).toBe(1)
  })

  it("a finish answered 404 says the server's words in the dialog and offers the start again", async () => {
    h.finishImpl.current = async () => { throw notFound() }
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(await screen.findByText(NOT_FOUND)).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toContainElement(screen.getByRole('button', { name: 'Connect' }))
  })

  it("a poll answered failed stops, shows the server's sentence in the dialog and offers the start again", async () => {
    h.statusImpl.current = async () => ({ status: 'failed', message: EXPIRED })
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(await screen.findByText(EXPIRED)).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toContainElement(screen.getByRole('button', { name: 'Connect' }))
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(h.statusCalls.current).toBe(1)
    expect(h.finishCalls.current).toBe(0)
  })

  it('a poll answered failed with no sentence says Login failed in the dialog', async () => {
    h.statusImpl.current = async () => ({ status: 'failed' })
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(await screen.findByText('Login failed')).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toContainElement(screen.getByRole('button', { name: 'Connect' }))
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(h.statusCalls.current).toBe(1)
    expect(h.finishCalls.current).toBe(0)
  })

  it('a poll of a sign-in that ended stops and says so in the dialog', async () => {
    h.statusImpl.current = async () => { throw ended() }
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(await screen.findByText(ENDED)).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toContainElement(screen.getByRole('button', { name: 'Connect' }))
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(h.statusCalls.current).toBe(1)
    expect(h.finishCalls.current).toBe(0)
  })

  it('Cancel stops the poll: no status call after it', async () => {
    h.statusImpl.current = async () => ({ status: 'pending' })
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    const calls = h.statusCalls.current
    expect(calls).toBeGreaterThan(0)
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    await act(async () => { await vi.advanceTimersByTimeAsync(6100) })
    expect(h.statusCalls.current).toBe(calls)
  })

  it('a status answer that lands after a cancel finishes nothing', async () => {
    let answer: (v: unknown) => void = () => {}
    h.statusImpl.current = () => new Promise((resolve) => { answer = resolve })
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(h.statusCalls.current).toBe(1)
    fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    await act(async () => { answer({ status: 'completed' }) })
    expect(h.finishCalls.current).toBe(0)
  })

  it('a Reconnect that signs in as another account says so in the dialog', async () => {
    h.finishImpl.current = async () => ({ subscription: sub({ id: 's2', oauth_email: 'b@example.com' }), created: true })
    renderCodexCard([sub({ status: 'expired' })])
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(await screen.findByText(/You signed in as b@example.com, so a new subscription was added/)).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })

  it('a Reconnect that refreshed another account already connected says so', async () => {
    h.finishImpl.current = async () => ({ subscription: sub({ id: 's2', oauth_email: 'b@example.com' }), created: false })
    renderCodexCard([sub({ status: 'expired' }), sub({ id: 's2', oauth_email: 'b@example.com' })])
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(await screen.findByText(/You signed in as b@example.com, which is already connected\./)).toBeInTheDocument()
    expect(screen.getByRole('dialog')).toHaveTextContent('“ChatGPT Plus (a@example.com)” is still expired')
  })

  it('starts a sign-in for the person, with the finish carrying its own login', async () => {
    h.role.current = 'member'
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    const dialog = screen.getByRole('dialog', { name: 'Connect your ChatGPT account' })
    expect(dialog).toHaveTextContent('Click below to sign in with your ChatGPT account.')
    expect(dialog).not.toHaveTextContent('To stop that')
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(h.startArgs).toEqual([{ layer: 'codex-cli', ownerType: 'user' }])
    expect(h.finishArgs).toEqual([{ loginId: 'login-1', layer: 'codex-cli' }])
  })

  it("tells an admin their own account is shared with the agents too", () => {
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    expect(screen.getByRole('dialog')).toHaveTextContent(
      'Your agents will use it too. To stop that, untick Shared with agents on its row.')
  })

  it("tells an admin nothing of sharing on a Reconnect, which renews a row as it is", () => {
    renderCodexCard([sub({ status: 'expired' })])
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }))
    expect(screen.getByRole('dialog')).toHaveTextContent('Click below to sign in again as a@example.com.')
    expect(screen.getByRole('dialog')).not.toHaveTextContent('To stop that')
  })

  it('a Reconnect that renewed the row it was pressed on closes', async () => {
    h.finishImpl.current = async () => ({ subscription: sub(), created: false })
    renderCodexCard([sub({ status: 'expired' })])
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(h.finishCalls.current).toBe(1)
  })

  it('Add another account that renewed an account already connected says so', async () => {
    h.finishImpl.current = async () => ({ subscription: sub(), created: false })
    renderCodexCard([sub()])
    fireEvent.click(screen.getByText('Add another account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect((await screen.findByTestId('device-code-notice')).textContent).toBe(ALREADY)
    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('Add another account that renewed a row named by an id says so without an address', async () => {
    const row = sub({ oauth_email: 'acct-9f2c' })
    h.finishImpl.current = async () => ({ subscription: row, created: false })
    renderCodexCard([row])
    fireEvent.click(screen.getByText('Add another account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect((await screen.findByTestId('device-code-notice')).textContent).toBe(ALREADY_NO_EMAIL)
  })

  it('copies the code with Copy and says it copied', async () => {
    h.statusImpl.current = async () => ({ status: 'pending' })
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeInTheDocument()
    expect(h.copied).toEqual(['ABCD-EFGH'])
  })

  it('holds the native sign-in flag while the code is out, and lets it go on close', async () => {
    h.statusImpl.current = async () => ({ status: 'pending' })
    renderCodexCard([])
    fireEvent.click(screen.getByText('Connect your ChatGPT account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    expect(h.native[h.native.length - 1]).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    expect(h.native[h.native.length - 1]).toBe(false)
  })

  it("a Reconnect reads a new account from the finish's answer, whatever the list shows", async () => {
    // The finish refreshes the list before it answers: the card lists the
    // new row by then, and the answer says it is new.
    const before = [sub({ status: 'expired' })]
    let rerender: () => void = () => {}
    h.finishImpl.current = async () => {
      h.layersRef.current = [{ ...(h.layersRef.current[0] as object), user_subscriptions: [...before, sub({ id: 's2', oauth_email: 'b@example.com' })] }]
      rerender()
      return { subscription: sub({ id: 's2', oauth_email: 'b@example.com' }), created: true }
    }
    h.layersRef.current = [{
      name: 'codex-cli', display_name: 'OpenAI Codex', user_subscriptions: before,
      platform_available: true, allow_platform_auth: true, capabilities: codex,
    }]
    const r = render(<MemoryRouter><ExecutionLayersSection /></MemoryRouter>)
    rerender = () => r.rerender(<MemoryRouter><ExecutionLayersSection /></MemoryRouter>)
    fireEvent.click(screen.getByText('Codex', { selector: 'span' }))
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(await screen.findByText(/You signed in as b@example.com, so a new subscription was added/)).toBeInTheDocument()
  })

  it('a Reconnect that signs in as an account named by an id says a different account', async () => {
    h.finishImpl.current = async () => ({ subscription: sub({ id: 's2', oauth_email: 'acct-9f2c' }), created: true })
    renderCodexCard([sub({ status: 'expired' })])
    fireEvent.click(screen.getByRole('button', { name: 'Reconnect' }))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect(await screen.findByText(/You signed in as a different account, so a new subscription was added/)).toBeInTheDocument()
  })

  it('says so when the account it renewed is disabled', async () => {
    h.finishImpl.current = async () => ({ subscription: sub({ status: 'disabled' }), created: false })
    renderCodexCard([sub()])
    fireEvent.click(screen.getByText('Add another account'))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    await screen.findByText('ABCD-EFGH')
    await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
    expect((await screen.findByTestId('device-code-notice')).textContent)
      .toBe('Its login was refreshed. The account is still disabled.')
  })
})

// ─── Only the one window starts a ChatGPT sign-in: no page keeps a copy ───

const SRC = resolve(__dirname, '..', '..')
const sources = (dir: string): string[] => readdirSync(dir).flatMap((name) => {
  const path = join(dir, name)
  if (statSync(path).isDirectory()) return name === 'tests' ? [] : sources(path)
  return /\.tsx?$/.test(name) ? [path] : []
})

describe('the one ChatGPT sign-in window', () => {
  it('is the only file that starts a sign-in, by its hook or by its route', () => {
    const starters = sources(SRC)
      .filter((f) => /useStartOpenAIOAuth|\/v1\/oauth\/openai\/start/.test(readFileSync(f, 'utf8')))
      .map((f) => relative(SRC, f).split('\\').join('/'))
      .sort()
    expect(starters).toEqual(['api/executionLayers.ts', 'components/engines/DeviceCodeSignIn.tsx'])
  })
})

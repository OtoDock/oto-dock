/**
 * A person's own value for a tool's setting, inside the account's own form.
 * On Add and on Edit, "Additional settings" folds the settings the tool lets
 * each person set, closed at first. A field shows the value in effect as its
 * placeholder and its longer text behind the info button. The form's one
 * Save sends the account's fields and its settings together, an emptied
 * setting as "" so it leaves the account. An Add whose label one of the
 * person's accounts already has sends nothing, typed or picked by the form:
 * the route saves by label, so it would change that account. In Admin, MCP
 * Servers, a setting each person can set says so under its field, and no
 * other field does.
 */
import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import type { AccountSummary, Integration, OverridableConfigField } from '@/api/credentials'
import type { AccountsOps } from '@/components/accounts/types'
import { renderWithDialogs } from '../dialogsHarness'

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ authConfig: { cloud: false }, user: { sub: 'u1', role: 'admin', agent_roles: {} } }),
}))
vi.mock('@/components/CommunityMcpsBrowser', () => ({ default: () => null }))
vi.mock('@/components/admin/McpInstanceManager', () => ({ default: () => null }))
vi.mock('@/components/McpIcon', () => ({ default: () => null }))

import * as authApi from '@/api/auth'
import { AccountForm } from '@/components/accounts/AccountForm'
import McpServersPage from '@/pages/admin/McpServersPage'

const fetchSpy = vi.spyOn(authApi, 'apiFetch')
afterEach(() => { fetchSpy.mockReset() })

const SERVER: OverridableConfigField = {
  key: 'SMTP_HOST', label: 'SMTP host', input_type: 'text', description: 'Where your mail goes out.',
  default_value: 'smtp.admin.example',
}
const PORT: OverridableConfigField = {
  key: 'SMTP_PORT', label: 'SMTP port', input_type: 'text', default_value: '465',
}

function integration(over: Partial<Integration> = {}): Integration {
  return {
    mcp_name: 'email', display_name: 'Email', description: '', configured: true, required_keys: [],
    fields: [{ key: 'EMAIL_PASSWORD', label: 'Password', input_type: 'password' }],
    supports_multi_account: true, candidate_agents: [], overridable_config: [SERVER, PORT], accounts: [],
    ...over,
  } as Integration
}

function account(own: Record<string, string> = {}, label = 'default'): AccountSummary {
  return {
    account_label: label, display_email: 'me@example.com', is_default: true, created_at: '2026-01-01',
    configured_keys: ['EMAIL_PASSWORD'], own_values: own, connected_services: [], agent_overrides: [],
    missing_scopes: [],
  }
}

function form(integ: Integration, acc: AccountSummary | null) {
  const mutateAsync = vi.fn(async () => ({}))
  const ops = {
    setIntegration: { mutateAsync, isPending: false },
    deleteIntegration: { mutateAsync: vi.fn(), isPending: false },
    setDefault: { mutateAsync: vi.fn(), isPending: false },
  } as unknown as AccountsOps
  const done = vi.fn()
  renderWithDialogs(<AccountForm integration={integ} account={acc} ops={ops} onDone={done} onCancel={() => {}} />)
  return { save: mutateAsync, done }
}

/** The account's password field (its label is not tied to it). */
function password(): HTMLInputElement {
  return document.querySelector('input[type="password"]') as HTMLInputElement
}

async function openMore() {
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Additional settings' })) })
}

describe("an account's additional settings", () => {
  it('fold inside the account form, closed at first, with the value in effect as each placeholder', async () => {
    form(integration(), account())
    const fold = screen.getByRole('button', { name: 'Additional settings' })
    expect(fold).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByLabelText('SMTP host')).toBeNull()
    await openMore()
    expect(fold).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('Leave a field empty to use the default.')).toBeInTheDocument()
    expect(screen.getByLabelText('SMTP host')).toHaveAttribute('placeholder', 'smtp.admin.example')
    expect(screen.getByLabelText('SMTP port')).toHaveAttribute('placeholder', '465')
    expect(screen.getByRole('button', { name: 'About SMTP host' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'About SMTP port' })).toBeNull()
    expect(screen.queryByText(/value is used/)).toBeNull()
  })

  it('save with the account in one step', async () => {
    const { save, done } = form(integration(), account())
    fireEvent.change(password(), { target: { value: 'new-pw' } })
    await openMore()
    fireEvent.change(screen.getByLabelText('SMTP host'), { target: { value: ' smtp.mine.example ' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })) })
    expect(save).toHaveBeenCalledTimes(1)
    expect(save).toHaveBeenCalledWith({
      mcpName: 'email', accountLabel: 'default',
      credentials: { EMAIL_PASSWORD: 'new-pw', SMTP_HOST: 'smtp.mine.example', SMTP_PORT: '' },
    })
    expect(done).toHaveBeenCalled()
  })

  it('show a saved value and send an emptied one empty', async () => {
    const { save } = form(integration(), account({ SMTP_HOST: 'smtp.mine.example' }))
    await openMore()
    expect(screen.getByLabelText('SMTP host')).toHaveValue('smtp.mine.example')
    fireEvent.change(screen.getByLabelText('SMTP host'), { target: { value: '' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })) })
    expect(save).toHaveBeenCalledWith({
      mcpName: 'email', accountLabel: 'default', credentials: { SMTP_HOST: '', SMTP_PORT: '' },
    })
  })

  it('come with a new account when it is added', async () => {
    const { save } = form(integration(), null)
    fireEvent.change(password(), { target: { value: 'pw' } })
    await openMore()
    fireEvent.change(screen.getByLabelText('SMTP port'), { target: { value: '587' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Add account' })) })
    expect(save).toHaveBeenCalledWith({
      mcpName: 'email', accountLabel: 'default',
      credentials: { EMAIL_PASSWORD: 'pw', SMTP_HOST: '', SMTP_PORT: '587' },
    })
  })

  it('never come with an Add whose typed label an account has', async () => {
    const { save, done } = form(integration({ accounts: [account({ SMTP_HOST: 'smtp.mine.example' }, 'Work')] }), null)
    expect(screen.getByText('Choose a friendly name to tell accounts apart.')).toBeInTheDocument()
    fireEvent.change(screen.getByPlaceholderText('e.g. Work, Personal'), { target: { value: ' Work ' } })
    fireEvent.change(password(), { target: { value: 'pw' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Add account' })) })
    expect(save).not.toHaveBeenCalled()
    expect(done).not.toHaveBeenCalled()
    expect(screen.getByText('You already have an account with this label. Choose another label.')).toBeInTheDocument()
    fireEvent.change(screen.getByPlaceholderText('e.g. Work, Personal'), { target: { value: 'Home' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Add account' })) })
    expect(save).toHaveBeenCalledWith({
      mcpName: 'email', accountLabel: 'Home',
      credentials: { EMAIL_PASSWORD: 'pw', SMTP_HOST: '', SMTP_PORT: '' },
    })
  })

  it('never come with an Add whose label the form picks and an account has', async () => {
    const { save } = form(integration({ accounts: [account({}, 'account')] }), null)
    fireEvent.change(password(), { target: { value: 'pw' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Add account' })) })
    expect(save).not.toHaveBeenCalled()
    expect(screen.getByText('You already have an account with this label. Choose another label.')).toBeInTheDocument()
  })

  it('are not offered on a tool with no such setting', () => {
    form(integration({ overridable_config: [] }), account())
    expect(screen.queryByRole('button', { name: 'Additional settings' })).toBeNull()
  })
})

const ROW = {
  description: '', version: '1.0.0', category: 'community', author: 'OtoDock', author_url: '',
  icon: false, runtime: 'python', transport: 'stdio', source: '', enabled: true, can_disable: true,
  patched: false, patch_note: '', credential_type: 'per_user', credential_label: '', skills: [],
  config_values: {}, assignment_mode: 'auto', agents: [],
  tool_filter_supported: false, tool_filter_arg_name: '', tool_filter_regex: '',
}

describe("the admin's form", () => {
  it('says under a setting each person can set that it is a default, and under no other', async () => {
    fetchSpy.mockImplementation(async (url: string) => {
      const ok = (body: unknown) => ({ ok: true, json: async () => body }) as Response
      if (url.endsWith('/v1/admin/mcps')) {
        return ok({ mcps: [{
          ...ROW, name: 'email', label: 'Email',
          config_fields: [
            { key: 'SMTP_HOST', label: 'Mail server', input_type: 'text', default: '', user_overridable: true,
              description: 'Where your mail goes out.' },
            { key: 'SEND_LIMIT', label: 'Send limit', input_type: 'text', default: '5', user_overridable: false },
          ],
        }] })
      }
      if (url.endsWith('/update-state')) return ok({ updates: {}, checked: 0, checked_at: '' })
      return ok({})
    })
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderWithDialogs(<MemoryRouter><QueryClientProvider client={qc}><McpServersPage /></QueryClientProvider></MemoryRouter>)
    fireEvent.click(await screen.findByText('Email'))
    await waitFor(() => expect(screen.getByText('Mail server')).toBeInTheDocument())
    const lines = screen.getAllByText('Each person can set their own value for this.')
    expect(lines).toHaveLength(1)
    expect(lines[0].parentElement).toHaveTextContent('Mail server')
    expect(screen.getByText('Send limit').parentElement?.parentElement).not.toHaveTextContent('Each person can set')
    expect(screen.getByRole('button', { name: 'About Mail server' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'About Send limit' })).toBeNull()
  })
})

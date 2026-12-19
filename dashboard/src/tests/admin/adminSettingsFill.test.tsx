// Admin → Setup: a tab opened when the settings are already loaded (through
// the tab bar after another tab, or a quick direct load) shows the saved
// values, never the form's own defaults, and leaving a field untouched saves
// nothing. A form that showed its defaults saved them over the admin's values
// when a field was left (a session timeout of 3600 over 7200, a password rule
// of 8 characters over 12, an empty company name or Turnstile key).
// The settings below differ from every default and are there from the first
// render, the same object on every render, as the query's cached data is.

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderWithDialogs } from '../dialogsHarness'

const h = vi.hoisted(() => ({
  unread: false,
  loading: false,
  failures: 0,
  save: vi.fn(async (_data: unknown): Promise<unknown> => ({})),
  log: { runs: [], last_run_at: '' } as {
    runs: Array<Record<string, string>>; last_run_at: string; history?: Array<Record<string, string>>
  },
  settings: {
    cloud: false, forced_keys: [] as string[],
    company_name: 'Acme', platform_instructions: 'Answer in Greek.',
    platform_timezone: 'Europe/Athens', session_timeout: '7200', session_idle_timeout: '1800',
    jwt_expiry_hours: '24', allow_user_paired_machines: true, remote_fallback_user_override: true,
    remote_fallback_agent_default: false, interactive_cli_enabled: true,
    session_retention_enabled: false, session_retention_days: '30',
    working_files_retention_enabled: true, working_files_retention_days: '90',
    offboarded_retention_enabled: true, offboarded_retention_days: '60',
    mcp_auto_update_enabled: true, community_apps_auto_update_enabled: false as boolean | undefined,
    subscription_windows_enabled: true,
    quota_shared_folder_mb: '15360', quota_user_folder_mb: '2048',
    quota_shared_folder_inodes: '0', quota_user_folder_inodes: '0',
    smtp_host: 'mail.example.com', smtp_port: '2525', smtp_user: 'robot', smtp_from: 'robot@example.com',
    smtp_tls: 'true', smtp_password_set: true,
    turnstile_site_key: '0x4AAA-acme', turnstile_secret_key_set: true, turnstile_managed: false,
    password_min_score: '4', password_min_length: '12',
    require_2fa: false, passkey_login_mode: 'passwordless',
    sharing_external_enabled: true, sharing_public_links_enabled: true, sharing_max_expiry_days: '',
    user_directory_visible_to_members: true, sharing_to_agents_enabled: true,
    sharing_to_departments_enabled: true, forwarding_warnings: [],
  },
}))

vi.mock('@/api/auth', () => ({ apiFetch: vi.fn(async () => new Response('{}')) }))
vi.mock('@/pages/admin/ApiKeysCard', () => ({ default: () => null }))
vi.mock('@/api/oauth', () => ({
  useBearerAllowlist: () => ({ data: [], isLoading: false }),
  useBearerPending: () => ({ data: [] }),
  useAllowMcpHosts: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useAddBearerAllowlist: () => ({ mutateAsync: vi.fn() }),
  useRemoveBearerAllowlist: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve()) }),
  useRemoveAdminBearerRows: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve()), isPending: false }),
}))
vi.mock('@/pages/admin/PlatformPage.hooks', () => ({
  usePlatformSettings: () => ({ data: h.unread ? undefined : h.settings, isLoading: h.loading, failureCount: h.failures }),
  useSavePlatformSettings: () => ({ mutate: vi.fn(), mutateAsync: h.save, isPending: false }),
  useConcurrencyStats: () => ({ data: undefined }),
  useStorageUsage: () => ({ data: undefined }),
}))
vi.mock('@/api/memory', () => ({
  useMemorySettings: () => ({ data: undefined }),
  useUpdateMemorySettings: () => ({ mutateAsync: vi.fn() }),
}))
vi.mock('@/api/titleGeneration', () => ({
  useTitleGeneration: () => ({ data: undefined, isLoading: true }),
  useSaveTitleGeneration: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useCheckTitleGeneration: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
}))
vi.mock('@/api/mcps', () => ({ useMcpAutoUpdateLog: () => ({ data: h.log }) }))
vi.mock('@/lib/appToasts', () => ({ emitAppToast: vi.fn(), onAppToast: () => () => {} }))

import GeneralTab from '@/pages/admin/GeneralTab'
import SecurityTab from '@/pages/admin/SecurityTab'
import SystemSettingsTab from '@/pages/admin/SystemSettingsTab'

function mountSystem() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return renderWithDialogs(<QueryClientProvider client={qc}><SystemSettingsTab /></QueryClientProvider>)
}

/** Each field shows its saved value, and leaving it untouched saves nothing. */
function expectSavedAndQuiet(values: string[]) {
  for (const value of values) {
    const field = screen.getByDisplayValue(value)
    fireEvent.focus(field)
    fireEvent.blur(field)
  }
  expect(h.save).not.toHaveBeenCalled()
}

beforeEach(() => {
  h.save.mockClear()
  h.settings.forced_keys = []
  h.settings.community_apps_auto_update_enabled = false
  h.log = { runs: [], last_run_at: '' }
})

describe('an admin tab opened with the settings already loaded', () => {
  it('General shows the saved company name and instructions', () => {
    render(<GeneralTab />)
    expectSavedAndQuiet(['Acme', 'Answer in Greek.'])
  })

  it('Security shows the saved email server, Turnstile key and password rule', () => {
    render(<SecurityTab />)
    expect((screen.getByRole('option', { name: /Very strong \(4\)/ }) as HTMLOptionElement).selected).toBe(true)
    expectSavedAndQuiet(['mail.example.com', '2525', 'robot', 'robot@example.com', '0x4AAA-acme', '12'])
    const score = screen.getByRole('option', { name: /Very strong \(4\)/ }).closest('select')!
    fireEvent.blur(score)
    expect(h.save).not.toHaveBeenCalled()
  })

  it('Security has the company default for an app\'s approval, off until an admin turns it on', () => {
    render(<SecurityTab />)
    const box = screen.getByRole('switch', { name: 'Approval at every release' })
    expect(box.getAttribute('aria-checked')).toBe('false')
    expect(screen.getByText('Every new app needs a person’s approval at every release.')).toBeTruthy()
    // A card of its own: the Sharing card's lead says nothing of approvals.
    expect(box.closest('div.p-4')?.textContent).toContain('Whether the releases of a new app wait for a person.')
  })

  it('System shows the saved timeouts and retention', () => {
    mountSystem()
    expectSavedAndQuiet(['7200', '24', '1800', '90', '60'])
    expect((screen.getByLabelText('Days to keep session files') as HTMLInputElement).value).toBe('30')
    expect(screen.getByRole('checkbox', { name: 'Clean up old chat session files' })).not.toBeChecked()
  })

  it('says where old uploads go, first the Recover bin and then for good', () => {
    mountSystem()
    expect(screen.getByText('Old uploads go to the Recover bin first. Then they are deleted for good.')).toBeInTheDocument()
  })

  it('saves the days the field shows when it is left, also unchanged', () => {
    mountSystem()
    fireEvent.blur(screen.getByLabelText('Days to keep session files'))
    expect(h.save).toHaveBeenCalledWith({ session_retention_days: '30' })
  })

  it('shows the days the server answers on a platform with no value yet, and says the default', () => {
    const saved = h.settings.session_retention_days
    h.settings.session_retention_days = '60'
    try {
      mountSystem()
      expect((screen.getByLabelText('Days to keep session files') as HTMLInputElement).value).toBe('60')
      expect(screen.getByText('Minimum 7, 60 by default.')).toBeTruthy()
    } finally {
      h.settings.session_retention_days = saved
    }
  })

  it('shows no number of its own while the settings are not read', () => {
    h.unread = true
    try {
      mountSystem()
      expect((screen.getByLabelText('Days to keep session files') as HTMLInputElement).value).toBe('')
      for (const value of ['60', '180', '15360', '2048', '10240', '51200']) {
        expect(screen.queryByDisplayValue(value)).toBeNull()
      }
    } finally {
      h.unread = false
    }
  })

  it('saves nothing from the storage cards and shows no limit while the settings are not read', () => {
    h.unread = true
    try {
      mountSystem()
      expect(screen.getAllByText('The settings could not be read. Reload the page.')).toHaveLength(3)
      const quotaCard = screen.getByRole('heading', { name: 'Storage Quotas' }).closest('div.p-5') as HTMLElement
      expect(quotaCard.textContent).not.toContain('Unlimited')
      const fields = [
        screen.getByLabelText('Days to keep session files'),
        screen.getByLabelText('Days to keep uploads'),
        screen.getByLabelText('Days to keep archives'),
        ...within(quotaCard).getAllByRole('spinbutton').slice(0, 2),
      ]
      expect(fields).toHaveLength(5)
      for (const field of fields) {
        fireEvent.change(field, { target: { value: '5' } })
        fireEvent.focus(field)
        fireEvent.blur(field)
      }
      fireEvent.click(screen.getByRole('checkbox', { name: 'Clean up old chat session files' }))
      expect(h.save).not.toHaveBeenCalled()
    } finally {
      h.unread = false
    }
  })

  it('saves no setting of the tab while the settings are not read, and every card is live once they are', () => {
    h.unread = true
    try {
      const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      const tab = () => <QueryClientProvider client={qc}><SystemSettingsTab /></QueryClientProvider>
      const view = render(tab())
      const archive = screen.getByRole('heading', { name: 'Archive of removed people' }).closest('div.p-5') as HTMLElement
      expect(within(archive).getByText('The settings could not be read. Reload the page.')).toBeInTheDocument()
      expect((within(archive).getByLabelText('Days to keep archives') as HTMLInputElement).disabled).toBe(true)
      expect((within(archive).getByRole('checkbox', { name: 'Delete old archives' }) as HTMLInputElement).disabled).toBe(true)
      const lifetime = screen.getByLabelText('Login Session Duration')
      fireEvent.focus(lifetime)
      fireEvent.blur(lifetime)
      fireEvent.change(lifetime, { target: { value: '48' } })
      fireEvent.blur(lifetime)
      expect(h.save).not.toHaveBeenCalled()
      h.unread = false
      view.rerender(tab())
      expect(screen.queryByText('The settings could not be read. Reload the page.')).toBeNull()
      expect((screen.getByLabelText('Login Session Duration') as HTMLInputElement).value).toBe('24')
      const quotaCard = screen.getByRole('heading', { name: 'Storage Quotas' }).closest('div.p-5') as HTMLElement
      for (const field of [
        screen.getByLabelText('Days to keep archives'),
        screen.getByLabelText('Days to keep uploads'),
        screen.getByLabelText('Login Session Duration'),
        ...within(quotaCard).getAllByRole('spinbutton').slice(0, 2),
      ]) expect((field as HTMLInputElement).disabled).toBe(false)
      expect(h.save).not.toHaveBeenCalled()
    } finally {
      h.unread = false
    }
  })
})

describe('a read of the settings that failed', () => {
  it('shows the unread cards while the next try runs, and loading before any try failed', () => {
    h.unread = true
    h.loading = true
    try {
      const first = mountSystem()
      expect(screen.getByText('Loading...')).toBeInTheDocument()
      expect(screen.queryByRole('heading', { name: 'Storage Quotas' })).toBeNull()
      first.unmount()
      h.failures = 1
      mountSystem()
      expect(screen.getByRole('heading', { name: 'Storage Quotas' })).toBeInTheDocument()
      expect(screen.getAllByText('The settings could not be read. Reload the page.')).toHaveLength(3)
    } finally {
      h.unread = false
      h.loading = false
      h.failures = 0
    }
  })
})

describe('a forced session-files cleanup', () => {
  it('locks the switch and its days', () => {
    h.settings.forced_keys = ['session_retention_enabled', 'session_retention_days']
    mountSystem()
    expect(screen.getByRole('checkbox', { name: 'Clean up old chat session files' })).toBeDisabled()
    expect(screen.getByLabelText('Days to keep session files')).toBeDisabled()
  })

  it('locks the days alone when only they are forced', () => {
    h.settings.forced_keys = ['session_retention_days']
    h.settings.session_retention_enabled = true
    try {
      mountSystem()
      expect(screen.getByRole('checkbox', { name: 'Clean up old chat session files' })).toBeEnabled()
      expect(screen.getByLabelText('Days to keep session files')).toBeDisabled()
    } finally {
      h.settings.session_retention_enabled = false
    }
  })
})

// The automatic updates: one card, a row for each kind with its own switch
// and line, each on unless an admin switched it off.
describe('the automatic updates', () => {
  const name = 'Apps'

  it('is one card with a row for the MCPs and one for the apps, and saves each to its own setting', () => {
    mountSystem()
    const card = within(screen.getByTestId('auto-updates-card'))
    expect(card.getByRole('heading', { name: 'Automatic updates' })).toBeTruthy()
    expect(card.getByText('Community MCPs update by themselves once a week.')).toBeTruthy()
    expect(card.getByText('Community apps update by themselves once a week. A version that changes what an app can do waits for a manager.')).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Automatic MCP Updates' })).toBeNull()
    const box = card.getByRole('checkbox', { name })
    expect(box).not.toBeChecked()
    fireEvent.click(box)
    expect(h.save).toHaveBeenCalledWith({ community_apps_auto_update_enabled: true })
    expect(box).toBeChecked()
    fireEvent.click(card.getByRole('checkbox', { name: 'MCPs' }))
    expect(h.save).toHaveBeenCalledWith({ mcp_auto_update_enabled: false })
  })

  it('has a row for the skills and one for the agents, each on and saved alone', () => {
    mountSystem()
    const card = within(screen.getByTestId('auto-updates-card'))
    expect(card.getByText('Community skills update by themselves once a week. A version that changes more than their text waits for an admin.')).toBeTruthy()
    expect(card.getByText('Community agents update by themselves once a week.')).toBeTruthy()
    const skills = card.getByRole('checkbox', { name: 'Skills' })
    const agents = card.getByRole('checkbox', { name: 'Agents' })
    expect(skills).toBeChecked()
    expect(agents).toBeChecked()
    fireEvent.click(skills)
    expect(h.save).toHaveBeenCalledWith({ community_skills_auto_update_enabled: false })
    expect(agents).toBeChecked()
    fireEvent.click(agents)
    expect(h.save).toHaveBeenCalledWith({ community_agents_auto_update_enabled: false })
  })

  it("counts the newest run's rows, and says a newer run found nothing", () => {
    const row = (status: string, ts: string) =>
      ({ run_id: 'r2', mcp_name: 'algorithmic-art', runtime: 'none', old_version: '1.0.1', new_version: '1.0.2',
         status, error: '', trigger: 'auto', ts })
    h.log = { runs: [row('waits_for_admin', '2031-03-02T13:28:01+00:00')], last_run_at: '2031-03-02T13:27:58+00:00' }
    const { unmount } = mountSystem()
    expect(screen.getByTestId('mcp-auto-update-status').textContent).toMatch(/: 0 updated, 1 waiting for an admin\.$/)
    unmount()
    h.log = { runs: [row('waits_for_admin', '2031-03-02T13:28:01+00:00')], last_run_at: '2031-03-09T03:10:00+00:00' }
    mountSystem()
    expect(screen.getByTestId('mcp-auto-update-status').textContent).toMatch(/: everything was up to date\.$/)
  })

  it('lists the update history of every kind under the card, a waiting version with its reason', () => {
    const line = (kind: string, name: string, status: string, from: string, to: string, why = '') =>
      ({ ts: '2031-03-02T13:28:01+00:00', kind, name, from_version: from, to_version: to, status, why })
    h.log = { runs: [], last_run_at: '', history: [
      line('agent', 'Sales Desk', 'updated', '1.2.0', '1.3.0'),
      line('agent', 'Front Desk', 'waits', '2.0.0', '2.1.0',
           'A manager turned off its automatic updates.'),
      line('app', 'Kanban of Sales Desk', 'updated', '1.0.0', '1.1.0'),
      line('skill', 'Hiring', 'waits_for_admin', '1.0.0', '1.1.0', "its new version changes more than its skills' text"),
      line('tool', 'Weather', 'updated', '3.1.0', '3.2.0'),
    ] }
    mountSystem()
    const history = screen.getByTestId('update-history')
    expect(within(history).getByText('Update history (5)')).toBeTruthy()
    const lines = within(history).getAllByTestId('update-history-line').map((l) =>
      [l.children[0]?.children[0]?.textContent, l.children[1]?.textContent, l.children[2]?.textContent])
    expect(lines).toEqual([
      ['Agent Sales Desk', '1.2.0 → 1.3.0, updated', undefined],
      ['Agent Front Desk', '2.0.0 → 2.1.0, waits for a manager',
       'A manager turned off its automatic updates.'],
      ['App Kanban of Sales Desk', '1.0.0 → 1.1.0, updated', undefined],
      ['Skill Hiring', '1.0.0 → 1.1.0, waits for an admin', "its new version changes more than its skills' text"],
      ['MCP Weather', '3.1.0 → 3.2.0, updated', undefined],
    ])
    expect(within(screen.getByTestId('auto-updates-card')).getByTestId('update-history')).toBe(history)
  })

  it('shows no history before any automatic update looked at a version', () => {
    h.log = { runs: [], last_run_at: '' }
    mountSystem()
    expect(screen.queryByTestId('update-history')).toBeNull()
  })

  it('is on when the platform has no value yet', () => {
    h.settings.community_apps_auto_update_enabled = undefined
    mountSystem()
    expect(screen.getByRole('checkbox', { name })).toBeChecked()
  })

  it('locks when an operator forced it', () => {
    h.settings.forced_keys = ['community_apps_auto_update_enabled']
    mountSystem()
    expect(screen.getByRole('checkbox', { name })).toBeDisabled()
  })
})

/**
 * A badge's explanation is behind an info button a tap opens on a phone:
 * a member with no chat access on a Shared-only agent (Agent, Overview), a
 * delegation target a department wired (Agent Settings) and an MCP
 * instance's two chips (Admin, MCP Servers). A badge in a header that is
 * the card's toggle holds no button: a phone server's health is the open
 * card's first line.
 */
import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { sub: 'u1', role: 'admin', agent_roles: {} } }),
}))
vi.mock('@/api/agents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/agents')>()),
  useAgentInfo: () => ({ data: { name: 'office', display_name: 'Office', mcps: [], collaborative: false, default_scope: 'agent' }, isLoading: false }),
  useAgentUsers: () => ({
    data: [{ sub: 'u2', name: 'Maria', email: 'maria@example.com', role: 'contributor', platform_role: 'member' }],
    isLoading: false,
  }),
}))
vi.mock('@/api/runs', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/runs')>()),
  useRuns: () => ({ data: { runs: [] } }),
}))
vi.mock('@/components/notebook/AgentNotebookCard', () => ({ default: () => null }))
vi.mock('@/api/mcps', async (importOriginal) => {
  const idle = () => ({ mutate: () => {}, mutateAsync: async () => ({}), isPending: false })
  return {
    ...(await importOriginal<typeof import('@/api/mcps')>()),
    useMcpInstances: () => ({
      data: {
        instances: [
          { id: 1, mcp_name: 'web-search', instance_name: 'hosted', field_values: {}, agents: [], assigned_to_all: true, managed_by: 'system' },
          { id: 2, mcp_name: 'web-search', instance_name: 'own key', field_values: {}, agents: ['office'], assigned_to_all: false },
        ],
        fields: [], delivery: 'env', max_instances: 0,
      },
    }),
    useCreateMcpInstance: idle,
    useUpdateMcpInstance: idle,
    useDeleteMcpInstance: idle,
  }
})
vi.mock('@/api/phone', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/phone')>()),
  usePhoneRoutes: () => ({ data: [] }),
}))
vi.mock('@/api/audio', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/audio')>()),
  useAudioProviders: () => ({ data: [] }),
}))

import AgentOverview from '@/pages/agent/AgentOverview'
import { DelegationTargetsCard } from '@/pages/agent/AgentConfig.delegation'
import McpInstanceManager from '@/components/admin/McpInstanceManager'
import { PhoneServerPill } from '@/components/phone/PhoneServerPill'
import type { PhoneServer } from '@/api/phone'
import * as authApi from '@/api/auth'
import { renderWithDialogs } from '../dialogsHarness'

describe('badges explained by a tap', () => {
  it('a member with no chat access', () => {
    render(
      <MemoryRouter initialEntries={['/agents/office']}>
        <Routes><Route path="/agents/:name" element={<AgentOverview />} /></Routes>
      </MemoryRouter>,
    )
    const badge = screen.getByText('No chat access')
    expect(badge).not.toHaveAttribute('title')
    const row = badge.closest('li')!
    fireEvent.click(within(row).getByRole('button', { name: 'About No chat access' }), { detail: 0 })
    expect(screen.getByRole('tooltip').textContent).toContain('this assignment opens no chat')
  })

  it('a delegation target a department wired', () => {
    render(
      <DelegationTargetsCard
        compiledByTarget={new Map([['ops', { target: 'ops', department_id: 'd1', department_name: 'Operations' }]])}
        delegationData={{ targets: [], available: [{ name: 'ops', display_name: 'Ops', color: '' }] }}
        isReadOnly={false}
        name="office"
        run={vi.fn()}
        selectedTargets={new Set()}
        setDelegationTargets={{} as never}
        setSelectedTargets={vi.fn()}
        stateOf={() => null}
      />,
    )
    const target = screen.getByText('via Operations').closest('button')!
    expect(target).toBeDisabled()
    expect(target).not.toHaveAttribute('title')
    const tip = screen.getByRole('button', { name: 'About Ops via Operations' })
    expect(target.contains(tip)).toBe(false)
    fireEvent.click(tip, { detail: 0 })
    expect(screen.getByRole('tooltip').textContent).toBe('The department puts this agent here. Change the department to change it.')
  })

  it('an MCP instance that the platform manages and one open to every agent', () => {
    render(<McpInstanceManager mcpName="web-search" agents={['office']} />)
    const managed = screen.getByText('Platform-managed')
    expect(managed).not.toHaveAttribute('title')
    expect(screen.getByText('Available to all')).not.toHaveAttribute('title')
    fireEvent.click(screen.getByRole('button', { name: 'About Platform-managed: hosted' }), { detail: 0 })
    expect(screen.getByRole('tooltip').textContent).toContain("You can't delete it or switch it to self-managed")
    fireEvent.click(screen.getByRole('button', { name: 'About Available to all: hosted' }), { detail: 0 })
    expect(screen.getByRole('tooltip').textContent).toBe('Available to every current and future agent')
  })

  it('a phone server\'s health, the open card\'s first line', () => {
    const server: PhoneServer = {
      id: 7, name: 'Office PBX', adapter_type: 'asterisk_freepbx', host: 'pbx.example.com', credentials: {}, config: {},
      bootstrap_status: 'verified', bootstrap_log: '', last_health_check: null, last_health_status: 'unhealthy',
      last_health_detail: 'The manager interface refused the login.', is_default: false, ami_secret_configured: true,
      twilio_auth_token_configured: false, created_at: '', updated_at: '',
    }
    localStorage.removeItem('phone-server-7')
    const fetchSpy = vi.spyOn(authApi, 'apiFetch').mockResolvedValue({ ok: true, json: async () => ({}) } as Response)
    renderWithDialogs(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <PhoneServerPill server={server} />
      </QueryClientProvider>,
    )
    const badge = screen.getByText('unhealthy')
    expect(badge.closest('[title]')).toBeNull()
    expect(screen.queryByTestId('phone-server-health-line')).toBeNull()
    fireEvent.click(badge.closest('button')!)
    expect(screen.getByTestId('phone-server-health-line').textContent).toBe('The manager interface refused the login.')
    fetchSpy.mockRestore()
  })
})

// What a role is offered: the admin's Triggers page shows Test only where the
// server says it works, and the agent's Meetings tab tells a person below the
// editor role that the agent's own meetings are not listed.
import type { ReactElement } from 'react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const h = vi.hoisted(() => ({
  apiFetch: vi.fn(),
  user: { sub: 'u1', role: 'member', agents: ['ag'], agent_roles: { ag: 'contributor' }, feature_flags: {} } as {
    sub: string; role: string; agents: string[]; agent_roles: Record<string, string>; feature_flags: object
  },
}))
vi.mock('@/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  apiFetch: (...args: unknown[]) => h.apiFetch(...args),
}))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: h.user, refreshUser: vi.fn(async () => {}) }),
}))

import AgentMeetings from '@/pages/agent/AgentMeetings'
import Schedules from '@/pages/Schedules'
import Triggers from '@/pages/Triggers'

const json = (body: unknown) => Promise.resolve(new Response(JSON.stringify(body), { status: 200 }))

function server(reads: Record<string, unknown>) {
  h.apiFetch.mockImplementation((url?: string) => {
    const key = Object.keys(reads).find((k) => String(url ?? '').startsWith(k))
    return json(key ? reads[key] : {})
  })
}

function renderIn(ui: ReactElement, path: string, at: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[at]}><Routes><Route path={path} element={ui} /></Routes></MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => h.apiFetch.mockReset())

describe('the admin Triggers page', () => {
  const trigger = (id: string, flags: Record<string, boolean>) => ({
    id, slug: id, name: `Trigger ${id}`, scope: 'user', agent: 'ag', created_by: 'u2', task_id: null,
    notify_enabled: true, notify_severity: 'info', notify_title: 't', notify_body: null,
    notify_target_scope: 'user', notify_target: null, debounce_seconds: 0, enabled: true, fired_count: 0,
    last_fired_at: null, last_error: null, subscription_id: null, event_filter: null,
    created_at: '2026-10-18T00:00:00Z', updated_at: '2026-10-18T00:00:00Z',
    can_edit: false, can_delete: true, can_pause: true, can_resume: false, can_fire: false, ...flags,
  })

  it('offers Test only on a trigger the admin may fire', async () => {
    h.user = { ...h.user, role: 'admin' }
    server({ '/v1/triggers': { triggers: [trigger('theirs', {}), trigger('team', { can_fire: true, can_edit: true })] } })
    renderIn(<Triggers />, '/admin/triggers', '/admin/triggers')
    expect(await screen.findByText('Trigger theirs')).toBeInTheDocument()
    expect(screen.getAllByRole('button', { name: 'Test' })).toHaveLength(1)
    // What an admin may do to a person's own trigger stays offered.
    expect(screen.getAllByRole('button', { name: 'Pause' })).toHaveLength(2)
    expect(screen.getAllByRole('button', { name: 'Delete' })).toHaveLength(2)
  })
})

describe('the admin Scheduled Tasks page', () => {
  const task = (id: string, flags: Record<string, boolean>) => ({
    id, name: `Task ${id}`, agent: 'ag', schedule: '0 8 * * *', run_at: null, delay_seconds: null,
    interval_seconds: null, llm_mode: 'cli', prompt: 'p', enabled: true, timeout_seconds: 600, next_run_time: null,
    scope: 'user', created_by: 'u2', task_type: 'scheduled', notification_mode: 'none', notify_severity: 'info',
    override_model: null, override_execution_path: null, effective_model: '', effective_execution_path: '',
    user_tz: null, effective_tz: 'UTC', schedule_text: 'Daily at 08:00',
    can_run: false, can_delete: false, can_pause: false, can_resume: false, ...flags,
  })

  it("offers Pause or Resume and Delete on a person's task, and no Run", async () => {
    h.user = { ...h.user, role: 'admin' }
    server({ '/v1/tasks': { tasks: [
      task('theirs', { can_delete: true, can_pause: true }),
      task('paused', { can_delete: true, can_resume: true, enabled: false }),
      task('kept', {}),
    ] } })
    renderIn(<Schedules />, '/admin/scheduled-tasks', '/admin/scheduled-tasks')
    expect((await screen.findAllByText('Task theirs')).length).toBeGreaterThan(0)
    // The table and the phone's cards both render: each button twice.
    expect(screen.getAllByRole('button', { name: 'Pause' })).toHaveLength(2)
    expect(screen.getAllByRole('button', { name: 'Resume' })).toHaveLength(2)
    expect(screen.getAllByRole('button', { name: 'Delete' })).toHaveLength(4)
    expect(screen.queryByRole('button', { name: /^Run/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /Settings|Edit/ })).toBeNull()
  })

  it('says whose each task is, on the table and on the phone', async () => {
    h.user = { ...h.user, role: 'admin' }
    server({
      '/v1/tasks': { tasks: [
        task('team', { scope: 'agent', created_by: 'ag' } as unknown as Record<string, boolean>),
        task('maria', { can_delete: true, can_pause: true }),
        task('gone', { created_by: 'u9' } as unknown as Record<string, boolean>),
      ] },
      '/v1/admin/users': { users: [{ sub: 'u2', name: 'Maria', email: 'maria@test.com', role: 'member' }] },
    })
    renderIn(<Schedules />, '/admin/scheduled-tasks', '/admin/scheduled-tasks')
    expect(await screen.findByRole('columnheader', { name: 'Scope' })).toBeInTheDocument()
    for (const [id, says] of [['team', 'Agent'], ['maria', 'Maria'], ['gone', 'Personal']]) {
      const [cell] = await screen.findAllByText(`Task ${id}`)
      await within(cell.closest('tr') as HTMLElement).findByRole('cell', { name: says })
      expect(screen.getAllByText((_, el) => el?.tagName === 'SPAN' && el.textContent === `Scope: ${says}`)).toHaveLength(1)
    }
  })
})

describe("the agent's Meetings tab", () => {
  const open = (role: string) => {
    h.user = { ...h.user, role: 'member', agent_roles: { ag: role } }
    server({ '/v1/meetings': { meetings: [], total: 0, limit: 50, offset: 0 }, '/v1/agents': { agents: [] } })
    renderIn(<AgentMeetings />, '/agents/:name/meetings', '/agents/ag/meetings')
  }

  it.each(['viewer', 'contributor'])('tells a %s that the agent\'s own are not listed', async (role) => {
    open(role)
    expect(await screen.findByTestId('own-meetings-only')).toHaveTextContent(
      'Meetings the agent holds on its own show for editors and managers.')
  })

  it.each(['editor', 'manager'])('tells an agent\'s %s when a meeting the agents hold is listed', async (role) => {
    open(role)
    expect(await screen.findByTestId('agents-own-meetings')).toHaveTextContent(
      'Meetings the agents hold on their own show with the editor role or above on each agent in them.')
    expect(screen.queryByTestId('own-meetings-only')).toBeNull()
  })

  it('says neither to an admin, who sees them all', async () => {
    open('viewer')
    expect(await screen.findByTestId('own-meetings-only')).toBeInTheDocument()
    expect(screen.queryByTestId('agents-own-meetings')).toBeNull()
    cleanup()
    h.user = { ...h.user, role: 'admin', agent_roles: {} }
    renderIn(<AgentMeetings />, '/agents/:name/meetings', '/agents/ag/meetings')
    expect(await screen.findByText('No meetings found.')).toBeInTheDocument()
    expect(screen.queryByTestId('own-meetings-only')).toBeNull()
    expect(screen.queryByTestId('agents-own-meetings')).toBeNull()
  })
})

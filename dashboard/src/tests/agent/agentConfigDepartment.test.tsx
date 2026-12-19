import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Routes, Route } from 'react-router-dom'

// ─── AgentConfig — department assignment row + compiled delegation rows ─────
// The Department row is a platform-org control: visible to admins + creators
// only (backend 403s everyone else) and its two ids ALWAYS ship together in
// ONE PATCH — a lone department_id would leave the agent half-assigned.
// Department-compiled delegation edges render as locked rows ("via <dept>")
// and must NEVER be included in the manual-targets PUT payload.

const h = vi.hoisted(() => ({
  updateMock: vi.fn(),
  setTargetsMock: vi.fn(),
  agentInfo: {
    name: 'demo',
    display_name: 'Demo',
    collaborative: true,
    default_scope: 'user' as 'user' | 'agent',
    default_model: '',
    execution_path: 'claude-code-cli',
    execution_paths: ['claude-code-cli'],
    department_id: '',
    department_level_id: '',
  },
  departments: [
    {
      id: 'd1',
      name: 'Engineering',
      created_by_sub: 'u1',
      mode: 'down' as const,
      reach: 'adjacent' as const,
      position_hint: '',
      // Deliberately OUT of rank order — selecting the department must pick
      // the rank-0 level, not the first array entry.
      levels: [
        { id: 'lvl-staff', rank: 1, name: 'Staff' },
        { id: 'lvl-lead', rank: 0, name: 'Lead' },
      ],
      members: [],
      can_edit: true,
      shared_apps: [] as { name: string; agent: string }[],
    },
  ],
  delegationData: undefined as undefined | {
    targets: string[]
    compiled?: { target: string; department_id: string; department_name: string }[]
    available: { name: string; display_name: string; color: string }[]
  },
  user: { role: 'admin', sub: 'u1', agent_roles: {} as Record<string, string> },
}))

const updateAgent = vi.hoisted(() => ({ mutate: (...a: unknown[]) => h.updateMock(...a), mutateAsync: (v: unknown) => { h.updateMock(v); return Promise.resolve({}) } }))
vi.mock('@/api/agents', () => ({
  useAgentInfo: () => ({ data: h.agentInfo, isLoading: false }),
  // One function for every render, as TanStack's own: the page's save
  // effects list it.
  useUpdateAgent: () => ({ mutate: updateAgent.mutate, mutateAsync: updateAgent.mutateAsync, isPending: false }),
  useDeleteAgent: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve()), isPending: false }),
  useDelegationTargets: () => ({ data: h.delegationData }),
  useSetDelegationTargets: () => ({ mutate: h.setTargetsMock, mutateAsync: (v: unknown) => { h.setTargetsMock(v); return Promise.resolve({}) }, isPending: false }),
  useExecutionLayers: () => ({ data: undefined }),
  useSetDefaultForNewUsers: () => ({ mutate: vi.fn() }),
  useAgentUsers: () => ({ data: [] }),
  AgentUpdateError: class AgentUpdateError extends Error {},
  useKnowledgeAttachments: () => ({ data: undefined }),
  useKnowledgeLibraries: () => ({ data: undefined }),
  useSetKnowledgeLibrary: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve({})), isPending: false }),
  useAttachKnowledgeLibrary: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve({})), isPending: false }),
  useDetachKnowledgeLibrary: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve({})), isPending: false }),
  useAgentFiles: () => ({ data: undefined }),
}))
vi.mock('@/api/remoteMachines', async (orig) => ({
  ...(await orig<typeof import('@/api/remoteMachines')>()), useRemoteMachines: () => ({ data: [] }),
}))
vi.mock('@/api/departments', () => ({ useDepartments: () => ({ data: h.departments }) }))
vi.mock('@/api/memory', () => ({
  useAgentMemorySettings: () => ({
    data: {
      user_memory_enabled: true,
      agent_memory_enabled: true,
      master: { user_memory_enabled: true, agent_memory_enabled: true },
    },
  }),
  useSetAgentMemoryToggle: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve({})) }),
  useClearAgentMemory: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve({})), isPending: false }),
}))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: h.user }),
}))

import AgentConfig from '@/pages/agent/AgentConfig'
import DialogsHost from '@/components/ui/DialogsHost'
import { answerDialog, findAlertDialog } from '../dialogsHarness'

function renderConfig() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/agents/demo/config']}>
        <Routes>
          <Route path="/agents/:name/config" element={<AgentConfig />} />
        </Routes>
        <DialogsHost />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('AgentConfig — department row', () => {
  beforeEach(() => {
    h.updateMock.mockClear()
    h.setTargetsMock.mockClear()
    h.agentInfo.department_id = ''
    h.agentInfo.department_level_id = ''
    h.delegationData = undefined
    h.user = { role: 'admin', sub: 'u1', agent_roles: {} }
  })

  it('is hidden for a member-role manager', () => {
    // Per-agent manager but platform role member → canManage (page editable)
    // yet the department row must not render.
    h.user = { role: 'member', sub: 'u1', agent_roles: { demo: 'manager' } }
    renderConfig()
    expect(screen.queryByLabelText('Department')).toBeNull()
    expect(screen.queryByRole('button', { name: 'About Department' })).toBeNull()
  })

  it('is visible for an admin', () => {
    renderConfig()
    expect(screen.getByLabelText('Department')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'About Department' }), { detail: 0 })
    expect(screen.getByRole('tooltip').textContent).toMatch(/Auto-wires delegation within the department/)
  })

  const theirs = () => ({ ...h.departments[0], id: 'd2', name: 'Theirs', can_place: false,
    place_refusal: 'Only an admin, this department\u2019s creator, or someone who manages all its agents can add an agent to it.' })

  it('offers only the departments this person may place in', () => {
    const before = h.departments
    h.departments = [{ ...before[0], can_place: true }, theirs()] as typeof before
    try {
      renderConfig()
      const names = Array.from((screen.getByLabelText('Department') as HTMLSelectElement).options).map((o) => o.text)
      expect(names).toEqual(['None', 'Engineering'])
    } finally {
      h.departments = before
    }
  })

  it('keeps the department it is in offered, with its level picker off', () => {
    const before = h.departments
    h.agentInfo.department_id = 'd2'
    h.agentInfo.department_level_id = 'lvl-lead'
    h.departments = [{ ...before[0], can_place: true }, theirs()] as typeof before
    try {
      renderConfig()
      const names = Array.from((screen.getByLabelText('Department') as HTMLSelectElement).options).map((o) => o.text)
      expect(names).toEqual(['None', 'Engineering', 'Theirs'])
      expect((screen.getByLabelText('Level') as HTMLSelectElement).disabled).toBe(true)
    } finally {
      h.departments = before
    }
  })

  it('selecting a department sends BOTH ids in one PATCH (first level by rank)', () => {
    renderConfig()
    fireEvent.change(screen.getByLabelText('Department'), { target: { value: 'd1' } })
    expect(h.updateMock).toHaveBeenCalledTimes(1)
    expect(h.updateMock.mock.calls[0][0]).toEqual({
      name: 'demo',
      department_id: 'd1',
      department_level_id: 'lvl-lead', // rank 0, despite array order
    })
  })

  describe('a department that shares apps', () => {
    const before = h.departments
    beforeEach(() => {
      h.departments = [{ ...before[0], shared_apps: ['Budget', 'Leads', 'Rota', 'Stock', 'Own'].map((name) => (
        { name, agent: name === 'Own' ? 'demo' : 'crm' })) }]
      return () => { h.departments = before }
    })

    it('is asked about first, in one line, and saved at the answer', async () => {
      renderConfig()
      fireEvent.change(screen.getByLabelText('Department'), { target: { value: 'd1' } })
      const dialog = await findAlertDialog('Move Demo to Engineering?')
      expect(dialog.textContent).toContain("It gets the department's apps Budget, Leads, Rota and 1 more.")
      expect(h.updateMock).not.toHaveBeenCalled()
      await answerDialog('Move')
      await waitFor(() => expect(h.updateMock).toHaveBeenCalledTimes(1))
      expect(h.updateMock.mock.calls[0][0]).toEqual({ name: 'demo', department_id: 'd1', department_level_id: 'lvl-lead' })
    })

    it('stays as it was on Cancel', async () => {
      renderConfig()
      fireEvent.change(screen.getByLabelText('Department'), { target: { value: 'd1' } })
      await findAlertDialog('Move Demo to Engineering?')
      await answerDialog('Cancel')
      await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
      expect(h.updateMock).not.toHaveBeenCalled()
      expect((screen.getByLabelText('Department') as HTMLSelectElement).value).toBe('')
    })

    it('asks nothing for a level of the department it is in, or to leave it', () => {
      h.agentInfo.department_id = 'd1'
      h.agentInfo.department_level_id = 'lvl-lead'
      renderConfig()
      fireEvent.change(screen.getByLabelText('Level'), { target: { value: 'lvl-staff' } })
      expect(h.updateMock).toHaveBeenCalledTimes(1)
      fireEvent.change(screen.getByLabelText('Department'), { target: { value: '' } })
      expect(h.updateMock).toHaveBeenCalledTimes(2)
      expect(screen.queryByRole('alertdialog')).toBeNull()
    })
  })

  it('changing the level re-sends BOTH ids in one PATCH', () => {
    h.agentInfo.department_id = 'd1'
    h.agentInfo.department_level_id = 'lvl-lead'
    renderConfig()
    fireEvent.change(screen.getByLabelText('Level'), { target: { value: 'lvl-staff' } })
    expect(h.updateMock).toHaveBeenCalledTimes(1)
    expect(h.updateMock.mock.calls[0][0]).toEqual({
      name: 'demo',
      department_id: 'd1',
      department_level_id: 'lvl-staff',
    })
  })

  it('names the selected department\'s mode and reach', () => {
    h.agentInfo.department_id = 'd1'
    h.agentInfo.department_level_id = 'lvl-lead'
    renderConfig()
    expect(
      screen.getByText('Auto-wires delegation within the department: down only, one level up or down.'),
    ).toBeTruthy()
  })

  it('selecting "None" clears both ids together', () => {
    h.agentInfo.department_id = 'd1'
    h.agentInfo.department_level_id = 'lvl-lead'
    renderConfig()
    fireEvent.change(screen.getByLabelText('Department'), { target: { value: '' } })
    expect(h.updateMock).toHaveBeenCalledTimes(1)
    expect(h.updateMock.mock.calls[0][0]).toEqual({
      name: 'demo',
      department_id: '',
      department_level_id: '',
    })
    // Level select disappears once unassigned.
    expect(screen.queryByLabelText('Level')).toBeNull()
  })
})

describe('AgentConfig — compiled delegation targets', () => {
  beforeEach(() => {
    h.updateMock.mockClear()
    h.setTargetsMock.mockClear()
    h.user = { role: 'admin', sub: 'u1', agent_roles: {} }
    h.delegationData = {
      // 'ops' appears in BOTH manual targets and compiled (defensive case):
      // compiled must win — locked row, never re-submitted as manual.
      targets: ['helper', 'ops'],
      compiled: [{ target: 'ops', department_id: 'd1', department_name: 'Engineering' }],
      available: [
        { name: 'helper', display_name: 'Helper', color: '#111111' },
        { name: 'ops', display_name: 'Ops', color: '#222222' },
        { name: 'extra', display_name: 'Extra', color: '#333333' },
      ],
    }
  })

  it('renders a compiled target as disabled with its department note', () => {
    renderConfig()
    const opsRow = screen.getByText('via Engineering').closest('button') as HTMLButtonElement
    expect(opsRow.disabled).toBe(true)
    // Its explanation is an info button beside it, which a tap opens.
    fireEvent.click(screen.getByRole('button', { name: /^About .* via Engineering$/ }), { detail: 0 })
    expect(screen.getByRole('tooltip').textContent).toBe('The department puts this agent here. Change the department to change it.')
  })

  it('says which agents can be added', () => {
    renderConfig()
    fireEvent.click(screen.getByRole('button', { name: 'About Delegation Targets' }), { detail: 0 })
    expect(screen.getByRole('tooltip').textContent).toContain(
      'You can add an agent when you have the editor role or above on it.')
  })

  it('excludes compiled targets from the PUT payload when toggling another box', () => {
    renderConfig()
    fireEvent.click(screen.getByRole('button', { name: /Extra/ }))
    expect(h.setTargetsMock).toHaveBeenCalledTimes(1)
    const payload = h.setTargetsMock.mock.calls[0][0]
    expect(payload.agent).toBe('demo')
    expect([...payload.targets].sort()).toEqual(['extra', 'helper'])
    expect(payload.targets).not.toContain('ops')
  })
})

describe('AgentConfig — merged edge semantics (no separate observe toggle)', () => {
  beforeEach(() => {
    h.updateMock.mockClear()
    h.setTargetsMock.mockClear()
    h.user = { role: 'admin', sub: 'u1', agent_roles: {} }
    h.delegationData = {
      targets: ['helper'],
      compiled: [{ target: 'ops', department_id: 'd1', department_name: 'Engineering' }],
      available: [
        { name: 'helper', display_name: 'Helper', color: '#111111' },
        { name: 'ops', display_name: 'Ops', color: '#222222' },
        { name: 'extra', display_name: 'Extra', color: '#333333' },
      ],
    }
  })

  it('renders no eye toggle — the wired edge itself is the read grant', () => {
    renderConfig()
    expect(screen.queryByLabelText('Observe Helper')).toBeNull()
    expect(screen.queryByLabelText('Observe Ops')).toBeNull()
    // The card subtitle states the merged semantics.
    fireEvent.click(screen.getByRole('button', { name: 'About Delegation Targets' }), { detail: 0 })
    expect(screen.getByRole('tooltip').textContent).toMatch(/autonomous runs can also read a target's activity/i)
  })
})

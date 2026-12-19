import { describe, it, expect, beforeEach, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Routes, Route, useNavigate } from 'react-router-dom'

// ─── AgentConfig — the engine cards are an allowlist ─────────────────────────
// A person's own account may serve any engine the agent allows, so no card
// is locked; an engine the platform pool lacks keeps a hint (the agent's
// own tasks cannot use it; the server refuses a move of the DEFAULT engine
// there). An engine with a local provider gets the "Only allow local
// models" row below its checked card, Claude Code never.

const h = vi.hoisted(() => ({
  updateMock: vi.fn(),
  agentInfo: {
    name: 'demo',
    display_name: 'Demo',
    collaborative: true,
    default_scope: 'user' as 'user' | 'agent',
    default_model: '',
    execution_path: 'claude-code-cli',
    execution_paths: ['claude-code-cli'],
  },
  layers: undefined as Record<string, import('@/api/agents').LayerCapabilities> | undefined,
  user: { role: 'member', sub: 'u1', agent_roles: { demo: 'manager' } } as {
    role: string; sub: string; agent_roles: Record<string, string>
  },
}))

const updateAgent = vi.hoisted(() => ({ mutate: (...a: unknown[]) => h.updateMock(...a), mutateAsync: (v: unknown) => { h.updateMock(v); return Promise.resolve({}) } }))
vi.mock('@/api/agents', () => ({
  useAgentInfo: () => ({ data: h.agentInfo, isLoading: false }),
  // One function for every render, as TanStack's own: the page's save
  // effects list it.
  useUpdateAgent: () => ({ mutate: updateAgent.mutate, mutateAsync: updateAgent.mutateAsync, isPending: false }),
  useDeleteAgent: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve()), isPending: false }),
  useDelegationTargets: () => ({ data: undefined }),
  useSetDelegationTargets: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(() => Promise.resolve({})), isPending: false }),
  useExecutionLayers: () => ({ data: h.layers }),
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
vi.mock('@/api/departments', () => ({ useDepartments: () => ({ data: [] }) }))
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
import { claudeLike, codexLike } from '../fixtures/engines'

function renderConfig() {
  // AgentConfig calls useQueryClient (department-save invalidation), so the
  // harness needs a real provider around it.
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/agents/demo/config']}>
        <Routes>
          <Route path="/agents/:name/config" element={<AgentConfig />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const LAYERS = {
  'claude-code-cli': claudeLike({
    configured: true,
    models: [{ value: 'claude-sonnet-5', label: 'Sonnet 5' }],
  }),
  'codex-cli': codexLike({
    configured: false,
    models: [{ value: 'gpt-5', label: 'GPT-5' }],
  }),
}

// The engine cards are <button>s whose text includes the engine label.
const engineCards = () =>
  screen.queryAllByRole('button').filter(b => b.className.includes('items-start')) as HTMLButtonElement[]
const engineCard = (label: string) =>
  engineCards().find(b => b.textContent?.includes(label)) as HTMLButtonElement

describe('AgentConfig — the default-engine gate', () => {
  beforeEach(() => {
    h.updateMock.mockClear()
    h.user = { role: 'member', sub: 'u1', agent_roles: { demo: 'manager' } }
    h.layers = { ...LAYERS }
    h.agentInfo.execution_paths = ['claude-code-cli']
  })

  it('manager: an unpooled engine is never locked and keeps the hint', () => {
    renderConfig()
    const codex = engineCard('Codex')
    expect(codex.disabled).toBe(false)
    expect(codex.textContent).toContain('No platform subscription.')
    expect(codex.textContent).toContain('People with their own account can.')
    // No admin tail on the manager's hint.
    expect(codex.textContent).not.toContain('Setup, AI Engines')
    expect(engineCard('Claude Code').textContent).not.toContain('No platform subscription.')
  })

  it('manager: ticking an unpooled engine saves the allowlist', () => {
    renderConfig()
    fireEvent.click(engineCard('Codex'))
    expect(h.updateMock).toHaveBeenCalledWith({ name: 'demo', execution_paths: ['claude-code-cli', 'codex-cli'] })
  })

  it('admin: the hint points at Setup, AI Engines', () => {
    h.user = { role: 'admin', sub: 'u1', agent_roles: {} }
    renderConfig()
    const codex = engineCard('Codex')
    expect(codex.disabled).toBe(false)
    expect(codex.textContent).toContain('Setup, AI Engines')
  })

  it('the local-only row sits below a checked engine with a local provider and saves', () => {
    h.agentInfo.execution_paths = ['claude-code-cli', 'codex-cli']
    renderConfig()
    const rows = screen.getAllByRole('switch', { name: 'Only allow local models' })
    // Codex declares a local provider, Claude Code does not: one row.
    expect(rows).toHaveLength(1)
    expect(rows[0]).toHaveAttribute('aria-checked', 'false')
    fireEvent.click(rows[0])
    expect(h.updateMock).toHaveBeenCalledWith({ name: 'demo', local_only_engines: ['codex-cli'] })
  })

  it('an unchecked engine shows no local-only row', () => {
    renderConfig()
    expect(screen.queryAllByRole('switch', { name: 'Only allow local models' })).toHaveLength(0)
  })

  it('a loading catalog renders no engine card at all (nothing to flash locked)', () => {
    // The cards come from the descriptors; before the catalog loads there is
    // no engine to show, so no card can appear locked (or unlocked) by guess.
    h.layers = undefined
    renderConfig()
    expect(engineCards()).toHaveLength(0)
  })

  it('an older proxy without the configured field never shows a locked card', () => {
    h.layers = {
      'claude-code-cli': claudeLike({ configured: undefined, models: [{ value: 'claude-sonnet-5', label: 'Sonnet 5' }] }),
    }
    renderConfig()
    expect(engineCard('Claude Code').disabled).toBe(false)
  })

  it('cards carry the vendor chip and the engine order from the descriptors', () => {
    renderConfig()
    const cards = engineCards()
    expect(cards.map(c => c.textContent?.includes('Claude Code CLI'))).toEqual([true, false])
    expect(cards[0].textContent).toContain('Anthropic')
    expect(cards[1].textContent).toContain('OpenAI')
    expect(cards[1].textContent).toContain('Codex')
  })
})

// ─── The stored interactive default's correction names its agent ──────────
// The page stays mounted across a route from one agent's config to
// another's (the layout renders a bare Outlet), so a correction saved for
// the first agent must never be written again for the second.

const nav = { go: (_path: string) => {} }
function Grab() {
  nav.go = useNavigate()
  return null
}

function renderConfigRoutes() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/agents/demo/config']}>
        <Routes>
          <Route path="/agents/:name/config" element={<><Grab /><AgentConfig /></>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('AgentConfig — a stored interactive default the model no longer runs', () => {
  it('is corrected for the agent it was read from and never for the next agent on the route', () => {
    const info = h.agentInfo
    h.updateMock.mockClear()
    h.layers = { ...LAYERS }
    h.user = { role: 'member', sub: 'u1', agent_roles: { demo: 'manager', other: 'manager' } }
    h.agentInfo = {
      ...info, execution_path: 'codex-cli', execution_paths: ['codex-cli'],
      default_model: 'gpt-9', default_execution_mode: 'interactive',
    } as typeof h.agentInfo
    try {
      renderConfigRoutes()
      expect(h.updateMock).toHaveBeenCalledTimes(1)
      expect(h.updateMock.mock.calls[0][0]).toEqual({ name: 'demo', default_execution_mode: '' })
      act(() => nav.go('/agents/other/config'))
      const forOther = h.updateMock.mock.calls.filter((call) => (call[0] as { name: string }).name === 'other')
      expect(forOther).toHaveLength(0)
      expect(h.updateMock).toHaveBeenCalledTimes(1)
    } finally {
      h.agentInfo = info
    }
  })
})

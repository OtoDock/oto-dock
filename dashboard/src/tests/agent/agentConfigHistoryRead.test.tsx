import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

// The History card read through the real info query, answered with the
// info route's answer as the server sends it (the fixture a proxy test
// checks against the route): a window an admin saved shows on, with its days.

const h = vi.hoisted(() => ({ user: {} as Record<string, unknown> }))
vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: h.user }) }))

import * as authApi from '@/api/auth'
import { HistorySection } from '@/pages/agent/AgentConfig.history'

const here = path.dirname(fileURLToPath(import.meta.url))
const INFO = JSON.parse(readFileSync(path.resolve(here, '..', 'fixtures', 'agentInfo.json'), 'utf8')) as
  Record<string, unknown>

const fetchSpy = vi.spyOn(authApi, 'apiFetch')

function renderCard() {
  fetchSpy.mockImplementation(async () => ({ ok: true, status: 200, json: async () => INFO }) as Response)
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={qc}><HistorySection name="demo" /></QueryClientProvider>)
}

describe('HistorySection, as the info route answers', () => {
  beforeEach(() => {
    fetchSpy.mockReset()
  })

  it('shows an admin the window that was saved, switched on with its days', async () => {
    h.user = { role: 'admin', agent_roles: { demo: 'manager' } }
    renderCard()
    const toggle = await screen.findByRole('switch', { name: 'Delete old history' })
    expect(toggle.getAttribute('aria-checked')).toBe('true')
    const field = screen.getByLabelText(/Days to keep history/, { selector: 'input' }) as HTMLInputElement
    expect(field.value).toBe(String(INFO.history_retention_days))
    expect(screen.getByText(/How long this agent's chats and task results are kept/)).toBeTruthy()
    expect(fetchSpy).toHaveBeenCalledWith('/v1/agents/demo/info')
  })

  it('tells a manager the same window, read only', async () => {
    h.user = { role: 'member', agent_roles: { demo: 'manager' } }
    renderCard()
    expect(await screen.findByText(`Chats and task results older than ${INFO.history_retention_days} days are deleted for good.`,
      { exact: false })).toBeTruthy()
    expect(screen.queryByRole('switch')).toBeNull()
  })
})

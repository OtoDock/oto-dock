import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

// ─── The Users list's search ignores accents, capitals and the final
//     sigma, in a person's name. ─────────────────────────────────────────────

const PEOPLE = [
  { sub: 'a', email: 'h.dupont@x', name: 'Hélène Dupont' },
  { sub: 'b', email: 'd.p@x', name: 'Δημήτρης Παπαδόπουλος' },
  { sub: 'c', email: 'sam@x', name: 'Sam Smith' },
].map((p) => ({
  ...p, role: 'member', agents: [], agent_roles: {}, default_agent: '', allow_platform_auth: 0,
  created_at: '', last_login: '',
}))

vi.mock('@/api/auth', () => ({
  signInsOfKey: (sub: string) => ['sign-ins-of', sub],
  apiFetch: vi.fn(async (url: string) => {
    if (url === '/v1/admin/users') return new Response(JSON.stringify({ users: PEOPLE }))
    if (url === '/v1/agents?all=true') return new Response(JSON.stringify({ agents: [] }))
    return new Response('{}')
  }),
  fetchAuthConfig: vi.fn(async () => ({})),
  signOutEverywhere: vi.fn(),
}))
vi.mock('@/api/executionLayers', () => ({ useSetPlatformAuth: () => ({ mutate: vi.fn(), mutateAsync: vi.fn(), isPending: false }) }))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { role: 'admin', sub: 'admin', agent_roles: {} }, refreshUser: vi.fn() }),
}))

import UsersPage from '@/pages/admin/UsersPage'

describe('the Users list search', () => {
  it('finds a person whatever the accents and capitals typed', async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(<QueryClientProvider client={qc}><UsersPage /></QueryClientProvider>)
    await screen.findAllByText('Sam Smith')
    const box = screen.getByPlaceholderText('Search users…')
    const shown = (q: string) => {
      fireEvent.change(box, { target: { value: q } })
      return ['Hélène Dupont', 'Δημήτρης Παπαδόπουλος', 'Sam Smith'].filter((n) => screen.queryAllByText(n).length > 0)
    }
    expect(shown('helene')).toEqual(['Hélène Dupont'])
    expect(shown('ΔΗΜΗΤΡΗΣ')).toEqual(['Δημήτρης Παπαδόπουλος'])
    expect(shown('παπαδοπουλος')).toEqual(['Δημήτρης Παπαδόπουλος'])
    expect(shown('SMITH')).toEqual(['Sam Smith'])
  })
})

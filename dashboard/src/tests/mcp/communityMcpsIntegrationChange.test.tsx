import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

// ─── Community MCPs browser: an update whose version does not move (Blender's
//     integration changed, its image did not) reads as an integration change,
//     never as "1.0.3 → 1.0.3" ───

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { sub: 'u1', role: 'admin', agent_roles: {} }, loading: false }),
}))
vi.mock('@/components/McpIcon', () => ({ default: () => null }))

import * as authApi from '@/api/auth'
import CommunityMcpsBrowser from '@/components/CommunityMcpsBrowser'

const fetchSpy = vi.spyOn(authApi, 'apiFetch')

describe('CommunityMcpsBrowser update line', () => {
  afterEach(() => fetchSpy.mockReset())

  it('reads an equal version as an integration change, and a new one as its versions', async () => {
    const entry = (name: string, extra: Record<string, unknown>) => ({
      name, label: name, description: 'd', category: 'community', version: '1.0.3', runtime: 'docker',
      source: `docker:example/${name}:1.0.3`, tags: [], author: '', author_url: null,
      license: 'MIT', requires_credentials: false, requires_system_packages: [], platform_min_version: null,
      assignment_mode: 'auto', size_bytes: 0, deprecated: false, patched: false, patch_note: null,
      trust: 'third-party', installed: true, update_available: true, catalog_unpinned: false,
      enabled_for_agents: [], pending_request: null, pending_request_count: 0, ...extra,
    })
    fetchSpy.mockImplementation(async (path: string) => {
      if (path.startsWith('/v1/community/mcps')) {
        return { ok: true, json: async () => ({
          registry_version: '1', updated_at: '', platform_min_version: null, fetched_from: 'x',
          mcps: [entry('blender', { installed_version: '1.0.3' }), entry('obs', { installed_version: '1.0.2' })],
        }) } as Response
      }
      return { ok: true, json: async () => ({ installs: [], jobs: [] }) } as Response
    })
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <MemoryRouter>
        <QueryClientProvider client={qc}>
          <CommunityMcpsBrowser open={true} onClose={() => {}} />
        </QueryClientProvider>
      </MemoryRouter>,
    )
    expect(await screen.findByText('A newer setup is in the community list.')).toBeTruthy()
    expect(within(screen.getByTestId('mcp-card-obs')).getByText('Version 1.0.3 is in the community list.')).toBeTruthy()
    expect(within(screen.getByTestId('mcp-card-blender')).queryByText('Version 1.0.3 is in the community list.')).toBeNull()
  })
})

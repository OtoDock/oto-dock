import { describe, it, expect, vi, afterEach } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

// ─── The MCPs' and the skills' catalogs on the one card: Install and
//     Request open the one dialog, Enable stays one press, an entry this
//     OtoDock is too old for loses what would bring in the catalog's version
//     and keeps what acts on what is installed, skills sit in groups, and a
//     list the server refused says its sentence ───

const h = vi.hoisted(() => ({
  user: { sub: 'u1', role: 'admin', agent_roles: {} } as Record<string, unknown>,
}))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: h.user, loading: false }),
}))
vi.mock('@/components/McpIcon', () => ({ default: () => null }))

import * as authApi from '@/api/auth'
import CommunityMcpsBrowser from '@/components/CommunityMcpsBrowser'
import CommunitySkillsBrowser from '@/components/CommunitySkillsBrowser'

const fetchSpy = vi.spyOn(authApi, 'apiFetch')

const mcp = (name: string, extra: Record<string, unknown> = {}) => ({
  name, label: name, description: `${name} does things`, category: 'community', version: '', runtime: 'node',
  source: `npm:${name}`, tags: [], author: 'Acme', author_url: null, license: 'MIT', requires_credentials: false,
  requires_system_packages: [], platform_min_version: null, assignment_mode: 'auto', size_bytes: 0, deprecated: false,
  patched: false, patch_note: null, trust: 'third-party', installed: false, installed_version: null,
  update_available: false, enabled_for_agents: [], pending_request: null, pending_request_count: 0,
  platform_compat_ok: true, ...extra,
})

const skill = (name: string, extra: Record<string, unknown> = {}) => ({
  name, label: name, description: `${name} guidance`, version: '1.0.0', tags: [], installed: false,
  installed_version: null, update_available: false, enabled_for_agents: [], pending_request: null,
  pending_request_count: 0, platform_compat_ok: true, ...extra,
})

type Route = (path: string, init?: RequestInit) => unknown
const ok = (body: unknown) => ({ ok: true, status: 200, json: async () => body, text: async () => JSON.stringify(body) }) as Response

function serve(route: Route) {
  fetchSpy.mockImplementation(async (path: string, init?: RequestInit) => {
    const answer = route(path, init)
    if (answer instanceof Response || (answer && typeof answer === 'object' && 'ok' in (answer as object))) return answer as Response
    if (answer !== undefined) return ok(answer)
    return ok({ installs: [] })
  })
}

const mcpList = (mcps: unknown[]) => ({ registry_version: '1', updated_at: '', platform_min_version: null, fetched_from: 'x', mcps })
const skillList = (skills: unknown[]) => ({
  registry_version: '1', updated_at: '', platform_min_version: null, fetched_from: 'x', catalog_unreachable: false, skills,
})

function wrap(node: React.ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<MemoryRouter><QueryClientProvider client={qc}>{node}</QueryClientProvider></MemoryRouter>)
}

const calls = (pathPart: string, method = 'POST') =>
  fetchSpy.mock.calls.filter(([p, init]) => String(p).includes(pathPart) && (init?.method ?? 'GET') === method)

afterEach(() => {
  fetchSpy.mockReset()
  h.user = { sub: 'u1', role: 'admin', agent_roles: {} }
})

const manager = { sub: 'u2', role: 'creator', agent_roles: { dev: 'manager' } }
const tooOld = { platform_compat_ok: false, platform_min_version: '2.3.0' }
const runningJob = (name: string) => ({ name, label: name, runtime: 'node', status: 'running', phase: 'install', pct: 40, message: 'Installing', error: null, elapsed_s: 1 })

/** Presses a card's button once the agent's own list is read (it waits disabled until then). */
async function press(scope: ReturnType<typeof within>, name: string) {
  const button = await scope.findByRole('button', { name })
  await waitFor(() => expect(button).toBeEnabled())
  fireEvent.click(button)
}

describe('a tool’s install on the admin’s page', () => {
  it('opens the one dialog, starts nothing on Cancel, and installs on its Install', async () => {
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('linear')])
      if (p.includes('/install')) return { job: { name: 'linear', label: 'linear', runtime: 'node', status: 'running', phase: 'install', pct: 40, message: 'Installing', error: null, elapsed_s: 1 }, started: true }
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} />)
    const card = within(await screen.findByTestId('mcp-card-linear'))
    fireEvent.click(card.getByRole('button', { name: 'Install' }))
    const dialog = within(screen.getByTestId('tool-entry-dialog'))
    expect(dialog.getByRole('heading', { name: 'Install linear' })).toBeTruthy()
    expect(dialog.getByTestId('tool-entry-action').textContent).toBe('OtoDock installs it now. Its progress shows on its card.')
    // No box: nothing here waits for a person's yes beyond this Install.
    expect(screen.queryByTestId('catalog-approval')).toBeNull()
    fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('tool-entry-dialog')).toBeNull()
    expect(calls('/install')).toHaveLength(0)

    fireEvent.click(card.getByRole('button', { name: 'Install' }))
    fireEvent.click(within(screen.getByTestId('tool-entry-dialog')).getByRole('button', { name: 'Install' }))
    await waitFor(() => expect(calls('/v1/admin/community/mcps/linear/install')).toHaveLength(1))
    await waitFor(() => expect(screen.queryByTestId('tool-entry-dialog')).toBeNull())
    expect(await card.findByTestId('tool-entry-progress')).toHaveTextContent('Installing')
  })

  it('updates at once, with no dialog', async () => {
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('linear', { installed: true, installed_version: '1', version: '2', update_available: true })])
      if (p.includes('/install')) return { job: { name: 'linear', label: 'linear', runtime: 'node', status: 'running', phase: 'image', pct: 0, message: 'Pulling', error: null, elapsed_s: 1 }, started: true }
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} />)
    const card = within(await screen.findByTestId('mcp-card-linear'))
    expect(card.getByTestId('mcp-card-linear-status').textContent).toBe('Version 2 is in the community list.')
    fireEvent.click(card.getByRole('button', { name: 'Update' }))
    expect(screen.queryByTestId('tool-entry-dialog')).toBeNull()
    await waitFor(() => expect(calls('/v1/admin/community/mcps/linear/install')).toHaveLength(1))
  })
})

describe('an entry this OtoDock is too old for', () => {
  it('says the version it needs and offers neither Install nor Update, as a tool and as a skill', async () => {
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) {
        return mcpList([
          mcp('new-tool', { platform_compat_ok: false, platform_min_version: '2.3.0' }),
          mcp('old-tool', { installed: true, installed_version: '1', version: '2', update_available: true, platform_compat_ok: false, platform_min_version: '2.3.0' }),
        ])
      }
      if (p.startsWith('/v1/community/skills')) return skillList([skill('pdf', { platform_compat_ok: false, platform_min_version: null })])
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} />)
    const fresh = within(await screen.findByTestId('mcp-card-new-tool'))
    expect(fresh.getByTestId('catalog-needs').textContent).toBe('Needs OtoDock 2.3.0')
    expect(fresh.queryByRole('button', { name: 'Install' })).toBeNull()
    const held = within(screen.getByTestId('mcp-card-old-tool'))
    expect(held.queryByRole('button', { name: 'Update' })).toBeNull()

    wrap(<CommunitySkillsBrowser open onClose={() => {}} />)
    const pkg = within(await screen.findByTestId('skill-card-pdf'))
    expect(pkg.getByTestId('catalog-needs').textContent).toBe('Needs a newer OtoDock')
    expect(pkg.queryByRole('button', { name: 'Install' })).toBeNull()
  })

  it('keeps Request on an agent’s page for a tool installed here', async () => {
    h.user = { sub: 'u2', role: 'creator', agent_roles: { dev: 'manager' } }
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('old-tool', { installed: true, installed_version: '1', platform_compat_ok: false, platform_min_version: '2.3.0' })])
      if (p.startsWith('/v1/agents/dev/mcps')) return { mcps: [] }
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} agentSlug="dev" />)
    const card = within(await screen.findByTestId('mcp-card-old-tool'))
    expect(card.getByTestId('catalog-needs')).toBeTruthy()
    expect(await card.findByRole('button', { name: 'Request' })).toBeTruthy()
  })

  it('keeps Enable on an installed tool the agent may use, and on an installed skill package', async () => {
    h.user = manager
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('linear', { installed: true, installed_version: '1', ...tooOld })])
      if (p.startsWith('/v1/agents/dev/mcps')) return { mcps: [{ name: 'linear', enabled: false }] }
      if (p.startsWith('/v1/community/skills')) return skillList([skill('pdf', { installed: true, installed_version: '1.0.0', ...tooOld })])
      if (p.startsWith('/v1/agents/dev/skills')) return { skills: [{ id: 's1', mcp_name: 'pdf', enabled: false, exclude_from: [] }] }
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} agentSlug="dev" />)
    const tool = within(await screen.findByTestId('mcp-card-linear'))
    expect(tool.getByTestId('catalog-needs').textContent).toBe('Needs OtoDock 2.3.0')
    expect(await tool.findByRole('button', { name: 'Enable' })).toBeTruthy()

    wrap(<CommunitySkillsBrowser open onClose={() => {}} agentSlug="dev" />)
    const pkg = within(await screen.findByTestId('skill-card-pdf'))
    expect(pkg.getByTestId('catalog-needs').textContent).toBe('Needs OtoDock 2.3.0')
    expect(await pkg.findByRole('button', { name: 'Enable' })).toBeTruthy()
  })

  it('keeps Cancel request, and its press cancels the request that waits', async () => {
    h.user = manager
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('linear', { pending_request: 7, ...tooOld })])
      if (p.startsWith('/v1/agents/dev/mcps')) return { mcps: [] }
      if (p.includes('/cancel')) return { id: 7, status: 'cancelled' }
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} agentSlug="dev" />)
    const card = within(await screen.findByTestId('mcp-card-linear'))
    expect(card.getByTestId('mcp-card-linear-status').textContent).toBe('Your request waits for an admin.')
    await press(card, 'Cancel request')
    await waitFor(() => expect(calls('/v1/agents/dev/mcp-requests/7/cancel')).toHaveLength(1))
  })

  it('offers no Request for an entry not installed here, and still says what it needs', async () => {
    h.user = manager
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('new-tool', tooOld)])
      if (p.startsWith('/v1/agents/dev/mcps')) return { mcps: [] }
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} agentSlug="dev" />)
    const card = within(await screen.findByTestId('mcp-card-new-tool'))
    await waitFor(() => expect(calls('/v1/agents/dev/mcps', 'GET').length).toBeGreaterThan(0))
    expect(card.getByTestId('catalog-needs').textContent).toBe('Needs OtoDock 2.3.0')
    expect(card.getByTestId('mcp-card-new-tool-status').textContent).toBe('Not installed yet.')
    expect(card.queryByRole('button', { name: 'Request' })).toBeNull()
    expect(card.queryByRole('button', { name: 'Install' })).toBeNull()
  })

  it('says a package whose files are gone misses them, and offers no reinstall to anyone', async () => {
    serve((p) => {
      if (p.startsWith('/v1/community/skills')) return skillList([skill('pdf', { enabled_for_agents: ['dev'], ...tooOld })])
      if (p.startsWith('/v1/agents/dev/skills')) return { skills: [] }
      return undefined
    })
    const asAdmin = wrap(<CommunitySkillsBrowser open onClose={() => {}} agentSlug="dev" />)
    const pkg = within(await screen.findByTestId('skill-card-pdf'))
    await waitFor(() => expect(calls('/v1/agents/dev/skills', 'GET').length).toBeGreaterThan(0))
    expect(pkg.getByTestId('skill-card-pdf-status').textContent).toBe('Its files are missing.')
    expect(pkg.getByTestId('catalog-needs').textContent).toBe('Needs OtoDock 2.3.0')
    expect(pkg.queryByRole('button', { name: 'Reinstall' })).toBeNull()
    asAdmin.unmount()

    h.user = manager
    wrap(<CommunitySkillsBrowser open onClose={() => {}} agentSlug="dev" />)
    const asked = within(await screen.findByTestId('skill-card-pdf'))
    expect(asked.getByTestId('skill-card-pdf-status').textContent).toBe('Its files are missing.')
    expect(asked.queryByRole('button', { name: 'Request reinstall' })).toBeNull()
  })
})

describe('on an agent’s page', () => {
  it('sends the reason typed in the dialog with a tool’s request', async () => {
    h.user = { sub: 'u2', role: 'creator', agent_roles: { dev: 'manager' } }
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('linear')])
      if (p.startsWith('/v1/agents/dev/mcps')) return { mcps: [] }
      if (p.includes('/mcp-requests')) return { id: 7 }
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} agentSlug="dev" agentName="Dev office" />)
    const card = within(await screen.findByTestId('mcp-card-linear'))
    expect(card.getByTestId('mcp-card-linear-status').textContent).toBe('Not installed yet.')
    fireEvent.click(await card.findByRole('button', { name: 'Request' }))
    const dialog = within(screen.getByTestId('tool-entry-dialog'))
    expect(dialog.getByRole('heading', { name: 'Ask for linear' })).toBeTruthy()
    expect(dialog.getByTestId('tool-entry-agent').textContent).toBe('For Dev office.')
    fireEvent.change(dialog.getByTestId('tool-entry-reason'), { target: { value: '  For the sprint board ' } })
    fireEvent.click(dialog.getByRole('button', { name: 'Send request' }))
    await waitFor(() => expect(calls('/v1/agents/dev/mcp-requests')).toHaveLength(1))
    const body = JSON.parse(String(calls('/v1/agents/dev/mcp-requests')[0][1]?.body))
    expect(body).toEqual({ mcp_name: 'linear', reason: 'For the sprint board', kind: 'mcp' })
  })

  it('sends a skill package’s request as a skill', async () => {
    h.user = { sub: 'u2', role: 'creator', agent_roles: { dev: 'manager' } }
    serve((p) => {
      if (p.startsWith('/v1/community/skills')) return skillList([skill('pdf')])
      if (p.startsWith('/v1/agents/dev/skills')) return { skills: [] }
      if (p.includes('/mcp-requests')) return { id: 8 }
      return undefined
    })
    wrap(<CommunitySkillsBrowser open onClose={() => {}} agentSlug="dev" />)
    fireEvent.click(await within(await screen.findByTestId('skill-card-pdf')).findByRole('button', { name: 'Request' }))
    fireEvent.click(within(screen.getByTestId('tool-entry-dialog')).getByRole('button', { name: 'Send request' }))
    await waitFor(() => expect(calls('/v1/agents/dev/mcp-requests')).toHaveLength(1))
    expect(JSON.parse(String(calls('/v1/agents/dev/mcp-requests')[0][1]?.body))).toMatchObject({ mcp_name: 'pdf', kind: 'skill' })
  })

  it('turns an installed tool the agent may use on in one press, with no dialog', async () => {
    h.user = { sub: 'u2', role: 'creator', agent_roles: { dev: 'manager' } }
    serve((p, init) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('linear', { installed: true, installed_version: '1' })])
      if (p.startsWith('/v1/agents/dev/mcps') && (init?.method ?? 'GET') === 'GET') {
        return { mcps: [{ name: 'linear', enabled: false }, { name: 'notes', enabled: true }] }
      }
      if (p.startsWith('/v1/agents/dev/mcps')) return { ok: true }
      return undefined
    })
    wrap(<CommunityMcpsBrowser open onClose={() => {}} agentSlug="dev" />)
    const card = within(await screen.findByTestId('mcp-card-linear'))
    fireEvent.click(await card.findByRole('button', { name: 'Enable' }))
    expect(screen.queryByTestId('tool-entry-dialog')).toBeNull()
    await waitFor(() => expect(calls('/v1/agents/dev/mcps', 'PUT')).toHaveLength(1))
    expect(JSON.parse(String(calls('/v1/agents/dev/mcps', 'PUT')[0][1]?.body))).toMatchObject({ mcps: ['linear', 'notes'] })
  })

  it('opens the dialog on an admin’s Install, and sends nothing before the dialog’s own Install', async () => {
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('linear')])
      if (p.startsWith('/v1/community/skills')) return skillList([skill('pdf')])
      if (p.startsWith('/v1/agents/dev/mcps')) return { mcps: [] }
      if (p.startsWith('/v1/agents/dev/skills')) return { skills: [] }
      if (p.includes('/mcp-requests')) return { id: 9 }
      return undefined
    })
    const tools = wrap(<CommunityMcpsBrowser open onClose={() => {}} agentSlug="dev" agentName="Dev office" />)
    const card = within(await screen.findByTestId('mcp-card-linear'))
    await press(card, 'Install')
    const dialog = within(screen.getByTestId('tool-entry-dialog'))
    expect(dialog.getByRole('heading', { name: 'Install linear' })).toBeTruthy()
    expect(dialog.getByTestId('tool-entry-action').textContent).toBe('OtoDock installs it and turns it on for Dev office.')
    expect(calls('/mcp-requests')).toHaveLength(0)
    fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }))
    expect(screen.queryByTestId('tool-entry-dialog')).toBeNull()
    expect(calls('/mcp-requests')).toHaveLength(0)

    await press(card, 'Install')
    fireEvent.click(within(screen.getByTestId('tool-entry-dialog')).getByRole('button', { name: 'Install' }))
    await waitFor(() => expect(calls('/v1/agents/dev/mcp-requests')).toHaveLength(1))
    expect(JSON.parse(String(calls('/v1/agents/dev/mcp-requests')[0][1]?.body))).toEqual({ mcp_name: 'linear', reason: '', kind: 'mcp' })
    expect(calls('/install')).toHaveLength(0)
    tools.unmount()

    wrap(<CommunitySkillsBrowser open onClose={() => {}} agentSlug="dev" />)
    const pkg = within(await screen.findByTestId('skill-card-pdf'))
    await press(pkg, 'Install')
    expect(calls('/v1/agents/dev/mcp-requests')).toHaveLength(1)
    fireEvent.click(within(screen.getByTestId('tool-entry-dialog')).getByRole('button', { name: 'Install' }))
    await waitFor(() => expect(calls('/v1/agents/dev/mcp-requests')).toHaveLength(2))
    expect(JSON.parse(String(calls('/v1/agents/dev/mcp-requests')[1][1]?.body))).toEqual({ mcp_name: 'pdf', reason: '', kind: 'skill' })
  })

  it('sends the typed reason with a request to reinstall a package whose files are gone', async () => {
    h.user = manager
    serve((p) => {
      if (p.startsWith('/v1/community/skills')) return skillList([skill('pdf', { enabled_for_agents: ['dev'] })])
      if (p.startsWith('/v1/agents/dev/skills')) return { skills: [] }
      if (p.includes('/mcp-requests')) return { id: 10 }
      return undefined
    })
    wrap(<CommunitySkillsBrowser open onClose={() => {}} agentSlug="dev" />)
    const pkg = within(await screen.findByTestId('skill-card-pdf'))
    expect(pkg.getByTestId('skill-card-pdf-status').textContent).toBe('Its files are missing. Reinstall it to use it again.')
    await press(pkg, 'Request reinstall')
    const dialog = within(screen.getByTestId('tool-entry-dialog'))
    expect(dialog.getByRole('heading', { name: 'Ask to reinstall pdf' })).toBeTruthy()
    fireEvent.change(dialog.getByTestId('tool-entry-reason'), { target: { value: '  The files went with the old disk ' } })
    fireEvent.click(dialog.getByRole('button', { name: 'Send request' }))
    await waitFor(() => expect(calls('/v1/agents/dev/mcp-requests')).toHaveLength(1))
    expect(JSON.parse(String(calls('/v1/agents/dev/mcp-requests')[0][1]?.body)))
      .toEqual({ mcp_name: 'pdf', reason: 'The files went with the old disk', kind: 'skill' })
  })
})

describe('the admin’s lines on a tool', () => {
  it('says a source that moved, offers no Update, and says nothing while an install runs', async () => {
    let jobs: unknown[] = []
    serve((p) => {
      if (p.startsWith('/v1/community/mcps')) return mcpList([mcp('linear', { installed: true, installed_version: '1', source_changed: true })])
      if (p.startsWith('/v1/admin/community/mcps/installs')) return { installs: jobs }
      return undefined
    })
    const idle = wrap(<CommunityMcpsBrowser open onClose={() => {}} />)
    const card = within(await screen.findByTestId('mcp-card-linear'))
    expect(card.getByTestId('mcp-source-changed').textContent).toBe('Its source moved. Change it on the MCP Servers page.')
    expect(card.queryByRole('button', { name: 'Update' })).toBeNull()
    idle.unmount()

    jobs = [runningJob('linear')]
    wrap(<CommunityMcpsBrowser open onClose={() => {}} />)
    const busy = within(await screen.findByTestId('mcp-card-linear'))
    expect(await busy.findByTestId('tool-entry-progress')).toBeTruthy()
    expect(busy.queryByTestId('mcp-source-changed')).toBeNull()
  })
})

describe('a tool’s panel in full', () => {
  it('shows six highlights and then every fact, and four rows in all on the card', async () => {
    const highlights = ['One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven'].map(text => ({ icon: 'sparkles', text: `${text} thing it does` }))
    serve((p) => p.startsWith('/v1/community/mcps')
      ? mcpList([mcp('linear', { highlights, requires_credentials: true, assignment_mode: 'explicit' })])
      : undefined)
    wrap(<CommunityMcpsBrowser open onClose={() => {}} />)
    const card = within(await screen.findByTestId('mcp-card-linear'))
    expect(within(card.getByTestId('panel-features')).getAllByRole('listitem')).toHaveLength(4)

    fireEvent.click(card.getByRole('button', { name: 'Install' }))
    const rows = within(within(screen.getByTestId('tool-entry-dialog')).getByTestId('panel-features')).getAllByRole('listitem')
    expect(rows.map(r => r.textContent)).toEqual([
      ...highlights.slice(0, 6).map(h => h.text),
      'Each person connects their own account.',
      'An admin sets it up before agents can use it.',
      'From the community. It follows its own project.',
    ])
  })
})

describe('the skills catalog in groups', () => {
  it('heads each group, the alphabet’s order, the rest under Other, after the search', async () => {
    serve((p) => p.startsWith('/v1/community/skills')
      ? skillList([skill('theme', { group: 'creative' }), skill('memo', { group: 'productivity' }), skill('lint'), skill('art', { group: 'creative' })])
      : undefined)
    wrap(<CommunitySkillsBrowser open onClose={() => {}} />)
    await screen.findByTestId('skill-card-theme')
    const headings = screen.getAllByRole('heading', { level: 5 }).map(e => e.textContent)
    expect(headings).toEqual(['Creative', 'Productivity', 'Other'])
    expect(within(screen.getByTestId('skill-group-creative')).getAllByTestId(/^skill-card-[a-z]+$/).map(e => e.dataset.testid))
      .toEqual(['skill-card-theme', 'skill-card-art'])
    fireEvent.change(screen.getByPlaceholderText(/Search by name/), { target: { value: 'memo' } })
    expect(screen.queryByTestId('skill-group-creative')).toBeNull()
    expect(screen.getByTestId('skill-group-productivity')).toBeTruthy()
  })

  it('draws no heading when no package names a group', async () => {
    serve((p) => p.startsWith('/v1/community/skills') ? skillList([skill('theme'), skill('memo')]) : undefined)
    wrap(<CommunitySkillsBrowser open onClose={() => {}} />)
    await screen.findByTestId('skill-card-theme')
    expect(screen.queryAllByRole('heading', { level: 5 })).toHaveLength(0)
  })
})

describe('a catalog the server would not give', () => {
  it('shows the server’s own sentence, else the fixed one', async () => {
    serve((p) => p.startsWith('/v1/community/mcps')
      ? ({ ok: false, status: 502, statusText: 'Bad Gateway', json: async () => ({}), text: async () => JSON.stringify({ detail: 'The community list did not pass its check.' }) } as Response)
      : undefined)
    wrap(<CommunityMcpsBrowser open onClose={() => {}} />)
    expect((await screen.findByTestId('catalog-unread')).textContent).toBe('The community list did not pass its check.')
  })

  it('says the fixed sentence when the refusal carries none', async () => {
    serve((p) => p.startsWith('/v1/community/skills')
      ? ({ ok: false, status: 500, statusText: '', json: async () => ({}), text: async () => '' } as Response)
      : undefined)
    wrap(<CommunitySkillsBrowser open onClose={() => {}} />)
    expect((await screen.findByTestId('catalog-unread')).textContent).toBe('Could not load the community list. Try again in a minute.')
  })
})

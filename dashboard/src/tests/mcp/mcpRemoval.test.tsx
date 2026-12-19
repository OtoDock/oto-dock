import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

// ─── Admin MCP Servers page: removing a tool ───
//
// The confirm says that the accounts people connected through the tool are
// signed out too. A removal that went through with notes (sign-ins their
// service did not confirm it ended, files that stayed) shows them as a
// toast; one without notes shows none.

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ authConfig: {}, user: { sub: 'u1', role: 'admin', agent_roles: {} } }),
}))
vi.mock('@/components/CommunityMcpsBrowser', () => ({ default: () => null }))
vi.mock('@/components/admin/McpInstanceManager', () => ({ default: () => null }))
vi.mock('@/components/McpIcon', () => ({ default: () => null }))
const confirm = vi.fn(async (_req: { title: string; body: string }) => true)
vi.mock('@/components/ui/dialogs', () => ({ useDialogs: () => ({ confirm }) }))

import * as authApi from '@/api/auth'
import { onAppToast, type AppToast } from '@/lib/appToasts'
import McpServersPage from '@/pages/admin/McpServersPage'

const fetchSpy = vi.spyOn(authApi, 'apiFetch')

const NOTES_TOOL = {
  name: 'notes-tool', label: 'Notes', description: 'Notes', version: '1.0.0',
  category: 'community', author: '', author_url: '', icon: false, runtime: 'node',
  transport: 'stdio', source: 'npm:notes-tool', enabled: true, can_disable: true,
  patched: false, patch_note: '', credential_type: 'oauth', credential_label: null, skills: [],
  config_fields: [], config_values: {}, assignment_mode: 'auto', agents: [],
  tool_filter_supported: false, tool_filter_arg_name: '', tool_filter_regex: '',
}

function mockApi(notes: string[], deletes: string[], listReads: string[] = []) {
  fetchSpy.mockImplementation(async (url: string, init?: RequestInit) => {
    if (init?.method === 'DELETE') {
      deletes.push(url)
      return { ok: true, json: async () => ({ status: 'deleted', name: 'notes-tool', notes }) } as Response
    }
    if (url.endsWith('/v1/admin/mcps')) {
      listReads.push(url)
      return { ok: true, json: async () => ({ mcps: [NOTES_TOOL] }) } as Response
    }
    if (url.includes('/update-state')) {
      return { ok: true, json: async () => ({ updates: {}, running: {}, finished: {}, checked: 0, checked_at: '' }) } as Response
    }
    return { ok: true, json: async () => ({}) } as Response
  })
}

function renderPage() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <MemoryRouter>
      <QueryClientProvider client={qc}>
        <McpServersPage />
      </QueryClientProvider>
    </MemoryRouter>,
  )
}

async function removeIt(): Promise<void> {
  fireEvent.click(await screen.findByText('Notes'))
  fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))
}

describe('McpServersPage — removing a tool', () => {
  afterEach(() => {
    fetchSpy.mockReset()
    confirm.mockClear()
  })

  it("asks first, saying that people's accounts are signed out too, and shows the removal's notes", async () => {
    const notes = [
      "Its service did not confirm that 2 accounts were signed out. Each person can remove OtoDock's access in their account at the service.",
      'Some of its files are still in /srv/mcps/notes-tool.']
    const deletes: string[] = []
    const seen: AppToast[] = []
    const off = onAppToast((t) => { seen.push(t) })
    mockApi(notes, deletes)
    renderPage()
    await removeIt()
    await waitFor(() => expect(deletes).toEqual(['/v1/admin/mcps/notes-tool']))
    expect(confirm.mock.calls[0][0].body).toContain(
      'The accounts people connected through it are signed out too, unless another installed tool uses them.')
    await waitFor(() => expect(seen).toEqual([{ title: 'The tool was removed.', body: notes.join(' '), severity: 'warning' }]))
    off()
  })

  it('shows no toast when the removal has nothing to say', async () => {
    const deletes: string[] = []
    const listReads: string[] = []
    const seen: AppToast[] = []
    const off = onAppToast((t) => { seen.push(t) })
    mockApi([], deletes, listReads)
    renderPage()
    await removeIt()
    await waitFor(() => expect(deletes).toHaveLength(1))
    // The list is read again once the removal's answer was handled.
    await waitFor(() => expect(listReads.length).toBeGreaterThan(1))
    expect(seen).toEqual([])
    off()
  })
})

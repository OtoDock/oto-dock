import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const h = vi.hoisted(() => ({
  plan: { data: undefined as any, isLoading: false, isError: false, error: null as any, refetch: vi.fn() },
  applyMock: vi.fn(),
  takeMock: vi.fn(),
  status: { data: undefined as any },
}))

vi.mock('@/api/communityAgents', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/communityAgents')>()),
  useTemplateUpdatePlan: () => h.plan,
  useApplyTemplateUpdate: () => ({ mutateAsync: h.applyMock, isPending: false }),
  useTemplateUpdateStatus: () => h.status,
  useTakeNewVersion: () => ({ mutateAsync: h.takeMock, isPending: false }),
}))

import AgentUpdateModal, { NOT_UPDATED, NOT_UPDATED_OTHER, UPDATED, WILL_BE_UPDATED } from '@/components/AgentUpdateModal'
import {
  CATALOG_CHANGED, CHANGES_REGION, COMMUNITY_TEXT, DIFF_LEGEND, HIDE_DIFF, OWN_INSTRUCTIONS, SHOW_DIFF,
} from '@/components/common/TemplatePersona'
import { SCOPE_CHANGED } from '@/lib/status/templateApps'

const row = {
  id: '', slug: 'home', title: 'Home', scope: 'personal', pin_scope: 'standing', position: 0, rel_path: '',
  updated_at: '', kind: 'folder', actions: [{ id: 'me', label: 'Me', type: 'platform', method: 'viewer.me' }],
  actions_sig: '', actions_approved: false, approval_stale: false, can_approve: false, can_manage: false,
  viewer_role: 'viewer', hidden_for_me: false, files: null, egress: ['api.open-meteo.com'], handlers: null,
  exports: null, bindings: [], requires: null, manifest_empty: false, steps: {}, secrets: [], inbound: {},
  external: null,
} as any

const PLAN = {
  agent_slug: 'pa', from_version: '2.0.0', to_version: '3.0.0', template_slug: 'personal-assistant',
  display_name: 'Personal Assistant', replaced: ['the persona'], added: ['the check \'style\''],
  kept: [{ what: 'context/notes.md', reason: 'edited locally', path: 'config/context/notes.md',
           new_path: 'config/community/3.0.0/context/notes.md' }],
  unchanged: 2, pending_apps: [], offered_checks: [], members: {}, mcps: { new: [] },
  apps: [{ slug: 'home', title: 'Home', visibility: 'user', sig: 'sig-home', owner_approval: false, row,
           blueprint_tasks: [], change: 'new' },
         { slug: 'old', title: 'Old', visibility: 'user', sig: 'sig-old', owner_approval: false, row,
           blueprint_tasks: [], change: 'same' }],
  checks: [{ name: 'style', description: 'House style', mandatory: false, applies: ['tasks'], script: '',
             sig: 'sig-style', words: 'an AI judge reads each reply', change: 'new' }],
  consent_scope: 'everyone', has_baseline: true,
}

function modalTree(qc: QueryClient) {
  return (
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={['/agents/pa/config']}>
        <Routes>
          <Route path="/agents/:name/config" element={<AgentUpdateModal open agentSlug="pa" onClose={() => {}} />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  )
}

function renderModal(qc = new QueryClient()) {
  return render(modalTree(qc))
}

describe('AgentUpdateModal', () => {
  beforeEach(() => {
    h.applyMock.mockReset()
    h.takeMock.mockReset()
    h.plan.data = PLAN
    h.plan.isLoading = false
    h.plan.isError = false
    h.plan.error = null
    h.status.data = undefined
  })

  it('shows the plan, consents only to the new or changed apps and checks, and starts the job', async () => {
    h.applyMock.mockResolvedValue({ job_id: 'j1', to_version: '3.0.0' })
    renderModal()
    expect(screen.getByText(WILL_BE_UPDATED)).toBeTruthy()
    expect(screen.getByText('the persona')).toBeTruthy()
    expect(screen.getByText(NOT_UPDATED)).toBeTruthy()
    expect(screen.getByTestId('apps-count').textContent).toBe('1 app: Home')
    expect(screen.getByTestId('consent-app-home').querySelector('p')?.textContent).toBe('New in this version. Every member of this agent gets their own Home.')
    expect(screen.queryByTestId('consent-app-old')).toBeNull()
    expect(screen.getByTestId('checks-count').textContent).toBe('1 check')
    expect(screen.getByText('Approve for every member.')).toBeTruthy()
    // An agent's own update keeps its rule: an app waits only when what it may do changed.
    expect(screen.getByText('Without the tick, an app that changes what it can do waits for approval.')).toBeTruthy()
    // The checks are counted and listed under Details, with no line of their own.
    expect(screen.queryByTestId('checks-note')).toBeNull()
    expect(screen.queryByText(/reviews the agent/)).toBeNull()
    expect(screen.queryByText(/not mandatory/)).toBeNull()
    // The tick approves every member's copy: what each app may do is in view from the start.
    expect(screen.getByTestId('consent-check-style')).toBeTruthy()
    expect(screen.getByTestId('consent-app-details-home')).toHaveTextContent('What Home may do')
    expect(screen.getByText('2 other parts are already up to date.')).toBeTruthy()
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
    const body = h.applyMock.mock.calls[0][0]
    expect(body.from_version).toBe('2.0.0')
    expect(body.approve_apps).toEqual({ home: 'sig-home' })
    expect(body.approve_checks).toEqual({ style: 'sig-style' })
  })

  it('says in view which app the new version gives its own program', () => {
    h.plan.data = {
      ...PLAN,
      apps: [{ ...PLAN.apps[0], adds_server: true, row: { ...row, has_server: true } },
             { ...PLAN.apps[1], slug: 'board', title: 'Board', change: 'changed', row: { ...row, slug: 'board', has_server: true } }],
    }
    renderModal()
    // The who line of each app, above what it may do.
    expect(screen.getByTestId('consent-app-home').querySelector('p')?.textContent)
      .toBe('New in this version. Every member of this agent gets their own Home, with its own program on your OtoDock.')
    const board = screen.getByTestId('consent-app-board').querySelector('p')
    expect(board).toHaveTextContent('Changed in this version.')
    expect(board).not.toHaveTextContent('program')
  })

  it('says nothing of checks when the version brings none', () => {
    h.plan.data = { ...PLAN, checks: [] }
    renderModal()
    expect(screen.getByText('Without the tick, an app that changes what it can do waits for approval.')).toBeTruthy()
    expect(screen.queryByTestId('checks-count')).toBeNull()
    expect(screen.queryByTestId('checks-note')).toBeNull()
    expect(screen.queryByText(/reviews the agent/)).toBeNull()
  })

  it('names the apps whose server it showed in the consent, and none unticked', async () => {
    h.plan.data = {
      ...PLAN,
      apps: [{ ...PLAN.apps[0], adds_server: true, row: { ...row, has_server: true } },
             { ...PLAN.apps[1], slug: 'board', title: 'Board', change: 'changed', row: { ...row, slug: 'board', has_server: true } }],
    }
    h.applyMock.mockResolvedValue({ job_id: 'j', to_version: '3.0.0' })
    renderModal()
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
    expect(h.applyMock.mock.calls[0][0].approve_servers).toEqual(['home'])
  })

  it('sends no consent when the checkbox is unticked', async () => {
    h.applyMock.mockResolvedValue({ job_id: 'j1', to_version: '3.0.0' })
    renderModal()
    fireEvent.click(screen.getByTestId('update-consent-checkbox'))
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
    const body = h.applyMock.mock.calls[0][0]
    expect(body.approve_apps).toBeUndefined()
    expect(body.approve_checks).toBeUndefined()
  })

  it('renders the report with an "Update this file" button per kept piece', async () => {
    h.applyMock.mockResolvedValue({ job_id: 'j1', to_version: '3.0.0' })
    h.takeMock.mockResolvedValue({ status: 'replaced', path: 'config/context/notes.md' })
    // The status hook answers "done" as soon as the job is started.
    h.status.data = { running: false, status: 'done', report: {
      ...PLAN, replaced: ['the persona'], skills: { moved: ['LinkedIn'] },
      notes: ['The skill Hiring waits for an admin: other agents use it.'] } }
    renderModal()
    expect(screen.queryByTestId('update-report')).toBeNull()
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByTestId('update-report')).toBeTruthy())
    const report = screen.getByTestId('update-report')
    expect(report.textContent).toContain('Skills updated')
    expect(report.textContent).toContain('LinkedIn')
    expect(report.textContent).toContain('The skill Hiring waits for an admin: other agents use it.')
    const take = screen.getByRole('button', { name: 'Update this file' })
    fireEvent.click(take)
    await waitFor(() => expect(h.takeMock).toHaveBeenCalledWith({ agent_slug: 'pa', new_path: 'config/community/3.0.0/context/notes.md' }))
    expect(await within(report).findByText('updated')).toBeTruthy()
  })

  it('offers Update again after a failed job', async () => {
    h.applyMock.mockResolvedValue({ job_id: 'j1', to_version: '3.0.0' })
    h.status.data = { running: false, status: 'failed', error: 'the tarball is gone' }
    renderModal()
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByText(/the tarball is gone/)).toBeTruthy())
    expect(screen.getByTestId('update-submit')).toBeTruthy()
  })

  it('says what will be updated, and how many other parts are up to date, in the plan and the report', async () => {
    h.plan.data = { ...PLAN, unchanged: 1 }
    h.applyMock.mockResolvedValue({ job_id: 'j', to_version: '3.0.0' })
    renderModal()
    expect(WILL_BE_UPDATED).toBe('Will be updated:')
    expect(screen.getByText(WILL_BE_UPDATED).nextElementSibling?.textContent).toBe('the persona')
    expect(screen.getByText('1 other part is already up to date.')).toBeTruthy()
    h.status.data = { running: false, status: 'done', report: { ...PLAN } }
    fireEvent.click(screen.getByTestId('update-submit'))
    const report = await screen.findByTestId('update-report')
    expect(report.querySelector('p')?.textContent).toBe('Updated to 3.0.0. 2 other parts were already up to date.')
    expect(within(report).getByText(UPDATED).nextElementSibling?.textContent).toBe('the persona')
  })

  it('says a job the platform lost failed and offers Update again', async () => {
    h.applyMock.mockResolvedValue({ job_id: 'j1', to_version: '3.0.0' })
    h.status.data = { running: false }
    renderModal()
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
    await waitFor(() => expect(screen.getByText(/the platform restarted while it ran/)).toBeTruthy())
    expect(screen.getByTestId('update-submit')).toBeTruthy()
  })

  it("lists the tasks whose model choice is left out, in the plan and in the report", async () => {
    const note = "The task 'digest' runs on the agent's usual model and engine. The model gpt-x is not turned on for OpenAI Codex."
    h.plan.data = { ...PLAN, task_pins_dropped: [note] }
    h.applyMock.mockResolvedValue({ job_id: 'j1', to_version: '3.0.0' })
    renderModal()
    expect(screen.getByText('Task choices left out')).toBeTruthy()
    expect(screen.getByText("The task 'digest' runs on the agent's usual model and engine. The model gpt-x is not turned on for OpenAI Codex.")).toBeTruthy()
    h.status.data = { running: false, status: 'done', report: { ...PLAN, task_pins_dropped: [note] } }
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(screen.getByTestId('update-report')).toBeTruthy())
    expect(screen.getByTestId('update-report').textContent).toContain('Task choices left out')
  })

  it('says nothing of model choices when the proxy sends none', () => {
    renderModal()
    expect(screen.queryByText('Task choices left out')).toBeNull()
  })

  it("lists a refused new version's problems apart", () => {
    h.plan.data = undefined
    h.plan.isError = true
    h.plan.error = Object.assign(new Error('a; b'), {
      body: { detail: { error: 'invalid_template', message: 'a; b', problems: ['tasks/digest.json: cron is not valid', 'agent.json: name is missing'] } },
    })
    renderModal()
    const box = screen.getByTestId('plan-problems')
    expect(box.querySelectorAll('li')).toHaveLength(2)
    expect(box.textContent).toContain('cron is not valid')
    h.plan.error = new Error('already at 3.0.0')
    renderModal()
    expect(screen.getAllByText('already at 3.0.0').length).toBeGreaterThan(0)
  })

  it('lists each piece left once, by its name, apart from the pieces nobody changed', async () => {
    const kept = [
      { what: "the app 'home' of ana", reason: 'edited, its card offers a merge', path: '', new_path: '' },
      { what: "the app 'rota' of ben", reason: 'it stopped following the catalog', path: '', new_path: '' },
      ...PLAN.kept,
      { what: "the app 'board'", reason: 'not added, the agent has another app of that name', path: '', new_path: '' },
      { what: 'the description', reason: 'no record of the installed version', path: '', new_path: '' },
      { what: 'context/map.md', reason: 'not a plain text file', path: 'config/context/map.md',
        new_path: 'config/community/3.0.0/context/map.md' },
    ]
    const rows = (group: string) => within(screen.getByTestId(group)).getAllByTestId('kept-row').map(r => r.textContent)
    h.plan.data = { ...PLAN, kept }
    h.applyMock.mockResolvedValue({ job_id: 'j1', to_version: '3.0.0' })
    renderModal()
    expect(within(screen.getByTestId('kept-changed')).getByText(NOT_UPDATED)).toBeTruthy()
    expect(rows('kept-changed')).toEqual(
      ["the app 'home' of anaIts card offers a merge.", "the app 'rota' of ben", 'context/notes.md'])
    expect(within(screen.getByTestId('kept-other')).getByText(NOT_UPDATED_OTHER)).toBeTruthy()
    expect(rows('kept-other')).toEqual(
      ["the app 'board'Not added. The agent has another app with this name.", 'the description', 'context/map.md'])
    h.status.data = { running: false, status: 'done', report: { ...PLAN, kept } }
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(screen.getByTestId('update-report')).toBeTruthy())
    expect(rows('kept-changed')[2]).toBe('context/notes.mdUpdate this file')
    expect(rows('kept-other')[2]).toBe('context/map.mdUpdate this file')
  })

  it('lists the pieces the manager removed apart, with nothing to take', () => {
    h.plan.data = {
      ...PLAN,
      kept: [...PLAN.kept, { what: "the task 'daily'", reason: 'removed locally', path: '', new_path: '' }],
    }
    renderModal()
    const removed = screen.getByTestId('removed-list')
    expect(removed.textContent).toContain('Left out, because you removed them')
    expect(removed.textContent).toContain("the task 'daily'")
    expect(screen.getAllByTestId('kept-row')).toHaveLength(1)
    expect(screen.queryByRole('button', { name: 'Update this file' })).toBeNull()
  })

  // The persona's piece: one folded line, the same for every agent, and the
  // apply names the community text the plan showed.

  const DIFF = [{ kind: 'same', lines: ['# The desk'] }, { kind: 'removed', lines: ['Be brief.'] },
                { kind: 'added', lines: ['Be concise by default.'] }]
  const PERSONA = { version: '3.0.0', sha256: 'sha-shown', diff: DIFF }

  it('shows the same update dialog for every agent: one folded line, no choice', async () => {
    h.plan.data = { ...PLAN, persona: PERSONA }
    h.applyMock.mockResolvedValue({ job_id: 'j', to_version: '3.0.0' })
    renderModal()
    const piece = screen.getByTestId('update-persona')
    expect(piece.textContent).not.toContain('Be concise by default.')
    expect(screen.queryByRole('radio')).toBeNull()
    expect(screen.queryByTestId('persona-diff-legend')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: SHOW_DIFF }))
    expect(screen.getByTestId('persona-diff-legend').textContent).toBe(DIFF_LEGEND)
    // The difference is plain: removed and added lines in their tones, no
    // line of a programmer's diff.
    const removed = within(piece).getByRole('group', { name: 'Removed' })
    const added = within(piece).getByRole('group', { name: 'Added' })
    expect(removed.textContent).toBe('Be brief.')
    expect(added.textContent).toBe('Be concise by default.')
    expect(removed.querySelector('pre')?.className).toContain('status-danger')
    expect(added.querySelector('pre')?.className).toContain('status-success')
    expect(within(piece).getByRole('group', { name: 'Unchanged' }).querySelector('pre')?.className)
      .not.toMatch(/status-(danger|success)/)
    expect(piece.textContent).not.toMatch(/@@|^---|\+\+\+/m)
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
    expect(h.applyMock.mock.calls[0][0]).toMatchObject({ persona_sha256: 'sha-shown' })
    expect(h.applyMock.mock.calls[0][0]).not.toHaveProperty('persona')
  })

  it('shows what each app may do from the start only where its tick approves every member', () => {
    const cases: [typeof PLAN, boolean][] = [
      [PLAN, true],
      [{ ...PLAN, consent_scope: 'own' }, false],
      [{ ...PLAN, apps: PLAN.apps.map(a => ({ ...a, owner_approval: true })) }, false],
      [{ ...PLAN, apps: PLAN.apps.map(a => ({ ...a, visibility: 'agent' })) }, false],
    ]
    for (const [data, open] of cases) {
      h.plan.data = data
      const { unmount } = renderModal()
      expect(screen.queryByTestId('consent-app-details-home') !== null).toBe(open)
      fireEvent.click(within(screen.getByTestId('template-apps')).getByTestId('details-toggle'))
      expect(screen.queryByTestId('consent-app-details-home') !== null).toBe(!open)
      unmount()
    }
  })

  it('opens what each app may do when a plan fetched again reaches every member', () => {
    const qc = new QueryClient()
    h.plan.data = { ...PLAN, consent_scope: 'own' }
    const { rerender } = renderModal(qc)
    expect(screen.queryByTestId('consent-app-details-home')).toBeNull()
    h.plan.data = { ...PLAN, consent_scope: 'everyone' }
    rerender(modalTree(qc))
    expect(screen.getByTestId('consent-app-details-home')).toHaveTextContent('What Home may do')
  })

  it('sends back the scope the box said', async () => {
    for (const scope of ['everyone', 'own'] as const) {
      h.applyMock.mockClear()
      h.plan.data = { ...PLAN, consent_scope: scope }
      const { unmount } = renderModal()
      fireEvent.click(await screen.findByTestId('update-submit'))
      await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
      expect(h.applyMock.mock.calls[0][0]).toMatchObject({ consent_scope: scope })
      unmount()
    }
  })

  it("names the skills an admin's update moves", async () => {
    h.plan.data = { ...PLAN, skills: { moves: ['Updates the skill LinkedIn for this agent and for Content Creator.'] } }
    h.applyMock.mockResolvedValue({ job_id: 'j', to_version: '3.0.0' })
    renderModal()
    expect(screen.getByText('Skills')).toBeTruthy()
    expect(screen.getByText('Updates the skill LinkedIn for this agent and for Content Creator.')).toBeTruthy()
  })

  it("shows what leaves your own instructions when no earlier community text is known", () => {
    const OWN = [{ kind: 'removed', lines: ['# The desk', '', 'Be brief.'] },
                 { kind: 'same', lines: ['', 'Sign as the desk.'] }]
    h.plan.data = { ...PLAN, persona: { ...PERSONA, diff: [], own_diff: OWN } }
    renderModal()
    const piece = screen.getByTestId('update-persona')
    fireEvent.click(within(piece).getByRole('button', { name: SHOW_DIFF }))
    expect(screen.queryByTestId('persona-diff-community')).toBeNull()
    const own = screen.getByTestId('persona-diff-own')
    expect(within(own).getByText(OWN_INSTRUCTIONS)).toBeTruthy()
    expect(within(own).getByRole('group', { name: 'Removed' }).textContent).toBe('# The desk\n\nBe brief.')
    expect(within(own).getByRole('group', { name: 'Unchanged' }).textContent).toBe('\nSign as the desk.')
  })

  it("shows both parts' differences, each under its name", () => {
    h.plan.data = { ...PLAN, persona: { ...PERSONA, own_diff: [{ kind: 'removed', lines: ['# The desk'] }] } }
    renderModal()
    fireEvent.click(screen.getByRole('button', { name: SHOW_DIFF }))
    expect(screen.getByTestId('persona-diff-legend').textContent).toBe(DIFF_LEGEND)
    expect(within(screen.getByTestId('persona-diff-community')).getByText(COMMUNITY_TEXT)).toBeTruthy()
    expect(within(screen.getByTestId('persona-diff-own')).getByText(OWN_INSTRUCTIONS)).toBeTruthy()
  })

  it("draws the community's text alone for an agent whose file is the installed text", () => {
    h.plan.data = {
      ...PLAN,
      persona: { ...PERSONA, own_diff: [{ kind: 'removed', lines: ['# The desk', 'Be brief.'] }], own_unchanged: true },
    }
    renderModal()
    fireEvent.click(screen.getByRole('button', { name: SHOW_DIFF }))
    expect(screen.getByTestId('persona-diff-community')).toBeTruthy()
    expect(screen.queryByTestId('persona-diff-own')).toBeNull()
  })

  it('draws no persona line for an agent whose file is the installed text and whose text is the same', () => {
    h.plan.data = {
      ...PLAN, replaced: [], unchanged: 3,
      persona: { ...PERSONA, diff: [], own_diff: [{ kind: 'removed', lines: ['# The desk'] }], own_unchanged: true },
    }
    renderModal()
    expect(screen.queryByTestId('update-persona')).toBeNull()
    expect(screen.getByText('3 other parts are already up to date.')).toBeTruthy()
  })

  it("draws each block of the persona's difference whole", () => {
    const long = Array.from({ length: 60 }, (_, i) => `Line ${i}.`)
    h.plan.data = { ...PLAN, persona: { ...PERSONA, own_diff: [{ kind: 'removed', lines: long }] } }
    renderModal()
    fireEvent.click(screen.getByRole('button', { name: SHOW_DIFF }))
    const blocks = Array.from(screen.getByTestId('update-persona').querySelectorAll('pre'))
    expect(blocks.length).toBeGreaterThan(1)
    for (const block of blocks) expect(block.className).not.toMatch(/max-h-|overflow-y-auto/)
  })

  it("scrolls the changes in their own named region, the dialog's top and buttons outside it", () => {
    h.plan.data = { ...PLAN, persona: PERSONA }
    renderModal()
    fireEvent.click(screen.getByRole('button', { name: SHOW_DIFF }))
    const region = screen.getByRole('region', { name: CHANGES_REGION })
    expect(region.tabIndex).toBe(0)
    expect(region.className).toMatch(/overflow-y-auto/)
    expect(region.className).toMatch(/max-h-\[\d+d?vh\]/)
    expect(region.className).not.toMatch(/max-h-\[\d+px\]|max-h-\d/)
    expect(region.contains(screen.getByTestId('update-submit'))).toBe(false)
    expect(region.contains(screen.getByTestId('persona-diff-legend'))).toBe(false)
    expect(region.contains(screen.getByTestId('persona-diff-community'))).toBe(true)
  })

  it('opens and closes the changes from the one button above them', () => {
    h.plan.data = { ...PLAN, persona: PERSONA }
    renderModal()
    const top = screen.getByRole('button', { name: SHOW_DIFF })
    expect(top.getAttribute('aria-expanded')).toBe('false')
    fireEvent.click(top)
    expect(top.textContent).toBe(HIDE_DIFF)
    expect(top.getAttribute('aria-expanded')).toBe('true')
    const region = screen.getByRole('region', { name: CHANGES_REGION })
    expect(within(region).queryAllByRole('button')).toHaveLength(0)
    expect(screen.getAllByRole('button', { name: HIDE_DIFF })).toHaveLength(1)
    fireEvent.click(top)
    expect(screen.queryByRole('region', { name: CHANGES_REGION })).toBeNull()
    expect(top.textContent).toBe(SHOW_DIFF)
  })

  it('says only the version for an agent with no install record', () => {
    h.plan.data = { ...PLAN, has_baseline: false, persona: { ...PERSONA, diff: [], own_diff: [] } }
    renderModal()
    expect(screen.getByText('Personal Assistant').closest('p')?.textContent).toBe('Personal Assistant 2.0.0 → 3.0.0')
  })

  it('reads the persona row again after an update', async () => {
    const qc = new QueryClient()
    const invalidate = vi.spyOn(qc, 'invalidateQueries')
    h.applyMock.mockResolvedValue({ job_id: 'j', to_version: '3.0.0' })
    h.status.data = { running: false, status: 'done', report: { ...PLAN } }
    renderModal(qc)
    fireEvent.click(screen.getByTestId('update-submit'))
    await screen.findByTestId('update-report')
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['agent-persona', 'pa'] })
  })

  it('draws no persona piece when there is no difference to show', async () => {
    h.plan.data = { ...PLAN, persona: { ...PERSONA, diff: [], own_diff: [] } }
    h.applyMock.mockResolvedValue({ job_id: 'j', to_version: '3.0.0' })
    renderModal()
    expect(screen.queryByTestId('update-persona')).toBeNull()
    // The apply still names the persona the plan showed.
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(h.applyMock).toHaveBeenCalled())
    expect(h.applyMock.mock.calls[0][0]).toMatchObject({ persona_sha256: 'sha-shown' })
  })

  it('looks again when the catalog changed since the plan', async () => {
    h.plan.data = { ...PLAN, persona: PERSONA }
    h.plan.refetch.mockReset()
    h.applyMock.mockRejectedValue(new Error(CATALOG_CHANGED))
    renderModal()
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(screen.getByText(CATALOG_CHANGED)).toBeTruthy())
    fireEvent.click(screen.getByTestId('update-look-again'))
    expect(h.plan.refetch).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(CATALOG_CHANGED)).toBeNull()
  })

  it('looks again when the version could not be checked at the press', async () => {
    h.plan.refetch.mockReset()
    h.applyMock.mockRejectedValue(new Error(SCOPE_CHANGED))
    renderModal()
    fireEvent.click(screen.getByTestId('update-submit'))
    await waitFor(() => expect(screen.getByText(SCOPE_CHANGED)).toBeTruthy())
    fireEvent.click(screen.getByTestId('update-look-again'))
    expect(h.plan.refetch).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(SCOPE_CHANGED)).toBeNull()
  })

  it('names the files you changed under Not updated, because you changed them:', async () => {
    h.applyMock.mockResolvedValue({ job_id: 'j', to_version: '3.0.0' })
    renderModal()
    expect(within(screen.getByTestId('kept-changed')).getByText(NOT_UPDATED)).toBeTruthy()
    expect(within(screen.getByTestId('kept-changed')).getByRole('listitem').textContent).toBe('context/notes.md')
    h.status.data = { running: false, status: 'done', report: { ...PLAN } }
    fireEvent.click(screen.getByTestId('update-submit'))
    const report = await screen.findByTestId('update-report')
    expect(within(report).getByText(NOT_UPDATED)).toBeTruthy()
    expect(within(report).getByRole('button', { name: 'Update this file' })).toBeTruthy()
  })
})

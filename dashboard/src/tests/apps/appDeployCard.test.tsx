import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import { SECRETS_REASON, type DeployStatus, type PinnedApp } from '@/api/apps'

// The card reads the deploy status and posts the decision; both go to the
// proxy through apiFetch — stubbed here.
const calls = vi.hoisted(() => [] as { path: string; method: string; body?: string }[])
const statusStub = vi.hoisted(() => ({ current: null as DeployStatus | null }))
// The app's row as the proxy answers it now (`GET /v1/apps/app-1`).
const appStub = vi.hoisted(() => ({ current: {} as Record<string, unknown> }))
vi.mock('@/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  apiFetch: vi.fn(async (path: string, init?: RequestInit) => {
    calls.push({ path, method: init?.method || 'GET', body: typeof init?.body === 'string' ? init.body : undefined })
    if (path.endsWith('/deploy/status')) {
      return new Response(JSON.stringify(statusStub.current), { status: 200 })
    }
    if (path === '/v1/apps/app-1') return new Response(JSON.stringify(appStub.current), { status: 200 })
    return new Response('{}', { status: 200 })
  }),
}))

import AppDeployCard from '@/components/apps/AppDeployCard'
import AppMenu from '@/components/apps/AppMenu'
import DialogsHost from '@/components/ui/DialogsHost'
import { removeAllWords } from '@/components/apps/appMediaAsk'
import { appNeedsApproval } from '@/components/apps/AppApprovalCard.helpers'


function mkApp(over: Partial<PinnedApp> = {}): PinnedApp {
  return {
    id: 'app-1', slug: 'kanban', title: 'Kanban', scope: 'shared', position: 0,
    rel_path: 'workspace/apps/kanban', updated_at: 't', kind: 'folder',
    actions: [{ id: 'me', label: 'Who am I', type: 'platform', method: 'viewer.me' }],
    actions_sig: 'sig', actions_approved: false, approval_stale: false,
    can_approve: true, can_manage: true, hidden_for_me: false,
    deploy_state: 'pending', pending_release: 2, release: 1, release_sha: 'abc',
    ...over,
  }
}

function renderIn(ui: React.ReactElement) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}><MemoryRouter>{ui}</MemoryRouter></QueryClientProvider>,
  )
}

describe('AppDeployCard', () => {
  it('names the pending release, what it changes and the manifest, and approves in one click', async () => {
    calls.length = 0
    statusStub.current = {
      deploy_state: 'pending', release: 1, pending_release: 2, manifest_approved: false,
      deploy_requires_approval: false, deploying: false, server: 'up', error: '', retry_after: 0,
      changes: { added: ['server/index.ts'], changed: ['client/index.html', 'app.json'], removed: [] },
    }
    renderIn(<AppDeployCard app={mkApp()} agent="dev" />)
    expect(screen.getByTestId('app-deploy-card').textContent).toContain('Release 2 of “Kanban” is waiting for approval')
    expect(screen.getByTestId('app-deploy-card').textContent).toContain('Viewers keep release 1')
    // The plain list opens with the counts; the names and the groups sit
    // behind Details.
    await waitFor(() => expect(screen.getByTestId('deploy-changes').textContent).toBe('Adds 1 file and changes 2'))
    expect(screen.getByTestId('summary-data').textContent).toBe('Uses the platform for who you are')
    expect(screen.queryByTestId('deploy-files')).toBeNull()
    expect(screen.queryByText('Who am I')).toBeNull()
    fireEvent.click(screen.getByTestId('details-toggle'))
    expect(screen.getByText(/2 changed/).parentElement?.textContent).toContain('client/index.html')
    expect(screen.getByText('Who am I')).toBeTruthy()
    expect(screen.getByText(/What the app may do changed/)).toBeTruthy()
    fireEvent.click(screen.getByText('Approve and go live'))
    await waitFor(() => expect(calls.some((c) => c.path === '/v1/apps/app-1/deploy/approve' && c.method === 'POST')).toBe(true))
    // The click names what the card showed: a deploy that replaced the
    // waiting copy since is refused instead of approved unseen.
    const sent = calls.find((c) => c.path === '/v1/apps/app-1/deploy/approve')
    expect(JSON.parse(sent?.body || '{}')).toEqual({ release: 2, sig: 'sig' })
  })

  it('rejects, and says who decides when the viewer may not', async () => {
    calls.length = 0
    statusStub.current = {
      deploy_state: 'pending', release: 0, pending_release: 1, manifest_approved: true,
      deploy_requires_approval: true, deploying: false, server: 'stopped', error: '', retry_after: 0,
      changes: { added: ['app.json'], changed: [], removed: [] },
    }
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, release: 0, pending_release: 1 })} agent="dev" />)
    expect(screen.getByTestId('app-deploy-card').textContent).toContain('The app is not live until then')
    await waitFor(() => expect(screen.getByText(/Deploys of this app always wait/)).toBeTruthy())
    fireEvent.click(screen.getByText('Reject'))
    await waitFor(() => expect(calls.some((c) => c.path === '/v1/apps/app-1/deploy/reject')).toBe(true))
    const { container } = renderIn(<AppDeployCard app={mkApp({ can_manage: false })} agent="dev" />)
    expect(container.textContent).toContain('An editor of this agent decides.')
    expect(container.querySelector('button')?.textContent).not.toContain('Approve')
  })

  it('leaves each release of an app that shows outside people your folders to a manager', async () => {
    statusStub.current = {
      deploy_state: 'pending', release: 1, pending_release: 2, manifest_approved: true,
      deploy_requires_approval: false, deploying: false, server: 'up', error: '', retry_after: 0,
      changes: { added: [], changed: ['client/index.html'], removed: [] },
    }
    const external = { reach: { routes: [], state: [] }, links: [], challenge: [], session_days: 30, manager_approves: true }
    const editor = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, external, can_approve: false })} agent="dev" />)
    await waitFor(() => expect(editor.container.textContent).toContain(
      'A manager of this agent approves each release. This app can show files from your workspace or knowledge to people outside OtoDock.'))
    // The editor approves nothing, and still rejects: only the approval is a manager's.
    expect(screen.getByTestId('deploy-manager-approves').textContent).toBe(
      'A manager of this agent approves this release. The app can show files from your workspace or knowledge to people outside OtoDock.')
    expect(screen.queryByText('Approve and go live')).toBeNull()
    expect(screen.getByText('Reject')).toBeTruthy()
    editor.unmount()
    // A release waiting for a secret: the editor still sets it.
    statusStub.current = { ...statusStub.current, waiting: 'STRIPE_SECRET_KEY has no value' }
    const waiting = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, external, can_approve: false })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-set-secrets')).toBeTruthy())
    waiting.unmount()
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, external })} agent="dev" />)
    expect(screen.getByText('Approve and go live')).toBeTruthy()
  })

  it('says that approving also turns approval off when the release lowers the switch', async () => {
    statusStub.current = {
      deploy_state: 'pending', release: 1, pending_release: 2, manifest_approved: true,
      deploy_requires_approval: true, deploying: false, server: 'up', error: '', retry_after: 0,
      changes: { added: [], changed: ['app.json'], removed: [] }, lowers_approval: true,
    }
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-lowers-approval').textContent)
      .toContain('Approving this release also turns off approval'))
    expect(screen.queryByText(/always wait for a person/)).toBeNull()
    // Without the flag (or on an older proxy) the card reads as before.
    statusStub.current = { ...statusStub.current, lowers_approval: false }
    const { container } = renderIn(<AppDeployCard app={mkApp({ actions_approved: true })} agent="dev" />)
    await waitFor(() => expect(container.textContent).toContain('always wait for a person'))
    expect(container.querySelector('[data-testid="deploy-lowers-approval"]')).toBeNull()
  })

  it('tells an editor a manager approves a release that turns approval off, with no approve button', async () => {
    statusStub.current = {
      deploy_state: 'pending', release: 1, pending_release: 2, manifest_approved: true,
      deploy_requires_approval: true, deploying: false, server: 'up', error: '', retry_after: 0,
      changes: { added: [], changed: ['app.json'], removed: [] }, lowers_approval: true,
    }
    const { unmount } = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, can_approve: false })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-lowers-approval').textContent).toBe(
      'A manager of this agent needs to approve this release.'))
    expect(screen.queryByText('Approve and go live')).toBeNull()
    expect(screen.getByText('Reject')).toBeTruthy()
    unmount()
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, can_approve: false, scope: 'personal' })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-lowers-approval').textContent).toBe(
      'The owner of this app needs to approve this release.'))
  })

  it('tells an editor a manager approves a release that brings the app’s secrets, with no approve button', async () => {
    statusStub.current = {
      deploy_state: 'pending', release: 1, pending_release: 2, manifest_approved: true,
      deploy_requires_approval: true, deploying: false, server: 'up', error: '', retry_after: 0,
      changes: { added: [], changed: ['server/index.ts'], removed: [] },
      server_changed: ['server/index.ts'], brings_secrets: true,
    }
    const editor = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, can_approve: false })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-keys-manager').textContent).toBe(
      'This app holds secrets, so a manager of this agent approves this release.'))
    expect(screen.queryByText('Approve and go live')).toBeNull()
    expect(screen.getByText('Reject')).toBeTruthy()
    editor.unmount()
    const { container } = renderIn(<AppDeployCard app={mkApp({ actions_approved: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByText('Approve and go live')).toBeTruthy())
    expect(container.querySelector('[data-testid="deploy-keys-manager"]')).toBeNull()
      const personal = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, can_approve: false, scope: 'personal' })} agent="dev" />)
    await waitFor(() => expect(personal.getByTestId('deploy-keys-manager').textContent).toBe(
      'This app holds secrets, so its owner approves this release.'))
  })

  it('says a held release came from the source, and never claims the app always waits', async () => {
    statusStub.current = {
      deploy_state: 'pending', release: 1, pending_release: 2, manifest_approved: true,
      deploy_requires_approval: false, deploying: false, server: 'up', error: '', retry_after: 0,
      changes: { added: [], changed: ['client/index.html'], removed: [] },
    }
    const follows = {
      agent: 'head', agent_name: 'Head Office', slug: 'board', release: 1, exists: true,
      held_release: 2, can_take: true, update: null,
    }
    const { container } = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, follows })} agent="dev" />)
    await waitFor(() => expect(container.textContent)
      .toContain('This release came from Head Office’s app, so it waits for a person here.'))
    expect(container.textContent).not.toContain('always wait for a person')
    // A release held for another reason the card cannot name reads plainly.
    const other = renderIn(<AppDeployCard app={mkApp({ actions_approved: true })} agent="dev" />)
    await waitFor(() => expect(other.container.textContent)
      .toContain('This release waits for a person before it goes live.'))
    expect(other.container.textContent).not.toContain('always wait for a person')
  })

  it('takes the approval card\'s slot while a release is pending', () => {
    expect(appNeedsApproval(mkApp())).toBe(false)
    expect(appNeedsApproval(mkApp({ deploy_state: 'idle' }))).toBe(true)
  })

  // Secrets: a required secret without a value parks the release
  // even when the manifest is approved — the card says which, keeps Approve
  // off, lists the secrets with their set flags and opens the settings.
  it('waits for a secret: says which, keeps Approve off and offers the settings', async () => {
    calls.length = 0
    statusStub.current = {
      deploy_state: 'pending', release: 0, pending_release: 1, manifest_approved: true,
      deploy_requires_approval: false, deploying: false, server: 'stopped', error: '', retry_after: 0,
      changes: { added: ['app.json'], changed: [], removed: [] },
      waiting: 'STRIPE_SECRET_KEY is not set',
      secrets: [
        { name: 'STRIPE_SECRET_KEY', required: true, set: false, declared: true,
          sends_to: { host: 'api.example.test', header: 'Authorization' } },
        { name: 'SMTP_PASSWORD', required: false, set: true, declared: true, env: true },
      ],
    }
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, release: 0, pending_release: 1, egress: ['api.example.test'] })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-waiting')).toBeTruthy())
    expect(screen.getByTestId('deploy-waiting').textContent).toContain('Waiting for a secret: STRIPE_SECRET_KEY is not set')
    expect(screen.getByText(/What the app may do is approved\. A secret it needs has no value yet\./)).toBeTruthy()
    const approve = screen.getByText('Approve and go live') as HTMLButtonElement
    expect(approve.disabled).toBe(true)
    // An approved manifest is not said again: the secrets line alone, then
    // the Secrets group behind Details.
    expect(screen.getByTestId('summary-secrets').textContent).toBe('Needs the secrets STRIPE_SECRET_KEY, not set and SMTP_PASSWORD, setSet')
    expect(screen.queryByTestId('summary-data')).toBeNull()
    fireEvent.click(screen.getByTestId('details-toggle'))
    const lines = screen.getAllByTestId('secret-line').map((n) => n.textContent || '')
    expect(lines[0]).toContain('Needs the secret STRIPE_SECRET_KEY')
    expect(lines[0]).toContain('Not set, required')
    expect(lines[1]).toContain('SMTP_PASSWORD')
    expect(screen.queryByTestId('manifest-blocks')).toBeNull()
    fireEvent.click(screen.getByTestId('deploy-set-secrets'))
    expect(screen.getByTestId('app-settings-panel')).toBeTruthy()
    expect(calls.some((c) => c.path === '/v1/apps/app-1/secrets')).toBe(true)
  })

  it('uses the approval card\'s shell: pinned header and footer, a scrolling body', async () => {
    statusStub.current = {
      deploy_state: 'pending', release: 1, pending_release: 2, manifest_approved: false,
      deploy_requires_approval: false, deploying: false, server: 'up', error: '', retry_after: 0,
      changes: { added: [], changed: ['app.json'], removed: [] },
    }
    const many = Array.from({ length: 7 }, (_, i) => ({
      id: `b${i}`, label: `Button ${i}`, type: 'send_prompt' as const, prompt: `p${i}`,
    }))
    renderIn(<AppDeployCard app={mkApp({ actions: many })} agent="dev" />)
    const card = screen.getByTestId('app-deploy-card')
    expect(card.className).toContain('min-h-0')
    expect(card.className).toContain('flex-col')
    expect(screen.getByTestId('app-card-body').className).toContain('overflow-y-auto')
    await waitFor(() => expect(screen.getByTestId('deploy-changes').textContent).toBe('Changes 1 file'))
    expect(screen.getByTestId('summary-buttons').textContent).toBe('7 buttons: Button 0, Button 1, Button 2, Button 3 and 3 more')
    const footer = screen.getByTestId('app-card-footer')
    expect(footer.contains(screen.getByText('Approve and go live'))).toBe(true)
    expect(footer.contains(screen.getByText('Reject'))).toBe(true)
    expect(footer.contains(screen.getByTestId('details-toggle'))).toBe(true)
    expect(footer.contains(screen.getByTestId('exact-manifest-toggle'))).toBe(true)
    fireEvent.click(screen.getByTestId('details-toggle'))
    expect(screen.getByTestId('app-card-body').contains(screen.getByTestId('manifest-blocks'))).toBe(true)
    expect(screen.getByText(/1 changed/).parentElement?.textContent).toContain('app.json')
  })

  // A release that brings a server the live one has not waits for a person
  // (releases.adds_server), and the card says why and what the app may do.
  const media = { id: 'm', label: 'Show', type: 'platform' as const, method: 'files.media' }
  const mediaFiles = { read: ['workspace/media'], write: [] as string[] }
  const serverStatus = (over: Partial<DeployStatus> = {}): DeployStatus => ({
    deploy_state: 'pending', release: 1, pending_release: 2, manifest_approved: true,
    deploy_requires_approval: false, deploying: false, server: 'static', error: '', retry_after: 0,
    changes: { added: ['server/index.ts'], changed: [], removed: [] }, adds_server: true, ...over,
  })

  it('says a release that adds a server waits, and keeps the media sentence under Details', async () => {
    statusStub.current = serverStatus()
    renderIn(<AppDeployCard app={mkApp({
      actions_approved: true, actions: [media], files: mediaFiles, has_server: false, pending_has_server: false,
    })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-adds-server').textContent)
      .toBe('Runs its own program on your OtoDock'))
    expect(screen.getByText('This release runs its own program on your OtoDock, so it needs approval.')).toBeTruthy()
    // The short list names the reach alone. The row said no server yet: the
    // Details sentence on the media follows the status's flag.
    expect(screen.queryByTestId('summary-data')).toBeNull()
    expect(screen.getByTestId('manifest-summary').textContent).not.toContain('pictures')
    fireEvent.click(screen.getByTestId('details-toggle'))
    expect(screen.getByTestId('media-server-line').textContent)
      .toBe('While the app is open, its program can get the videos, audio and pictures it shows you.')
    expect(screen.getByTestId('exact-manifest-toggle')).toBeTruthy()
  })

  it('names no server for a release that brings none, as before', async () => {
    statusStub.current = serverStatus({ adds_server: false, changes: { added: [], changed: ['client/index.html'], removed: [] } })
    const { container } = renderIn(<AppDeployCard app={mkApp({
      actions_approved: true, actions: [media], files: mediaFiles, has_server: false, pending_has_server: false,
    })} agent="dev" />)
    await waitFor(() => expect(container.textContent).toContain('This release waits for a person before it goes live.'))
    expect(container.querySelector('[data-testid="deploy-adds-server"]')).toBeNull()
    expect(container.textContent).not.toContain('pictures')
    expect(container.querySelector('[data-testid="summary-data"]')).toBeNull()
  })

  it('names the program files a release changes in an app that holds secrets, and says why it waits', async () => {
    statusStub.current = serverStatus({
      adds_server: false, release: 2, pending_release: 3,
      changes: { added: [], changed: ['server/a.ts', 'server/b.ts', 'server/c.ts', 'server/d.ts'], removed: [] },
      server_changed: ['server/a.ts', 'server/b.ts', 'server/c.ts', 'server/d.ts'],
    })
    const { container } = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, has_server: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-server-changed').textContent)
      .toBe('Changes its own program: server/a.ts, server/b.ts, server/c.ts and 1 more'))
    expect(container.textContent).toContain('This release changes the program of an app that holds secrets, so it needs approval.')
    expect(container.querySelector('[data-testid="deploy-adds-server"]')).toBeNull()
  })

  it('names the whole program of a release that gives secrets to an app whose live release held none', async () => {
    const program = ['lib/a.ts', 'lib/b.ts', 'lib/c.ts', 'lib/d.ts', 'lib/e.ts', 'server/index.ts']
    statusStub.current = serverStatus({
      adds_server: false, release: 2, pending_release: 3, brings_secrets: true, secrets_reason: SECRETS_REASON.GIVEN,
      changes: { added: [], changed: ['app.json'], removed: [] }, server_changed: program, manifest_approved: false,
    })
    const { container } = renderIn(<AppDeployCard app={mkApp({ actions_approved: false, has_server: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-server-changed').textContent)
      .toBe('Its whole program: lib/a.ts, lib/b.ts, lib/c.ts and 3 more'))
    // Its app.json changed too: the secrets are the reason the header gives.
    expect(container.textContent).toContain('This release gives secrets to an app whose live release holds none, so it needs approval.')
    expect(container.textContent).not.toContain('What the app may do changed with this release')
    expect(screen.getByTestId('deploy-changes').textContent).toBe('Changes 1 file')
    expect(container.textContent).not.toContain('This release changes the program of an app that holds secrets')
  })

  it('says why a release that changes only how its secrets reach the program waits, and shows them', async () => {
    statusStub.current = serverStatus({
      adds_server: false, release: 2, pending_release: 3, brings_secrets: true, secrets_reason: SECRETS_REASON.DECLARED,
      changes: { added: [], changed: ['app.json'], removed: [] },
    })
    const { container } = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, has_server: true })} agent="dev" />)
    await waitFor(() => expect(container.textContent)
      .toContain('This release changes how the app’s secrets reach its program, so it needs approval.'))
    expect(screen.getByTestId('exact-manifest-toggle')).toBeTruthy()
  })

  it('says when the live release names what today\'s rules refuse', async () => {
    statusStub.current = serverStatus({ adds_server: false, live_dropped: ['the secret NODE_ENV', 'the hook old'] })
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, has_server: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-live-copy').textContent).toBe(
      'Today’s rules leave the secret NODE_ENV and the hook old out of the live release’s app.json, so the app runs without them. Ask the agent to take them out of app.json and deploy the app again.'))
  })

  it('names the changed secrets first when the release changes what the app may do too', async () => {
    statusStub.current = serverStatus({
      adds_server: false, release: 2, pending_release: 3, brings_secrets: true, secrets_reason: SECRETS_REASON.DECLARED,
      changes: { added: [], changed: ['app.json'], removed: [] }, manifest_approved: false,
    })
    const { container } = renderIn(<AppDeployCard app={mkApp({ actions_approved: false, has_server: true })} agent="dev" />)
    await waitFor(() => expect(container.textContent)
      .toContain('This release changes how the app’s secrets reach its program, so it needs approval.'))
    expect(container.textContent).not.toContain('What the app may do changed with this release')
  })

  it('shows the words each task gets, and says when a task keeps its own', async () => {
    statusStub.current = serverStatus({ adds_server: false })
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, has_server: true,
      follows: { agent: 'head', agent_name: 'Head', slug: 'b', release: 1, exists: true, can_take: true, update: null,
        pending_prompts: [
          { name: 'Weekly report', old: 'write it', new: 'write it twice' },
          { name: 'Daily note', old: 'my words', new: 'their words', kept: 'Your change to the task Daily note is kept.' },
        ] } })} agent="dev" />)
    await waitFor(() => expect(screen.getAllByTestId('deploy-task-prompt')).toHaveLength(2))
    const [weekly, daily] = screen.getAllByTestId('deploy-task-prompt')
    expect(weekly.querySelector('summary')?.textContent).toBe('This release changes the prompt of the task Weekly report. Show the words.')
    expect(weekly.querySelector('details')?.hasAttribute('open')).toBe(false)
    expect(screen.getByTestId('deploy-task-prompt-old').textContent).toBe('write it')
    expect(screen.getByTestId('deploy-task-prompt-new').textContent).toBe('write it twice')
    expect(daily.textContent).toBe('Your change to the task Daily note is kept.')
  })

  it('names the copy that sent the waiting release back', async () => {
    statusStub.current = serverStatus({ adds_server: false, sent_back: { agent: 'ops', agent_name: 'Ops Desk' } })
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, has_server: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-sent-back').textContent)
      .toBe('A copy in Ops Desk sent this release back.'))
  })

  it('names every changed file under Details, and counts what it leaves out', async () => {
    const changed = Array.from({ length: 45 }, (_, k) => `server/f${k}.ts`)
    statusStub.current = serverStatus({ adds_server: false, changes: { added: [], changed, removed: [] } })
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, has_server: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('details-toggle')).toBeTruthy())
    fireEvent.click(screen.getByTestId('details-toggle'))
    const line = screen.getByTestId('deploy-files').textContent || ''
    expect(line).toContain('server/f39.ts')
    expect(line).not.toContain('server/f40.ts')
    expect(line).toContain('and 5 more')
  })

  it('tells an editor a manager sets a missing key, and offers no Set', async () => {
    statusStub.current = serverStatus({ adds_server: false, waiting: 'API_KEY is not set' })
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, can_set_secrets: false })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-waiting').textContent)
      .toBe('Waiting for a secret: API_KEY is not set. A manager of this agent sets this app’s keys.'))
    expect(screen.queryByTestId('deploy-set-secrets')).toBeNull()
  })

  it('keeps the reason a changed manifest or a source gives, and adds the server line beside it', async () => {
    statusStub.current = serverStatus({ manifest_approved: false })
    const changed = renderIn(<AppDeployCard app={mkApp({ actions: [media], files: mediaFiles })} agent="dev" />)
    await waitFor(() => expect(changed.container.querySelector('[data-testid="deploy-adds-server"]')).not.toBeNull())
    expect(changed.container.textContent).toContain('What the app may do changed with this release')
    expect(changed.container.textContent).not.toContain('This release runs its own program on your OtoDock')
    statusStub.current = serverStatus()
    const follows = {
      agent: 'head', agent_name: 'Head Office', slug: 'board', release: 1, exists: true,
      held_release: 2, can_take: true, update: null,
    }
    const held = renderIn(<AppDeployCard app={mkApp({ actions_approved: true, follows })} agent="dev" />)
    await waitFor(() => expect(held.container.querySelector('[data-testid="deploy-adds-server"]')).not.toBeNull())
    expect(held.container.textContent).toContain('This release came from Head Office’s app, so it waits for a person here.')
  })

  it('says the approval setting before the server, and keeps the server line', async () => {
    statusStub.current = serverStatus({ deploy_requires_approval: true })
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, actions: [media], files: mediaFiles })} agent="dev" />)
    // The status first: before it loads the card assumes the setting is on.
    await waitFor(() => expect(screen.getByTestId('deploy-adds-server').textContent)
      .toBe('Runs its own program on your OtoDock'))
    expect(screen.getByText('Deploys of this app always wait for a person.')).toBeTruthy()
    expect(screen.queryByText('This release runs its own program on your OtoDock, so it needs approval.')).toBeNull()
  })

  it('names the waiting copy by its tree when it approves', async () => {
    calls.length = 0
    statusStub.current = serverStatus({ pending_sha: 'tree-2' })
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-adds-server')).toBeTruthy())
    fireEvent.click(screen.getByText('Approve and go live'))
    await waitFor(() => expect(calls.some((c) => c.path === '/v1/apps/app-1/deploy/approve')).toBe(true))
    const sent = calls.find((c) => c.path === '/v1/apps/app-1/deploy/approve')
    expect(JSON.parse(sent?.body || '{}')).toEqual({ release: 2, sig: 'sig', sha: 'tree-2' })
  })

  it('says only the server for an app with nothing to approve', async () => {
    statusStub.current = serverStatus()
    renderIn(<AppDeployCard app={mkApp({ actions_approved: true, actions: [], manifest_empty: true })} agent="dev" />)
    await waitFor(() => expect(screen.getByTestId('deploy-adds-server')).toBeTruthy())
    const items = Array.from(screen.getByTestId('manifest-summary').querySelectorAll('li')).map((n) => n.textContent)
    expect(items).toEqual(['Adds 1 file', 'Runs its own program on your OtoDock'])
    expect(screen.queryByTestId('exact-manifest-toggle')).toBeNull()
  })
})

describe('AppMenu — folder entries', () => {
  const open = () => fireEvent.click(screen.getByLabelText('Options for Kanban'))

  it('offers Logs, the working-copy toggle and Delete to whoever may manage a folder app', () => {
    const onLogs = vi.fn()
    const onTogglePreview = vi.fn()
    const onDelete = vi.fn()
    const onSettings = vi.fn()
    renderIn(<AppMenu app={mkApp({ preview_sha: 'pre' })} onLogs={onLogs} onSettings={onSettings} onTogglePreview={onTogglePreview} onDelete={onDelete} />)
    open()
    fireEvent.click(screen.getByText('Logs'))
    expect(onLogs).toHaveBeenCalled()
    open()
    fireEvent.click(screen.getByText('Settings'))
    expect(onSettings).toHaveBeenCalled()
    open()
    fireEvent.click(screen.getByText('View the working copy'))
    expect(onTogglePreview).toHaveBeenCalled()
    open()
    fireEvent.click(screen.getByText('Delete app and its data'))
    expect(onDelete).toHaveBeenCalled()
  })

  it('offers a manager Remove all media with no release waiting, says what goes, then removes it', async () => {
    const external = { reach: null, links: [], challenge: [], session_days: 30, media_from: [], media_damaged: true,
                       media_count: 0, media_size: 0, may_clear_media: true }
    appStub.current = mkApp({ deploy_state: 'idle', pending_release: 0, external }) as unknown as Record<string, unknown>
    renderIn(<><AppMenu app={mkApp({ deploy_state: 'idle', pending_release: 0, external })} /><DialogsHost /></>)
    open()
    fireEvent.click(screen.getByTestId('menu-remove-media'))
    expect(await screen.findByText('Remove all of Kanban’s media?')).toBeTruthy()
    expect(screen.getByText('Its media cannot be read. All its files are removed from the app, and people with a link can no longer see them.')).toBeTruthy()
    const yes = screen.getByRole('button', { name: 'Remove all' })
    fireEvent.pointerDown(yes)
    fireEvent.click(yes, { detail: 1 })
    await waitFor(() => expect(calls.some((c) => c.path === '/v1/apps/app-1/media/clear' && c.method === 'POST')).toBe(true))
    expect(removeAllWords(mkApp({ external: { ...external, media_damaged: false, media_count: 2, media_size: 3 * 1024 * 1024 } })))
      .toBe('2 files (3.0 MB) are removed from the app. People with a link can no longer see them.')
    expect(removeAllWords(mkApp({ external: { ...external, media_damaged: false, media_count: 1, media_size: 200 * 1024 * 1024 } })))
      .toBe('1 file (200.0 MB) is removed from the app. People with a link can no longer see it.')
  })

  it('names what the app holds when the question opens, not what the card last read', async () => {
    const read = { reach: null, links: [], challenge: [], session_days: 30, media_from: ['workspace/films'],
                   media_damaged: false, media_count: 1, media_size: 200 * 1024 * 1024, may_clear_media: true }
    appStub.current = mkApp({ deploy_state: 'idle', pending_release: 0,
                              external: { ...read, media_count: 2, media_size: 300 * 1024 * 1024 } }) as unknown as Record<string, unknown>
    renderIn(<><AppMenu app={mkApp({ deploy_state: 'idle', pending_release: 0, external: read })} /><DialogsHost /></>)
    open()
    fireEvent.click(screen.getByTestId('menu-remove-media'))
    expect(await screen.findByText('2 files (300.0 MB) are removed from the app. People with a link can no longer see them.')).toBeTruthy()
  })

  it('offers no Remove all media to whoever may not take it', () => {
    const external = { reach: null, links: [], challenge: [], session_days: 30, media_from: ['workspace/films'],
                       media_damaged: false, media_count: 1, media_size: 5, may_clear_media: false }
    renderIn(<AppMenu app={mkApp({ external })} />)
    open()
    expect(screen.queryByTestId('menu-remove-media')).toBeNull()
  })

  it('portals the panel out of its own subtree, where the chip strip\'s scroller cannot clip it', () => {
    const { container } = renderIn(<AppMenu app={mkApp()} onChip onLogs={() => {}} />)
    open()
    const panel = screen.getByRole('menu') as HTMLElement
    expect(container.contains(panel)).toBe(false)
    expect(panel.parentElement).toBe(document.body)
    expect(panel.style.position).toBe('fixed')
  })

  it('shows the toggle\'s other side while previewing and nothing of it without a preview copy', () => {
    renderIn(<AppMenu app={mkApp({ preview_sha: 'pre' })} onTogglePreview={() => {}} previewing />)
    open()
    expect(screen.getByText('View the live release')).toBeTruthy()
    const { queryByText } = renderIn(<AppMenu app={mkApp({ id: 'app-2', title: 'Plain', kind: 'file' })} onLogs={() => {}} onTogglePreview={() => {}} onDelete={() => {}} />)
    fireEvent.click(screen.getByLabelText('Options for Plain'))
    expect(queryByText('Logs')).toBeNull()
    expect(queryByText('Settings')).toBeNull()
    expect(queryByText('Delete app and its data')).toBeNull()
  })
})

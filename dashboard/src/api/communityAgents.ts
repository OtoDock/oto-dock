/**
 * Community agents catalog hooks.
 *
 * Mirrors `./community.ts` (which serves the MCPs catalog) — same React
 * Query patterns, just pointed at the new `/v1/community/agents*`
 * endpoints. Used by `CommunityAgentsBrowser` + `AgentInstallModal`.
 */

import type { DifferenceChunk } from '../components/ui/Difference'
import { keepPreviousData, useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { CATALOG_UNREAD } from './community'
import type { PinnedApp } from './apps'
import { useAuth } from '../contexts/AuthContext'
import { apiJson, apiResponse, raiseApiError } from '../lib/http/apiJson'
import { SET_INSTALL_STATUS, type SetInstallStatus } from '../lib/status/setInstall'

/** An install preview that could not be read and whose refusal says nothing. */
const PREVIEW_UNREAD = 'The catalog could not be read. Try again in a minute.'

export interface CommunityAgentRegistryEntry {
  slug: string
  display_name: string
  description: string
  /** What the agent does for a person, in one or two short sentences, and
   * up to six highlights, each an icon of the release set and a few words.
   * Absent on an older registry or a template that has none: the
   * description stands in. */
  summary?: string
  highlights?: TemplateHighlight[]
  long_description_url: string
  color: string
  version: string
  category: string
  tags: string[]
  author: string
  author_url: string | null
  license: string
  icon_url: string | null
  readme_url: string
  manifest_url: string
  /** `label`: the name a person reads, added by the proxy's list route. */
  required_mcps: { name: string; label?: string; min_version?: string | null; skills?: string[] }[]
  has_triggers: boolean
  has_tasks: boolean
  has_notifications: boolean
  has_setup: boolean
  has_context: boolean
  /** Since 1.7: the template ships folder
   * apps (shared, or one per member) and agent checks; absent on an
   * older registry. */
  has_apps?: boolean
  has_user_apps?: boolean
  has_checks?: boolean
  /** The apps the template brings, each with one line and a picture when
   * the catalog has one (served through the proxy). Absent on an older proxy. */
  apps?: { slug: string; title: string; visibility: 'agent' | 'user'; description?: string; picture_url?: string; has_server?: boolean }[]
  /** The checks the template ships, as the catalog lists them. */
  checks?: { name: string; description: string; mandatory?: boolean }[]
  platform_min_version: string | null
  deprecated: boolean
  deprecation_note: string | null
  // Augmented by the proxy:
  installed_as: string[]
  /** False when this OtoDock is older than `platform_min_version`: the card
   * says which version it needs. Absent on an older proxy. */
  platform_compat_ok?: boolean
  /** Since 1.7: each installed agent with its version and whether the
   * catalog is newer (the card's Update button). */
  installed?: InstalledRef[]
}

export interface TemplateHighlight {
  icon: string
  text: string
}

export interface InstalledRef {
  agent_slug: string
  version: string
  update_available: boolean
  /** False when the catalog's version needs a newer OtoDock: no Update
   * button then. Absent on an older proxy. */
  compat_ok?: boolean
}

/** What a template update did, or would do:
 * a piece still as installed is replaced, an edited one kept
 * with the new version stored beside it, a new one added. */
export interface TemplateUpdateKept {
  what: string
  reason: string
  path: string
  new_path: string
}

/** The persona's piece of an update plan: the new community text's hash,
 * which the apply sends back, and its difference with the community's text
 * before (empty when there is none to show). */
export interface TemplateUpdatePersona {
  version: string
  sha256: string
  /** The community's text, from the text the agent has to the new one. */
  diff: DifferenceChunk[]
  /** agent.md, from the file as it stands to what the update leaves in it. */
  own_diff?: DifferenceChunk[]
  /** agent.md is the text the agent was installed from, proven. */
  own_unchanged?: boolean
}

export interface TemplateUpdateReport {
  agent_slug?: string
  from_version?: string
  to_version?: string
  replaced: string[]
  added: string[]
  kept: TemplateUpdateKept[]
  unchanged: number
  pending_apps: string[]
  offered_checks: string[]
  members?: Record<string, number>
  mcps?: { ready?: string[]; requested?: string[]; new?: string[] }
  /** Skill packages: what an admin's update moves (one sentence each, with
   *  the other agents that use it), and what the update moved. */
  skills?: { moves?: string[]; moved?: string[] }
  ignored_fields?: string[]
  notes?: string[]
  /** The tasks whose model choice this agent cannot run, each a sentence
   * (they run on the agent's default model and engine). */
  task_pins_dropped?: string[]
  persona?: TemplateUpdatePersona
}

/** The heading over the tasks whose model or mode the agent cannot run. */
export const TASK_PINS_HEADING = 'Task choices left out'
/** The update's skill packages: what an admin's update will move, and what it moved. */
export const SKILLS_HEADING = 'Skills'
export const SKILLS_UPDATED = 'Skills updated'

/** An install's or an update's dropped task pins as sentences to show; an
 * older proxy sends none. */
export function taskPinNotes(from: { task_pins_dropped?: string[] } | null | undefined): string[] {
  return (from?.task_pins_dropped ?? [])
    .filter(n => typeof n === 'string' && n !== '')
    .map(n => n.charAt(0).toUpperCase() + n.slice(1))
}

export interface TemplateUpdatePlan extends TemplateUpdateReport {
  template_slug: string
  display_name: string
  apps: (PreviewApp & { change: 'new' | 'changed' | 'same' })[]
  checks: (PreviewCheck & { change: 'new' | 'changed' | 'same' })[]
  consent_scope: 'everyone' | 'own'
  has_baseline: boolean
}

export interface TemplateUpdateStatus {
  running: boolean
  id?: string
  status?: 'running' | 'done' | 'failed'
  to_version?: string
  report?: TemplateUpdateReport | null
  error?: string
}

/** One app a template ships, as the install dialog shows it: the approval
 * card's row shape over the raw manifest, the tasks its buttons run, and
 * the signature the consent carries. `owner_approval`: each member
 * approves their own copy whoever installs. */
export interface PreviewApp {
  slug: string
  title: string
  visibility: 'agent' | 'user'
  sig: string
  owner_approval: boolean
  row: PinnedApp
  /** The app brings a server: a new app with one, or one whose installed
   * version had none. The dialog says so beside what the app may do. */
  adds_server?: boolean
  blueprint_tasks: { slug: string; description: string; prompt: string }[]
  // The triggers the seed creates with each copy (one per member for a
  // personal app, the agent's for a shared one), aimed at its handlers.
  blueprint_triggers?: { slug: string; handler: string; description: string }[]
  /** The guide the app brings for the agent, its author's words ('' when
   *  none). Absent on an older proxy. */
  guide?: string
}

/** One check a template ships: what consenting to it lets run. */
export interface PreviewCheck {
  name: string
  description: string
  mandatory: boolean
  applies: string[]
  script: string
  sig: string
  words: string
}

export interface CommunityAgentsResponse {
  registry_version: string
  updated_at: string
  platform_min_version: string | null
  fetched_from: string
  agents: CommunityAgentRegistryEntry[]
}

export interface CommunityAgentDetail {
  entry: CommunityAgentRegistryEntry
  manifest: Record<string, unknown> | null
  readme: string | null
}

/** The offer the install dialog makes when the template belongs to a set
 * whose other members the person holds as standalone agents
 * (the proxy's department_set_installer). */
export interface SetOffer {
  slug: string
  name: string
  level: string
  members: { template: string; agent_slug: string; display_name: string; level: string }[]
  existing: { id: string; name: string; version: string; members: string[] }[]
}

export interface InstallPreview {
  template_slug: string
  target_slug: string
  slug_available: boolean
  suggested_slug: string | null
  required_mcps: {
    name: string
    /** The name a person reads: the installed MCP's, else the community list's. */
    label: string
    /** Every agent has it: the dialogs list it after the agent's own tools. */
    core: boolean
    installed: boolean
    request_type: 'install' | 'access' | null
    blocked: boolean
    /** False for an admin's install from the community list: the install adds it. */
    needs_request: boolean
    reason: string
    /** A tool not installed here whose community list OtoDock refused, or
     *  found older than one it has seen: that list's own sentence. Absent on
     *  an older proxy. */
    catalog_refused?: string | null
  }[]
  will_create_tasks_agent_scope: number
  platform_compat_ok: boolean
  /** Since 1.7: the apps and checks the template ships and whose copies
   * this caller's consent may cover (`everyone` for an admin, else the
   * shared apps and their own copy). Absent on an older proxy. */
  apps?: PreviewApp[]
  checks?: PreviewCheck[]
  consent_scope?: 'everyone' | 'own'
  /** Null when there is nothing to offer. Absent on an older proxy. */
  set?: SetOffer | null
}

/** A department set of the catalog (the proxy's community_department_sets), with the
 * departments this person may see that came from it. */
export interface CommunityDepartmentSet {
  slug: string
  name: string
  description: string
  /** What the department does, in one or two short sentences. Absent on an
   * older registry or a set that has none: the description stands in. */
  summary?: string
  /** What the department does for a person, as a template's highlights. */
  highlights?: { icon: string; text: string }[]
  version: string
  color: string
  category: string
  tags: string[]
  author: string
  author_url: string | null
  platform_min_version: string | null
  mode: string
  reach: string
  levels: string[]
  members: { template: string; level: string; display_name: string; color: string; in_catalog: boolean }[]
  library: { source: string; subdir?: string; writable?: boolean } | null
  schedules: { member: string; task: string }[]
  readme_url: string
  deprecated: boolean
  problems: string[]
  missing_members: string[]
  platform_compat_ok: boolean
  installed: { id: string; name: string; version: string; members: string[] }[]
}

export interface SetPreviewMember {
  template: string
  level: string
  display_name: string
  version: string
  platform_compat_ok: boolean
  in_catalog: boolean
  /** `new`: installed under `slug`. `adopt`: an agent used as it is (on its
   * own, or `kept` in the department of this name). `move`: an agent taken
   * from a department made by hand (`moves_from`). */
  action: 'new' | 'adopt' | 'move'
  slug: string
  /** The department of this name holds this member's agent already: no choice. */
  kept: boolean
  /** The agents the person may use for this member (the dialog's choice); empty: no line. */
  options: SetMemberOption[]
  /** The member's choice: `new`, or one option's slug. */
  choice: string
  moves_from?: { id: string; name: string }
  apps: PreviewApp[]
  checks: PreviewCheck[]
  required_mcps: InstallPreview['required_mcps']
  blocked_mcps: string[]
}

export interface SetMemberOption {
  slug: string
  display_name: string
  /** The department it sits in now, made by hand; '' on its own. */
  department: string
}

/** A member's choice to install a new agent (the proxy's USE_NEW). */
export const USE_NEW = 'new'

export interface SetPreview {
  set_slug: string
  department_name: string
  name_problem: string | null
  mode: string
  reach: string
  levels: string[]
  members: SetPreviewMember[]
  library: { source: string; subdir: string; writable: boolean } | null
  schedules: { member: string; task: string }[]
  consent_scope: 'everyone' | 'own'
  existing: { id: string; name: string; version: string; members: string[] }[]
  running_job: string | null
}

export interface SetInstallJob {
  id: string
  set_slug: string
  set_version: string
  department_name: string
  department_id: string
  started_by: string
  status: SetInstallStatus
  members: { template: string; level: string; display_name: string; slug: string; action: string; status: string; detail: string }[]
  lines: string[]
  /** The places in `lines` of those that say something was not done: never folded. */
  not_done: number[]
  started_at: string
  ended_at: string | null
}

export function useCommunitySets(enabled: boolean = true) {
  return useQuery<{ departments: CommunityDepartmentSet[] }>({
    queryKey: ['community-departments'],
    queryFn: () => apiJson<{ departments: CommunityDepartmentSet[] }>('/v1/community/departments', {}, 'Could not load the departments'),
    enabled,
    staleTime: 30_000,
    retry: false,
  })
}

/** `template:choice` pairs, comma separated, in a stable order. */
function choicesParam(use: Record<string, string>): string {
  return Object.keys(use).sort().map((t) => `${t}:${use[t]}`).join(',')
}

export function useSetPreview(slug: string | null, departmentName: string, use: Record<string, string>) {
  const chosen = choicesParam(use)
  return useQuery<SetPreview>({
    queryKey: ['community-department-preview', slug, departmentName, chosen],
    queryFn: () => {
      const params = new URLSearchParams()
      if (departmentName) params.set('department_name', departmentName)
      if (chosen) params.set('use', chosen)
      const qs = params.toString()
      return apiJson<SetPreview>(`/v1/community/departments/${slug}/preview${qs ? `?${qs}` : ''}`, {}, 'Could not read the set')
    },
    enabled: !!slug,
    staleTime: 5_000,
    retry: false,
    // A changed choice keeps the dialog's rows while the new plan loads.
    placeholderData: keepPreviousData,
  })
}

export function useInstallDepartmentSet() {
  const qc = useQueryClient()
  return useMutation<{ job_id: string; job: SetInstallJob }, Error,
    { slug: string; department_name: string; consent: boolean; use: Record<string, string> }>({
    mutationFn: ({ slug, ...body }) =>
      apiJson<{ job_id: string; job: SetInstallJob }>(`/v1/community/departments/${slug}/install`, { method: 'POST', json: body }, 'Could not start the install'),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['community-departments'] })
    },
  })
}

/** Polled while the job runs; the dialog shows its rows and lines. */
export function useSetInstallStatus(jobId: string | null, enabled: boolean) {
  const qc = useQueryClient()
  return useQuery<SetInstallJob>({
    queryKey: ['community-department-install', jobId],
    queryFn: async () => {
      const job = await apiJson<SetInstallJob>(`/v1/community/departments/installs/${jobId}`, {}, 'Could not read the install')
      if (job.status !== SET_INSTALL_STATUS.RUNNING) {
        void qc.invalidateQueries({ queryKey: ['agents'] })
        void qc.invalidateQueries({ queryKey: ['departments'] })
        void qc.invalidateQueries({ queryKey: ['community-agents'] })
        void qc.invalidateQueries({ queryKey: ['community-departments'] })
      }
      return job
    },
    enabled: enabled && !!jobId,
    refetchInterval: (q) => (q.state.data?.status === SET_INSTALL_STATUS.RUNNING || !q.state.data ? 2000 : false),
  })
}

/** Browse all community agent templates. */
export function useCommunityAgents(enabled: boolean = true) {
  return useQuery<CommunityAgentsResponse>({
    queryKey: ['community-agents'],
    queryFn: () => apiJson<CommunityAgentsResponse>('/v1/community/agents', {}, CATALOG_UNREAD),
    enabled,
    retry: false,
    staleTime: 30_000,
    refetchInterval: 60_000,
    refetchOnWindowFocus: true,
  })
}

/**
 * Dry-run an install — shows the cascade preview (which MCPs are ready,
 * which need admin work) + slug availability. Used by AgentInstallModal
 * before the user commits.
 */
export function useInstallPreview(
  templateSlug: string | null,
  targetSlug: string | null,
) {
  return useQuery<InstallPreview>({
    queryKey: ['community-agent-preview', templateSlug, targetSlug],
    queryFn: () => {
      const params = new URLSearchParams()
      if (targetSlug) params.set('target_slug', targetSlug)
      const qs = params.toString()
      return apiJson<InstallPreview>(
        `/v1/community/agents/${templateSlug}/preview${qs ? `?${qs}` : ''}`, {}, PREVIEW_UNREAD,
      )
    },
    enabled: !!templateSlug,
    retry: false,
    staleTime: 5_000,
  })
}

/** What updating an installed agent to the catalog's version would do:
 * reads only, computed on request (a POST that writes nothing). */
export function useTemplateUpdatePlan(agentSlug: string | null) {
  return useQuery<TemplateUpdatePlan>({
    queryKey: ['template-update-plan', agentSlug],
    queryFn: () => apiJson<TemplateUpdatePlan>(`/v1/agents/${agentSlug}/update-template/plan`,
      { method: 'POST' }, 'Could not read the update plan'),
    enabled: !!agentSlug,
    staleTime: 0,
    retry: false,
  })
}

export function useApplyTemplateUpdate() {
  return useMutation<
    { job_id: string; to_version: string },
    Error,
    {
      agent_slug: string; from_version: string; approve_apps?: Record<string, string>
      approve_checks?: Record<string, string>; approve_servers?: string[]
      /** The persona the plan showed: another one is refused. */
      persona_sha256: string
      /** The box's scope the plan showed: the approval is never wider. */
      consent_scope?: 'everyone' | 'own'
    }
  >({
    mutationFn: ({ agent_slug, ...body }) =>
      apiJson<{ job_id: string; to_version: string }>(`/v1/agents/${agent_slug}/update-template`, {
        method: 'POST',
        json: body,
      }, 'Could not start the update'),
  })
}

/** Polled while an update runs; the report lands here and by notification. */
export function useTemplateUpdateStatus(agentSlug: string | null, enabled: boolean) {
  return useQuery<TemplateUpdateStatus>({
    queryKey: ['template-update-status', agentSlug],
    queryFn: () => apiJson<TemplateUpdateStatus>(`/v1/agents/${agentSlug}/update-template/status`, {},
      'Could not read the update'),
    enabled: enabled && !!agentSlug,
    refetchInterval: q => (q.state.data?.running ? 2000 : false),
  })
}

/** A kept piece's "Update this file" answers its path. */
export interface TakeNewVersionResult {
  status: string
  path?: string
}

export function useTakeNewVersion() {
  const qc = useQueryClient()
  return useMutation<TakeNewVersionResult, Error, { agent_slug: string; new_path: string }>({
    mutationFn: ({ agent_slug, new_path }) =>
      apiJson<TakeNewVersionResult>(`/v1/agents/${agent_slug}/update-template/take`, {
        method: 'POST',
        json: { new_path },
      }, 'Could not update the file'),
    onSuccess: (_r, v) => {
      qc.invalidateQueries({ queryKey: ['agent-files', v.agent_slug] })
      qc.invalidateQueries({ queryKey: ['checks', v.agent_slug] })
    },
  })
}

export interface InstallFromCommunityResult {
  agent_slug: string
  /** The offer's outcome, when the offer was taken. Absent on an older proxy. */
  department?: { id: string; name: string } | null
  department_lines?: string[]
  batch_id: string | null
  created_requests: {
    id: number
    mcp_name: string
    agent_slug: string
    status: string
    batch_id: string
  }[]
  ready_mcps: string[]
  seeded_tasks: number
  seeded_triggers: number
  seeded_notifications: number
  copied_context: number
  setup_md_copied: boolean
  agent: Record<string, unknown>
  task_pins_dropped?: string[]
}

/**
 * Install a community agent template. Returns the install envelope —
 * including any batch_id of requests queued for admin approval.
 *
 * Slug collisions surface as a 409 with a body of
 * ``{error, suggested_slug, message}``; the calling component handles the
 * auto-suffix retry loop.
 */
export function useInstallCommunityAgent() {
  const qc = useQueryClient()
  const { refreshUser } = useAuth()
  return useMutation<
    InstallFromCommunityResult,
    Error,
    {
      template_slug: string
      target_slug?: string
      display_name?: string
      manager_user?: string
      /** The dialog's consent: the signature seen per app / check approved. */
      approve_apps?: Record<string, string>
      approve_checks?: Record<string, string>
      /** The apps whose server the dialog showed. */
      approve_servers?: string[]
      /** The offer taken: the set's slug and the department's name. */
      department_set?: { slug: string; name: string }
    }
  >({
    mutationFn: body =>
      apiResponse('/v1/agents/install-from-community', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }, 'Could not install the agent').then(async r => {
        // The ApiError keeps the status and the parsed body: AgentInstallModal
        // reads a 409's suggested slug from them.
        if (!r.ok) await raiseApiError(r, 'Could not install the agent')
        return r.json()
      }),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['community-agents'] })
      qc.invalidateQueries({ queryKey: ['community-departments'] })
      qc.invalidateQueries({ queryKey: ['agents'] })
      qc.invalidateQueries({ queryKey: ['departments'] })
      qc.invalidateQueries({ queryKey: ['admin-mcp-requests'] })
      // Installing a template assigns the installer as the new agent's
      // manager server-side — refresh the auth snapshot so
      // `user.agent_roles`-driven views (Remote Machines settings tab,
      // role gates) show the new agent without a page reload. Mirrors
      // `useCreateAgent` in `./agents.ts`.
      void refreshUser()
    },
  })
}

// ---------------------------------------------------------------------------
// The catalog's apps, each an entry of its own (the proxy's community_apps)
// ---------------------------------------------------------------------------

/** An app's kind in the catalog: one for the team (`agent`), one for each
 * member (`user`). */
export type CommunityAppKind = 'agent' | 'user'

/** One agent that holds a catalog app, as the store's card lists it. */
export interface CommunityAppInstalled {
  agent_slug: string
  /** The agent's name, as people know it. */
  agent_name: string
  /** The app's name on that agent: the removal names it. */
  slug: string
  version: string
  /** '' for an app a manager added alone, else the slug of the template it
   * came with (it updates with that template). */
  with_template: string
  update_available: boolean
  /** A manager of that agent may take it out: an app added alone. */
  can_remove: boolean
  /** A manager of that agent may update it here: an app added alone (a
   *  template's updates with its template). Absent on an older proxy. */
  can_update?: boolean
}

/** One app of the catalog, as the store's Apps view shows it. */
export interface CommunityAppEntry {
  slug: string
  version: string
  kind: CommunityAppKind
  title: string
  description: string
  summary?: string
  highlights?: TemplateHighlight[]
  app_json: Record<string, unknown>
  blueprint_json: Record<string, unknown> | null
  tree_sha: string
  sig: string
  owner_approval: boolean
  has_server: boolean
  required_mcps: { name: string; label?: string }[]
  picture_url?: string
  /** Set when the catalog has the entry's icon (`communityAppIcon`). */
  icon_url?: string
  readme_url?: string
  platform_min_version?: string | null
  category?: string
  tags?: string[]
  author?: string
  platform_compat_ok: boolean
  installed: CommunityAppInstalled[]
}

/** One community app an agent holds, as Agent Settings' Apps panel and the
 * admin's Community Apps list it: its name on that agent (`slug`, what an
 * update and a removal name), its entry, kind and version, the catalog's
 * version and words, and what the viewer may do. */
export interface AgentCommunityApp {
  slug: string
  entry: string
  kind: CommunityAppKind
  version: string
  title: string
  summary: string
  has_icon: boolean
  /** '' for an app a manager added alone, else the slug of the template it
   * came with: it updates with that template. */
  with_template: string
  catalog_version: string
  update_available: boolean
  can_update: boolean
  can_remove: boolean
}

/** One agent with its community apps, as the admin's panel lists it. */
export interface AgentCommunityApps {
  agent_slug: string
  agent_name: string
  apps: AgentCommunityApp[]
}

/** What installing one catalog app into one agent would do, read against
 * that agent: the approval card's row with the tools and accounts it
 * reaches there, the tools the agent lacks, whether the agent's mode takes
 * the app and its name is free there, and whose copies the consent covers. */
export interface CommunityAppPreview {
  entry: string
  version: string
  kind: CommunityAppKind
  sig: string
  title: string
  description: string
  summary: string
  /** The catalog has the entry's icon, and the app's highlights. Absent on
   *  an older proxy. */
  has_icon?: boolean
  highlights?: TemplateHighlight[]
  has_server: boolean
  owner_approval: boolean
  row: PinnedApp
  required_mcps: InstallPreview['required_mcps']
  blueprint_tasks: PreviewApp['blueprint_tasks']
  blueprint_triggers: NonNullable<PreviewApp['blueprint_triggers']>
  mode_ok: boolean
  slug_free: boolean
  /** The title of the app this agent already holds from this entry, under
   *  any name; '' for none. Absent on an older proxy. */
  held_as?: string
  room_ok: boolean
  consent_scope: 'everyone' | 'own'
  /** False for an admin who is no member of the agent, adding an app for
   *  each member: that admin gets no copy. Absent on an older proxy. */
  own_copy?: boolean
  /** The agent's name, as people know it. Absent on an older proxy. */
  agent_name?: string
  platform_compat_ok: boolean
  /** The guide the app brings for the agent, its author's words ('' when
   *  none). Absent on an older proxy. */
  guide?: string
}

/** How the install's first copy went: on the agent, on it but waiting for
 * approval on its card, or not made (the `detail` says why). */
export const COMMUNITY_APP_STATUS = { SEEDED: 'seeded', PENDING: 'pending', FAILED: 'failed' } as const
export type CommunityAppStatus = (typeof COMMUNITY_APP_STATUS)[keyof typeof COMMUNITY_APP_STATUS]

export interface CommunityAppInstallResult {
  slug: string
  status: CommunityAppStatus
  detail: string
  created_requests: InstallFromCommunityResult['created_requests']
  ready_mcps: string[]
}

/** What Browse's update of an app added alone did to its copies: the
 * version it is at, and each copy replaced, added or kept with its reason. */
export interface CommunityAppUpdateResult {
  slug: string
  version: string
  replaced: string[]
  added: string[]
  kept: TemplateUpdateKept[]
  unchanged: number
  pending_apps: string[]
}

/** The reasons an update's report gives for an app copy it kept
 * (services/community/catalog_apps.py, community_agent_updater.py). */
export const APP_KEPT = {
  EDITED: 'edited, its card offers a merge',
  STOPPED: 'it stopped following the catalog',
  NAME_HELD: 'not added, the agent has another app of that name',
} as const

/** The catalog's apps, each with the agents the viewer may see that hold
 * it. For a creator, an admin, or a person who manages an agent. */
export function useCommunityApps(enabled: boolean = true) {
  return useQuery<{ apps: CommunityAppEntry[] }>({
    queryKey: ['community-apps'],
    queryFn: () => apiJson<{ apps: CommunityAppEntry[] }>('/v1/community/apps', {}, 'Could not load the apps. Try again in a minute.'),
    enabled,
    staleTime: 30_000,
    retry: false,
  })
}

/** An agent's community apps, for a manager of the agent. */
export function useAgentCommunityApps(agent: string, enabled: boolean = true) {
  return useQuery<{ apps: AgentCommunityApp[] }>({
    queryKey: ['agent-community-apps', agent],
    queryFn: () => apiJson<{ apps: AgentCommunityApp[] }>(
      `/v1/agents/${encodeURIComponent(agent)}/community-apps`, {}, 'Could not load the apps'),
    enabled: enabled && !!agent,
    retry: false,
  })
}

/** Every agent with its community apps (none for many), for an admin. */
export function useAdminCommunityApps() {
  return useQuery<{ agents: AgentCommunityApps[] }>({
    queryKey: ['admin-community-apps'],
    queryFn: () => apiJson<{ agents: AgentCommunityApps[] }>('/v1/admin/community-apps', {}, 'Could not load the community apps. Try again in a minute.'),
    retry: false,
  })
}

/** The address of an app's icon in the catalog. */
export function communityAppIcon(entry: string): string {
  return `/v1/community/apps/${encodeURIComponent(entry)}/icon.png`
}

/** What installing `entry` into `agent` would do; read for a manager of
 * that agent only. */
export function useCommunityAppPreview(entry: string | null, agent: string | null) {
  return useQuery<CommunityAppPreview>({
    queryKey: ['community-app-preview', entry, agent],
    queryFn: () => apiJson<CommunityAppPreview>(
      `/v1/community/apps/${encodeURIComponent(entry!)}/preview?${new URLSearchParams({ agent: agent! })}`,
      {}, 'Could not read the app'),
    enabled: !!entry && !!agent,
    staleTime: 5_000,
    retry: false,
  })
}

/** What any change of an agent's catalog apps changes: the store's list,
 * the agent's apps and its Apps panels. */
function refreshCatalogApps(qc: ReturnType<typeof useQueryClient>, agent: string) {
  qc.invalidateQueries({ queryKey: ['community-apps'] })
  qc.invalidateQueries({ queryKey: ['apps', agent] })
  qc.invalidateQueries({ queryKey: ['agent-community-apps', agent] })
  qc.invalidateQueries({ queryKey: ['admin-community-apps'] })
}

/** What an install or an update of a catalog app changes: the lists of any
 * change, the previews and the tools asked of an admin. */
function refreshAfterCatalogApp(qc: ReturnType<typeof useQueryClient>, agent: string) {
  refreshCatalogApps(qc, agent)
  qc.invalidateQueries({ queryKey: ['community-app-preview'] })
  qc.invalidateQueries({ queryKey: ['admin-mcp-requests'] })
}

/** A manager adds a catalog app to an agent they manage. A refusal is an
 * ApiError whose message is the server's sentence. */
export function useInstallCommunityApp() {
  const qc = useQueryClient()
  return useMutation<
    CommunityAppInstallResult,
    Error,
    { agent: string; entry: string; sig: string; kind: CommunityAppKind; approve: boolean; approve_server: boolean }
  >({
    mutationFn: ({ agent, ...body }) =>
      apiJson<CommunityAppInstallResult>(`/v1/agents/${encodeURIComponent(agent)}/apps/from-community`,
        { method: 'POST', json: body }, 'Could not add the app'),
    onSuccess: (_r, v) => refreshAfterCatalogApp(qc, v.agent),
  })
}

/** A manager updates an app they added alone to the catalog's newer version,
 * with the signature and the kind its dialog showed (`slug`: the app's name
 * on that agent). A refusal is an ApiError whose message is the server's
 * sentence. */
export function useUpdateCommunityApp() {
  const qc = useQueryClient()
  return useMutation<
    CommunityAppUpdateResult,
    Error,
    {
      agent: string; slug: string; sig: string; kind: CommunityAppKind; approve: boolean; approve_server: boolean
      /** The box's scope the preview showed: the approval is never wider. */
      consent_scope?: 'everyone' | 'own'
    }
  >({
    mutationFn: ({ agent, slug, ...body }) =>
      apiJson<CommunityAppUpdateResult>(
        `/v1/agents/${encodeURIComponent(agent)}/apps/from-community/${encodeURIComponent(slug)}/update`,
        { method: 'POST', json: body }, 'Could not update the app'),
    onSuccess: (_r, v) => refreshAfterCatalogApp(qc, v.agent),
  })
}

/** A manager takes an app they added alone out of an agent: each copy
 * stays as its person's own app. */
export function useRemoveCommunityApp() {
  const qc = useQueryClient()
  return useMutation<{ slug: string; copies: number }, Error, { agent: string; slug: string }>({
    mutationFn: ({ agent, slug }) =>
      apiJson<{ slug: string; copies: number }>(
        `/v1/agents/${encodeURIComponent(agent)}/apps/from-community/${encodeURIComponent(slug)}`,
        { method: 'DELETE' }, 'Could not remove the app'),
    onSuccess: (_r, v) => refreshCatalogApps(qc, v.agent),
  })
}

/** A community agent's persona as a manager reads it (`GET /v1/agents/{slug}/persona`). */
export interface AgentPersona {
  /** `two`: the community's part and the agent's own part; `whole`: a community
   *  agent whose agent.md holds the whole persona; `none`: no community's part. */
  parts: 'two' | 'whole' | 'none'
  community: string | null
  version: string
  kept: KeptPersonaText[]
  /** The weekly update takes the community's new version of this agent by itself. */
  weekly: boolean
}

/** An earlier community text, one an update replaced. */
export interface KeptPersonaText {
  id: number
  version: string
  why: 'install' | 'update'
  by: string
  at: string
}

export interface KeptPersonaTextBody extends KeptPersonaText {
  text: string
  /** Its difference with the text that came after it, empty when none. */
  diff: DifferenceChunk[]
}

export function usePersona(agentSlug: string | null) {
  return useQuery<AgentPersona>({
    queryKey: ['agent-persona', agentSlug],
    queryFn: () => apiJson<AgentPersona>(`/v1/agents/${agentSlug}/persona`, {}, 'Could not read the persona'),
    enabled: !!agentSlug,
  })
}

export function useKeptPersonaText(agentSlug: string, id: number | null) {
  return useQuery<KeptPersonaTextBody>({
    queryKey: ['agent-persona-kept', agentSlug, id],
    queryFn: () => apiJson<KeptPersonaTextBody>(`/v1/agents/${agentSlug}/persona/kept/${id}`, {},
      'Could not read the kept text'),
    enabled: id !== null,
  })
}

export function useSetPersonaWeekly() {
  const qc = useQueryClient()
  return useMutation<{ weekly: boolean }, Error, { agent_slug: string; on: boolean }>({
    mutationFn: ({ agent_slug, on }) =>
      apiJson<{ weekly: boolean }>(`/v1/agents/${agent_slug}/persona/weekly`, {
        method: 'PUT',
        json: { on },
      }, 'The setting was not saved'),
    onSuccess: (_r, v) => {
      qc.invalidateQueries({ queryKey: ['agent-persona', v.agent_slug] })
    },
  })
}

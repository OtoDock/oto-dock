/**
 * Community MCP catalog hooks.
 *
 * The dashboard fetches `registry.json` (and per-MCP detail on demand) via the
 * proxy, which proxies to GitHub raw. This file also holds the install/update
 * and request-flow hooks that act on catalog entries.
 */

import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { apiFetch } from './auth'
import { apiJson } from '../lib/http/apiJson'
import type { McpRuntime } from '../lib/kinds/mcpRuntime'
import type { McpRequestStatus } from '../lib/status/mcpRequest'

/** A catalog list that could not be read and whose refusal says nothing. */
export const CATALOG_UNREAD = 'Could not load the community list. Try again in a minute.'

export interface CommunityMcpEntry {
  name: string
  label: string
  description: string
  category: 'community'
  version: string
  runtime: McpRuntime
  source: string
  // Optional (absent on a stale cached registry.json): node/python auto-update
  // bound (PEP 440; "" = unbounded) + a hash of the integration manifest used to
  // detect catalog changes.
  version_constraint?: string
  manifest_hash?: string
  manifest_url: string
  readme_url: string
  icon_url: string | null
  tags: string[]
  author: string
  author_url: string | null
  license: string
  requires_credentials: boolean
  requires_system_packages: string[]
  platform_min_version: string | null
  assignment_mode: 'auto' | 'explicit'
  size_bytes: number
  deprecated: boolean
  patched: boolean
  patch_note: string | null
  // Who stands behind the entry, from the catalog; an untagged one reads
  // third-party (the proxy normalizes it).
  trust?: McpTrustTier
  // What it does for a person, as agents and apps carry it: one or two short
  // sentences and up to six icon rows. Absent until the catalog writes them.
  summary?: string
  highlights?: { icon: string; text: string }[]
  // False when this OtoDock is older than the catalog's platform_min_version.
  platform_compat_ok: boolean
  // Augmentation added by the proxy (local platform state).
  installed: boolean
  installed_version: string | null
  update_available: boolean
  // The catalog source moved: the Browse button cannot apply it, the MCP
  // Servers page carries the switch.
  source_changed?: boolean
  // A git+ entry the catalog pins to a tag or a branch: the install from
  // the catalog refuses it, so no Update until the catalog pins a commit.
  catalog_unpinned?: boolean
  enabled_for_agents: string[]
  // Manager scope: open request id for this (mcp, agent). Admin scope:
  // always null (admins don't request).
  pending_request: number | null
  // Count of open requests across all agents (admin-side badge).
  pending_request_count: number
}

export type McpTrustTier = 'first-party' | 'maintained' | 'third-party'


export interface CommunityMcpsResponse {
  registry_version: string
  updated_at: string
  platform_min_version: string | null
  fetched_from: string
  mcps: CommunityMcpEntry[]
}

export interface CommunityMcpDetail {
  entry: CommunityMcpEntry
  // The full manifest.json shape varies by MCP; treat as opaque JSON for now.
  manifest: Record<string, unknown> | null
  readme: string | null
}

/**
 * Fetch the augmented community catalog. Refetched on window focus +
 * every 60s while the drawer is open, so a newly published MCP shows up
 * without forcing a page reload.
 *
 * Pass ``agentSlug`` to scope ``pending_request`` to a specific agent —
 * the manager-side drawer uses this so a row's Request button can flip
 * to "Pending" without another round trip.
 */
export function useCommunityMcps(enabled: boolean = true, agentSlug?: string) {
  const url = agentSlug
    ? `/v1/community/mcps?agent=${encodeURIComponent(agentSlug)}`
    : '/v1/community/mcps'
  return useQuery<CommunityMcpsResponse>({
    queryKey: ['community-mcps', agentSlug ?? null],
    queryFn: () => apiJson<CommunityMcpsResponse>(url, {}, CATALOG_UNREAD),
    enabled,
    retry: false,
    staleTime: 30_000,
    refetchInterval: 60_000,
    refetchOnWindowFocus: true,
  })
}

// ---------------------------------------------------------------------------
// Community skills catalog (standalone skill packages)
// ---------------------------------------------------------------------------

/**
 * A community-skills registry entry + the same local-state augmentation the
 * MCP catalog gets (installed / update_available / enabled_for_agents /
 * pending_request). Skill packages have no runtime — they are folders of
 * SKILL.md skills installed under the MCPs dir with ``category: "skill"``.
 */
export interface CommunitySkillEntry {
  name: string
  label: string
  description: string
  version: string
  manifest_url?: string
  readme_url?: string
  icon_url?: string | null
  tags?: string[]
  author?: string
  author_url?: string | null
  license?: string
  platform_min_version?: string | null
  size_bytes?: number
  deprecated?: boolean
  manifest_hash?: string
  // The package bundles executable scripts/ content (registry-emitted;
  // absent on registries generated before 2026-08-27).
  has_scripts?: boolean
  // The word the store groups it under; absent on a registry that has none.
  group?: string
  summary?: string
  highlights?: { icon: string; text: string }[]
  platform_compat_ok: boolean
  // Augmentation added by the proxy (local platform state).
  installed: boolean
  installed_version: string | null
  update_available: boolean
  enabled_for_agents: string[]
  pending_request: number | null
  pending_request_count: number
}

export interface CommunitySkillsResponse {
  registry_version: string
  updated_at: string
  platform_min_version: string | null
  fetched_from: string
  /** True when the skills registry could not be fetched AND no cache exists —
   *  the catalog degrades to an empty list instead of a 502. Render a banner. */
  catalog_unreachable: boolean
  /** The sentence of a list OtoDock refused (with `catalog_unreachable`).
   *  Absent on an older proxy. */
  catalog_refused?: string | null
  skills: CommunitySkillEntry[]
}

/**
 * Fetch the augmented community-skills catalog. Same polling behaviour as
 * {@link useCommunityMcps}; pass ``agentSlug`` to scope ``pending_request``.
 */
export function useCommunitySkills(enabled: boolean = true, agentSlug?: string) {
  const url = agentSlug
    ? `/v1/community/skills?agent=${encodeURIComponent(agentSlug)}`
    : '/v1/community/skills'
  return useQuery<CommunitySkillsResponse>({
    queryKey: ['community-skills', agentSlug ?? null],
    queryFn: () => apiJson<CommunitySkillsResponse>(url, {}, CATALOG_UNREAD),
    enabled,
    retry: false,
    staleTime: 30_000,
    refetchInterval: 60_000,
    refetchOnWindowFocus: true,
  })
}

// ---------------------------------------------------------------------------
// Install / Update — admin only
// ---------------------------------------------------------------------------

/** A catalog install job's states, named once: the cards compare through it. */
export const CATALOG_JOB = { RUNNING: 'running', DONE: 'done', FAILED: 'failed' } as const
export type CatalogJobState = (typeof CATALOG_JOB)[keyof typeof CATALOG_JOB]

/**
 * A single admin catalog-install job (the unit the progress bar renders).
 * Keyed server-side by MCP name; surfaced via the installs poll below.
 */
export interface CatalogInstallJob {
  name: string
  label: string
  runtime: McpRuntime | ''
  status: CatalogJobState
  // fetch | prepare | install | image | start | finalize | done | failed
  phase: string
  pct: number
  message: string
  error: string | null
  elapsed_s: number
}

export interface CatalogInstallsResponse {
  installs: CatalogInstallJob[]
}

/** Response of the POST install endpoint — it now returns 202 + the running job. */
export interface InstallStartResponse {
  job: CatalogInstallJob
  started: boolean
}

/**
 * Start a background install (or update) of a community MCP. Admin-only;
 * managers see a Request button instead.
 *
 * The POST returns immediately (202) with the running job; progress is read
 * from {@link useCatalogInstallJobs}. We kick the installs poll on start so the
 * bar appears at once. The catalog list refreshes when the poll sees the job go
 * terminal (see CommunityMcpsBrowser), not here — the install isn't done yet.
 */
export function useInstallCommunityMcp() {
  const qc = useQueryClient()
  return useMutation<InstallStartResponse, Error, string>({
    mutationFn: (name: string) =>
      apiJson<InstallStartResponse>(`/v1/admin/community/mcps/${name}/install`, { method: 'POST' },
        'Could not install the MCP'),
    onSuccess: (data) => {
      // Seed the returned running job into the installs cache so the progress
      // bar appears immediately, without waiting for the next poll tick.
      qc.setQueryData<CatalogInstallsResponse>(['catalog-installs'], old => {
        const others = (old?.installs ?? []).filter(j => j.name !== data.job.name)
        return { installs: [...others, data.job] }
      })
    },
  })
}

/**
 * Start a background install (or update) of a community skill package.
 * Admin-only; 202 + job semantics identical to {@link useInstallCommunityMcp} —
 * skill installs share the same job registry, so progress is polled via
 * {@link useCatalogInstallJobs} unchanged.
 */
export function useInstallCommunitySkill() {
  const qc = useQueryClient()
  return useMutation<InstallStartResponse, Error, string>({
    mutationFn: (name: string) =>
      apiJson<InstallStartResponse>(`/v1/admin/community/skills/${name}/install`, { method: 'POST' },
        'Could not install the skill'),
    onSuccess: (data) => {
      qc.setQueryData<CatalogInstallsResponse>(['catalog-installs'], old => {
        const others = (old?.installs ?? []).filter(j => j.name !== data.job.name)
        return { installs: [...others, data.job] }
      })
    },
  })
}

/**
 * Poll in-flight + recently-completed catalog installs while the Browse drawer
 * is open. Drives the per-card progress bar. 1.5s cadence; no polling when
 * disabled (drawer closed). A completed install lingers briefly server-side so
 * a poll reliably catches the terminal state.
 */
export function useCatalogInstallJobs(enabled: boolean) {
  return useQuery<CatalogInstallsResponse>({
    queryKey: ['catalog-installs'],
    queryFn: () => apiFetch('/v1/admin/community/mcps/installs').then(r => r.json()),
    enabled,
    refetchInterval: enabled ? 1500 : false,
    staleTime: 0,
  })
}

// ---------------------------------------------------------------------------
// Request flow — managers create + cancel; admins approve/reject
// ---------------------------------------------------------------------------

// The request's status is the mirror's (lib/status/mcpRequest.ts); the
// name this module always exported is kept for its importers.
export type RequestStatus = McpRequestStatus

export interface McpRequest {
  id: number
  mcp_name: string
  /** Which catalog the requested name lives in. Absent on rows created
   *  before the skills feature — treat as 'mcp'. */
  kind?: 'mcp' | 'skill'
  agent_slug: string
  requested_by: string
  requested_by_name: string | null
  requested_by_email: string | null
  /** Optional human justification. Empty string when the request was
   *  created without one (e.g. dashboard Request button left blank). */
  reason: string
  status: RequestStatus
  admin_note: string
  install_log: string
  /** When populated, this request was created as part of a community-agent
   *  install cascade. The admin Requests page groups rows with the same
   *  batch_id into one collapsible card. */
  batch_id: string | null
  /** Derived at read time from the live registry (never persisted):
   *  'auto' | 'explicit' | 'platform' when the MCP is installed, null when not. */
  assignment_mode: 'auto' | 'explicit' | 'platform' | null
  /** True on an OPEN request for an installed explicit-mode MCP that no
   *  instance authorizes the agent for yet — the "not actually failed"
   *  face of install_failed. Renders as the amber "Needs instance" chip
   *  and unlocks the instance selector in the approve/retry dialog. */
  needs_instance: boolean
  /** How many instances exist for the MCP (0 → show create-instance
   *  guidance instead of a selector). */
  instance_count: number
  created_at: string
  updated_at: string
  resolved_at: string | null
  resolved_by: string | null
  resolved_by_name: string | null
  resolved_by_email: string | null
}

/** Body the manager-side Request flow POSTs. ``reason`` is optional in the
 *  UI (low friction); the ``mcps-mcp`` MCP tool marks it required so LLMs
 *  always compose one. */
export interface CreateMcpRequestBody {
  mcp_name: string
  reason?: string
  /** Which catalog to validate the name against — 'mcp' (default) or
   *  'skill' (community-skills catalog). */
  kind?: 'mcp' | 'skill'
}

export interface AdminRequestsResponse {
  requests: McpRequest[]
  pending_count: number
}

/** Manager creates a new MCP request for one of their agents. */
export function useCreateMcpRequest(agentSlug: string) {
  const qc = useQueryClient()
  return useMutation<McpRequest, Error, CreateMcpRequestBody>({
    mutationFn: (body: CreateMcpRequestBody) =>
      apiJson<McpRequest>(`/v1/agents/${agentSlug}/mcp-requests`, {
        method: 'POST',
        json: {
          mcp_name: body.mcp_name,
          reason: (body.reason ?? '').trim(),
          kind: body.kind ?? 'mcp',
        },
      }, 'Could not send the request'),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['community-mcps'] })
      qc.invalidateQueries({ queryKey: ['community-skills'] })
      qc.invalidateQueries({ queryKey: ['agent-mcp-requests', agentSlug] })
      qc.invalidateQueries({ queryKey: ['admin-mcp-requests'] })
      // Admin auto-approve may have installed + enabled a skill package —
      // refresh the agent's skills so the tab reflects it immediately.
      qc.invalidateQueries({ queryKey: ['agent-skills', agentSlug] })
    },
  })
}

/** Manager cancels their own pending request. */
export function useCancelMcpRequest(agentSlug: string) {
  const qc = useQueryClient()
  return useMutation<McpRequest, Error, number>({
    mutationFn: (requestId: number) =>
      apiJson<McpRequest>(`/v1/agents/${agentSlug}/mcp-requests/${requestId}/cancel`, {
        method: 'POST',
      }, 'Could not cancel the request'),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['community-mcps'] })
      qc.invalidateQueries({ queryKey: ['community-skills'] })
      qc.invalidateQueries({ queryKey: ['agent-mcp-requests', agentSlug] })
      qc.invalidateQueries({ queryKey: ['admin-mcp-requests'] })
    },
  })
}

/** Admin's full request log. ``openOnly`` filters out resolved entries. */
export function useAdminMcpRequests(openOnly: boolean = false) {
  return useQuery<AdminRequestsResponse>({
    queryKey: ['admin-mcp-requests', { openOnly }],
    queryFn: () =>
      apiFetch(`/v1/admin/mcp-requests${openOnly ? '?open_only=true' : ''}`).then(r => r.json()),
    refetchInterval: 30_000,
    refetchOnWindowFocus: true,
  })
}

/** Admin approves a request. Also serves as retry for install_failed.
 *  `instance_id` (explicit-mode MCPs only) attaches the agent to that
 *  specific instance instead of the automatic pick. */
export function useApproveMcpRequest() {
  const qc = useQueryClient()
  return useMutation<McpRequest, Error, { id: number; admin_note?: string; instance_id?: number | null }>({
    mutationFn: ({ id, admin_note = '', instance_id = null }) =>
      apiJson<McpRequest>(`/v1/admin/mcp-requests/${id}/approve`, {
        method: 'POST',
        json: { admin_note, instance_id },
      }, 'Could not approve the request'),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['admin-mcp-requests'] })
      qc.invalidateQueries({ queryKey: ['community-mcps'] })
      qc.invalidateQueries({ queryKey: ['community-skills'] })
      qc.invalidateQueries({ queryKey: ['admin-mcps'] })
    },
  })
}

/** Admin rejects a request. */
export function useRejectMcpRequest() {
  const qc = useQueryClient()
  return useMutation<McpRequest, Error, { id: number; admin_note?: string }>({
    mutationFn: ({ id, admin_note = '' }) =>
      apiJson<McpRequest>(`/v1/admin/mcp-requests/${id}/reject`, {
        method: 'POST',
        json: { admin_note },
      }, 'Could not reject the request'),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['admin-mcp-requests'] })
      qc.invalidateQueries({ queryKey: ['community-mcps'] })
    },
  })
}

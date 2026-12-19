/**
 * What the MCPs' and the skills' catalogs share: their entry, the admin's
 * install jobs polled by name while the store is open (one that ends
 * refreshes the lists, so a card turns from Install to Installed), the
 * search and the status filter, and a card's status line in plain words.
 */

import { useEffect, useMemo, useRef } from 'react'
import { useQueryClient } from '@tanstack/react-query'

import {
  CATALOG_JOB,
  type CatalogInstallJob,
  type CommunityMcpEntry,
  type CommunitySkillEntry,
  useCatalogInstallJobs,
} from '../../api/community'
import { skillFacts, toolFacts } from '../../lib/status/catalogFacts'
import type { CatalogPanelProps } from './CatalogPanel'
import { framedMark } from './markTile'

/** An entry of either catalog. */
export type ToolEntry = CommunityMcpEntry | CommunitySkillEntry

/** Which of the two catalogs an entry comes from, named once. */
export const TOOL_KIND = { TOOL: 'tool', SKILL: 'skill' } as const
export type ToolKind = (typeof TOOL_KIND)[keyof typeof TOOL_KIND]

/** The panel of a tool or a skill package: its mark (a tool's icon from the
 *  catalog, on its white tile when a vendor's; a skill's letter), its name,
 *  version and author, what it does, and its facts. */
export function toolEntryPanel(kind: ToolKind, e: ToolEntry): Omit<CatalogPanelProps, 'variant'> {
  const version = e.installed_version || e.version
  const tool = kind === TOOL_KIND.TOOL
  return {
    kind,
    name: e.label || e.name,
    icon: tool && e.icon_url ? `/v1/mcps/${encodeURIComponent(e.name)}/icon.png` : undefined,
    framed: tool && framedMark('community', e.author),
    version: version || undefined,
    author: e.author || undefined,
    summary: e.summary,
    description: e.description,
    features: e.highlights ?? [],
    facts: tool ? toolFacts(e as CommunityMcpEntry) : skillFacts(e as CommunitySkillEntry),
  }
}

/** The status filter's choices, the first the default. */
export const TOOL_FILTER = {
  ALL: 'all',
  INSTALLED: 'installed',
  NOT_INSTALLED: 'not_installed',
  ENABLED_HERE: 'enabled_here',
  PENDING_REQUEST: 'pending_request',
} as const

/** An install job still runs. */
export function jobRunning(job: CatalogInstallJob | undefined): boolean {
  return job?.status === CATALOG_JOB.RUNNING
}

/** An install job that failed, with its reason. */
export function jobFailed(job: CatalogInstallJob | undefined): boolean {
  return job?.status === CATALOG_JOB.FAILED
}

/** The admin's install jobs by entry name, polled while `open`. A job that
 *  ends refreshes `listKey` and the admin's MCP list. The poll is the
 *  server's state by name, so a store opened again during an install shows
 *  the live bar with nothing to restore. */
export function useToolInstallJobs(open: boolean, listKey: string): Map<string, CatalogInstallJob> {
  const qc = useQueryClient()
  const query = useCatalogInstallJobs(open)
  const jobs = useMemo(() => {
    const m = new Map<string, CatalogInstallJob>()
    for (const j of query.data?.installs ?? []) m.set(j.name, j)
    return m
  }, [query.data])
  const prev = useRef<Record<string, string>>({})
  useEffect(() => {
    let ended = false
    for (const j of query.data?.installs ?? []) {
      if (prev.current[j.name] === CATALOG_JOB.RUNNING && (j.status === CATALOG_JOB.DONE || jobFailed(j))) ended = true
      prev.current[j.name] = j.status
    }
    if (ended) {
      qc.invalidateQueries({ queryKey: [listKey] })
      qc.invalidateQueries({ queryKey: ['admin-mcps'] })
    }
  }, [query.data, qc, listKey])
  return jobs
}

/** The entry passes the search and the status filter. */
export function toolEntryShown(e: ToolEntry, query: string, filter: string, agentSlug?: string): boolean {
  const enabledHere = !!agentSlug && e.enabled_for_agents.includes(agentSlug)
  if (filter === TOOL_FILTER.INSTALLED && !e.installed) return false
  if (filter === TOOL_FILTER.NOT_INSTALLED && e.installed) return false
  if (filter === TOOL_FILTER.ENABLED_HERE && !enabledHere) return false
  if (filter === TOOL_FILTER.PENDING_REQUEST && !e.pending_request) return false
  const q = query.trim().toLowerCase()
  if (!q) return true
  return [e.name, e.label, e.description, e.author ?? '', ...(e.tags ?? [])].join(' ').toLowerCase().includes(q)
}

/** A status line's colour. */
export type StatusTone = 'success' | 'warning' | 'neutral'

/** "1 agent" or "2 agents". */
function count(n: number, one: string, many: string): string {
  return n === 1 ? `1 ${one}` : `${n} ${many}`
}

/** "1 request waits." or "2 requests wait." */
function requestsWait(n: number): string {
  return n === 1 ? '1 request waits.' : `${n} requests wait.`
}

/** A card's status line. On an agent's page: how the entry stands for that
 *  agent. On the admin's page: installed or not, with the agents that use
 *  it and the requests that wait, or the newer version the catalog has. */
export function toolStatusLine(e: ToolEntry, ctx: {
  agentScoped: boolean
  enabledHere: boolean
  canEnable: boolean
  filesMissing?: boolean
  /** This OtoDock is too old for the catalog's version: nothing reinstalls it. */
  tooOld?: boolean
}): { text: string; tone: StatusTone } {
  if (ctx.agentScoped) {
    if (ctx.filesMissing) {
      return { text: ctx.tooOld ? 'Its files are missing.' : 'Its files are missing. Reinstall it to use it again.', tone: 'warning' }
    }
    if (ctx.enabledHere) return { text: 'This agent uses it.', tone: 'success' }
    if (e.pending_request) return { text: 'Your request waits for an admin.', tone: 'warning' }
    if (ctx.canEnable) return { text: 'Installed. Turn it on for this agent with Enable.', tone: 'success' }
    if (e.installed) return { text: 'Installed. An admin must give this agent access.', tone: 'warning' }
    return { text: 'Not installed yet.', tone: 'neutral' }
  }
  if (e.update_available) {
    return e.version && e.version !== e.installed_version
      ? { text: `Version ${e.version} is in the community list.`, tone: 'warning' }
      : { text: 'A newer setup is in the community list.', tone: 'warning' }
  }
  // A request that waits asks the admin to act: the warning tone, as a banner
  // that asks for an action takes it.
  const waiting = e.pending_request_count > 0 ? ` ${requestsWait(e.pending_request_count)}` : ''
  if (e.installed) {
    const n = e.enabled_for_agents.length
    return { text: `Installed.${n > 0 ? ` Used by ${count(n, 'agent', 'agents')}.` : ''}${waiting}`, tone: waiting ? 'warning' : 'success' }
  }
  return { text: `Not installed.${waiting}`, tone: waiting ? 'warning' : 'neutral' }
}

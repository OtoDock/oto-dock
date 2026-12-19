/**
 * What a community catalog entry is and what it needs, in the words its
 * card and its install dialog show: the line under its name (an agent, a
 * department, an app of either kind, a tool, a skill package), and the
 * facts a tool or a skill package carries, each an icon of the release set
 * and a short sentence where the store once showed chips. The trust line
 * is a tool's alone: a skill entry carries no tier, and a missing one reads
 * as third-party.
 */

import type { McpTrustTier } from '../../api/community'
import type { CommunityAppKind } from '../../api/communityAgents'
import { SCOPE } from '../visibility'
import { departmentTeamLine } from './departmentSet'
import { appKindWords } from './templateApps'

/** The catalogs' kinds of entry, as one card and one dialog draw them. */
export type CatalogKind = 'agent' | 'department' | 'app' | 'tool' | 'skill'

/** One icon row: an icon of the release set and a few words. */
export interface CatalogFact {
  icon: string
  text: string
}

/** The line under each kind's name: what it is. */
const WHAT_LINE: Record<CatalogKind, (opts: { agents: number; appKind: CommunityAppKind }) => string> = {
  agent: () => 'One agent, installed on its own.',
  department: ({ agents }) => departmentTeamLine(agents),
  app: ({ appKind }) => `${appKindWords(appKind)}.`,
  tool: () => 'A tool your agents can use.',
  skill: () => 'Skills your agents can use.',
}

/** The line under an entry's name: what it is. An app's is its kind's own
 *  words. */
export function catalogWhatLine(kind: CatalogKind, opts: { agents?: number; appKind?: CommunityAppKind } = {}): string {
  return WHAT_LINE[kind]({ agents: opts.agents ?? 1, appKind: opts.appKind ?? SCOPE.AGENT })
}

/** Who stands behind a tool, by the catalog's tier. */
export const TRUST_FACT: Record<McpTrustTier, string> = {
  'first-party': 'Made by OtoDock.',
  maintained: 'From the vendor or a maintained project, checked for this list.',
  'third-party': 'From the community. It follows its own project.',
}

/** An entry its catalog no longer keeps, in every catalog. */
export const DEPRECATED_FACT: CatalogFact = { icon: 'bell', text: 'No longer kept up to date.' }

/** What a tool needs and who stands behind it. */
export function toolFacts(e: {
  requires_credentials?: boolean
  assignment_mode?: string
  trust?: McpTrustTier
  patched?: boolean
  deprecated?: boolean
}): CatalogFact[] {
  const out: CatalogFact[] = []
  if (e.deprecated) out.push(DEPRECATED_FACT)
  if (e.requires_credentials) out.push({ icon: 'key', text: 'Each person connects their own account.' })
  if (e.assignment_mode === 'explicit') out.push({ icon: 'machine', text: 'An admin sets it up before agents can use it.' })
  out.push({ icon: 'shield', text: TRUST_FACT[e.trust ?? 'third-party'] ?? TRUST_FACT['third-party'] })
  if (e.patched) out.push({ icon: 'sparkle', text: 'Changed by OtoDock to work here.' })
  return out
}

/** What a skill package brings. */
export function skillFacts(e: { has_scripts?: boolean; deprecated?: boolean }): CatalogFact[] {
  const out: CatalogFact[] = []
  if (e.deprecated) out.push(DEPRECATED_FACT)
  if (e.has_scripts) out.push({ icon: 'document', text: 'Brings scripts the agent can run.' })
  return out
}

/** The card's line for an entry this OtoDock is too old for. */
export function needsVersionLine(minVersion: string | null | undefined): string {
  return minVersion ? `Needs OtoDock ${minVersion}` : 'Needs a newer OtoDock'
}

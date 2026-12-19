/**
 * One panel says what a community catalog entry is, for every catalog
 * (an agent, a department, an app, a tool, a skill package), in the store
 * and in the install dialogs alike: the mark and the name with its badge
 * (a department's, an app's kind), a line that says what it is, the version
 * and the author, the short text, the icon rows (the entry's highlights,
 * then its facts), a department's team under a small title that counts its
 * agents, then the folded lines (what it needs and
 * brings). A store card shows it contracted (`card`); Show details and the
 * install dialogs in full (`full`), each adding its own parts: the install
 * dialogs their fields in `slot` and the approval inside the apps line, the
 * store its buttons.
 */

import type { ReactNode } from 'react'
import type { CommunityAppKind } from '../../api/communityAgents'
import { type CatalogFact, type CatalogKind, DEPRECATED_FACT, catalogWhatLine } from '../../lib/status/catalogFacts'
import { departmentAgentsTitle } from '../../lib/status/departmentSet'
import DepartmentTeam, { type TeamMember } from '../departments/DepartmentTeam'
import FeatureList from '../common/FeatureList'
import { BADGE_BASE, BADGE_TONE } from '../ui/classes'
import { CatalogAppBadge, CatalogMark } from './CatalogMark'

/** How many icon rows a contracted card shows. */
const CARD_FEATURES = 4
/** The most highlights drawn in full, whatever a catalog sends; the facts follow them. */
const MAX_FEATURES = 6

export interface PanelTeam {
  members: TeamMember[]
  levels: string[]
  colors?: Record<string, { color: string } | undefined>
  onOpen?: (template: string) => void
  /** Lines under the team: an agent renamed or already installed. */
  notes?: ReactNode
}

/** A dialog's own test ids for the text, the icon rows and the description. */
export interface PanelIds {
  text?: string
  features?: string
  description?: string
}

export interface CatalogPanelProps {
  kind: CatalogKind
  variant: 'card' | 'full'
  name: string
  /** The letter's colour, for an agent and a department. */
  color?: string
  /** The entry's picture, when it has one. */
  icon?: string
  /** A vendor's picture sits on its white tile. */
  framed?: boolean
  /** An app's kind: its badge and its line. */
  appKind?: CommunityAppKind
  version?: string
  author?: ReactNode
  agents?: number
  summary?: string
  description: string
  features: { icon: string; text: string }[]
  /** What it needs, after its highlights. */
  facts?: CatalogFact[]
  team?: PanelTeam
  /** A member agent's line, with its link to the department. */
  memberOf?: ReactNode
  /** The install dialog's own fields, between what it is and the folded lines. */
  slot?: ReactNode
  /** The folded lines: the tools, then the apps and checks. */
  folded?: ReactNode
  testId?: string
  ids?: PanelIds
}

export default function CatalogPanel({
  kind, variant, name, color, icon, framed, appKind, version, author, agents = 1, summary, description,
  features, facts = [], team, memberOf, slot, folded, testId = 'template-panel', ids = {},
}: CatalogPanelProps) {
  const card = variant === 'card'
  const text = summary?.trim() || description
  // An entry its catalog no longer keeps says so first, then what it does, then what it needs.
  // A card shows four rows in all; in full, at most six highlights and then every fact,
  // so what an entry needs is never cut by what it does.
  const highlights = features.filter(f => f && typeof f.text === 'string' && f.text.trim())
  const deprecated = facts.filter(f => f === DEPRECATED_FACT)
  const needs = facts.filter(f => f !== DEPRECATED_FACT)
  const rows = card
    ? [...deprecated, ...highlights, ...needs].slice(0, CARD_FEATURES)
    : [...deprecated, ...highlights.slice(0, MAX_FEATURES), ...needs]
  return (
    <div className="flex flex-col gap-3" data-testid={testId}>
      <div className="flex items-start gap-3">
        <CatalogMark title={name} src={icon} color={color} framed={framed} size={card ? 'card' : 'dialog'} />
        <div className="min-w-0 flex-1">
          <div className="flex items-center gap-2 min-w-0">
            <span className="text-sm font-semibold text-primary truncate">{name}</span>
            {kind === 'department' && (
              <span className={`${BADGE_BASE} ${BADGE_TONE.action} shrink-0`} data-testid="panel-badge">Department</span>
            )}
            {kind === 'app' && appKind && <CatalogAppBadge kind={appKind} />}
          </div>
          <div className="text-xs text-primary" data-testid="panel-what">{catalogWhatLine(kind, { agents, appKind })}</div>
          {(version || author) && (
            <div className="text-2xs text-tertiary">
              {version && `v${version}`}{version && author ? ' · ' : ''}{author}
            </div>
          )}
        </div>
      </div>
      {text && (
        <p className={card ? 'text-xs text-secondary line-clamp-2' : 'text-sm text-primary'} data-testid={ids.text ?? 'panel-text'}>{text}</p>
      )}
      {rows.length > 0 && (
        <FeatureList items={rows} size={card ? 'compact' : 'list'} testId={ids.features ?? 'panel-features'} />
      )}
      {!card && summary?.trim() && description && (
        <p className="text-xs text-secondary" data-testid={ids.description ?? 'panel-description'}>{description}</p>
      )}
      {team && (
        <div>
          <p className="text-xs font-medium text-secondary mb-1.5" data-testid="panel-team-title">
            {departmentAgentsTitle(team.members.length)}
          </p>
          <DepartmentTeam members={team.members} levels={team.levels} templates={team.colors} onOpen={team.onOpen} />
          {team.notes}
        </div>
      )}
      {memberOf}
      {slot}
      {!card && folded && (
        <div className="rounded-card border border-subtle p-3 space-y-3" data-testid="panel-folded">{folded}</div>
      )}
    </div>
  )
}

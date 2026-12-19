/**
 * A community catalog entry's mark and an app's badge, as the store's card,
 * the install dialogs and the Apps panels show them. The mark is the entry's
 * own picture, asked for only when the entry has one, with its first letter
 * otherwise and as the fallback: on the agent's or the department's own
 * colour when it has one, on the action colour else. A vendor's mark sits
 * on its white tile (`markTile`). The badge says an app's kind in one
 * coloured word: Shared for the team's one copy, in the agent accent of the
 * team's rows in the Apps strip, and Personal for one copy for each member,
 * in the action blue of a person's own rows.
 */

import { useState } from 'react'

import type { CommunityAppKind } from '../../api/communityAgents'
import { appKindBadge, appKindWords } from '../../lib/status/templateApps'
import { SCOPE } from '../../lib/visibility'
import { FRAMED_TILE } from './markTile'
import { Badge } from '../ui/SettingsControls'

/** `card`: the store's card. `dialog`: an install dialog. `row`: a panel's row. */
const BOX = {
  card: 'w-11 h-11 text-base',
  dialog: 'w-10 h-10 text-sm',
  row: 'w-8 h-8 text-sm',
} as const

export function CatalogMark({ title, src, color, framed = false, size = 'row' }: {
  title: string
  /** The entry's picture; none: the letter. */
  src?: string
  /** The letter's own colour (an agent's, a department's). */
  color?: string
  /** A vendor's mark on its white tile. */
  framed?: boolean
  size?: keyof typeof BOX
}) {
  // The picture that failed, by its address: another entry tries its own.
  const [failed, setFailed] = useState<string | null>(null)
  const box = `${BOX[size]} rounded-card shrink-0`
  if (src && failed !== src) {
    const img = (
      <img
        src={src}
        alt=""
        draggable={false}
        onError={() => setFailed(src)}
        className={framed ? 'w-full h-full object-contain' : `${box} object-cover bg-surface-muted`}
        data-testid="catalog-mark"
      />
    )
    return framed ? <span className={`${box} overflow-hidden flex items-center justify-center ${FRAMED_TILE}`}>{img}</span> : img
  }
  const letter = (title || '?').charAt(0).toUpperCase()
  if (color) {
    return (
      <span
        // eslint-disable-next-line otodock/no-raw-palette -- white initial on the entry's own colour
        className={`${box} flex items-center justify-center text-white font-semibold`}
        style={{ background: color }}
        aria-hidden="true"
        data-testid="catalog-mark-letter"
      >
        {letter}
      </span>
    )
  }
  return (
    <span
      className={`${box} flex items-center justify-center bg-action text-action-fg font-semibold`}
      aria-hidden="true"
      data-testid="catalog-mark-letter"
    >
      {letter}
    </span>
  )
}

/** An app's Shared or Personal badge. `explain` adds what it means behind an
 *  info button, where no line beside it says so (a catalog panel's own line
 *  does). */
export function CatalogAppBadge({ kind, explain = false }: { kind: CommunityAppKind; explain?: boolean }) {
  return (
    <Badge variant={kind === SCOPE.USER ? 'action' : 'agent'} className="shrink-0" testId="app-kind-badge"
      info={explain ? appKindWords(kind) : undefined}>
      {appKindBadge(kind)}
    </Badge>
  )
}

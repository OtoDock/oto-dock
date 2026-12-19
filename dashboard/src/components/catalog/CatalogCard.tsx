/**
 * The store's one card for every community catalog: the entry's panel
 * contracted (in full after Show details), the version it needs when this
 * OtoDock is too old for it, the catalog's own lines and the entry's status
 * lines, then one row of buttons. A too-old entry loses the `install` slot:
 * every button that would bring in the catalog's version (an Install, an
 * Update, a Reinstall, a request for either), since the server refuses that
 * version. The `actions` slot stays: what acts on what is installed here
 * already (Enable, a request for access, Cancel request).
 */

import { useState, type ReactNode } from 'react'
import { needsVersionLine } from '../../lib/status/catalogFacts'
import Button from '../ui/Button'
import { CARD } from '../ui/classes'
import CatalogPanel, { type CatalogPanelProps } from './CatalogPanel'

export default function CatalogCard({
  testId, panel, details = true, expanded, onToggle, lines, tooOld, needsTestId = 'catalog-needs', install, actions,
  below, replace,
}: {
  testId: string
  panel: Omit<CatalogPanelProps, 'variant'>
  /** Show details: the entry has more than the card shows. */
  details?: boolean
  /** Set with `onToggle` when the page holds the card's open state. */
  expanded?: boolean
  onToggle?: () => void
  /** The catalog's own lines and the entry's status lines; a function reads whether the card is open. */
  lines?: ReactNode | ((open: boolean) => ReactNode)
  /** This OtoDock is too old for the entry's catalog version. */
  tooOld?: { minVersion?: string | null } | null
  needsTestId?: string
  /** The buttons an entry too old for this OtoDock loses: all that bring in the catalog's version. */
  install?: ReactNode
  /** The buttons it keeps: all that act on what is installed here. */
  actions?: ReactNode
  /** Under the buttons: an install's progress, an error, a dialog. */
  below?: ReactNode
  /** In place of the panel: a department's member opened in place. */
  replace?: ReactNode
}) {
  const [own, setOwn] = useState(false)
  const open = expanded ?? own
  const toggle = onToggle ?? (() => setOwn(o => !o))
  const shownInstall = tooOld ? null : install
  return (
    <div className={`${CARD} p-4 flex flex-col gap-3`} data-testid={testId}>
      {replace ?? <CatalogPanel {...panel} variant={open ? 'full' : 'card'} />}
      {tooOld && (
        <p className="text-2xs text-status-danger-fg" data-testid={needsTestId}>{needsVersionLine(tooOld.minVersion)}</p>
      )}
      {typeof lines === 'function' ? lines(open) : lines}
      {(details || shownInstall || actions) && (
        <div className="flex flex-wrap items-center gap-2 mt-auto">
          {details && (
            <Button onClick={toggle}>{open ? 'Hide details' : 'Show details'}</Button>
          )}
          {shownInstall}
          {actions}
        </div>
      )}
      {below}
    </div>
  )
}

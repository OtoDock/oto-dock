/**
 * A catalog's cards in groups (`groupEntries`): a small heading per group
 * over its own grid, as the store's Departments section, or one grid with
 * no heading when no entry names a group. The grid is the store's: one
 * column on a phone, two at md, three at lg, each card at its own height.
 */

import { Fragment, type ReactNode } from 'react'
import { groupEntries } from './catalogGroups'

const GRID = 'grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-3 items-start'

export default function CatalogGroups<T>({ items, groupOf, render, keyOf, testId }: {
  items: T[]
  groupOf: (item: T) => string | null | undefined
  render: (item: T) => ReactNode
  keyOf: (item: T) => string
  /** The groups' test ids: `${testId}-${group key}`, `${testId}-other` for the rest. */
  testId: string
}) {
  const groups = groupEntries(items, groupOf)
  if (!groups) return <div className={GRID}>{items.map(i => <Fragment key={keyOf(i)}>{render(i)}</Fragment>)}</div>
  return (
    <div className="space-y-4">
      {groups.map(g => (
        <section key={g.key || '-'} aria-label={g.title} data-testid={`${testId}-${g.key || 'other'}`}>
          <h5 className="text-xs font-semibold text-secondary mb-2">{g.title}</h5>
          <div className={GRID}>{g.items.map(i => <Fragment key={keyOf(i)}>{render(i)}</Fragment>)}</div>
        </section>
      ))}
    </div>
  )
}

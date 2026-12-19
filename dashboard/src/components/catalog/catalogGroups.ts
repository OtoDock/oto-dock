/**
 * A catalog's entries in groups by a word the catalog writes on each (an
 * app's `category`, a skill's `group`), as the store's Departments section
 * groups agents. Pure: `CatalogGroups` draws what this returns.
 */

/** One group: its heading and its entries, in the catalog's order. */
export interface CatalogGroup<T> {
  key: string
  title: string
  items: T[]
}

/** The heading of the entries that carry no group, beside named ones. */
export const OTHER_GROUP = 'Other'

/** The entries by their group: named groups in the alphabet's order, the
 *  entries with none, or with the word "other" in any case, last under one
 *  "Other". Null when no entry names another group:
 *  the page then draws one grid with no heading, as a catalog without the
 *  word always looked. A word is trimmed and compared without capitals, and
 *  headed by its first spelling with a capital first letter. */
export function groupEntries<T>(items: T[], groupOf: (item: T) => string | null | undefined): CatalogGroup<T>[] | null {
  const named = new Map<string, CatalogGroup<T>>()
  const rest: T[] = []
  for (const item of items) {
    const word = (groupOf(item) ?? '').trim()
    const key = word.toLowerCase()
    // A catalog's own word "other" is the one group of the rest, not a second heading.
    if (!word || key === OTHER_GROUP.toLowerCase()) {
      rest.push(item)
      continue
    }
    let group = named.get(key)
    if (!group) {
      group = { key, title: word.charAt(0).toUpperCase() + word.slice(1), items: [] }
      named.set(key, group)
    }
    group.items.push(item)
  }
  if (named.size === 0) return null
  const out = [...named.values()].sort((a, b) => a.title.localeCompare(b.title))
  if (rest.length > 0) out.push({ key: '', title: OTHER_GROUP, items: rest })
  return out
}

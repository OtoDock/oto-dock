import { describe, expect, it } from 'vitest'
import { OTHER_GROUP, groupEntries } from '@/components/catalog/catalogGroups'

// ─── A catalog's entries in groups by the word the catalog writes on each
//     (an app's category, a skill's group): named groups in the alphabet's
//     order, the rest last under "Other", and no groups at all when no
//     entry names one ───

const e = (name: string, group?: string) => ({ name, group })
const shape = (items: { name: string; group?: string }[]) =>
  groupEntries(items, i => i.group)?.map(g => [g.title, g.items.map(i => i.name)])

describe('groupEntries', () => {
  it('orders the named groups by the alphabet and keeps the catalog’s order inside each', () => {
    expect(shape([e('a', 'productivity'), e('b', 'creative'), e('c', 'productivity'), e('d', 'creative')]))
      .toEqual([['Creative', ['b', 'd']], ['Productivity', ['a', 'c']]])
  })

  it('puts the entries with no group last, under Other', () => {
    expect(shape([e('a'), e('b', 'creative'), e('c', '  ')]))
      .toEqual([['Creative', ['b']], [OTHER_GROUP, ['a', 'c']]])
  })

  it('takes a catalog’s own word "other", in any case, into the one Other group', () => {
    expect(shape([e('a', 'Other'), e('b', 'creative'), e('c'), e('d', ' OTHER ')]))
      .toEqual([['Creative', ['b']], [OTHER_GROUP, ['a', 'c', 'd']]])
    expect(groupEntries([e('a', 'other'), e('b')], i => i.group)).toBeNull()
  })

  it('draws no group when no entry names one', () => {
    expect(groupEntries([e('a'), e('b', '')], i => i.group)).toBeNull()
  })

  it('reads a word trimmed and without capitals, headed by its first spelling', () => {
    expect(shape([e('a', ' creative '), e('b', 'Creative')])).toEqual([['Creative', ['a', 'b']]])
  })
})

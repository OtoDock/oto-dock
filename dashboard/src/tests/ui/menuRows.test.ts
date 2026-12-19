// @vitest-environment node
// A menu's destructive row is MENU_ITEM_DANGER (components/ui/classes.ts),
// never a row's shape typed again in the danger colours.
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

import { MENU_ITEM, MENU_ITEM_DANGER } from '@/components/ui/classes'
import { DASHBOARD } from '../../../design/build.mjs'

const SRC = join(DASHBOARD, 'src')

function sourceFiles(dir: string, out: string[] = []): string[] {
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    const p = join(dir, e.name)
    if (e.isDirectory()) {
      if (e.name !== 'tests') sourceFiles(p, out)
    } else if (/\.(ts|tsx)$/.test(e.name) && !/\.test\./.test(e.name)) {
      out.push(p)
    }
  }
  return out
}

// A menu row's width and padding, then the danger text and its hover, in one
// literal or in the next ones of a concatenation.
const HAND_DANGER_ROW =
  /w-full[^'"`]*?px-3 py-1\.5[\s\S]{0,200}?text-status-danger-fg[\s\S]{0,120}?hover:bg-status-danger-bg/

describe('menu rows', () => {
  it('the danger row is the menu row in the danger colours', () => {
    const shape = (s: string) => s.split(/\s+/).filter((w) => !/^(?:hover:)?(?:text|bg)-/.test(w))
    expect(shape(MENU_ITEM_DANGER)).toEqual(shape(MENU_ITEM).filter((w) => w !== 'hover:text-primary'))
    expect(MENU_ITEM_DANGER).toContain('text-status-danger-fg')
    expect(MENU_ITEM_DANGER).toContain('hover:bg-status-danger-bg')
  })

  it('no menu types its danger row by hand', () => {
    const hand = sourceFiles(SRC)
      .filter((f) => !f.endsWith(join('components', 'ui', 'classes.ts')))
      .filter((f) => HAND_DANGER_ROW.test(readFileSync(f, 'utf8')))
      .map((f) => f.slice(SRC.length + 1))
      .sort()
    expect(hand).toEqual([])
  })
})

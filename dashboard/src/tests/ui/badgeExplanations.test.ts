// @vitest-environment node
// A badge that needs an explanation carries an InfoTip after it, which a tap
// opens on a phone, never a `title`, which only a mouse's hover shows.
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it } from 'vitest'

import { DASHBOARD } from '../../../design/build.mjs'

const SRC = join(DASHBOARD, 'src')

function sourceFiles(dir: string, out: string[] = []): string[] {
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    const p = join(dir, e.name)
    if (e.isDirectory()) {
      if (e.name !== 'tests') sourceFiles(p, out)
    } else if (/\.tsx$/.test(e.name) && !/\.test\./.test(e.name)) {
      out.push(p)
    }
  }
  return out
}

// The names a file gives a badge's classes: a constant whose value names
// `BADGE_BASE` or `BADGE_TONE`, or another such constant (`CHIP_ACTION` from
// `CHIP`).
function badgeConstants(text: string): string[] {
  const defs = [...text.matchAll(/\bconst\s+([A-Z][A-Z0-9_]*)\s*(?::[^=]+)?=\s*([^\n]*)/g)]
  const names = new Set<string>()
  for (let grew = true; grew;) {
    grew = false
    for (const [, name, value] of defs) {
      if (names.has(name)) continue
      if (/BADGE_(?:BASE|TONE)/.test(value) || [...names].some((n) => new RegExp(`\\b${n}\\b`).test(value))) {
        names.add(name)
        grew = true
      }
    }
  }
  return [...names]
}

// A span's opening tag that names a badge's classes and a title, in either
// order. A tag holds no `>` until it closes (an arrow function would, and no
// badge's tag has one).
function titledBadge(names: string[]): RegExp {
  const cls = `(?:BADGE_(?:BASE|TONE)${names.map((n) => `|\\b${n}\\b`).join('')})`
  return new RegExp(`<span\\b[^>]*?(?:${cls}[^>]*?\\btitle=|\\btitle=[^>]*?${cls})`, 'g')
}

// A titled span around the `Badge` component.
const TITLED_WRAPPER = /<span\b[^>]*?\btitle=[^>]*>\s*<Badge\b/g

describe('badge explanations', () => {
  it('no badge explains itself by a hover title alone', () => {
    const titled: string[] = []
    for (const file of sourceFiles(SRC)) {
      const text = readFileSync(file, 'utf8')
      for (const _ of text.matchAll(titledBadge(badgeConstants(text)))) titled.push(file.slice(SRC.length + 1))
      for (const _ of text.matchAll(TITLED_WRAPPER)) titled.push(file.slice(SRC.length + 1))
    }
    expect(titled).toEqual([])
  })

  it('sees a badge whose classes come through a constant, and a titled span around a Badge', () => {
    const text = [
      'const CHIP = `${BADGE_BASE} px-1.5`',
      'const CHIP_ACTION = `${CHIP} ${BADGE_TONE.action}`',
      '<span className={CHIP_ACTION} title="Hosted by OtoDock">Platform-managed</span>',
      '<span title="Last checked a minute ago"><Badge variant="success">ok</Badge></span>',
    ].join('\n')
    expect(badgeConstants(text).sort()).toEqual(['CHIP', 'CHIP_ACTION'])
    expect([...text.matchAll(titledBadge(badgeConstants(text)))]).toHaveLength(1)
    expect([...text.matchAll(TITLED_WRAPPER)]).toHaveLength(1)
  })
})

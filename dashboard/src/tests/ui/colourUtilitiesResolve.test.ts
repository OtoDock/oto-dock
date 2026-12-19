// @vitest-environment node
// Tailwind 4 drops a utility it does not know without a word, so a renamed
// or misspelled colour token would silently paint nothing. This compiles
// every colour-like class in src/ with Tailwind's own design system, loaded
// from index.css, and fails on any that does not compile.
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { __unstable__loadDesignSystem } from '@tailwindcss/node'
import { beforeAll, describe, expect, it } from 'vitest'

import { DASHBOARD } from '../../../design/build.mjs'

const SRC = join(DASHBOARD, 'src')

// Strings that look like a colour utility but are not classes.
const NOT_CLASSES = new Set([
  'transition:border-color', // an inline style string (agents map)
  'from-image', // createImageBitmap's imageOrientation option
])

const COLOUR_PREFIX =
  '(?:bg|text|border|border-[trblxyse]|ring|ring-offset|from|via|to|fill|stroke|outline|decoration|divide|placeholder|caret|accent|shadow|inset-shadow|drop-shadow)'
const CANDIDATE = new RegExp(
  `^(?:[a-z0-9-]+:|\\[[^\\]]+\\]:)*!?-?${COLOUR_PREFIX}-(?:[a-z][a-z0-9-]*|\\[[^\\]]+\\])(?:\\/[0-9]+|\\/\\[[^\\]]+\\])?!?$`,
)

function sourceFiles(dir: string, out: string[] = []): string[] {
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    const p = join(dir, e.name)
    if (e.isDirectory()) {
      if (e.name !== 'tests') sourceFiles(p, out)
    } else if (/\.(ts|tsx)$/.test(e.name) && !/\.test\./.test(e.name) && !e.name.endsWith('.d.ts')) {
      out.push(p)
    }
  }
  return out
}

/** Every whitespace-separated word of every string literal in a file
 *  (comment lines dropped first: an apostrophe in prose is not a quote). */
function words(text: string): string[] {
  const out: string[] = []
  const code = text
    .replace(/\/\*[\s\S]*?\*\//g, ' ')
    .split('\n')
    .filter((line) => !/^\s*\/\//.test(line))
    .join('\n')
  for (const m of code.matchAll(/'([^'\n]*)'|"([^"\n]*)"|`([^`]*)`/g)) {
    const s = (m[1] ?? m[2] ?? m[3] ?? '').replace(/\$\{[^}]*\}/g, ' ')
    out.push(...s.split(/\s+/))
  }
  return out
}

type DesignSystem = Awaited<ReturnType<typeof __unstable__loadDesignSystem>>
let ds: DesignSystem
const sites = new Map<string, Set<string>>()
let filesRead = 0

beforeAll(async () => {
  ds = await __unstable__loadDesignSystem(readFileSync(join(SRC, 'index.css'), 'utf8'), { base: SRC })
  for (const file of sourceFiles(SRC)) {
    filesRead += 1
    for (const w of words(readFileSync(file, 'utf8'))) {
      if (!CANDIDATE.test(w) || NOT_CLASSES.has(w)) continue
      if (!sites.has(w)) sites.set(w, new Set())
      sites.get(w)!.add(file.slice(SRC.length + 1))
    }
  }
}, 60_000)

describe('colour utilities', () => {
  // A floor that proves the scan reads the sources: the files it read. The
  // classes it finds fall by design (the semantic names collapse many palette
  // classes into few), so their floor only proves the reading found words.
  it('reads the sources and finds the candidates', () => {
    expect(filesRead).toBeGreaterThan(500)
    expect(sites.size).toBeGreaterThan(50)
  })

  it('compiles every colour-like class in src/', () => {
    const candidates = [...sites.keys()]
    const css = ds.candidatesToCss(candidates)
    const unknown = candidates
      .filter((_, i) => !css[i])
      .map((c) => `${c} (${[...sites.get(c)!].slice(0, 3).join(', ')})`)
    expect(unknown).toEqual([])
  })

  // The alias names (the `alias` group of tokens.json) and the brand's fill
  // names stay defined for an app an agent wrote, and no screen reads them:
  // the brand is the mark's alone (`brand-mark`).
  it('reads no alias name and no brand colour but the mark', () => {
    const tokens = JSON.parse(readFileSync(join(DASHBOARD, 'design', 'tokens.json'), 'utf8'))
    const retired = new Set([
      ...Object.keys(tokens.alias).filter((k) => !k.startsWith('$')),
      'brand', 'brand-hover', 'brand-subtle',
    ])
    const colourName = (c: string) => c
      .replace(/^(?:[a-z0-9-]+:|\[[^\]]+\]:)*!?-?/, '')
      .replace(new RegExp(`^${COLOUR_PREFIX}-`), '')
      .replace(/\/(?:[0-9]+|\[[^\]]+\])!?$/, '')
    const readers: string[] = []
    for (const [c, files] of sites) {
      if (retired.has(colourName(c))) readers.push(...[...files].map((f) => `${f}: ${c}`))
    }
    for (const w of readFileSync(join(SRC, 'index.css'), 'utf8').split(/[\s;{},]+/)) {
      const c = w.replace(/^\./, '')
      if (CANDIDATE.test(c) && retired.has(colourName(c))) readers.push(`index.css: ${c}`)
    }
    expect(readers.sort()).toEqual([])
  })

  it('defines the semantic families and the alias names', () => {
    const must = [
      'bg-surface-card', 'bg-surface-overlay', 'text-primary', 'text-tertiary', 'text-link',
      'border-subtle', 'border-strong', 'divide-subtle', 'bg-action', 'hover:bg-action-hover',
      'text-action-fg', 'bg-status-warning-bg', 'text-status-danger-fg', 'bg-accent-agent-solid',
      'bg-glass-fill', 'ring-focus-ring', 'shadow-elevation-3', 'bg-p-bg', 'text-p-text-light',
      'border-p-border-light', 'bg-brand', 'bg-brand-surface', 'hover:bg-p-bg-hover', 'text-p-primary',
    ]
    const css = ds.candidatesToCss(must)
    expect(must.filter((_, i) => !css[i])).toEqual([])
  })
})

describe('forced colours', () => {
  // The fills are dropped in a forced-colour mode: the surfaces and the
  // buttons on a fill keep an edge, never at the cost of the focus ring.
  it('frames the buttons and links on a fill that carries text, minus a focused one and the chosen segment', () => {
    const css = readFileSync(join(SRC, 'index.css'), 'utf8')
    const block = css.slice(css.indexOf('@media (forced-colors: active)'))
    const rule = block.match(/:is\(button, a\):is\(([^)]*)\)([^{]*)\{/)
    expect(rule).not.toBeNull()
    expect(rule![1].split(',').map((s) => s.trim())).toEqual(['.bg-action', '.bg-status-danger-fill', '.bg-accent-agent-fill'])
    expect(rule![2]).toContain(':not([aria-pressed="true"])')
    expect(rule![2]).toContain(':not(:focus-visible)')
  })

  it('gives every focused control a Highlight outline, outside any layer', () => {
    const css = readFileSync(join(SRC, 'index.css'), 'utf8')
    const start = css.indexOf('@media (forced-colors: active)')
    const before = css.slice(0, start)
    expect(before.split('{').length).toBe(before.split('}').length)
    const block = css.slice(start)
    const focus = block.match(/\n\s*:focus-visible\s*\{([^}]*)\}/)
    expect(focus).not.toBeNull()
    expect(focus![1]).toMatch(/outline:\s*2px solid Highlight/)
  })
})

describe('scales', () => {
  it('uses Tailwind\'s radius scale', () => {
    expect(ds.resolveThemeValue('--radius-lg')).toBe('0.5rem')
    expect(ds.resolveThemeValue('--radius-md')).toBe('0.375rem')
    expect(ds.resolveThemeValue('--radius-xl')).toBe('0.75rem')
    expect(ds.candidatesToCss(['rounded-lg'])[0]).toContain('border-radius: 0.5rem')
  })

  it('has no bare `rounded` left in src/', () => {
    const bare: string[] = []
    for (const file of sourceFiles(SRC)) {
      if (words(readFileSync(file, 'utf8')).includes('rounded')) bare.push(file.slice(SRC.length + 1))
    }
    expect(bare).toEqual([])
  })

  it('names the two small text sizes and the three faces', () => {
    const [xs2, xs3] = ds.candidatesToCss(['text-2xs', 'text-3xs'])
    expect(xs2).toContain('0.6875rem')
    expect(xs3).toContain('0.625rem')
    expect(ds.resolveThemeValue('--font-sans')).toMatch(/^Manrope,/)
    expect(ds.resolveThemeValue('--font-display')).toMatch(/^Comfortaa,/)
    expect(ds.resolveThemeValue('--font-mono')).toMatch(/^"JetBrains Mono",/)
  })

  it('names the durations and the control heights', () => {
    const css = ds.candidatesToCss(['duration-fast', 'duration-slow', 'ease-standard', 'h-control-md', 'rounded-control'])
    expect(css.every(Boolean)).toBe(true)
  })
})

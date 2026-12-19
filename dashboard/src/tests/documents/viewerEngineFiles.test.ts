// @vitest-environment node
// The PDF viewer's engine as it ships: the files the page loads build no code
// from a file, the data copied beside them holds no WebAssembly, no scripting
// sandbox and no GPL font, each group keeps its licence, and the pin is exact.
import { createHash } from 'node:crypto'
import { globSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import path from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'
import { precompressDir } from '../../../build/precompress'
import { PDFJS_DATA_FILES, pdfjsCopyTargets, pdfjsDataDir, pdfjsVersion } from '../../../build/pdfjsData'

const ROOT = path.resolve(__dirname, '../../..')
const ENGINE = path.join(ROOT, 'node_modules/pdfjs-dist')
/** The engine's files a source names for the page, types aside: an import, a
 * lazy one or an address. */
const named = (source: string) => [...source
  .replace(/^import type [\s\S]*?from '[^']*'$/gm, '')
  .matchAll(/['"`]pdfjs-dist\/([^'"`?]+)(?:\?\w+)?['"`]/g)].map((m) => m[1])
/** What the page bundles and the two workers it names, by the file that does. */
const NAMED = globSync('src/**/*.{ts,tsx}', { cwd: ROOT }).filter((f) => !f.startsWith('src/tests/'))
  .map((f) => ({ file: f, engine: named(readFileSync(path.join(ROOT, f), 'utf8')) })).filter((s) => s.engine.length)
const SHIPPED = NAMED.flatMap((s) => s.engine)

/** Every call of a code-building function in a script: `eval(...)` and
 * `Function(...)`, with or without `new`. */
function codeBuilders(source: string): string[] {
  const found: string[] = []
  const re = /(^|[^A-Za-z0-9_$.])(eval|Function)\(/g
  for (let m = re.exec(source); m; m = re.exec(source)) {
    const start = m.index + m[1].length
    const close = source.indexOf(')', start)
    found.push(source.slice(start, close < 0 ? start + 40 : Math.min(close + 1, start + 40)))
  }
  return found
}

describe('the engine the page loads', () => {
  it('is the legacy build, and its two workers, named in one file alone', () => {
    expect(NAMED.map((s) => s.file)).toEqual(['src/components/viewer/pdfEngine.ts'])
    expect(SHIPPED).toEqual(['legacy/build/pdf.mjs', 'legacy/build/pdf.worker.min.mjs', 'legacy/build/pdf.renderer.min.mjs'])
  })

  it.each(SHIPPED)('%s builds no code at run time', (file) => {
    const source = readFileSync(path.join(ENGINE, file), 'utf8')
    // The one call allowed: core-js's search for the global object, a fixed
    // string reached only where `globalThis` is missing.
    expect(codeBuilders(source).filter((c) => !/^Function\((["'])return this\1\)$/.test(c))).toEqual([])
  })

  it('finds every way a source names an engine file, and no type', () => {
    expect(named([
      "import type { PDFPageProxy } from 'pdfjs-dist/legacy/build/pdf.mjs'", "import * as a from 'pdfjs-dist/build/a.mjs'",
      "import b from 'pdfjs-dist/build/b.mjs?url'", "const c = await import('pdfjs-dist/build/c.mjs')", "import 'pdfjs-dist/build/d.mjs'",
      "const e = new URL(\"pdfjs-dist/build/e.mjs\", import.meta.url)", "export * from 'pdfjs-dist/build/f.mjs'",
    ].join('\n'))).toEqual(['build/a.mjs', 'build/b.mjs', 'build/c.mjs', 'build/d.mjs', 'build/e.mjs', 'build/f.mjs'])
  })

  it('finds a code-building call when one is there', () => {
    expect(codeBuilders('a=new Function(b);c=eval(d);e.eval(f);g=Function("return this")()')).toEqual([
      'Function(b)', 'eval(d)', 'Function("return this")',
    ])
  })
})

describe('the engine data copied into the build', () => {
  const copied = PDFJS_DATA_FILES.flatMap((f) => globSync(f.src, { cwd: ENGINE }))

  it('holds no WebAssembly, no scripting sandbox, no colour profile and no Liberation font', () => {
    expect(copied.length).toBeGreaterThan(100)
    expect(copied.filter((f) => /\.wasm$|quickjs|\.icc$|Liberation/i.test(f))).toEqual([])
  })

  it('is these files and no others: a new one of a later version is looked at here', () => {
    // The character maps (168 and their licence), the Foxit fonts, the plain-script decoders.
    const others = copied.filter((f) => !f.startsWith('cmaps/')).sort()
    expect(others).toEqual([
      'LICENSE',
      'standard_fonts/FoxitDingbats.pfb', 'standard_fonts/FoxitFixed.pfb', 'standard_fonts/FoxitFixedBold.pfb',
      'standard_fonts/FoxitFixedBoldItalic.pfb', 'standard_fonts/FoxitFixedItalic.pfb', 'standard_fonts/FoxitSerif.pfb',
      'standard_fonts/FoxitSerifBold.pfb', 'standard_fonts/FoxitSerifBoldItalic.pfb', 'standard_fonts/FoxitSerifItalic.pfb',
      'standard_fonts/FoxitSymbol.pfb', 'standard_fonts/LICENSE_FOXIT',
      'wasm/LICENSE_JBIG2', 'wasm/LICENSE_OPENJPEG', 'wasm/LICENSE_PDFJS_JBIG2', 'wasm/LICENSE_PDFJS_OPENJPEG',
      'wasm/jbig2_nowasm_fallback.js', 'wasm/openjpeg_nowasm_fallback.js',
    ])
    const maps = copied.filter((f) => f.startsWith('cmaps/')).sort()
    expect(maps.filter((f) => !/^cmaps\/([A-Za-z0-9-]+\.bcmap|LICENSE)$/.test(f))).toEqual([])
    expect(createHash('sha256').update(maps.join('\n')).digest('hex')).toBe('868a986ede4caadf9d226fd68a693b06b1aad0ed18dbd716fa4b3fc53f4b06d2')
  })

  it('keeps each group beside its licence', () => {
    for (const dir of ['cmaps', 'standard_fonts', 'wasm']) {
      const group = copied.filter((f) => f.startsWith(`${dir}/`))
      expect(group.some((f) => /LICEN[CS]E/.test(f)), dir).toBe(true)
    }
    expect(copied).toContain('LICENSE')
    expect(copied).toEqual(expect.arrayContaining([
      'wasm/jbig2_nowasm_fallback.js', 'wasm/openjpeg_nowasm_fallback.js',
      'standard_fonts/FoxitSerif.pfb', 'standard_fonts/FoxitDingbats.pfb',
    ]))
  })

  it('goes to a folder named by the installed version, beneath the hashed assets', () => {
    const version = pdfjsVersion(ROOT)
    expect(pdfjsDataDir(version)).toBe(`assets/pdfjs-${version}`)
    for (const t of pdfjsCopyTargets(ROOT)) {
      expect(t.dest.startsWith(`assets/pdfjs-${version}`)).toBe(true)
      expect(t.src.startsWith('node_modules/pdfjs-dist/')).toBe(true)
    }
  })
})

describe('the pin', () => {
  it('is exact, and the lockfile holds the same version', () => {
    const pkg = JSON.parse(readFileSync(path.join(ROOT, 'package.json'), 'utf8')) as { dependencies: Record<string, string> }
    const lock = JSON.parse(readFileSync(path.join(ROOT, 'package-lock.json'), 'utf8')) as {
      packages: Record<string, { version?: string }>
    }
    const pinned = pkg.dependencies['pdfjs-dist']
    expect(pinned).toMatch(/^\d+\.\d+\.\d+$/)
    expect(lock.packages['node_modules/pdfjs-dist']?.version).toBe(pinned)
    expect(pdfjsVersion(ROOT)).toBe(pinned)
  })
})

describe('the engine files are precompressed', () => {
  let dir = ''
  afterEach(() => { if (dir) rmSync(dir, { recursive: true, force: true }) })

  it('writes the siblings of a module script', async () => {
    dir = mkdtempSync(path.join(tmpdir(), 'viewer-precompress-'))
    writeFileSync(path.join(dir, 'pdf.worker.min-AbCdEfGh.mjs'), 'export const a = 1;\n'.repeat(200))
    expect(await precompressDir(dir)).toEqual([
      path.join(dir, 'pdf.worker.min-AbCdEfGh.mjs.br'),
      path.join(dir, 'pdf.worker.min-AbCdEfGh.mjs.gz'),
    ])
  })
})

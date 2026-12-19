// @vitest-environment node
// The dashboard's list of what it hides on a hosted install
// (cloudHidden.json) matches its code: every file that reads the flag is
// listed with its count of reads. The server's half (every listed setting
// and route refused there) is proxy/tests/auth/test_cloud_walls.py.
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join, relative, sep } from 'node:path'
import ts from 'typescript'
import { describe, expect, it } from 'vitest'

import hidden from './cloudHidden.json'

const SRC = join(__dirname, '..')
// The flag's names in code: the field, a local name taken from it, and the
// catalog's mark. Comments, strings and JSX text never count.
const NAMES = new Set(['cloud', 'cloudManaged'])
const RULE =
  'A control the dashboard hides on the cloud lists its settings and routes in ' +
  'src/lib/cloudHidden.json, and the server refuses each (proxy/tests/auth/test_cloud_walls.py). ' +
  'A control added inside a block that is already hidden adds no read: list it there too.'

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name)
    if (statSync(path).isDirectory()) return name === 'tests' ? [] : sources(path)
    if (!/\.(ts|tsx)$/.test(name) || /\.test\.(ts|tsx)$/.test(name)) return []
    return [path]
  })
}

function flagReads(text: string, fileName: string): number {
  const source = ts.createSourceFile(fileName, text, ts.ScriptTarget.Latest, true,
    fileName.endsWith('.tsx') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  let count = 0
  const visit = (node: ts.Node) => {
    if (ts.isIdentifier(node) && NAMES.has(node.text)) count += 1
    ts.forEachChild(node, visit)
  }
  visit(source)
  return count
}

describe('the list of what the dashboard hides on a hosted install', () => {
  const listed = hidden.files as Record<string, { uses: number }>
  const counted = new Map<string, number>()
  for (const path of sources(SRC)) {
    const reads = flagReads(readFileSync(path, 'utf8'), path)
    if (reads) counted.set(relative(SRC, path).split(sep).join('/'), reads)
  }

  it('lists every file that reads the flag, with its count', () => {
    for (const [file, reads] of counted) {
      expect(listed[file]?.uses, `${file} reads the flag ${reads} time(s). ${RULE}`).toBe(reads)
    }
  })

  it('lists no file that no longer reads it', () => {
    for (const file of Object.keys(listed)) {
      expect(counted.has(file), `${file} reads the flag no more: remove its entry. ${RULE}`).toBe(true)
    }
  })

  it('counts code only', () => {
    expect(flagReads('// a cloud\nconst a = "cloud"\nconst b = <i>cloud</i>', 'x.tsx')).toBe(0)
    expect(flagReads('const cloud = !!config?.cloud; if (cloud) x(d.cloudManaged)', 'x.ts')).toBe(4)
  })
})

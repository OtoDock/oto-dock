// The find bar finds each word of its query where a word of the text starts,
// as the sidebar's search does, so a chat the search found shows its matches.
// It builds no lookbehind (a WebKit before 16.4, where the iOS app still runs,
// cannot), and nothing it does throws.
import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect, vi, afterEach } from 'vitest'
import { countFinds, findTermsFor, splitFinds } from '@/lib/chat/findMatcher'

const matches = (text: string, query: string) => splitFinds(text, query).filter((_, i) => i % 2 === 1)

describe('the find bar matcher', () => {
  it('finds each word as the start of a word, to the word\'s end', () => {
    const text = 'Running the tests, then the tested build ran.'
    expect(matches(text, 'run tests')).toEqual(['Running', 'tests'])
    expect(countFinds(text, 'test')).toBe(2)
    expect(splitFinds(text, 'run tests').join('')).toBe(text)
  })

  it('never matches inside a word', () => {
    expect(countFinds('a rerun and a prerun', 'run')).toBe(0)
    expect(matches('prerun, run', 'run')).toEqual(['run'])
  })

  it('reads letters of every script and any case, and a character beyond one unit', () => {
    expect(countFinds('Ο ΠΡΟΫΠΟΛΟΓΙΣΜΟΣ και ο προϋπολογισμός', 'προϋπολογ')).toBe(2)
    expect(matches('😀run 𝐚run', 'run')).toEqual(['run'])
  })

  it('ignores accents, capitals and the final sigma, and cuts the text as it is written', () => {
    expect(matches('Καλημέρα σε όλους', 'καλημερα')).toEqual(['Καλημέρα'])
    expect(matches('Un Café crème', 'cafe CREME')).toEqual(['Café', 'crème'])
    expect(matches('ΕΝΑΣ ΣΟΦΟΣ και ένας σοφός', 'σοφος')).toEqual(['ΣΟΦΟΣ', 'σοφός'])
    expect(matches('the cafe on the corner', 'café')).toEqual(['cafe'])
    // A letter and its accent written as two characters is one letter.
    expect(matches('cafe\u0301 noir', 'café')).toEqual(['cafe\u0301'])
    const text = 'Η αναφορά για το Café, ΣΟΦΟΣ!'
    expect(splitFinds(text, 'αναφορα cafe σοφος').join('')).toBe(text)
    expect(countFinds('a rerun and a prérun', 'run')).toBe(0)
  })

  it('folds the letters the search folds, and keeps the signs that are parts of letters', () => {
    expect(matches('Le cœur de la Straße à Łódź', 'coeur strasse lodz')).toEqual(['cœur', 'Straße', 'Łódź'])
    // A Devanagari vowel sign is part of its letter: no match without it.
    expect(countFinds('हिंदी में', 'हद')).toBe(0)
    expect(countFinds('हिंदी में', 'हिंदी')).toBe(1)
  })

  it('takes the query as words, never as a pattern', () => {
    expect(countFinds('cost (a+b) and a+b', 'a+b')).toBe(2)
    expect(splitFinds('anything', '   ')).toEqual(['anything'])
    expect(countFinds('anything', '')).toBe(0)
  })
})

describe('the matcher on a long run of characters', () => {
  afterEach(() => { vi.unstubAllGlobals() })

  it('reads a run with no break once, however many matches inside it are refused', () => {
    const Native = RegExp
    const counted = { calls: 0, read: 0 }
    class Counting extends Native {
      exec(text: string) {
        const m = super.exec(text)
        counted.calls++
        counted.read += m ? m[0].length : 0
        return m
      }
    }
    vi.stubGlobal('RegExp', Counting)
    const run = 'x' + 'a1'.repeat(50_000)   // 'a' starts inside the run at every second place
    expect(countFinds(run, 'a')).toBe(0)
    expect(counted.calls).toBeLessThanOrEqual(4)
    expect(counted.read).toBeLessThanOrEqual(2 * run.length)
    // Each break starts a run of its own; none is read more than once.
    counted.calls = 0
    counted.read = 0
    const runs = 'xa '.repeat(1000)
    expect(countFinds(runs, 'a')).toBe(0)
    expect(counted.read).toBeLessThanOrEqual(2 * runs.length)
  })

  it('still finds a word start right after a refused run, and a symbol that starts no word', () => {
    expect(matches('xrun run', 'run')).toEqual(['run'])
    expect(matches('xa+b', 'a+b b')).toEqual(['b'])
    expect(matches('a+b +b', '+b')).toEqual(['+b'])
    expect(matches('𝐚run run', 'run')).toEqual(['run'])
  })
})

describe('the matcher on an older browser', () => {
  afterEach(() => { vi.unstubAllGlobals() })

  it('builds no lookbehind, the module itself included', () => {
    const here = path.dirname(fileURLToPath(import.meta.url))
    const source = readFileSync(path.resolve(here, '..', '..', 'lib', 'chat', 'findMatcher.ts'), 'utf8')
    expect(source).not.toMatch(/\(\?<[=!]/)
  })

  it('finds on a browser that cannot build a lookbehind (WebKit before 16.4)', () => {
    const Native = RegExp
    class OldWebKit extends Native {
      constructor(source: string | RegExp, flags?: string) {
        if (/\(\?<[=!]/.test(String(source))) throw new SyntaxError('Invalid regular expression: invalid group specifier name')
        super(source, flags)
      }
    }
    vi.stubGlobal('RegExp', OldWebKit)
    expect(matches('Running the tests, then the tested build ran.', 'run tests')).toEqual(['Running', 'tests'])
    expect(countFinds('a rerun and a prerun', 'run')).toBe(0)
  })

  it('finds nothing and throws nothing when no pattern can be built', () => {
    const Native = RegExp
    class Refuses extends Native {
      constructor(source: string | RegExp, flags?: string) {
        if (typeof source === 'string') throw new SyntaxError('Invalid regular expression')
        super(source, flags)
      }
    }
    vi.stubGlobal('RegExp', Refuses)
    expect(splitFinds('run the tests', 'run')).toEqual(['run the tests'])
    expect(countFinds('run the tests', 'run')).toBe(0)
  })
})

describe('findTermsFor', () => {
  const mark = (w: string) => `\u0002${w}\u0003`
  it('adds each marked word no query word starts, once', () => {
    expect(findTermsFor('running', `we ${mark('run')} and ${mark('ran')}, ${mark('RUN')}`)).toBe('running run ran')
    expect(findTermsFor('run', `the ${mark('running')} job`)).toBe('run')
  })
  it('keeps the query alone without a snippet, and drops the marks\' punctuation', () => {
    expect(findTermsFor('deploy now', undefined)).toBe('deploy now')
    expect(findTermsFor('deploy', `${mark('(deployed),')}`)).toBe('deploy')
    expect(findTermsFor('ship', `${mark('"shipped"')}`)).toBe('ship')
    expect(findTermsFor('go', `${mark('went.')}`)).toBe('go went')
  })
  it('adds no marked word a query word starts once both are folded', () => {
    expect(findTermsFor('καλημερα cafe', `${mark('Καλημέρα')} και ${mark('Café')}`)).toBe('καλημερα cafe')
    expect(findTermsFor('σοφος', `ο ${mark('ΣΟΦΟΣ')}`)).toBe('σοφος')
  })
})

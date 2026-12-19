/**
 * A role's chip is one quiet colour for every role: the word says the role,
 * and no role wears a status or an accent.
 */
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'

import { BADGE_BASE, BADGE_TONE } from '@/components/ui/classes'

const auth = vi.hoisted(() => ({ role: 'admin' }))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { name: 'Ada', role: auth.role }, logout: () => {} }),
}))

import { AccountFooter } from '@/components/settings/AccountFooter'
import { DASHBOARD } from '../../../design/build.mjs'

describe('the role chip', () => {
  it.each(['admin', 'creator', 'member'])('wears the quiet tone for %s', (role) => {
    auth.role = role
    render(<AccountFooter />)
    const chip = screen.getByText(role[0].toUpperCase() + role.slice(1))
    expect(chip.className).toBe(`${BADGE_BASE} ${BADGE_TONE.neutral}`)
  })
})

// A role's word in a chip drawn by hand: a badge's classes or a `Badge`
// right before `{u.role}`, `{role}` or `{roleLabel(...)}`. Every role chip is
// a `RoleChip`, which has no tone to choose.
const HAND_ROLE_CHIP = /<(?:span\b[^>]*BADGE_|Badge\b)[^>]*>\s*\{\s*(?:(?:[\w.]+\.)?role\s*\}|roleLabel\()/g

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

describe('every role chip', () => {
  const SRC = join(DASHBOARD, 'src')
  it('is a RoleChip, never a badge with a tone of its own', () => {
    const hand: string[] = []
    for (const file of sourceFiles(SRC)) {
      for (const _ of readFileSync(file, 'utf8').matchAll(HAND_ROLE_CHIP)) hand.push(file.slice(SRC.length + 1))
    }
    expect(hand).toEqual([])
  })

  it('sees a role chip drawn by hand', () => {
    const text = [
      '<span className={`${BADGE_BASE} ${u.role === "admin" ? BADGE_TONE.danger : BADGE_TONE.neutral}`}>{u.role}</span>',
      '<Badge variant="danger">{roleLabel(user.role)}</Badge>',
      '<RoleChip>{u.role}</RoleChip>',
    ].join('\n')
    expect([...text.matchAll(HAND_ROLE_CHIP)]).toHaveLength(2)
  })
})

import { describe, expect, it } from 'vitest'
import {
  DEPRECATED_FACT, TRUST_FACT, catalogWhatLine, needsVersionLine, skillFacts, toolFacts,
} from '@/lib/status/catalogFacts'

// ─── The catalogs' plain lines: what an entry is, what a tool or a skill
//     package needs (one icon row each, where chips stood), and the line of
//     an entry this OtoDock is too old for ───

const tool = {
  requires_credentials: false, assignment_mode: 'auto', trust: 'third-party' as const, patched: false, deprecated: false,
}

describe('the facts of a tool', () => {
  it('gives each flag its sentence and icon', () => {
    expect(toolFacts({ ...tool, requires_credentials: true })).toContainEqual({ icon: 'key', text: 'Each person connects their own account.' })
    expect(toolFacts({ ...tool, assignment_mode: 'explicit' })).toContainEqual({ icon: 'machine', text: 'An admin sets it up before agents can use it.' })
    expect(toolFacts({ ...tool, patched: true })).toContainEqual({ icon: 'sparkle', text: 'Changed by OtoDock to work here.' })
    expect(toolFacts(tool).map(f => f.text)).toEqual(['From the community. It follows its own project.'])
  })

  it('says who stands behind it by its tier, a missing tier as the community', () => {
    expect(toolFacts({ ...tool, trust: 'first-party' })).toContainEqual({ icon: 'shield', text: 'Made by OtoDock.' })
    expect(toolFacts({ ...tool, trust: 'maintained' })).toContainEqual({ icon: 'shield', text: TRUST_FACT.maintained })
    expect(toolFacts({ ...tool, trust: undefined })).toContainEqual({ icon: 'shield', text: TRUST_FACT['third-party'] })
  })

  it('puts an entry its catalog no longer keeps first', () => {
    expect(toolFacts({ ...tool, deprecated: true, requires_credentials: true })[0]).toBe(DEPRECATED_FACT)
  })
})

describe('the facts of a skill package', () => {
  it('says it brings scripts, and never a trust line', () => {
    expect(skillFacts({ has_scripts: true })).toEqual([{ icon: 'document', text: 'Brings scripts the agent can run.' }])
    expect(skillFacts({})).toEqual([])
    expect(skillFacts({ deprecated: true })).toEqual([DEPRECATED_FACT])
  })
})

describe('the line under an entry’s name', () => {
  it('says what each kind is', () => {
    expect(catalogWhatLine('agent')).toBe('One agent, installed on its own.')
    expect(catalogWhatLine('department', { agents: 3 })).toBe('3 agents, installed together as one team.')
    expect(catalogWhatLine('app', { appKind: 'agent' })).toBe('One for the team.')
    expect(catalogWhatLine('app', { appKind: 'user' })).toBe('One for each member.')
    expect(catalogWhatLine('tool')).toBe('A tool your agents can use.')
    expect(catalogWhatLine('skill')).toBe('Skills your agents can use.')
  })

  it('names the OtoDock an entry needs, in the app card’s words', () => {
    expect(needsVersionLine('2.3.0')).toBe('Needs OtoDock 2.3.0')
    expect(needsVersionLine(null)).toBe('Needs a newer OtoDock')
  })
})

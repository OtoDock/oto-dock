import { describe, it, expect, vi } from 'vitest'
import { renderHook, screen, waitFor } from '@testing-library/react'
import { QueryClient } from '@tanstack/react-query'

import type { Department } from '@/api/departments'
import type { MapNode } from '@/components/agents-map/layout'
import { useMapPointers } from '@/components/agents-map/useMapPointers'
import { moveQuestion } from '@/lib/departmentMove'
import { answerDialog, findAlertDialog, renderWithDialogs } from '../dialogsHarness'

// The map's move into a department: the server says, per department, whether
// this person may place an agent there. One they may not is refused with the
// server's own sentence, and nothing is sent.

const REFUSAL = 'The sentence the server sends.'

function dept(id: string, canPlace: boolean): Department {
  return {
    id, name: id, created_by_sub: '', mode: 'down', reach: 'adjacent', position_hint: '',
    levels: [{ id: `${id}-l1`, rank: 0, name: 'Head' }, { id: `${id}-l2`, rank: 1, name: 'Team' }],
    members: [], can_edit: false, can_place: canPlace, place_refusal: canPlace ? '' : REFUSAL,
  }
}

function setup(departments: Department[], inDepartment = '') {
  const mutate = vi.fn()
  const setNotice = vi.fn()
  const setMoveFrom = vi.fn()
  const setLevelPick = vi.fn()
  const ref = <T,>(v: T) => ({ current: v })
  const { result } = renderHook(() => useMapPointers({
    bagRef: ref(null), containerRef: ref(null), nodeBySlug: new Map([['alpha', {
      slug: 'alpha', displayName: 'Alpha', departmentId: inDepartment } as unknown as MapNode]]), qc: new QueryClient(),
    setLinkFrom: vi.fn(), setNotice, setMoveFrom, setLevelPick,
    updateAgent: { mutate } as unknown as Parameters<typeof useMapPointers>[0]['updateAgent'],
    departments, moveFromRef: ref('alpha'), enterStage: vi.fn(), exitStageRef: ref(() => {}),
    pageDeltaRef: ref(() => {}), setMenu: vi.fn(), setPopup: vi.fn(),
  }))
  return { result, mutate, setNotice, setMoveFrom, setLevelPick }
}

describe('the map moves an agent only where the person may place it', () => {
  it('shows the server sentence and sends nothing for a department it may not place in', () => {
    const s = setup([dept('theirs', false)])
    s.result.current.beginMoveTo('alpha', 'theirs', 10, 10)
    expect(s.mutate).not.toHaveBeenCalled()
    expect(s.setLevelPick).not.toHaveBeenCalled()
    expect(s.setMoveFrom).toHaveBeenCalledWith(null)
    expect(s.setNotice).toHaveBeenCalledWith(REFUSAL)
  })

  it('asks for the level as before where it may', () => {
    const s = setup([dept('mine', true)])
    s.result.current.beginMoveTo('alpha', 'mine', 10, 10)
    expect(s.mutate).not.toHaveBeenCalled()
    expect(s.setLevelPick).toHaveBeenCalledWith({ slug: 'alpha', departmentId: 'mine', x: 10, y: 10 })
  })
})

const shared = (id: string, ...names: string[]): Department => ({
  ...dept(id, true), shared_apps: names.map((name) => ({ name, agent: 'beta' })),
})

describe('a move names the apps that come with it', () => {
  it.each([
    [['Budget'], "It gets the department's app Budget."],
    [['Budget', 'Leads'], "It gets the department's apps Budget and Leads."],
    [['Budget', 'Leads', 'Rota'], "It gets the department's apps Budget, Leads and Rota."],
    [['A', 'B', 'C', 'D', 'E'], "It gets the department's apps A, B, C and 2 more."],
  ])('in one short line: %s', (names, body) => {
    const agent = { slug: 'alpha', displayName: 'Alpha', departmentId: '' }
    expect(moveQuestion(agent, shared('Eng', ...names))).toEqual({ title: 'Move Alpha to Eng?', body, confirmLabel: 'Move' })
  })

  it('asks nothing where no app comes with it', () => {
    const agent = { slug: 'alpha', displayName: 'Alpha', departmentId: '' }
    expect(moveQuestion(agent, dept('Eng', true))).toBeNull()      // an older proxy: no field
    expect(moveQuestion(agent, shared('Eng'))).toBeNull()
    expect(moveQuestion(agent, undefined)).toBeNull()
    // Its own app is not new to it, and a level change brings nothing.
    expect(moveQuestion({ ...agent, slug: 'beta' }, shared('Eng', 'Budget'))).toBeNull()
    expect(moveQuestion({ ...agent, departmentId: 'Eng' }, shared('Eng', 'Budget'))).toBeNull()
  })

  it('moves on the map at the answer, and not before or without it', async () => {
    renderWithDialogs(<></>)
    const s = setup([shared('Eng', 'Budget', 'Leads')])
    void s.result.current.completeMove('alpha', 'Eng', 'Eng-l1', 'Eng', 'Head')
    const dialog = await findAlertDialog('Move Alpha to Eng?')
    expect(dialog.textContent).toContain("It gets the department's apps Budget and Leads.")
    expect(s.mutate).not.toHaveBeenCalled()
    await answerDialog('Cancel')
    await waitFor(() => expect(screen.queryByRole('alertdialog')).toBeNull())
    expect(s.mutate).not.toHaveBeenCalled()
    void s.result.current.completeMove('alpha', 'Eng', 'Eng-l1', 'Eng', 'Head')
    await answerDialog('Move')
    await waitFor(() => expect(s.mutate).toHaveBeenCalledTimes(1))
    expect(s.mutate.mock.calls[0][0]).toEqual({ name: 'alpha', department_id: 'Eng', department_level_id: 'Eng-l1' })
  })

  it('moves on the map at once where it is in the department already or gets no app', () => {
    const inIt = setup([shared('Eng', 'Budget')], 'Eng')
    void inIt.result.current.completeMove('alpha', 'Eng', 'Eng-l2', 'Eng', 'Team')
    expect(inIt.mutate).toHaveBeenCalledTimes(1)
    const none = setup([dept('Ops', true)])
    void none.result.current.completeMove('alpha', 'Ops', 'Ops-l1', 'Ops', 'Head')
    expect(none.mutate).toHaveBeenCalledTimes(1)
  })
})

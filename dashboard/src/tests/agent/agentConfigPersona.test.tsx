import { describe, it, expect, beforeEach, vi } from 'vitest'
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'

// The persona row on the agent's settings: the community's part read only,
// the weekly switch, and the community's earlier texts, each shown.

const h = vi.hoisted(() => ({
  persona: undefined as unknown,
  kept: undefined as unknown,
  weekly: vi.fn(() => Promise.resolve({ weekly: false })),
}))

vi.mock('../../api/communityAgents', () => ({
  usePersona: () => ({ data: h.persona }),
  useKeptPersonaText: () => ({ data: h.kept }),
  useSetPersonaWeekly: () => ({ mutateAsync: h.weekly, isPending: false }),
}))

import {
  HIDE_OLDER, OWN_LABEL, OWN_OPEN, PERSONA_HINT, PERSONA_PANEL, PersonaRow as Row, SHOW_OLDER, WEEKLY_HELP, WEEKLY_LABEL,
} from '../../pages/agent/AgentConfig.persona'
import { DIALOG_PANEL } from '../../components/ui/classes'
import { partLine } from '../../lib/persona'

const COMMUNITY = '# The desk\n\nYou keep the desk in order.'

/** The row in a router, with the page a button opens. */
function Where() {
  const at = useLocation()
  return <p data-testid="where">{at.pathname + at.search}</p>
}

function PersonaRow({ name }: { name: string }) {
  return (
    <MemoryRouter initialEntries={['/agents/desk/config']}>
      <Routes>
        <Route path="/agents/:name/config" element={<Row name={name} />} />
        <Route path="*" element={<Where />} />
      </Routes>
    </MemoryRouter>
  )
}

function persona(over: Record<string, unknown> = {}) {
  return { parts: 'two', community: COMMUNITY, version: '1.3.0', kept: [], weekly: true, ...over }
}

describe('PersonaRow', () => {
  beforeEach(() => {
    h.kept = undefined
  })

  it('lets a manager keep the agent from updating by itself, the switch said in one line', async () => {
    h.persona = persona()
    render(<PersonaRow name="desk" />)
    expect(WEEKLY_LABEL).toBe('Update this agent automatically')
    expect(WEEKLY_HELP).toBe('Once a week, OtoDock updates this agent to its new version. '
      + 'It never overwrites what your team changed.')
    const sw = screen.getByRole('switch', { name: WEEKLY_LABEL })
    expect(sw.getAttribute('aria-checked')).toBe('true')
    expect(sw.getAttribute('aria-describedby')).toBe(screen.getByTestId('persona-weekly-help').id)
    expect(screen.getByTestId('persona-weekly-help').textContent).toBe(WEEKLY_HELP)
    fireEvent.click(sw)
    await waitFor(() => expect(h.weekly).toHaveBeenCalledWith({ agent_slug: 'desk', on: false }))
  })

  it('opens your own instructions where they are edited, in the agent\'s files', () => {
    h.persona = persona()
    render(<PersonaRow name="desk" />)
    const own = screen.getByTestId('persona-own')
    expect(own.textContent).toBe(OWN_LABEL + OWN_OPEN)
    fireEvent.click(within(own).getByRole('button', { name: OWN_OPEN }))
    expect(screen.getByTestId('where').textContent).toBe('/chat/desk?ws=1&ws_preview=config%2Fagent.md')
  })

  it('shows the community part read only for an agent in two parts', () => {
    h.persona = persona()
    render(<PersonaRow name="desk" />)
    expect(screen.getByText(partLine('1.3.0'))).toBeTruthy()
    fireEvent.click(screen.getByTestId('persona-show'))
    const dialog = screen.getByTestId('persona-part-dialog')
    expect(dialog.textContent).toContain('You keep the desk in order.')
    expect(dialog.querySelector('textarea, input')).toBeNull()
    // The standard panel, as every dialog's: a bare width left it with no card.
    expect(PERSONA_PANEL.startsWith(DIALOG_PANEL)).toBe(true)
    expect(dialog.querySelector(`[class^="${DIALOG_PANEL.split(' ')[0]}"]`)).not.toBeNull()
  })

  it('shows nothing for a whole persona', () => {
    h.persona = persona({ parts: 'whole', community: null })
    const { container } = render(<PersonaRow name="desk" />)
    expect(container.textContent).toBe('')
  })

  it("names the two parts in the tip, the community's text and your own instructions", () => {
    expect(PERSONA_HINT).toBe("The agent reads the community's text first, then your own instructions. "
      + "Only an update changes the community's text. Your own instructions are the file agent.md.")
  })

  it('shows nothing for an agent with no community part', () => {
    h.persona = persona({ parts: 'none', community: null })
    const { container } = render(<PersonaRow name="desk" />)
    expect(container.textContent).toBe('')
  })

  it("lists the newest earlier text, and the older ones behind Show older, each with Show alone", () => {
    h.persona = persona({
      kept: [
        { id: 3, version: '1.2.0', why: 'update', by: 'm', at: '' },
        { id: 2, version: '1.1.0', why: 'install', by: '', at: '' },
        { id: 1, version: '1.0.0', why: 'install', by: '', at: '' },
      ],
    })
    render(<PersonaRow name="desk" />)
    const labels = () => screen.getAllByTestId('persona-kept-row').map((r) => r.querySelector('span')?.textContent)
    expect(labels()).toEqual([partLine('1.2.0')])
    const older = screen.getByTestId('persona-kept-older')
    expect(older.textContent).toBe(SHOW_OLDER)
    expect(older.getAttribute('aria-expanded')).toBe('false')
    fireEvent.click(older)
    expect(labels()).toEqual([partLine('1.2.0'), partLine('1.1.0'), partLine('1.0.0')])
    const rows = screen.getAllByTestId('persona-kept-row')
    expect(rows.map((r) => Array.from(r.querySelectorAll('button')).map((b) => b.textContent)))
      .toEqual([['Show'], ['Show'], ['Show']])
    expect(older.textContent).toBe(HIDE_OLDER)
    fireEvent.click(older)
    expect(labels()).toEqual([partLine('1.2.0')])
  })

  it('has no Show older for one earlier text', () => {
    h.persona = persona({ kept: [{ id: 3, version: '1.2.0', why: 'update', by: 'm', at: '' }] })
    render(<PersonaRow name="desk" />)
    expect(screen.getAllByTestId('persona-kept-row')).toHaveLength(1)
    expect(screen.queryByTestId('persona-kept-older')).toBeNull()
  })

  it('shows a kept text and its difference', () => {
    h.persona = persona({ kept: [{ id: 3, version: '1.2.0', why: 'update', by: 'm', at: '' }] })
    h.kept = { id: 3, version: '1.2.0', why: 'update', by: 'm', at: '', text: 'old text',
      diff: [{ kind: 'removed', lines: ['old text'] }, { kind: 'added', lines: ['new text'] }] }
    render(<PersonaRow name="desk" />)
    const row = screen.getByTestId('persona-kept-row')
    fireEvent.click(row.querySelector('button') as HTMLButtonElement)
    const dialog = screen.getByTestId('persona-kept-dialog')
    expect(dialog.textContent).toContain('old text')
    const show = screen.getByRole('button', { name: 'Show what changed' })
    show.focus()
    fireEvent.click(show)
    expect(within(dialog).getByRole('group', { name: 'Added' }).textContent).toBe('new text')
    expect(dialog.textContent).not.toContain('+new text')
    // Each side is written over its block, not told by colour alone, and the
    // button stays with the focus on it, now to hide the difference.
    expect(within(dialog).getByText('Removed')).toBeVisible()
    expect(within(dialog).getByText('Added')).toBeVisible()
    expect(show).toHaveFocus()
    expect(show).toHaveAttribute('aria-expanded', 'true')
    expect(show).toHaveTextContent('Hide what changed')
    // Drawn whole: the dialog scrolls, not each block.
    for (const pre of dialog.querySelectorAll('[data-kind] pre')) expect(pre.className).not.toContain('overflow-y-auto')
    fireEvent.click(show)
    expect(within(dialog).queryByRole('group', { name: 'Added' })).toBeNull()
  })
})

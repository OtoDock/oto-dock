import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

// ─── Task History: a check's run is a step of the chat it judged, and
//     names that chat ───

const h = vi.hoisted(() => ({ runs: [] as unknown[] }))

vi.mock('@/api/runs', () => ({
  useRuns: () => ({ data: { runs: h.runs, total: h.runs.length, limit: 100, offset: 0 }, isLoading: false }),
  useAdminUsers: () => ({ data: [] }),
}))
vi.mock('@/api/agents', () => ({ useAgents: () => ({ data: [] }) }))

import History from '@/pages/History'

const RUN = {
  id: 'run-aaaa0001', task_id: 'dyn-1', agent: 'dev', trigger_type: 'scheduled', trigger_source: null,
  status: 'completed', started_at: new Date().toISOString(), completed_at: null, duration_ms: 1000,
  prompt_preview: null, prompt_text: null, output_text: null, error_message: null, session_id: null,
  task_type: 'scheduled', cost_usd: 0, chat_id: null,
}

describe('History', () => {
  it("names the chat a check's run judged, on the table and the card", () => {
    h.runs = [
      { ...RUN, id: 'run-check0001', task_id: 'check-abc', task_type: 'check', trigger_type: 'check',
        judged_chat_id: 'chat-1234abcd', judged_chat_title: 'Weekly report' },
      { ...RUN, id: 'run-check0002', task_id: 'check-def', task_type: 'check', trigger_type: 'check',
        judged_chat_id: 'chat-5678efgh' },
      { ...RUN, judged_chat_id: 'chat-ignored', judged_chat_title: 'Not a check' },
    ]
    render(<MemoryRouter><History /></MemoryRouter>)
    expect(screen.getAllByText('Judged chat: Weekly report')).toHaveLength(2)
    expect(screen.getAllByText('Judged chat: chat-567')).toHaveLength(2)
    expect(screen.queryByText(/Not a check/)).toBeNull()
  })

  it('cuts a long judged title to its line: a bounded table line, a card text that may shrink', () => {
    h.runs = [
      { ...RUN, id: 'run-check0003', task_id: 'check-long', task_type: 'check', trigger_type: 'check',
        judged_chat_id: 'chat-9999aaaa', judged_chat_title: 'A very long title '.repeat(9) },
    ]
    render(<MemoryRouter><History /></MemoryRouter>)
    const [table, card] = screen.getAllByTestId('judged-chat')
    expect(table.className).toContain('truncate')
    expect(table.className).toContain('max-w-xs')
    expect(card.className).toContain('truncate')
    const text = screen.getByTestId('run-card-text')
    expect(text.className).toContain('min-w-0')
    expect(text.className).toContain('flex-1')
    expect(text.contains(card)).toBe(true)
  })
})

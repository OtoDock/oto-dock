/**
 * A run a person stopped is stored `cancelled`: the task card names it
 * "stopped", and its dot takes the tertiary text grey, which no other run's
 * status takes, never the queued dot's slate grey.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import TaskMetadata from '@/components/chat/TaskMetadata'
import type { Run } from '@/api/runs'

const base: Run = {
  id: 'run-1', task_id: 'task-1', agent: 'dev', trigger_type: 'schedule', trigger_source: null,
  status: 'cancelled', started_at: '2026-09-08T00:00:00+00:00', completed_at: '2026-09-08T00:01:00+00:00',
  duration_ms: 60000, prompt_preview: 'do it', prompt_text: 'do it', output_text: '',
  error_message: 'Interrupted by user', session_id: 's1', task_type: null, cost_usd: 0, chat_id: 'task-run-1',
  session_cost_usd: 0, session_turn_count: 1,
}

describe('TaskMetadata for a stopped run', () => {
  it('names the run stopped, with a grey dot', () => {
    const { container } = render(<TaskMetadata run={base} />)
    expect(screen.getByTitle('Task run: stopped')).toBeInTheDocument()
    expect(container.querySelector('[class~="bg-[var(--ot-text-tertiary)]"]')).not.toBeNull()
    expect(container.querySelector('.bg-status-info-solid')).toBeNull()
  })

  it('names a run its usage limit refused over the limit, with the warning dot', () => {
    const { container } = render(<TaskMetadata run={{ ...base, status: 'limit_exceeded' }} />)
    expect(screen.getByTitle('Task run: over the limit')).toBeInTheDocument()
    expect(screen.queryByTitle('Task run: limit_exceeded')).toBeNull()
    expect(container.querySelector('.bg-status-warning-solid')).not.toBeNull()
  })

  it('keeps the queued dot for a queued run', () => {
    const { container } = render(<TaskMetadata run={{ ...base, status: 'pending' }} />)
    expect(container.querySelector('.bg-status-info-solid')).not.toBeNull()
  })
})

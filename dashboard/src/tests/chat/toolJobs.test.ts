import { act, render, renderHook, screen } from '@testing-library/react'
import { createElement } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { WIRE, type ToolJobFrame } from '../../api/wireEvents'
import ToolJobLine from '../../components/chat/ToolJobLine'
import { useChatStream } from '../../hooks/useChatStream'
import { dbMessagesToDisplay, eventToBlock } from '../../lib/messageBlocks'
import { JOBS_BADGE_LABEL, applyJobFrame, jobPercent, jobsLabel, jobsOfRead, mayCancel } from '../../lib/toolJobs'

// The page's socket: what each frame type is handed to.
const ws = vi.hoisted(() => {
  const handlers = new Map<string, (msg: unknown) => void>()
  return {
    handlers,
    api: {
      streaming: false, sendMessage: vi.fn(), sendPermission: vi.fn(), sendPlanReviewResponse: vi.fn(),
      sendQuestionResponse: vi.fn(), resumeChat: vi.fn(), implementPlan: vi.fn(), sendLocationResponse: vi.fn(),
      subscribe: vi.fn((type: string, fn: (msg: unknown) => void) => { handlers.set(type, fn); return () => {} }),
    },
  }
})
vi.mock('@/hooks/useDashboardWs', () => ({ useDashboardWs: () => ws.api }))

const frame = (over: Partial<ToolJobFrame> = {}): ToolJobFrame => ({
  type: WIRE.TOOL_JOB, chat_id: 'c1', job_id: 'j1', title: 'Seedance 2.5 clip, 10 seconds', state: 'calling',
  fraction: null, message: '', person: 'ana', set_up_by: '', ...over,
})

describe('a tool job in its chat', () => {
  it('the badge says "Jobs", in one place, and one job reads "1 Job"', () => {
    expect(JOBS_BADGE_LABEL).toBe('Jobs')
    expect([jobsLabel(1), jobsLabel(2)]).toEqual(['1 Job', '2 Jobs'])
  })

  it('a running job is added and moved, an ended one leaves', () => {
    let jobs = applyJobFrame([], frame())
    jobs = applyJobFrame(jobs, frame({ state: 'handed_on', fraction: 0.4 }))
    expect(jobs).toHaveLength(1)
    expect(jobPercent(jobs[0])).toBe('40%')
    expect(applyJobFrame(jobs, frame({ state: 'done' }))).toEqual([])
  })

  it('a chat read keeps its running jobs alone', () => {
    expect(jobsOfRead([{ id: 'a', state: 'calling' }, { id: 'b', state: 'done' }]).map((j) => j.id)).toEqual(['a'])
  })

  it('Cancel shows to the job\'s person, the maker of a run of no person and a manager', () => {
    const [job] = applyJobFrame([], frame())
    expect(mayCancel(job, 'ana', false)).toBe(true)
    expect(mayCancel(job, 'maria', false)).toBe(false)
    expect(mayCancel(job, 'nikos', true)).toBe(true)
    const [made] = applyJobFrame([], frame({ person: '', set_up_by: 'nikos' }))
    expect(mayCancel(made, 'nikos', false)).toBe(true)
    expect(mayCancel(made, '', false)).toBe(false)
  })

  it('the end\'s row is the job\'s own line', () => {
    const block = eventToBlock({ type: WIRE.TOOL_JOB, line: 'The job Seedance 2.5 clip, 10 seconds finished.',
      state: 'done', answer: 'Saved to: clip.mp4' } as never)
    expect(block).toEqual({ type: 'tooljob', line: 'The job Seedance 2.5 clip, 10 seconds finished.', state: 'done',
      answer: 'Saved to: clip.mp4' })
  })
})

describe("a tool job's end in an open chat", () => {
  it("the end's frame shows its line, a running job's frame adds nothing to the chat", () => {
    const { result } = renderHook(() => useChatStream({
      agents: [], initialChatId: 'c1', queue: { addQueued: vi.fn(), clearQueued: vi.fn() },
    }))
    const jobLines = () => result.current.messages.flatMap((m) => m.blocks).filter((b) => b.type === 'tooljob')
    act(() => ws.handlers.get(WIRE.TOOL_JOB)?.(frame({ state: 'handed_on', fraction: 0.5 })))
    expect(jobLines()).toEqual([])
    act(() => ws.handlers.get(WIRE.TOOL_JOB)?.(frame({ state: 'done', line: 'The job Seedance 2.5 clip, 10 seconds finished.' })))
    expect(jobLines()).toEqual([
      { type: 'tooljob', line: 'The job Seedance 2.5 clip, 10 seconds finished.', state: 'done', answer: '' },
    ])
  })
})

describe("a tool job's end in a chat's history", () => {
  it("the stored row, as the server writes it, is the job's line", () => {
    const stored = { type: 'tool_job', job_id: 'j1', title: 'Stand-in wait, 90 seconds', state: 'done',
      line: 'The job Stand-in wait, 90 seconds finished.', answer: 'Waited 90 seconds.' }
    const rows = [
      { id: 1, role: 'user', content: 'Wait 90 seconds.', event_type: '', event_data: '', created_at: '2026-11-30T04:33:00+00:00' },
      { id: 2, role: 'event', content: stored.line, event_type: 'tool_job', event_data: JSON.stringify(stored),
        created_at: '2026-11-30T04:34:00+00:00' },
    ]
    const blocks = dbMessagesToDisplay(rows, []).flatMap((m) => m.blocks).filter((b) => b.type === 'tooljob')
    expect(blocks).toEqual([{ type: 'tooljob', line: stored.line, state: 'done', answer: 'Waited 90 seconds.' }])
  })
})

describe("a tool job's line", () => {
  it("shows the tool's answer under it, so a member reads where the file is", () => {
    render(createElement(ToolJobLine, { line: 'The job Seedance 2.5 clip, 10 seconds finished.', state: 'done',
      answer: 'Saved to: generated-assets/clip.mp4' }))
    expect(screen.getByTestId('tool-job-line').textContent).toBe(
      'The job Seedance 2.5 clip, 10 seconds finished.Saved to: generated-assets/clip.mp4')
  })
})


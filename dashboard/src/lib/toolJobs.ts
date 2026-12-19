// A tool's jobs in a chat (the server's services/tool_jobs): a long call
// whose work goes on after the agent's reply. The status bar shows the
// running ones as one badge beside "Commands"; each end is also a row of the
// chat (the `tool_job` row, drawn as its own line).

import type { ToolJobFrame } from '../api/wireEvents'

/** The badge's word. One place, so a change of it is one line. */
export const JOBS_BADGE_LABEL = 'Jobs'
const JOB_BADGE_LABEL = 'Job'

/** The badge's name: "1 Job", "2 Jobs". */
export function jobsLabel(count: number): string {
  return `${count} ${count === 1 ? JOB_BADGE_LABEL : JOBS_BADGE_LABEL}`
}

/** A running job as the badge shows it. */
export interface ToolJobView {
  id: string
  title: string
  state: string
  fraction: number | null
  message: string
  person: string
  setUpBy: string
}

const RUNNING = new Set(['calling', 'handed_on'])

/** A job that ended with its answer (the server's ``tool_job_store.DONE``). */
export const JOB_DONE = 'done'

/** The jobs after one frame: a running job is added or moved, an ended one
 *  leaves. */
export function applyJobFrame(jobs: ToolJobView[], frame: ToolJobFrame): ToolJobView[] {
  const rest = jobs.filter((j) => j.id !== frame.job_id)
  if (!RUNNING.has(frame.state)) return rest
  return [...rest, {
    id: frame.job_id, title: frame.title, state: frame.state, fraction: frame.fraction ?? null,
    message: frame.message, person: frame.person, setUpBy: frame.set_up_by,
  }]
}

/** A chat's running jobs as its read answers them. */
export function jobsOfRead(rows: Array<Record<string, unknown>>): ToolJobView[] {
  return rows.filter((r) => RUNNING.has(String(r.state || ''))).map((r) => ({
    id: String(r.id || ''), title: String(r.title || ''), state: String(r.state || ''),
    fraction: typeof r.fraction === 'number' ? r.fraction : null, message: String(r.message || ''),
    person: String(r.person || ''), setUpBy: String(r.set_up_by || ''),
  }))
}

/** Whether a viewer who opened the chat may cancel a job: its person, the
 *  person who set up a run of no person, or a manager of the agent, as a
 *  reply's Stop. The server asks the same rule again. */
export function mayCancel(job: ToolJobView, viewerSub: string, isManager: boolean): boolean {
  if (isManager) return true
  if (!viewerSub) return false
  return job.person ? job.person === viewerSub : job.setUpBy === viewerSub
}

/** How far a job is, for its line in the badge's list. */
export function jobPercent(job: ToolJobView): string {
  return job.fraction === null ? '' : `${Math.round(Math.max(0, Math.min(1, job.fraction)) * 100)}%`
}

type Listener = (frame: ToolJobFrame) => void
const listeners = new Set<Listener>()

/** A `tool_job` frame to every view that listens (hooks/dashboardWs). */
export function emitToolJob(frame: ToolJobFrame): void {
  for (const l of listeners) l(frame)
}

export function onToolJob(listener: Listener): () => void {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

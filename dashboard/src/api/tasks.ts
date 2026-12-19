import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { apiFetch } from './auth'
import { apiOk } from '../lib/http/apiJson'
import { AUTO_REVIEW_MODE, DONT_ASK_MODE } from '../lib/engines/modes'
import type { AgentRole } from '../lib/permissions'
import { detailSentence } from '../lib/http/serverSentence'

/** A task's permission mode: Don't Ask (every tool runs) or Auto (the
 *  engine's own reviewer checks what needs approval). */
export type TaskPermissionMode = typeof DONT_ASK_MODE | typeof AUTO_REVIEW_MODE

export interface Task {
  /** Set on a row the offboarding transfer moved: the first creator's sub,
   *  when, and the name to show (live display name, else retired username). */
  transferred_from?: string
  transferred_at?: string
  transferred_from_name?: string
  id: string
  name: string
  agent: string
  schedule: string
  run_at: string | null
  delay_seconds: number | null
  // Recurring every N seconds. Mutually exclusive with schedule + run_at.
  interval_seconds: number | null
  llm_mode: string
  prompt: string
  enabled: boolean
  timeout_seconds: number
  next_run_time: string | null
  scope: 'user' | 'agent'
  created_by: string | null
  notification_mode: 'auto' | 'manual' | 'none'
  notify_severity: 'info' | 'success' | 'warning'
  // Per-task execution pins, set by an agent through the schedules MCP.
  // Empty/null = this task inherits the agent's default. The effective_*
  // fields are server-computed for display: the pin when there is one, else
  // the agent's currently-resolved default ('' when the install has no
  // enabled model for that agent's layer).
  override_model: string | null
  override_execution_path: string | null
  effective_model: string
  effective_execution_path: string
  // Where the effective model came from ('pinned' | 'your engine' |
  // 'agent default' | 'layer default'), its capability tier (1 = frontier … 4 = fast, null =
  // untiered) and the warnings for a pin that no longer resolves. Optional:
  // absent on an older proxy.
  effective_model_source?: string
  effective_model_tier?: number | null
  tier_label?: string
  pin_warnings?: string[]
  // A user-scope task its own person cannot run: the refusal's sentence, for
  // the notice on their row ('' otherwise; absent on an older proxy).
  engine_notice?: string
  // A definition's kind — the words of TASK_KIND in lib/kinds/task.ts
  // (scheduled, one_time, trigger, continuation, app, delegate); absent on
  // an older proxy.
  task_type?: string
  // The zone the cron and a naive run_at are read in: the row's own
  // (user_tz, null = the platform's) and the resolved one (effective_tz,
  // server-computed); the schedule in words with that zone named when it
  // carries a clock time (schedule_text). Optional: absent on an older proxy.
  user_tz?: string | null
  effective_tz?: string
  schedule_text?: string
  // Where the task runs: a machine id, '' for the agent's default (then the
  // label and state are ''). The label is the machine's name, the state its
  // live state (lib/status/machine.ts). Optional: absent on an older proxy.
  target_machine?: string
  target_machine_label?: string
  target_machine_state?: string
  // The run's permission mode: Don't Ask or Auto (the engine's own review).
  // Optional: absent on an older proxy.
  permission_mode?: TaskPermissionMode
  // Who is told: the lowest per-agent role an agent-scope task's
  // notifications reach. Optional: absent on an older proxy.
  notify_audience?: AgentRole
  // A one-shot whose time passed with nothing left to run it: it fires on a
  // Run, or is deleted, and is never shown as active. Optional: absent on an
  // older proxy.
  will_not_fire?: boolean
  can_run: boolean
  can_delete: boolean
  can_pause: boolean
  can_resume: boolean
}

export interface Stats {
  total_today: number
  running: number
  failed_today: number
  scheduled_tasks: number
  running_tasks: number
}

export interface ScheduledJob {
  id: string
  task_id: string
  name: string
  agent: string
  next_run_time: string | null
}

// `audit` (admin-only, honored server-side) → the admin Scheduled Tasks page's
// full-audit view (every user's items). Omit it for the per-agent settings tab,
// which shows the user-view (own user-scoped + agent-scoped).
export const useTasks = (agent?: string, opts?: { audit?: boolean }) =>
  useQuery({
    queryKey: ['tasks', agent, opts?.audit ?? false],
    queryFn: async (): Promise<Task[]> => {
      const qs = new URLSearchParams()
      if (agent) qs.set('agent', agent)
      if (opts?.audit) qs.set('audit', 'true')
      const res = await apiFetch(`/v1/tasks${qs.toString() ? `?${qs}` : ''}`)
      const data = await res.json()
      return data.tasks ?? []
    },
    refetchInterval: 30_000,
  })

export const useStats = () =>
  useQuery({
    queryKey: ['stats'],
    queryFn: async (): Promise<Stats> => {
      const res = await apiFetch('/v1/tasks/stats')
      return res.json()
    },
    refetchInterval: 30_000,
  })

export const useSchedules = () =>
  useQuery({
    queryKey: ['schedules'],
    queryFn: async (): Promise<ScheduledJob[]> => {
      const res = await apiFetch('/v1/schedules')
      const data = await res.json()
      return data.schedules ?? []
    },
    refetchInterval: 60_000,
  })

// A refusal's `detail` is a sentence for the person (the task and
// continuation caps answer 429 with one); anything else is shown as sent.
export async function readError(res: Response): Promise<string> {
  const text = await res.text()
  try {
    const said = detailSentence(JSON.parse(text)?.detail)
    if (said) return said
  } catch {
    // not JSON
  }
  return text || res.statusText
}

export const useRunTaskNow = () => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (taskId: string): Promise<{ run_id: string }> => {
      const res = await apiFetch(`/v1/tasks/${taskId}/run`, { method: 'POST' })
      if (!res.ok) throw new Error(await readError(res))
      return res.json()
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['runs'] })
      qc.invalidateQueries({ queryKey: ['stats'] })
    },
  })
}

export const useDeleteTask = () => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (taskId: string): Promise<void> => {
      const res = await apiFetch(`/v1/tasks/${taskId}/delete`, { method: 'POST' })
      if (!res.ok) throw new Error(await readError(res))
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['tasks'] })
      qc.invalidateQueries({ queryKey: ['schedules'] })
    },
  })
}

export const usePauseTask = () => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (taskId: string): Promise<void> => {
      const res = await apiFetch(`/v1/tasks/${taskId}/pause`, { method: 'POST' })
      if (!res.ok) throw new Error(await readError(res))
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['tasks'] })
      qc.invalidateQueries({ queryKey: ['schedules'] })
    },
  })
}

export const useResumeTask = () => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (taskId: string): Promise<void> => {
      const res = await apiFetch(`/v1/tasks/${taskId}/resume`, { method: 'POST' })
      if (!res.ok) throw new Error(await readError(res))
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['tasks'] })
      qc.invalidateQueries({ queryKey: ['schedules'] })
    },
  })
}

/** The value of a task's "Runs on" that follows the agent's default. */
export const TASK_MACHINE_DEFAULT = 'default'

// Where a task runs (POST /v1/tasks/{id}/edit with only `machine`): a
// machine id, or TASK_MACHINE_DEFAULT for the agent's default. A refusal
// raises the server's sentence.
/** A task's permission mode: Don't Ask or Auto (POST /v1/tasks/{id}/edit,
 *  `permission_mode`; refused when the task's engine has no reviewer). */
export const useEditTaskMode = () => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ taskId, mode }: { taskId: string; mode: TaskPermissionMode }): Promise<void> => {
      await apiOk(`/v1/tasks/${taskId}/edit`, { method: 'POST', json: { permission_mode: mode } },
        "Could not change the task's mode")
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['tasks'] })
    },
  })
}

/** A task's name and who is told (POST /v1/tasks/{id}/edit with the fields
 *  that changed). A refusal raises the server's sentence. */
export const useEditTaskDetails = () => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ taskId, ...fields }: {
      taskId: string; name?: string; notify_audience?: AgentRole
    }): Promise<void> => {
      await apiOk(`/v1/tasks/${taskId}/edit`, { method: 'POST', json: fields }, 'Could not save the task')
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['tasks'] })
    },
  })
}

export const useEditTaskMachine = () => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ taskId, machine }: { taskId: string; machine: string }): Promise<void> => {
      await apiOk(`/v1/tasks/${taskId}/edit`, { method: 'POST', json: { machine } },
        'Could not change where the task runs')
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['tasks'] })
    },
  })
}

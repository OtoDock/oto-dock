import { taskState, type TaskStateRef } from './TaskStateBadge.helpers'
import { Badge } from '../ui/SettingsControls'

/** A task row's state badge, on both Scheduled Tasks pages. */
export function TaskStateBadge({ task }: { task: TaskStateRef }) {
  const state = taskState(task)
  return <Badge variant={state.tone} info={state.hint}>{state.label}</Badge>
}

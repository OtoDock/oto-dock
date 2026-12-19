/** What a move into a department asks first: the apps shared with it come
 * along, so the question names them. The move card says the same line
 * (the proxy's `services/cards/actions.py` `apps_line`). */
import type { Department } from '../api/departments'
import type { ConfirmOptions } from '../components/ui/dialogs'
import { listNames } from './format'

/** The question before `agent` moves into `dept`, or null when there is
 * nothing to ask: it is in that department already, or gets no app there. */
export function moveQuestion(
  agent: { slug: string; displayName: string; departmentId: string }, dept: Department | undefined,
): ConfirmOptions | null {
  if (!dept || dept.id === agent.departmentId) return null
  const names = (dept.shared_apps ?? []).filter((a) => a.agent !== agent.slug).map((a) => a.name)
  if (names.length === 0) return null
  return {
    title: `Move ${agent.displayName} to ${dept.name}?`,
    body: `It gets the department's ${names.length === 1 ? 'app' : 'apps'} ${listNames(names)}.`,
    confirmLabel: 'Move',
  }
}

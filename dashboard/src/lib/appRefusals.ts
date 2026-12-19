/**
 * The sentence a person reads for an app's refused press: the one map from
 * the short reasons the hosts and the platform answer to plain words. A page
 * keeps the reason itself, the code it matches. Each host adds this sentence
 * beside it, and the runtime's toast shows the sentence alone. A reason a
 * page earns by its own mistake (an unknown action, a call with no click, a
 * value its button does not take) has no sentence: the person did nothing,
 * so nothing is shown to them.
 */
import { PLATFORM_UPDATING, REASON_UPDATING } from '../api/wireEvents'

const TOO_MANY = 'Too many presses at once. Try again in a moment.'
const NOT_APPROVED = "This app's buttons are not approved yet."
const STALE = 'The app changed since its buttons were approved. They wait for a new approval.'
const FAILED = 'The button did not work. Try again in a moment.'

const SENTENCES: Record<string, string> = {
  'meeting in progress': 'A meeting is running in this chat.',
  'rate limited': TOO_MANY,
  'Too fast: try again in a moment': TOO_MANY,
  'queue full': 'Too many notes wait in this chat. Try again when the agent is done.',
  [REASON_UPDATING]: PLATFORM_UPDATING,
  'chat not ready': 'The chat did not open in time. Try again.',
  'not delivered': 'The note did not arrive. Try again.',
  'actions not approved': NOT_APPROVED,
  'Actions not approved': NOT_APPROVED,
  'approval stale': STALE,
  "the app's owner may not run this task": "The app's owner may no longer run this button's task. Please ask a manager of the agent.",
  "the app's owner may not run this tool": "The app's owner may no longer run this button's tool. Please ask a manager of the agent.",
  'not available in this view': 'This button does not work here.',
  'not available on shared links': 'This does not work on a shared link.',
  'password required': 'Open the link again and enter its password.',
  "This action's MCP is no longer available": 'The tool behind this button is no longer on the agent.',
  'the action failed': FAILED,
  'network error': 'The press got no answer. Try again in a moment.',
}

const FLOOR_RE = /^this action needs the (\w+) role$/
/** The platform's answers that carry a dash are looked up with a colon in
 *  its place, the map's spelling. */
const DASHED = /\s*\u2014\s*/

/** The plain sentence for a refusal a person met, "" for a page's own
 *  mistake. A reason the map does not name counts only when it is already
 *  a sentence of the platform's. */
export function refusalSentence(reason: string | undefined): string {
  const said = (reason || '').trim()
  if (!said) return ''
  const known = SENTENCES[said.replace(DASHED, ': ')]
  if (known) return known
  const floor = FLOOR_RE.exec(said)
  if (floor) return `This button needs the ${floor[1]} role or above.`
  if (/^HTTP 5\d\d$/.test(said)) return FAILED
  return /^[A-Z].*[.!?]$/.test(said) ? said : ''
}

/** The `sentence` field an ack of `status` carries beside its `reason`: a
 *  refusal's alone. A tool that ran and failed answers the page, which
 *  shows its result. */
export function ackSentence(status: string, reason: string | undefined): { sentence?: string } {
  if (status !== 'denied' && status !== 'unavailable') return {}
  const sentence = refusalSentence(reason)
  return sentence ? { sentence } : {}
}

import { JOB_DONE } from '../../lib/toolJobs'
import { NOTICE_BOX, NOTICE_TONE } from '../ui/classes'

/** A tool's job ended: its own line in the chat, written before the agent
 *  acts on it, so the chat says what happened even where the agent does
 *  not answer (a member's job on a Shared-only agent), with the tool's
 *  answer under it (where the file is). */
export default function ToolJobLine({ line, state, answer = '' }: { line: string; state: string; answer?: string }) {
  if (!line) return null
  return (
    <div className={`${NOTICE_BOX} ${state === JOB_DONE ? NOTICE_TONE.info : NOTICE_TONE.warning}`} data-testid="tool-job-line">
      {line}
      {answer && <div className="mt-1 text-xs whitespace-pre-wrap break-words line-clamp-6">{answer}</div>}
    </div>
  )
}

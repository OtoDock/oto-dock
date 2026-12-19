import { createPortal } from 'react-dom'
import { usePortalMenu } from '../../hooks/usePortalMenu'
import { emitAppToast } from '../../lib/appToasts'
import { jobPercent, jobsLabel, mayCancel, type ToolJobView } from '../../lib/toolJobs'
import { FLOAT_PILL, POPOVER } from '../ui/classes'

// The compact form's glyph (a clock): a job at a glance where a label does not fit.
const CLOCK = 'M12 6v6h4.5m4.5 0a9 9 0 11-18 0 9 9 0 0118 0z'

interface BadgeProps {
  jobs: ToolJobView[]
  cancel: (jobId: string) => Promise<void>
  mySub: string
  canManage: boolean
  float?: boolean
  compact?: boolean
}

/** The chat's running tool jobs, the pair of "Commands": how many, and on a
 *  click each one's title, how far it is and, for those who may, Cancel.
 *  ``float``: the phone's floated form (the page's pill under it); with
 *  ``compact``, the glyph and the count, as the floated pills beside it. */
export default function ToolJobsBadge(props: BadgeProps) {
  // The list's state lives only while there are jobs: a job that comes
  // after the last one ended never finds an old list open.
  if (props.jobs.length === 0) return null
  return <JobsBadge {...props} />
}

function JobsBadge({ jobs, cancel, mySub, canManage, float = false, compact = false }: BadgeProps) {
  // The list is a panel of the screen, above the badge: from the status
  // row it opens into the chat column from the badge's left edge, and a
  // floated pill lines up right, as the floated badges beside it do.
  const { open, buttonRef, panelRef, style, portalRoot, toggle, onKeyDown } = usePortalMenu({
    align: float ? 'right' : 'left', prefer: 'above',
  })
  const name = jobsLabel(jobs.length)
  return (
    <span className={float ? FLOAT_PILL : ''} data-testid="tool-jobs-badge">
      <button
        ref={buttonRef}
        type="button"
        onClick={toggle}
        aria-label={name}
        aria-haspopup="menu"
        aria-expanded={open}
        className={`flex items-center gap-1 px-2 py-0.5 rounded-full border bg-status-info-bg border-status-info-border text-status-info-fg whitespace-nowrap${float ? ' text-xs select-none' : ''}`}
      >
        {compact
          ? (
            <svg className="w-3.5 h-3.5 shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={1.75} d={CLOCK} />
            </svg>
          )
          : <span className="inline-block w-2 h-2 border-[1.5px] border-status-info-solid border-t-transparent rounded-full animate-spin" />}
        {compact ? jobs.length : name}
      </button>
      {open && createPortal(
        <div
          ref={panelRef}
          role="menu"
          aria-label={name}
          style={style}
          onKeyDown={onKeyDown}
          className={`${POPOVER} w-64 p-2 flex flex-col gap-2 text-xs`}
        >
          {jobs.map((job) => (
            <JobRow key={job.id} job={job} cancellable={mayCancel(job, mySub, canManage)} onCancel={async () => {
              try {
                await cancel(job.id)
              } catch (e) {
                emitAppToast({ title: 'The job was not cancelled', body: e instanceof Error ? e.message : String(e), severity: 'warning' })
              }
            }} />
          ))}
        </div>,
        portalRoot,
      )}
    </span>
  )
}

function JobRow({ job, cancellable, onCancel }: { job: ToolJobView; cancellable: boolean; onCancel: () => void }) {
  const percent = jobPercent(job)
  return (
    <span className="flex items-center gap-2 text-primary">
      <span role="menuitem" tabIndex={-1} className="flex-1 min-w-0 rounded-control focus:outline-none focus-visible:bg-surface-hover">
        <span className="block truncate">{job.title}</span>
        {(percent || job.message) && (
          <span className="block truncate text-secondary">{[percent, job.message].filter(Boolean).join(' ')}</span>
        )}
      </span>
      {cancellable && (
        <button type="button" role="menuitem" aria-label={`Cancel ${job.title}`} onClick={onCancel}
          className="shrink-0 px-2 py-0.5 rounded-control border border-subtle hover:bg-surface-hover">
          Cancel
        </button>
      )}
    </span>
  )
}

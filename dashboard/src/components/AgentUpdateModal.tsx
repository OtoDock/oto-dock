/**
 * Update an installed community agent to its template's catalog version:
 * the plan says what is replaced (still as installed), added, and not
 * updated (the new version stored beside it); the new version's apps and
 * checks take the same consent as the install dialog; the apply runs as a
 * job whose report lands here and by notification.
 */

import { useEffect, useMemo, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'

import {
  APP_KEPT,
  useApplyTemplateUpdate,
  useTakeNewVersion,
  useTemplateUpdatePlan,
  useTemplateUpdateStatus,
  taskPinNotes,
  SKILLS_HEADING,
  SKILLS_UPDATED,
  TASK_PINS_HEADING,
  type TemplateUpdateKept,
  type TemplateUpdateReport,
} from '../api/communityAgents'
import { refusalProblems } from '../lib/http/apiJson'
import { SCOPE_CHANGED, approvalHint, tickReachesEveryMember } from '../lib/status/templateApps'
import TemplateApps from './common/TemplateApps'
import { CATALOG_CHANGED, LOOK_AGAIN, PersonaPlan } from './common/TemplatePersona'
import Dialog from './ui/Dialog'
import Button from './ui/Button'
import { DIALOG_PANEL } from './ui/classes'

interface Props {
  open: boolean
  agentSlug: string
  onClose: () => void
}

/** The heading over the files a person changed, which the update leaves. */
export const NOT_UPDATED = 'Not updated, because you changed them:'
/** The heading over the pieces nobody changed that the update leaves. */
export const NOT_UPDATED_OTHER = 'Not updated:'
/** The report's button that takes a kept file's new version. */
export const UPDATE_THIS_FILE = 'Update this file'

/** The kept reasons that mean a person changed the piece. */
const CHANGED_REASONS = new Set<string>(['edited locally', APP_KEPT.EDITED, APP_KEPT.STOPPED])

/** What a person can do about a kept piece, when there is something:
 * an app's merge, an app's name in use, a refusal's own words. */
function keptNote(reason: string): string {
  if (reason === APP_KEPT.EDITED) return 'Its card offers a merge.'
  if (reason === APP_KEPT.NAME_HELD) return 'Not added. The agent has another app with this name.'
  if (reason.startsWith('refused: ')) return reason
  return ''
}

/** The heading over what the update brings in its new version, and its
 *  report's heading over what it brought. */
export const WILL_BE_UPDATED = 'Will be updated:'
export const UPDATED = 'Updated'

/** The parts the update leaves as they are, counted in words. */
function otherPartsUpToDate(n: number, past: boolean): string {
  return n === 1
    ? `1 other part ${past ? 'was' : 'is'} already up to date.`
    : `${n} other parts ${past ? 'were' : 'are'} already up to date.`
}

export default function AgentUpdateModal({ open, agentSlug, onClose }: Props) {
  const plan = useTemplateUpdatePlan(open ? agentSlug : null)
  const applyUpdate = useApplyTemplateUpdate()
  const takeNew = useTakeNewVersion()
  const qc = useQueryClient()
  const [approveAll, setApproveAll] = useState(true)
  const [started, setStarted] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [taken, setTaken] = useState<Record<string, string>>({})
  const status = useTemplateUpdateStatus(agentSlug, started)

  const report: TemplateUpdateReport | null =
    started && status.data && !status.data.running && status.data.status === 'done'
      ? status.data.report ?? null
      : null
  // A job the platform lost (it restarted while the update ran) leaves no
  // status at all: that is a failure to retry, never "Updating…" forever.
  const lost = started && status.data && !status.data.running && !status.data.status
  const failed = started && status.data && !status.data.running && (status.data.status === 'failed' || lost)

  useEffect(() => {
    if (!open) {
      setStarted(false)
      setError(null)
      setTaken({})
    }
  }, [open])
  useEffect(() => {
    if (report || failed) {
      qc.invalidateQueries({ queryKey: ['community-agents'] })
      qc.invalidateQueries({ queryKey: ['agent-info', agentSlug] })
      qc.invalidateQueries({ queryKey: ['agent-persona', agentSlug] })
    }
  }, [report, failed, qc, agentSlug])

  const consentApps = useMemo(() => (plan.data?.apps ?? []).filter(a => a.change !== 'same'), [plan.data])
  const consentChecks = useMemo(() => (plan.data?.checks ?? []).filter(c => c.change !== 'same'), [plan.data])
  const hasConsentItems = consentApps.length > 0 || consentChecks.length > 0

  if (!open) return null

  const submit = async () => {
    if (!plan.data) return
    setError(null)
    setStarted(false)
    // The last job's answer must not stand in for this one's.
    qc.removeQueries({ queryKey: ['template-update-status', agentSlug] })
    try {
      await applyUpdate.mutateAsync({
        agent_slug: agentSlug,
        from_version: plan.data.from_version ?? '',
        persona_sha256: plan.data.persona?.sha256 ?? '',
        consent_scope: plan.data.consent_scope === 'everyone' ? 'everyone' : 'own',
        ...(approveAll && hasConsentItems
          ? {
              approve_apps: Object.fromEntries(consentApps.map(a => [a.slug, a.sig])),
              approve_checks: Object.fromEntries(consentChecks.map(c => [c.name, c.sig])),
              // The apps whose server this dialog showed: the consent covers it for every copy.
              approve_servers: consentApps.filter(a => a.adds_server).map(a => a.slug),
            }
          : {}),
      })
      setStarted(true)
    } catch (e) {
      setError((e as Error).message)
    }
  }

  const take = async (k: TemplateUpdateKept) => {
    try {
      const r = await takeNew.mutateAsync({ agent_slug: agentSlug, new_path: k.new_path })
      setTaken(t => ({ ...t, [k.new_path]: r.status === 'replaced' ? 'updated' : r.status || 'done' }))
    } catch (e) {
      setTaken(t => ({ ...t, [k.new_path]: `failed: ${(e as Error).message}` }))
    }
  }

  const list = (title: string, items: string[]) =>
    items.length > 0 ? (
      <div className="mb-3">
        <div className="font-medium text-primary mb-1">{title}</div>
        <ul className="list-disc pl-5 space-y-0.5 text-secondary">
          {items.map((it, i) => <li key={i}>{it}</li>)}
        </ul>
      </div>
    ) : null

  const keptGroup = (title: string, items: TemplateUpdateKept[], withTake: boolean, testId: string) =>
    items.length > 0 ? (
      <div className="mb-3" data-testid={testId}>
        <div className="font-medium text-primary mb-1">{title}</div>
        <ul className="list-disc pl-5 space-y-1 text-secondary">
          {items.map((k, i) => (
            <li key={i} data-testid="kept-row">
              <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-1">
                <span>{k.what}</span>
                {keptNote(k.reason) && <span className="text-tertiary">{keptNote(k.reason)}</span>}
                {withTake && k.new_path && (
                  taken[k.new_path]
                    ? <span className="text-2xs text-tertiary">{taken[k.new_path]}</span>
                    : (
                      <Button type="button" onClick={() => take(k)} disabled={takeNew.isPending}>
                        {UPDATE_THIS_FILE}
                      </Button>
                    )
                )}
              </span>
            </li>
          ))}
        </ul>
      </div>
    ) : null

  const keptList = (all: TemplateUpdateKept[], withTake: boolean) => {
    const removed = all.filter(k => k.reason === 'removed locally')
    const rest = all.filter(k => k.reason !== 'removed locally')
    return (<>
    {removed.length > 0 && (
      <div className="mb-3" data-testid="removed-list">
        <div className="font-medium text-primary mb-1">Left out, because you removed them</div>
        <ul className="list-disc pl-5 space-y-0.5 text-secondary">
          {removed.map((k, i) => <li key={i}>{k.what}</li>)}
        </ul>
      </div>
    )}
    {keptGroup(NOT_UPDATED, rest.filter(k => CHANGED_REASONS.has(k.reason)), withTake, 'kept-changed')}
    {keptGroup(NOT_UPDATED_OTHER, rest.filter(k => !CHANGED_REASONS.has(k.reason)), withTake, 'kept-other')}
    </>)
  }

  const body = () => {
    if (report) {
      return (
        <div className="text-xs" data-testid="update-report">
          <p className="text-sm text-primary mb-3">
            Updated to <strong>{report.to_version}</strong>.
            {report.unchanged ? ` ${otherPartsUpToDate(report.unchanged, true)}` : ''}
          </p>
          {list(UPDATED, report.replaced)}
          {list('Added', report.added)}
          {keptList(report.kept, true)}
          {list('App releases waiting for approval on their cards', report.pending_apps)}
          {list('Checks offered, not mandatory', report.offered_checks)}
          {report.mcps?.requested?.length ? list('MCPs waiting for an admin', report.mcps.requested) : null}
          {report.skills?.moved?.length ? list(SKILLS_UPDATED, report.skills.moved) : null}
          {report.notes?.length ? list('Notes', report.notes) : null}
          {list(TASK_PINS_HEADING, taskPinNotes(report))}
          {(report.members?.user_setup_kept ?? 0) > 0 && (
            <p className="text-tertiary">
              {report.members!.user_setup_kept} member(s) keep their own onboarding guide, edited since it was seeded.
            </p>
          )}
        </div>
      )
    }
    if (failed) {
      return (
        <p className="text-xs text-status-danger-fg">
          The update failed: {status.data?.error || (lost ? 'the platform restarted while it ran' : 'unknown error')}. What was applied stays. Press Update again to resume.
        </p>
      )
    }
    if (started) {
      return <p className="text-xs text-secondary">Updating… The report lands here and in your notifications.</p>
    }
    if (plan.isLoading) return <p className="text-xs text-secondary">Reading the community list and comparing…</p>
    if (plan.isError) {
      const problems = refusalProblems(plan.error)
      if (problems.length > 0) {
        return (
          <div className="text-xs text-status-danger-fg" data-testid="plan-problems">
            <p className="mb-1">The new version cannot be used:</p>
            <ul className="list-disc pl-5 space-y-0.5">
              {problems.map((it, i) => <li key={i}>{it}</li>)}
            </ul>
          </div>
        )
      }
      return <p className="text-xs text-status-danger-fg">{(plan.error as Error)?.message || 'The plan could not be read.'}</p>
    }
    const p = plan.data
    if (!p) return null
    return (
      <div className="text-xs">
        <p className="text-sm text-primary mb-3">
          <strong>{p.display_name}</strong> {p.from_version || 'unknown'} → <strong>{p.to_version}</strong>
        </p>
        {list(WILL_BE_UPDATED, p.replaced)}
        {list('Will be added', p.added)}
        {keptList(p.kept, false)}
        {p.persona && <PersonaPlan persona={p.persona} />}
        {p.unchanged > 0 && <p className="text-tertiary mb-3">{otherPartsUpToDate(p.unchanged, false)}</p>}
        {p.mcps?.new?.length ? list('MCPs the new version needs', p.mcps.new) : null}
        {p.skills?.moves?.length ? list(SKILLS_HEADING, p.skills.moves) : null}
        {list(TASK_PINS_HEADING, taskPinNotes(p))}

        {hasConsentItems && (
          <div className="rounded-card border border-subtle p-3" data-testid="update-consent">
            <TemplateApps
              // A plan fetched again with another scope opens its details anew.
              key={p.consent_scope}
              apps={consentApps}
              checks={consentChecks}
              detailsOpen={tickReachesEveryMember(p.consent_scope === 'everyone' ? 'everyone' : 'own', consentApps)}
              approval={{
                checked: approveAll,
                onChange: setApproveAll,
                scope: p.consent_scope === 'everyone' ? 'everyone' : 'own',
                testId: 'update-consent-checkbox',
                hint: approvalHint('update'),
              }}
            />
          </div>
        )}
      </div>
    )
  }

  return (
    // The panel is bounded by the VISIBLE viewport (dvh: a phone's URL bar
    // takes part of 100vh) and its body is the one part that scrolls
    // (min-h-0, or a flex child grows to its content and pushes the footer
    // out of the clipped panel — the 2026-09-19 phone pass: the buttons cut
    // in half below the screen, unreachable by scrolling).
    <Dialog
      onClose={onClose}
      busy={applyUpdate.isPending}
      aria-labelledby="agent-update-title"
      panelClassName={`${DIALOG_PANEL} max-w-2xl max-h-[calc(100vh-1.5rem)] supports-[height:100dvh]:max-h-[calc(100dvh-1.5rem)] sm:max-h-[calc(100vh-4rem)] sm:supports-[height:100dvh]:max-h-[calc(100dvh-4rem)] flex flex-col overflow-hidden`}
    >
      <div className="contents" data-testid="update-modal-panel">
        <div className="shrink-0 flex items-center justify-between px-5 py-4 border-b border-subtle">
          <h3 id="agent-update-title" className="text-base font-semibold text-primary">Update from the template</h3>
          <button type="button" aria-label="Close" onClick={onClose} className="text-tertiary hover:text-primary text-lg leading-none">&times;</button>
        </div>
        <div className="flex-1 min-h-0 overflow-y-auto px-5 py-4">
          {body()}
          {error && (
            <p className="text-xs text-status-danger-fg mt-3 flex flex-wrap items-center gap-2">
              {error}
              {(error === CATALOG_CHANGED || error === SCOPE_CHANGED) && (
                <Button size="xs" onClick={() => { setError(null); void plan.refetch() }}
                  data-testid="update-look-again">{LOOK_AGAIN}</Button>
              )}
            </p>
          )}
        </div>
        <div className="shrink-0 flex justify-end gap-2 px-5 py-3 border-t border-subtle">
          <Button size="md" onClick={onClose}>
            {report || failed ? 'Close' : 'Cancel'}
          </Button>
          {(!started || failed) && (
            <Button
              variant="primary"
              size="md"
              onClick={submit}
              disabled={!plan.data || applyUpdate.isPending}
              data-testid="update-submit"
            >
              {applyUpdate.isPending ? 'Starting…' : approveAll && hasConsentItems ? 'Update and approve' : 'Update'}
            </Button>
          )}
        </div>
      </div>
    </Dialog>
  )
}

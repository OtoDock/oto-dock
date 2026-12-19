import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useFlag } from '../../hooks/useFlag'
import { useTitleGeneration, useSaveTitleGeneration, useCheckTitleGeneration } from '../../api/titleGeneration'
import { useMcpAutoUpdateLog, type UpdateHistoryLine } from '../../api/mcps'
import { useMemorySettings, useUpdateMemorySettings, type MemorySettings } from '../../api/memory'
import {
  usePlatformSettings,
  useSavePlatformSettings,
  useConcurrencyStats,
  useStorageUsage,
} from './PlatformPage.hooks'
import { ConcurrencyRow, QuotaRow, SettingsUnread } from './PlatformPage.shared'
import type { PlatformSettings } from './PlatformPage.types'
import { SaveState, SettingRow } from '../../components/ui/SettingsControls'
import { useSaveState, type SaveStateApi, type SaveStatus } from '../../hooks/useSaveState'
import InfoTip from '../../components/ui/InfoTip'
import OffboardedArchivesCard from './OffboardedArchivesCard'
import NotebookSettingsCard from './NotebookSettingsCard'
import { formatBytes, relativeTime, TIMEZONE_OPTIONS, MCP_STATUS_LABEL } from './PlatformPage.format'
import { apiJson, withMessage } from '../../lib/http/apiJson'
import { useDialogs } from '../../components/ui/dialogs'
import Button from '../../components/ui/Button'
import { Input, Select } from '../../components/ui/Field'
import { BADGE_BASE, BADGE_TONE, CARD } from '../../components/ui/classes'

// ---------------------------------------------------------------------------
// Storage & Retention card (Setup → System Settings). Settings ride the shared
// platform-settings PUT; usage + run-now hit api/admin/admin_storage.py.
// ---------------------------------------------------------------------------

function StorageRetentionCard({
  enabled, days, onEnabledChange, onDaysChange, onSaveDays,
  workingEnabled, workingDays, onWorkingEnabledChange, onWorkingDaysChange, onSaveWorkingDays,
  chatRowsDays, forcedKeys, stateOf, unread,
}: {
  enabled: boolean
  days: string
  onEnabledChange: (v: boolean) => void
  onDaysChange: (v: string) => void
  onSaveDays: () => void
  workingEnabled: boolean
  workingDays: string
  onWorkingEnabledChange: (v: boolean) => void
  onWorkingDaysChange: (v: string) => void
  onSaveWorkingDays: () => void
  chatRowsDays: string
  forcedKeys: string[]
  stateOf: (key: string) => SaveStatus
  unread: boolean
}) {
  const qc = useQueryClient()
  const { data: usage } = useStorageUsage()
  const [running, setRunning] = useState(false)
  const [result, setResult] = useState<string | null>(null)
  const [resultOk, setResultOk] = useState(true)

  const runNow = async (dryRun: boolean) => {
    setRunning(true); setResult(null)
    try {
      const d = await apiJson<RetentionRun>('/v1/admin/retention/run-now', {
        method: 'POST', body: JSON.stringify({ dry_run: dryRun }),
      }).catch(withMessage('Request failed'))
      const freed = (d.bytes_freed || 0) + (d.orphan_bytes || 0)
        + (d.codex_junk_bytes || 0) + (d.tarball_bytes || 0) + (d.offboarded_bytes || 0)
        + (d.remote_bytes_freed || 0) + (d.working_files_bytes || 0) + (d.history_bytes_freed || 0)
      const workingFiles = (d.working_uploads_binned || 0) + (d.working_screenshots_deleted || 0)
      const reached = (d.remote_machines ?? []).filter((m) => m.reached).length
      setResultOk(true)
      setResult(
        `${dryRun ? 'Would free' : 'Freed'} ${formatBytes(freed)} · `
        + `${d.chats_flagged ?? 0} chats aged out · ${d.orphans_deleted ?? 0} orphans · `
        + `${d.codex_junk_files ?? 0} junk files`
        + `${reached ? ` · ${d.remote_session_files_deleted ?? 0} session files on ${reached} machine${reached === 1 ? '' : 's'}` : ''}`
        + `${d.offboarded_deleted ? ` · ${d.offboarded_deleted} archives of removed people` : ''}`
        + `${workingFiles ? ` · ${workingFiles} old uploads and screenshots` : ''}`
        + `${d.history_chats_deleted ? ` · ${d.history_chats_deleted} old chats` : ''}`
        + `${d.working_files_grace_until ? ` · Old uploads wait until ${new Date(d.working_files_grace_until).toLocaleDateString()}` : ''}`
        + `${d.errors ? ` · ${d.errors} errors` : ''}`,
      )
      if (!dryRun) {
        qc.invalidateQueries({ queryKey: ['storage-usage'] })
        qc.invalidateQueries({ queryKey: ['offboarded-archives'] })
      }
    } catch {
      setResultOk(false)
      setResult('The cleanup did not run. Try again.')
    } finally {
      setRunning(false)
    }
  }

  const last = usage?.retention?.last_sweep
  // A null is a value nobody measured yet (the machines' files before the
  // first sweep reached one): shown as a dash, never as zero.
  const usageRows: Array<[string, number | null | undefined]> = [
    ['Agents folder, total', usage?.agents_bytes],
    ['Session files', usage?.session_files_bytes],
    ['Session files on machines', usage?.remote_session_files_bytes],
    ['Codex junk', usage?.codex_junk_bytes],
    ['Recover bin', usage?.recover_bin_bytes],
    ['Server cache', usage?.sessions_dir_bytes],
    ['Logs', usage?.logs_bytes],
  ]

  return (
    <div className={`${CARD} p-5 space-y-5`}>
      <h3 className="text-sm font-semibold text-primary">Storage and Retention</h3>
      {unread && <SettingsUnread />}

      <SettingRow save={stateOf('session_retention_enabled')}
        label="Clean up old chat session files"
        htmlFor="session-retention-enabled"
        description="Chats left untouched for the period below lose their session files."
        info={<>
          The cleanup runs on this server and on the machines the chats ran on. Their full history
          stays saved. Reopening one starts a fresh session from that history.
        </>}
      >
        <input
          id="session-retention-enabled"
          type="checkbox"
          checked={enabled}
          onChange={(e) => onEnabledChange(e.target.checked)}
          disabled={unread || forcedKeys.includes('session_retention_enabled')}
          className="h-4 w-4 accent-action"
        />
      </SettingRow>

      <SettingRow save={stateOf('session_retention_days')}
        label="Days to keep session files"
        htmlFor="session-retention-days"
        description="Minimum 7, 60 by default."
        info="Sessions idle longer than this are removed in the daily cleanup."
      >
        <Input
          id="session-retention-days"
          type="number"
          value={days}
          onChange={(e) => onDaysChange(e.target.value)}
          onBlur={onSaveDays}
          min={7}
          disabled={unread || !enabled || forcedKeys.includes('session_retention_days')}
          className="max-w-20 text-right"
        />
      </SettingRow>

      <SettingRow save={stateOf('working_files_retention_enabled')}
        label="Clean up old uploads"
        htmlFor="working-files-enabled"
        description="Old uploads go to the Recover bin first. Then they are deleted for good."
        info={<>
          An upload goes to the Recover bin for 7 days after the period below. Its copy on a paired
          computer goes too. Browser screenshots go after 30 days. Nothing else in a workspace is
          touched. After an update, this cleanup waits 30 days before it starts.
        </>}
      >
        <input
          id="working-files-enabled"
          type="checkbox"
          checked={workingEnabled}
          disabled={unread || forcedKeys.includes('working_files_retention_enabled')}
          onChange={(e) => onWorkingEnabledChange(e.target.checked)}
          className="h-4 w-4 accent-action"
        />
      </SettingRow>

      <SettingRow save={stateOf('working_files_retention_days')}
        label="Days to keep uploads"
        htmlFor="working-files-days"
        description="From 7 to 3650."
        info="A file left untouched for longer than this is removed in the daily cleanup."
      >
        <Input
          id="working-files-days"
          type="number"
          value={workingDays}
          onChange={(e) => onWorkingDaysChange(e.target.value)}
          onBlur={onSaveWorkingDays}
          min={7}
          max={3650}
          disabled={unread || !workingEnabled || forcedKeys.includes('working_files_retention_days')}
          className="max-w-20 text-right"
        />
      </SettingRow>

      {chatRowsDays && (
        <p className="text-sm text-secondary">
          Chats left untouched for {chatRowsDays} days are deleted for good on this server.
        </p>
      )}

      <div>
        <p className="text-sm font-medium text-primary mb-2">Disk usage</p>
        <div className="grid grid-cols-2 sm:grid-cols-3 gap-x-6 gap-y-1">
          {usageRows.map(([label, bytes]) => (
            <div key={label} className="flex items-center justify-between gap-2 text-xs">
              <span className="text-tertiary truncate">{label}</span>
              <span className="text-primary tabular-nums shrink-0">{usage ? (bytes === null ? '—' : formatBytes(bytes)) : '…'}</span>
            </div>
          ))}
        </div>
        {last && (
          <p className="text-xs text-tertiary mt-2">
            Last cleanup: {new Date(String(last.ran_at)).toLocaleString()} ·
            freed {formatBytes(
              (Number(last.bytes_freed) || 0) + (Number(last.orphan_bytes) || 0)
              + (Number(last.codex_junk_bytes) || 0) + (Number(last.tarball_bytes) || 0)
              + (Number(last.offboarded_bytes) || 0) + (Number(last.remote_bytes_freed) || 0),
            )}
            {(Number(last.recover_bin_rows_pruned) || Number(last.recover_bin_orphans_deleted))
              ? ` · ${(Number(last.recover_bin_rows_pruned) || 0) + (Number(last.recover_bin_orphans_deleted) || 0)} old recover bin entries removed`
              : ''}
          </p>
        )}
      </div>

      <div className="flex items-center gap-3 flex-wrap">
        <Button variant="primary" size="xs"
          onClick={() => runNow(false)}
          disabled={running}
        >
          {running ? 'Running…' : 'Run cleanup now'}
        </Button>
        <Button variant="secondary" size="xs"
          onClick={() => runNow(true)}
          disabled={running}
        >
          Dry run
        </Button>
        {result && (
          <span className={`text-xs font-medium ${resultOk ? 'text-status-success-fg' : 'text-status-danger-fg'}`}>
            {result}
          </span>
        )}
      </div>
    </div>
  )
}
// ---------------------------------------------------------------------------
// Storage Quotas card (Setup → System Settings). Per-agent disk limits on local agent
// folders; settings ride the shared platform-settings PUT. Enforcement is hard
// (XFS) only when the kernel tier is on — otherwise measurement + warnings.
// ---------------------------------------------------------------------------
function StorageQuotasCard({
  values, enforced, forcedKeys, onChange, onSave, stateOf, unread,
}: {
  values: Record<string, string>
  enforced: boolean
  forcedKeys: string[]
  onChange: (k: string, v: string) => void
  onSave: (k: string) => void
  stateOf: (key: string) => SaveStatus
  unread: boolean
}) {
  const isForced = (k: string) => unread || forcedKeys?.includes(k)
  // An empty field is no number: it has no hint, never "Unlimited".
  const gbHint = (mb: string) => {
    if (unread || mb.trim() === '') return undefined
    const n = Number(mb)
    if (!Number.isFinite(n) || n <= 0) return 'Unlimited'
    return n % 1024 === 0 ? `${n / 1024} GB` : `${(n / 1024).toFixed(1)} GB`
  }
  const inodeHint = (v: string) => {
    if (unread || v.trim() === '') return undefined
    return Number(v) > 0 ? `${Number(v).toLocaleString()} files` : 'Unlimited'
  }

  return (
    <div className={`${CARD} p-5 space-y-5`}>
      <div className="flex items-center justify-between gap-3">
        <h3 className="text-sm font-semibold text-primary">Storage Quotas</h3>
        {!unread && (
          <span className={`${BADGE_BASE} ${BADGE_TONE[enforced ? 'success' : 'neutral']} shrink-0`}>
            {enforced ? 'Hard enforcement on XFS' : 'Measurement and warnings'}
          </span>
        )}
      </div>
      {unread && <SettingsUnread />}

      <p className="text-xs text-tertiary">
        Disk limits for each agent's folders on this server. A warning goes out at 90, 95
        and 100% full. The owner gets it for a personal folder. Managers and editors get it
        for a shared folder. Set a limit to <span className="font-medium">0</span> for unlimited.{' '}
        {enforced
          ? 'Hard limits are on. Nothing can be written past a limit. Remote machines follow the same limits. Files copied back into a full folder fail and retry later.'
          : 'Measurement and warnings only. Hard limits need the agents data folder on an XFS volume with project quota. They then turn on by themselves.'}
      </p>

      <QuotaRow
        label="Shared agent folder"
        desc="Workspace, knowledge and settings together"
        hint={gbHint(values.quota_shared_folder_mb)}
        unit="MB"
        value={values.quota_shared_folder_mb}
        forced={isForced('quota_shared_folder_mb')}
        onChange={(v) => onChange('quota_shared_folder_mb', v)}
        onSave={() => onSave('quota_shared_folder_mb')}
        save={stateOf('quota_shared_folder_mb')}
      />
      <QuotaRow
        label="Per-user folder"
        desc="each user's personal users/{name}/ folder"
        hint={gbHint(values.quota_user_folder_mb)}
        unit="MB"
        value={values.quota_user_folder_mb}
        forced={isForced('quota_user_folder_mb')}
        onChange={(v) => onChange('quota_user_folder_mb', v)}
        onSave={() => onSave('quota_user_folder_mb')}
        save={stateOf('quota_user_folder_mb')}
      />

      <details className="group">
        <summary className="text-xs font-medium text-secondary cursor-pointer select-none hover:text-primary">
          File-count limits, advanced and off by default
        </summary>
        <div className="mt-3 space-y-4">
          <QuotaRow
            label="Shared folder file limit"
            desc="Max files in the shared agent folder"
            hint={inodeHint(values.quota_shared_folder_inodes)}
            unit="files"
            value={values.quota_shared_folder_inodes}
            forced={isForced('quota_shared_folder_inodes')}
            onChange={(v) => onChange('quota_shared_folder_inodes', v)}
            onSave={() => onSave('quota_shared_folder_inodes')}
            save={stateOf('quota_shared_folder_inodes')}
          />
          <QuotaRow
            label="Per-user folder file limit"
            desc="Max files in each user's personal folder"
            hint={inodeHint(values.quota_user_folder_inodes)}
            unit="files"
            value={values.quota_user_folder_inodes}
            forced={isForced('quota_user_folder_inodes')}
            onChange={(v) => onChange('quota_user_folder_inodes', v)}
            onSave={() => onSave('quota_user_folder_inodes')}
            save={stateOf('quota_user_folder_inodes')}
          />
        </div>
      </details>
    </div>
  )
}
// Chat-title generation — provider/model sourced from the Direct LLM execution
// layer (replaces the old per-key OpenAI title path). Toggle + model dropdown +
// Active/Inactive badge, mirroring the phone Turn-Classifier card.
/** The retention sweep's counts (a dry run counts what it would remove). */
interface RetentionRun {
  bytes_freed?: number
  orphan_bytes?: number
  codex_junk_bytes?: number
  tarball_bytes?: number
  offboarded_bytes?: number
  remote_bytes_freed?: number
  chats_flagged?: number
  orphans_deleted?: number
  codex_junk_files?: number
  offboarded_deleted?: number
  remote_session_files_deleted?: number
  working_uploads_binned?: number
  working_screenshots_deleted?: number
  working_files_bytes?: number
  working_files_grace_until?: string
  history_chats_deleted?: number
  history_bytes_freed?: number
  /** One row per machine asked; `reached` is false when it did not answer. */
  remote_machines?: Array<{
    machine_id: string
    name: string
    files: number
    bytes: number
    deleted: number
    deleted_bytes: number
    reached: boolean
  }>
  errors?: number
}

// ---------------------------------------------------------------------------
// The two memory size caps (Setup → System Settings, the Memory card). Each
// keeps a draft and saves when the field is left, so a half-typed number
// never reaches the server's range check; a value out of range goes back to
// the saved one. The ranges mirror the route's (proxy memory_file
// GROW_CAP_RANGE and ENTRY_CAP_RANGE); they live here, not in the API
// module, so a test that mocks the API module's hooks never meets them.
// ---------------------------------------------------------------------------

const GROW_CAP_RANGE = { min: 16384, max: 65536 } as const
const ENTRY_CAP_RANGE = { min: 256, max: 65536 } as const

const CAP_FIELDS = [
  {
    key: 'topic_grow_cap_bytes', id: 'memory-grow-cap', label: 'Growth cap in bytes',
    tip: 'A topic over this size no longer grows. The agent is asked to shrink it first. Edits that make it smaller always work.',
    range: GROW_CAP_RANGE, step: 1024, hint: 'From 16,384 to 65,536.',
  },
  {
    key: 'entry_cap_bytes', id: 'memory-entry-cap', label: 'Entry cap in bytes',
    tip: 'The most one edit may add to a topic. A memory entry is a fact, a rule or a pointer, not a log.',
    range: ENTRY_CAP_RANGE, step: 256, hint: 'From 256 to 65,536.',
  },
] as const
type CapKey = typeof CAP_FIELDS[number]['key']
const NO_NOTES: Record<CapKey, string> = { topic_grow_cap_bytes: '', entry_cap_bytes: '' }

export function MemoryCapsFields({ memory, run, stateOf, saveMemory }: {
  memory: Pick<MemorySettings, CapKey>
  run: SaveStateApi['run']
  stateOf: (key: string) => SaveStatus
  saveMemory: { mutateAsync: (patch: Partial<MemorySettings>) => Promise<unknown> }
}) {
  const [drafts, setDrafts] = useState<Record<CapKey, string>>({
    topic_grow_cap_bytes: String(memory.topic_grow_cap_bytes),
    entry_cap_bytes: String(memory.entry_cap_bytes),
  })
  // The saved values fill the drafts when they arrive or change (in render).
  const [filledFrom, setFilledFrom] = useState(memory)
  if (filledFrom !== memory) {
    setFilledFrom(memory)
    setDrafts({
      topic_grow_cap_bytes: String(memory.topic_grow_cap_bytes),
      entry_cap_bytes: String(memory.entry_cap_bytes),
    })
  }
  // A value outside the range goes back to the saved one, and the field
  // says so until the next change.
  const [notes, setNotes] = useState<Record<CapKey, string>>(NO_NOTES)
  const leave = (key: CapKey, range: { min: number; max: number }) => {
    const n = parseInt(drafts[key], 10)
    const back = () => setDrafts((d) => ({ ...d, [key]: String(memory[key]) }))
    if (n === memory[key]) {
      back()
      return
    }
    if (!Number.isFinite(n) || n < range.min || n > range.max) {
      back()
      setNotes((m) => ({ ...m, [key]: `Outside the range, set back to ${memory[key].toLocaleString('en-US')}.` }))
      return
    }
    void run(key, () => saveMemory.mutateAsync({ [key]: n }), { failTitle: 'The memory setting was not saved', revert: back })
  }
  return (
    <>
      {CAP_FIELDS.map((f) => (
        <div key={f.key}>
          <div className="mb-1">
            <label htmlFor={f.id} className="text-xs text-secondary">{f.label}</label>
            <InfoTip label={f.label}>{f.tip}</InfoTip>
            <SaveState state={stateOf(f.key)} />
          </div>
          <Input id={f.id} type="number" min={f.range.min} max={f.range.max} step={f.step}
            value={drafts[f.key]}
            onChange={(e) => {
              const value = e.target.value
              setDrafts((d) => ({ ...d, [f.key]: value }))
              setNotes((m) => (m[f.key] ? { ...m, [f.key]: '' } : m))
            }}
            onBlur={() => leave(f.key, f.range)}
          />
          <span className="block text-3xs text-tertiary mt-1" role="status">{notes[f.key] || f.hint}</span>
        </div>
      ))}
    </>
  )
}

export function ChatTitleGenerationCard() {
  const { data: tg, isLoading } = useTitleGeneration()
  const saveMutation = useSaveTitleGeneration()
  const check = useCheckTitleGeneration()
  const { stateOf, run } = useSaveState()

  if (isLoading || !tg) {
    return (
      <div className={`${CARD} p-5`}>
        <p className="text-sm text-secondary">Loading...</p>
      </div>
    )
  }

  const autoLabel = (!tg.selected_model && tg.active_model)
    ? `Auto: ${tg.active_model}`
    : 'Auto: first configured provider'
  // Configured is not working: the last title (or Check) says which it is.
  const failing = tg.active && tg.last_attempt?.ok === false
  const badge = !tg.active ? 'Inactive' : failing ? 'Not working' : 'Active'

  return (
    <div className={`${CARD} p-5 space-y-4`}>
      <div className="flex items-center justify-between">
        <h3 className="text-sm font-semibold text-primary">Chat Title Generation</h3>
        <span className={`${BADGE_BASE} ${BADGE_TONE[failing ? 'warning' : tg.active ? 'success' : 'neutral']}`}>
          {badge}
        </span>
      </div>
      <p className="text-xs text-tertiary">
        Gives a new dashboard chat a short title with an emoji. It sums up the first
        message and reply. The provider and model come from the Direct LLM AI engine.
        No separate API key is needed.
      </p>

      {/* Enable toggle */}
      <SettingRow
        label="Enabled"
        htmlFor="title-gen-enabled"
        info="When off, titles stay as the first words of the prompt."
        save={stateOf('enabled')}
      >
        <input
          id="title-gen-enabled"
          type="checkbox"
          checked={tg.enabled}
          onChange={(e) => {
            const enabled = e.target.checked
            void run('enabled', () => saveMutation.mutateAsync({ enabled }), { failTitle: 'The title setting was not saved' })
          }}
          disabled={saveMutation.isPending}
          className="h-4 w-4 accent-action"
        />
      </SettingRow>

      {/* Model — flex-wrap + w-full on mobile: the long "label — model" option
          text otherwise forces the select past the page width */}
      <div className="flex flex-wrap items-center justify-between gap-4">
        <div className="flex-1">
          <p className="text-sm font-medium text-primary mb-0.5"><label>Model</label><SaveState state={stateOf('model')} /></p>
        </div>
        <Select
          value={tg.selected_model}
          onChange={(e) => {
            const model = e.target.value
            void run('model', () => saveMutation.mutateAsync({ model }), { failTitle: 'The title model was not saved' })
          }}
          disabled={!tg.enabled || saveMutation.isPending}
          className="sm:w-auto min-w-0 max-w-full"
        >
          <option value="">{autoLabel}</option>
          {tg.options.map((o) => (
            <option key={o.model} value={o.model}>{o.label} ({o.model})</option>
          ))}
        </Select>
      </div>

      {tg.unlisted_pin && (
        <p className="text-xs text-status-warning-fg" data-testid="title-gen-unlisted">
          The pinned model {tg.unlisted_pin} is no longer offered. Titles use Auto.
        </p>
      )}

      {!tg.active && tg.enabled && (
        <p className="text-xs text-status-warning-fg">
          No Direct LLM provider is set up. Add one in Setup, AI Engines, Direct LLM to turn this on.
        </p>
      )}

      {tg.active && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          <p className="min-w-0 flex-1 text-xs text-tertiary" data-testid="title-gen-last">
            {failing
              ? <span className="text-status-warning-fg">Titles are not being made: {tg.last_attempt?.reason}.</span>
              : tg.last_attempt?.ok
                ? tg.last_attempt.kind === 'credential'
                  ? 'The credential resolves. No title made since the server started.'
                  : 'The last title came through.'
                : 'No title tried since the server started. Check makes sure the credential resolves.'}
          </p>
          <Button variant="secondary" size="xs"
            type="button"
            onClick={() => check.mutate()}
            disabled={check.isPending}
            className="shrink-0"
          >
            {check.isPending ? 'Checking…' : 'Check'}
          </Button>
        </div>
      )}
      {check.isError && (
        <p className="text-xs text-status-danger-fg" role="alert">{(check.error as Error).message}</p>
      )}
    </div>
  )
}
// The weekly MCP and skill updates' last run, under the MCPs' row of the
// automatic updates (the log comes from its own endpoint).
function McpUpdateHistory() {
  const { data } = useMcpAutoUpdateLog()
  const runs = data?.runs || []
  const lastRunAt = data?.last_run_at || ''

  // Counts for the most recent run (rows arrive newest-first). The MCPs and
  // the skills log here, and `last_run_at` is the newest run of either: rows
  // older than it belong to an earlier run, so that run found nothing.
  const latestRunId = runs[0]?.run_id
  const ranLast = (Date.parse(runs[0]?.ts ?? '') || 0) >= (Date.parse(lastRunAt) || 0)
  const latest = latestRunId && ranLast ? runs.filter((r) => r.run_id === latestRunId) : []
  const count = (s: string) => latest.filter((r) => r.status === s).length

  let statusLine = 'Has not run yet. The first run happens in the next weekly window.'
  if (lastRunAt) {
    if (latest.length) {
      const parts = [
        `${count('updated')} updated`,
        count('failed') ? `${count('failed')} failed` : null,
        count('skipped_in_use') ? `${count('skipped_in_use')} skipped while in use` : null,
        count('held') ? `${count('held')} held` : null,
        count('needs_approval') ? `${count('needs_approval')} with a new source to approve` : null,
        count('waits_for_admin') ? `${count('waits_for_admin')} waiting for an admin` : null,
      ].filter(Boolean)
      statusLine = `Last run ${relativeTime(lastRunAt)}: ${parts.join(', ')}.`
    } else {
      statusLine = `Last run ${relativeTime(lastRunAt)}: everything was up to date.`
    }
  }

  return <p className="mt-1 text-xs text-tertiary" data-testid="mcp-auto-update-status">{statusLine}</p>
}

/** The update history's heading, and each kind's word in it. */
export const HISTORY_HEADING = 'Update history'
const KIND_WORD: Record<UpdateHistoryLine['kind'], string> = {
  tool: 'MCP', skill: 'Skill', app: 'App', agent: 'Agent',
}

/** A line's versions and what happened: "1.0.0 → 1.1.0, updated". */
function historyWords(line: UpdateHistoryLine): string {
  const versions = line.from_version && line.to_version && line.from_version !== line.to_version
    ? `${line.from_version} → ${line.to_version}`
    : line.to_version || line.from_version
  const what = MCP_STATUS_LABEL[line.status] || line.status
  return versions ? `${versions}, ${what}` : what
}

// What the automatic updates changed and when, for every kind, under the
// card's rows: the newest first, a waiting version with its reason.
function UpdateHistory() {
  const { data } = useMcpAutoUpdateLog()
  const lines = data?.history ?? []
  if (lines.length === 0) return null
  return (
    <details className="group border-t border-subtle pt-3" data-testid="update-history">
      <summary className="text-xs font-medium text-secondary cursor-pointer select-none hover:text-primary">
        {HISTORY_HEADING} ({lines.length})
      </summary>
      <ul className="mt-3 space-y-2">
        {lines.map((l, i) => (
          <li key={i} className="text-xs" data-testid="update-history-line">
            <div className="flex items-baseline justify-between gap-3">
              <span className="min-w-0 truncate">
                <span className="text-tertiary">{KIND_WORD[l.kind] ?? l.kind}</span>{' '}
                <span className="font-medium text-primary">{l.name}</span>
              </span>
              <span className="text-tertiary whitespace-nowrap">{relativeTime(l.ts)}</span>
            </div>
            <div className={l.status === 'failed' ? 'text-status-danger-fg' : 'text-secondary'}>{historyWords(l)}</div>
            {l.why && <div className="text-tertiary break-words line-clamp-3">{l.why}</div>}
          </li>
        ))}
      </ul>
    </details>
  )
}

/** One kind the community catalogs bring, with its own weekly switch. */
interface AutoUpdateKind {
  id: string
  label: string
  line: string
  checked: boolean
  forced: boolean
  save: SaveStatus
  onToggle: (v: boolean) => void
  below?: ReactNode
}

// The automatic updates of what comes from the community catalogs: one row
// for each kind, each with its own switch and setting. A kind that gains a
// weekly update is one more row.
function AutoUpdatesCard({ kinds }: { kinds: AutoUpdateKind[] }) {
  return (
    <div className={`${CARD} p-5 space-y-4`} data-testid="auto-updates-card">
      <div>
        <h3 className="inline text-sm font-semibold text-primary">Automatic updates</h3>
        <InfoTip label="Automatic updates">
          Once a week, in a quiet window, OtoDock takes new versions from the community catalogs by itself.
          An update that fails tells the admins.
        </InfoTip>
      </div>
      {kinds.map((k) => (
        <div key={k.id}>
          <SettingRow label={k.label} htmlFor={k.id} description={k.line} save={k.save}>
            <input
              id={k.id}
              type="checkbox"
              checked={k.checked}
              disabled={k.forced}
              onChange={(e) => k.onToggle(e.target.checked)}
              className="h-4 w-4 accent-action disabled:opacity-50 disabled:cursor-not-allowed"
            />
          </SettingRow>
          {k.below}
        </div>
      ))}
      <UpdateHistory />
    </div>
  )
}
// ---------------------------------------------------------------------------
// System Settings tab — operational platform settings (timezone, sessions,
// remote-machine policy, concurrency, storage, memory, MCP auto-update).
// ---------------------------------------------------------------------------

export default function SystemSettingsTab() {
  const dialogs = useDialogs()
  const { data, isLoading, failureCount } = usePlatformSettings()
  const saveMutation = useSavePlatformSettings()
  // Hide the remote-machine policy rows when this build ships without the
  // feature (settings for an absent feature are dead controls).
  const remoteMachinesAvailable = useFlag('remote_machines_available')
  const { data: stats } = useConcurrencyStats()
  const { data: memory } = useMemorySettings()
  const saveMemory = useUpdateMemorySettings()

  const [timezone, setTimezone] = useState('UTC')
  const [sessionTimeout, setSessionTimeout] = useState('3600')
  const [jwtExpiry, setJwtExpiry] = useState('168')
  const { stateOf, run } = useSaveState()
  const [idleTimeout, setIdleTimeout] = useState('900')
  const [fallbackUserOverride, setFallbackUserOverride] = useState(true)
  const [fallbackAgentDefault, setFallbackAgentDefault] = useState(false)
  const [allowUserPaired, setAllowUserPaired] = useState(true)
  const [interactiveCli, setInteractiveCli] = useState(false)
  const [retentionEnabled, setRetentionEnabled] = useState(true)
  const [retentionDays, setRetentionDays] = useState('')
  const [workingEnabled, setWorkingEnabled] = useState(true)
  const [workingDays, setWorkingDays] = useState('')
  const [archiveEnabled, setArchiveEnabled] = useState(true)
  const [archiveDays, setArchiveDays] = useState('')
  const [mcpAutoUpdate, setMcpAutoUpdate] = useState(true)
  const [appsAutoUpdate, setAppsAutoUpdate] = useState(true)
  const [skillsAutoUpdate, setSkillsAutoUpdate] = useState(true)
  const [agentsAutoUpdate, setAgentsAutoUpdate] = useState(true)
  const [windowsEnabled, setWindowsEnabled] = useState(true)
  const [quotas, setQuotas] = useState<Record<string, string>>({
    quota_shared_folder_mb: '',
    quota_user_folder_mb: '',
    quota_shared_folder_inodes: '',
    quota_user_folder_inodes: '',
  })

  // The saved settings fill the form when they arrive or change (in render).
  // The guard starts empty: settings already loaded when the tab mounts fill
  // it on the first render, never leaving the form's defaults to be saved.
  const [filledFrom, setFilledFrom] = useState<typeof data>(undefined)
  if (data && filledFrom !== data) {
    setFilledFrom(data)
    {
      setTimezone(data.platform_timezone || 'UTC')
      setSessionTimeout(data.session_timeout || '3600')
      setJwtExpiry(data.jwt_expiry_hours || '168')
      setIdleTimeout(data.session_idle_timeout || '900')
      setFallbackUserOverride(data.remote_fallback_user_override !== false)
      setFallbackAgentDefault(data.remote_fallback_agent_default === true)
      setAllowUserPaired(data.allow_user_paired_machines !== false)
      setInteractiveCli(data.interactive_cli_enabled === true)
      setRetentionEnabled(data.session_retention_enabled !== false)
      setRetentionDays(data.session_retention_days ?? '')
      setWorkingEnabled(data.working_files_retention_enabled !== false)
      setWorkingDays(data.working_files_retention_days ?? '')
      setArchiveEnabled(data.offboarded_retention_enabled !== false)
      setArchiveDays(data.offboarded_retention_days ?? '')
      setMcpAutoUpdate(data.mcp_auto_update_enabled !== false)
      setAppsAutoUpdate(data.community_apps_auto_update_enabled !== false)
      setSkillsAutoUpdate(data.community_skills_auto_update_enabled !== false)
      setAgentsAutoUpdate(data.community_agents_auto_update_enabled !== false)
      setWindowsEnabled(data.subscription_windows_enabled !== false)
      setQuotas({
        quota_shared_folder_mb: data.quota_shared_folder_mb ?? '',
        quota_user_folder_mb: data.quota_user_folder_mb ?? '',
        quota_shared_folder_inodes: data.quota_shared_folder_inodes || '0',
        quota_user_folder_inodes: data.quota_user_folder_inodes || '0',
      })
    }
  }

  // `revert` puts a toggle or a select back to the server's value as it is
  // when the refusal lands (two quick changes may both be refused); a typed
  // number stays.
  const stored = useRef(data)
  useLayoutEffect(() => { stored.current = data })
  const back = (apply: (d: PlatformSettings) => void) => () => { if (stored.current) apply(stored.current) }
  const save = (field: string, value: string | boolean, revert?: () => void) => {
    // Unread settings: no field holds what the server has, so none is saved.
    if (!data) return
    void run(field, () => saveMutation.mutateAsync({ [field]: value }),
      { failTitle: 'The setting was not saved', revert })
  }
  const isForced = (k: string) => (data?.forced_keys || []).includes(k)
  // The archive days: a destructive setting the server refuses out of range,
  // so its answer is shown, not swallowed.
  const saveArchiveDays = () => {
    if (!data || archiveDays === data.offboarded_retention_days) return
    void run('offboarded_retention_days', () => saveMutation.mutateAsync({ offboarded_retention_days: archiveDays }),
      { failTitle: 'The days to keep were not saved' })
  }

  const saveWorkingDays = () => {
    if (!data || workingDays === data.working_files_retention_days) return
    void run('working_files_retention_days', () => saveMutation.mutateAsync({ working_files_retention_days: workingDays }),
      { failTitle: 'The days to keep were not saved' })
  }

  const onQuotaChange = (k: string, v: string) => setQuotas((prev) => ({ ...prev, [k]: v }))
  const onQuotaSave = (k: string) => {
    if (data && quotas[k] !== (data as unknown as Record<string, string>)[k]) save(k, quotas[k])
  }

  // Once a read failed, the form shows unread (its storage cards say so and save
  // nothing) while the next try runs: a card inside it asks the same settings,
  // and "Loading..." would otherwise come back with each try while the server fails.
  if (isLoading && !failureCount) return <p className="text-sm text-secondary">Loading...</p>

  return (
    <div className="space-y-6">
      {/* System Settings */}
      <div className={`${CARD} p-5 space-y-5`}>
        <h3 className="text-sm font-semibold text-primary">System Settings</h3>

        {/* Timezone */}
        <SettingRow save={stateOf('platform_timezone')}
          label="Platform Timezone"
          htmlFor="platform-timezone"
          info="Used for scheduled tasks and for the date and time agents see in messages."
        >
          <Select
            id="platform-timezone"
            value={timezone}
            onChange={(e) => { setTimezone(e.target.value); save('platform_timezone', e.target.value, back((d) => setTimezone(d.platform_timezone || 'UTC'))) }}
          >
            {TIMEZONE_OPTIONS.map(tz => (
              <option key={tz} value={tz}>{tz}</option>
            ))}
          </Select>
        </SettingRow>

        {/* Session Timeout */}
        <div className="flex items-center justify-between gap-4">
          <div className="flex-1">
            <p className="text-sm font-medium text-primary mb-0.5"><label>Session Timeout</label><SaveState state={stateOf('session_timeout')} /></p>
            <p className="text-xs text-tertiary">
              The longest a single agent session may run, in seconds, before it times out.
            </p>
          </div>
          <div className="flex items-center gap-2">
            <Input
              type="number"
              value={sessionTimeout}
              onChange={(e) => setSessionTimeout(e.target.value)}
              onBlur={() => { if (sessionTimeout !== data?.session_timeout) save('session_timeout', sessionTimeout) }}
              min={60}
              className="max-w-24 text-right"
            />
          </div>
        </div>

        {/* JWT Expiry */}
        <SettingRow save={stateOf('jwt_expiry_hours')}
          label="Login Session Duration"
          htmlFor="jwt-expiry-hours"
          description="Active users stay signed in, so this only signs out idle sessions."
          info="Hours of inactivity before a user must sign in again."
        >
          <Input
            id="jwt-expiry-hours"
            type="number"
            value={jwtExpiry}
            onChange={(e) => setJwtExpiry(e.target.value)}
            onBlur={() => { if (jwtExpiry !== data?.jwt_expiry_hours) save('jwt_expiry_hours', jwtExpiry) }}
            min={1}
            className="max-w-24 text-right"
          />
          <span className="text-xs text-tertiary">hours</span>
        </SettingRow>

        {/* Platform Public URL is set via DASHBOARD_PUBLIC_URL (config.env) —
            the admin field was removed; deployments configure it in compose. */}

        {/* Allow users to pair their own remote machines (kill-switch) */}
        {remoteMachinesAvailable && (<>
        <SettingRow save={stateOf('allow_user_paired_machines')}
          label="Allow users to pair their own remote machines"
          htmlFor="allow-user-paired-machines"
          description={<>
            <strong className="text-status-warning-fg">Turning this off disconnects every user-paired machine at once. It also removes their agent assignments and blocks new pairings.</strong>
            {' '}Admin-paired machines are unaffected.
          </>}
          info="Users can pair their own machines, like laptops or home servers. Their agents can then run there."
        >
          <input
            id="allow-user-paired-machines"
            type="checkbox"
            checked={allowUserPaired}
            onChange={async (e) => {
              const next = e.target.checked
              if (!next) {
                // Confirm before disabling so admins don't nuke user-paired
                // satellites accidentally.
                if (!(await dialogs.confirm({
                  title: 'Turn off user-paired machines?',
                  body: 'This disconnects every user-paired machine. It removes every machine ' +
                    'choice people made for their agents. New user pairings are refused until ' +
                    'you turn it on again.',
                  confirmLabel: 'Turn off',
                  tone: 'danger',
                }))) return
              }
              setAllowUserPaired(next)
              save('allow_user_paired_machines', next, back((d) => setAllowUserPaired(d.allow_user_paired_machines !== false)))
            }}
            className="h-4 w-4 accent-action"
          />
        </SettingRow>

        {/* Remote fallback: user override offline */}
        <SettingRow save={stateOf('remote_fallback_user_override')}
          label="Fall back to local when a user's machine is offline"
          htmlFor="remote-fallback-user-override"
          info="If a user's chosen machine is offline, the session runs on the platform instead."
        >
          <input
            id="remote-fallback-user-override"
            type="checkbox"
            checked={fallbackUserOverride}
            onChange={(e) => { const on = e.target.checked; setFallbackUserOverride(on); save('remote_fallback_user_override', on, back((d) => setFallbackUserOverride(d.remote_fallback_user_override !== false))) }}
            className="h-4 w-4 accent-action"
          />
        </SettingRow>

        {/* Remote fallback: agent default offline */}
        <SettingRow save={stateOf('remote_fallback_agent_default')}
          label="Fall back to local when the agent's remote target is offline"
          htmlFor="remote-fallback-agent-default"
          description="Off by default, because an admin often picks a machine to keep the data there."
          info="When a machine an admin chose is offline, the session runs on the platform instead."
        >
          <input
            id="remote-fallback-agent-default"
            type="checkbox"
            checked={fallbackAgentDefault}
            onChange={(e) => { const on = e.target.checked; setFallbackAgentDefault(on); save('remote_fallback_agent_default', on, back((d) => setFallbackAgentDefault(d.remote_fallback_agent_default === true))) }}
            className="h-4 w-4 accent-action"
          />
        </SettingRow>
        </>)}

        {/* Interactive terminal sessions (global kill-switch, default ON since R1.5) */}
        <SettingRow save={stateOf('interactive_cli_enabled')}
          label="Interactive terminal sessions"
          htmlFor="interactive-cli-enabled"
          info={<>
            Chats and tasks can run Claude Code or Codex as a live dashboard terminal.
            Off: every session runs the standard way, and the interactive switches are hidden.
          </>}
        >
          <input
            id="interactive-cli-enabled"
            type="checkbox"
            checked={interactiveCli}
            onChange={(e) => { const on = e.target.checked; setInteractiveCli(on); save('interactive_cli_enabled', on, back((d) => setInteractiveCli(d.interactive_cli_enabled === true))) }}
            className="h-4 w-4 accent-action"
          />
        </SettingRow>

        {/* Provider windows (default ON): the pool reads each OAuth account's
            session and weekly usage from the vendor. */}
        <SettingRow save={stateOf('subscription_windows_enabled')}
          label="Read subscription usage from the provider"
          htmlFor="subscription-windows-enabled"
          info={<>
            OtoDock asks Claude and ChatGPT for each connected account's session and weekly usage.
            It prefers the account that resets first. Both usage windows show on the AI Engines
            cards. Off: the shared subscriptions balance by recorded cost only.
          </>}
        >
          <input
            id="subscription-windows-enabled"
            type="checkbox"
            checked={windowsEnabled}
            onChange={(e) => { const on = e.target.checked; setWindowsEnabled(on); save('subscription_windows_enabled', on, back((d) => setWindowsEnabled(d.subscription_windows_enabled !== false))) }}
            className="h-4 w-4 accent-action"
          />
        </SettingRow>
      </div>

      {/* Concurrency */}
      <div className={`${CARD} p-5 space-y-5`}>
        <div>
          <h3 className="text-sm font-semibold text-primary">Concurrency</h3>
          <p className="text-xs text-tertiary mt-0.5">
            Fully automatic. Agent sessions on this server start when there is free memory. That
            covers chat, phone, tasks and meetings. Under load, the oldest idle sessions close before any new
            one is refused. No tuning needed.
          </p>
        </div>

        {/* Read-only live memory gauge — admission is automatic, no knobs. */}
        <div className="space-y-2">
          <div className="text-sm font-medium text-primary">
            {stats?.sessions?.active ?? 0} active local session{(stats?.sessions?.active ?? 0) === 1 ? '' : 's'}
          </div>
          {stats?.sessions && (
            <>
              <p className="text-xs text-tertiary">
                Room for about <strong>{stats.sessions.fit_heavy}</strong> more heavy or{' '}
                <strong>{stats.sessions.fit_light}</strong> light session{stats.sessions.fit_light === 1 ? '' : 's'} right now.
              </p>
              <div className="h-2 rounded-full bg-surface-muted overflow-hidden" title="Reserved vs budget">
                <div
                  className="h-full bg-status-info-solid"
                  style={{ width: `${Math.min(100, Math.round(100 * stats.sessions.reserved_mb / Math.max(1, stats.sessions.budget_mb)))}%` }}
                />
              </div>
              <p className="text-2xs text-tertiary font-mono">
                {(stats.sessions.reserved_mb / 1024).toFixed(1)} / {(stats.sessions.budget_mb / 1024).toFixed(1)} GB reserved
                {' · '}{(stats.sessions.available_mb / 1024).toFixed(1)} GB free of {(stats.sessions.total_mb / 1024).toFixed(1)} GB
              </p>
            </>
          )}
          {stats?.by_surface && (
            <p className="text-2xs text-tertiary font-mono">
              chat {stats.by_surface.chat} · task {stats.by_surface.task} · meeting {stats.by_surface.meeting} · phone {stats.by_surface.phone}
            </p>
          )}
        </div>

        {/* The one remaining knob: the shared idle-reap timeout. */}
        <ConcurrencyRow
          label="Idle timeout in seconds"
          info="Close an idle chat or task session after this long. When memory runs low, idle sessions may close sooner."
          value={idleTimeout}
          min={60}
          forced={isForced('session_idle_timeout')}
          onChange={setIdleTimeout}
          onSave={() => { if (idleTimeout !== (data?.session_idle_timeout || '')) save('session_idle_timeout', idleTimeout) }}
          save={stateOf('session_idle_timeout')}
          fieldKey="session_idle_timeout"
        />
      </div>

      {/* Memory — capture & injection tuning. The platform-wide enable lives in
          code (memory is always on); users clear their own memory in their
          settings and managers clear an agent's memory in agent settings. */}
      {memory && (
        <div className={`${CARD} p-5 space-y-4`}>
          <div>
            <h3 className="text-sm font-semibold text-primary">Memory</h3>
            <p className="text-xs text-tertiary mt-0.5">
              Agents keep their memory with the <code>memory</code> tool. What they save
              reaches their prompt by itself.
            </p>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <div className="mb-1">
                <label htmlFor="memory-inline-budget" className="text-xs text-secondary">Inline budget in bytes</label>
                <InfoTip label="Inline budget in bytes">
                  For each scope, the newest topics go into the prompt in full until this size is
                  used. The rest are listed with their sections.
                </InfoTip>
                <SaveState state={stateOf('inline_budget_bytes')} />
              </div>
              <Input id="memory-inline-budget" type="number" min={1024} step={1024}
                value={memory.inline_budget_bytes}
                onChange={(e) => {
                  const bytes = parseInt(e.target.value || '8192', 10)
                  void run('inline_budget_bytes', () => saveMemory.mutateAsync({ inline_budget_bytes: bytes }), { failTitle: 'The memory setting was not saved' })
                }}
              />
            </div>
            <div>
              <div className="mb-1">
                <label htmlFor="memory-nudge-turns" className="text-xs text-secondary">Turns before a capture nudge</label>
                <InfoTip label="Turns before a capture nudge">
                  After this many chat turns without a memory save, the agent gets a short
                  reminder. It comes with the next message.
                </InfoTip>
                <SaveState state={stateOf('nudge_turns')} />
              </div>
              <Input id="memory-nudge-turns" type="number" min={0}
                value={memory.nudge_turns}
                onChange={(e) => {
                  const turns = parseInt(e.target.value || '0', 10)
                  void run('nudge_turns', () => saveMemory.mutateAsync({ nudge_turns: turns }), { failTitle: 'The memory setting was not saved' })
                }}
              />
              <span className="block text-3xs text-tertiary mt-1">0 turns it off.</span>
            </div>
            <MemoryCapsFields memory={memory} run={run} stateOf={stateOf} saveMemory={saveMemory} />
          </div>
        </div>
      )}

      <NotebookSettingsCard />

      {/* Storage & Retention — hidden on the OtoDock cloud (operator owns disk
          policy: retention is forced ON at the default window server-side). */}
      {!data?.cloud && (
        <StorageRetentionCard
          enabled={retentionEnabled}
          days={retentionDays}
          onEnabledChange={(v) => { if (!data) return; setRetentionEnabled(v); save('session_retention_enabled', v, back((d) => setRetentionEnabled(d.session_retention_enabled !== false))) }}
          onDaysChange={setRetentionDays}
          // Leaving the field saves the number it shows, also unchanged: with no number
          // saved it shows the default, which an admin confirms this way.
          onSaveDays={() => { if (data) save('session_retention_days', retentionDays) }}
          workingEnabled={workingEnabled}
          workingDays={workingDays}
          onWorkingEnabledChange={(v) => { if (!data) return; setWorkingEnabled(v); save('working_files_retention_enabled', v, back((d) => setWorkingEnabled(d.working_files_retention_enabled !== false))) }}
          onWorkingDaysChange={setWorkingDays}
          onSaveWorkingDays={saveWorkingDays}
          chatRowsDays={data?.chat_rows_retention_days || ''}
          forcedKeys={data?.forced_keys || []}
          stateOf={stateOf}
          unread={!data}
        />
      )}

      {/* The archive of removed people: shown on the cloud too (its list and
          purge are an admin's; a forced setting shows disabled). */}
      <OffboardedArchivesCard
        enabled={archiveEnabled}
        days={archiveDays}
        onEnabledChange={(v) => { if (!data) return; setArchiveEnabled(v); save('offboarded_retention_enabled', v, back((d) => setArchiveEnabled(d.offboarded_retention_enabled !== false))) }}
        onDaysChange={setArchiveDays}
        onSaveDays={saveArchiveDays}
        stateOf={stateOf}
        forcedKeys={data?.forced_keys || []}
        unread={!data}
      />

      {/* Storage Quotas — per-agent disk limits on local agent folders (hidden
          on cloud, where the operator pins them via OTODOCK_FORCED_SETTINGS). */}
      {!data?.cloud && (
        <StorageQuotasCard
          values={quotas}
          enforced={data?.storage_quotas_enforced === true}
          forcedKeys={data?.forced_keys || []}
          onChange={onQuotaChange}
          onSave={onQuotaSave}
          stateOf={stateOf}
          unread={!data}
        />
      )}

      {/* Chat Title Generation — provider/model from the Direct LLM execution
          layer (replaces the old OpenAI title key). */}
      <ChatTitleGenerationCard />

      {/* The weekly updates of the community MCPs, apps, skills and agents
          (each default ON, each its own switch). Shown on every tier (on cloud,
          docker MCPs are managed centrally and skipped). A community app takes
          by itself a version that changes only its page, a skill one that
          changes only its text, an agent one that turns on no new tool;
          anything more waits. */}
      <AutoUpdatesCard kinds={[
        {
          id: 'mcp-auto-update-enabled', label: 'MCPs',
          line: 'Community MCPs update by themselves once a week.',
          checked: mcpAutoUpdate, forced: isForced('mcp_auto_update_enabled'), save: stateOf('mcp_auto_update_enabled'),
          onToggle: (v) => { setMcpAutoUpdate(v); save('mcp_auto_update_enabled', v, back((d) => setMcpAutoUpdate(d.mcp_auto_update_enabled !== false))) },
          below: <McpUpdateHistory />,
        },
        {
          id: 'community-apps-auto-update-enabled', label: 'Apps',
          line: 'Community apps update by themselves once a week. A version that changes what an app can do waits for a manager.',
          checked: appsAutoUpdate, forced: isForced('community_apps_auto_update_enabled'),
          save: stateOf('community_apps_auto_update_enabled'),
          onToggle: (v) => { setAppsAutoUpdate(v); save('community_apps_auto_update_enabled', v, back((d) => setAppsAutoUpdate(d.community_apps_auto_update_enabled !== false))) },
        },
        {
          id: 'community-skills-auto-update-enabled', label: 'Skills',
          line: 'Community skills update by themselves once a week. A version that changes more than their text waits for an admin.',
          checked: skillsAutoUpdate, forced: isForced('community_skills_auto_update_enabled'),
          save: stateOf('community_skills_auto_update_enabled'),
          onToggle: (v) => { setSkillsAutoUpdate(v); save('community_skills_auto_update_enabled', v, back((d) => setSkillsAutoUpdate(d.community_skills_auto_update_enabled !== false))) },
        },
        {
          id: 'community-agents-auto-update-enabled', label: 'Agents',
          line: "Community agents update by themselves once a week.",
          checked: agentsAutoUpdate, forced: isForced('community_agents_auto_update_enabled'),
          save: stateOf('community_agents_auto_update_enabled'),
          onToggle: (v) => { setAgentsAutoUpdate(v); save('community_agents_auto_update_enabled', v, back((d) => setAgentsAutoUpdate(d.community_agents_auto_update_enabled !== false))) },
        },
      ]} />
    </div>
  )
}

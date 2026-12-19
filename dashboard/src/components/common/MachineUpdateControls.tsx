import { useState } from 'react'
import {
  useSetAutoUpdate, useTriggerUpdateNow, MACHINE_UPDATE_STATE, type RemoteMachine,
} from '../../api/remoteMachines'
import { MACHINE_STATE } from '../../lib/status/machine'
import { toastError } from '../../lib/http/apiJson'
import AlertDialog from '../ui/AlertDialog'
import Button from '../ui/Button'
import { BADGE_BASE, BADGE_TONE } from '../ui/classes'
import { SaveState } from '../ui/SettingsControls'
import { useSaveState } from '../../hooks/useSaveState'

/** What the update confirm says about the sessions a press stops: the
 *  card's own count, or a sentence without one while none is known. */
function updateConfirmBody(sessions: number | null): string {
  if (sessions == null) return 'The update stops the sessions on this machine. Chats that are working continue by themselves after it. Idle chats start again at their next message.'
  if (sessions === 1) return 'This machine runs 1 session now. The update stops it. If its chat is working, it continues by itself after the update. An idle chat starts again at its next message.'
  return `This machine runs ${sessions} sessions now. The update stops them. Chats that are working continue by themselves after it. Idle chats start again at their next message.`
}

/** A machine's update controls: its version, the automatic-update switch and
 *  "Update now", on the admin page and on a person's own machine in User
 *  Settings (`mine`, the person's routes). A press on a machine that runs
 *  work waits for it to end (the proxy answers `waiting`); "Update now
 *  anyway" in that state asks first, with `sessions` (the machine's reported
 *  count, null when none is known). */
export default function MachineUpdateControls({ machine, mine = false, sessions = null }: {
  machine: RemoteMachine
  mine?: boolean
  sessions?: number | null
}) {
  const setAutoUpdate = useSetAutoUpdate(mine)
  const { stateOf, run } = useSaveState()
  const triggerUpdate = useTriggerUpdateNow(mine)
  const [confirming, setConfirming] = useState(false)
  const autoEnabled = machine.auto_update_enabled ?? true
  const version = machine.satellite_version || 'unknown'
  const updateError = machine.last_update_error
  const state = machine.update_state || ''
  // The proxy's state decides; a row without one (no update offered) keeps
  // the queued mark as it stands.
  const queued = state ? state === MACHINE_UPDATE_STATE.QUEUED : (machine.pending_update ?? false)
  const current = state === MACHINE_UPDATE_STATE.CURRENT
  const running = state === MACHINE_UPDATE_STATE.RUNNING
  const manual = state === MACHINE_UPDATE_STATE.MANUAL
  const refused = state === MACHINE_UPDATE_STATE.REFUSED
  const waiting = state === MACHINE_UPDATE_STATE.WAITING
  // Proxy-side budget (ws/satellite.py MAX_AUTO_UPDATE_ROLLBACKS = 2): once
  // the same target rolled back twice, automatic pushes of it stop and only
  // "Update now" retries — say so, or the admin keeps waiting for an update
  // that will never come by itself.
  const rollbackCount = machine.update_rollback_count ?? 0
  const rollbackTarget = machine.update_rollback_target || ''
  const showButton = !current && !manual
  const pressable = showButton && !running && !queued
  // The notice asks for a press: only while one is possible.
  const autoPaused = autoEnabled && pressable && !waiting && !!rollbackTarget && rollbackCount >= 2
  const online = machine.status === MACHINE_STATE.ONLINE
  // "Anyway" stops what runs there, so it asks first. The request ends with
  // its condition (the update started or ended meanwhile), so the confirm
  // never comes back by itself: a press is a person's act each time.
  const offered = pressable && waiting && online
  // Ended in render, on the change, as the capacity field's buffer is.
  if (confirming && !offered) setConfirming(false)

  const update = (anyway: boolean) => {
    setConfirming(false)
    void triggerUpdate.mutateAsync({ machine_id: machine.id, anyway })
      .catch(toastError('The update was not started'))
  }

  return (
    <div className="pt-2 border-t border-subtle space-y-2">
      <p className="text-xs font-medium text-tertiary">Updates<SaveState state={stateOf('auto_update')} /></p>
      <div className="flex items-center justify-between gap-3 flex-wrap">
        <div className="flex flex-col gap-0.5 min-w-0">
          <p className="text-xs text-primary">
            OtoDock version: <span className="font-mono">{version}</span>
            {current && (
              <span className={`${BADGE_BASE} ${BADGE_TONE.success} ml-2`} data-testid="update-state">Up to date</span>
            )}
            {running && (
              <span className={`${BADGE_BASE} ${BADGE_TONE.info} ml-2`} data-testid="update-state">Updating</span>
            )}
            {waiting && (
              <span className={`${BADGE_BASE} ${BADGE_TONE.info} ml-2`} data-testid="update-state">Update waiting</span>
            )}
            {queued && (
              <span className={`${BADGE_BASE} ${BADGE_TONE.warning} ml-2`} data-testid="update-state">
                Update queued
              </span>
            )}
            {refused && (
              <span className={`${BADGE_BASE} ${BADGE_TONE.warning} ml-2`} data-testid="update-state">
                Update needed
              </span>
            )}
          </p>
          {updateError && (
            <p className="text-xs text-status-danger-fg">
              Last update failed: {updateError}
            </p>
          )}
          {autoPaused && (
            <p className="text-xs text-status-warning-fg" data-testid="auto-update-paused">
              Automatic updates are paused. The update to{' '}
              <span className="font-mono">{rollbackTarget}</span> rolled back{' '}
              {rollbackCount} times. Click "Update now" to try again.
            </p>
          )}
          {running && <p className="text-xs text-secondary">This machine is updating. Chats that were working continue by themselves when it is back.</p>}
          {waiting && <p className="text-xs text-secondary">The update starts when nothing runs on this machine.</p>}
          {queued && <p className="text-xs text-secondary">The update runs when this machine connects and nothing runs on it.</p>}
          {manual && <p className="text-xs text-secondary">Run the installer on this machine again to update it.</p>}
        </div>
        <div className="flex items-center gap-2">
          <label className="inline-flex items-center gap-1.5 text-xs text-primary cursor-pointer">
            <input
              type="checkbox"
              checked={autoEnabled}
              disabled={setAutoUpdate.isPending}
              onChange={e => {
                const enabled = e.target.checked
                void run('auto_update', () => setAutoUpdate.mutateAsync({ machine_id: machine.id, enabled }),
                  { failTitle: 'The auto-update setting was not saved' })
              }}
              className="accent-action"
            />
            Auto-update
          </label>
          {showButton && (
            <Button
              size="xs"
              type="button"
              onClick={() => { if (offered) setConfirming(true); else update(false) }}
              disabled={triggerUpdate.isPending || !pressable}
              title={
                !pressable
                  ? undefined
                  : online
                    ? 'Update it now, or when nothing runs on it'
                    : 'Update this machine the next time it connects'
              }
            >
              {triggerUpdate.isPending ? 'Triggering…' : waiting ? 'Update now anyway' : 'Update now'}
            </Button>
          )}
        </div>
      </div>
      {!autoEnabled && (
        <p className="text-3xs text-tertiary">
          Auto-update is off. OtoDock refuses this machine when it needs a
          newer version.{pressable && !waiting && ' Click "Update now" to update it.'}
        </p>
      )}
      <AlertDialog
        open={confirming && offered}
        title={`Update ${machine.name} now?`}
        confirmLabel="Update now"
        onConfirm={() => update(true)}
        onCancel={() => setConfirming(false)}
        data-testid="update-confirm"
      >
        {updateConfirmBody(sessions)}
      </AlertDialog>
    </div>
  )
}

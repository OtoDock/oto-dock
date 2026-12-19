import { OUT, WIRE } from '../../api/wireEvents'
import { noteServerBuild } from '../../lib/buildId'
import { noteServerUpdating, noteServerVersion } from '../../lib/session/serverInfo'
import { refreshMachinePlaces } from '../../api/remoteMachines'
import { useInstallStore } from '@/store/installStore'
import { useMachineUpdateStore } from '@/store/machineUpdateStore'
import { useTransferStore } from '@/store/transferStore'
import type { FrameContext } from './frameContext'

// How long after a machine's frame the page reads its places again: one
// read for the burst of machines a platform restart brings back.
const PLACES_REFRESH_MS = 300

/** The platform's own frames: installs, transfers, machines, notifications, the server. False when the frame is none of these. */
export function platformFrames(frame: FrameContext): boolean {
  const { cb, msg, placesRefreshTimer, pongReceived, queryClient, wsRef } = frame
  switch (msg.type) {
    // ── Install lifecycle (keyed by machine_id + agent, NOT chat_id) ──
    case WIRE.INSTALL_STARTED:
      useInstallStore.getState().begin(msg)
      break
    case WIRE.INSTALL_MCP_PLAN:
      useInstallStore.getState().setPlan(msg)
      break
    case WIRE.INSTALL_PROGRESS:
      useInstallStore.getState().recordProgress({
        machine_id: msg.machine_id,
        agent: msg.agent,
        mcp: msg.mcp,
        phase: msg.phase,
        pct: msg.pct,
        message: msg.message || '', files_total: msg.files_total,
      })
      break
    case WIRE.INSTALL_HEARTBEAT:
      useInstallStore.getState().touchHeartbeat(msg)
      break
    case WIRE.MCP_INSTALL_FAILED:
      useInstallStore.getState().recordFailure({
        machine_id: msg.machine_id,
        agent: msg.agent,
        mcp: msg.mcp,
        error: msg.error || 'install failed',
      })
      break
    case WIRE.INSTALL_VERIFYING:
      useInstallStore.getState().verifying(msg)
      break
    case WIRE.INSTALL_DONE:
      useInstallStore.getState().finish(msg)
      break
    case WIRE.INSTALL_FAILED:
      useInstallStore.getState().fail({
        machine_id: msg.machine_id,
        agent: msg.agent,
        error: msg.error || 'install failed',
      })
      break
    // ── Workspace transfer progress (keyed by transfer_id) ──
    case WIRE.TRANSFER_STARTED:
      useTransferStore.getState().applyStarted(msg)
      break
    case WIRE.TRANSFER_MACHINE_STATE:
      useTransferStore.getState().applyMachineState(msg)
      break
    case WIRE.TRANSFER_PROGRESS:
      useTransferStore.getState().applyProgress(msg)
      break
    case WIRE.TRANSFER_DONE:
      useTransferStore.getState().applyDone(msg)
      break
    case WIRE.TRANSFER_STATE:
      useTransferStore.getState().applySnapshot(msg)
      break
    case WIRE.SATELLITE_UPDATING:
      useMachineUpdateStore.getState().beginUpdate(msg)
      cb.onSatelliteUpdating?.(msg)
      break
    case WIRE.SATELLITE_UPDATED:
      useMachineUpdateStore.getState().markUpdated(msg)
      cb.onSatelliteUpdated?.(msg)
      break
    case WIRE.SATELLITE_UPDATE_FAILED:
      useMachineUpdateStore.getState().markFailed(msg)
      cb.onSatelliteUpdateFailed?.(msg)
      break
    case WIRE.SATELLITE_UPDATE_SYNC:
      // Connect-time reconciliation: clears stale 'updating' banners whose
      // update finished while we were briefly disconnected (missed the
      // transient 'satellite_updated'), + surfaces any in-flight update.
      useMachineUpdateStore.getState().reconcile(msg.inflight || [])
      break
    case WIRE.MACHINE_LINK:
      // A machine connected or left: the page reads every place it
      // shows again, once for a burst (the first frame arms it), and
      // asks again about the banner of the chat this socket is on.
      if (!placesRefreshTimer.current) {
        placesRefreshTimer.current = setTimeout(() => {
          placesRefreshTimer.current = null
          refreshMachinePlaces(queryClient)
          if (wsRef.current?.readyState === WebSocket.OPEN) {
            wsRef.current.send(JSON.stringify({ type: OUT.TARGET_CHECK }))
          }
        }, PLACES_REFRESH_MS)
      }
      break
    case WIRE.NOTIFICATION:
      cb.onNotification?.(msg)
      break
    case WIRE.NOTIFICATION_SILENT:
      cb.onNotificationSilent?.(msg)
      break
    case WIRE.NOTIFICATION_COUNT:
      cb.onNotificationCount?.(msg)
      break
    case WIRE.SHARE_INBOX:
      cb.onShareInbox?.(msg)
      break
    case WIRE.PONG:
      pongReceived.current = true
      // The build the server serves rides every pong (and the
      // connect-time server_info): a page running an older build
      // reloads once — lib/buildId decides.
      if (typeof msg.build_id === 'string') noteServerBuild(msg.build_id)
      break
    case WIRE.SERVER_INFO:
      noteServerBuild(msg.build_id)
      noteServerVersion(msg.version)
      // Sent at connect and again at every change: a frame without
      // `updating` says the platform holds nothing.
      noteServerUpdating(msg.updating)
      break
    default:
      return false
  }
  return true
}

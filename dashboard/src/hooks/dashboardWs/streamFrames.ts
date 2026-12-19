import type { RefusedSend } from '../useDashboardWs.types'
import { WIRE } from '../../api/wireEvents'
import { emitAppLive } from '../../lib/appLive'
import { emitFileUpdate, emitRefusedSave } from '../../lib/fileUpdates'
import { emitToolJob } from '../../lib/toolJobs'
import { noteRefused, useTurnHolderStore } from '@/store/turnHolderStore'
import { useChatStore } from '@/store/chatStore'
import { returnToComposer } from './sends'
import type { FrameContext } from './frameContext'

/** The turn's stream: its words, its steps and their cards, its media, its
 *  limits, its end. The file and live-app frames too. False when the frame is
 *  none of these. */
export function streamFrames(frame: FrameContext): boolean {
  const { cb, currentChatId, forgetSent, msg, sentRef, setStreaming, unseenTurnRef } = frame
  switch (msg.type) {
    case WIRE.TEXT:
      cb.onText?.(msg.content, msg.note === true)
      break
    case WIRE.THINKING:
      cb.onThinking?.(msg)
      break
    case WIRE.TOOL_START:
      cb.onToolStart?.(msg)
      break
    case WIRE.TOOL_INFO:
      cb.onToolInfo?.(msg)
      break
    case WIRE.TOOL_END:
      cb.onToolEnd?.(msg)
      break
    case WIRE.TASK_SPAWN:
      cb.onTaskSpawn?.(msg)
      break
    case WIRE.DELEGATE_SPAWN:
      cb.onDelegateSpawn?.(msg)
      break
    case WIRE.DELEGATE_RESULT:
      cb.onDelegateResult?.(msg)
      break
    case WIRE.SCHEDULE_WAKE:
      cb.onScheduleWake?.(msg)
      break
    case WIRE.BG_AGENT_DONE:
      cb.onBgAgentDone?.(msg)
      break
    case WIRE.BG_COMMAND_SPAWN:
      cb.onBgCommandSpawn?.(msg)
      break
    case WIRE.BG_COMMAND_DONE:
      cb.onBgCommandDone?.(msg)
      break
    case WIRE.BG_AGENTS_COMPLETE:
      cb.onBgAgentsComplete?.(msg)
      break
    case WIRE.BG_COMMANDS_COMPLETE:
      cb.onBgCommandsComplete?.(msg)
      break
    case WIRE.TOOL_JOB:
      emitToolJob(msg)
      break
    case WIRE.WORKFLOW_START:
      cb.onWorkflowStart?.(msg)
      break
    case WIRE.WORKFLOW_PROGRESS:
      cb.onWorkflowProgress?.(msg)
      break
    case WIRE.WORKFLOW_END:
      cb.onWorkflowEnd?.(msg)
      break
    case WIRE.FG_AGENTS_COMPLETE:
      cb.onFgAgentsComplete?.()
      break
    case WIRE.PERMISSION_PROMPT:
      cb.onPermissionPrompt?.(msg)
      break
    case WIRE.PROMPT_RETIRED:
      cb.onPromptRetired?.(msg)
      break
    case WIRE.PERMISSION_RESOLVED:
      cb.onPermissionResolved?.(msg)
      break
    case WIRE.CARD_REFUSED:
      cb.onCardRefused?.(msg)
      break
    case WIRE.TURN_REFUSED:
      noteRefused(msg.chat_id || '', msg.message, msg.turn_for)
      break
    case WIRE.LOCATION_REQUEST:
      cb.onLocationRequest?.(msg)
      break
    case WIRE.PLAN_MODE:
      cb.onPlanMode?.(msg)
      break
    case WIRE.PLAN_REVIEW:
      cb.onPlanReview?.(msg)
      break
    case WIRE.SYSTEM:
      cb.onSystem?.(msg)
      break
    case WIRE.METADATA:
      cb.onMetadata?.(msg)
      break
    case WIRE.DONE:
      setStreaming(false)
      if (unseenTurnRef.current === (msg.chat_id || currentChatId.current)) unseenTurnRef.current = null
      {
        // Prefer the chat_id the backend stamps on the event over
        // currentChatId.current, which only reflects the chat the
        // user is currently viewing. If the user navigated to a
        // different chat mid-stream (or started a 2nd new chat in
        // the same WS session), currentChatId points to the wrong
        // chat and the sidebar streaming dot would stick on the
        // original chat forever. Backend emits chat_id on every
        // done frame (proxy/ws/dashboard_chat_stream.py) so this is reliable.
        const doneChatId: string = msg.chat_id || currentChatId.current || ''
        if (doneChatId) {
          useChatStore.getState().setReady(doneChatId)
        }
      }
      forgetSent(msg.chat_id || currentChatId.current || '')
      cb.onDone?.()
      break
    case WIRE.ERROR: {
      // A plan's Implement refused: the plan is offered again, with why.
      if (msg.plan_path) {
        cb.onPlanRefused?.(msg.plan_path, msg.message)
        break
      }
      // A pump's error carries the chat it ends: the turn is over, so
      // the composer goes back to Send and the next message starts a
      // new turn (a `done` follows once the rows landed). A bare error
      // (one refused message, no chat_id) changes nothing; one naming
      // a queue id refuses that send alone: what was sent goes back to
      // the composer of the chat it was typed into, viewed or not,
      // before the page sees the refusal.
      if (msg.chat_id && msg.chat_id === cb.viewedChatId) {
        setStreaming(false)
        useChatStore.getState().setReady(msg.chat_id)
      }
      if (msg.chat_id) forgetSent(msg.chat_id)
      if (msg.turn_for && msg.turn_chat) useTurnHolderStore.getState().note(msg.turn_chat, msg.turn_for)
      let refused: RefusedSend | undefined
      if (msg.queue_id) {
        const sent = sentRef.current.get(msg.queue_id)
        sentRef.current.delete(msg.queue_id)
        if (sent) {
          returnToComposer(sent.chatId, { text: sent.text, images: sent.images, files: sent.files }, cb)
        }
        refused = { queueId: msg.queue_id, chatId: sent?.chatId, returned: !!sent }
      }
      const ending = msg.reason ? { reason: msg.reason, resets_at: msg.resets_at } : undefined
      if (refused) cb.onError?.(msg.message, ending, refused)
      else cb.onError?.(msg.message, ending)
      break
    }
    case WIRE.IMAGES:
      cb.onImages?.(msg)
      break
    case WIRE.VIDEO:
      cb.onVideo?.(msg)
      break
    case WIRE.AUDIO:
      cb.onAudio?.(msg)
      break
    case WIRE.MEDIA_PROCESSING:
      cb.onMediaProcessing?.(msg)
      break
    case WIRE.MEDIA_FAILED:
      cb.onMediaFailed?.(msg)
      break
    case WIRE.IMAGE_GENERATING:
      cb.onImageGenerating?.(msg)
      break
    case WIRE.MCP_COST:
      cb.onMcpCost?.(msg)
      break
    case WIRE.IMAGE_GEN_FAILED:
      cb.onImageGenFailed?.()
      break
    case WIRE.LIMIT_WARNING:
      cb.onLimitWarning?.(msg)
      break
    case WIRE.LIMIT_REACHED:
      cb.onLimitReached?.(msg)
      break
    case WIRE.URL:
      cb.onUrl?.(msg)
      break
    case WIRE.FILE:
      cb.onFile?.(msg)
      break
    case WIRE.DOCUMENT_PREVIEW:
      cb.onDocumentPreview?.(msg)
      break
    case WIRE.FILE_UPDATED:
      // Fan out to any open Collabora preview (module bus) + let the host
      // invalidate the workspace file-tree query.
      emitFileUpdate(msg)
      cb.onFileUpdated?.(msg)
      break
    case WIRE.DOCUMENT_REFUSED:
      emitRefusedSave(msg)
      break
    case WIRE.APP_PUSH:
    case WIRE.APP_STATE:
    case WIRE.OPEN_APP:
    case WIRE.APP_DEPLOYED:
    case WIRE.CATALOG:
      // Live-app frames reach their app
      // frames and the overlay through the module bus, not props.
      emitAppLive(msg)
      break
    case WIRE.PLAN_STATUS:
      cb.onPlanStatus?.(msg)
      break
    case WIRE.QUESTION:
      cb.onQuestion?.(msg)
      break
    case WIRE.SETTINGS_CARD:
      cb.onSettingsCard?.(msg)
      break
    case WIRE.ACTION_CARD:
      cb.onActionCard?.(msg)
      break
    case WIRE.LIST_CARD:
      cb.onListCard?.(msg)
      break
    case WIRE.TOOL_RESULT:
      cb.onToolResult?.(msg)
      break
    case WIRE.ABORTED:
      setStreaming(false)
      {
        // Same chat_id preference as 'done' above — see comment.
        const abortChatId: string = msg.chat_id || currentChatId.current || ''
        if (abortChatId) {
          useChatStore.getState().setReady(abortChatId)
        }
      }
      forgetSent(msg.chat_id || currentChatId.current || '')
      cb.onAborted?.(msg)
      break
    case WIRE.TODO_UPDATE:
      cb.onTodoUpdate?.(msg)
      break
    case WIRE.GOAL_UPDATE:
      cb.onGoalUpdate?.(msg)
      break
    case WIRE.CONTEXT_COMPACT:
      cb.onContextCompact?.(msg)
      break
    case WIRE.TURN_COMPLETE:
      cb.onTurnComplete?.(msg)
      break
    default:
      return false
  }
  return true
}

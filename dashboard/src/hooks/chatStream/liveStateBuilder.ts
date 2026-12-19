import { liveBlockToMessageBlock } from '../../lib/messageBlocks'
import type { DisplayMessage, MessageBlock } from '../../components/chat/types'
import { LIVE_BLOCK, SYSTEM_SUBTYPE, WIRE, type LiveBlock } from '../../api/wireEvents'
import { BG_COMMAND_BLOCK } from '../../lib/kinds/block'
import { liveBubbleId } from '../../lib/chat/liveBubbleId'

/**
 * Pure reconstruction of the live-state message list from ordered live_blocks.
 * For meetings: split at meeting_turn_start to create separate messages per
 * agent. The trailing active-thinking block is appended to the current message.
 *
 * Extracted verbatim from onLiveState — no state writes; the caller owns
 * currentMsgRef / meetingSpeakerRef / setMessages and the meeting-banner merge.
 */
export function buildLiveStateMessages(
  liveBlocks: LiveBlock[],
  thinking: { active?: boolean; text?: string; tokens?: number },
): DisplayMessage[] {
  const newMsgs: DisplayMessage[] = []
  let msg: DisplayMessage = {
    id: liveBubbleId('live'),
    role: 'assistant',
    blocks: [],
    createdAt: new Date().toISOString(),
  }

  const pushBlock = (block: MessageBlock) => { msg.blocks.push(block) }

  for (const lb of liveBlocks) {
    // Meeting turn start: finalize current message, start new one with agent identity
    if (lb.type === WIRE.SYSTEM && lb.subtype === SYSTEM_SUBTYPE.MEETING_TURN_START) {
      if (msg.blocks.length > 0) newMsgs.push(msg)
      msg = {
        id: liveBubbleId('live-turn'),
        role: 'assistant',
        blocks: [],
        createdAt: new Date().toISOString(),
        agentSlug: lb.agent || '',
        agentDisplayName: lb.agent_display_name || lb.agent || '',
        agentColor: lb.agent_color || '',
        badge: 'meeting',
      }
      continue
    }
    // Meeting events that don't need blocks: skip
    if (lb.type === WIRE.SYSTEM && (lb.subtype === SYSTEM_SUBTYPE.MEETING_STARTED || lb.subtype === SYSTEM_SUBTYPE.MEETING_TURN_END || lb.subtype === SYSTEM_SUBTYPE.MEETING_CONCLUDED)) {
      continue
    }
    switch (lb.type) {
      case LIVE_BLOCK.TEXT:
        pushBlock(lb.note
          ? { type: 'text', content: lb.content || '', note: true }
          : { type: 'text', content: lb.content || '' })
        break
      case LIVE_BLOCK.TOOL:
        pushBlock({
          type: 'tool',
          name: lb.name || '',
          toolId: lb.tool_id || lb.name || '',
          summary: lb.summary || '',
          status: lb.active !== false ? 'running' : 'done',
          ...(lb.is_error ? { isError: true } : {}),
          toolInput: lb.tool_input,
          toolResult: lb.tool_result,
          resultSummary: lb.result_summary,
        })
        break
      case LIVE_BLOCK.AGENT:
        pushBlock({
          type: 'subagent',
          description: lb.description || 'Subagent',
          subagentType: lb.subagent_type || 'general-purpose',
          isActive: lb.active !== false,
          _toolId: lb.tool_use_id || null,  // id-keyed completion survives reconnect
          _background: lb.background || false,
          toolInput: lb.tool_input,    // expandable pill parity with live stream
          toolResult: lb.tool_result,
        } as MessageBlock)
        break
      case LIVE_BLOCK.DELEGATE:
        pushBlock({
          type: 'delegate',
          taskName: lb.task_name || '',
          agent: lb.agent || '',
          promptPreview: '',
          status: lb.status || (lb.active !== false ? 'running' : 'completed'),
          _taskId: lb.task_id || undefined,
          prompt: lb.prompt || '',     // expandable pill parity with live stream
        })
        break
      case LIVE_BLOCK.COMMAND:
        pushBlock({
          type: BG_COMMAND_BLOCK,
          command: lb.command || '',
          description: lb.description || '',
          isActive: lb.active !== false,  // active flag survives reconnect
          _toolId: lb.tool_use_id || null,
        } as MessageBlock)
        break
      default: {
        const block = liveBlockToMessageBlock(lb)
        if (block) pushBlock(block)
        break
      }
    }
  }
  // Add active thinking to the end of the current message (it's the most
  // recent content — unshift would incorrectly prepend it before earlier
  // blocks like completed thinking and tool calls).
  if (thinking.active || thinking.text) {
    msg.blocks.push({
      type: 'thinking',
      content: thinking.text || '',
      collapsed: false,  // still streaming: open, as the live stream draws it
      tokens: thinking.tokens || 0,
    })
  }
  if (msg.blocks.length > 0) newMsgs.push(msg)
  return newMsgs
}

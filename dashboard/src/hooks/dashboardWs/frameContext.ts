import type { QueryClient } from '@tanstack/react-query'
import type { RefObject } from 'react'
import type { WireFrame } from '../../api/wireEvents'
import type { WsCallbacks } from '../useDashboardWs.types'
import type { WireImage } from './sends'

/** What a frame's handlers read of the socket's hook, built once per frame
 *  in `onmessage`, every name the hook's own. */
export interface FrameContext {
  autoAttachRef: RefObject<string | null>
  cb: WsCallbacks
  currentChatId: RefObject<string | null>
  forgetSent: (chatId: string) => void
  lastTitleInvalidateAt: RefObject<Map<string, number>>
  msg: WireFrame
  placesRefreshTimer: RefObject<ReturnType<typeof setTimeout> | null>
  pongReceived: RefObject<boolean>
  queryClient: QueryClient
  sentRef: RefObject<Map<string, { chatId: string; text: string; images?: WireImage[]; files?: Array<{ path: string; name: string; folder?: boolean; }>; }>>
  setStreaming: (value: boolean) => void
  streamingRef: RefObject<boolean>
  taskChatsInvalidateTimer: RefObject<ReturnType<typeof setTimeout> | null>
  titleInvalidatedIds: RefObject<Set<string>>
  transferredNewChats: RefObject<Set<string>>
  unseenTurnRef: RefObject<string | null>
  viewOnlyArmedRef: RefObject<boolean>
  viewOnlyChatRef: RefObject<string | null>
  ws: WebSocket
  wsRef: RefObject<WebSocket | null>
}

import { WIRE } from '../../api/wireEvents'
import { useChatStore } from '@/store/chatStore'
import type { WsCallbacks } from '../useDashboardWs.types'

/** A photo on the wire: a fresh one travels as its data URL, one the chat's
 * scope already holds (handed back from a cancelled queued message) travels
 * by its saved path and is used in place. */
export type WireImage = { name: string; base64?: string; path?: string }
export const wireImage = (i: WireImage) =>
  i.base64 ? { data: i.base64, name: i.name } : { path: i.path, name: i.name }

/** A message's id in its chat's queue. `crypto.randomUUID` exists only in
 *  a secure context (a dashboard served over plain http on a LAN address
 *  has none), `getRandomValues` everywhere. */
export function mintQueueId(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('')
}

/** A queued message handed back to its author: into the composer of the
 *  chat this view shows (the page's callback), or into the stored draft
 *  and pending attachments of the chat it was typed into when the author
 *  is elsewhere. A photo comes back by its saved path, or, for a send
 *  refused before anything was saved, as the data it was sent with. */
export function returnToComposer(
  chatId: string | null | undefined,
  frame: { text?: string; images?: Array<{ name: string; path?: string; base64?: string }>;
           files?: Array<{ path: string; name: string; folder?: boolean }>; chat_id?: string },
  cb: WsCallbacks,
): void {
  if (!chatId || chatId === cb.viewedChatId) {
    cb.onQueueEditReturn?.({ type: WIRE.QUEUE_REMOVED, queue_id: '', index: -1,
                             text: frame.text, images: frame.images, files: frame.files,
                             chat_id: frame.chat_id })
    return
  }
  const st = useChatStore.getState()
  if (frame.text) {
    const draft = st.byChat[chatId]?.draftInput ?? ''
    st.setDraftInput(chatId, draft ? `${draft}\n\n${frame.text}` : frame.text)
  }
  const images = (frame.images ?? []).filter((i) => i.path || i.base64)
  if (images.length) {
    st.addPendingImages(chatId, images.map((i, n) => ({
      id: i.path ? `img-${i.path}` : `img-returned-${n}-${i.name}`,
      path: i.path, base64: i.base64, name: i.name })))
  }
  if (frame.files?.length) {
    st.addPendingFiles(chatId, frame.files.map((f) => ({
      id: `file-${f.path}`, name: f.name, size: 0, uploadedPath: f.path,
      ...(f.folder ? { folder: true } : {}) })))
  }
}

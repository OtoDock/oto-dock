// Whether the person may drive the chat they view: a Resume or a Send again
// sends into it, so neither shows where a send would be refused (the chat's
// lock, or the refusal the server sent for this chat).

export interface DriveRefusal {
  chatId: string
  text: string
}

export function mayDriveChat(chatId: string | null, lock: string, refusal: DriveRefusal | null): boolean {
  if (lock) return false
  return !(refusal && chatId && refusal.chatId === chatId)
}

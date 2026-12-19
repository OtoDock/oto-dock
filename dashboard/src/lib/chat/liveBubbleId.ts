// A live bubble's id: its kind and the time it was made, with a counter so
// two bubbles made in one millisecond never share an id (the stream finds its
// open bubble by its id). Digits only after the kind: the history keeps the
// page's own unsaved bubbles by that shape (`useChatHistory`).
let made = 0

export function liveBubbleId(kind: string): string {
  made = (made + 1) % 1000
  return `${kind}-${Date.now()}${String(made).padStart(3, '0')}`
}

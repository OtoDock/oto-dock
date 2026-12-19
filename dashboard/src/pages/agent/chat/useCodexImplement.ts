/**
 * useCodexImplement: a Codex plan card's "Implement". It leaves plan mode
 * (the next turn clears Codex's plan collaboration mode) and sends the build
 * turn, once the server took the pick. A pick the server answers with a
 * refusal (another person's background work that a close would end, or a
 * warning about it) sends nothing: the press is one step, and the person's
 * next press is their second.
 */
import { useCallback, useLayoutEffect, useRef, type RefObject } from 'react'

export const CODEX_BUILD_PROMPT = 'Implement the plan you proposed above.'

/** How long a pick's answer is waited for. A later answer is another pick's. */
export const CODEX_PICK_WAIT_MS = 30_000

/** Where the stream's answer to a mode pick finds this hook (``useAgentChatStream``'s ``latestRef``). */
export type PickAnswerSlot = RefObject<{ codexPickAnswered?: (refusal?: string) => void } | null>

export function useCodexImplement({ chatId, mode, handleModeChange, sendFromChat, latestRef }: {
  chatId: string | null
  mode: string
  handleModeChange: (mode: string) => void
  sendFromChat: (text: string) => void
  latestRef?: PickAnswerSlot
}) {
  const waiting = useRef<{ chatId: string | null; at: number } | null>(null)

  const implement = useCallback((m: string) => {
    if (m === mode) {
      sendFromChat(CODEX_BUILD_PROMPT)
      return
    }
    waiting.current = { chatId, at: Date.now() }
    handleModeChange(m)
  }, [chatId, mode, handleModeChange, sendFromChat])

  // The server's answer to a pick of the viewed chat (`mode_changed`).
  const pickAnswered = useCallback((refusal?: string) => {
    const wait = waiting.current
    waiting.current = null
    if (wait && !refusal && wait.chatId === chatId && Date.now() - wait.at < CODEX_PICK_WAIT_MS) {
      sendFromChat(CODEX_BUILD_PROMPT)
    }
  }, [chatId, sendFromChat])

  // The stream's answer to a mode pick reaches this hook through the page's
  // latest values, written at every commit.
  useLayoutEffect(() => {
    if (latestRef?.current) latestRef.current.codexPickAnswered = pickAnswered
  })

  return { implement, pickAnswered }
}

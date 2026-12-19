/** The states of the platform's dictation bar over an app (`AppDictationBar`). */
export const DICTATION_BAR = { ASK: 'ask', BUSY: 'busy', LISTENING: 'listening', ERROR: 'error' } as const
export type DictationBarState = (typeof DICTATION_BAR)[keyof typeof DICTATION_BAR]

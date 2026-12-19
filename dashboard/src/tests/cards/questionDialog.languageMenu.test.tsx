// The question card's dictation-language menu (a hold or a right-click on the
// answer box's microphone) opens upward over the card's edge: nothing between
// the menu and the page clips it, and the card's tab bar keeps its rounded
// corners. The menu is the real one; only its saved preferences are given.

import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'

vi.mock('@/contexts/AuthContext', () => ({ useAuth: () => ({ user: { sub: 'u1' } }) }))
vi.mock('@/hooks/useSpeechSession', () => ({
  useSpeechSession: () => ({ status: 'idle', available: true, start: vi.fn(), stop: vi.fn(), toggle: vi.fn() }),
}))
vi.mock('@/api/userAudio', () => ({
  useMyAudioPrefs: () => ({ data: { stt_mode: 'auto', stt_language: null } }),
  useUpdateMyAudioPrefs: () => ({ mutateAsync: vi.fn(() => Promise.resolve()) }),
}))
vi.mock('@/hooks/useChatAudioCapability', () => ({ useChatAudioCapability: () => ({ data: undefined }) }))

import QuestionDialog from '@/components/chat/plan/QuestionDialog'

const CLIPS = /(^|\s)overflow-(hidden|clip|auto|scroll|y-auto|y-hidden|x-auto|x-hidden)(\s|$)/
const MIC = 'Dictate. Hold to pick the language.'

const TWO = {
  questions: [
    { id: 'a', header: 'First', question: 'First?', isOther: true },
    { id: 'b', header: 'Second', question: 'Second?', isOther: true },
  ],
}

describe('QuestionDialog language menu', () => {
  it('opens over the card\'s edge with nothing around it that clips', () => {
    const { container } = render(
      <QuestionDialog toolInput={TWO} requestId="req-1" onAnswer={vi.fn()} onAnswerStructured={vi.fn()} />,
    )
    fireEvent.contextMenu(screen.getByTitle(MIC))
    const panel = screen.getByText('Dictation language').closest('.absolute') as HTMLElement
    expect(panel).toBeTruthy()
    for (let el = panel.parentElement; el && el !== container; el = el.parentElement) {
      expect(el.className).not.toMatch(CLIPS)
    }
    // The tab bar clips its own corners instead.
    const tabs = screen.getByText('First').closest('.flex.border-b') as HTMLElement
    expect(tabs.className).toContain('overflow-hidden')
    expect(tabs.className).toContain('rounded-t-card')
  })
})

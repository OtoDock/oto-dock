// The dictation limit on the Audio tab: stored in seconds, shown and typed in
// whole minutes from 1 to 60, saved on leaving the field or on Enter, and a
// value typed out of that range says why and sends nothing. A stored value
// outside the range shows the limit that applies, with no complaint.

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const api = vi.hoisted(() => ({
  settings: { data: {} as Record<string, string> | undefined, isLoading: false },
  mutateAsync: vi.fn((_vars: unknown) => Promise.resolve()),
}))

vi.mock('@/api/audio', () => ({
  useAudioSettings: () => api.settings,
  useSaveAudioSettings: () => ({ mutateAsync: api.mutateAsync, isPending: false }),
}))

import { DictationLimitRow } from '@/components/audio/DictationLimitRow'

const field = () => screen.getByLabelText('Dictation limit') as HTMLInputElement

describe('DictationLimitRow', () => {
  beforeEach(() => {
    api.settings = { data: { chat_stt_max_seconds: '900' }, isLoading: false }
    api.mutateAsync = vi.fn((_vars: unknown) => Promise.resolve())
  })

  it('shows the stored seconds as minutes, 15 when nothing is stored', () => {
    for (const [stored, shown] of [['900', '15'], ['300', '5'], ['90', '1.5'], ['', '15'], ['junk', '15']]) {
      api.settings = { data: { chat_stt_max_seconds: stored }, isLoading: false }
      const view = render(<DictationLimitRow />)
      expect(field().value).toBe(shown)
      view.unmount()
    }
    api.settings = { data: {}, isLoading: false }
    render(<DictationLimitRow />)
    expect(field().value).toBe('15')
  })

  it('shows the limit that applies for a stored value outside the range, and no error', () => {
    for (const [stored, shown] of [['30', '1'], ['999999', '60'], ['-5', '15'], ['0', '15']]) {
      api.settings = { data: { chat_stt_max_seconds: stored }, isLoading: false }
      const view = render(<DictationLimitRow />)
      expect(field().value).toBe(shown)
      expect(screen.queryByRole('alert')).toBeNull()
      view.unmount()
    }
  })

  it('saves minutes as seconds when the field is left, and on Enter', async () => {
    render(<DictationLimitRow />)
    fireEvent.change(field(), { target: { value: '20' } })
    fireEvent.blur(field())
    await waitFor(() => expect(api.mutateAsync).toHaveBeenCalledWith({ chat_stt_max_seconds: '1200' }))
    fireEvent.change(field(), { target: { value: '60' } })
    fireEvent.keyDown(field(), { key: 'Enter' })
    await waitFor(() => expect(api.mutateAsync).toHaveBeenLastCalledWith({ chat_stt_max_seconds: '3600' }))
  })

  it('sends nothing when the value did not change', () => {
    render(<DictationLimitRow />)
    fireEvent.blur(field())
    fireEvent.change(field(), { target: { value: '15' } })
    fireEvent.blur(field())
    expect(api.mutateAsync).not.toHaveBeenCalled()
  })

  it('says why a value out of range is refused and sends nothing', () => {
    render(<DictationLimitRow />)
    for (const bad of ['0', '61', '', '2.5', '-5']) {
      fireEvent.change(field(), { target: { value: bad } })
      fireEvent.blur(field())
      expect(screen.getByRole('alert').textContent).toBe('Enter whole minutes from 1 to 60.')
      expect(field().getAttribute('aria-invalid')).toBe('true')
    }
    expect(api.mutateAsync).not.toHaveBeenCalled()
    fireEvent.change(field(), { target: { value: '30' } })
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('returns to the stored value when the save fails', async () => {
    api.mutateAsync = vi.fn((_vars: unknown) => Promise.reject(new Error('refused')))
    render(<DictationLimitRow />)
    fireEvent.change(field(), { target: { value: '45' } })
    fireEvent.blur(field())
    await waitFor(() => expect(field().value).toBe('15'))
  })

  it('tells the admin that silence never ends a dictation', () => {
    render(<DictationLimitRow />)
    fireEvent.click(screen.getByRole('button', { name: 'About Dictation limit' }))
    expect(screen.getAllByText(/Nothing ends a dictation on silence/).length).toBeGreaterThan(0)
  })
})

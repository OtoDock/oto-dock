// A second sign-in step that can never complete (the password changed while
// the person was signing in, or the step ran out) sends the page back to its
// first step with the server's sentence, the e-mail kept and the password
// empty. A wrong code keeps the code's step.

import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ setUser: vi.fn() }),
}))
vi.mock('@/api/auth', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/auth')>()),
  localLogin: vi.fn(),
  verify2FA: vi.fn(),
  startOidcLogin: vi.fn(),
  forgotPassword: vi.fn(),
}))
vi.mock('@/api/webauthn', () => ({
  passkeyLogin: vi.fn(),
  passkeySecondFactor: vi.fn(),
  passkeySupported: () => false,
  startNativeHandoff: vi.fn(),
}))
vi.mock('@/components/TurnstileWidget', () => ({
  TurnstileWidget: () => null,
}))

import LoginPage from '@/pages/LoginPage'
import { StartAgainError, localLogin, signInError, verify2FA } from '@/api/auth'

const CHANGED = 'Your password changed while you were signing in. Sign in again.'

function renderAtTheCodeStep() {
  vi.mocked(localLogin).mockResolvedValue({ requires_2fa: true, totp_session_token: 'step', second_factors: ['totp'] } as any)
  render(
    <MemoryRouter>
      <LoginPage authConfig={{ oidc_enabled: false, passkeys_enabled: false, email_links_available: false,
        turnstile_site_key: '' } as any} />
    </MemoryRouter>,
  )
  fireEvent.change(screen.getByPlaceholderText('you@example.com'), { target: { value: 'sam@example.com' } })
  fireEvent.change(screen.getByPlaceholderText('••••••••'), { target: { value: 'the-password' } })
  fireEvent.click(screen.getByRole('button', { name: /^sign in$/i }))
}

describe('LoginPage after a second step that can never complete', () => {
  beforeEach(() => vi.clearAllMocks())

  it('marks only an answer that carries start_again', () => {
    expect(signInError({ detail: CHANGED, start_again: true }, 'x')).toBeInstanceOf(StartAgainError)
    const wrong = signInError({ detail: 'Invalid 2FA code' }, 'x')
    expect(wrong).not.toBeInstanceOf(StartAgainError)
    expect(wrong.message).toBe('Invalid 2FA code.')
  })

  it('goes back to the first step with the sentence, the e-mail kept and the password empty', async () => {
    renderAtTheCodeStep()
    const code = await screen.findByPlaceholderText('000000')
    vi.mocked(verify2FA).mockRejectedValue(new StartAgainError(CHANGED))
    fireEvent.change(code, { target: { value: '123456' } })
    fireEvent.click(screen.getByRole('button', { name: /verify code/i }))
    await waitFor(() => expect(screen.queryByPlaceholderText('000000')).toBeNull())
    expect(screen.getByText(CHANGED)).toBeTruthy()
    expect((screen.getByPlaceholderText('you@example.com') as HTMLInputElement).value).toBe('sam@example.com')
    expect((screen.getByPlaceholderText('••••••••') as HTMLInputElement).value).toBe('')
  })

  it('keeps the code step after a wrong code', async () => {
    renderAtTheCodeStep()
    const code = await screen.findByPlaceholderText('000000')
    vi.mocked(verify2FA).mockRejectedValue(new Error('Invalid 2FA code'))
    fireEvent.change(code, { target: { value: '000001' } })
    fireEvent.click(screen.getByRole('button', { name: /verify code/i }))
    expect(await screen.findByText('Invalid 2FA code')).toBeTruthy()
    expect(screen.getByPlaceholderText('000000')).toBeTruthy()
  })
})

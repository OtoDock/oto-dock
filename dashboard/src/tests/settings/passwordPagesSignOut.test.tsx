import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

// ─── The emailed reset page and the forced change ask too: no by default,
//     and a tick is sent as the person's yes ───

const h = vi.hoisted(() => ({ resets: [] as any[], puts: [] as any[] }))

vi.mock('@/api/auth', () => ({
  resetPassword: vi.fn(async (...args: any[]) => { h.resets.push(args) }),
  fetchCurrentUser: vi.fn(async () => null),
}))
vi.mock('@/lib/http/apiJson', async (orig) => ({
  ...(await orig<typeof import('@/lib/http/apiJson')>()),
  apiOk: vi.fn(async (_path: string, init: RequestInit) => { h.puts.push(JSON.parse(String(init.body))) }),
}))
vi.mock('@/contexts/AuthContext', () => ({
  useAuth: () => ({ user: { role: 'member', must_change_password: true }, setUser: vi.fn() }),
}))
vi.mock('@/components/PasswordStrengthBar', () => ({ default: () => null }))

import ResetPassword from '@/pages/ResetPassword'
import ChangePassword from '@/pages/ChangePassword'

beforeEach(() => { h.resets = []; h.puts = [] })

function fillTwo(value: string) {
  for (const field of document.querySelectorAll('input[type=password]')) {
    fireEvent.change(field, { target: { value } })
  }
}

describe('The password pages ask', () => {
  it('the emailed reset sends no sign-out unless "Also sign out everywhere" is ticked', async () => {
    render(<MemoryRouter initialEntries={['/reset-password?token=t-1']}><ResetPassword /></MemoryRouter>)
    fillTwo('a new password 9Z!')
    fireEvent.click(screen.getByRole('button', { name: 'Reset Password' }))
    await waitFor(() => expect(h.resets).toHaveLength(1))
    expect(h.resets[0]).toEqual(['t-1', 'a new password 9Z!', false])
  })

  it('the emailed reset sends the yes', async () => {
    render(<MemoryRouter initialEntries={['/reset-password?token=t-2']}><ResetPassword /></MemoryRouter>)
    fillTwo('a new password 9Z!')
    fireEvent.click(screen.getByLabelText('Also sign out everywhere'))
    fireEvent.click(screen.getByRole('button', { name: 'Reset Password' }))
    await waitFor(() => expect(h.resets).toHaveLength(1))
    expect(h.resets[0][2]).toBe(true)
  })

  it('the forced change sends the yes when ticked', async () => {
    render(<MemoryRouter><ChangePassword /></MemoryRouter>)
    fillTwo('a new password 9Z!')
    fireEvent.click(screen.getByLabelText('Also sign out of your other devices'))
    fireEvent.click(screen.getByRole('button', { name: 'Change Password' }))
    await waitFor(() => expect(h.puts).toHaveLength(1))
    expect(h.puts[0].sign_out_others).toBe(true)
  })
})

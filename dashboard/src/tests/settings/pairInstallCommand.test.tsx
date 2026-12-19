/**
 * The pairing command's system choice: a named group of segment buttons,
 * one pressed at a time, and the command shown is the pressed system's.
 */
import { describe, expect, it } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'

import PairInstallCommand from '@/components/PairInstallCommand'

const pairResult = {
  machine_id: 'm1',
  name: 'laptop',
  pairing_token: 'tok',
  expires_in_hours: 24,
  install_commands: {
    linux: 'curl -fsSL linux-cmd | bash',
    macos: 'curl -fsSL macos-cmd | bash',
    windows: 'irm windows-cmd | iex',
  },
}

describe('PairInstallCommand', () => {
  it('is a named group whose buttons say which system is chosen, one at a time', () => {
    render(<PairInstallCommand pairResult={pairResult} />)
    const group = screen.getByRole('group', { name: 'Operating system' })
    const buttons = within(group).getAllByRole('button')
    expect(buttons.map(b => b.textContent)).toEqual(['Linux', 'macOS', 'Windows'])
    expect(buttons.filter(b => b.getAttribute('aria-pressed') === 'true')).toHaveLength(1)
    for (const b of buttons) expect(b).toHaveAttribute('type', 'button')
  })

  it('shows the chosen system\'s command and follows a new choice', () => {
    render(<PairInstallCommand pairResult={pairResult} />)
    const group = screen.getByRole('group', { name: 'Operating system' })
    fireEvent.click(within(group).getByRole('button', { name: 'Windows' }))
    expect(within(group).getByRole('button', { name: 'Windows' })).toHaveAttribute('aria-pressed', 'true')
    expect(within(group).getByRole('button', { name: 'Linux' })).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getByText('irm windows-cmd | iex')).toBeInTheDocument()
    expect(screen.queryByText('curl -fsSL linux-cmd | bash')).toBeNull()

    fireEvent.click(within(group).getByRole('button', { name: 'macOS' }))
    expect(screen.getByText('curl -fsSL macos-cmd | bash')).toBeInTheDocument()
    expect(screen.getByText('Run in Terminal.app on the remote machine.')).toBeInTheDocument()
  })
})

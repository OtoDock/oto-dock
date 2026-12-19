import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { MemoryRouter, Link, Route, Routes } from 'react-router-dom'

// ─── RemoteBadge: the status dot's detail on the shared Tooltip ────────────
// A tap focuses the dot and the focus shows the detail; the click never
// toggles it shut, never navigates the link the dot sits in (an agent card)
// and never opens a clickable row around it. A dot that kept the focus after
// its detail closed (a scroll, an outside touch) shows it again on a tap.

import RemoteBadge from '@/components/RemoteBadge'
import StatusBadge from '@/components/StatusBadge'
import { RUN_STATUS, runStatusWord } from '@/lib/status/run'

const dot = () => screen.getByRole('button', { name: /laptop: Connected/ })

describe('RemoteBadge', () => {
  it('a tap inside a link shows the detail and stays on the page', () => {
    const rowClick = vi.fn()
    render(
      <MemoryRouter initialEntries={['/agents']}>
        <Routes>
          <Route path="/agents" element={
            <div onClick={rowClick}>
              <Link to="/chat/alpha">Alpha <RemoteBadge state="online" machineName="laptop" /></Link>
            </div>
          } />
          <Route path="/chat/alpha" element={<p>Chat page</p>} />
        </Routes>
      </MemoryRouter>,
    )
    // The click's default action, following the link, is prevented.
    const defaultRan = fireEvent.click(dot())
    expect(defaultRan).toBe(false)
    expect(screen.getByRole('tooltip')).toHaveTextContent('laptop: Connected')
    expect(screen.queryByText('Chat page')).toBeNull()
    expect(rowClick).not.toHaveBeenCalled()
  })

  it('a tap, the focus then the click, keeps the detail open', () => {
    render(<RemoteBadge state="online" machineName="laptop" />)
    fireEvent.focus(dot())
    expect(screen.getByRole('tooltip')).toBeTruthy()
    fireEvent.click(dot())
    expect(screen.getByRole('tooltip')).toHaveTextContent('laptop: Connected')
  })

  it('a tap after a scroll closed the detail shows it again', () => {
    render(<RemoteBadge state="online" machineName="laptop" />)
    fireEvent.click(dot())
    expect(screen.getByRole('tooltip')).toBeTruthy()
    fireEvent.scroll(window)
    expect(screen.queryByRole('tooltip')).toBeNull()
    expect(document.activeElement).toBe(dot())
    fireEvent.click(dot())
    expect(screen.getByRole('tooltip')).toHaveTextContent('laptop: Connected')
  })

  it('a touch outside the dot hides the detail', () => {
    render(
      <div>
        <RemoteBadge state="online" machineName="laptop" />
        <p>Elsewhere</p>
      </div>,
    )
    fireEvent.click(dot())
    expect(screen.getByRole('tooltip')).toBeTruthy()
    fireEvent.touchStart(screen.getByText('Elsewhere'))
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('says why a chat below manager runs on the platform, or on the machine by its switch', () => {
    const { rerender } = render(
      <RemoteBadge state="online" machineName="laptop" fallbackReason="viewer-on-admin-remote" />)
    fireEvent.click(dot())
    expect(screen.getByRole('tooltip')).toHaveTextContent('Sessions below manager run locally')
    rerender(<RemoteBadge state="online" machineName="laptop" fallbackReason="all-roles-on-admin-remote" />)
    expect(screen.getByRole('tooltip')).toHaveTextContent('Its admin lets every role run here')
  })

  it('an online machine whose local link is down reads amber and says what its row says', () => {
    const { rerender } = render(<RemoteBadge state="online" machineName="laptop" linkDown linkDownS={12} />)
    fireEvent.click(dot())
    expect(screen.getByRole('tooltip')).toHaveTextContent(
      'laptop: Connected, local link down · Its sessions cannot reach OtoDock. The satellite is restoring the link.')
    expect(dot().querySelector('.bg-status-warning-solid')).not.toBeNull()
    rerender(<RemoteBadge state="online" machineName="laptop" linkDown linkDownS={300} />)
    expect(screen.getByRole('tooltip')).toHaveTextContent(
      'laptop: Connected, local link down · Its sessions cannot reach OtoDock. Restart the satellite on that machine.')
  })
})

// ─── StatusBadge: one tone per meaning ─────────────────────────────────────
// A queued run is not a cancelled one, and a live meeting is agent work.

describe('StatusBadge', () => {
  const pill = (status: string) => {
    const { unmount } = render(<StatusBadge status={status} />)
    const el = screen.getByText(runStatusWord(status))
    const cls = el.className
    unmount()
    return cls
  }

  it('reads a queued run apart from a cancelled one', () => {
    expect(pill('pending')).toContain('bg-status-info-bg')
    expect(pill('cancelled')).toContain('bg-surface-muted')
  })

  it('reads a run a person stopped as stopped, in the grey no other run takes', () => {
    render(<StatusBadge status="cancelled" />)
    expect(screen.getByText('stopped').className).toContain('bg-surface-muted')
    expect(screen.queryByText('cancelled')).toBeNull()
    for (const other of ['pending', 'running', 'completed', 'failed', 'limit_exceeded']) {
      expect(pill(other)).not.toContain('bg-surface-muted')
    }
  })

  it('reads a run its usage limit refused as over the limit, never its code', () => {
    render(<StatusBadge status="limit_exceeded" />)
    expect(screen.getByText('over the limit').className).toContain('bg-status-warning-bg')
    expect(screen.queryByText('limit_exceeded')).toBeNull()
  })

  it('gives every stored run status a word, never a code', () => {
    for (const status of Object.values(RUN_STATUS)) {
      expect(runStatusWord(status)).not.toMatch(/_/)
    }
  })

  it('reads a live meeting on the agent accent with its pulsing dot', () => {
    const { container } = render(<StatusBadge status="active" />)
    expect(screen.getByText('active').className).toContain('bg-accent-agent-bg')
    expect(container.querySelector('.animate-pulse')!.className).toContain('bg-accent-agent-solid')
  })

  it('keeps a running task on the information tone', () => {
    const { container } = render(<StatusBadge status="running" />)
    expect(screen.getByText('running').className).toContain('bg-status-info-bg')
    expect(container.querySelector('.animate-pulse')!.className).toContain('bg-status-info-solid')
  })
})

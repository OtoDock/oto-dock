/**
 * A Dock pin of a copy named `<file>.example` opens as the file it copies:
 * the row reads it through the files route and judges its type by the one
 * rule of `lib/fileTypes.ts`, so a markdown copy renders as markdown. (The
 * route's half of the rule is held by the proxy's
 * `test_a_pinned_example_copy_of_a_text_file_opens_and_reads`.)
 */
import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import type { PinnedFileRef } from '@/api/apps'

const fetched = vi.hoisted(() => ({ urls: [] as string[] }))

vi.mock('@/api/auth', () => ({
  apiFetch: vi.fn(async (url: string) => {
    fetched.urls.push(url)
    const content = url.endsWith('.md.example') ? '# Setup notes\n\nRun it once.\n' : 'OTODOCK_PORT=8400\n'
    return new Response(JSON.stringify({ content, encoding: 'utf-8' }), { status: 200 })
  }),
}))

import PinnedFileRow from '@/components/projects/PinnedFileRow'

const PIN: PinnedFileRef = {
  id: 'p1', agent: 'alpha', rel_path: 'workspace/config.env.example', title: '',
  pin_scope: 'chat', updated_at: '2026-12-08T10:00:00Z',
}

describe('a pinned .example copy', () => {
  function open(pin: PinnedFileRef) {
    render(
      <QueryClientProvider client={new QueryClient()}>
        <PinnedFileRow pin={pin} />
      </QueryClientProvider>,
    )
    const row = screen.getByTestId('dock-file-pin') as HTMLDetailsElement
    row.open = true
    fireEvent(row, new Event('toggle'))
  }

  it('opens and shows its text', async () => {
    open(PIN)
    expect(screen.getAllByText('config.env.example')).toHaveLength(2)   // its name and its place
    await waitFor(() => expect(screen.getByText('OTODOCK_PORT=8400')).toBeTruthy())
    expect(fetched.urls).toEqual(['/v1/agents/alpha/files/workspace/config.env.example'])
  })

  it('renders a markdown copy as markdown', async () => {
    open({ ...PIN, id: 'p2', rel_path: 'workspace/notes.md.example' })
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Setup notes' })).toBeTruthy())
  })
})

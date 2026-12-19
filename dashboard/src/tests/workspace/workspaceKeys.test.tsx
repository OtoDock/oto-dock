// The workspace's keys (useWorkspaceKeyboardShortcuts): Delete takes the
// selection, and a key typed in a field is the field's.
import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { useWorkspaceKeyboardShortcuts } from '@/components/workspace/useWorkspaceKeyboardShortcuts'

const NODE = { name: 'a.txt', path: 'workspace/a.txt', type: 'file' as const, size: 1, modified: '' }
const queueDelete = vi.fn()

function Harness() {
  useWorkspaceKeyboardShortcuts({
    state: { open: true, selected: [NODE.path], clipboard: null } as never,
    actions: {} as never, tree: [NODE], findNode: (nodes, path) => nodes.find((n) => n.path === path) ?? null,
    queueDelete, children: [NODE], activeSection: null, handlePaste: async () => {},
  })
  return (
    <div>
      <button>a button</button>
      <input aria-label="a field" />
      <textarea aria-label="a text area" />
    </div>
  )
}

afterEach(() => queueDelete.mockClear())

describe('Delete in the workspace', () => {
  it('takes the selection from the page and from a button', () => {
    render(<Harness />)
    fireEvent.keyDown(document.body, { key: 'Delete' })
    screen.getByRole('button').focus()
    fireEvent.keyDown(screen.getByRole('button'), { key: 'Delete' })
    expect(queueDelete).toHaveBeenCalledTimes(2)
    expect(queueDelete).toHaveBeenLastCalledWith([NODE])
  })

  it.each(['a field', 'a text area'])('is the typing\'s own in %s', (label) => {
    render(<Harness />)
    const el = screen.getByLabelText(label)
    el.focus()
    for (const key of ['Delete', 'Backspace']) fireEvent.keyDown(el, { key })
    expect(queueDelete).not.toHaveBeenCalled()
  })
})

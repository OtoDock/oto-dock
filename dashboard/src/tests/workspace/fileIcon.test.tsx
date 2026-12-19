/**
 * A folder is drawn once, on the tertiary text: quieter than a document's
 * letter, open or closed, in the workspace and in the folder picker alike.
 */
import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'

import { FolderIcon } from '@/components/workspace/FileIcon'
import FolderTree from '@/components/common/FolderTree'

describe('the folder glyph', () => {
  it('is the tertiary text, open or closed', () => {
    const { container } = render(<><FolderIcon open={false} /><FolderIcon open /></>)
    const icons = container.querySelectorAll('svg')
    expect(icons).toHaveLength(2)
    for (const icon of icons) {
      expect(icon.getAttribute('class')).toContain('text-tertiary')
      expect(icon.getAttribute('class')).not.toContain('text-secondary')
    }
  })

  it('is the same glyph in the folder picker', () => {
    render(
      <FolderTree rows={[{ path: '', depth: 0 }, { path: 'notes', depth: 1 }]} label="Folders"
        selected={(p) => p === 'notes'} onPick={() => {}} rootLabel="Workspace" />,
    )
    const option = screen.getByRole('option', { name: 'notes' })
    const glyph = option.querySelector('svg')!
    expect(glyph.getAttribute('class')).toContain('text-tertiary')
    const { container } = render(<FolderIcon open={false} size={14} />)
    expect(glyph.innerHTML).toBe(container.querySelector('svg')!.innerHTML)
  })
})

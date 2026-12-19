// The map's menu and the workspace's file menu draw one row: MENU_ITEM, and
// MENU_ITEM_DANGER for a destructive one, from the same `MenuAction`.
import { render, screen } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { MapMenu } from '@/components/agents-map/MapOverlays'
import FileContextMenu, { type MenuAction } from '@/components/workspace/FileContextMenu'
import { MENU_ITEM, MENU_ITEM_DANGER } from '@/components/ui/classes'

const actions: MenuAction[] = [
  { key: 'open', label: 'Open chat', icon: null, onClick: () => {} },
  { key: 'remove', label: 'Remove agent', tone: 'danger', icon: null, onClick: () => {} },
]

describe('the menus share one row', () => {
  it('the map menu', () => {
    render(<MapMenu x={10} y={10} header={{ title: 'Office' }} actions={actions} onClose={() => {}} />)
    expect(screen.getByRole('button', { name: 'Open chat' }).className).toBe(MENU_ITEM)
    expect(screen.getByRole('button', { name: 'Remove agent' }).className).toBe(MENU_ITEM_DANGER)
  })

  it('the workspace menu', () => {
    render(<FileContextMenu x={10} y={10} actions={actions} onClose={() => {}} />)
    expect(screen.getByRole('button', { name: 'Open chat' }).className).toBe(MENU_ITEM)
    expect(screen.getByRole('button', { name: 'Remove agent' }).className).toBe(MENU_ITEM_DANGER)
  })
})

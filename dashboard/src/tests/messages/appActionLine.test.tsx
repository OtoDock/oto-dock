/**
 * The chat's line for a declared app action shows its prompt beside the
 * app's name, and a word of the prompt wraps whole on a narrow screen: only
 * a word longer than the line (a long slug) breaks inside.
 */
import { describe, expect, it } from 'vitest'
import { render } from '@testing-library/react'
import BlockRenderer from '@/components/chat/ChatBlockRenderer'

describe('the app action line', () => {
  it('wraps the prompt at word boundaries', () => {
    const { container } = render(
      <BlockRenderer
        block={{ type: 'app_action', appId: 'a-1', actionId: 'note', title: 'Hiring', label: 'Send note', prompt: 'A note on candidate cand-7: please look at them again.' }}
        blockId="m1-b0" blockOrder={0} isUserMessage={false} onPermissionRespond={() => {}} />,
    )
    const prompt = [...container.querySelectorAll('span')].find((s) => s.textContent?.startsWith('A note on candidate'))
    expect(prompt).toBeTruthy()
    expect(prompt!.className).toContain('break-words')
    expect(prompt!.className).not.toContain('break-all')
  })
})

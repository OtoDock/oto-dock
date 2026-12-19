/**
 * The placeholder shown while the image tool works names the model family
 * that runs: GPT Image 2.6 for the `gpt-image` option (the tool sends Flare or
 * Sunburst), Nano Banana 3 for its option, the default, and for a block with
 * no model, and a neutral word for a name it does not know, an earlier
 * version's option included. Both the chat and
 * the artifact window draw it.
 */
import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import BlockRenderer from '@/components/chat/ChatBlockRenderer'
import ArtifactView from '@/components/chat/artifacts/ArtifactView'
import { imageModelLabel } from '@/lib/media/imageModelLabel'

function chat(model: string) {
  return render(
    <BlockRenderer
      block={{ type: 'image_generating', promptPreview: 'a lighthouse', model }}
      blockId="m1-b0"
      blockOrder={0}
      isUserMessage={false}
      agentName="my-agent"
      onPermissionRespond={() => {}}
    />,
  )
}

describe('image_generating label', () => {
  it('names GPT Image 2.6 for the gpt-image option in the chat', () => {
    chat('gpt-image')
    expect(screen.getByText(/GPT Image 2\.6/)).toBeTruthy()
    expect(screen.queryByText(/GPT Image 1\.5/)).toBeNull()
  })

  it('names Nano Banana 3 for a block with no model in the chat', () => {
    chat('')
    expect(screen.getByText(/Nano Banana 3/)).toBeTruthy()
  })

  it('names GPT Image 2.6 in the artifact window', () => {
    render(<ArtifactView block={{ type: 'image_generating', promptPreview: 'a lighthouse', model: 'gpt-image' }} />)
    expect(screen.getByText(/GPT Image 2\.6/)).toBeTruthy()
  })

  it('names Nano Banana 3 for its option in the chat', () => {
    chat('nano-banana-3')
    expect(screen.getByText(/Nano Banana 3/)).toBeTruthy()
  })

  it('names Nano Banana 3 in the artifact window', () => {
    render(<ArtifactView block={{ type: 'image_generating', promptPreview: 'a lighthouse', model: 'nano-banana-3' }} />)
    expect(screen.getByText(/Nano Banana 3/)).toBeTruthy()
  })

  it('never names another model for one it does not know', () => {
    expect(imageModelLabel('a-later-model')).toBe('Picture')
    expect(imageModelLabel('nano-banana')).toBe('Picture')
    expect(imageModelLabel('nano-banana-2.1')).toBe('Picture')
    expect(imageModelLabel(undefined)).toBe('Nano Banana 3')
    expect(imageModelLabel('')).toBe('Nano Banana 3')
  })
})

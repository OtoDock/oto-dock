/**
 * The name a person reads for the image tool's model option while it works.
 * A block with no model is the tool's default; a name the dashboard does not
 * know reads as a neutral word, never as another model.
 */
const LABELS: Record<string, string> = {
  'nano-banana-3': 'Nano Banana 3',
  'gpt-image': 'GPT Image 2.6',
}

export function imageModelLabel(model: string | undefined): string {
  return LABELS[model || 'nano-banana-3'] ?? 'Picture'
}

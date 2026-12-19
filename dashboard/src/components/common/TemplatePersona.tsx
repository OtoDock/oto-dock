/**
 * The persona's piece of the update dialog: what changes in the community's
 * text and in your own instructions, folded, the same for every agent.
 */

import { useId, useState } from 'react'

import type { TemplateUpdatePersona } from '../../api/communityAgents'
import Button from '../ui/Button'
import Difference from '../ui/Difference'

export const PERSONA_HEADING = 'Persona'
export const SHOW_DIFF = 'Show what changes'
export const HIDE_DIFF = 'Hide what changes'
/** The name a screen reader gives the region the changes scroll in. */
export const CHANGES_REGION = 'The changes to the persona'
export const DIFF_LEGEND = 'Red lines leave. Green lines are new.'
/** The two parts a difference is shown for, as the page names them. */
export const COMMUNITY_TEXT = "The community's text"
export const OWN_INSTRUCTIONS = 'Your own instructions'
/** The apply's refusal when the catalog moved since the plan was read. */
export const CATALOG_CHANGED = 'The catalog changed since you looked. Look again.'
export const LOOK_AGAIN = 'Look again'

/** The open changes scroll in a region of their own, bounded by the
 *  viewport's height, so the dialog's title, the button that closes them,
 *  the lists above and the dialog's buttons stay in view on a phone as on a
 *  desk. */
const CHANGES_HEIGHT = 'max-h-[45vh] supports-[height:100dvh]:max-h-[45dvh]'

/** An agent whose agent.md is the text it was installed from
 *  (`own_unchanged`) loses only the community's text from it, which the
 *  community's part keeps: only that part's difference is drawn. */
export function PersonaPlan({ persona }: { persona: TemplateUpdatePersona }) {
  const [showDiff, setShowDiff] = useState(false)
  const regionId = useId()
  const parts = [
    { label: COMMUNITY_TEXT, chunks: persona.diff, testId: 'persona-diff-community' },
    { label: OWN_INSTRUCTIONS, chunks: persona.own_unchanged ? [] : persona.own_diff ?? [], testId: 'persona-diff-own' },
  ].filter(part => part.chunks.length > 0)
  if (parts.length === 0) return null
  return (
    <div className="mb-3" data-testid="update-persona">
      <div className="font-medium text-primary mb-1">{PERSONA_HEADING}</div>
      <Button size="xs" onClick={() => setShowDiff(open => !open)} aria-expanded={showDiff}
        aria-controls={showDiff ? regionId : undefined} data-testid="persona-diff-show">
        {showDiff ? HIDE_DIFF : SHOW_DIFF}
      </Button>
      {showDiff && (
        <>
          <p className="text-secondary mt-2 mb-1" data-testid="persona-diff-legend">{DIFF_LEGEND}</p>
          <div id={regionId} role="region" aria-label={CHANGES_REGION} tabIndex={0} data-testid="persona-diff-region"
            className={`${CHANGES_HEIGHT} overflow-y-auto overscroll-contain rounded-sm border border-subtle p-2 `
              + 'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-focus-ring'}>
            {parts.map(part => (
              <div key={part.label} className="mb-2" data-testid={part.testId}>
                <div className="text-secondary mb-1">{part.label}</div>
                <Difference chunks={part.chunks} whole />
              </div>
            ))}
          </div>
        </>
      )}
    </div>
  )
}

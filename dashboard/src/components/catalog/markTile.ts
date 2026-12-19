/**
 * Where a vendor's mark sits on a white tile: community icons are
 * third-party marks on a transparent canvas, so a white tile keeps a black
 * mark visible on the dark theme, while OtoDock's own mark and the bundled
 * family bring their own blue tile. One rule for an installed tool's row
 * (`McpIcon`) and a catalog card's mark (`CatalogMark`).
 */

/** The mark sits on the white tile. */
export function framedMark(category: string | undefined, author: string | undefined): boolean {
  return category === 'community' && author !== 'OtoDock'
}

// A vendor's mark keeps its white tile in both themes.
export const FRAMED_TILE = 'bg-surface-white ring-1 ring-[var(--ot-border-default)] p-0.5'

import { memo, useEffect } from 'react'
import { useSearch } from '../../../contexts/useSearch'
import { splitFinds } from '../../../lib/chat/findMatcher'

interface Props {
  text: string
  matchId: string              // unique id for this block in the registry
  order: number                // explicit sort key for correct ordering (msgIdx * 1000 + blockIdx)
  inUserBubble?: boolean       // adjusts highlight colors for white-on-blue
}

function SearchHighlightInner({ text, matchId, order, inUserBubble }: Props) {
  const { query, currentMatch, registerMatches, unregisterMatches, getGlobalOffset } = useSearch()

  const hasQuery = query.trim() !== ''
  // The matches sit at the odd places.
  const parts = splitFinds(text, query)
  const matchCount = (parts.length - 1) / 2

  useEffect(() => {
    if (hasQuery) {
      registerMatches(matchId, matchCount, order)
      return () => unregisterMatches(matchId)
    } else {
      unregisterMatches(matchId)
    }
  }, [hasQuery, matchId, matchCount, order, registerMatches, unregisterMatches])

  if (!hasQuery || matchCount === 0) {
    return <>{text}</>
  }

  const globalOffset = getGlobalOffset(matchId)
  let localIdx = 0

  // Colors: inside the user bubble (its white on the action fill) vs an
  // assistant message
  const normalCls = inUserBubble
    ? 'bg-action-fg/30 rounded-sm'
    : 'bg-action-subtle rounded-sm'
  const activeCls = inUserBubble
    ? 'bg-action-fg/50 ring-1 ring-action-fg rounded-sm'
    : 'bg-action-subtle-hover ring-1 ring-action rounded-sm'

  return (
    <>
      {parts.map((part, i) => {
        if (i % 2 === 0) {
          // Non-match segment
          return part ? <span key={i}>{part}</span> : null
        }
        // Match segment
        const globalIdx = globalOffset + localIdx
        const isActive = globalIdx === currentMatch
        localIdx++
        return (
          <mark
            key={i}
            data-search-match="true"
            data-search-index={globalIdx}
            className={`${isActive ? activeCls : normalCls} text-inherit`}
          >
            {part}
          </mark>
        )
      })}
    </>
  )
}

export default memo(SearchHighlightInner)

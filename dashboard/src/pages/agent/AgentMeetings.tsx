import { useState, useMemo } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import { useMeetings, Meeting } from '../../api/meetings'
import { useAgents } from '../../api/agents'
import { useAuth } from '../../contexts/AuthContext'
import { canEditAgent, isAdmin } from '../../lib/permissions'
import StatusBadge from '../../components/StatusBadge'
import { formatRelativeTime } from '../../lib/format'
import MarkdownContent from '../../components/chat/markdown/MarkdownContent'
import { ScopeFilterSelect, type ScopeFilterValue } from '../../components/ScopeFilterSelect'
import { isTaskChatId, runIdOfChat } from '../../lib/session/kind'
import { MEETING_STATUS } from '../../lib/status/meeting'
import Button from '../../components/ui/Button'
import { Select } from '../../components/ui/Field'
import { BADGE_BASE, BADGE_TONE, CARD } from '../../components/ui/classes'

// The filter's options: every stored meeting status (the route accepts any).
const STATUSES = ['', ...Object.values(MEETING_STATUS)]

export default function AgentMeetings() {
  const { name } = useParams<{ name: string }>()
  const { user } = useAuth()
  const navigate = useNavigate()
  const [status, setStatus] = useState('')
  const [scopeFilter, setScopeFilter] = useState<ScopeFilterValue>('all')
  const [offset, setOffset] = useState(0)
  const [expandedId, setExpandedId] = useState<string | null>(null)
  const limit = 50

  const { data, isLoading } = useMeetings({
    agent: name,
    status: status || undefined,
    limit,
    offset,
  })

  const { data: agents } = useAgents()
  const agentMap = useMemo(() => {
    const map: Record<string, { display_name: string; color: string }> = {}
    for (const a of agents || []) {
      map[a.name] = { display_name: a.display_name || a.name, color: a.color || '' }
    }
    return map
  }, [agents])

  const total = data?.total ?? 0
  const meetings = (data?.meetings ?? []).filter((m) => scopeFilter === 'all' || m.scope === scopeFilter)

  const parseParticipants = (m: Meeting): string[] => {
    try { return JSON.parse(m.participants) } catch { return [] }
  }

  const handleNavigate = (m: Meeting) => {
    if (!m.parent_chat_id) return
    if (isTaskChatId(m.parent_chat_id)) {
      const runId = runIdOfChat(m.parent_chat_id)
      navigate(`/runs/${runId}`)
    } else {
      navigate(`/chat/${m.moderator}/${m.parent_chat_id}`)
    }
  }

  return (
    <div className="space-y-4">
      <h1 className="text-xl font-bold font-display text-primary">Meetings</h1>

      {/* Filters */}
      <div className="flex gap-3 items-center flex-wrap">
        <Select
          value={status}
          onChange={(e) => { setStatus(e.target.value); setOffset(0) }}
          className="max-w-max"
        >
          {STATUSES.map((s) => (
            <option key={s} value={s}>{s || 'All statuses'}</option>
          ))}
        </Select>
        <ScopeFilterSelect value={scopeFilter} onChange={setScopeFilter} />
        <span className="text-xs text-secondary ml-auto">{total} total</span>
      </div>
      {/* Below the editor tier the server lists only the person's own. */}
      {name && !canEditAgent(user, name) && (
        <p className="text-xs text-secondary" data-testid="own-meetings-only">
          Meetings the agent holds on its own show for editors and managers.
        </p>
      )}
      {/* At the tier here, the server still asks it on every agent in the meeting. */}
      {name && canEditAgent(user, name) && !isAdmin(user) && (
        <p className="text-xs text-secondary" data-testid="agents-own-meetings">
          Meetings the agents hold on their own show with the editor role or above on each agent in them.
        </p>
      )}

      {/* Meeting cards */}
      <div className="space-y-3">
        {isLoading && <p className="text-sm text-secondary py-4">Loading...</p>}
        {!isLoading && meetings.length === 0 && <p className="text-sm text-secondary py-4">No meetings found.</p>}
        {meetings.map((m) => {
          const participants = parseParticipants(m)
          const expanded = expandedId === m.id
          return (
            <div
              key={m.id}
              className={`${CARD} overflow-hidden transition-shadow hover:shadow-elevation-2`}
            >
              {/* Collapsed header — always visible */}
              <button
                onClick={() => setExpandedId(expanded ? null : m.id)}
                className="w-full text-left p-4"
              >
                <div className="flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <p className="text-sm font-medium text-primary truncate">{m.topic}</p>
                    <div className="flex flex-wrap gap-x-4 gap-y-1 mt-1.5 text-xs text-secondary">
                      <span>{m.created_at ? formatRelativeTime(m.created_at) : '\u2014'}</span>
                      {m.cost_usd > 0 && <span>${m.cost_usd.toFixed(4)}</span>}
                      <span className="inline-flex items-center gap-1">
                        <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M17 20h5v-2a3 3 0 00-5.356-1.857M17 20H7m10 0v-2c0-.656-.126-1.283-.356-1.857M7 20H2v-2a3 3 0 015.356-1.857M7 20v-2c0-.656.126-1.283.356-1.857m0 0a5.002 5.002 0 019.288 0M15 7a3 3 0 11-6 0 3 3 0 016 0z" /></svg>
                        {participants.length}
                      </span>
                      <span className={`${BADGE_BASE} ${
                        m.scope === 'agent' ? BADGE_TONE.agent : BADGE_TONE.info
                      }`}>{m.scope}</span>
                    </div>
                  </div>
                  <div className="flex items-center gap-2 shrink-0">
                    <StatusBadge status={m.status} />
                    <svg className={`w-4 h-4 text-tertiary transition-transform ${expanded ? 'rotate-180' : ''}`} fill="none" stroke="currentColor" viewBox="0 0 24 24">
                      <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 9l-7 7-7-7" />
                    </svg>
                  </div>
                </div>
              </button>

              {/* Expanded detail */}
              {expanded && (
                <div className="border-t border-subtle px-4 pb-4 space-y-3">
                  {/* Participants */}
                  <div className="pt-3">
                    <p className="text-xs font-medium text-secondary uppercase tracking-wide mb-2">Participants</p>
                    <div className="flex flex-wrap gap-2">
                      {participants.map((slug) => {
                        const agent = agentMap[slug]
                        const isMod = slug === m.moderator
                        return (
                          <span
                            key={slug}
                            className="inline-flex items-center gap-1.5 px-2 py-1 rounded-full text-xs bg-surface-muted"
                          >
                            {agent?.color && (
                              <span className="w-2.5 h-2.5 rounded-full shrink-0" style={{ backgroundColor: agent.color }} />
                            )}
                            <span className="font-medium text-primary">{agent?.display_name || slug}</span>
                            {isMod && <span className="text-3xs text-tertiary">Moderator</span>}
                          </span>
                        )
                      })}
                    </div>
                  </div>

                  {/* Summary */}
                  {m.summary && (
                    <div>
                      <p className="text-xs font-medium text-secondary uppercase tracking-wide mb-2">Summary</p>
                      <div className="text-sm text-primary bg-surface-sunken rounded-card p-3 max-h-64 overflow-y-auto">
                        <MarkdownContent>{m.summary}</MarkdownContent>
                      </div>
                    </div>
                  )}

                  {/* Navigate + metadata */}
                  <div className="flex items-center justify-between pt-1">
                    <span className="text-xs text-tertiary font-mono">{m.id}</span>
                    {m.parent_chat_id && (
                      <button
                        onClick={(e) => { e.stopPropagation(); handleNavigate(m) }}
                        className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-control text-xs font-medium text-link hover:text-link-hover hover:bg-surface-hover transition-colors"
                      >
                        <svg className="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M10 6H6a2 2 0 00-2 2v10a2 2 0 002 2h10a2 2 0 002-2v-4M14 4h6m0 0v6m0-6L10 14" />
                        </svg>
                        {isTaskChatId(m.parent_chat_id) ? 'View task' : 'View chat'}
                      </button>
                    )}
                  </div>
                </div>
              )}
            </div>
          )
        })}
      </div>

      {/* Pagination */}
      {total > limit && (
        <div className="flex items-center gap-3 text-sm">
          <Button
            disabled={offset === 0}
            onClick={() => setOffset(Math.max(0, offset - limit))}
          >
            Previous
          </Button>
          <span className="text-secondary">
            {offset + 1}&ndash;{Math.min(offset + limit, total)} of {total}
          </span>
          <Button
            disabled={offset + limit >= total}
            onClick={() => setOffset(offset + limit)}
          >
            Next
          </Button>
        </div>
      )}
    </div>
  )
}

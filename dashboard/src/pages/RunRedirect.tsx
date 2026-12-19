import { useEffect } from 'react'
import { useParams, useNavigate, Navigate } from 'react-router-dom'
import { useRun, ForbiddenError } from '../api/runs'
import { isTaskChatId, taskChatId } from '../lib/session/kind'

/**
 * /runs/:runId resolver — task runs render on the chat page now, but old
 * notification deep links and the admin History rows still carry run ids.
 * Resolve the run, then redirect to its chat with task mode toggled on
 * (chat-surface delegate runs live in a plain chat — no ?tasks there).
 */
export default function RunRedirect() {
  const { runId } = useParams<{ runId: string }>()
  const navigate = useNavigate()
  const { data: run, isLoading, error } = useRun(runId!)

  useEffect(() => {
    if (!run) return
    const chatId = run.chat_id || taskChatId(run.id)
    const suffix = isTaskChatId(chatId) ? '?tasks=1' : ''
    navigate(`/chat/${run.agent}/${chatId}${suffix}`, { replace: true })
  }, [run, navigate])

  if (error instanceof ForbiddenError) {
    return <Navigate to="/" replace />
  }
  return (
    <div className="h-screen-safe flex items-center justify-center bg-surface-page">
      <div className="text-center">
        {isLoading || run ? (
          <>
            <span className="inline-block w-6 h-6 border-2 border-action border-t-transparent rounded-full animate-spin" />
            <p className="text-sm text-secondary mt-3">Opening task run...</p>
          </>
        ) : (
          <>
            <p className="text-sm text-status-danger-fg mb-4">Run not found.</p>
            <button
              onClick={() => navigate('/')}
              className="text-sm text-link hover:text-link-hover"
            >
              Go home
            </button>
          </>
        )}
      </div>
    </div>
  )
}

import { useCallback, useEffect, useState } from 'react'
import { apiJson, apiOk } from '../../lib/http/apiJson'
import { applyJobFrame, jobsOfRead, onToolJob, type ToolJobView } from '../../lib/toolJobs'

/** A chat's running tool jobs: read when the chat opens, then moved by its
 *  `tool_job` frames. ``cancel`` asks the server; its refusal is raised. */
export function useToolJobs(chatId: string | null | undefined): {
  jobs: ToolJobView[]
  cancel: (jobId: string) => Promise<void>
} {
  // Kept with the chat they belong to: another chat's jobs never show.
  const [held, setHeld] = useState<{ chatId: string; jobs: ToolJobView[] }>({ chatId: '', jobs: [] })

  useEffect(() => {
    if (!chatId) return undefined
    let live = true
    const move = (fn: (jobs: ToolJobView[]) => ToolJobView[]) =>
      setHeld((now) => ({ chatId, jobs: fn(now.chatId === chatId ? now.jobs : []) }))
    apiJson<{ jobs: Array<Record<string, unknown>> }>(`/v1/chats/${encodeURIComponent(chatId)}/tool-jobs`)
      .then((out) => { if (live) move(() => jobsOfRead(out.jobs || [])) })
      .catch(() => { /* a chat with no read keeps its frames */ })
    const off = onToolJob((frame) => {
      if (frame.chat_id && frame.chat_id !== chatId) return
      move((jobs) => applyJobFrame(jobs, frame))
    })
    return () => { live = false; off() }
  }, [chatId])

  const cancel = useCallback(async (jobId: string) => {
    await apiOk(`/v1/tool-jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' })
  }, [])

  return { jobs: held.chatId === chatId ? held.jobs : [], cancel }
}

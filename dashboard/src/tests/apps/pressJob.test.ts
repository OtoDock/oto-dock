import { describe, expect, it, vi, beforeEach } from 'vitest'

const answers: Array<() => Response> = []
const asked: string[] = []
vi.mock('@/api/auth', () => ({
  apiFetch: vi.fn(async (path: string, init?: RequestInit) => {
    asked.push(`${init?.method || 'GET'} ${path} ${init?.body ?? ''}`)
    const next = answers.shift()
    return next ? next() : new Response('', { status: 500 })
  }),
}))

import { fireAppActions, followPressJob } from '@/api/apps'

const json = (body: unknown, status = 200) => () => new Response(JSON.stringify(body), { status })
const lines = (...rows: unknown[]) => () => new Response(rows.map((r) => JSON.stringify(r)).join('\n'), { status: 200 })
const now = async () => { /* no wait in a test */ }

describe('a press past its wait', () => {
  beforeEach(() => { answers.length = 0; asked.length = 0 })

  it('asks to follow, reads its job until it ends, and hands the page the press\'s own answer', async () => {
    answers.push(lines({ call_id: 'c1', action_id: 'nap', status: 'running', job: 'j1' }))
    answers.push(json({ status: 'running', job: 'j1' }))
    answers.push(json({ status: 'done', result: 'awake' }))
    const got = new Promise<unknown>((resolve) => {
      void fireAppActions('app-1', [{ call_id: 'c1', action_id: 'nap' }], (_id, r) => resolve(r))
    })
    expect(await got).toEqual({ status: 'done', result: 'awake' })
    expect(asked[0]).toContain('"follow":true')
    expect(asked[1]).toContain('GET /v1/apps/app-1/jobs/j1')
  }, 30_000)

  it('a job that is no longer there says so', async () => {
    answers.push(json({ detail: 'Not found' }, 404))
    expect(await followPressJob('app-1', 'gone', now)).toEqual({
      status: 'error', reason: "The tool's answer is no longer there. Check whether it was made." })
  })
})

import { describe, expect, it } from 'vitest'

import { mediaDownloadAddress, type DownloadPlace } from '@/lib/media/mediaDownload'

// What `Link.address()` answers: the member's route, and a link's own
// route made whole by the kit against the link's address.
const ORIGIN = 'https://office.example'
const SECRET = 'doc-secret-'.repeat(3)
const MEMBER = `/v1/apps/app-1/client/media?v=0f1e2d3c4b5a&t=${SECRET}`
const VISITOR = `${ORIGIN}/s/tok123/app-media?v=0f1e2d3c4b5a&t=${SECRET}`
const APP: DownloadPlace = { kind: 'app', origin: ORIGIN, appId: 'app-1' }
const LINK: DownloadPlace = { kind: 'link', origin: ORIGIN, base: '/s/tok123' }

describe('mediaDownloadAddress: the host saves only a document of the app\'s own media', () => {
  it('rebuilds the member\'s and the visitor\'s address from its version and secret alone', () => {
    expect(mediaDownloadAddress(MEMBER, APP)).toBe(`${ORIGIN}/v1/apps/app-1/client/media?v=0f1e2d3c4b5a&t=${SECRET}`)
    expect(mediaDownloadAddress(`${ORIGIN}${MEMBER}`, APP)).toBe(`${ORIGIN}${MEMBER}`)
    expect(mediaDownloadAddress(VISITOR, LINK)).toBe(VISITOR)
    expect(mediaDownloadAddress(VISITOR, { ...LINK, base: '/s/tok123/' })).toBe(VISITOR)
  })

  it('refuses another app, another link, another host, any other part and a workspace secret', () => {
    const refused = [
      MEMBER.replace('app-1', 'app-2'),
      VISITOR.replace('tok123', 'tok999'),
      `https://elsewhere.example${MEMBER}`,
      `${MEMBER}&fn=report.apk`,
      `${MEMBER}#x`,
      MEMBER.replace(`&t=${SECRET}`, ''),
      MEMBER.replace('v=0f1e2d3c4b5a', 'v=../x'),
      `/v1/apps/app-1/client/media?t=${SECRET}&t=${SECRET}`,
      `${ORIGIN}/dashboard`,
      `https://user:pw@office.example${MEMBER}`,
      'javascript:alert(1)',
      '',
      42,
    ]
    for (const raw of refused) expect(mediaDownloadAddress(raw, APP), String(raw)).toBeNull()
    expect(mediaDownloadAddress(MEMBER, LINK)).toBeNull()
    expect(mediaDownloadAddress(VISITOR, APP)).toBeNull()
    // A workspace address the host handed the frame has the same shape.
    expect(mediaDownloadAddress(MEMBER, APP, new Set([SECRET]))).toBeNull()
  })
})

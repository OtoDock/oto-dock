import { readFileSync } from 'node:fs'
import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect } from 'vitest'
import { mayDriveChat } from './driveLock'

describe('mayDriveChat', () => {
  it("refuses under the chat's lock and the server's refusal for the chat", () => {
    expect(mayDriveChat('c1', '', null)).toBe(true)
    expect(mayDriveChat('c1', 'This chat runs on Ana\'s computer.', null)).toBe(false)
    expect(mayDriveChat('c1', '', { chatId: 'c1', text: 'This chat runs as the agent.' })).toBe(false)
  })
  it("leaves a refusal of another chat aside", () => {
    expect(mayDriveChat('c2', '', { chatId: 'c1', text: 'This chat runs as the agent.' })).toBe(true)
  })
  it('is what the chat page gives Resume and Send again, and the question card\'s microphone', () => {
    // Mounting the whole page needs every hook it uses: the page's own
    // source is the cheaper proof of its wiring (as engineSwitchBanner's).
    const page = readFileSync(path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..', 'pages', 'agent', 'AgentChat.tsx'), 'utf8')
    expect(page).toContain('const mayDrive = mayDriveChat(chatId, chatLock, driveRefusal)')
    expect(page).toContain('onSendAgain={mayDrive ? handleSendAgain : undefined}')
    expect(page).toMatch(/questionMicLocked=\{!mayDrive \|\|/)
  })
})

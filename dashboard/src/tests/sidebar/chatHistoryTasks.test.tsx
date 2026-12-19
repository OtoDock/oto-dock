import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import { personClick, pressEscape } from '../dialogsHarness'

// ─── ChatHistory task mode (the sidebar's Task history view) ────────────────

const searchMock = vi.fn(() => ({ data: null, isFetching: false }))
const taskChatsMock = vi.fn<() => unknown[]>(() => [])
const deleteMutateMock = vi.fn()
const renameChatMutateMock = vi.fn()
vi.mock('@/api/chats', async (importOriginal) => {
  const orig = await importOriginal<typeof import('@/api/chats')>()
  return {
    ...orig,
    useDeleteChat: () => ({ mutate: deleteMutateMock }),
    useRenameChat: () => ({ mutate: renameChatMutateMock }),
    useSetChatPinned: () => ({ mutate: vi.fn() }),
    useSearchChats: (...args: unknown[]) => searchMock(...args as []),
  }
})

const activeRowsMock = vi.fn<() => unknown[]>(() => [])
vi.mock('@/hooks/useActiveChats', () => ({
  useActiveChats: () => activeRowsMock(),
}))

// The Active-now strip has its own tests — stub it out of this composition.
vi.mock('@/components/chat/ActiveChatsPanel', () => ({ default: () => null }))

// The open chat's places (the row menu's move, chatHistoryMove.test.tsx).
vi.mock('@/api/remoteMachines', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/remoteMachines')>(),
  useChatTargets: () => ({ data: undefined }),
}))

import ChatHistory from '@/components/chat/ChatHistory'
import { ROW_TRAIL_HOVER_REVEAL } from '@/components/ui/classes'
import type { Chat, TaskChat } from '@/api/chats'
import { useChatStore } from '@/store/chatStore'

function chat(id: string, title: string, over: Partial<Chat> = {}): Chat {
  return {
    id, user_sub: 'u', agent: 'dev', title, session_id: null,
    permission_mode: 'default', execution_path: '',
    created_at: new Date().toISOString(), updated_at: new Date().toISOString(),
    ...over,
  } as Chat
}

function taskChat(id: string, title: string, over: Partial<TaskChat> = {}): TaskChat {
  return { ...chat(id, title), run_status: 'completed', task_name: 't-nightly', ...over }
}

function renderHistory(over: Partial<Parameters<typeof ChatHistory>[0]> = {}) {
  return render(
    <ChatHistory
      chats={[chat('c1', 'Fix the tests')]}
      taskChats={taskChatsMock() as TaskChat[]}
      activeChatId={null}
      agentName="dev"
      onSelect={() => {}}
      onNew={() => {}}
      tasksMode={false}
      onTasksModeChange={() => {}}
      {...over}
    />,
  )
}

beforeEach(() => {
  searchMock.mockReturnValue({ data: null, isFetching: false })
  taskChatsMock.mockReturnValue([])
  activeRowsMock.mockReturnValue([])
  deleteMutateMock.mockReset()
  renameChatMutateMock.mockReset()
  useChatStore.setState({ byChat: {} })
})

describe('ChatHistory — Task history view', () => {
  it('chat mode: "Chat history" title, toggle flips the mode', () => {
    const onChange = vi.fn()
    renderHistory({ onTasksModeChange: onChange })
    expect(screen.getByText('Chat history')).toBeTruthy()
    expect(screen.getByText('Fix the tests')).toBeTruthy()
    fireEvent.click(screen.getByTestId('tasks-toggle'))
    expect(onChange).toHaveBeenCalledWith(true)
  })

  it('task mode: "Task history" title, task rows with run subtitle', () => {
    taskChatsMock.mockReturnValue([taskChat('task-run-1', 'nightly backup sweep')])
    renderHistory({ tasksMode: true })
    expect(screen.getByText('Task history')).toBeTruthy()
    // Chat title rides in the subtitle (task_name owns the title slot).
    expect(screen.getByText(/nightly backup sweep/)).toBeTruthy()
    expect(screen.getByText('t-nightly')).toBeTruthy()
    expect(screen.queryByText('Fix the tests')).toBeNull()
    // Tasks are fire-and-forget: no per-row options/delete menu.
    expect(screen.queryByTitle('Options')).toBeNull()
  })

  it('task rows are titled by the task name, chat title in the subtitle', () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-7', 'prompt first line', { task_name: 'Nightly report' }),
      taskChat('task-run-8', 'one-off prompt line', { task_name: undefined }),
    ])
    renderHistory({ tasksMode: true })
    // Named run: the NAME is the row title, the per-run chat title (prompt
    // first line / LLM upgrade) moves to the subtitle.
    expect(screen.getByText('Nightly report')).toBeTruthy()
    expect(screen.getByText(/prompt first line/)).toBeTruthy()
    // Run whose task row is gone (one-time cleanup): chat title stays.
    expect(screen.getByText('one-off prompt line')).toBeTruthy()
  })

  it("a run's generated title leads, the task's name under it", () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-9', '📦 Backup sweep for Monday',
        { task_name: 'Nightly report', title_generated: true }),
      taskChat('task-run-10', 'Nightly report', { task_name: 'Nightly report', title_generated: true }),
    ])
    renderHistory({ tasksMode: true })
    const lead = screen.getByText('📦 Backup sweep for Monday')
    expect(lead.closest('p')?.className).toContain('font-medium')
    expect(screen.getByText(/^Nightly report · /)).toBeTruthy()
    // A title equal to the name shows once, with no subtitle name.
    expect(screen.getAllByText(/Nightly report/)).toHaveLength(2)
  })

  it('+ New Chat stays in task mode; clicking it exits to the chat view', () => {
    const onChange = vi.fn()
    const onNew = vi.fn()
    renderHistory({ tasksMode: true, onTasksModeChange: onChange, onNew })
    fireEvent.click(screen.getByText('+ New Chat'))
    expect(onChange).toHaveBeenCalledWith(false)
    expect(onNew).toHaveBeenCalled()
  })

  it('a running task row pulses purple (run_status seed, no store slice)', () => {
    taskChatsMock.mockReturnValue([taskChat('task-run-2', 'busy task', { run_status: 'running' })])
    renderHistory({ tasksMode: true })
    // aria-label, not title — the full-title tooltip owns hover on rows.
    const row = screen.getByLabelText('Task running…')
    expect(row.className).toContain('oto-row-live-purple')
    // Plain scheduled tasks carry NO left accent — the rail is role-based.
    expect(row.className).toContain('border-l-transparent')
  })

  it('left accents are role-based, same rule as chat rows', () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-5', 'delegated lane', { origin: 'delegated' }),
      taskChat('task-run-6', 'plain schedule'),
    ])
    renderHistory({ tasksMode: true })
    // Chat titles ride in the subtitle line (task_name owns the title slot).
    const delegated = screen.getByText(/delegated lane/).closest('div.group') as HTMLElement
    const plain = screen.getByText(/plain schedule/).closest('div.group') as HTMLElement
    expect(delegated.className).toContain('border-l-accent-agent-solid')
    expect(plain.className).not.toContain('accent-agent')
    expect(plain.className).toContain('border-l-transparent')
  })

  it('day-group headers render in task mode', () => {
    taskChatsMock.mockReturnValue([taskChat('task-run-7', 'fresh run')])
    renderHistory({ tasksMode: true })
    expect(screen.getByText('Today')).toBeTruthy()
  })

  it('the toggle pulses purple while the agent has active tasks and mode is off', () => {
    activeRowsMock.mockReturnValue([
      { id: 'task-run-3', agent: 'dev', title: 'x', phase: 'streaming', sourceType: 'task' },
    ])
    renderHistory()
    expect(screen.getByTestId('tasks-toggle').className).toContain('animate-pulse')
    // Foreign-agent tasks don't pulse this agent's toggle.
    activeRowsMock.mockReturnValue([
      { id: 'task-run-4', agent: 'other', title: 'x', phase: 'streaming', sourceType: 'task' },
    ])
    renderHistory()
    const toggles = screen.getAllByTestId('tasks-toggle')
    expect(toggles[toggles.length - 1].className).not.toContain('animate-pulse')
  })

  it('task-mode search passes kind=tasks', () => {
    renderHistory({ tasksMode: true })
    expect(searchMock).toHaveBeenCalledWith('dev', '', 'tasks')
  })
})

describe('ChatHistory — task kebab + inline rename (server-flag driven)', () => {
  it('flags absent → no kebab on task rows (older-proxy cache)', () => {
    taskChatsMock.mockReturnValue([taskChat('task-run-10', 'no flags')])
    renderHistory({ tasksMode: true })
    expect(screen.queryByTitle('Options')).toBeNull()
  })

  it('flags true → kebab with Rename + Delete; false flags hide each', () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-11', 'own run', { can_rename: true, can_delete: true }),
    ])
    renderHistory({ tasksMode: true })
    fireEvent.click(screen.getByTitle('Options'))
    expect(screen.getByText('Rename')).toBeTruthy()
    expect(screen.getByText('Delete')).toBeTruthy()
  })

  it("rename on a NAME-labeled row edits that run's chat, never the task", () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-12', 'run subtitle', {
        task_name: 'Nightly report', task_id: 't-9',
        can_rename: true, can_delete: true,
      }),
    ])
    renderHistory({ tasksMode: true })
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Rename'))
    const input = screen.getByTestId('rename-input') as HTMLInputElement
    expect(input.value).toBe('Nightly report')  // prefilled from the label shown
    fireEvent.change(input, { target: { value: 'Weekly report' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(renameChatMutateMock).toHaveBeenCalledWith(
      { chatId: 'task-run-12', title: 'Weekly report' }, expect.anything())
  })

  it("rename on a generated row starts from the run's title", () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-14', '📦 Backup sweep', {
        task_name: 'Nightly report', task_id: 't-9', title_generated: true,
        can_rename: true, can_delete: true,
      }),
    ])
    renderHistory({ tasksMode: true })
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Rename'))
    expect((screen.getByTestId('rename-input') as HTMLInputElement).value).toBe('📦 Backup sweep')
  })

  it('rename on a TITLE-labeled row (definition gone) targets the run chat', () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-13', 'one-off prompt', {
        task_name: undefined, can_rename: true, can_delete: true,
      }),
    ])
    renderHistory({ tasksMode: true })
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Rename'))
    const input = screen.getByTestId('rename-input') as HTMLInputElement
    expect(input.value).toBe('one-off prompt')
    fireEvent.change(input, { target: { value: 'Named run' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(renameChatMutateMock).toHaveBeenCalledWith(
      { chatId: 'task-run-13', title: 'Named run' }, expect.anything())
  })

  it('blur CANCELS the edit — click-away must never save (mobile wipe guard)', () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-16', 'precious title', {
        task_name: undefined, can_rename: true, can_delete: true,
      }),
    ])
    renderHistory({ tasksMode: true })
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Rename'))
    const input = screen.getByTestId('rename-input') as HTMLInputElement
    fireEvent.change(input, { target: { value: 'accidental wipe' } })
    fireEvent.blur(input)
    expect(renameChatMutateMock).not.toHaveBeenCalled()
    expect(screen.queryByTestId('rename-input')).toBeNull()
    expect(screen.getByText('precious title')).toBeTruthy()
  })

  it('the ✓ save button commits exactly once (pointerdown beats blur)', () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-17', 'old name', {
        task_name: undefined, can_rename: true, can_delete: true,
      }),
    ])
    renderHistory({ tasksMode: true })
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Rename'))
    const input = screen.getByTestId('rename-input') as HTMLInputElement
    fireEvent.change(input, { target: { value: 'saved name' } })
    const save = screen.getByTestId('rename-save')
    // Real browsers fire pointerdown → blur → click; the save must land on
    // pointerdown and the follow-ups must dedupe.
    fireEvent.pointerDown(save)
    fireEvent.blur(input)
    fireEvent.click(save)
    expect(renameChatMutateMock).toHaveBeenCalledTimes(1)
    expect(renameChatMutateMock).toHaveBeenCalledWith(
      { chatId: 'task-run-17', title: 'saved name' }, expect.anything())
  })

  it('Escape cancels without committing; unchanged commit is a cancel', () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-14', 'keep me', {
        task_name: undefined, can_rename: true, can_delete: true,
      }),
    ])
    renderHistory({ tasksMode: true })
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Rename'))
    const input = screen.getByTestId('rename-input') as HTMLInputElement
    fireEvent.change(input, { target: { value: 'discarded' } })
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(renameChatMutateMock).not.toHaveBeenCalled()
    expect(screen.queryByTestId('rename-input')).toBeNull()
    // Reopen and commit UNCHANGED → also no mutation (an unchanged commit
    // would still stamp title_generated server-side).
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Rename'))
    const again = screen.getByTestId('rename-input') as HTMLInputElement
    fireEvent.keyDown(again, { key: 'Enter' })
    expect(renameChatMutateMock).not.toHaveBeenCalled()
  })

  it('task delete confirm uses run-history wording', () => {
    taskChatsMock.mockReturnValue([
      taskChat('task-run-15', 'del me', { can_rename: false, can_delete: true }),
    ])
    renderHistory({ tasksMode: true })
    fireEvent.click(screen.getByTitle('Options'))
    expect(screen.queryByText('Rename')).toBeNull()  // can_rename false
    fireEvent.click(screen.getByText('Delete'))
    expect(screen.getByText('Delete task run')).toBeTruthy()
    expect(screen.getByText(/scheduled task itself is not deleted/)).toBeTruthy()
  })

  const last = <T,>(xs: T[]): T => xs[xs.length - 1]

  it('deleting the OPEN chat leaves it for a fresh one; another row stays put', () => {
    // The server closes the open chat's terminal before its row goes, so the
    // page must not stay on (and re-resume) a chat that no longer exists.
    deleteMutateMock.mockImplementation((_id: string, opts?: { onSuccess?: () => void }) => {
      opts?.onSuccess?.()
    })
    const onNew = vi.fn()
    renderHistory({ activeChatId: 'c1', onNew })
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Delete'))
    personClick(last(screen.getAllByText('Delete')))
    expect(deleteMutateMock).toHaveBeenCalledWith('c1', expect.anything())
    expect(onNew).toHaveBeenCalledTimes(1)

    onNew.mockClear()
    deleteMutateMock.mockClear()
    renderHistory({ activeChatId: 'other', onNew })
    fireEvent.click(last(screen.getAllByTitle('Options')))
    fireEvent.click(last(screen.getAllByText('Delete')))
    personClick(last(screen.getAllByText('Delete')))
    expect(deleteMutateMock).toHaveBeenCalledWith('c1', expect.anything())
    expect(onNew).not.toHaveBeenCalled()
  })

  it('chat rows without flags keep their historical kebab', () => {
    renderHistory()  // chat c1, no can_* fields → owner defaults
    fireEvent.click(screen.getByTitle('Options'))
    expect(screen.getByText('Rename')).toBeTruthy()
    expect(screen.getByText('Delete')).toBeTruthy()
  })
})

describe('ChatHistory — the focus around the row menu', () => {
  it("a confirm opened from the row's menu gives the focus back to the menu's button", () => {
    renderHistory()
    const kebab = screen.getByTitle('Options')
    fireEvent.click(kebab)
    fireEvent.click(screen.getByText('Delete'))
    expect(screen.getByRole('alertdialog')).toBeTruthy()
    pressEscape()
    expect(screen.queryByRole('alertdialog')).toBeNull()
    expect(document.activeElement).toBe(kebab)
    expect(deleteMutateMock).not.toHaveBeenCalled()
  })
})

describe("ChatHistory — the row's options button", () => {
  // jsdom computes no Tailwind, so the classes are the contract (their CSS is
  // compiled in rowTrailHoverReveal.test.ts): display: none (`hidden`) would
  // drop the button from the Tab order, a zero-width clipped wrapper keeps it
  // there and gives the title the row, only where the device can hover.
  const tokens = (el: HTMLElement) => el.className.split(/\s+/).filter(Boolean)

  it('stays in the Tab order and takes no width until the row is hovered or focused', () => {
    renderHistory()
    const wrapper = screen.getByTestId('chat-row-menu')
    expect(tokens(wrapper).filter((t) => t === 'hidden' || t.endsWith(':hidden'))).toEqual([])
    expect(tokens(wrapper)).toEqual(['relative', ...ROW_TRAIL_HOVER_REVEAL.split(' ')])
    const kebab = screen.getByTitle('Options')
    expect(kebab.tagName).toBe('BUTTON')
    expect(kebab.getAttribute('tabindex')).toBeNull()
    expect(wrapper.contains(kebab)).toBe(true)
    // The title's column is the one that grows: the wrapper never claims a share.
    expect(screen.getByText('Fix the tests').closest('.min-w-0.flex-1')).toBeTruthy()
  })

  it('collapses by the hover gate, never by width: a touch tablet keeps it in sight', () => {
    renderHistory()
    const collapse = tokens(screen.getByTestId('chat-row-menu')).filter((t) => t.endsWith(':w-0'))
    expect(collapse).toEqual(['[@media(hover:hover)]:w-0'])
    expect(tokens(screen.getByTestId('chat-row-menu')).some((t) => t.startsWith('md:'))).toBe(false)
  })

  it("the open chat's row shows its button always", () => {
    renderHistory({ activeChatId: 'c1' })
    expect(tokens(screen.getByTestId('chat-row-menu'))).toEqual(['relative'])
  })

  it('the full-title header shows where the device cannot hover, at any width', () => {
    renderHistory()
    fireEvent.click(screen.getByTitle('Options'))
    const header = screen.getAllByText('Fix the tests').find((el) => el.className.includes('break-words'))
    expect(header?.className).toContain('[@media(hover:hover)]:hidden')
    expect(header?.className).not.toContain('md:hidden')
  })

  it('an open menu pins the wrapper at its full width', () => {
    renderHistory()
    fireEvent.click(screen.getByTitle('Options'))
    expect(tokens(screen.getByTestId('chat-row-menu'))).toEqual(['relative'])
  })
})

describe('ChatHistory — delete failure surfacing', () => {
  function confirmDeleteFirstRow() {
    fireEvent.click(screen.getByTitle('Options'))
    fireEvent.click(screen.getByText('Delete'))
    // Menu is closed now — the only remaining Delete button is the confirm.
    personClick(screen.getByText('Delete'))
  }

  it('a failed delete shows the backend error inline', () => {
    deleteMutateMock.mockImplementation((_id: string, opts?: { onError?: (e: Error) => void }) => {
      opts?.onError?.(new Error('Could not delete the chat'))
    })
    renderHistory()
    confirmDeleteFirstRow()
    expect(deleteMutateMock).toHaveBeenCalledWith('c1', expect.anything())
    expect(screen.getByText('Could not delete the chat')).toBeTruthy()
    // Dismissable.
    fireEvent.click(screen.getByLabelText('Dismiss'))
    expect(screen.queryByText('Could not delete the chat')).toBeNull()
  })

  it('a successful delete shows nothing', () => {
    renderHistory()
    confirmDeleteFirstRow()
    expect(deleteMutateMock).toHaveBeenCalled()
    expect(screen.queryByLabelText('Dismiss')).toBeNull()
  })
})

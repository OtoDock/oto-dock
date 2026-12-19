// The prompt dialog's password field (PromptDialog `secret`), its note, and a
// question nobody needs any more: a password is asked in a real password
// field on every machine (dots, no copy, nothing read aloud), with no help of
// the browser's, and a question asked again can say why from the start. A
// prompt whose signal ends closes with no answer.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PromptDialog } from '@/components/ui/AlertDialog'
import { useDialogs, type Dialogs } from '@/components/ui/dialogs'
import { renderWithDialogs } from '../dialogsHarness'

afterEach(() => vi.unstubAllGlobals())

describe('a password asked by the prompt', () => {
  const ask = () => {
    const onSubmit = vi.fn()
    render(<PromptDialog title="This PDF has a password." label="Password" secret confirmLabel="Open"
      onSubmit={onSubmit} onCancel={() => {}} />)
    return { onSubmit, field: screen.getByLabelText('Password') }
  }

  it.each([['a computer', false, true], ['a touch screen', true, true], ['a browser with no style for it', false, false]])('is a password field on %s', (_n, coarse, masks) => {
    vi.stubGlobal('matchMedia', (q: string) => ({ matches: coarse && q.includes('coarse'), media: q, addEventListener() {}, removeEventListener() {} }))
    vi.stubGlobal('CSS', { supports: () => masks })
    const { field, onSubmit } = ask()
    expect(field).toHaveAttribute('type', 'password')
    expect(field.className).not.toContain('text-security')
    expect(field).toHaveAttribute('autocomplete', 'new-password')
    expect(field).toHaveAttribute('spellcheck', 'false')
    expect(field).toHaveAttribute('autocapitalize', 'off')
    expect(field).toHaveAttribute('autocorrect', 'off')
    fireEvent.change(field, { target: { value: 's3cret' } })
    fireEvent.click(screen.getByRole('button', { name: 'Open' }))
    expect(onSubmit).toHaveBeenCalledWith('s3cret')
    cleanup()
  })

  it('asks the browser for nothing special where nothing is secret', () => {
    render(<PromptDialog title="Rename" label="Name" confirmLabel="Save" onSubmit={() => {}} onCancel={() => {}} />)
    const field = screen.getByLabelText('Name')
    for (const a of ['autocomplete', 'autocapitalize', 'autocorrect', 'spellcheck']) expect(field).not.toHaveAttribute(a)
    expect(field).not.toHaveAttribute('type', 'password')
    cleanup()
  })

  it('says why it asks again, from the start', () => {
    render(<PromptDialog title="This PDF has a password." label="Password" secret note="That password is not right."
      onSubmit={() => {}} onCancel={() => {}} />)
    expect(screen.getByRole('alert')).toHaveTextContent('That password is not right.')
    expect(screen.getByLabelText('Password')).toHaveAttribute('aria-describedby')
  })

  it('stays a plain field for a name', () => {
    render(<PromptDialog title="Rename" label="Name" onSubmit={() => {}} onCancel={() => {}} />)
    expect(screen.getByLabelText('Name')).not.toHaveAttribute('type', 'password')
    expect(screen.getByRole('alert')).toBeEmptyDOMElement()
  })
})

describe('a prompt with a signal', () => {
  function Asker({ onAnswer, ask }: { onAnswer: (v: unknown) => void; ask: (d: Dialogs) => Promise<unknown> }) {
    const dialogs = useDialogs()
    return <button onClick={async () => onAnswer(await ask(dialogs))}>Ask</button>
  }

  it('closes with no answer when nobody needs it any more, and is not asked when that is so already', async () => {
    const answers: unknown[] = []
    const leave = new AbortController()
    renderWithDialogs(<Asker onAnswer={(v) => answers.push(v)} ask={(d) => d.prompt({ title: 'This PDF has a password.', label: 'Password', secret: true, signal: leave.signal })} />)
    fireEvent.click(screen.getByText('Ask'))
    const field = await screen.findByLabelText('Password')
    fireEvent.change(field, { target: { value: 'typed' } })
    await act(async () => { leave.abort() })
    expect(answers).toEqual([null])
    expect(screen.queryByLabelText('Password')).toBeNull()
    expect(screen.queryByRole('dialog')).toBeNull()
    fireEvent.click(screen.getByText('Ask'))
    await waitFor(() => expect(answers).toEqual([null, null]))
    expect(screen.queryByLabelText('Password')).toBeNull()
  })

  it('that was answered ends once, whatever its signal does later', async () => {
    const answers: unknown[] = []
    const leave = new AbortController()
    renderWithDialogs(<Asker onAnswer={(v) => answers.push(v)} ask={(d) => d.prompt({ title: 'Rename', label: 'Name', defaultValue: 'plan', signal: leave.signal })} />)
    fireEvent.click(screen.getByText('Ask'))
    fireEvent.submit((await screen.findByLabelText('Name')).closest('form')!)
    await waitFor(() => expect(answers).toEqual(['plan']))
    await act(async () => { leave.abort() })
    expect(answers).toEqual(['plan'])
  })
})

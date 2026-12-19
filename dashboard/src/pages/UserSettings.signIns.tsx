import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { MY_SIGN_INS_KEY, type SignIn, type SignInList } from '../api/auth'
import { userSettingsPath } from '../components/settings/sections'
import Button from '../components/ui/Button'
import { Badge, CheckboxRow } from '../components/ui/SettingsControls'
import { CARD } from '../components/ui/classes'
import { useDialogs } from '../components/ui/dialogs'
import { useFlag } from '../hooks/useFlag'
import { ApiError, apiJson, toastError } from '../lib/http/apiJson'
import { formatRelativeTime } from '../lib/format'

/** A sign-in used within these minutes reads "Active now": its row is written
 *  at most every five minutes. */
const ACTIVE_MS = 5 * 60_000

function lastUsed(row: SignIn): string {
  return Date.now() - new Date(row.last_used_at).getTime() < ACTIVE_MS
    ? 'Active now'
    : `Last used ${formatRelativeTime(row.last_used_at)}`
}

/** The rows of a list of sign-ins: the device, its last use, "This device"
 *  on the one the page runs in, and "Sign out" on each other row. */
const mySignIns = () => apiJson<SignInList>('/v1/users/me/sign-ins', {}, 'Could not load where you are signed in')

const signOutMySignIn = (id: string) =>
  apiJson(`/v1/users/me/sign-ins/${encodeURIComponent(id)}/sign-out`, { method: 'POST' }, 'Sign out failed')

const signOutMyOthers = () =>
  apiJson('/v1/users/me/sign-out-others', { method: 'POST' }, 'Sign out everywhere else failed')

export function SignInRows({ rows, onSignOut, busy }: {
  rows: SignIn[]
  onSignOut: (row: SignIn) => void
  busy: boolean
}) {
  return (
    <ul className="divide-y divide-subtle" data-testid="sign-in-rows">
      {rows.map(row => (
        <li key={row.id} className="flex items-center justify-between gap-3 py-2">
          <div className="min-w-0">
            <div className="text-sm text-primary truncate">{row.device}</div>
            <div className="text-xs text-tertiary">{lastUsed(row)}</div>
          </div>
          {row.current
            ? <Badge>This device</Badge>
            : <Button variant="secondary" size="xs" disabled={busy} onClick={() => onSignOut(row)}>Sign out</Button>}
        </li>
      ))}
    </ul>
  )
}

/** Where the person is signed in, with a sign-out on each other device and
 *  one for every other device at once. Every person sees it, a single
 *  sign-on person too: their sign-ins here are OtoDock's own. */
export function MySignInsCard() {
  const qc = useQueryClient()
  const dialogs = useDialogs()
  const remoteMachinesAvailable = useFlag('remote_machines_available')
  const list = useQuery({ queryKey: MY_SIGN_INS_KEY, queryFn: mySignIns, refetchInterval: 60_000 })
  const refresh = () => qc.invalidateQueries({ queryKey: MY_SIGN_INS_KEY })
  const one = useMutation({
    mutationFn: (row: SignIn) => signOutMySignIn(row.id),
    onSuccess: refresh,
    onError: (e: unknown) => {
      if (e instanceof ApiError && e.status === 404) refresh()
      toastError(e instanceof ApiError && e.status === 404 ? 'Already signed out' : 'The device was not signed out')(e)
    },
  })
  const others = useMutation({
    mutationFn: signOutMyOthers,
    onSuccess: refresh,
    onError: toastError('The other devices were not signed out'),
  })

  async function signOutOthers() {
    if (await dialogs.confirm({
      title: 'Sign out everywhere else?',
      body: 'Every other browser and app signed in to your account is signed out. '
        + 'Your API keys, your computers and your running chats keep working.',
      confirmLabel: 'Sign out',
      tone: 'danger',
    })) others.mutate()
  }

  const rows = list.data?.sign_ins ?? []
  return (
    <div className={`${CARD} p-4 mb-4`} data-testid="my-sign-ins">
      <h3 className="text-sm font-semibold text-primary mb-2">Where you are signed in</h3>
      {list.isError && <div className="text-sm text-status-danger-fg mb-2">{(list.error as Error).message}</div>}
      <SignInRows rows={rows} onSignOut={row => one.mutate(row)} busy={one.isPending || others.isPending} />
      {/* Always offered: a sign-in the list has not seen used yet is ended too. */}
      <Button variant="secondary" size="sm" className="mt-3" disabled={others.isPending} onClick={signOutOthers}>
        Sign out everywhere else
      </Button>
      <p className="text-xs text-tertiary mt-3">
        {remoteMachinesAvailable
          ? <>Signing out does not remove your computers or your API keys. You remove them
            in <Link className="underline" to={userSettingsPath('remote-machines')}>Remote Machines</Link> and
            in <Link className="underline" to={userSettingsPath('integrations')}>Integrations</Link>.</>
          : <>Signing out does not remove your API keys. You remove them
            in <Link className="underline" to={userSettingsPath('integrations')}>Integrations</Link>.</>}
      </p>
    </div>
  )
}

/** The box under a password form: a "no" ends nothing, a "yes" signs the
 *  other browsers and apps out (every one, on the emailed reset page). */
export function SignOutOthersBox({ checked, onChange, label }: {
  checked: boolean
  onChange: (v: boolean) => void
  label: string
}) {
  return (
    <CheckboxRow checked={checked} onChange={onChange} label={label}
      description={'Tick this if someone else may know your password. Without it, every browser '
        + 'and app that is signed in now stays signed in.'} />
  )
}

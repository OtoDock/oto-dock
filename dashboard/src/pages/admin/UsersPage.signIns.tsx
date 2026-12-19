import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { signInsOfKey, type SignIn, type SignInList } from '../../api/auth'
import { CheckboxRow } from '../../components/ui/SettingsControls'
import { useDialogs } from '../../components/ui/dialogs'
import { ApiError, apiJson, toastError } from '../../lib/http/apiJson'
import { SignInRows } from '../UserSettings.signIns'

const signInsOf = (sub: string) =>
  apiJson<SignInList>(`/v1/admin/users/${encodeURIComponent(sub)}/sign-ins`, {}, 'Could not load where the user is signed in')

const signOutSignInOf = (sub: string, id: string) =>
  apiJson(`/v1/admin/users/${encodeURIComponent(sub)}/sign-ins/${encodeURIComponent(id)}/sign-out`,
    { method: 'POST' }, 'Sign out failed')

/** Where a person is signed in, read by an admin, with "Sign out" on each
 *  row. The owner's list is the owner's own: an admin who is not the owner
 *  does not get it. A sign-in the list has not seen used is not in it, so an
 *  empty list says only that none is listed. */
export function PersonSignIns({ sub, name }: { sub: string; name: string }) {
  const qc = useQueryClient()
  const dialogs = useDialogs()
  const key = signInsOfKey(sub)
  const list = useQuery({ queryKey: key, queryFn: () => signInsOf(sub) })
  const refresh = () => qc.invalidateQueries({ queryKey: key })
  const one = useMutation({
    mutationFn: (row: SignIn) => signOutSignInOf(sub, row.id),
    onSuccess: refresh,
    onError: (e: unknown) => {
      if (e instanceof ApiError && e.status === 404) refresh()
      toastError(e instanceof ApiError && e.status === 404 ? 'Already signed out' : 'The device was not signed out')(e)
    },
  })

  async function signOut(row: SignIn) {
    if (await dialogs.confirm({
      title: `Sign ${name} out of ${row.device}?`,
      body: 'Only this browser or app is signed out.',
      confirmLabel: 'Sign out',
    })) one.mutate(row)
  }

  const rows = list.data?.sign_ins ?? []
  return (
    <div data-testid="person-sign-ins">
      <label className="text-xs text-secondary block mb-1">Where the user is signed in</label>
      {list.isError && <div className="text-xs text-status-danger-fg">{(list.error as Error).message}</div>}
      {list.isSuccess && rows.length === 0
        ? <p className="text-xs text-tertiary">No browser or app is listed.</p>
        : <SignInRows rows={rows} onSignOut={signOut} busy={one.isPending} />}
    </div>
  )
}

/** The box in the admin's reset dialog: what it ends is the admin's choice
 *  there, read when the dialog closes. */
export function ResetSignOutBox({ onChange }: { onChange: (v: boolean) => void }) {
  const [checked, setChecked] = useState(false)
  return (
    <CheckboxRow checked={checked} label="Also sign the user out of every browser and app"
      description="Without this, the user stays signed in. Every browser and app asks them for the temporary password and a new one."
      onChange={v => { setChecked(v); onChange(v) }} />
  )
}

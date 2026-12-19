import { useAuth } from '../contexts/AuthContext'
import type { User } from '../api/auth'

type Flags = NonNullable<User['feature_flags']>
export type FlagName = keyof Flags
type FlagValue<K extends FlagName> = NonNullable<Flags[K]>

/** The shipped OTODOCK_MAX_FILE_MB. RECOVER_BIN_MAX_MB follows it unless set,
 *  and /auth/me carries both numbers the server uses. */
const SHIPPED_FILE_LIMIT_BYTES = 2048 * 1024 * 1024

/** What a flag reads as when /auth/me does not carry it (an older proxy, a
 *  user snapshot not loaded yet). The switches fail OPEN: a missing flag
 *  never hides a feature the server did not turn off; the size caps fall
 *  back to the shipped file limit until the server's numbers arrive. */
export const FLAG_DEFAULTS: { [K in FlagName]-?: FlagValue<K> } = {
  allow_user_paired_machines: true,
  remote_machines_available: true,
  interactive_terminal_enabled: true,
  upload_max_bytes: SHIPPED_FILE_LIMIT_BYTES,
  recover_bin_max_bytes: SHIPPED_FILE_LIMIT_BYTES,
  store_review_enabled: true,
  store_review_days: 90,
}

export function flagValue<K extends FlagName>(user: User | null | undefined, name: K): FlagValue<K> {
  return (user?.feature_flags?.[name] ?? FLAG_DEFAULTS[name]) as FlagValue<K>
}

/** One feature flag of the signed-in user, or its default. */
export function useFlag<K extends FlagName>(name: K): FlagValue<K> {
  const { user } = useAuth()
  return flagValue(user, name)
}

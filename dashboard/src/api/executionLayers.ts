/**
 * Execution Layer Subscription & Model management API hooks.
 *
 * Admin: platform subscriptions + models + pool status + user auth toggle.
 * User:  personal subscriptions + platform availability.
 */

import { useQuery, useMutation, useQueryClient, useIsFetching, useIsMutating } from '@tanstack/react-query'
import { apiFetch } from './auth'
import type { EngineDescriptor } from './engineDescriptor'
import { ENGINE_SUBSCRIPTION_STATUS, type EngineSubscriptionStatus } from '../lib/status/engineSubscription'
import { apiJson, withMessage } from '../lib/http/apiJson'
import { detailSentence } from '../lib/http/serverSentence'

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

/** One rate-limit window of an OAuth account as the vendor reports it. */
export interface SubscriptionWindow {
  pct: number             // 0..100 (above 100 when the vendor says so)
  resets_at: string | null
}

/** The vendor's own reading of an OAuth account's usage windows (Claude and
 *  ChatGPT both cap a subscription with a rolling session window and a
 *  rolling weekly one; Claude adds per-model weekly windows). Present on
 *  OAuth rows while the platform reads it; null until the first sample. */
export interface SubscriptionWindows {
  five_hour: SubscriptionWindow | null
  seven_day: SubscriptionWindow | null
  scoped: Array<SubscriptionWindow & { key: string; label: string; active: boolean }>
  reached: string         // '' | 'five_hour' | 'seven_day' | 'scoped:<key>'
  plan: string
  observed_at: string
  source: string
}

export interface Subscription {
  id: string
  layer: string
  provider: string
  auth_type: string       // 'oauth' | 'api_key' | 'local_endpoint' | 'relay' (hosted OtoDock relay)
  owner_sub: string       // the connector ('' = owner-less platform infra, e.g. the relay)
  use_personal: boolean   // owner may use it for their own (user-scoped) work
  contribute_platform: boolean  // feeds the platform/agent pool (admin-only to enable)
  is_mine?: boolean       // set on pool/list responses: owner_sub === caller.sub
  label: string
  oauth_email: string
  active_sessions: number
  status: EngineSubscriptionStatus
  created_at: string
  updated_at: string
  // Absent on non-OAuth rows and while the platform setting is off.
  windows?: SubscriptionWindows | null
  // The login grant's end (ISO 8601 UTC) on an OAuth row; null when the
  // platform does not know it (absence never means "ending"). Absent on
  // every other row.
  login_expires_at?: string | null
  // What runs on the account now, as this list may show it: the person's own
  // sessions in User Settings, the pool's in Admin.
  live?: AccountLive
}

/** The sessions working on an account now, and how many run each model,
 *  most first (a session with no model is counted, not named). */
export interface AccountLive {
  sessions: number
  per_model: { name: string; sessions: number }[]
}

/** What a list polls while it is open, by account id. */
export type AccountsLive = Record<string, { live: AccountLive | null; windows?: SubscriptionWindows | null }>

/** Where a list of accounts stands: a change of the person's still saving,
 *  the list being read, and a read to ask for when the list opens (it shows
 *  the pool's order as it is now). */
export function useListReading(list: 'own' | 'pool') {
  const qc = useQueryClient()
  const key = list === 'pool' ? 'admin-execution-layers' : 'user-execution-layers'
  const saving = useIsMutating({ mutationKey: ENGINE_ACCOUNT }) > 0
  const reading = useIsFetching({ queryKey: [key] }) > 0
  return {
    pending: saving || reading,
    reread: () => {
      void qc.invalidateQueries({ queryKey: [key] })
      void qc.invalidateQueries({ queryKey: ['accounts-live', list] })
    },
  }
}

/** The live numbers of a list's accounts, polled every 15 seconds while the
 *  list is open and no change of the person's is saving. Never the order: the
 *  list keeps its own. */
export function useAccountsLive(list: 'own' | 'pool', open: boolean, paused: boolean) {
  return useQuery({
    queryKey: ['accounts-live', list],
    queryFn: async (): Promise<AccountsLive> => {
      const path = list === 'pool' ? '/v1/admin/execution-layers/live' : '/v1/users/me/execution-layers/live'
      const data = await apiJson<{ accounts?: AccountsLive }>(path).catch(withMessage('Could not load the accounts'))
      return data.accounts ?? {}
    },
    enabled: open,
    refetchInterval: open && !paused ? 15_000 : false,
  })
}

// ---------------------------------------------------------------------------
// A login that ends soon
// ---------------------------------------------------------------------------

/** The window a login that ends soon is shown in: the first notice's, the
 *  proxy's `LOGIN_ENDING_WINDOW_MS` (a proxy test binds the two). Outside it
 *  the row shows nothing. */
export const LOGIN_ENDING_WINDOW_HOURS = 72

const HOUR_MS = 3_600_000

/** When an active OAuth row's login ends, in words, inside the window only:
 *  'in 3 days', 'in 5 hours', 'in 1 hour', 'within the hour', or 'now' once
 *  the instant passed while the row is still active. Null for a row that is
 *  not active, an unknown end (only OAuth rows carry one), or an end further
 *  away. Rounded half up, as the proxy's notice
 *  (`subscription_health.ends_in`). Timed by this device's clock. */
export function loginEndsIn(sub: Subscription, now: number = Date.now()): string | null {
  if (sub.status !== ENGINE_SUBSCRIPTION_STATUS.ACTIVE || !sub.login_expires_at) return null
  const end = Date.parse(sub.login_expires_at)
  if (Number.isNaN(end)) return null
  const remaining = end - now
  if (remaining > LOGIN_ENDING_WINDOW_HOURS * HOUR_MS) return null
  if (remaining <= 0) return 'now'
  const hours = remaining / HOUR_MS
  const rounded = Math.floor(hours + 0.5)
  if (rounded >= 48) return `in ${Math.floor(hours / 24 + 0.5)} days`
  if (rounded >= 1) return `in ${rounded} ${rounded === 1 ? 'hour' : 'hours'}`
  return 'within the hour'
}

/** The row's chip for a `loginEndsIn` answer. */
export function loginEndingChip(when: string): string {
  return when === 'now' ? 'Login ending' : `Login ends ${when}`
}

/** A row's identity when it is an email, else '': a Claude identity without
 *  an email is the account's UUID, which is never shown. */
export function accountEmail(identity: string | null | undefined): string {
  const value = (identity || '').trim()
  return value.includes('@') ? value : ''
}

/** An account's name as the notices give it: "Claude Max (name@example.com)"
 *  when the label and the email both exist and differ, else whichever exists.
 *  An identity without an @ is the account's UUID and is never shown. The
 *  proxy's `subscription_health.account_name` keeps the same rule. */
export function accountName(sub: Pick<Subscription, 'label' | 'oauth_email'>, fallback = ''): string {
  const label = (sub.label || '').trim()
  const email = accountEmail(sub.oauth_email)
  if (label && email && email.toLowerCase() !== label.toLowerCase()) return `${label} (${email})`
  return label || email || fallback
}

export interface LayerModel {
  id: number
  layer: string
  provider: string
  model_id: string
  display_name: string
  is_builtin: number
  enabled: number
  context_window: number
  pricing_input: number
  pricing_output: number
  pricing_cache_write: number
  pricing_cache_read: number
  supports_reasoning: number
  supports_xhigh: number
  // Capability tier (1 = frontier … 4 = fast; null = untiered) and the
  // one-line "good at". Builtins carry the platform's; admins tag custom
  // rows. Optional: absent on an older proxy.
  tier?: number | null
  good_at?: string
  created_at: string
  updated_at: string
}

export interface PoolStats {
  total: number
  active: number
  total_sessions: number
  available: number
}

export interface ExecutionLayerInfo {
  name: string
  display_name: string
  // The engine's descriptor — the card reads its vendor, auth types, login
  // flow, pricing policy from here (lib/engines.ts), never from `name`.
  capabilities: EngineDescriptor
  subscriptions: {
    platform: Subscription[]
    user_count: number
  }
  models: LayerModel[]
  pool_stats: PoolStats
}

export interface UserLayerInfo {
  name: string
  display_name: string
  // The engine's descriptor rides with the row (as on the admin tab), so the
  // user card reads the vendor, the account label, the auth types and the
  // login flow from it instead of comparing the engine id.
  capabilities: EngineDescriptor
  user_subscriptions: Subscription[]
  platform_available: boolean
  allow_platform_auth: boolean
  // Server-computed "can this user run this engine" (own sub OR borrowable
  // platform credential) — the single predicate behind the chat page's
  // engine/model filtering and the cross-engine switch options. Optional:
  // absent on stale caches from an older proxy → treat as true (no filtering).
  can_run?: boolean
}

// ---------------------------------------------------------------------------
// Admin hooks
// ---------------------------------------------------------------------------

// Every subscription / model / engine mutation refreshes all three readers:
// the admin tab, the user's own engines, AND the public execution-layers
// query the chat and agent-settings model pickers read. That last one is
// cached for five minutes (useExecutionLayers), so a mutation that only
// touched the admin key left a newly discovered model invisible until a
// full reload.
const ENGINE_QUERY_KEYS = ['admin-execution-layers', 'user-execution-layers', 'execution-layers', 'accounts-live'] as const

/** The mutations that change an account row (connect, add, a tick, remove):
 *  what a list of accounts waits for before it orders itself again. */
const ENGINE_ACCOUNT = ['engine-account']

function invalidateEngineQueries(qc: ReturnType<typeof useQueryClient>) {
  return Promise.all(ENGINE_QUERY_KEYS.map((key) => qc.invalidateQueries({ queryKey: [key] })))
}

/** One self-hosted OpenAI-compatible endpoint, listed once across the engines
 *  that can use it. `engines` holds the per-engine subscription row (absent =
 *  not enabled for that engine). */
export interface LocalEndpointGroup {
  group: string
  provider: string
  endpoint_url: string
  label: string
  has_api_key: boolean
  engines: Record<string, { id: string; status: EngineSubscriptionStatus; active_sessions: number; is_mine: boolean }>
}

interface AdminEnginesPayload {
  layers: ExecutionLayerInfo[]
  local_endpoints: LocalEndpointGroup[]
}

const fetchAdminEngines = async (): Promise<AdminEnginesPayload> => {
  const data = await apiJson<Partial<AdminEnginesPayload>>('/v1/admin/execution-layers')
    .catch(withMessage('Could not load the AI engines'))
  return { layers: data.layers ?? [], local_endpoints: data.local_endpoints ?? [] }
}

export const useAdminExecutionLayers = () =>
  useQuery({
    queryKey: ['admin-execution-layers'],
    queryFn: fetchAdminEngines,
    select: (d) => d.layers,
  })

export const useAdminLocalEndpoints = () =>
  useQuery({
    queryKey: ['admin-execution-layers'],
    queryFn: fetchAdminEngines,
    select: (d) => d.local_endpoints,
  })

export function useAddLocalEndpoint() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (body: {
      provider: string
      label?: string
      endpoint_url: string
      api_key?: string
      layers: string[]
    }) => {
      return apiJson<LocalEndpointGroup>('/v1/admin/execution-layers/local-endpoints', {
        method: 'POST',
        body: JSON.stringify(body),
      }, 'Could not add the local server')
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

export function useSetLocalEndpointEngine() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ group, layer, enabled }: { group: string; layer: string; enabled: boolean }) => {
      return apiJson<LocalEndpointGroup>(`/v1/admin/execution-layers/local-endpoints/${encodeURIComponent(group)}`, {
        method: 'PUT',
        body: JSON.stringify({ layer, enabled }),
      }, 'Could not update the local server')
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

export function useDeleteLocalEndpoint() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ group, force }: { group: string; force?: boolean }) => {
      const qs = force ? '?force=true' : ''
      const res = await apiFetch(`/v1/admin/execution-layers/local-endpoints/${encodeURIComponent(group)}${qs}`, {
        method: 'DELETE',
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw Object.assign(new Error(detailSentence(err.detail) || 'Could not remove the local server'), { status: res.status })
      }
      return res.json()
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

export function useAddSubscription() {
  const qc = useQueryClient()
  return useMutation({
    mutationKey: ENGINE_ACCOUNT,
    mutationFn: async ({
      layer,
      ...body
    }: {
      layer: string
      provider: string
      auth_type: string
      label?: string
      api_key?: string
      endpoint_url?: string
      use_personal?: boolean
      contribute_platform?: boolean
    }) => {
      return apiJson(`/v1/admin/execution-layers/${layer}/subscriptions`, {
        method: 'POST',
        body: JSON.stringify(body),
      }, 'Failed to add subscription')
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

export function useUpdateSubscription() {
  const qc = useQueryClient()
  return useMutation({
    mutationKey: ENGINE_ACCOUNT,
    mutationFn: async ({
      layer,
      id,
      ...body
    }: {
      layer: string
      id: string
      label?: string
      status?: EngineSubscriptionStatus
      use_personal?: boolean
      contribute_platform?: boolean
    }) => {
      return apiJson(`/v1/admin/execution-layers/${layer}/subscriptions/${id}`, {
        method: 'PUT',
        body: JSON.stringify(body),
      }).catch(withMessage('Failed to update subscription'))
    },
    // Optimistic: reflect the toggle instantly in both lists (User Settings
    // and the admin tab read their own keys), then reconcile; a tick shows its
    // saved state where the card is, at once.
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ['user-execution-layers'] })
      await qc.cancelQueries({ queryKey: ['admin-execution-layers'] })
      const prev = qc.getQueryData(['user-execution-layers'])
      const prevAdmin = qc.getQueryData(['admin-execution-layers'])
      qc.setQueryData<UserLayerInfo[]>(['user-execution-layers'], (old) =>
        Array.isArray(old)
          ? old.map((l) => ({
              ...l,
              user_subscriptions: (l.user_subscriptions ?? []).map((s) =>
                s.id === vars.id ? { ...s, ...vars } : s),
            }))
          : old)
      qc.setQueryData<AdminEnginesPayload>(['admin-execution-layers'], (old) =>
        old && Array.isArray(old.layers)
          ? {
              ...old,
              layers: old.layers.map((l) => ({
                ...l,
                subscriptions: {
                  ...l.subscriptions,
                  platform: (l.subscriptions?.platform ?? []).map((s) => (s.id === vars.id ? { ...s, ...vars } : s)),
                },
              })),
            }
          : old)
      return { prev, prevAdmin }
    },
    onError: (_e, _vars, ctx) => {
      if (ctx?.prev !== undefined) qc.setQueryData(['user-execution-layers'], ctx.prev)
      if (ctx?.prevAdmin !== undefined) qc.setQueryData(['admin-execution-layers'], ctx.prevAdmin)
    },
    onSettled: () => invalidateEngineQueries(qc),
  })
}

/** Owner-scoped update (any role, own subscriptions only) — User Settings'
 *  per-account toggles. `contribute_platform` is still rejected server-side
 *  for non-admins; the admin tab keeps using useUpdateSubscription. */
export function useUserUpdateSubscription() {
  const qc = useQueryClient()
  return useMutation({
    mutationKey: ENGINE_ACCOUNT,
    mutationFn: async ({
      layer,
      id,
      ...body
    }: {
      layer: string
      id: string
      label?: string
      use_personal?: boolean
      contribute_platform?: boolean
    }) => {
      return apiJson(`/v1/users/me/execution-layers/${layer}/subscriptions/${id}`, {
        method: 'PUT',
        body: JSON.stringify(body),
      }).catch(withMessage('Failed to update subscription'))
    },
    // Same optimistic pattern as useUpdateSubscription — reflect the toggle
    // instantly in the user-scope query User Settings renders from.
    onMutate: async (vars) => {
      await qc.cancelQueries({ queryKey: ['user-execution-layers'] })
      const prev = qc.getQueryData(['user-execution-layers'])
      qc.setQueryData<UserLayerInfo[]>(['user-execution-layers'], (old) =>
        Array.isArray(old)
          ? old.map((l) => ({
              ...l,
              user_subscriptions: (l.user_subscriptions ?? []).map((s) =>
                s.id === vars.id ? { ...s, ...vars } : s),
            }))
          : old)
      return { prev }
    },
    onError: (_e, _vars, ctx) => {
      if (ctx?.prev !== undefined) qc.setQueryData(['user-execution-layers'], ctx.prev)
    },
    onSettled: () => invalidateEngineQueries(qc),
  })
}

export function useDeleteSubscription() {
  const qc = useQueryClient()
  return useMutation({
    mutationKey: ENGINE_ACCOUNT,
    // `force` deletes past live sessions: the server re-homes them onto the
    // remaining subscriptions. A stale counter alone never blocks — the
    // server reconciles it against the live bindings first.
    mutationFn: async ({ layer, id, force }: { layer: string; id: string; force?: boolean }) => {
      const qs = force ? '?force=true' : ''
      const res = await apiFetch(`/v1/admin/execution-layers/${layer}/subscriptions/${id}${qs}`, {
        method: 'DELETE',
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw Object.assign(new Error(detailSentence(err.detail) || 'Failed to delete subscription'), { status: res.status })
      }
      return res.json()
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

// ---------------------------------------------------------------------------
// Admin: Models
// ---------------------------------------------------------------------------

export function useAddModel() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({
      layer,
      ...body
    }: {
      layer: string
      model_id: string
      display_name: string
      provider?: string
      context_window?: number
      pricing_input?: number
      pricing_output?: number
      pricing_cache_write?: number
      pricing_cache_read?: number
      supports_reasoning?: boolean
      supports_xhigh?: boolean
    }) => {
      return apiJson(`/v1/admin/execution-layers/${layer}/models`, {
        method: 'POST',
        body: JSON.stringify(body),
      }, 'Failed to add model')
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

export function useUpdateModel() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({
      layer,
      id,
      ...body
    }: {
      layer: string
      id: number
      enabled?: boolean
      context_window?: number
      pricing_input?: number
      pricing_output?: number
      pricing_cache_write?: number
      pricing_cache_read?: number
      supports_reasoning?: boolean
      supports_xhigh?: boolean
      // `tier: null` clears the tier; custom rows only (a builtin's tier
      // comes with the platform and the server refuses the edit).
      tier?: number | null
      good_at?: string
    }) => {
      return apiJson(`/v1/admin/execution-layers/${layer}/models/${id}`, {
        method: 'PUT',
        body: JSON.stringify(body),
      }).catch(withMessage('Failed to update model'))
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

export function useDeleteModel() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ layer, id }: { layer: string; id: number }) => {
      return apiJson(`/v1/admin/execution-layers/${layer}/models/${id}`, {
        method: 'DELETE',
      }, 'Failed to delete model')
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

// ---------------------------------------------------------------------------
// Admin: Discover models
// ---------------------------------------------------------------------------

export interface DiscoveredModel {
  model_id: string
  display_name: string
}

export function useDiscoverModels() {
  return useMutation({
    mutationFn: async ({
      layer,
      subscriptionId,
    }: {
      layer: string
      subscriptionId: string
    }): Promise<{ models: DiscoveredModel[]; provider: string }> => {
      return apiJson<{ models: DiscoveredModel[]; provider: string }>(`/v1/admin/execution-layers/${layer}/discover-models`, {
        method: 'POST',
        body: JSON.stringify({ subscription_id: subscriptionId }),
      }, 'Failed to discover models')
    },
  })
}

export function useBulkAddModels() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({
      layer,
      models,
      provider,
      layers,
    }: {
      layer: string
      models: { model_id: string; display_name: string }[]
      provider: string
      layers?: string[]
    }) => {
      return apiJson(`/v1/admin/execution-layers/${layer}/models/bulk`, {
        method: 'POST',
        body: JSON.stringify({ models, provider, ...(layers?.length ? { layers } : {}) }),
      }, 'Failed to add models')
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

// ---------------------------------------------------------------------------
// Admin: User platform auth
// ---------------------------------------------------------------------------

export function useSetPlatformAuth() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ userSub, allowed }: { userSub: string; allowed: boolean }) => {
      return apiJson(`/v1/admin/users/${userSub}/platform-auth`, {
        method: 'PUT',
        body: JSON.stringify({ allowed }),
      }).catch(withMessage('Could not change the Platform API access.'))
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: ['admin-users'] }),
  })
}

// ---------------------------------------------------------------------------
// Claude OAuth flow
// ---------------------------------------------------------------------------

export function useStartClaudeOAuth() {
  return useMutation({
    mutationFn: async ({ layer, ownerType }: { layer: string; ownerType: 'platform' | 'user' }) => {
      return apiJson<{ url: string; state: string }>('/v1/oauth/claude/start', {
        method: 'POST',
        body: JSON.stringify({ layer, owner_type: ownerType }),
      }, 'Failed to start OAuth')
    },
  })
}

/** What a code paste did: `created` is false when the login matched an
 * account already connected (its tokens were refreshed, nothing added);
 * `previous_status` is that row's status before the refresh. */
export interface ClaudeExchangeResult {
  subscription: Subscription
  subscription_type: string
  rate_limit_tier: string
  created: boolean
  previous_status: string | null
}

/** A refused exchange. The state was consumed by the attempt, so the forms
 * start a fresh flow before offering another try; a 403 (another user's
 * state) is not retried. */
export class ClaudeExchangeError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.name = 'ClaudeExchangeError'
    this.status = status
  }
}

export function useExchangeClaudeOAuth() {
  const qc = useQueryClient()
  return useMutation({
    mutationKey: ENGINE_ACCOUNT,
    mutationFn: async ({ code, state, layer, label }: { code: string; state: string; layer: string; label?: string }): Promise<ClaudeExchangeResult> => {
      const res = await apiFetch('/v1/oauth/claude/exchange', {
        method: 'POST',
        body: JSON.stringify({ code, state, layer, label }),
      })
      if (!res.ok) {
        const err = await res.json().catch(() => ({}))
        throw new ClaudeExchangeError(res.status, detailSentence(err.detail) || 'Failed to exchange OAuth code')
      }
      return res.json()
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

/** The sentence both connect forms show above the code box: the popup's
 * session decides which account is connected. */
export const CLAUDE_SECOND_ACCOUNT_HINT =
  'The popup signs you in on platform.claude.com. To add a second account, sign out of your Claude account there first. ' +
  'You can also use a private window.'

/** How to add a second account: the popup's platform.claude.com session
 *  decides which account a login connects. */
const SECOND_ACCOUNT_ADVICE =
  'To add a different account, sign out of platform.claude.com in this browser first. ' +
  'You can also use a private window. Then start again.'

/** The message when a sign-in matched an account that is already
 *  connected, naming its e-mail when the row has one (a ChatGPT row names
 *  its account by an id, which is never shown): a Claude paste's with how
 *  to add a different account (also the admin Setup form's, which is how
 *  an admin refreshes a login that ends soon), a ChatGPT sign-in's
 *  (`advice` false) without, since that advice is Claude's alone. */
export function alreadyConnectedMessage(email: string, advice = true): string {
  return (
    (email ? `${email} is already connected. ` : 'This account is already connected. ') +
    'Its login was refreshed. No new account was added.' +
    (advice ? ` ${SECOND_ACCOUNT_ADVICE}` : '')
  )
}

/** What a Reconnect's sign-in did when it landed on another row than the one
 *  clicked: another account was added (`added`) or an account already
 *  connected was renewed, and the clicked one was not. Null when the clicked
 *  row is the one the sign-in renewed. Settings' Reconnect says it, for a
 *  Claude paste and for a ChatGPT sign-in alike. */
export function reconnectNotice(reconnect: Subscription | null, sub: Subscription | undefined, added: boolean): string | null {
  if (!reconnect || !sub || sub.id === reconnect.id) return null
  const who = accountEmail(sub.oauth_email) || 'a different account'
  if (reconnect.status === ENGINE_SUBSCRIPTION_STATUS.ACTIVE) {
    const clicked = accountName(reconnect, 'the account you chose')
    const when = loginEndsIn(reconnect)
    return (
      (added
        ? `You signed in as ${who}, so a new subscription was added. `
        : `You signed in as ${who}. That account is already connected, and its login was refreshed. `) +
      (when === 'now'
        ? `The login of “${clicked}” is ending now. `
        : when
          ? `The login of “${clicked}” still ends ${when}. `
          : `The login of “${clicked}” was not refreshed. `) +
      'To refresh it, press Reconnect again and sign in as that account.'
    )
  }
  const dead = accountName(reconnect, 'the expired account')
  return (
    (added
      ? `You signed in as ${who}, so a new subscription was added. `
      : `You signed in as ${who}, which is already connected. `) +
    `“${dead}” is still expired. Reconnect that exact account to revive it, or remove it.`
  )
}

// ---------------------------------------------------------------------------
// OpenAI OAuth flow (server-side codex login)
// ---------------------------------------------------------------------------

/** Whose account a sign-in is stored for: the account the agents share, or
 *  the person's own (the start's `owner_type`). */
export const SIGN_IN_OWNER = { PLATFORM: 'platform', USER: 'user' } as const
export type SignInOwner = (typeof SIGN_IN_OWNER)[keyof typeof SIGN_IN_OWNER]

/** A device-code sign-in's state as the status poll answers it. */
export const DEVICE_LOGIN = { PENDING: 'pending', COMPLETED: 'completed', FAILED: 'failed' } as const
export type DeviceLoginState = (typeof DEVICE_LOGIN)[keyof typeof DEVICE_LOGIN]

export function useStartOpenAIOAuth() {
  return useMutation({
    mutationFn: async ({ layer, ownerType }: { layer: string; ownerType: SignInOwner }) => {
      return apiJson<{ url: string; user_code: string; login_id: string }>('/v1/oauth/openai/start', {
        method: 'POST',
        body: JSON.stringify({ layer, owner_type: ownerType }),
      }, 'Failed to start OpenAI login')
    },
  })
}

export function useOpenAIOAuthStatus() {
  return useMutation({
    mutationFn: async ({ loginId }: { loginId: string }) => {
      return apiJson<{ status: DeviceLoginState; message?: string }>(`/v1/oauth/openai/status?login_id=${encodeURIComponent(loginId)}`, {}, 'Status check failed')
    },
  })
}

/** What a ChatGPT sign-in's finish stored: `created` is false when it
 *  renewed an account already connected. */
export interface OpenAIFinish {
  subscription: Subscription
  created: boolean
}

export function useFinishOpenAIOAuth() {
  const qc = useQueryClient()
  return useMutation({
    mutationKey: ENGINE_ACCOUNT,
    mutationFn: async ({ loginId, layer, label }: { loginId: string; layer: string; label?: string }) => {
      return apiJson<OpenAIFinish>('/v1/oauth/openai/finish', {
        method: 'POST',
        body: JSON.stringify({ login_id: loginId, layer, label }),
      }, 'Failed to finish OpenAI login')
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

// ---------------------------------------------------------------------------
// User hooks
// ---------------------------------------------------------------------------

export const useUserExecutionLayers = () =>
  useQuery({
    queryKey: ['user-execution-layers'],
    queryFn: async (): Promise<UserLayerInfo[]> => {
      const data = await apiJson<{ layers?: UserLayerInfo[] }>('/v1/users/me/execution-layers')
        .catch(withMessage('Could not load the AI engines'))
      return data.layers ?? []
    },
  })

/** A user's own API key on one of the two CLI engines (the server accepts
 *  api_key only there). The user card sends `contribute_platform: false`
 *  explicitly so an admin's personal key never defaults into the agent pool. */
export function useUserAddSubscription() {
  const qc = useQueryClient()
  return useMutation({
    mutationKey: ENGINE_ACCOUNT,
    mutationFn: async ({
      layer,
      ...body
    }: {
      layer: string
      provider: string
      auth_type: string
      label?: string
      api_key?: string
      contribute_platform?: boolean
    }) => {
      return apiJson(`/v1/users/me/execution-layers/${layer}/subscriptions`, {
        method: 'POST',
        body: JSON.stringify(body),
      }, 'Failed to add the API key')
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

export function useUserDeleteSubscription() {
  const qc = useQueryClient()
  return useMutation({
    mutationKey: ENGINE_ACCOUNT,
    mutationFn: async ({ layer, id }: { layer: string; id: string }) => {
      return apiJson(`/v1/users/me/execution-layers/${layer}/subscriptions/${id}`, {
        method: 'DELETE',
      }).catch(withMessage('Failed to delete subscription'))
    },
    onSuccess: () => invalidateEngineQueries(qc),
  })
}

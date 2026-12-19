/**
 * Vendor webhook subscriptions.
 *
 * CRUD over the new `webhook_subscriptions` table. Subscriptions are the
 * vendor-side state for receiving Slack/GitHub/Linear/MS-Graph/Zoom
 * events. Triggers reference them via `subscription_id` + `event_filter`.
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { apiFetch } from './auth'
import { apiJson } from '../lib/http/apiJson'
import type { WebhookSubscriptionStatus } from '../lib/status/webhookSubscription'
import { detailSentence } from '../lib/http/serverSentence'

export interface WebhookSubscription {
  id: string
  scope: 'user' | 'service'
  owner: string
  agent: string | null
  mcp_name: string
  provider_id: string
  account_label: string
  vendor_target: string
  /** The manifest's `target_kinds` key the row registered as; '' = the
   * default kind (every row made before kinds existed). */
  target_kind?: string
  vendor_subscription_id: string | null
  selected_events: string[]
  selected_subevents: Record<string, string[]>
  status: WebhookSubscriptionStatus
  last_error: string | null
  last_event_at: string | null
  event_count: number
  expires_at: string | null
  created_by: string
  /** Display name of the creator: a service row may have been made by a
   * co-manager rather than the bound account's owner. */
  created_by_name?: string
  created_at: string
  updated_at: string
  /** 'vendor' = the vendor calls this install directly; 'relay' = events
   * arrive via the OtoDock relay (hosted delivery, no console steps). */
  delivery_mode: 'vendor' | 'relay'
  /** Whether the row's MCP is installed and on: 'removed' is a row left
   * from before its MCP's uninstall deleted them, 'off' an MCP an admin
   * switched off (its rows stay and receive nothing). An older proxy
   * sends none. */
  mcp_state?: 'on' | 'off' | 'removed'
}

const MCP_STATE_NOTES: Partial<Record<NonNullable<WebhookSubscription['mcp_state']>, { note: string; why: string }>> = {
  removed: { note: 'Its MCP was removed', why: 'It receives no events. Delete it, or install the MCP again.' },
  off: { note: 'Its MCP is turned off', why: 'It receives no events until an admin turns the MCP on again.' },
}

/** The mark of a subscription that receives nothing because of its MCP,
 * with the sentence that says why; null when it receives. */
export function mcpStateMark(state: WebhookSubscription['mcp_state']): { note: string; why: string } | null {
  return (state && MCP_STATE_NOTES[state]) || null
}

/** The mark as one line under a list (a phone's closed list cuts the
 * option short), undefined when the subscription receives. */
export function mcpStateSentence(state: WebhookSubscription['mcp_state']): string | undefined {
  const mark = mcpStateMark(state)
  return mark ? `${mark.note}. ${mark.why}` : undefined
}

/** A subscription as a choice in a list (a trigger's subscription). */
export function subscriptionOptionLabel(s: WebhookSubscription): string {
  const label = `${s.provider_id}/${s.vendor_target} · ${s.selected_events.join(', ') || '—'}`
  const mark = mcpStateMark(s.mcp_state)
  return mark ? `${label} (${mark.note})` : label
}

/** A refused subscription request, with the HTTP status and the parsed
 * `detail` so callers can act on it (409 exists / linked_triggers, 400
 * missing_scopes) instead of parsing a message. */
export class SubscriptionRequestError extends Error {
  status: number
  detail: Record<string, unknown> | string
  constructor(status: number, detail: Record<string, unknown> | string, message: string) {
    super(message)
    this.name = 'SubscriptionRequestError'
    this.status = status
    this.detail = detail
  }
}

async function throwSubscriptionError(res: Response): Promise<never> {
  const text = await res.text()
  let detail: Record<string, unknown> | string = text || res.statusText
  try {
    const parsed = JSON.parse(text)
    detail = parsed.detail ?? parsed
  } catch {
    // Not JSON — keep the raw text.
  }
  const message = detailSentence(detail) || (typeof detail === 'string' ? detail : JSON.stringify(detail))
  throw new SubscriptionRequestError(res.status, detail, message)
}

/** The triggers a 409 `linked_triggers` refusal listed, or []. */
export function linkedTriggersOf(
  err: unknown,
): Array<{ id: string; name: string; scope: string }> {
  if (!(err instanceof SubscriptionRequestError) || err.status !== 409) return []
  const d = err.detail
  if (typeof d === 'string' || d.error !== 'linked_triggers') return []
  return Array.isArray(d.triggers)
    ? (d.triggers as Array<{ id: string; name: string; scope: string }>)
    : []
}

export interface WebhookEventCatalogEntry {
  key: string
  label: string
  description?: string
  required_scopes?: string[]
  subevents?: string[]
  default_selected?: boolean
  /** 'bot' events reach the company bot install (admin/service-account). */
  delivery?: 'user' | 'bot'
  admin_only?: boolean
  /** MS-Graph-style resource pairing: this event applies when the chosen
   * static-list vendor target contains this substring (case-insensitive).
   * The subscribe modal filters + auto-selects events by it. */
  resource_contains?: string
}

/** One way to register (GitHub: one repository, or every repository in an
 * organization). Its fields replace the flat spec's while it is chosen. */
export interface VendorTargetKind {
  key: string
  label: string
  placeholder?: string
  validation_regex?: string
  help_text?: string
  required_scopes?: string[]
}

export interface VendorTargetSpec {
  kind: 'free_text' | 'remote_list' | 'static_list'
  label: string
  placeholder?: string
  validation_regex?: string
  help_text?: string
  static_options?: Array<{ value: string; label: string }>
  // remote_list details are server-side; the dashboard fetches via
  // `/v1/mcps/{name}/webhook-vendor-targets` when kind='remote_list'.
  /** Absent or a single entry: the flat fields above are the whole story. */
  target_kinds?: VendorTargetKind[]
}

export interface WebhookEventCatalogResponse {
  provider_id: string
  event_catalog: WebhookEventCatalogEntry[]
  vendor_target_spec: VendorTargetSpec
  /** DASHBOARD_PUBLIC_URL — base for manual-mode webhook URLs ('' = unset). */
  webhook_base: string
  /** EFFECTIVE mode for the queried account: relay (hosted, zero console
   * steps) / auto / manual. */
  registration: {
    mode: 'relay' | 'auto' | 'manual' | 'app'
    manual_instructions_url?: string
  }
  per_subscription_secret: boolean
  /** Prefill for the vendor-target input (slack: the account's team_id). */
  vendor_target_prefill?: string
  /** What the asked account subscribes to: `installation` for a GitHub App
   * account (lib/kinds/oauthApp.ts), else ''. */
  target_kind?: string
  /** The asked account's recorded scopes; null when they cannot be known
   * (a token, a GitHub App installation, no account asked). */
  granted_scopes?: string[] | null
  /** Each scope a service asks for, with that service's label. */
  scope_services?: Record<string, string>
}

export interface CreateSubscriptionRequest {
  scope: 'user' | 'service'
  mcp_name: string
  account_label: string
  vendor_target: string
  selected_events: string[]
  selected_subevents?: Record<string, string[]>
  agent?: string // required for scope='service'
  /** A `target_kinds` key; sent only when the manifest declares kinds. */
  vendor_target_kind?: string
}

export interface SubscriptionFilters {
  scope?: 'user' | 'service'
  agent?: string
  mcp_name?: string
  provider_id?: string
  account_label?: string
}

export const useSubscriptions = (filters: SubscriptionFilters = {}) =>
  useQuery({
    queryKey: [
      'subscriptions',
      filters.scope,
      filters.agent,
      filters.mcp_name,
      filters.provider_id,
      filters.account_label,
    ],
    queryFn: async (): Promise<WebhookSubscription[]> => {
      const qs = new URLSearchParams()
      if (filters.scope) qs.set('scope', filters.scope)
      if (filters.agent) qs.set('agent', filters.agent)
      if (filters.mcp_name) qs.set('mcp_name', filters.mcp_name)
      if (filters.provider_id) qs.set('provider_id', filters.provider_id)
      if (filters.account_label !== undefined)
        qs.set('account_label', filters.account_label)
      const url = `/v1/subscriptions${qs.toString() ? `?${qs}` : ''}`
      const data = await apiJson<{ subscriptions?: WebhookSubscription[] }>(url, {},
        'Could not load the subscriptions')
      return data.subscriptions ?? []
    },
    refetchInterval: 30_000,
  })

export const useCreateSubscription = () => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (req: CreateSubscriptionRequest) => {
      const res = await apiFetch('/v1/subscriptions', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(req),
      })
      if (!res.ok) await throwSubscriptionError(res)
      return res.json() as Promise<WebhookSubscription>
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['subscriptions'] })
    },
  })
}

export const useDeleteSubscription = () => {
  const qc = useQueryClient()
  return useMutation({
    // Without `force` the server answers 409 while triggers still fire from
    // the subscription (linkedTriggersOf reads them); with it the triggers
    // are left without a source.
    mutationFn: async ({
      id,
      force = false,
    }: {
      id: string
      force?: boolean
    }): Promise<{ deleted: boolean; vendor_detached?: boolean }> => {
      const res = await apiFetch(
        `/v1/subscriptions/${id}${force ? '?force=true' : ''}`,
        { method: 'DELETE' },
      )
      if (!res.ok) await throwSubscriptionError(res)
      // vendor_detached=false: the row is gone, the vendor still holds the
      // registration (an older proxy omits the key).
      return res.json()
    },
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['subscriptions'] })
    },
  })
}

/**
 * Fetch the MCP's webhook event catalog + vendor_target_spec.
 *
 * Used by the Subscribe-to-events modal to render the event checkboxes
 * and the vendor-target input (free_text / static_list dropdowns; remote_list
 * picker is deferred until the matching list endpoint lands).
 */
/** Every cached event catalog of one MCP (each account, scope and agent):
 * what an account holds or reaches changes its picker and its scope line,
 * so a connect, an install, a Refresh or a binding change re-reads them. */
export const eventCatalogKey = (mcpName: string) => [EVENT_CATALOG_QUERY, mcpName]
const EVENT_CATALOG_QUERY = 'webhook-event-catalog'

export const useWebhookEventCatalog = (
  mcpName: string | undefined,
  opts: {
    accountLabel?: string
    scope?: 'user' | 'service'
    agent?: string | null
  } = {},
) =>
  useQuery({
    queryKey: [
      EVENT_CATALOG_QUERY,
      mcpName,
      opts.accountLabel,
      opts.scope,
      opts.agent,
    ],
    queryFn: async (): Promise<WebhookEventCatalogResponse> => {
      const qs = new URLSearchParams()
      if (opts.accountLabel) qs.set('account_label', opts.accountLabel)
      if (opts.scope) qs.set('scope', opts.scope)
      if (opts.agent) qs.set('agent', opts.agent)
      return apiJson<WebhookEventCatalogResponse>(
        `/v1/mcps/${encodeURIComponent(mcpName!)}/webhook-event-catalog` +
          (qs.toString() ? `?${qs}` : ''),
        {},
        'Could not load the events',
      )
    },
    enabled: !!mcpName,
    staleTime: 5 * 60_000,
  })

/** Reveal a manual-mode subscription's per-subscription signing secret. */
export const fetchSigningSecret = async (id: string): Promise<string> => {
  const data = await apiJson<{ signing_secret?: string }>(`/v1/subscriptions/${id}/signing-secret`, {},
    'Could not read the signing secret')
  return data.signing_secret ?? ''
}

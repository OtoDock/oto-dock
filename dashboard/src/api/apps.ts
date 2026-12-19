import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { apiFetch } from './auth'
import type { AgentRole, ActionFloor, EffectiveRole } from '../lib/permissions'
import type { SiteKind } from '../lib/placement'
import { appKind, type AppKindName } from '../lib/kinds/app'
import type { DeployState } from '../lib/status/appDeploy'
import type { AppServerState } from '../lib/status/appServer'
import { RUN_STATUS } from '../lib/status/run'
import { isRecord } from '../lib/json/guards'
import { pacedWaitMs, sendPaced } from '../lib/sendPaced'
import { withMessage, apiJson, apiOk, apiResponse, raiseApiError } from '../lib/http/apiJson'

/** One page-filled property: a plain value, a file the page names (`file`),
 *  or the one list of named operations a tool button may send. */
export interface AppArgProp {
  type?: string
  description?: string
  enum?: unknown[]
  file?: 'read' | 'write'
  /** An operation's name in a list (its `op`). */
  const?: string
  maxItems?: number
  /** A list's operations: each names its `op` and its other fields, one of which may name a file. */
  items?: { oneOf?: { properties?: Record<string, AppArgProp> }[] }
}

export interface AppArgsSchema {
  properties?: Record<string, AppArgProp>
  required?: string[]
}

export interface AppAction {
  id: string
  label: string
  type: 'fire_task' | 'send_prompt' | 'mcp_tool' | 'data_feed' | 'platform'
  /** platform only: the catalog method the page may call (otodock.platform). */
  method?: string
  task_id?: string
  task_name?: string
  prompt?: string
  mcp?: string
  tool?: string
  fixed_args?: Record<string, unknown>
  args_schema?: AppArgsSchema
  /** mcp_tool only: whether the target MCP is currently assigned+enabled. */
  mcp_available?: boolean
  /** setup.status only: the tools the page sees the standing of without
   *  needing them. Nothing switches them on or asks for them. */
  mcps?: string[]
  /** The name a person reads for each of `mcps`. Absent on an older proxy. */
  mcp_labels?: Record<string, string>
  /** data_feed only: the read-only platform feed the page may subscribe to
      (otodock.feed) — answered by the host page, viewer-scoped. */
  feed?: string
  /** The role a viewer needs for this action; absent = every viewer. */
  min_role?: ActionFloor
  /** fire_task only: the checks (by name) the press attaches to the run. */
  checks?: string[]
  /** send_prompt only: the button always starts a new chat with the agent. */
  new_chat?: boolean
  /** send_prompt only: the argument that carries an item's key; the press
   *  goes to the chat that item is linked to. */
  chat_of?: string
}

/** A prompt button's press, as the frame hands it to the page that delivers it. */
export interface AppPromptAction {
  id: string
  label: string
  prompt: string
  new_chat?: boolean
  chat_of?: string
}

/** The manifest's other blocks as the
 * approval card renders them; each is absent or empty until declared. */
export interface AppHandlers {
  on_schedule?: Record<string, { cron: string }>
  on_trigger?: string[]
  on_event?: Record<string, string[]>
}
export interface AppExportEntry { description: string; min_role?: ActionFloor }
export interface AppExports {
  methods?: Record<string, AppExportEntry>
  snapshots?: Record<string, AppExportEntry>
  events?: Record<string, AppExportEntry>
}
export interface AppBinding { name: string; agent: string; app: string }
export interface AppRequires { mcps?: string[]; providers?: string[] }
/** Steps: the handlers that run a script where the agent's
 * sessions run; `sha256` is the content the approval signs. */
export interface AppStep { run: string; timeout?: number; sha256?: string }
export type AppSteps = Record<string, AppStep>
/** Where the steps would run, in the card's words. */
export interface AppStepTarget { kind: SiteKind; name?: string }
export interface AppRequiresStatus {
  /** `label`: the name a person reads for the tool; absent on an older proxy. */
  mcps: { name: string; label?: string; assigned: boolean }[]
  /** `account` and `identity` (whose account the buttons run with: the
   * agent's for a shared app, the owner's for a personal one) since 1.7;
   * absent on an older proxy. */
  providers: { provider: string; mcp: string; connected: boolean; account?: string; identity?: 'you' | 'the owner' | 'the agent' | '' }[]
}

/** Secrets (since 1.7): a declared secret is a NAME a person sets
 * a value for after the deploy — never the agent, never a value in the
 * manifest. `sends_to` says the platform adds it to the app's calls to
 * that egress host (the server never sees it); `env` says the server reads
 * it itself; neither means the platform alone uses it. `set` says whether
 * a value is stored; `declared: false` marks a stored name the manifest no
 * longer declares. Never carries a value. */
export interface AppSecret {
  name: string
  required: boolean
  description?: string
  sends_to?: { host: string; header: string; prefix?: string }
  env?: boolean
  set?: boolean
  declared?: boolean
  /** Declared by the live release alone: the row holds another release's manifest. */
  live_only?: boolean
  set_by?: string
  updated_at?: string
}

/** What the live release's own app.json lacks: it cannot be read
 * (`live_damaged`), or today's rules leave entries of it out (`live_dropped`).
 * Absent on an older proxy. */
export interface LiveCopyState {
  live_damaged?: boolean
  live_dropped?: string[]
}

/** Inbound hooks (since 1.7): a public route a vendor's signed
 * events wake a handler through — the scheme, the declared secret it is
 * verified with and the handler; `header` / `prefix` for `hmac_sha256`,
 * `id_header` for `hmac_sha256` and `bearer`. */
export interface AppInboundHook {
  verify: 'stripe' | 'github' | 'hmac_sha256' | 'bearer'
  secret: string
  handler: string
  header?: string
  prefix?: string
  id_header?: string
}

export interface PinnedApp {
  id: string
  slug: string
  title: string
  /** What the app is for, one line from its app.json ('' until its next deploy). */
  description?: string
  scope: 'shared' | 'personal'
  /** Where the pin lives: the standing apps strip, or a chat/project Dock. */
  pin_scope?: 'standing' | 'chat' | 'project'
  /** The row's own agent: set on every row (a placed row's frame and cards
   * subscribe to it, never the panel's host; a project Dock pin may come
   * from another agent). */
  agent?: string
  position: number
  rel_path: string
  updated_at: string
  actions: AppAction[]
  actions_sig: string
  actions_approved: boolean
  approval_stale: boolean
  can_approve: boolean
  can_manage: boolean
  /** Whether this viewer sets, changes and removes the app's keys: an admin,
   * a personal app's owner, a manager of a shared one's agent. An editor
   * reads their state only. Absent on an older proxy (`can_manage` then). */
  can_set_secrets?: boolean
  /** This viewer parked the shared app off their own strip (per-user hide —
   * the row still returns so the hidden affordance can restore it). */
  hidden_for_me: boolean
  /** Another user's personal app this viewer holds a share on:
   * never managed, hidden through the share. */
  granted?: boolean
  /** The viewer's own share on this row (`GET /v1/apps/{id}` only, for the
   * page's hide), when a person share admits them. */
  share_id?: string
  /** An app of another agent placed here by a share: the kind
   * of share, where it comes from, the agent it sits in for this viewer,
   * the role the share gives them, and whether they may remove it from
   * this agent. A placed row is never managed here. */
  placement?: {
    kind: 'person' | 'agent' | 'department'
    share_id: string
    from_agent: string
    from_agent_name: string
    agent: string
    role_cap: AgentRole
    shared_by: string
    shared_by_name: string
    can_remove: boolean
    /** The viewer's own share of the app beside a team's row: theirs to
     *  remove, the app staying through the team's placement. */
    own_share_id?: string | null
  }
  /** The role this viewer's action floors are judged against. */
  viewer_role?: EffectiveRole
  /** The release viewers are served (0 = the working file, not deployed yet). */
  release?: number
  /** A previous release exists to roll back to. */
  has_previous_release?: boolean
  /** A single html file, or a folder with a client and maybe a server
   * (the facts per kind in lib/kinds/app.ts). */
  kind?: AppKindName
  /** The tree hash the client document is addressed by (folder apps). */
  release_sha?: string
  /** The preview copy's hash, for the owner or an editor who may open it. */
  preview_sha?: string
  has_server?: boolean
  /** idle | pending (a release waiting for approval) — lib/status/appDeploy.ts. */
  deploy_state?: DeployState
  pending_release?: number
  /** The release that waits has a server entry (the approval card judges it, not the live one). */
  pending_has_server?: boolean
  /** A deploy is running right now (the row lock is held). */
  deploying?: boolean
  /** The server's state (lib/status/appServer.ts; the supervisor's words). */
  server?: AppServerState
  server_error?: string
  /** The manifest's other blocks, for the approval card's words; `create`
   *  lists the folders the platform makes once the manifest is approved. */
  files?: { read: string[]; write: string[]; create?: string[] }
  egress?: string[]
  handlers?: AppHandlers
  exports?: AppExports
  bindings?: AppBinding[]
  /** The names of the bindings read inside the app's own department (the
   * member of its department installed from the template the binding
   * names), beside the declaration, never inside it. */
  bindings_follow?: string[]
  /** Each binding's name with the agent it reaches there (a catalog
   * app's install preview), beside the declaration, never inside it. */
  bindings_reach?: Record<string, string>
  requires?: AppRequires
  requires_status?: AppRequiresStatus
  /** The server's "nothing to approve": no actions and no block. Absent on
   * an older proxy, where the actions alone decide. */
  manifest_empty?: boolean
  /** Steps (since 1.7): the scripts, where they run, whether a
   * live external link reaches the app, and whether only a manager may
   * approve (a shared app whose scripts receive the agent's accounts). */
  steps?: AppSteps
  step_target?: AppStepTarget
  has_live_link?: boolean
  steps_need_manager?: boolean
  /** An approved shared app whose scripts get the agent's accounts only once
   *  a manager approves it: the approval was not a manager's. Absent on an
   *  older proxy. */
  steps_wait?: boolean
  /** Secrets (since 1.7): the declared names with whether each
   * is set — the card's Secrets group. Absent on an older proxy. */
  secrets?: AppSecret[]
  /** Inbound hooks (since 1.7): the public routes a vendor may
   * call, by hook name. Absent on an older proxy. */
  inbound?: Record<string, AppInboundHook>
  /** External links (since 1.7): what a link may do — the hosts
   * the host page may open in a new tab, the app's API paths whose calls
   * from a link need a bot check, and the session cookie's lifetime. Every
   * key present with its default; absent on an older proxy. */
  external?: AppExternal
  /** services/apps/app_follow.py: the app this copy came from, the release
   * it stands at, whether this viewer may take the source's releases, and
   * the update the card offers. Only for whoever may manage the row; absent
   * on an older proxy. */
  follows?: AppFollows
}

export interface PendingPrompt {
  name: string
  old: string
  new: string
  kept?: string
}

export interface AppFollows {
  /** A copy of a community catalog app: `agent` is '', `agent_name` the
   *  catalog's, `release` 0, and `version` the catalog's version it stands
   *  at ('' once changed here); the offer names a version, never a release. */
  catalog?: boolean
  agent: string
  agent_name: string
  slug: string
  release: number
  version?: string
  exists: boolean
  /** This app's release an update from the source cut and holds for approval (0 when none). */
  held_release?: number
  /** Who approved the source's buttons, and when (ISO; '' for an approval
   *  from before 2.1). Present only while that approval stands. */
  approved_by_name?: string
  approved_at?: string
  /** The prompts the waiting release writes when it goes live: each task's
   *  name, its prompt now and the one it gets, and `kept`, the sentence, when
   *  it keeps its own (a person changed it since the press, or this viewer
   *  may not change that task). */
  pending_prompts?: PendingPrompt[]
  can_take: boolean
  /** The release offered (a catalog copy's: 0, with its `version`); in
   *  `asked`, `path` is where it is unpacked, `base_path` where the release
   *  this copy stands at is, when it was kept, and `ask` the request for the
   *  agent, as the platform writes it. */
  update: { release: number; version?: string; mode: 'update' | 'merge' | 'asked'; path?: string; base_release?: number; base_path?: string; ask?: string } | null
}

/** What outside people reach: the routes of the app's server a link's
 * visitor may call and the keys of its state document a link's page reads. */
export interface AppReach {
  routes: string[]
  state: string[]
  /** A link's visitors may be shown the media the app holds. */
  media?: boolean
}

export interface AppExternal {
  /** The manifest's list (the waiting one while a release waits); null when it has none. */
  reach?: AppReach | null
  links: string[]
  challenge: string[]
  session_days: number
  /** Every release waits for a manager of the agent: the app reads a workspace folder and is open to outside people. */
  manager_approves?: boolean
  /** The server's word on a new link: the release that serves opens something to outside people. */
  outside_open?: boolean
  /** Why it opens nothing, "" while it opens something. */
  outside_shut?: AppOutsideShut
  /** The folders the app's own media were copied from; absent when it holds none. */
  media_from?: string[]
  /** The record of its media cannot be read. */
  media_damaged?: boolean
  /** How many copies its media hold, and their bytes (0 when the record cannot be read). */
  media_count?: number
  media_size?: number
  /** The viewer may remove all of its media (a manager, an admin, a personal app's owner). */
  may_clear_media?: boolean
}

/** Why an app's release that serves opens nothing to outside people. */
export type AppOutsideShut = '' | 'nolist' | 'closed' | 'rolled_back' | 'record'

/** The ten-minute viewer claim a folder app's page sends with its own API
 * calls; minted for a person at the keyboard, posted into the frame. */
/** The viewer claim a folder app's page sends with its own calls. `preview`
 * (an approver looking at the working copy) names the preview copy's own
 * server, so the copy's page talks to the copy's data. */
export async function mintViewerToken(appId: string, opts: { preview?: boolean } = {}): Promise<{ token: string; exp: number; ttl: number }> {
  return apiJson<{ token: string; exp: number; ttl: number }>(`/v1/apps/${appId}/viewer-token${opts.preview ? '?preview=1' : ''}`, { method: 'POST' }, 'Could not sign you in to the app')
}

/** The last lines of an app server's log (owner, editors, managers). */
export async function fetchAppLogs(appId: string, tail = 200): Promise<{ log: string; server: AppServerState; error: string; retry_after: number }> {
  return apiJson<{ log: string; server: AppServerState; error: string; retry_after: number }>(`/v1/apps/${appId}/logs?tail=${tail}`, {}, 'logs unavailable')
}

/** A folder app's deploy state: the live and pending releases and what the
 * pending one changes. */
/** Why a waiting release takes an app's secrets to a program no person
 *  approved with them (the proxy's `releases.SECRETS_*`). */
export const SECRETS_REASON = {
  SERVER: 'server',
  GIVEN: 'given',
  PROGRAM: 'program',
  DECLARED: 'declared',
} as const
export type SecretsReason = (typeof SECRETS_REASON)[keyof typeof SECRETS_REASON]

export interface DeployStatus extends LiveCopyState {
  deploy_state: DeployState
  release: number
  pending_release: number
  manifest_approved: boolean
  deploy_requires_approval: boolean
  deploying: boolean
  server: AppServerState
  error: string
  retry_after: number
  changes?: { added: string[]; removed: string[]; changed: string[] }
  /** Secrets: each declared name with whether it is set, and why
   * the release waits when a required one is not ("X is not set"); empty
   * when nothing waits. Absent on an older proxy. */
  secrets?: AppSecret[]
  waiting?: string
  /** The pending release's own app.json turns the per-app approval switch
   * off: a deploy never lowers it, the person's approval of that release
   * does. Absent on an older proxy. */
  lowers_approval?: boolean
  /** The pending release has a server and the live one has none, so it
   * waits for a person whatever else changed. Absent on an older proxy. */
  adds_server?: boolean
  /** The files of the app's own program the pending release changes, for an
   * app that holds secrets: it waits for a person whatever the switch says.
   * Absent when none changed, and on an older proxy. */
  server_changed?: string[]
  /** The pending release brings the app's secrets to a changed program or a
   * new server: a manager of the agent approves it, the owner a personal
   * app's. Absent otherwise, and on an older proxy. */
  brings_secrets?: boolean
  /** Why it does (`SECRETS_REASON`): it brings a server, gives secrets to an
   * app whose live release holds none, changes the program, or changes how
   * the secrets reach it. Absent with `brings_secrets`, and on an older proxy. */
  secrets_reason?: SecretsReason
  /** The waiting copy's tree hash: the card's click sends it back, so a copy
   * that took the same number since is refused. Absent on an older proxy. */
  pending_sha?: string
  /** The copy that sent this waiting release back to its source. */
  sent_back?: { agent: string; agent_name: string }
}

export const useDeployStatus = (appId: string | undefined, enabled = true) =>
  useQuery({
    queryKey: ['app-deploy', appId],
    queryFn: async (): Promise<DeployStatus> => {
      return apiJson<DeployStatus>(`/v1/apps/${appId}/deploy/status`).catch(withMessage('deploy status unavailable'))
    },
    enabled: !!appId && enabled,
  })

/** What the card showed when the person decided: the pending release and
 * the manifest sig. A deploy while a release waits replaces both, so the
 * proxy refuses an approval naming an older pair (409). */
export interface DeployDecision {
  appId: string
  release?: number
  sig?: string
  /** The waiting copy's tree hash the card showed (`pending_sha`). */
  sha?: string
}

const useDeployDecision = (agent: string, verb: 'approve' | 'reject') => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ appId, release, sig, sha }: DeployDecision) => {
      await apiOk(`/v1/apps/${appId}/deploy/${verb}`, {
        method: 'POST',
        ...(verb === 'approve' ? { body: JSON.stringify({ release, sig, sha }) } : {}),
      }, `${verb} failed`)
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['apps', agent] })
      qc.invalidateQueries({ queryKey: ['app'] })
      qc.invalidateQueries({ queryKey: ['app-deploy'] })
    },
  })
}
/** Take the pending release live (a person at the keyboard; the manifest it
 * carries is approved in the same click). */
export const useApproveDeploy = (agent: string) => useDeployDecision(agent, 'approve')
export const useRejectDeploy = (agent: string) => useDeployDecision(agent, 'reject')

/** The app's declared secrets with whether each is set, who set it and when
 * — the settings panel's list. Names only: no route ever
 * returns a value. */
export const useAppSecrets = (appId: string | undefined, enabled = true) =>
  useQuery({
    queryKey: ['app-secrets', appId],
    queryFn: async (): Promise<{ secrets: AppSecret[]; waiting: string } & LiveCopyState> => {
      const body = await apiJson<({ secrets?: AppSecret[]; waiting?: string } & LiveCopyState) | null>(
        `/v1/apps/${appId}/secrets`, {}, 'secrets unavailable',
      )
      return { secrets: body?.secrets ?? [], waiting: body?.waiting ?? '',
        live_damaged: body?.live_damaged, live_dropped: body?.live_dropped }
    },
    enabled: !!appId && enabled,
  })

const invalidateSecrets = (qc: ReturnType<typeof useQueryClient>, agent: string) => {
  qc.invalidateQueries({ queryKey: ['app-secrets'] })
  qc.invalidateQueries({ queryKey: ['app-deploy'] })
  qc.invalidateQueries({ queryKey: ['apps', agent] })
  qc.invalidateQueries({ queryKey: ['app'] })
}

/** Set or replace one declared secret's value (a person at the keyboard;
 * the running server restarts with it on the next request). The value goes
 * out once and never comes back. */
export const useSetAppSecret = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ appId, name, value }: { appId: string; name: string; value: string }) => {
      await apiOk(`/v1/apps/${appId}/secrets/${encodeURIComponent(name)}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ value }),
      }, 'the value was not saved')
    },
    onSettled: () => invalidateSecrets(qc, agent),
  })
}

export const useDeleteAppSecret = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ appId, name }: { appId: string; name: string }) => {
      await apiOk(`/v1/apps/${appId}/secrets/${encodeURIComponent(name)}`, { method: 'DELETE' }, 'the value was not removed')
    },
    onSettled: () => invalidateSecrets(qc, agent),
  })
}

/** Delete an app with its data: the row, the releases, the database, the
 * folder. The dialog asks for the slug first. */
export const usePurgeApp = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ appId, confirm }: { appId: string; confirm: string }) => {
      await apiOk(`/v1/apps/${appId}/purge`, {
        method: 'POST', body: JSON.stringify({ confirm }),
      }, 'delete failed')
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['apps', agent] })
      qc.invalidateQueries({ queryKey: ['app'] })
      qc.invalidateQueries({ queryKey: ['chat-pins'] })
    },
  })
}

/** "Remove all media": every copy in the app's own media, its record and
 * its addresses. A manager's, an admin's or a personal app's owner's. */
export const useClearAppMedia = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (appId: string) => {
      await apiOk(`/v1/apps/${appId}/media/clear`, { method: 'POST' }, 'the media were not removed')
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['apps', agent] })
      qc.invalidateQueries({ queryKey: ['app'] })
    },
  })
}

/** A Dock FILE pin — a reference only: the Dock reads the content through
 * the files API, where the viewer's own role decides what renders. */
export interface PinnedFileRef {
  id: string
  agent: string
  rel_path: string
  title: string
  pin_scope: 'chat' | 'project'
  updated_at: string
}

/** The chat's Dock pins: its own chat-scoped app, (project chats) the
 * project-scoped one, and the scope's FILE pins. App rows are shaped exactly
 * like /v1/apps rows, so AppFrame + the approval card work unchanged. */
export interface ChatPins {
  chat: PinnedApp | null
  project: PinnedApp | null
  files?: PinnedFileRef[]
}

export const useChatPins = (chatId: string | undefined) =>
  useQuery({
    queryKey: ['chat-pins', chatId],
    queryFn: (): Promise<ChatPins> => apiJson<ChatPins>(`/v1/chats/${chatId}/pins`, {},
      'Could not load the pinned items'),
    enabled: !!chatId,
    staleTime: 15_000,
  })

/** One app row for the full-screen page — the list shape plus its agent and
 * (chat-scoped pins) its chat. Denied is the same 404 as missing. */
export async function fetchApp(appId: string): Promise<(PinnedApp & { agent: string; chat_id: string }) | null> {
  const res = await apiResponse(`/v1/apps/${appId}`, {}, 'Could not load the app')
  if (res.status === 404) return null
  if (!res.ok) await raiseApiError(res, 'Could not load the app')
  return res.json()
}

export const useApp = (appId: string | undefined, { enabled = true }: { enabled?: boolean } = {}) =>
  useQuery({
    queryKey: ['app', appId],
    queryFn: () => fetchApp(appId as string),
    enabled: !!appId && enabled,
    staleTime: 30_000,
  })

/** The app's state document, written by the
 * agent and read by the page. */
export interface AppState {
  doc: Record<string, unknown>
  rev: number
}

const keepHigherRev = (old: unknown, next: unknown): unknown => {
  const o = old as AppState | undefined
  const n = next as AppState | undefined
  return o && n && o.rev > n.rev ? o : next
}

/** Fetched once per app and kept current by `app_state` frames. Every cache
 * write keeps the higher rev, so a fetch that resolves after a newer frame
 * never turns the page back; a socket reconnect invalidates it. */
export const useAppState = (appId: string | undefined) =>
  useQuery({
    queryKey: ['app-state', appId],
    queryFn: (): Promise<AppState> => apiJson<AppState>(`/v1/apps/${appId}/state`, {},
      "Could not load the app's state"),
    enabled: !!appId,
    staleTime: Infinity,
    structuralSharing: keepHigherRev,
  })

export const useApps = (agent: string) =>
  useQuery({
    queryKey: ['apps', agent],
    queryFn: async (): Promise<PinnedApp[]> => {
      const data = await apiJson<{ apps?: PinnedApp[] }>(`/v1/apps?agent=${encodeURIComponent(agent)}`, {},
        'Could not load the apps')
      return data.apps ?? []
    },
    enabled: !!agent,
    staleTime: 30_000,
  })

export const useApproveApp = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ appId, sig }: { appId: string; sig: string }) => {
      await apiOk(`/v1/apps/${appId}/approve`, {
        method: 'POST',
        body: JSON.stringify({ sig }),
      }, 'Approve failed')
    },
    // 409 (manifest changed) also lands here — the refetch shows the new card.
    // Dock pins render off ['chat-pins'] — same approval endpoint, so both
    // caches refresh (the extra invalidate is a no-op without mounted pins).
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['apps', agent] })
      qc.invalidateQueries({ queryKey: ['chat-pins'] })
      qc.invalidateQueries({ queryKey: ['app'] })
    },
  })
}

export const useUnpinApp = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (appId: string) => {
      await apiOk(`/v1/apps/${appId}`, { method: 'DELETE' }, 'Unpin failed')
    },
    // A standing app can also surface as a Dock pin row — keep both fresh.
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['apps', agent] })
      qc.invalidateQueries({ queryKey: ['chat-pins'] })
    },
  })
}

/** Per-user hide of a SHARED app (any role): parks it off MY strip only —
 * the team's view and the row itself are untouched. */
export const useHideAppForMe = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (appId: string) => {
      await apiOk(`/v1/apps/${appId}/hide`, { method: 'POST' }, 'Hide failed')
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['apps', agent] })
      qc.invalidateQueries({ queryKey: ['app'] })
    },
  })
}

export const useUnhideAppForMe = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (appId: string) => {
      await apiOk(`/v1/apps/${appId}/unhide`, { method: 'POST' }, 'Restore failed')
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['apps', agent] })
      qc.invalidateQueries({ queryKey: ['app'] })
    },
  })
}

/** A platform-catalog feed snapshot for one app's viewer:
 * the rows and the sequence number deltas continue from. */
export interface CatalogSnapshot {
  rows: Record<string, unknown>[]
  seq: number
}

export async function fetchCatalogFeed(appId: string, feed: string): Promise<CatalogSnapshot> {
  return apiJson<CatalogSnapshot>(`/v1/apps/${appId}/catalog/${encodeURIComponent(feed)}`, {}, `feed ${feed} unavailable`)
}

/** One platform method as the viewer; the server judges the declared
 * entry, its floor and the args. A paced call is sent once more
 * (`sendPaced`); a second refusal goes back with the wait in it. */
export async function callPlatformMethod(
  appId: string, method: string, args: unknown,
): Promise<{ ok: boolean; result?: unknown; reason?: string; retry_after_ms?: number }> {
  const send = () => apiFetch(`/v1/apps/${appId}/catalog/${encodeURIComponent(method)}`, {
    method: 'POST', body: JSON.stringify({ args: args ?? null }),
  })
  const res = await sendPaced(send, async (r) => (r.status === 429 ? (await pacedWaitMs(r.clone())).wait : 0))
  if (res.status === 429) {
    const { wait, detail } = await pacedWaitMs(res)
    return { ok: false, reason: detail, retry_after_ms: wait }
  }
  if (!res.ok) {
    return { ok: false, reason: (await res.json().catch(() => null))?.detail || 'unavailable' }
  }
  return res.json()
}

/** What the rollback route answers: the release that serves now and, for
 * a folder app, whether its database went back with it. */
export interface RollbackResult {
  release: number
  screens: number
  /** Folder apps only: absent on a single-file app. */
  db_restored?: boolean
  snapshot?: string
}

/** The sentence the host shows after a rollback. Three outcomes: a file
 * app, a folder app whose database was restored, and a folder app that had
 * no copy from before the release it left (it keeps its current data). */
export function rollbackNoticeText(app: PinnedApp, left: number, r: RollbackResult): string {
  const head = `Release ${r.release} serves again.`
  if (!appKind(app).keepsData || r.db_restored === undefined) return head
  if (r.db_restored) {
    return `${head} Its data went back to before release ${left}. The newer data is kept as a backup.`
  }
  return `${head} No copy from before release ${left} exists, so the app keeps its current data.`
}

/** Point the app back at its previous release (editor+ on shared rows, the
 * owner on personal ones); every open frame reloads on the deploy frame. */
export const useRollbackApp = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (appId: string): Promise<RollbackResult> => {
      return apiJson<RollbackResult>(`/v1/apps/${appId}/rollback`, { method: 'POST' }, 'Roll back failed')
    },
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['apps', agent] })
      qc.invalidateQueries({ queryKey: ['chat-pins'] })
      qc.invalidateQueries({ queryKey: ['app'] })
    },
  })
}

/** The answer of a follow move: the release cut, the sentence for the
 * person, and for a staged merge the folder the source's release went to. */
export interface FollowResult {
  status: string
  mode?: string
  release: number
  /** A catalog copy's move: the catalog's version it carries. */
  version?: string
  source_release?: number
  path?: string
  /** A staged merge's base: the source's release this copy stands at. */
  base_release?: number
  base_path?: string
  text: string
  /** A staged merge's request for the agent, as the platform writes it. */
  ask?: string
}

/** What the follow card's buttons ask of `follow/take`. */
export type FollowMove = 'update' | 'merge' | 'replace'

const invalidateApps = (qc: ReturnType<typeof useQueryClient>, agent: string) => {
  qc.invalidateQueries({ queryKey: ['apps', agent] })
  qc.invalidateQueries({ queryKey: ['chat-pins'] })
  qc.invalidateQueries({ queryKey: ['app'] })
}

/** The source's newer release onto this app (`update`), or unpacked beside
 * it for the agent to merge (`merge`); a catalog copy changed here may take
 * the catalog's version over its changes (`replace`, held for approval). A
 * person at the keyboard. */
export const useTakeRelease = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async ({ appId, mode }: { appId: string; mode: FollowMove }): Promise<FollowResult> =>
      apiJson<FollowResult>(`/v1/apps/${appId}/follow/take`, { method: 'POST', json: { mode } }, 'The update failed'),
    onSettled: () => invalidateApps(qc, agent),
  })
}

/** This app's live release onto the source, held for the source's approval. */
export const useSendToSource = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (appId: string): Promise<FollowResult> =>
      apiJson<FollowResult>(`/v1/apps/${appId}/follow/send`, { method: 'POST' }, 'The release was not sent'),
    onSettled: () => invalidateApps(qc, agent),
  })
}

export const useStopFollowing = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (appId: string) => {
      await apiOk(`/v1/apps/${appId}/follow`, { method: 'DELETE' }, 'The app still follows its source')
    },
    onSettled: () => invalidateApps(qc, agent),
  })
}

export const useReorderApps = (agent: string) => {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: async (ids: string[]) => {
      await apiOk('/v1/apps/order', {
        method: 'PUT',
        body: JSON.stringify({ agent, ids }),
      }, 'Reorder failed')
    },
    onSettled: () => qc.invalidateQueries({ queryKey: ['apps', agent] }),
  })
}

export interface AppActionResult {
  status: string
  reason?: string
  result?: string
  /** An mcp_tool button's structured answer, when its tool gave one. */
  structured?: Record<string, unknown>
  run_id?: string
  /** A refusal's HTTP status. */
  code?: number
  /** A call the platform paced and a host may send again: how long until
   *  it would pass (a task pressed twice inside its own gap names none). */
  retry_after_ms?: number
  /** A press past its wait (``status: 'running'``): the job this host reads
   *  until its end, then hands the page the press's own answer. */
  job?: string
}

/** How often a press's job is read: every 2 s for its first minute, then
 *  every 10 s, for two hours at most (a tool's longest limit and more). */
const JOB_READ_FIRST_MS = 2_000
const JOB_READ_LATER_MS = 10_000
const JOB_READ_FOR_MS = 2 * 60 * 60 * 1000

/** A press's job read until it ends: the press's own answer, as a press
 *  that answered in its wait gives it. */
export async function followPressJob(appId: string, jobId: string,
  wait: (ms: number) => Promise<void> = (ms) => new Promise((r) => setTimeout(r, ms))): Promise<AppActionResult> {
  const started = Date.now()
  while (Date.now() - started < JOB_READ_FOR_MS) {
    await wait(Date.now() - started < 60_000 ? JOB_READ_FIRST_MS : JOB_READ_LATER_MS)
    const res = await apiFetch(`/v1/apps/${appId}/jobs/${encodeURIComponent(jobId)}`).catch(() => null)
    if (!res) continue
    if (res.status === 404) return { status: 'error', reason: "The tool's answer is no longer there. Check whether it was made." }
    if (!res.ok) continue
    const out = await res.json().catch(() => null)
    if (isRecord(out) && typeof out.status === 'string' && out.status !== RUN_STATUS.RUNNING) return out as unknown as AppActionResult
  }
  return { status: 'error', reason: 'The tool did not answer within two hours.' }
}

/** A streamed batch line: one call's result, keyed by its id. */
function isActionLine(row: unknown): row is AppActionResult & { call_id: string } {
  return isRecord(row) && typeof row.call_id === 'string'
}

export interface AppActionCall {
  call_id: string
  action_id: string
  args?: unknown
}

/** Execute declared fire_task / mcp_tool actions over REST in one batch
 * (send_prompt rides the chat WS). The server streams one JSON line per
 * call as it completes; `onResult` fires per line with the single-call
 * shape — fire_task `sent`, mcp_tool `done` with the tool's text (or
 * `error`), refusals `denied` with a reason. Every call gets exactly one
 * result: a whole-batch refusal or a transport failure resolves the
 * remaining calls `denied` here. Args pass the server's user-approved
 * schema gate — never trusted client-side. Answers the wait the platform
 * named when it refused the batch whole for its pace, else 0. */
export async function fireAppActions(
  appId: string,
  calls: AppActionCall[],
  onResult: (callId: string, r: AppActionResult) => void,
): Promise<number> {
  const pending = new Set(calls.map((c) => c.call_id))
  const settle = (callId: string, r: AppActionResult) => {
    if (!pending.delete(callId)) return
    onResult(callId, r.status === 'ok' ? { ...r, status: 'sent' } : r)
  }
  const failRest = (reason: string, paced?: Partial<AppActionResult>) => {
    for (const id of [...pending]) settle(id, { status: 'denied', reason, ...paced })
  }
  const takeLine = (line: string) => {
    if (!line.trim()) return
    let row: unknown
    try { row = JSON.parse(line) } catch { return }
    if (!isActionLine(row)) return
    if (row.status === RUN_STATUS.RUNNING && typeof row.job === 'string' && pending.delete(row.call_id)) {
      // A press past its wait: its job is read until it ends.
      const callId = row.call_id
      void followPressJob(appId, row.job).then((r) => onResult(callId, r))
      return
    }
    settle(row.call_id, row)
  }
  try {
    const res = await apiFetch(`/v1/apps/${appId}/actions/batch`, {
      method: 'POST',
      // A press whose call outlasts its wait becomes a job this host follows.
      body: JSON.stringify({ calls: calls.map((c) => ({ ...c, follow: true })) }),
    })
    if (res.status === 429) {
      // One batch a second for a person on an app, whatever its buttons: the
      // host spaces its batches by that second when it sends them, and the
      // network can bring two closer by the time they arrive.
      const { wait, detail } = await pacedWaitMs(res)
      failRest(detail, { code: 429, retry_after_ms: wait })
      return wait
    }
    if (!res.ok) {
      const detail = (await res.json().catch(() => null))?.detail || `HTTP ${res.status}`
      failRest(String(detail))
      return 0
    }
    if (res.body && typeof res.body.getReader === 'function') {
      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buf = ''
      for (;;) {
        const { value, done } = await reader.read()
        buf += decoder.decode(value ?? new Uint8Array(), { stream: !done })
        let nl = buf.indexOf('\n')
        while (nl >= 0) {
          takeLine(buf.slice(0, nl))
          buf = buf.slice(nl + 1)
          nl = buf.indexOf('\n')
        }
        if (done) break
      }
      takeLine(buf)
    } else {
      for (const line of (await res.text()).split('\n')) takeLine(line)
    }
    failRest('no result')
  } catch {
    failRest('Network error. The call may not have reached the server.')
  }
  return 0
}

/** Ask the platform to keep this app's tool manager warm (fire and forget;
 * the server answers 204 when there is nothing to build). */
export function warmApp(appId: string): void {
  void apiFetch(`/v1/apps/${appId}/warm`, { method: 'POST' }).catch(() => { /* best effort */ })
}

/** The viewer's own share of a placed app, theirs to remove: the row's
 *  share when it is their own placement, else their share beside a team's. */
export function ownShareId(app: PinnedApp): string {
  const p = app.placement
  if (!p) return ''
  return p.kind === 'person' ? p.share_id : (p.own_share_id || '')
}

/** Why a placed app stays after the viewer ends their own share beside a
 *  team's: the team that keeps it, the agent or its department. */
export function staysThrough(app: PinnedApp): string {
  return app.placement?.kind === 'department'
    ? 'The app stays here because it is shared with this agent’s department.'
    : 'The app stays here because it is shared with this agent.'
}

/** Pure model-dropdown group math for the chat page — extracted from
 * AgentChat so the layer-visibility rules are unit-testable (there is no
 * AgentChat page-mount harness; the page wiring stays thin glue).
 *
 * Rules:
 *  - No committed layer (fresh, unsent chat) → the agent's enabled engines
 *    filtered to what THIS USER can run (`canRun`, from
 *    /v1/users/me/execution-layers). Zero accessible → unfiltered fallback
 *    (an empty selector is a dead-end; the page shows an inline notice).
 *  - Committed layer + session process alive (or streaming/warming) → that
 *    one layer only (today's engine lock).
 *  - Committed layer + process DEAD → the chat's engine first (plain resume,
 *    session-file based when possible) plus every OTHER enabled engine the
 *    user can run — picking one of those is the cross-engine switch flow
 *    (banner + confirm; never an immediate model_change).
 *  - An engine the agent restricts to local models (`localOnly`) offers
 *    only the models of the engine's local providers (the descriptor's
 *    `local` kind).
 */
import { PROVIDER_LOCAL } from '../engines'

export interface ModelGroupOption {
  value: string
  label: string
  /** Capability tier (1 = frontier … 4 = fast); absent = untiered. The
   * dropdown renders it as the four-dot mark (`TierMark`), the word and the
   * "good at" line as the row's tooltip. */
  tier?: number | null
  tierLabel?: string
  goodAt?: string
}

export interface ModelGroup {
  layer: string
  layerLabel: string
  models: ModelGroupOption[]
}

export interface LayerCatalogEntry {
  display_name: string
  models?: { value: string; label: string; provider?: string; tier?: number | null; tier_label?: string; good_at?: string }[]
  providers?: { id: string; kind?: string }[] | null
  auto_model?: string
  model_successors?: Record<string, string>
}

/** Rank within an engine group: tier first (untiered last), catalog order
 * inside a tier — the list a person scans is the capability ranking. */
export function tierRank(tier: number | null | undefined): number {
  return tier ? tier : 99
}

export interface ComputeModelGroupsArgs {
  layers: Record<string, LayerCatalogEntry> | undefined
  agentPaths: string[]
  chatActiveLayer: string | null
  processAlive: boolean
  /** layer id → can_run; ABSENT layers count as runnable (older proxy). */
  canRun: Record<string, boolean>
  streaming: boolean
  warming: boolean
  /** The chat's CURRENT model id (bare, no layer prefix). When the catalog
   * no longer lists it (retired builtin, removed custom) it is prepended to
   * the active layer's group so the check row still renders — previously
   * the task-chat lock path handled this case; the unlock (1.5) moved the
   * responsibility here. */
  activeModel?: string
  /** The agent's engines restricted to local models (`local_only_engines`). */
  localOnly?: string[]
  /** The viewed turn waits on a card (a tool's approval, a question, a plan
   *  review) and this person may stop it: the other engines are offered, and a
   *  switch stops that turn first. */
  waitingOnCard?: boolean
}

/** The provider ids whose models an engine may offer under the agent's
 *  local-only rule: null when the rule does not apply to it. */
function localProviderIds(cap: LayerCatalogEntry, path: string, localOnly?: string[]): Set<string> | null {
  if (!localOnly?.includes(path)) return null
  return new Set((cap.providers ?? []).filter((p) => p.kind === PROVIDER_LOCAL).map((p) => p.id))
}

/** The agent's enabled engines this user can run — unfiltered when that
 * would be empty (zero-accessible fallback). */
export function visibleAgentPaths(
  agentPaths: string[], canRun: Record<string, boolean>,
): string[] {
  const accessible = agentPaths.filter(p => canRun[p] ?? true)
  return accessible.length > 0 ? accessible : agentPaths
}

/** The agent's engines in the person's order (`engine_order_for_me`, the
 * engines they use most there first), the server's answer as given: its
 * entries the agent allows, then any engine it does not name in the agent's
 * order; the agent's order when no order came (an older proxy, loading). */
export function inPersonOrder(agentPaths: string[], order?: string[]): string[] {
  if (!order || order.length === 0) return agentPaths
  const named = order.filter((p, i) => agentPaths.includes(p) && order.indexOf(p) === i)
  return [...named, ...agentPaths.filter(p => !named.includes(p))]
}

export function computeModelGroups(
  { layers, agentPaths, chatActiveLayer, processAlive, canRun, streaming, warming, activeModel, localOnly,
    waitingOnCard }: ComputeModelGroupsArgs,
): ModelGroup[] | undefined {
  if (!layers) return undefined

  let pathsToShow: string[]
  if (chatActiveLayer) {
    const expanded = !warming && (!!waitingOnCard || (!processAlive && !streaming))
    pathsToShow = expanded
      ? [chatActiveLayer,
         ...agentPaths.filter(p => p !== chatActiveLayer && (canRun[p] ?? true))]
      : [chatActiveLayer]
  } else {
    pathsToShow = visibleAgentPaths(agentPaths, canRun)
  }

  const groups: ModelGroup[] = []
  for (const path of pathsToShow) {
    const cap = layers[path]
    if (cap) {
      const local = localProviderIds(cap, path, localOnly)
      const models: ModelGroupOption[] = (cap.models || [])
        .filter((m) => m.value !== '' && (!local || local.has(m.provider ?? '')))
        .map((m, i) => ({ m, i }))
        .sort((a, b) => tierRank(a.m.tier) - tierRank(b.m.tier) || a.i - b.i)
        .map(({ m }) => ({
          value: `${path}::${m.value}`,
          label: m.label,
          ...(m.tier ? { tier: m.tier, tierLabel: m.tier_label } : {}),
          ...(m.good_at ? { goodAt: m.good_at } : {}),
        }))
      if (path === chatActiveLayer && activeModel
          && !models.some((m) => m.value === `${path}::${activeModel}`)) {
        // Retired/unlisted current model: keep its check row renderable.
        models.unshift({ value: `${path}::${activeModel}`, label: activeModel })
      }
      if (models.length > 0) {
        groups.push({ layer: path, layerLabel: cap.display_name, models })
      }
    }
  }
  return groups.length > 0 ? groups : undefined
}

/** The model a NEW chat opens on when its seed (the person's sticky pick,
 * else the agent's default) is not offered. In order: each candidate as it
 * is, or as the model it runs as today (`model_successors`: a retired id's
 * successor); then the engine's own default (`auto_model`, the first
 * visible engine whose group offers it — the catalog's provider filter is
 * not the resolver's, so it may be absent); then the first row. Never the
 * first row while something better is offered: the groups are
 * tier-ordered, so that row is the engine's most expensive model. Returns
 * null when no group has a row. Nothing it returns is a person's pick, so
 * the caller never writes it as the sticky choice. */
export function pickSeedModel(
  groups: ModelGroup[],
  layers: Record<string, LayerCatalogEntry> | undefined,
  candidates: string[],
): { layer: string; model: string } | null {
  const offers = (g: ModelGroup, model: string) =>
    !!model && g.models.some((m) => m.value === `${g.layer}::${model}`)
  for (const candidate of candidates) {
    if (!candidate) continue
    for (const g of groups) {
      if (offers(g, candidate)) return { layer: g.layer, model: candidate }
      const live = layers?.[g.layer]?.model_successors?.[candidate]
      if (live && offers(g, live)) return { layer: g.layer, model: live }
    }
  }
  for (const g of groups) {
    const auto = layers?.[g.layer]?.auto_model
    if (auto && offers(g, auto)) return { layer: g.layer, model: auto }
  }
  const first = groups[0]?.models[0]
  if (!first) return null
  const sep = first.value.indexOf('::')
  return { layer: first.value.slice(0, sep), model: first.value.slice(sep + 2) }
}

/** The engine and model a NEW chat opens on, from the model it was seeded
 * with (`model`: the person's sticky pick, else the agent's default). A
 * sticky pick on an engine the person may run keeps its engine; without one,
 * the engine the server resolved for this person (`engineForMe`, with
 * `modelForMe` when it offers that) wins over the default's engine; a model
 * no group offers falls to `pickSeedModel`. The seed's reconcile and New
 * Chat's pre-warm both read it, so the pre-warmed session is the one the
 * first message uses. Null while no group has a row. */
export function newChatPick(args: {
  groups: ModelGroup[]
  layers: Record<string, LayerCatalogEntry> | undefined
  model: string
  sticky: boolean
  /** The engine the remembered pick was made on: it wins while it offers the model. */
  stickyLayer?: string
  engineForMe?: string
  modelForMe?: string
  agentDefaultModel: string
}): { layer: string; model: string } | null {
  const { groups, layers, model, sticky, stickyLayer, engineForMe, modelForMe, agentDefaultModel } = args
  const offers = (g: ModelGroup) => g.models.some((m) => m.value === `${g.layer}::${model}`)
  const remembered = sticky && stickyLayer ? groups.find((g) => g.layer === stickyLayer && offers(g)) : undefined
  if (remembered) return { layer: remembered.layer, model }
  const matching = groups.find(offers)
  const resolved = engineForMe ? groups.find((g) => g.layer === engineForMe) : undefined
  if (matching && (sticky || !resolved || matching.layer === resolved.layer)) return { layer: matching.layer, model }
  if (resolved) {
    const offered = !!modelForMe && resolved.models.some((m) => m.value === `${resolved.layer}::${modelForMe}`)
    const seed = offered
      ? { layer: resolved.layer, model: modelForMe }
      : pickSeedModel([resolved], layers, [model, agentDefaultModel])
    if (seed) return seed
  }
  return pickSeedModel(groups, layers, [model, agentDefaultModel])
}


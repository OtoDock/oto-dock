import { useState, useEffect, useCallback, useLayoutEffect, useMemo, useRef } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import { useAgentInfo, useUpdateAgent, useDeleteAgent, useDelegationTargets, useSetDelegationTargets, useExecutionLayers, useSetDefaultForNewUsers, useKnowledgeAttachments, useKnowledgeLibraries, useSetKnowledgeLibrary, useAttachKnowledgeLibrary, useDetachKnowledgeLibrary, useAgentFiles, useAgentUsers, AgentUpdateError, type AgentInfo, type AgentUser, type SharedOnlySwitchResult, type KnowledgeLibrary } from '../../api/agents'
import { useRemoteMachines } from '../../api/remoteMachines'
import { TARGET_LOCAL } from '../../lib/placement'
import { useDepartments } from '../../api/departments'
import { useAuth } from '../../contexts/AuthContext'
import { useFlag } from '../../hooks/useFlag'
import { ROLE, allowedOnSharedOnly, canManageAgent, isAdmin as isPlatformAdmin, isCreatorOrAbove, roleLabel, type AgentRole } from '../../lib/permissions'
import { toastError } from '../../lib/http/apiJson'
import {
  type VisibilityMode,
  columnsOf,
  isSharedOnly,
  modeOf,
  modeOfAgent,
  MODE_GROUPS,
  MODE_LABEL,
  MODE_OPTION_HINT,
  MODE_SUMMARY,
} from '../../lib/visibility'
import StrongConfirmModal from '../../components/StrongConfirmModal'
import AgentUpdateModal from '../../components/AgentUpdateModal'
import { engineLabel, orderedEngines, runsInteractive } from '../../lib/engines'
import { coerceEffort, effortLadder, offeredEffortLevels, type EffortListing } from '../../lib/engines/effort'
import Switch from '../../components/ui/Switch'
import Button from '../../components/ui/Button'
import { Input, Select } from '../../components/ui/Field'
import InfoTip from '../../components/ui/InfoTip'
import { SaveState, SettingRow } from '../../components/ui/SettingsControls'
import { useDialogs } from '../../components/ui/dialogs'
import { useSaveState } from '../../hooks/useSaveState'
import { CARD, CARD_BORDERED, FIELD, FIELD_BORDER, FIELD_REGULAR } from '../../components/ui/classes'
import { MemorySection } from './AgentConfig.memory'
import { HistorySection } from './AgentConfig.history'
import { ExternalIdentitiesSection } from './AgentConfig.outside'
import { ToolLimitsSection } from './AgentConfig.limits'
import { TeamAccountSwitch } from './AgentConfig.teamAccount'
import { moveQuestion } from '../../lib/departmentMove'
import { knowledgeFolders } from '../../lib/layout/knowledgeFolders'
import { COLOR_PRESETS } from './AgentConfig.presets'
import { libKey } from './AgentConfig.libraries'
import { EngineRows } from './AgentConfig.engines'
import { DepartmentRow } from './AgentConfig.department'
import { ModelRows } from './AgentConfig.model'
import { DelegationTargetsCard } from './AgentConfig.delegation'
import { SharedKnowledgeCard } from './AgentConfig.knowledge'
import { StopSharingDialog } from './AgentConfig.stopSharing'
import { PersonaRow } from './AgentConfig.persona'

// ---------------------------------------------------------------------------
// Main component
// ---------------------------------------------------------------------------

export default function AgentConfig() {
  const { name } = useParams<{ name: string }>()
  const navigate = useNavigate()
  const { user, refreshUser } = useAuth()
  const remoteMachinesAvailable = useFlag('remote_machines_available')
  const interactiveTerminalEnabled = useFlag('interactive_terminal_enabled')
  const { data: info, isLoading } = useAgentInfo(name!)
  const updateAgent = useUpdateAgent()
  // The switch to Shared only has its own mutation: its answer (the removal
  // report, or a 409 with the fresh list) must not be dropped by another save
  // made on the shared instance while it is in flight.
  const switchMode = useUpdateAgent()
  const deleteAgent = useDeleteAgent()
  const { data: delegationData } = useDelegationTargets(name!)
  const setDelegationTargets = useSetDelegationTargets()
  const setDefaultForNewUsers = useSetDefaultForNewUsers()
  const { data: layers } = useExecutionLayers()
  const { data: machines } = useRemoteMachines()
  const { data: departments } = useDepartments()
  const dialogs = useDialogs()
  const queryClient = useQueryClient()

  const isAdmin = isPlatformAdmin(user)
  // Department assignment is a platform-level org decision: admins + creators
  // only (backend enforces the same gate with a 403 — the row is simply
  // hidden for everyone else, mirroring the Execution Target row).
  const canAssignDepartment = isCreatorOrAbove(user)
  // Knowledge-library wiring is the same platform-role territory: admins +
  // creators mutate; per-agent managers only see the state (the GET below is
  // manager-tier, mutations 403 below admin/creator).
  const canWireKnowledge = isCreatorOrAbove(user)
  const { data: knowledgeData } = useKnowledgeAttachments(name!)
  // The all-libraries feed 403s below admin/creator — only fetch it when
  // this viewer could actually attach one here.
  const { data: knowledgeLibraries } = useKnowledgeLibraries(
    canWireKnowledge && !!name && canManageAgent(user, name),
  )
  const setKnowledgeLibrary = useSetKnowledgeLibrary()
  const attachKnowledgeLibrary = useAttachKnowledgeLibrary()
  const detachKnowledgeLibrary = useDetachKnowledgeLibrary()

  // Local state synced from server. The engine ids come from the agent row
  // (the server always sends a primary); nothing is assumed before it loads.
  const [executionPath, setExecutionPath] = useState('')
  const [executionPaths, setExecutionPaths] = useState<string[]>([])
  const [localOnlyEngines, setLocalOnlyEngines] = useState<string[]>([])
  const [defaultModel, setDefaultModel] = useState('')
  // Interactive-CLI per-agent default execution mode: '' (unset
  // → platform default), 'interactive', or '-p'. Only shown when the default
  // model runs on an engine with a native TUI (runtime.supports_interactive_pty).
  const [defaultExecutionMode, setDefaultExecutionMode] = useState<'' | 'interactive' | '-p'>('')
  const [defaultEffort, setDefaultEffort] = useState('')
  // Whether this viewer may write the agent (the reconcile effects below
  // save; an editor's or viewer's copy must only read).
  const canManage = !!name && canManageAgent(user, name)
  // Visibility mode = (collaborative × default_scope). The two columns are
  // stored independently; the UI presents them as one of four named modes.
  // `default_scope` still drives tasks/notifications/triggers/meetings/memory.
  const [collaborative, setCollaborative] = useState(true)
  const [defaultScope, setDefaultScope] = useState<'user' | 'agent'>('user')
  // Pending mode awaiting a type-to-confirm (set only for into/out-of Shared
  // only flips, which reshuffle which chats a user sees).
  const [pendingMode, setPendingMode] = useState<VisibilityMode | null>(null)
  // The switch INTO Shared only removes the viewer and contributor rows: the
  // list the server answered with (a 409 when the live rows changed), the
  // error to show in the dialog, and what the switch reported once done.
  const [switchPeople, setSwitchPeople] = useState<AgentUser[] | null>(null)
  const [switchError, setSwitchError] = useState<string | null>(null)
  const [switchNotice, setSwitchNotice] = useState<string | null>(null)
  const [adminOnly, setAdminOnly] = useState(false)
  const [showTemplateUpdate, setShowTemplateUpdate] = useState(false)
  const [agentColor, setAgentColor] = useState('')
  const [displayName, setDisplayName] = useState('')
  const [description, setDescription] = useState('')
  const { stateOf, run, markSaved } = useSaveState()
  const [deleteModalOpen, setDeleteModalOpen] = useState(false)
  const [executionTarget, setExecutionTarget] = useState<string>(TARGET_LOCAL)
  const targetMachine = (machines ?? []).find(m => m.id === executionTarget)
  // Department assignment ('' = unassigned). The two ids always travel
  // together — see saveDepartment.
  const [departmentId, setDepartmentId] = useState('')
  const [departmentLevelId, setDepartmentLevelId] = useState('')
  const [selectedTargets, setSelectedTargets] = useState<Set<string>>(new Set())
  // Default-for-new-users — admin only. Empty role = disabled.
  const [dfnuEnabled, setDfnuEnabled] = useState(false)
  const [dfnuRole, setDfnuRole] = useState<AgentRole>(ROLE.VIEWER)
  // Shared knowledge — per-library state. Attachment identity is the
  // (source, subdir) pair, so optimistic-writable keys join both.
  const [shareFormOpen, setShareFormOpen] = useState(false)
  const shareButtonRef = useRef<HTMLButtonElement>(null)
  const [libraryNameDraft, setLibraryNameDraft] = useState('')
  const [librarySubdirDraft, setLibrarySubdirDraft] = useState('')
  // Set while renaming an existing library — locks the subfolder field so
  // the PUT hits the same (source, subdir) row.
  const [renamingSubdir, setRenamingSubdir] = useState<string | null>(null)
  // Server-side validation surfaces here (bad subdir, overlap, bulletin
  // rename conflicts) — the backend messages are the source of truth.
  const [shareError, setShareError] = useState('')
  const [attachmentWritable, setAttachmentWritable] = useState<Record<string, boolean>>({})
  const [attachPick, setAttachPick] = useState('')   // JSON [source, subdir]
  const [attachWritable, setAttachWritable] = useState(false)
  const [unshareTarget, setUnshareTarget] = useState<KnowledgeLibrary | null>(null)

  // The agent's row fills the form when it arrives or changes (in render).
  const [infoShown, setInfoShown] = useState<typeof info>(undefined)
  if (info && infoShown !== info) {
    setInfoShown(info)
    setExecutionPath(info.execution_path || '')
    setExecutionPaths(info.execution_paths || (info.execution_path ? [info.execution_path] : []))
    setLocalOnlyEngines(info.local_only_engines || [])
    setDefaultModel(info.default_model || '')
    setDefaultExecutionMode(info.default_execution_mode || '')
    setDefaultEffort(info.default_effort || '')
    setCollaborative(info.collaborative ?? true)
    setDefaultScope(info.default_scope || 'user')
    setAdminOnly(info.admin_only ?? false)
    setAgentColor(info.color || '')
    setDisplayName(info.display_name || '')
    setDescription(info.description || '')
    setExecutionTarget(info.execution_target || TARGET_LOCAL)
    setDepartmentId(info.department_id || '')
    setDepartmentLevelId(info.department_level_id || '')
    const dfnuRoleRaw = info.default_for_new_users_role
    setDfnuEnabled(!!dfnuRoleRaw)
    // Off: the role the toggle would turn on with (editor on a Shared-only
    // agent, whose rows take editor or above).
    setDfnuRole(dfnuRoleRaw || (isSharedOnly(modeOfAgent(info)) ? ROLE.EDITOR : ROLE.VIEWER))
  }

  const [knowledgeShown, setKnowledgeShown] = useState<typeof knowledgeData>(undefined)
  if (knowledgeData && knowledgeShown !== knowledgeData) {
    setKnowledgeShown(knowledgeData)
    setAttachmentWritable(Object.fromEntries(
      knowledgeData.attachments.map(
        (a) => [libKey(a.source_agent, a.subdir), a.writable]),
    ))
  }

  const [delegationShown, setDelegationShown] = useState<typeof delegationData>(undefined)
  if (delegationData && delegationShown !== delegationData) {
    setDelegationShown(delegationData)
    // selectedTargets holds MANUAL targets only — it's the PUT payload.
    // Department-compiled targets are locked rows the compiler owns; if an
    // agent somehow appears in both lists (defensive), compiled wins so a
    // toggle round-trip can never re-submit it as manual.
    const locked = new Set((delegationData.compiled ?? []).map((e) => e.target))
    setSelectedTargets(new Set(delegationData.targets.filter((t) => !locked.has(t))))
  }

  // A revert puts back the agent's row as the server has it when the refusal
  // lands, never the value from before the click: two quick changes may both
  // be refused.
  const stored = useRef(info)
  useLayoutEffect(() => { stored.current = info })
  const back = useCallback((apply: (i: AgentInfo) => void) => () => {
    if (stored.current) apply(stored.current)
  }, [])
  const revertDfnu = back((i) => {
    const role = i.default_for_new_users_role
    setDfnuEnabled(!!role)
    setDfnuRole(role || (isSharedOnly(modeOfAgent(i)) ? ROLE.EDITOR : ROLE.VIEWER))
  })

  // `mutateAsync` and `run` keep their identity across renders, so `save`
  // does too and the effects that list it never fire twice. `revert` puts
  // the person's own change back; a correction the page makes by itself
  // passes none (a revert would bring the stale value back and the check
  // would fire again).
  const { mutateAsync: mutateAgentAsync } = updateAgent
  const save = useCallback(
    (field: string, value: unknown, revert?: () => void) => {
      void run(field, () => mutateAgentAsync({ name: name!, [field]: value }),
        { failTitle: 'The setting was not saved', revert })
    },
    [name, mutateAgentAsync, run],
  )

  // Current visibility mode + a one-PATCH writer that persists both columns
  // together (so the agent never lands in a transient half-applied state).
  const mode = modeOf(collaborative, defaultScope)
  const saveMode = useCallback(
    (next: VisibilityMode) => {
      const cols = columnsOf(next)
      setCollaborative(cols.collaborative)
      setDefaultScope(cols.default_scope)
      void run('visibility_mode', () => updateAgent.mutateAsync(
        { name: name!, collaborative: cols.collaborative, default_scope: cols.default_scope },
      ), {
        failTitle: 'The visibility mode was not saved',
        revert: back((i) => { setCollaborative(i.collaborative ?? true); setDefaultScope(i.default_scope || 'user') }),
      })
    },
    [name, updateAgent, run, back],
  )

  // Department assignment — a one-PATCH writer like saveMode: the backend
  // contract is that department_id and department_level_id always ship
  // TOGETHER (a lone id would leave the agent half-assigned). On success the
  // server recompiles department membership + delegation edges, so refetch
  // both feeds.
  // The agent's new department asks first when it shares apps.
  const saveDepartment = useCallback(
    async (deptId: string, levelId: string) => {
      const question = moveQuestion(
        { slug: name!, displayName: info?.display_name || name!, departmentId },
        (departments ?? []).find((d) => d.id === deptId),
      )
      if (question && !(await dialogs.confirm(question))) return
      setDepartmentId(deptId)
      setDepartmentLevelId(levelId)
      void run('department', () => updateAgent.mutateAsync(
        { name: name!, department_id: deptId, department_level_id: levelId },
      ).then(() => Promise.all([
        queryClient.invalidateQueries({ queryKey: ['departments'] }),
        queryClient.invalidateQueries({ queryKey: ['delegation-targets', name] }),
      ])), {
        failTitle: 'The department was not saved',
        revert: back((i) => { setDepartmentId(i.department_id || ''); setDepartmentLevelId(i.department_level_id || '') }),
      })
    },
    [name, info?.display_name, departmentId, departments, dialogs, updateAgent, queryClient, run, back],
  )

  // Folder picker feed for the share form: the agent's knowledge/ subtree,
  // directories only. `knowledge/shared/` (consumer mirrors) and `memory`
  // segments are excluded — the server rejects them; hiding beats a 400.
  // Only fetched while the form is open (the tree GET is manager-tier).
  const { data: shareFileTree } = useAgentFiles(shareFormOpen ? name! : '')
  const shareFolders = useMemo(() => knowledgeFolders(shareFileTree), [shareFileTree])
  // A folder is un-shareable when an existing library already covers it or
  // would be covered by it (the server enforces disjoint subtrees). '' (the
  // whole folder) overlaps everything.
  const shareOverlap = useCallback(
    (path: string): string | null => {
      for (const l of knowledgeData?.libraries ?? []) {
        if (renamingSubdir !== null && l.subdir === renamingSubdir) continue
        const covers = l.subdir === '' || path === l.subdir
          || (l.subdir !== '' && path.startsWith(`${l.subdir}/`))
          || (path !== '' && l.subdir.startsWith(`${path}/`))
          || path === ''
        if (covers) return l.name || l.subdir || 'whole folder'
      }
      return null
    },
    [knowledgeData, renamingSubdir],
  )
  // Opening the form preselects the whole folder; when a library already
  // covers the current pick, fall to the first free folder once the tree
  // loads (in render; a pick that is free stays, so this converges).
  if (shareFormOpen && renamingSubdir === null && shareOverlap(librarySubdirDraft)) {
    const free = ['', ...shareFolders.map((f) => f.path)]
      .find((p) => !shareOverlap(p)) ?? ''
    if (free !== librarySubdirDraft) setLibrarySubdirDraft(free)
  }

  // Share (or rename — same PUT) one library: a subtree of this agent's
  // knowledge folder ('' = the whole folder). Server-side validation
  // (subdir shape, overlap, bulletin rename conflicts) lands in shareError.
  // `close` is the open form's own close, which gives the focus back.
  const shareLibrary = useCallback(
    (subdir: string, libraryName: string, close: (setClosed: () => void) => void) => {
      setShareError('')
      void run(`knowledge:own:${subdir}`, () => setKnowledgeLibrary.mutateAsync(
        { agent: name!, enabled: true, name: libraryName, subdir },
      ).then(() => {
        close(() => {
          setShareFormOpen(false)
          setRenamingSubdir(null)
        })
        setLibraryNameDraft('')
        setLibrarySubdirDraft('')
      }), {
        onFail: (e) => setShareError(e instanceof Error ? e.message : 'Failed to share library'),
      })
    },
    [name, setKnowledgeLibrary, run],
  )

  // Un-share ONE library. With consumers attached the caller routes through
  // a type-to-confirm first (unshareTarget) — the server detaches them all
  // and tears their mirror subtrees down (v1 warns, never blocks).
  const unshareLibrary = useCallback(
    (subdir: string) => {
      void run(`knowledge:own:${subdir}`, () => setKnowledgeLibrary.mutateAsync(
        { agent: name!, enabled: false, subdir },
      ), { failTitle: 'The library was not unshared' })
    },
    [name, setKnowledgeLibrary, run],
  )

  // Flipping into OR out of Shared only changes chat-history grouping (one
  // shared list ↔ per-user lists), so it gets a type-to-confirm. Every other
  // transition saves immediately.
  const onSelectMode = (next: VisibilityMode) => {
    if (next === mode) return
    const crossesShared = (mode === 'shared_only') !== (next === 'shared_only')
    setSwitchNotice(null)
    if (crossesShared) {
      setSwitchPeople(null)
      setSwitchError(null)
      setPendingMode(next)
    } else saveMode(next)
  }

  // Shared only takes the editor role to chat: switching into it removes the
  // viewer and contributor rows, which the dialog names (the users list, read
  // while it is open) and the PATCH confirms exactly. Saved only when the
  // server agrees: a 409 means the rows changed, and the dialog shows the
  // fresh list to confirm again.
  const { data: agentUsers, isLoading: usersLoading, isError: usersFailed } = useAgentUsers(name || '', {
    enabled: pendingMode === 'shared_only' && canManage,
  })
  // The server's list, exactly: an admin's row is inert (they act as admin)
  // and is neither named nor removed.
  const losing = switchPeople ?? (agentUsers || [])
    .filter((p) => !allowedOnSharedOnly(p.role) && !isPlatformAdmin(p.platform_role))
  // Until the list is read the dialog cannot say who loses access; a failed
  // read may still confirm (the server answers with the list to check).
  const listPending = pendingMode === 'shared_only' && !switchPeople && usersLoading
  const confirmSharedOnly = () => {
    const cols = columnsOf('shared_only')
    setSwitchError(null)
    switchMode.mutate(
      { name: name!, collaborative: cols.collaborative, default_scope: cols.default_scope,
        confirm_removals: losing.map((p) => p.sub) },
      {
        onSuccess: (row: { shared_only_switch?: SharedOnlySwitchResult }) => {
          setCollaborative(cols.collaborative)
          setDefaultScope(cols.default_scope)
          setPendingMode(null)
          setSwitchPeople(null)
          const r = row?.shared_only_switch
          const notes: string[] = []
          if (r?.not_removed?.length) {
            notes.push(`${r.not_removed.length} viewer or contributor assignment(s) were kept. `
              + 'They were added during the switch, or their removal failed. An admin can change them in Admin, Users.')
          }
          if (r?.default_cleared) notes.push('The role new users are attached with was cleared.')
          setSwitchNotice(notes.length ? notes.join(' ') : null)
          queryClient.invalidateQueries({ queryKey: ['agent-users', name] })
          queryClient.invalidateQueries({ queryKey: ['admin-users'] })
          if (user?.sub && r?.removed?.includes(user.sub)) void refreshUser()
          markSaved('visibility_mode')
        },
        onError: (e) => {
          const fresh = e instanceof AgentUpdateError ? e.sharedOnlyPeople : null
          if (fresh) {
            setSwitchPeople(fresh)
            setSwitchError('Check who loses access and confirm again: the list above is the current one.')
          } else {
            setSwitchError(e.message)
          }
        },
      },
    )
  }

  // The agent's enabled engines, in the catalog's engine order.
  const enabledEngines = orderedEngines(layers).filter(e => executionPaths.includes(e.name))
  // The catalog has answered: the effort and mode effects below may
  // reconcile a stored value against it. Before that every list is empty
  // and a "not offered" verdict would be a guess that gets SAVED.
  const catalogLoaded = layers !== undefined && enabledEngines.length > 0
  // Grouped, ordered options for the Default Model picker — one <optgroup>
  // per enabled engine. The blank option = "auto", which the SERVER resolves
  // (see autoModel below).
  const modelGroups = enabledEngines
    .map(e => ({
      path: e.name,
      label: engineLabel(e),
      // Drop the per-engine "System Default" placeholder (empty value) — the
      // top-level Auto option already covers "let the platform decide".
      // Tier order inside an engine: the list a person scans is the ranking.
      models: e.models
        .filter(m => m.value && m.label !== 'System Default')
        .map((m, i) => ({ m, i }))
        .sort((a, b) => (a.m.tier || 99) - (b.m.tier || 99) || a.i - b.i)
        .map(({ m }) => m),
    }))
    .filter(g => g.models.length > 0)
  // What "Auto" runs: the PRIMARY engine's resolved default as the catalog
  // serves it (`auto_model` — the declared default, or the fall-down when it
  // is disabled or the pool cannot serve it), with its display name. Rendered,
  // never re-derived: the old "first model of the first engine" guess named
  // the top tier for an agent that ran Opus 5. The served list's row supplies
  // the XHigh/ultra flags when it carries the model; a model the list
  // filtered out (the catalog's provider filter is not the resolver's) still
  // gets its name and no flags.
  const primaryEngine = layers?.[executionPath]
  const autoModelId = primaryEngine?.auto_model || ''
  const autoModel = autoModelId
    ? primaryEngine?.models.find(m => m.value === autoModelId)
      ?? { value: autoModelId, label: primaryEngine?.auto_model_label || autoModelId }
    : undefined

  // Interactive-CLI per-agent default-mode control visibility: only when the
  // agent's DEFAULT model runs on an engine with a native TUI
  // (`runtime.supports_interactive_pty`) THAT THIS AGENT USES. An engine
  // without one has nothing to run interactively, so the control is hidden
  // (mirrors the resolver + back-end gate). The engine intersection matters:
  // a local model served by two engines is listed under both, which used to
  // show the control on an agent whose only engine has no TUI.
  const defaultModelIsCliLayer = !!defaultModel && enabledEngines.some(e =>
    runsInteractive(e) && e.models.some(m => m.value === defaultModel)
  )

  // A stored interactive default that the control no longer offers (the
  // agent moved to Direct LLM, or the model changed) is reset — the resolver
  // would run -p anyway, but the row must not keep claiming otherwise.
  // The row is corrected in render; each correction is saved once, for the
  // agent it was read from: the page stays mounted across a route from one
  // agent's config to another's, and a correction never lands on the next.
  const [execModeResets, setExecModeResets] = useState({ agent: name, n: 0 })
  if (catalogLoaded && canManage && defaultExecutionMode && defaultModel && !defaultModelIsCliLayer) {
    setDefaultExecutionMode('')
    setExecModeResets((w) => ({ agent: name, n: w.n + 1 }))
  }
  useEffect(() => {
    if (execModeResets.n > 0 && execModeResets.agent === name) save('default_execution_mode', '')
  }, [execModeResets, save, name])

  // The Default Effort ladder is the union of the enabled engines' declared
  // levels, trimmed to what the chosen model's provider takes and gated per
  // model where the provider says the row's flag decides (lib/effort). The
  // listings are every (engine, row) pair that carries the model — the same
  // model can sit under two engines, and either's offer counts. Auto ('')
  // lists the primary engine's resolved row when the served list has it; the
  // flagless fallback of the "Auto — label" option is a name, not a listing.
  const effortLadderLevels = effortLadder(enabledEngines)
  const effortListings: EffortListing[] = defaultModel
    ? enabledEngines.flatMap(e => e.models.filter(m => m.value === defaultModel).map(model => ({ engine: e, model })))
    : (() => {
        const hit = primaryEngine && autoModelId ? primaryEngine.models.find(m => m.value === autoModelId) : undefined
        return hit && primaryEngine ? [{ engine: primaryEngine, model: hit }] : []
      })()
  const offeredEfforts = offeredEffortLevels(effortLadderLevels, effortListings, enabledEngines)
  // What the select shows: the stored value when it is offered, else the
  // nearest offered level below it (a stored xhigh on a model without the
  // flag shows High, a stored max on a provider whose ladder tops at xhigh
  // shows XHigh — the level the wire already sent).
  const shownEffort = coerceEffort(defaultEffort, offeredEfforts, effortLadderLevels)

  // A stored effort the control no longer offers is written back as what it
  // shows, so the dropdown and the DB never disagree — only once the catalog
  // has answered (an empty list before it loads is not "not offered").
  const [effortWrites, setEffortWrites] = useState({ agent: name, n: 0, value: '' })
  if (catalogLoaded && canManage && defaultEffort && shownEffort !== defaultEffort) {
    setDefaultEffort(shownEffort)
    setEffortWrites((w) => ({ agent: name, n: w.n + 1, value: shownEffort }))
  }
  useEffect(() => {
    if (effortWrites.n > 0 && effortWrites.agent === name) save('default_effort', effortWrites.value)
  }, [effortWrites, save, name])

  const handleDelete = () => {
    deleteAgent.mutateAsync({ name: name!, confirm_slug: name! })
      .then(() => navigate('/agents'))
      .catch(toastError('The agent was not deleted'))
  }

  if (isLoading) return <p className="text-sm text-secondary">Loading...</p>

  const agentRole = name ? user?.agent_roles?.[name] : undefined
  const isReadOnly = !canManage  // editor + viewer: read-only

  // Department-compiled delegation edges, keyed by target. Rendered as
  // locked (checked + disabled) rows and NEVER included in the PUT payload —
  // the department compiler owns those edges server-side.
  const compiledByTarget = new Map(
    (delegationData?.compiled ?? []).map((e) => [e.target, e] as const),
  )
  // The selected department's own wiring, so the row says what the locked
  // "via" rows below will contain.
  const assignedDept = (departments ?? []).find((d) => d.id === departmentId)

  // Shared-knowledge mutation gate: platform admin/creator AND page-editable
  // (a creator who doesn't manage this agent is read-only here, matching the
  // backend's manager requirement for creators).
  const canMutateKnowledge = canWireKnowledge && !isReadOnly
  // Libraries this agent could still attach: every promoted library minus
  // its own and the (source, subdir) pairs already attached.
  const attachedPairs = new Set(
    (knowledgeData?.attachments ?? []).map((a) => libKey(a.source_agent, a.subdir)),
  )
  const attachableLibraries = (knowledgeLibraries ?? []).filter(
    (l) => l.source_agent !== name && !attachedPairs.has(libKey(l.source_agent, l.subdir)),
  )

  // The share form opens where it was invoked: under the header for a new
  // share, under the library's row for a rename.
  const closeShareForm = () => {
    setShareFormOpen(false)
    setRenamingSubdir(null)
    setShareError('')
  }
  return (
    <div className="space-y-6">
      {isReadOnly && (
        <div className="bg-status-warning-bg border border-status-warning-border rounded-card px-4 py-3 text-xs text-status-warning-fg">
          <strong>Read-only.</strong> Agent settings are owner-only.{' '}
          {agentRole === ROLE.EDITOR
            ? 'As an editor you can work on the agent\'s shared workspace and files. An owner sets how the agent behaves: its prompt, MCPs, knowledge and default scope.'
            : agentRole === ROLE.CONTRIBUTOR
              ? 'As a contributor you can add and edit files in the agent\'s shared workspace. An owner sets how the agent behaves: its prompt, MCPs, knowledge and default scope.'
            : agentRole === ROLE.VIEWER
              ? 'As a viewer you can read the agent\'s workspace, knowledge and settings. Only owners can change them.'
              : 'You do not have manager access to this agent.'}
        </div>
      )}
      {canManage && info?.template_update?.update_available && (
        <div
          className="bg-status-info-bg border border-status-info-border rounded-card px-4 py-3 text-xs text-status-info-fg flex flex-wrap items-center justify-between gap-2"
          data-testid="template-update-banner"
        >
          <span>
            <strong>Version {info.template_update.catalog_version}</strong> of this agent's template is available
            {info.template_update.installed_version ? `, and you have ${info.template_update.installed_version}` : ''}.
            {!info.template_update.compat_ok ? ' It needs a newer OtoDock.' : ' What you changed stays. The update shows what it changes before it runs.'}
          </span>
          <Button
            variant="primary" size="xs"
            onClick={() => setShowTemplateUpdate(true)}
            disabled={!info.template_update.compat_ok}
          >
            Update
          </Button>
        </div>
      )}
      {showTemplateUpdate && name && (
        <AgentUpdateModal open agentSlug={name} onClose={() => setShowTemplateUpdate(false)} />
      )}
      {/* Settings */}
      <div className={`${CARD} p-4`}>
        <p className="text-xs font-semibold text-secondary uppercase mb-4">Agent Configuration</p>
        {/* divide-y draws a subtle separator between every setting; the child
            padding utilities give each row consistent breathing room. */}
        <div className="divide-y divide-subtle [&>*]:py-4 [&>*:first-child]:pt-0 [&>*:last-child]:pb-0">
          {/* Display Name */}
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
            <div>
              <p className="text-sm font-medium text-primary">
                Display Name
                <InfoTip label="Display Name">Human-readable agent name</InfoTip>
                <SaveState state={stateOf('display_name')} />
              </p>
            </div>
            <div className="flex items-center gap-2">
              <Input
                type="text"
                value={displayName}
                onChange={(e) => setDisplayName(e.target.value)}
                onBlur={() => {
                  if (displayName && displayName !== info?.display_name) {
                    save('display_name', displayName)
                  }
                }}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    (e.target as HTMLInputElement).blur()
                  }
                }}
                className="max-w-48 sm:w-48"
              />
            </div>
          </div>

          {/* Slug (read-only) */}
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
            <div>
              <p className="text-sm font-medium text-primary">
                Slug
                <InfoTip label="Slug">Unique identifier, read-only</InfoTip>
              </p>
            </div>
            <span className="px-2.5 py-1.5 text-sm text-secondary font-mono bg-surface-muted rounded-control">
              {name}
            </span>
          </div>

          {/* Template (read-only): the community template the agent came
              from and the version it runs — always, not only when an update
              exists, so a manager knows what they have. */}
          {info?.community_template && (
            <div
              className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4"
              data-testid="template-row"
            >
              <div>
                <p className="text-sm font-medium text-primary">
                  Template
                  <InfoTip label="Template">
                    The community template this agent came from. A newer version shows above when the community list has one.
                  </InfoTip>
                </p>
              </div>
              <span className="px-2.5 py-1.5 text-sm text-secondary font-mono bg-surface-muted rounded-control">
                {info.community_template.startsWith('local:') ? 'local template' : info.community_template}
                {' · '}
                {info.community_template_version ? `version ${info.community_template_version}` : 'version unknown'}
              </span>
            </div>
          )}
          {canManage && name && info?.community_template && <PersonaRow name={name} />}

          {/* Description */}
          <div className="flex flex-col gap-2">
            <div className="flex items-center justify-between">
              <div>
                <p className="text-sm font-medium text-primary">
                  Description
                  <InfoTip label="Description">What this agent does, shown on cards and to other agents</InfoTip>
                  <SaveState state={stateOf('description')} />
                </p>
              </div>
            </div>
            <textarea
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              onBlur={() => {
                if (description !== (info?.description || '')) {
                  save('description', description)
                }
              }}
              rows={2}
              placeholder="e.g., Manages smart home devices, cameras, and automations"
              className={`${FIELD} ${FIELD_BORDER} ${FIELD_REGULAR} resize-none`}
            />
          </div>

          {/* Agent Color */}
          <div className="flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
            <div>
              <p className="text-sm font-medium text-primary">
                Agent Color
                <InfoTip label="Agent Color">Color for cards and chat avatar</InfoTip>
                <SaveState state={stateOf('color')} />
              </p>
            </div>
            <div className="flex items-center gap-2">
              <div className="flex gap-1.5 flex-wrap justify-end">
                {COLOR_PRESETS.map(({ hex, name }) => (
                  <button
                    key={hex}
                    title={name}
                    onClick={() => {
                      setAgentColor(hex)
                      save('color', hex, back((i) => setAgentColor(i.color || '')))
                    }}
                    className={`w-6 h-6 rounded-full border-2 transition-all ${
                      agentColor === hex
                        ? 'border-action scale-110'
                        : 'border-transparent hover:scale-105'
                    }`}
                    style={{ backgroundColor: hex }}
                  />
                ))}
              </div>
            </div>
          </div>

          <EngineRows
            back={back}
            defaultModel={defaultModel}
            executionPaths={executionPaths}
            executionTarget={executionTarget}
            isAdmin={isAdmin}
            isReadOnly={isReadOnly}
            layers={layers}
            localOnlyEngines={localOnlyEngines}
            machines={machines}
            primaryEngine={primaryEngine}
            remoteMachinesAvailable={remoteMachinesAvailable}
            save={save}
            setDefaultModel={setDefaultModel}
            setExecutionPath={setExecutionPath}
            setExecutionPaths={setExecutionPaths}
            setExecutionTarget={setExecutionTarget}
            setLocalOnlyEngines={setLocalOnlyEngines}
            stateOf={stateOf}
            targetMachine={targetMachine}
          />

          <DepartmentRow
            assignedDept={assignedDept}
            canAssignDepartment={canAssignDepartment}
            departmentId={departmentId}
            departmentLevelId={departmentLevelId}
            departments={departments}
            isReadOnly={isReadOnly}
            saveDepartment={saveDepartment}
            stateOf={stateOf}
          />

          <ModelRows
            autoModel={autoModel}
            back={back}
            defaultExecutionMode={defaultExecutionMode}
            defaultModel={defaultModel}
            defaultModelIsCliLayer={defaultModelIsCliLayer}
            interactiveTerminalEnabled={interactiveTerminalEnabled}
            modelGroups={modelGroups}
            offeredEfforts={offeredEfforts}
            save={save}
            setDefaultEffort={setDefaultEffort}
            setDefaultExecutionMode={setDefaultExecutionMode}
            setDefaultModel={setDefaultModel}
            shownEffort={shownEffort}
            stateOf={stateOf}
          />

          {/* Visibility & workspace — the four modes (collaborative × default
              scope). Replaces the old Default-Scope dropdown + Internal toggle;
              `default_scope` still drives tasks / notifications / triggers /
              meetings / memory. */}
          <div className="flex flex-col gap-3">
            <div className="flex items-start justify-between gap-4">
              <div>
                <p className="text-sm font-medium text-primary">
                  Visibility and workspace
                  <InfoTip label="Visibility and workspace">
                    Who shares this agent's files, chats and memory. It also sets the
                    default scope for its tasks, notifications, triggers and meetings.
                  </InfoTip>
                  <SaveState state={stateOf('visibility_mode')} />
                </p>
              </div>
            </div>

            {isReadOnly ? (
              <div className={`${CARD_BORDERED} px-3 py-2`}>
                <p className="text-sm font-medium text-primary">{MODE_LABEL[mode]}</p>
                <p className="text-xs text-tertiary mt-0.5">{MODE_SUMMARY[mode]}</p>
              </div>
            ) : (
              <>
                <div className="space-y-3">
                  {MODE_GROUPS.map((group) => (
                    <fieldset key={group.label} className="space-y-1.5">
                      <legend className="text-xs font-semibold text-secondary mb-1">
                        {group.label}
                      </legend>
                      {group.modes.map((m) => {
                        const selected = mode === m
                        return (
                          <label
                            key={m}
                            className={`flex items-start gap-2.5 rounded-control border px-3 py-2 cursor-pointer transition-colors ${
                              selected
                                ? 'border-subtle bg-action-subtle'
                                : 'border-subtle hover:bg-surface-hover'
                            }`}
                          >
                            <input
                              type="radio"
                              name="visibility-mode"
                              checked={selected}
                              onChange={() => onSelectMode(m)}
                              className="mt-0.5 accent-action"
                            />
                            <span className="min-w-0">
                              <span className="block text-sm font-medium text-primary">{MODE_LABEL[m]}</span>
                              <span className="block text-xs text-tertiary">{MODE_OPTION_HINT[m]}</span>
                            </span>
                          </label>
                        )
                      })}
                    </fieldset>
                  ))}
                </div>
                <p className="text-xs text-secondary">{MODE_SUMMARY[mode]}</p>
                {switchNotice && <p className="text-xs text-status-warning-fg">{switchNotice}</p>}
              </>
            )}
            {info && <TeamAccountSwitch name={name!} info={info} mode={mode} canManage={canManage} />}
          </div>

          {/* Admin Only — admin users only */}
          {isAdmin && (
            <SettingRow
              label="Admin Only"
              info="Restrict access to admin users"
              save={stateOf('admin_only')}
            >
              <Switch
                aria-label="Admin only"
                checked={adminOnly}
                onChange={(v) => {
                  setAdminOnly(v)
                  save('admin_only', v, back((i) => setAdminOnly(i.admin_only ?? false)))
                }}
              />
            </SettingRow>
          )}

          {/* Default for new users — admin only.
              Non-admin managers don't see this; flipping it affects every
              platform user (auto-attach at signup), so it's a platform-admin
              policy decision, not a per-agent-manager one. */}
          {isAdmin && (
            <div className="flex flex-col gap-2">
              <SettingRow
                label="Default for new users"
                description="Every newly-created user is auto-attached to this agent with the chosen role."
                info="Existing users are unaffected. Admin-only."
                save={stateOf('default_for_new_users_role')}
              >
                <Switch
                  aria-label="Default for new users"
                  checked={dfnuEnabled}
                  onChange={(v) => {
                    // A Shared-only agent takes editor or above: turning the
                    // default on there starts from editor, never a lower role.
                    const role = v && mode === 'shared_only' && !allowedOnSharedOnly(dfnuRole)
                      ? ROLE.EDITOR : dfnuRole
                    setDfnuEnabled(v)
                    setDfnuRole(role)
                    void run('default_for_new_users_role', () => setDefaultForNewUsers.mutateAsync(
                      { agent: name!, enabled: v, role: v ? role : null },
                    ), {
                      failTitle: 'The default for new users was not saved',
                      revert: revertDfnu,
                    })
                  }}
                />
              </SettingRow>
              <div className={`flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between sm:gap-4 ${dfnuEnabled ? '' : 'opacity-40'}`}>
                <p className="text-xs text-secondary">Role assigned at auto-attach</p>
                <Select
                  value={dfnuRole}
                  disabled={!dfnuEnabled}
                  onChange={(e) => {
                    const v = e.target.value as AgentRole
                    setDfnuRole(v)
                    if (dfnuEnabled) {
                      void run('default_for_new_users_role', () => setDefaultForNewUsers.mutateAsync(
                        { agent: name!, enabled: true, role: v },
                      ), {
                        failTitle: 'The default for new users was not saved',
                        revert: revertDfnu,
                      })
                    }
                  }}
                  className="sm:w-auto"
                >
                  {/* A Shared-only agent takes editor or above; a lower default
                      stored before the switch shows, marked, and cannot be picked. */}
                  {(mode !== 'shared_only' || dfnuRole === ROLE.VIEWER) && (
                    <option value={ROLE.VIEWER} disabled={mode === 'shared_only'}>
                      {mode === 'shared_only'
                        ? 'Viewer: not for a Shared-only agent'
                        : 'Viewer: read-only, recommended for personal assistants'}
                    </option>
                  )}
                  {(mode !== 'shared_only' || dfnuRole === ROLE.CONTRIBUTOR) && (
                    <option value={ROLE.CONTRIBUTOR} disabled={mode === 'shared_only'}>
                      {mode === 'shared_only'
                        ? 'Contributor: not for a Shared-only agent'
                        : 'Contributor: writes the shared workspace, nothing as the agent'}
                    </option>
                  )}
                  <option value={ROLE.EDITOR}>Editor: shared workspace edits and agent-scope automations</option>
                  <option value={ROLE.MANAGER}>Manager: full configuration access</option>
                </Select>
              </div>
            </div>
          )}
        </div>
      </div>

      {/* Memory — managers + admins. Rows gate on the mode's available scopes. */}
      <MemorySection name={name!} mode={mode} />

      {/* How long the agent keeps its history: an admin's, shown to managers. */}
      <HistorySection name={name!} />


      <DelegationTargetsCard
        compiledByTarget={compiledByTarget}
        delegationData={delegationData}
        isReadOnly={isReadOnly}
        name={name}
        run={run}
        selectedTargets={selectedTargets}
        setDelegationTargets={setDelegationTargets}
        setSelectedTargets={setSelectedTargets}
        stateOf={stateOf}
      />

      {/* External identities — managers; near the end, never the last card
          (Shared Knowledge follows for every manager). */}
      <ExternalIdentitiesSection name={name!} />

      <SharedKnowledgeCard
        attachKnowledgeLibrary={attachKnowledgeLibrary}
        attachPick={attachPick}
        attachWritable={attachWritable}
        attachableLibraries={attachableLibraries}
        attachmentWritable={attachmentWritable}
        canMutateKnowledge={canMutateKnowledge}
        closeShareForm={closeShareForm}
        detachKnowledgeLibrary={detachKnowledgeLibrary}
        knowledgeData={knowledgeData}
        libraryNameDraft={libraryNameDraft}
        librarySubdirDraft={librarySubdirDraft}
        name={name}
        renamingSubdir={renamingSubdir}
        run={run}
        setAttachPick={setAttachPick}
        setAttachWritable={setAttachWritable}
        setAttachmentWritable={setAttachmentWritable}
        setLibraryNameDraft={setLibraryNameDraft}
        setLibrarySubdirDraft={setLibrarySubdirDraft}
        setRenamingSubdir={setRenamingSubdir}
        setShareError={setShareError}
        setShareFormOpen={setShareFormOpen}
        setUnshareTarget={setUnshareTarget}
        shareButtonRef={shareButtonRef}
        shareError={shareError}
        shareFolders={shareFolders}
        shareFormOpen={shareFormOpen}
        shareLibrary={shareLibrary}
        shareOverlap={shareOverlap}
        stateOf={stateOf}
        unshareLibrary={unshareLibrary}
      />

      {/* What the agent may use: the last card, collapsed; managers only. */}
      <ToolLimitsSection name={name!} />

      {/* Danger Zone — admin only */}
      {isAdmin && (
        <div className={`${CARD} border-2 border-status-danger-border p-4`}>
          <p className="text-xs font-semibold text-status-danger-fg uppercase mb-2">Danger Zone</p>
          <div className="flex items-center justify-between">
            <div>
              <p className="text-sm font-medium text-primary">Delete this agent</p>
              <p className="text-xs text-tertiary">Once deleted, this cannot be undone.</p>
            </div>
            <Button variant="danger" onClick={() => setDeleteModalOpen(true)}>
              Delete Agent
            </Button>
          </div>
        </div>
      )}

      {deleteModalOpen && (
        <StrongConfirmModal
          title="Delete Agent"
          description="This will permanently delete the agent and all its data."
          confirmWord={name!}
          confirmLabel="Delete Agent"
          busyLabel="Deleting..."
          onConfirm={handleDelete}
          onCancel={() => setDeleteModalOpen(false)}
          isPending={deleteAgent.isPending}
        />
      )}

      <StopSharingDialog
        name={name}
        setUnshareTarget={setUnshareTarget}
        unshareLibrary={unshareLibrary}
        unshareTarget={unshareTarget}
      />

      {/* Shared-only flip confirmation. Existing chats are never deleted; only
          which chats a user sees changes (one shared list ↔ per-user lists). */}
      {pendingMode && (
        <StrongConfirmModal
          title={`Switch to ${MODE_LABEL[pendingMode]}?`}
          description={
            pendingMode === 'shared_only' ? (
              <>
                In <strong>Shared only</strong>, everyone assigned to this agent shares
                one workspace and <strong>one chat history</strong>. Each person will
                see everybody's conversations. Existing per-user chats are kept but stop
                appearing in the chat list. New chats are shared.
              </>
            ) : (
              <>
                Leaving <strong>Shared only</strong> gives each person their own chats
                again. The existing shared conversations are kept but stop appearing in
                the chat list. New chats are per-user.
              </>
            )
          }
          extra={pendingMode === 'shared_only' && (losing.length > 0 || switchError || listPending || usersFailed) ? (
            <div className="text-sm text-primary">
              {listPending && <p className="text-xs text-tertiary">Loading who loses access…</p>}
              {usersFailed && !switchPeople && (
                <p className="text-xs text-tertiary">
                  The list of assignments could not be read: confirming asks the server for it.
                </p>
              )}
              {losing.length > 0 && (
                <>
                  <p className="mb-1">
                    Shared only takes the <strong>editor</strong> role or above to chat, so
                    {' '}{losing.length === 1 ? 'this person loses' : `these ${losing.length} people lose`}
                    {' '}their assignment to this agent:
                  </p>
                  <ul className="max-h-40 overflow-y-auto rounded-card border border-subtle px-3 py-1.5 text-xs">
                    {losing.map((p) => (
                      <li key={p.sub} className="flex justify-between gap-2 py-0.5">
                        <span className="truncate">{p.name}</span>
                        <span className="shrink-0 text-tertiary">{roleLabel(p.role)}</span>
                      </li>
                    ))}
                  </ul>
                </>
              )}
              {switchError && <p className="mt-2 text-xs text-status-danger-fg">{switchError}</p>}
            </div>
          ) : undefined}
          confirmWord="CONFIRM"
          confirmLabel="Switch mode"
          destructive={pendingMode === 'shared_only' && losing.length > 0}
          isPending={switchMode.isPending}
          confirmDisabled={listPending}
          onCancel={() => { setPendingMode(null); setSwitchPeople(null); setSwitchError(null) }}
          onConfirm={() => {
            if (pendingMode === 'shared_only') {
              confirmSharedOnly()
              return
            }
            saveMode(pendingMode)
            setPendingMode(null)
          }}
        />
      )}
    </div>
  )
}

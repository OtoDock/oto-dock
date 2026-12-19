/**
 * What the template panels say about the apps and checks a template brings:
 * the line that counts and names them, who gets each app with its own
 * program said in the same sentence (always in view where the approval is:
 * the yes covers it), and the approval's own sentence. The store reads the
 * catalog's entries, the install dialogs the preview's rows: both fit here.
 */

import type { PinnedApp } from '../../api/apps'
import type { PreviewApp, PreviewCheck } from '../../api/communityAgents'
import { SCOPE } from '../visibility'

/** An app as the panels read it: the install preview's row, or the catalog's
 *  own entry in the store (no manifest row, a line of description). */
export type TemplateApp = Pick<PreviewApp, 'slug' | 'title' | 'visibility'> & Partial<Omit<PreviewApp, 'row'>> & {
  row?: PinnedApp
  description?: string
  /** The store: the catalog's picture of the app, shown under Details beside its line. */
  picture?: string
  change?: 'new' | 'changed' | 'same'
}

/** A check as the panels read it. */
export type TemplateCheck = Pick<PreviewCheck, 'name' | 'description'> & Partial<PreviewCheck>

/** "A", "A and B", "A, B and C". */
export function namesInProse(names: string[]): string {
  if (names.length <= 1) return names[0] ?? ''
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}

export function appsCountLine(apps: TemplateApp[]): string {
  return `${apps.length === 1 ? '1 app' : `${apps.length} apps`}: ${namesInProse(apps.map(a => a.title))}`
}

/** A check's description is a sentence or two: the line counts them, Details names them. */
export function checksCountLine(checks: TemplateCheck[]): string {
  return checks.length === 1 ? '1 check' : `${checks.length} checks`
}

/** What Details says of an app whose manifest asks for nothing. */
export function appAsksNothing(app: TemplateApp): string {
  return app.row?.has_server || app.adds_server
    ? 'It asks for nothing beyond its own page and its program.'
    : 'It asks for nothing beyond its own page.'
}

/** Who gets the app, and its own program when it brings one, as one sentence. */
export function appWhoSentence(app: TemplateApp): string {
  const program = app.adds_server ? ', with its own program on your OtoDock' : ''
  const who = app.visibility === SCOPE.USER
    ? `Every member of this agent gets their own ${app.title}${program}.`
    : `${app.title} is shared by everyone who uses this agent${program}.`
  return app.owner_approval ? `${who} Each member approves their own copy.` : who
}

/** A catalog app's kind in a few words: one copy the team shares, or one
 *  copy for each member. */
export function appKindWords(kind: 'agent' | 'user'): string {
  return kind === SCOPE.USER ? 'One for each member' : 'One for the team'
}

/** A catalog app's kind on its badge: Shared for the team's one copy,
 *  Personal for one copy for each member. */
export function appKindBadge(kind: 'agent' | 'user'): string {
  return kind === SCOPE.USER ? 'Personal' : 'Shared'
}

/** The confirm before a manager removes a catalog app from an agent: a
 *  team's app stays on the agent, each member keeps their copy of a
 *  member's app, and neither follows the catalog again. */
export function catalogRemoveSentence(kind: 'agent' | 'user', title: string, agentName: string): string {
  return kind === SCOPE.USER
    ? `Each member keeps ${title} with its data. It gets no more updates, and new members do not get it.`
    : `${title} stays on ${agentName} with its data. It gets no more updates from the community.`
}

/** The catalog app dialog's checkbox, by the copies the app has. A team's
 *  app has one copy, the team's. Of an app for each member, `everyone`
 *  approves every copy (an admin, or a manager updating a version OtoDock's
 *  catalog check proved), `own` the presser's copy, each member theirs; an
 *  app that acts as its owner (`ownerApproval`) is approved by each member
 *  whoever consented, an admin too. */
export function catalogApprovalSentence(scope: 'everyone' | 'own', kind: 'agent' | 'user', ownerApproval = false): string {
  if (kind !== SCOPE.USER) return 'Approve it for the team.'
  return scope === 'everyone' && !ownerApproval
    ? 'Approve it for everyone who gets a copy.'
    : 'Approve your own copy. Members approve theirs.'
}

export function appChangeSentence(app: TemplateApp): string {
  if (app.change === 'new') return 'New in this version.'
  if (app.change === 'changed') return 'Changed in this version.'
  return ''
}

/** Whether an update's tick approves every member's copy of one of `apps`:
 *  the box says every member (an admin, or a manager updating a version
 *  OtoDock's catalog check proved) and an app for each member needs no
 *  owner's own approval. The update dialogs then show what each app may do
 *  from the start. */
export function tickReachesEveryMember(scope: 'everyone' | 'own', apps: TemplateApp[]): boolean {
  return scope === 'everyone' && apps.some(a => a.visibility === SCOPE.USER && !a.owner_approval)
}

/** The update's refusal when its box promised every member and the
 *  version could not be checked when the person pressed: the server's
 *  sentence, word for word. */
export const SCOPE_CHANGED = 'This version could not be checked now. Open the update again.'

/** The checkbox's sentence. `everyone` approves for every member (an admin,
 *  or a manager updating a version OtoDock's catalog check proved); `own` for
 *  the presser and the agent (a department's agents), and each member
 *  approves their own copy. */
export function approvalSentence(scope: 'everyone' | 'own', agents = 1): string {
  return scope === 'everyone'
    ? 'Approve for every member.'
    : `Approve for you and the ${agents === 1 ? 'agent' : 'agents'}. Each member approves their own copy.`
}

/** The line under the checkbox: what happens to an app without the tick.
 *  An update asks only for an app whose new version can do more; an install
 *  or a department puts each app on its card. */
export function approvalHint(kind: 'install' | 'update', ticked = true): string {
  if (kind === 'update') return 'Without the tick, an app that changes what it can do waits for approval.'
  return ticked ? 'Unticked, each app waits for approval on its card.' : 'Each app will wait for approval on its card.'
}

/** A department's one line for the apps and checks of all its agents. */
export function appsAndChecksCountLine(apps: TemplateApp[], checks: TemplateCheck[]): string {
  const a = apps.length === 1 ? '1 app' : `${apps.length} apps`
  if (!checks.length) return a
  if (!apps.length) return checksCountLine(checks)
  return `${a} and ${checksCountLine(checks)}`
}

/** Said in view when apps are counted together: how many bring their own program. */
export function appsServerCountSentence(apps: TemplateApp[]): string {
  const n = apps.filter(a => a.adds_server).length
  if (!n) return ''
  if (apps.length === 1) return 'It comes with its own program on your OtoDock.'
  if (n === apps.length) return 'Each comes with its own program on your OtoDock.'
  return n === 1 ? 'One of them comes with its own program on your OtoDock.'
    : `${n} of them come with their own program on your OtoDock.`
}

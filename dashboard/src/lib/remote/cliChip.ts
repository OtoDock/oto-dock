// Version-annotated CLI chips for the machine cards: append the version the
// satellite's pin reconcile actually resolved, and flag drift from the
// platform's pinned version. Pure so the mismatch logic is unit-testable.

import type { EngineDescriptor } from '../../api/engineDescriptor'
import { engineLabel } from '../engines'

export interface CliChipInfo {
  label: string
  mismatch: boolean
  title?: string
}

export function cliChipInfo(
  cliName: string,
  cliStatus?: Record<string, { version?: string | null; path?: string | null }>,
  pins?: Record<string, string>,
  // capabilities.installed_clis names → cli_status/cli_pins keys (bin names),
  // from the engine descriptors (lib/engines installedCliBinaries).
  binaries: Record<string, string> = {},
): CliChipInfo {
  const key = binaries[cliName]
  const version = (key && cliStatus?.[key]?.version) || null
  if (!version) {
    // Old satellite / pre-reconcile window / unknown CLI name — plain chip.
    return { label: cliName, mismatch: false }
  }
  const pin = (key && pins?.[key]) || ''
  const mismatch = !!pin && version !== pin
  return {
    label: `${cliName} ${version}`,
    mismatch,
    title: mismatch ? `Platform pin: ${pin}` : undefined,
  }
}

/** The engines a machine runs whose program neither of its reports has: each
 *  of its `engines` whose CLI is not in `installed_clis` (read at its sign-in)
 *  and has no path in `cli_status` (sent after each pin check, which may
 *  install it), by label, in the machine's order. An engine with no CLI, and a
 *  satellite that names no engines, give none. */
export function missingEnginePrograms(
  engines: string[] | undefined,
  installedClis: string[] | undefined,
  layers: Record<string, EngineDescriptor> | undefined,
  cliStatus?: Record<string, { version?: string | null; path?: string | null }>,
): string[] {
  const have = new Set(installedClis ?? [])
  return (engines ?? []).flatMap(name => {
    const d = layers?.[name]
    const cli = d?.runtime.installed_name
    const found = (cli && have.has(cli)) || !!cliStatus?.[d?.runtime.binary ?? '']?.path
    return d && cli && !found ? [engineLabel(d)] : []
  })
}

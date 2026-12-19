/** The sentence a machine's card shows while install ahead installs tools. */
import { listNames } from '../format'

export function machineToolsSentence(installing: string[]): string {
  return installing.length === 1
    ? `Installing ${installing[0]}.`
    : `Installing ${installing.length} tools: ${listNames(installing)}.`
}

import type { KeptPersonaText } from '../api/communityAgents'

/** The community's text of a persona, as its row names it. */
export function partLine(version: string): string {
  return `The community's text, version ${version}`
}

/** An earlier community text, as a person reads it. */
export function keptLabel(k: KeptPersonaText): string {
  return partLine(k.version)
}

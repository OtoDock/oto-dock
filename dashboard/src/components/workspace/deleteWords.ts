// The warning after a delete when the Recover bin kept no copy of some files
// (the API's `recover_bin_skipped`: a flag for one file, a count for a folder).

/** How many of a delete's files the Recover bin kept no copy of. */
export function filesWithNoCopy(answer: unknown): number {
  const skipped = (answer as { recover_bin_skipped?: unknown } | null)?.recover_bin_skipped
  if (skipped === true) return 1
  return typeof skipped === 'number' && skipped > 0 ? skipped : 0
}

/** The warning's words: one file deleted alone, or a count of a larger delete. */
export function noCopyWarning(count: number, single: boolean): string {
  if (single) return 'The deleted file has no copy in the Recover bin.'
  return count === 1
    ? '1 of the deleted files has no copy in the Recover bin.'
    : `${count} of the deleted files have no copy in the Recover bin.`
}

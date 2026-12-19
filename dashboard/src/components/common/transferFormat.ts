// The numbers beside a byte-transfer bar (TransferBar): the percent done
// and the size label, shared by the workspace transfers and the
// composer's attachment chips.

export function pct(sent: number, total: number): number {
  if (!total) return 0
  return Math.min(100, Math.round((sent / total) * 100))
}

/** A limit: a whole number of GB reads in GB ("2 GB"), any other in the
 *  size label's own form, so a file's size beside it stays told apart. */
export function fmtLimit(bytes: number, other: (b: number) => string = fmtSize): string {
  const gb = bytes / (1024 * 1024 * 1024)
  return Number.isInteger(gb) && gb > 0 ? `${gb} GB` : other(bytes)
}

export function fmtSize(bytes: number): string {
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`
  if (bytes < 1024 * 1024 * 1024) return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
  return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`
}

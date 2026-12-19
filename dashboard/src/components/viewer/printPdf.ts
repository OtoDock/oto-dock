import { inAppShell } from '../../lib/nativeBridge'
import { SAY } from './viewerSource'

// Printing is the browser's own: its PDF viewer prints the file as it is, its
// lines and its page sizes, which pictures of the pages would not. The viewer
// hands it the bytes it already reads, in a tab of their own with no opener.
// The type is fixed, so no browser opens the tab as anything but a PDF.

const PDF_TYPE = 'application/pdf'

/** How long the tab's address lives: a reload of the tab needs it. */
const ADDRESS_MS = 10 * 60_000

/** On a computer whose browser shows a PDF by itself. On a phone a person
 * downloads the file and prints it from the phone's own viewer. */
export function canPrint(): boolean {
  if (typeof window === 'undefined' || inAppShell()) return false
  return !!window.matchMedia?.('(pointer: fine)').matches && navigator.pdfViewerEnabled === true
}

/** The tab a print opens, from the press itself (a tab opened later is a
 * pop-up); null when the browser refused it. */
export function printTab(): Window | null {
  const tab = window.open('', '_blank')
  if (!tab) return null
  tab.opener = null
  tab.document.body.textContent = SAY.opening
  return tab
}

/** Whether the tab is still as the print opened it. */
function waiting(tab: Window): boolean {
  try {
    return !tab.closed && tab.location.href === 'about:blank'
  } catch {
    // On another site: its address is not ours to read.
    return false
  }
}

/** Show a PDF's bytes in the tab. A tab the person closed or took elsewhere
 * meanwhile is left, and the tab goes when the bytes do not come. */
export async function printIn(tab: Window, bytes: Promise<Uint8Array>): Promise<boolean> {
  try {
    const data = await bytes
    if (!waiting(tab)) return true
    const url = URL.createObjectURL(new Blob([data as BlobPart], { type: PDF_TYPE }))
    setTimeout(() => URL.revokeObjectURL(url), ADDRESS_MS)
    tab.location.replace(url)
    return true
  } catch {
    if (waiting(tab)) tab.close()
    return false
  }
}

import type { PromptOptions } from '../ui/dialogs'
import type { PageLayout } from './pdfLayout'
import type { FileMark } from './pdfRanges'
import type { VisibleRect } from './useZoomPan'

/** CSS pixels per PDF point at 100 % (the printed size on a 96 dpi screen). */
export const PDF_UNIT = 96 / 72

/** A page's box in the viewer's content, at zoom 1, turned. */
export interface PdfPageBox { top: number; left: number; w: number; h: number }

/** What the PDF half says went wrong (the viewer's sentences). */
export type PdfProblem = 'brokenPdf' | 'needsPassword' | 'noStart' | 'unread' | 'gone' | 'denied' | 'tooLarge'
  /** A range came of another file: the viewer reads the file again, and says nothing. */
  | 'changed'

export interface PdfContentProps {
  /** The same-origin link, read with the person's sign-in. */
  link: string
  /** The file this revision reads in ranges; null reads the link whole, in
   * one answer. */
  file: FileMark | null
  name: string
  /** A new document to read at this link (a change of the file). */
  revision: number
  zoom: number
  visible: VisibleRect
  gesturing: boolean
  turns: number
  findOpen: boolean
  onCloseFind: () => void
  /** Where the find bar is drawn, outside the zoomed content. */
  findSlot: HTMLElement | null
  prompt: (options: PromptOptions) => Promise<string | null>
  onLayout: (layout: PageLayout) => void
  onReady: () => void
  /** How the document's bytes are read for a print, while it is open. */
  onBytes?: (read: (() => Promise<Uint8Array>) | null) => void
  onProblem: (problem: PdfProblem) => void
  /** Move the view so a page starts at its top. */
  scrollToPage: (page: PdfPageBox) => void
}

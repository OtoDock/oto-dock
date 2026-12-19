import { getFileExtension, getFileKind, type FileKind } from '../../lib/fileTypes'

/** What the viewer shows, each named once. */
export const VIEWER_KIND = { picture: 'picture', pdf: 'pdf' } as const
export type ViewerKind = typeof VIEWER_KIND[keyof typeof VIEWER_KIND]

/**
 * A file handed to the viewer. Each place hands the link its own Download
 * already uses, so the viewer opens no new road to a file and the link's own
 * check decides who sees it.
 */
export interface ViewerItem {
  /** The file's name: its kind, its type and the words. */
  name: string
  kind: ViewerKind
  /** A same-origin link, read with the person's own sign-in. */
  link?: string
  /** A picture by address on another host, or already in memory (`data:`,
   * `blob:`): shown as it is, never read again. */
  src?: string
  /** Read the link whole at once: a short-lived copy that a later download
   * may remove (a version of the document pane). */
  whole?: boolean
}

/** The file kinds the viewer shows, and as what. */
const SHOWN: Partial<Record<FileKind, ViewerKind>> = { image: VIEWER_KIND.picture, pdf: VIEWER_KIND.pdf }

/** The viewer's kind for a file name, or null when the viewer does not show it. */
export function viewerKind(name: string): ViewerKind | null {
  return SHOWN[getFileKind(name)] ?? null
}

/** A PDF this large is not opened: the person downloads it. */
export const MAX_PDF_BYTES = 256 * 1024 * 1024
/** A picture this large is not drawn: decoding it could end a phone's tab. */
export const MAX_PICTURE_BYTES = 64 * 1024 * 1024

/** Every picture the viewer shows, with its type (`IMAGE_EXTENSIONS`' list,
 * which the server's `preview.py` keeps too; a test holds the three equal). */
export const PICTURE_TYPES: Record<string, string> = {
  '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.gif': 'image/gif',
  '.svg': 'image/svg+xml', '.webp': 'image/webp', '.bmp': 'image/bmp', '.tif': 'image/tiff',
  '.tiff': 'image/tiff',
}

/** The pictures only some browsers draw. */
export const RARE_PICTURES: readonly string[] = ['.tif', '.tiff']

/** The type a picture's bytes are drawn as: the one its name gives, so an SVG
 * read from a download link (served as a file) still draws. */
export function pictureType(name: string): string {
  return PICTURE_TYPES[getFileExtension(name)] ?? 'application/octet-stream'
}

/** Whether a link is this install's own: the only kind the viewer reads (with
 * the person's sign-in). */
export function ownLink(url: string): boolean {
  try {
    const u = new URL(url, window.location.href)
    // A `blob:` address has the page's origin too: the protocol tells it apart.
    return u.protocol === window.location.protocol && u.origin === window.location.origin
  } catch {
    return false
  }
}

/** The sentences the viewer says. */
export const SAY = {
  opening: 'Opening…',
  gone: 'This file is no longer there.',
  denied: 'You cannot open this file.',
  unread: 'The file could not be read.',
  tooLarge: 'This file is too large to show here.',
  brokenPdf: 'This file could not be opened as a PDF.',
  brokenPicture: 'This picture could not be shown.',
  pictureUnsupported: 'This picture cannot be shown here.',
  noStart: 'The viewer could not start. Reload the page.',
  needsPassword: 'This PDF needs its password.',
  noText: 'No text to find in this PDF.',
  reading: 'Reading…',
  notPrinted: 'Not printed',
  noPrint: 'The PDF could not be opened for printing.',
  noTab: 'The browser did not open a tab. Allow pop-ups here to print.',
} as const

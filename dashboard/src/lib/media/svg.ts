// An SVG can carry script, so its bytes never get an address the browser can
// open as a document of this origin (a `blob:` one typed as SVG). It is drawn
// from a `data:` address, which has no origin, and saved as plain bytes.

const SVG_TYPE = 'image/svg+xml'

/** The address holds all the bytes: an SVG larger than this is not drawn. */
export const MAX_SVG_BYTES = 8 * 1024 * 1024

/** Whether a type is an SVG's, parameters aside. */
export function isSvgType(type: string): boolean {
  return type.split(';')[0].trim().toLowerCase() === SVG_TYPE
}

/** An SVG's address for an `<img>`: no origin, read once. */
export function svgAddress(bytes: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    if (bytes.size > MAX_SVG_BYTES) { reject(new Error('too large')); return }
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(reader.error ?? new Error('unread'))
    reader.readAsDataURL(new Blob([bytes], { type: SVG_TYPE }))
  })
}

/** The bytes of a file to save, with no type of their own: the address they
 * are saved from opens as no document, whatever the file is. */
export function savedBytes(blob: Blob): Blob {
  return new Blob([blob], { type: 'application/octet-stream' })
}

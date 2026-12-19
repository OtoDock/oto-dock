// One ResizeObserver for many elements: a long chat measures every person's
// message to fold it, and an observer each would run a callback round per
// element on every resize. Each element keeps its own callback, and the
// observer goes when the last element does.
const callbacks = new Map<Element, () => void>()
let observer: ResizeObserver | null = null

/** Calls `onResize` when `el` resizes, until the returned function runs.
 *  Nothing happens where the browser has no ResizeObserver. */
export function observeResize(el: Element, onResize: () => void): () => void {
  if (typeof ResizeObserver === 'undefined') return () => {}
  observer ??= new ResizeObserver((entries) => {
    for (const entry of entries) callbacks.get(entry.target)?.()
  })
  callbacks.set(el, onResize)
  observer.observe(el)
  return () => {
    callbacks.delete(el)
    observer?.unobserve(el)
    if (callbacks.size === 0) {
      observer?.disconnect()
      observer = null
    }
  }
}

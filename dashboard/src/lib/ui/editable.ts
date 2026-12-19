/** A field that takes typing: an input, a text area or an editable element.
 * A key the page binds stays out of it. */
export function isEditable(el: EventTarget | Element | null | undefined): el is HTMLElement {
  return !!el && (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement
    || (el instanceof HTMLElement && el.isContentEditable))
}

// A copy from the chat's messages. The browser's own copy carries the page's
// look, so the dark theme's white words on a dark box would land in an email.
// A copy of selected messages carries the same plain text, and HTML made new
// from what is selected: the structure a person reads, and no colour, no
// font, no style and no class.
//
// `data-copy` on an element says what it is to a copy: `messages`, the root
// of a list of messages; `skip`, the page's own furniture inside one; `text`,
// a button whose words belong to the sentence around it.

import { browserOnWindows } from '../hostOs/os'
import { isWebHref } from '../safeUrl'
import { isEditable } from '../ui/editable'

const ROOT = '[data-copy="messages"]'
// The page's furniture. A picture, an icon or a frame holds no word, so it goes by itself.
const DROPPED = 'button:not([data-copy="text"]), [data-copy="skip"], [aria-hidden="true"], [role="status"], select, textarea'

const tags = (names: string) => new Set(names.split(' '))
// The elements that become themselves, bare: the marks inside a line, the
// lines, the items that hold lines or blocks, the boxes that hold items.
const MARKS = tags('A B CODE DEL EM I S STRONG')
const LINES = tags('H1 H2 H3 H4 H5 H6 P')
const ITEMS = tags('LI TD TH')
const BOXES = tags('BLOCKQUOTE OL TABLE TBODY THEAD TR UL')
// Elements of a line that only give their words. Any other element is a block
// of the page: its loose words become paragraphs.
const SPANS = tags('ABBR BUTTON KBD LABEL MARK SMALL SPAN SUB SUP TIME U')

const hasWords = (node: Node): boolean => !!node.textContent?.trim()
const isBlock = (node: Node): boolean =>
  node instanceof Element && node.nodeName !== 'BR' && !MARKS.has(node.nodeName)

/** One range of the selection, read into bare nodes of an inert document. */
class Cleaner {
  readonly range: Range
  readonly doc: Document

  constructor(range: Range, doc: Document) {
    this.range = range
    this.doc = doc
  }

  /** What the range holds of a root, with the list, the table or the marks it
   *  sits in. Inside one paragraph, heading, item or cell it is words alone. */
  within(root: Element): Node[] {
    const { commonAncestorContainer: common } = this.range
    const at = root.contains(common) ? common : root
    const el = at instanceof Element ? at : at.parentElement!
    const dropped = el.closest(DROPPED)
    if (dropped && root.contains(dropped)) return []
    if (el.closest('pre')) {
      // A word of a line of code stays in its line.
      const words = this.words(at)
      return words.includes('\n') ? [this.codeBlock(words)] : [this.codeBlock(words).firstChild!]
    }
    let kids = at instanceof Element ? this.under(at) : this.line(this.words(at), el)
    for (let up = el; up !== root && !LINES.has(up.tagName) && !ITEMS.has(up.tagName); up = up.parentElement!) {
      if (MARKS.has(up.tagName) || BOXES.has(up.tagName)) kids = this.kept(up, kids)
    }
    return kids
  }

  /** Loose words between blocks: a paragraph where `wrap` says so. Blank ones
   *  (the line ends between the page's elements) go. */
  runs(kids: Node[], wrap: boolean): Node[] {
    const out: Node[] = []
    let run: Node[] = []
    const close = () => {
      if (run.some(hasWords)) out.push(...(wrap ? [this.make('p', run)] : run))
      run = []
    }
    for (const kid of kids) {
      if (!isBlock(kid)) {
        run.push(kid)
        continue
      }
      close()
      out.push(kid)
    }
    close()
    return out
  }

  private make(tag: string, kids: Node[]): HTMLElement {
    const el = this.doc.createElement(tag)
    el.append(...kids)
    return el
  }

  private selected(node: Node): Node[] {
    return [...node.childNodes].filter((child) => this.range.intersectsNode(child))
  }

  /** The selected words under a node, exactly. */
  private words(node: Node): string {
    if (!(node instanceof Text)) return this.selected(node).map((child) => this.words(child)).join('')
    const { startContainer, startOffset, endContainer, endOffset } = this.range
    return node.data.slice(node === startContainer ? startOffset : 0, node === endContainer ? endOffset : undefined)
  }

  private codeBlock(words: string): HTMLElement {
    return this.make('pre', [this.make('code', [this.doc.createTextNode(words)])])
  }

  /** Words as the page shows them inside `el`: its line breaks and indents
   *  where it keeps them, else one line. */
  private line(words: string, el: Element): Node[] {
    if (!words) return []
    const text = (s: string) => this.doc.createTextNode(s)
    if (!/^(pre|break)/.test(getComputedStyle(el).whiteSpace)) return [text(words.replace(/[\t\n\r ]+/g, ' '))]
    return words.split('\n').flatMap((part, i) => [
      ...(i ? [this.make('br', [])] : []),
      ...(part ? [text(part.replace(/\t/g, '    ').replace(/^ | (?= )/g, '\u00a0'))] : []),
    ])
  }

  private under(el: Element): Node[] {
    return this.selected(el).flatMap((child) => {
      if (child instanceof Text) return this.line(this.words(child), el)
      return child instanceof HTMLElement ? this.element(child) : []
    })
  }

  private element(el: HTMLElement): Node[] {
    const tag = el.tagName
    if (el instanceof HTMLInputElement && el.type === 'checkbox') {
      return [this.doc.createTextNode(el.checked ? '☑' : '☐')]
    }
    if (el.matches(DROPPED) || getComputedStyle(el).display === 'none') return []
    if (tag === 'BR' || tag === 'HR') return [this.make(tag, [])]
    if (tag === 'PRE') {
      const words = this.words(el)
      return words ? [this.codeBlock(words)] : []
    }
    const kids = this.under(el)
    if (SPANS.has(tag)) return kids
    return [MARKS, LINES, ITEMS, BOXES].some((set) => set.has(tag)) ? this.kept(el, kids) : this.runs(kids, true)
  }

  private kept(el: Element, kids: Node[]): Node[] {
    const tag = el.tagName
    if (MARKS.has(tag) || LINES.has(tag)) {
      // A link drawn as a card holds blocks: their words, in one line.
      const line = kids.flatMap((kid) => (isBlock(kid) ? [...kid.childNodes, this.doc.createTextNode(' ')] : [kid]))
      if (!line.some(hasWords)) return MARKS.has(tag) ? line : []
      const out = this.make(tag, line)
      if (tag !== 'A') return [out]
      const href = el.getAttribute('href') ?? ''
      if (!isWebHref(href) && !href.startsWith('mailto:')) return line
      out.setAttribute('href', href)
      return [out]
    }
    const inside = this.runs(kids, false)
    // An empty cell keeps the cells after it in their columns.
    if (!inside.some(hasWords) && tag !== 'TD' && tag !== 'TH') return []
    const out = this.make(tag, inside)
    if (el instanceof HTMLOListElement) {
      const first = [...el.children].findIndex((item) => this.range.intersectsNode(item) && this.words(item).trim())
      const start = el.start + Math.max(0, first)
      if (start !== 1) out.setAttribute('start', String(start))
    }
    return [out]
  }
}

/** The selection's text as the browser's own copy writes it. `toString()`
 *  alone applies the page's capitals (a table's head); the `copying` class
 *  turns them off for the call (index.css). */
function plainText(selection: Selection): string {
  const page = document.documentElement
  page.classList.add('copying')
  const text = selection.toString().replace(/\u00a0/g, ' ')
  page.classList.remove('copying')
  return browserOnWindows() ? text.replace(/\r?\n/g, '\r\n') : text
}

/** The document's `copy` listener. A selection in a field, or with no word in
 *  the messages, is the browser's. */
export function copyMessages(e: ClipboardEvent): void {
  if (e.defaultPrevented || !e.clipboardData || isEditable(e.target)) return
  const selection = document.getSelection()
  if (!selection || selection.isCollapsed) return
  const roots = [...document.querySelectorAll(ROOT)]
  const ranges = Array.from({ length: selection.rangeCount }, (_, i) => selection.getRangeAt(i))
  const doc = document.implementation.createHTMLDocument('')
  for (const range of ranges) {
    const cleaner = new Cleaner(range, doc)
    for (const root of roots) {
      if (!range.intersectsNode(root)) continue
      const kids = cleaner.within(root)
      doc.body.append(...(ranges.length > 1 || kids.some(isBlock) ? cleaner.runs(kids, true) : kids))
    }
  }
  const found = hasWords(doc.body)
  // Furniture alone, a message's time say: its words, with none of its look.
  if (!found && !roots.some((root) => ranges.some((range) => root.contains(range.commonAncestorContainer)))) return
  e.clipboardData.setData('text/plain', plainText(selection))
  if (found) e.clipboardData.setData('text/html', doc.body.innerHTML)
  e.preventDefault()
}

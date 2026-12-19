/**
 * A copy from the chat's messages (`lib/chat/cleanCopy.ts`): the browser's
 * own plain text, and HTML with the structure a person reads and nothing of
 * the page's look or furniture. Everything else is left to the browser.
 */
import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import BgCommandInfo from '@/components/chat/BgCommandInfo'
import ChatMessages from '@/components/chat/ChatMessages'
import { ChatFileProvider } from '@/components/chat/media/ChatFileContext'
import DisplayUrl from '@/components/chat/media/DisplayUrl'
import MarkdownContent from '@/components/chat/markdown/MarkdownContent'
import PlanView from '@/components/chat/plan/PlanView'
import SubagentInfo from '@/components/chat/SubagentInfo'
import ToolActivity from '@/components/chat/ToolActivity'
import { copyMessages } from '@/lib/chat/cleanCopy'

const NBSP = ' '

/** Messages on the page, and a field outside them. */
function page(messages: string) {
  document.body.innerHTML = `<p id="above">above</p><div id="root" data-copy="messages">${messages}</div>`
    + '<p id="below">below</p><textarea id="field">typed</textarea>'
}

const $ = (selector: string) => document.querySelector(selector) as HTMLElement
/** The text node a selector's element starts with. */
const words = (selector: string) => {
  const walk = document.createTreeWalker($(selector), NodeFilter.SHOW_TEXT)
  return walk.nextNode() as Text
}

/** Selects from one place to another (a text's offset, or an element's child). */
function select(start: Node, from: number, end: Node, to: number) {
  document.getSelection()!.setBaseAndExtent(start, from, end, to)
}
const selectAll = (selector = '#root') => document.getSelection()!.selectAllChildren($(selector))

/** Presses copy on the selection: what lands on the clipboard, null where
 *  the event is left to the browser. */
function copy(target: EventTarget = document.body): { html?: string; text?: string } | null {
  const data: Record<string, string> = {}
  const e = new Event('copy', { bubbles: true, cancelable: true })
  Object.defineProperty(e, 'clipboardData', { value: { setData: (type: string, v: string) => { data[type] = v } } })
  target.dispatchEvent(e)
  if (!e.defaultPrevented) {
    expect(data).toEqual({})
    return null
  }
  return { html: data['text/html'], text: data['text/plain'] }
}
const copied = (messages: string, selector?: string) => {
  page(messages)
  selectAll(selector)
  return copy()?.html
}

beforeEach(() => { document.addEventListener('copy', copyMessages) })
afterEach(() => {
  vi.restoreAllMocks()
  document.removeEventListener('copy', copyMessages)
  document.getSelection()?.removeAllRanges()
  document.body.innerHTML = ''
})

describe('the structure a person reads', () => {
  it.each([
    ['paragraphs and line breaks', '<p>one</p><p>two<br>three</p>'],
    ['headings', '<h1>a</h1><h2>b</h2><h3>c</h3><h4>d</h4><h5>e</h5><h6>f</h6><p>g</p>'],
    ['bold, italic and struck', '<p>a <strong>b</strong> <em>c</em> <del>d</del> <b>e</b> <i>f</i> <s>g</s></p><p>h</p>'],
    ['lists, nested too', '<ul><li>a</li><li>b<ul><li>c</li></ul></li></ul><ol><li>d</li></ol>'],
    ['a list that starts at four', '<ol start="4"><li>a</li><li>b</li></ol><p>c</p>'],
    ['links', '<p><a href="https://a.b/c?d=1&amp;e">x</a> <a href="mailto:a@b.c">y</a></p><p>z</p>'],
    ['a table', '<table><thead><tr><th>a</th><th></th></tr></thead><tbody><tr><td>b</td><td><code>c</code></td></tr></tbody></table>'],
    ['a quote', '<blockquote><p>a</p><p>b</p></blockquote><p>c</p>'],
    ['code', '<p>run <code>npm ci</code></p><pre><code>a\n  b</code></pre>'],
    ['a rule', '<p>a</p><hr><p>b</p>'],
  ])('%s', (_name, html) => {
    expect(copied(html)).toBe(html)
  })

  it('a loose list and the line ends between the page\'s elements leave no blank paragraph', () => {
    expect(copied('<p>a\nb</p>\n<ul>\n<li>\n<p>c</p>\n</li>\n<li>d <b>e</b>\n<i>f</i></li>\n</ul>\n'))
      .toBe('<p>a b</p><ul><li><p>c</p></li><li>d <b>e</b> <i>f</i></li></ul>')
  })

  it('the page\'s own blocks become paragraphs, and add nothing around blocks', () => {
    expect(copied('<div><div><span>The</span> <span>name</span></div><section><p>a</p>loose</section></div>'))
      .toBe('<p>The name</p><p>a</p><p>loose</p>')
  })

  it('a person\'s line breaks and indents are kept where the page shows them', () => {
    expect(copied('<p style="white-space:pre-wrap">one\n  two  three\n\n\tfour</p><p>five</p>'))
      .toBe('<p>one<br>&nbsp; two&nbsp; three<br><br>&nbsp;&nbsp;&nbsp; four</p><p>five</p>')
  })

  it('a code block is its exact text, through the colours of its words', () => {
    const code = 'def f(x):\n    return  x &lt; 2\n\n'
    expect(copied('<div class="code-block-wrapper"><div data-copy="skip"><span>python</span><button>Copy</button></div>'
      + '<pre style="background:#1e1e1e"><code style="white-space:pre"><span style="color:#569cd6">def</span> '
      + '<span>f</span>(x):\n    <span style="color:red">return</span>  x &lt; 2\n\n</code></pre></div>'))
      .toBe(`<pre><code>${code}</code></pre>`)
  })

  it('a found word\'s mark and a task\'s box are words', () => {
    expect(copied('<p>wor<mark data-search-index="0">d</mark>s</p><ul><li><input type="checkbox" checked disabled> done</li>'
      + '<li><input type="checkbox" disabled> open</li></ul>'))
      .toBe('<p>words</p><ul><li>☑ done</li><li>☐ open</li></ul>')
  })
})

describe('nothing of the page', () => {
  const DARK = '<div class="dark bg-surface-page" style="color:#fff;background:#000;font-family:Inter">'
    + '<h2 class="font-display" style="color:white">Title</h2>'
    + '<p class="text-primary" style="color:rgb(255,255,255);background-color:rgb(0,0,0)" id="x" onclick="y()" data-z="1" dir="auto">'
    + 'a <strong style="color:#fff" class="t">b</strong> <a href="https://a.b" class="text-link" target="_blank" rel="noopener" style="color:#7af">c</a> '
    + '<font color="white">d</font></p>'
    + '<table class="min-w-full" bgcolor="black"><tbody><tr class="even:bg"><td style="text-align:right" align="right">e</td></tr></tbody></table></div>'

  it('no colour, background, font, style, class or any other attribute', () => {
    expect(copied(DARK)).toBe('<h2>Title</h2><p>a <strong>b</strong> <a href="https://a.b">c</a> d </p>'
      + '<table><tbody><tr><td>e</td></tr></tbody></table>')
    expect(copied(DARK)).not.toMatch(/style|class|color|#|rgb|font/i)
  })

  it.each([
    ['a button', '<button>Copy</button>'],
    ['an icon', '<svg><title>icon</title><text>icon</text></svg>'],
    ['a picture', '<img src="/v1/x.png" alt="a photo">'],
    ['a frame', '<iframe srcdoc="x"></iframe>'],
    ['a field', '<input value="x"><textarea>x</textarea><select><option>x</option></select>'],
    ['a drawn mark', '<span aria-hidden="true">▶</span>'],
    ['a status', '<span role="status">Working…</span>'],
    ['a hidden word', '<span style="display:none">hidden</span>'],
    ['what is marked', '<div data-copy="skip"><span>14:05</span></div>'],
    ['a style and a script', '<style>p{color:red}</style><script type="x">1</script>'],
  ])('%s is dropped', (_name, html) => {
    expect(copied(`<p>a</p>${html}<p>b</p>`)).toBe('<p>a</p><p>b</p>')
  })

  it('a button that is a word of its sentence stays', () => {
    expect(copied('<p>see <button data-copy="text"><span aria-hidden="true">📄</span>notes/a.md</button> now</p><p>b</p>'))
      .toBe('<p>see notes/a.md now</p><p>b</p>')
  })

  it.each(['javascript:alert(1)', 'data:text/html,x', 'vbscript:x', '/chat/a/b', '#top', ''])('a link to "%s" is its words', (href) => {
    expect(copied(`<p>a <a href="${href}">b</a></p><p>c</p>`)).toBe('<p>a b</p><p>c</p>')
  })

  it('a link card is one link, with the words of its blocks', () => {
    expect(copied('<a href="https://a.b"><div><span aria-hidden="true">🔗</span><span>Title</span></div><p>About it</p></a>'))
      .toBe('<a href="https://a.b">Title About it </a>')
  })

  it('markup a person typed stays text', () => {
    expect(copied('<p>&lt;img src=x onerror=alert(1)&gt;</p><pre><code>&lt;b&gt;</code></pre>'))
      .toBe('<p>&lt;img src=x onerror=alert(1)&gt;</p><pre><code>&lt;b&gt;</code></pre>')
  })

  it('furniture alone is its plain words', () => {
    page('<div data-copy="skip"><p><span id="time">14:05</span></p></div><p>a</p>')
    select(words('#time'), 0, words('#time'), 5)
    expect(copy()).toEqual({ html: undefined, text: '14:05' })
  })
})

describe('a part of it', () => {
  it('words inside one paragraph, heading, item or cell bring no block, and keep their marks', () => {
    for (const block of ['<p id="b">', '<h2 id="b">', '<ul><li id="b">', '<table><tbody><tr><td id="b">', '<blockquote><p id="b">']) {
      page(`${block}one <strong id="s">two</strong> three`)
      select(words('#b'), 2, words('#s'), 2)
      expect(copy()?.html, block).toBe('e <strong>tw</strong>')
      select(words('#s'), 1, words('#s'), 2)
      expect(copy()?.html, block).toBe('<strong>w</strong>')
    }
  })

  it('part of a link, a bold word in it', () => {
    page('<p><a href="https://a.b">x <strong id="s">bold</strong></a> y</p>')
    select(words('#s'), 0, words('#s'), 2)
    expect(copy()?.html).toBe('<a href="https://a.b"><strong>bo</strong></a>')
  })

  it('part of two paragraphs are two paragraphs', () => {
    page('<p id="a">one two</p><p id="b">three four</p>')
    select(words('#a'), 4, words('#b'), 5)
    expect(copy()?.html).toBe('<p>two</p><p>three</p>')
  })

  it('a whole item, as a triple click selects it, keeps its list, with no blank item after it', () => {
    page('<ul><li id="a">one</li><li id="b">two</li></ul>')
    select(words('#a'), 0, $('#b'), 0)
    expect(copy()?.html).toBe('<ul><li>one</li></ul>')
  })

  it('a paragraph, a code block or a space that holds no selected word leaves nothing empty', () => {
    page('<p id="a">one<strong> </strong>two</p><p id="b">three</p><pre id="c"><code>four</code></pre>')
    select(words('#a'), 0, $('#b'), 0)
    expect(copy()?.html).toBe('<p>one two</p>')
    select(words('#a'), 0, $('#c'), 0)
    expect(copy()?.html).toBe('<p>one two</p><p>three</p>')
  })

  it('items of a list keep their list and their numbers', () => {
    page('<ol><li>1</li><li id="b">2</li><li id="c">3</li><li id="d">4</li></ol>')
    select(words('#c'), 0, words('#d'), 1)
    expect(copy()?.html).toBe('<ol start="3"><li>3</li><li>4</li></ol>')
    // The item the selection only touches the end of does not count.
    select(words('#b'), 1, words('#d'), 1)
    expect(copy()?.html).toBe('<ol start="3"><li>3</li><li>4</li></ol>')
  })

  it('items of a nested list bring that list alone', () => {
    page('<ul><li>a<ul><li id="b">b</li><li id="c">c</li></ul></li></ul>')
    select(words('#b'), 0, words('#c'), 1)
    expect(copy()?.html).toBe('<ul><li>b</li><li>c</li></ul>')
  })

  it('cells of a row keep their table', () => {
    page('<table><tbody><tr><td id="a">a</td><td id="b">b</td><td>c</td></tr></tbody></table>')
    select(words('#a'), 0, words('#b'), 1)
    expect(copy()?.html).toBe('<table><tbody><tr><td>a</td><td>b</td></tr></tbody></table>')
  })

  it('two paragraphs of a quote keep the quote', () => {
    page('<blockquote><p id="a">one</p><p id="b">two</p></blockquote>')
    select(words('#a'), 1, words('#b'), 2)
    expect(copy()?.html).toBe('<blockquote><p>ne</p><p>tw</p></blockquote>')
  })

  it('a word of a code block is code, its lines a block', () => {
    page('<pre><code id="c">one two\n  three</code></pre>')
    select(words('#c'), 4, words('#c'), 7)
    expect(copy()?.html).toBe('<code>two</code>')
    select(words('#c'), 4, words('#c'), 12)
    expect(copy()?.html).toBe('<pre><code>two\n  th</code></pre>')
  })

  it('a selection past the messages brings their part, and the whole plain text', () => {
    page('<p>one</p><p>two</p>')
    select(words('#above'), 2, words('#below'), 3)
    const got = copy()
    expect(got?.html).toBe('<p>one</p><p>two</p>')
    expect(got?.text).toContain('ove')
    expect(got?.text).toContain('bel')
  })

  it('several ranges are a paragraph each', () => {
    page('<p id="a">one two</p><p id="b">three</p>')
    const range = (node: Node, from: number, to: number) => {
      const r = document.createRange()
      r.setStart(node, from)
      r.setEnd(node, to)
      return r
    }
    const ranges = [range(words('#a'), 4, 7), range(words('#b'), 0, 2)]
    vi.spyOn(document, 'getSelection').mockReturnValue({
      isCollapsed: false, rangeCount: 2, getRangeAt: (i: number) => ranges[i], toString: () => 'twoth',
    } as unknown as Selection)
    expect(copy()?.html).toBe('<p>two</p><p>th</p>')
  })
})

describe('the plain text', () => {
  it('is the selection\'s, a hard space as a plain one', () => {
    page(`<p id="a">one${NBSP}two</p>`)
    select(words('#a'), 0, words('#a'), 7)
    expect(copy()?.text).toBe('one two')
  })

  it('is read with the page\'s capitals off, and only then', () => {
    page('<p id="a">one</p>')
    selectAll()
    const page0 = document.documentElement
    let during = false
    vi.spyOn(Selection.prototype, 'toString').mockImplementation(() => {
      during = page0.classList.contains('copying')
      return 'one'
    })
    copy()
    expect(during).toBe(true)
    expect(page0.classList.contains('copying')).toBe(false)
    const css = readFileSync(resolve(__dirname, '../../index.css'), 'utf8')
    expect(css).toMatch(/\.copying \* \{ text-transform: none !important; \}/)
  })

  it('has Windows line ends on Windows', () => {
    page('<pre><code id="c">a\nb</code></pre>')
    select(words('#c'), 0, words('#c'), 3)
    expect(copy()?.text).toBe('a\nb')
    vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 (Windows NT 10.0; Win64; x64)')
    expect(copy()?.text).toBe('a\r\nb')
  })
})

describe('left to the browser', () => {
  it('a selection outside the messages', () => {
    page('<p>a</p>')
    selectAll('#above')
    expect(copy()).toBeNull()
    // One that ends where the messages start holds none of their words.
    select(words('#above'), 0, $('#root'), 0)
    expect(copy()).toBeNull()
  })

  it('a copy in a field, whatever the page has selected', () => {
    page('<p>a</p><input id="answer" value="x">')
    selectAll()
    expect(copy($('#field'))).toBeNull()
    expect(copy($('#answer'))).toBeNull()
    expect(copy()).not.toBeNull()
  })

  it('no selection, and one another handler took', () => {
    page('<p id="a">a</p>')
    select(words('#a'), 1, words('#a'), 1)
    expect(copy()).toBeNull()
    selectAll()
    const took = (e: Event) => e.preventDefault()
    $('#root').addEventListener('copy', took)
    const data = vi.fn()
    const e = new Event('copy', { bubbles: true, cancelable: true })
    Object.defineProperty(e, 'clipboardData', { value: { setData: data } })
    $('#root').dispatchEvent(e)
    expect(data).not.toHaveBeenCalled()
  })
})

describe('where messages render', () => {
  const source = (path: string) => readFileSync(resolve(__dirname, '../..', path), 'utf8')

  it('each place marks its root, and both pages listen', () => {
    for (const path of ['components/chat/ChatMessages.tsx', 'pages/SharedChatPage.tsx']) {
      expect(source(path), path).toContain('data-copy="messages"')
    }
    expect(source('sharehost/main.ts')).toContain("'data-copy': 'messages'")
    for (const path of ['main.tsx', 'sharehost/main.ts']) {
      expect(source(path), path).toContain("document.addEventListener('copy', copyMessages)")
    }
  })

  it('a step\'s own line is furniture, what it opened is not', () => {
    const { container } = render(
      <div id="root" data-copy="messages">
        <SubagentInfo description="looks at it" subagentType="Explore" isActive={false} toolInput={{ prompt: 'look' }} toolResult="found" />
        <BgCommandInfo command="npm ci" isActive={false} toolInput={{ command: 'npm ci' }} toolResult="done" />
        <ToolActivity name="Read" summary="a file" status="done" toolInput={{ file_path: '/a' }} toolResult="text" />
      </div>,
    )
    selectAll()
    expect(copy()?.html).toBeUndefined()
    container.querySelectorAll<HTMLElement>('[data-copy="skip"]').forEach((head) => fireEvent.click(head))
    selectAll()
    const html = copy()?.html
    for (const opened of ['look', 'found', 'npm ci', 'done', '/a', 'text']) expect(html).toContain(opened)
    for (const head of ['looks at it', 'Explore', 'a file']) expect(html).not.toContain(head)
  })

  it('a file chip, a link card and a plan bring their words and none of their icons', () => {
    const { container } = render(
      <div id="root" data-copy="messages">
        <ChatFileProvider chatId="c1" agent="a"><MarkdownContent>{'See [notes](workspace/notes.md) now.'}</MarkdownContent></ChatFileProvider>
        <DisplayUrl url="https://a.b" title="Title" />
        <PlanView action="exit" toolInput={{ plan: 'Do **this**.' }} />
      </div>,
    )
    expect(container.querySelector('button')).not.toBeNull()
    selectAll()
    expect(copy()?.html).toBe('<p>See workspace/notes.md now.</p><p><a href="https://a.b">Title </a></p><p>Do <strong>this</strong>.</p>')
  })

  it('a chat copies as a person reads it', async () => {
    class ObserverStub { observe() {} unobserve() {} disconnect() {} }
    vi.stubGlobal('ResizeObserver', ObserverStub)
    vi.stubGlobal('IntersectionObserver', ObserverStub)
    // The one rule of the page's styles the copy reads here.
    const sheet = document.head.appendChild(document.createElement('style'))
    sheet.textContent = '.whitespace-pre-wrap { white-space: pre-wrap }'
    // Each step drawn on its own line, not folded in one button.
    localStorage.setItem('activity-display', 'detailed')
    const at = '2026-10-16T09:00:00+00:00'
    const reply = 'A **bold** word, a [link](https://a.b/c) and `code`.\n\n- one\n- two\n\n```python\nx = 1\n\nprint(x)\n```\n\n'
      + '| Name | Total |\n|---|---|\n| a | 1 |\n\nSee [the notes](workspace/notes.md).'
    const { container } = render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <ChatMessages agentName="a" agentDisplayName="Ada" onPermissionRespond={() => {}} messages={[
          { id: '1', role: 'user', createdAt: at, blocks: [{ type: 'text', content: 'hi\n  there' }] },
          { id: '2', role: 'assistant', createdAt: at, badge: 'meeting', blocks: [
            { type: 'text', content: reply },
            { type: 'tool', name: 'Read', toolId: 't1', summary: 'a file', status: 'done' },
            { type: 'metadata', durationMs: 1200, costUsd: 1.5 },
          ] },
        ]} />
      </QueryClientProvider>,
    )
    await act(async () => {})
    document.getSelection()!.selectAllChildren(container)
    expect(container.textContent).toContain('Reada file')
    expect(copy()?.html).toBe(
      '<p>hi<br>&nbsp; there</p><p>Ada</p><p>A <strong>bold</strong> word, a <a href="https://a.b/c">link</a> and <code>code</code>.</p>'
      + '<ul><li>one</li><li>two</li></ul><pre><code>x = 1\n\nprint(x)</code></pre>'
      + '<table><thead><tr><th>Name</th><th>Total</th></tr></thead><tbody><tr><td>a</td><td>1</td></tr></tbody></table>'
      + '<p>See workspace/notes.md.</p>',
    )
    localStorage.removeItem('activity-display')
    sheet.remove()
    vi.unstubAllGlobals()
  })
})

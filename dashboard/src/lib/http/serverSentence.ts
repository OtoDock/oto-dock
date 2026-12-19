// The one door a server's text passes to become words on a screen: it gets
// its capital and its full stop ("no such chat" reads "No such chat."). A
// caller that compares a text reads it raw, before the door (an ApiError's
// `detail`, a frame's `message`).

/** The proxy's answer to an error no route handled: words for nobody, so a
 * refusal carrying only these shows the caller's sentence instead. */
const UNHANDLED_ERROR_DETAIL = 'Internal Server Error'

/** A word that is no plain one: a code name, an address, a path, a number,
 * a name that carries its own capitals (macOS). It keeps its spelling, and a
 * mark set against it would read as part of it. */
const CODE_WORD = /[\d_./\\:@=<>{}*#$~|`]|\p{Ll}\p{Lu}/u
/** Commands and tools whose name starts in lower case. */
const LOWER_NAMES = new Set(['npm', 'npx', 'pnpm', 'pip', 'uv', 'git', 'gh', 'ssh'])
/** A hyphened word that is plain English (sign-in, read-only), not the code
 * name of a tool (display-mcp). */
const PLAIN_HYPHEN = /^\p{L}+(?:-(?:in|out|up|off|on|only|mail|step|time|wide|end|down|back|by|use))+$/iu
/** What a text may end with and need nothing after: a stop, a colon, a
 * comma, a dash, a closing quote or bracket, a mark that is no letter. */
const ENDS_IN_LETTER = /\p{L}$/u

const isCode = (word: string): boolean =>
  CODE_WORD.test(word) || LOWER_NAMES.has(word) || (word.includes('-') && !PLAIN_HYPHEN.test(word))

/** `text` with its capital and its full stop. One word is a code, several
 * lines or a JSON body is no sentence: both stay as they are. */
export function serverSentence(text: string): string {
  const said = text.trim()
  const words = said.split(/\s+/)
  if (words.length < 2 || /[\n\r]/.test(said) || /^[[{<]/.test(said)) return text
  const first = words[0].replace(/[,;]$/, '')
  const last = words[words.length - 1]
  const opened = /^\p{Ll}[\p{L}'’-]*$/u.test(first) && !isCode(first)
    ? said[0].toUpperCase() + said.slice(1) : said
  return ENDS_IN_LETTER.test(last) && !isCode(last) ? `${opened}.` : opened
}

/** The sentence a refusal's `detail` carries: the string, or an object
 * detail's `message`; '' when it carries none. */
export function detailSentence(detail: unknown): string {
  if (typeof detail === 'string') return detail && detail !== UNHANDLED_ERROR_DETAIL ? serverSentence(detail) : ''
  if (detail && typeof detail === 'object') {
    const m = (detail as { message?: unknown }).message
    if (typeof m === 'string' && m) return serverSentence(m)
  }
  return ''
}

"""Shell words as the shell reads them, for the command gate's floor.

The catastrophe floor (``auth/path_shell_floor.py``) reads command text. The shell
removes quotes, resolves escapes, decodes ``$'…'`` and expands brace groups
before a command runs, so a root written through any of them (``$'/'``,
``""/``, ``r''m``, ``/{,}``) is the bare root to the shell and a different
string to a pattern. ``words_view`` writes a command's words as their values,
so the floor can read the form the shell runs. The view is a second reading:
the raw text is always read too, and a view that cannot be built is no view.

Also here: the words a segment hands its command, without its redirections
(``command_words``), the recursive delete's matcher (``RootDelete``),
which reads the flag run token by token, the awk and sed program reader
(``program_effects``: what a program runs, writes and reads), the remote operand of ``rsync`` and ``scp`` (``remote_operand``), and
``rsync``'s arguments as rsync reads them (``rsync_words``: the remote shells
it runs, its ``--rsync-path`` commands, its operands).
"""

import functools
import posixpath
import re
import shlex
from typing import NamedTuple

from auth.path_shell_subst import (
    PLACEHOLDER_PREFIX,
    backtick_end,
    expansion_end,
    subst_end,
)

# Characters the view writes back inside single quotes: a value holding one
# would read as structure (a separator, a quote, an expansion) if written
# bare. A glob or tilde character that was quoted in the source is quoted
# again (``_GLOB``), so a literal ``*`` never reads as a glob.
_SPECIAL = frozenset(" \t\n'\"\\$`;&|<>()#")
_GLOB = frozenset("*?[]{}~")
_OPERATOR = frozenset(";&|<>()")
_BLANK = frozenset(" \t")
_MAX_BRACE_WORDS = 16
# A command's brace groups stand for at most this many names, all its words and
# segments together: past it the check reads none of its words.
_MAX_COMMAND_WORDS = 256

_ANSI_NAMED = {"a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n",
               "r": "\r", "t": "\t", "v": "\v", "\\": "\\", "'": "'", '"': '"', "?": "?"}
_HEX = "0123456789abcdefABCDEF"

# How a character of a word came to be: written bare, quoted or escaped, or
# given by a shell expansion (``$x``, ``${x}``, ``$(…)``, a backtick), whose
# value is known only when the command runs.
_PLAIN = 0
_QUOTED = 1
_EXPANDED = 2


class _Unreadable(Exception):
    """The text is not a complete shell form (an open quote), or holds a
    ``${…}`` whose first closing brace stands inside a quote it opened."""


def _ansi_c(s: str, i: int) -> tuple[str, int, bool]:
    """``s[i]`` follows ``$'``. Return the decoded value, the index past the
    closing quote, and whether the string holds an escaped quote (``\\'``).
    The string ends where bash's reader ends it: each backslash pairs with
    the next character, and the first quote left alone closes it. The value
    ends at its first NUL, as in bash, where ``$'/\\0x'`` is ``/``."""
    n = len(s)
    j = i
    escaped_quote = False
    while j < n and s[j] != "'":
        if s[j] == "\\":
            escaped_quote = escaped_quote or s[j + 1:j + 2] == "'"
            j += 2
        else:
            j += 1
    if j >= n:
        raise _Unreadable
    return _ansi_c_value(s[i:j]).split("\0", 1)[0], j + 1, escaped_quote


def _holds_escaped_quote(expansion: str) -> bool:
    """``expansion`` (``${…}``) holds an ANSI-C string with an escaped
    quote, which bash reads as one inside the expansion's word."""
    k = expansion.find("$'")
    while k >= 0:
        try:
            _value, end, escaped = _ansi_c(expansion, k + 2)
        except _Unreadable:
            return "\\'" in expansion[k:]
        if escaped:
            return True
        k = expansion.find("$'", end)
    return False


def _ansi_c_value(body: str) -> str:
    """The value of an ANSI-C string's text between its quotes."""
    out: list[str] = []
    i, n = 0, len(body)
    while i < n:
        c = body[i]
        if c != "\\" or i + 1 >= n:
            out.append(c)
            i += 1
            continue
        e = body[i + 1]
        i += 2
        if e in _ANSI_NAMED:
            out.append(_ANSI_NAMED[e])
        elif e in "01234567":
            j = i
            while j < n and j < i + 2 and body[j] in "01234567":
                j += 1
            out.append(chr(int(body[i - 1:j], 8) & 0xFF))
            i = j
        elif e in "xuU":
            width = {"x": 2, "u": 4, "U": 8}[e]
            j = i
            while j < n and j < i + width and body[j] in _HEX:
                j += 1
            if j == i:
                out.append("\\" + e)
            else:
                code = int(body[i:j], 16)
                out.append(chr(code) if code <= 0x10FFFF else "\ufffd")
                i = j
        elif e == "c" and i < n:
            out.append(chr(ord(body[i]) & 0x1F))
            i += 1
        else:
            out.append("\\" + e)
    return "".join(out)


def _ends_inside_a_quote(text: str, quoted: bool) -> bool:
    """``text``, the start of a ``${…}`` up to its first closing brace,
    leaves a quote open: a double quote, and outside double quotes
    (``quoted`` false) a single quote and an ANSI-C string too."""
    double = single = False
    k, n = 0, len(text)
    while k < n:
        c = text[k]
        if single:
            single = c != "'"
        elif c == "\\":
            k += 1
        elif c == '"':
            double = not double
        elif c == "$" and text[k + 1:k + 2] == "'" and not quoted and not double:
            # An ANSI-C string: a backslash escapes inside it.
            k += 2
            while k < n and text[k] != "'":
                k += 2 if text[k] == "\\" else 1
            if k >= n:
                return True
        elif c == "'" and not quoted and not double:
            single = True
        k += 1
    return double or single


def _expansion_end(s: str, i: int, quoted: bool = False, asked: list[int] | None = None) -> int:
    """``s[i]`` is an unquoted (or, ``quoted``, a double-quoted) ``$`` that
    does not open ``$'`` or ``$"``. Return the index past the expansion,
    copied verbatim by the caller: a substitution, ``${…}`` or a parameter
    name. A ``${…}`` ends where ``expansion_end`` says when it closes and
    is marked nothing. Else, and inside a region already asked (``asked``
    holds its end), it ends at its first closing brace, and one whose
    first closing brace stands inside a quote it opened is not read
    (``_Unreadable``)."""
    n = len(s)
    if i + 1 < n and s[i + 1] == "(":
        return subst_end(s, i)[0]
    if i + 1 < n and s[i + 1] == "{":
        if asked is None or i >= asked[0]:
            expansion = expansion_end(s, i, quoted)
            if asked is not None:
                asked[0] = expansion.end
            if expansion.closed and not expansion.marked:
                return expansion.end
        j = s.find("}", i + 2)
        if j >= 0 and _ends_inside_a_quote(s[i + 2:j], quoted):
            # Bash reads on past this brace, to the one after the quote: the
            # words and redirections after it would be read as quoted text.
            raise _Unreadable
        return n if j < 0 else j + 1
    j = i + 1
    if j < n and (s[j].isalnum() or s[j] == "_") and not s[j].isdigit():
        while j < n and (s[j].isalnum() or s[j] == "_"):
            j += 1
        return j
    return min(j + 1, n)


def _opens_expansion(s: str, i: int) -> bool:
    """``s[i]`` is a ``$`` that the shell expands: a parameter's name or
    number, ``${``, ``$(`` or a special parameter. Any other ``$`` stays a
    ``$`` in the word's value."""
    return i + 1 < len(s) and (s[i + 1].isalnum() or s[i + 1] in "_{(@*#?-$!")


def _double_quoted(s: str, i: int, word: list[tuple[str, int]],
                   expansions: list[tuple[int, int, bool]] | None = None,
                   asked: list[int] | None = None) -> int:
    """``s[i]`` follows an opening ``"``. Append the quoted value to
    ``word`` (every character quoted, an expansion marked as one) and return
    the index past the closing quote. Each ``${…}`` read goes into
    ``expansions`` as (start, end, inside double quotes)."""
    n = len(s)
    while i < n:
        c = s[i]
        if c == '"':
            return i + 1
        if c == "\\" and i + 1 < n:
            e = s[i + 1]
            if e == "\n":
                i += 2
                continue
            if e in '$`"\\':
                word.append((e, _QUOTED))
                i += 2
                continue
            word.append(("\\", _QUOTED))
            i += 1
            continue
        if c == "$" and i + 1 < n and s[i + 1] not in "\"'":
            end = _expansion_end(s, i, True, asked)
            if expansions is not None and s.startswith("${", i):
                expansions.append((i, end, True))
            how = _EXPANDED if _opens_expansion(s, i) else _QUOTED
            word.extend((ch, how) for ch in s[i:end])
            i = end
            continue
        if c == "`":
            end = backtick_end(s, i)[0]
            word.extend((ch, _EXPANDED) for ch in s[i:end])
            i = end
            continue
        word.append((c, _QUOTED))
        i += 1
    raise _Unreadable


def _brace_words(word: list[tuple[str, int]], cap: int = _MAX_BRACE_WORDS) -> list[list[tuple[str, int]]]:
    """The words a word's brace groups give, as bash expands them before the
    command runs (``/{,}`` is ``/ /``, ``f{1..3}`` is ``f1 f2 f3``); the word
    itself when it has no group, holds a pair the check does not read, or
    gives more than ``cap`` words."""
    reading = _read_braces(word)
    if reading is None or not reading.groups or reading.names > cap:
        return [word]
    return _write_braces(reading.nodes, word)


# A sequence's bounds: a bound past 18 digits is no number the check reads.
_SEQUENCE = re.compile(r"(-?\d{1,18})\.\.(-?\d{1,18})(?:\.\.(-?\d{1,18}))?|([A-Za-z])\.\.([A-Za-z])(?:\.\.(-?\d{1,18}))?")
# A count of words stops growing here: far past any limit, and no number of its size is written.
_COUNT_CAP = 1 << 40


def _sequence_bounds(m: re.Match[str]) -> tuple[int, int, int]:
    """A sequence's first and last value and its step, from its bounds."""
    step = abs(int(m.group(3) or m.group(6) or 1)) or 1
    if m.group(1) is not None:
        return int(m.group(1)), int(m.group(2)), step
    return ord(m.group(4)), ord(m.group(5)), step


def _sequence_count(m: re.Match[str]) -> int:
    """How many words a sequence gives, known before any is written."""
    first, last, step = _sequence_bounds(m)
    return abs(last - first) // step + 1


def _sequence(m: re.Match[str]) -> list[str]:
    """A sequence's words (``1..3``, ``01..10``, ``a..e..2``), as bash writes
    them."""
    first, last, step = _sequence_bounds(m)
    values = range(first, last + 1, step) if first <= last else range(first, last - 1, -step)
    if m.group(1) is None:
        return [chr(v) for v in values]
    padded = any(len(x.lstrip("-")) > 1 and x.lstrip("-").startswith("0") for x in m.group(1, 2))
    width = max(len(m.group(1)), len(m.group(2))) if padded else 0
    return [f"{v:0{width}d}" for v in values]


# The three forms of an unquoted brace pair: no comma and no two dots inside it
# at any depth, which bash leaves as written; a form of the small grammar bash
# expands (a list of parts divided by commas at the pair's own level, each part
# plain text or again a pair of these forms, or a whole sequence); and any other
# form, which the check does not read.
_AS_WRITTEN, _LIST, _RANGE, _UNREAD = range(4)


class _Pair:
    """One brace pair of a word: its form, its place, its parts (a list) or its
    sequence, and how many words it gives."""

    __slots__ = ("kind", "start", "end", "parts", "sequence", "count", "inside")

    def __init__(self, kind: int, start: int, end: int, parts: list[list["_Node"]],
                 sequence: re.Match[str] | None, inside: bool) -> None:
        self.kind, self.start, self.end, self.parts, self.sequence = kind, start, end, parts, sequence
        # A comma or two dots anywhere inside it.
        self.inside = inside
        if kind == _RANGE and sequence is not None:
            self.count = _sequence_count(sequence)
        elif kind == _LIST:
            self.count = min(sum(_product(part) for part in parts), _COUNT_CAP)
        else:
            self.count = 1


_Node = tuple[str, int] | _Pair


def _product(nodes: list[_Node]) -> int:
    count = 1
    for node in nodes:
        if isinstance(node, _Pair):
            count = min(count * node.count, _COUNT_CAP)
    return count


class _Frame:
    """An open pair while the word is read: its parts so far, and what its own
    level holds."""

    __slots__ = ("start", "parts", "part", "commas", "any_comma", "dots", "last_dot", "inside", "unread", "plain")

    def __init__(self, start: int) -> None:
        self.start = start
        self.parts: list[list[_Node]] = []
        self.part: list[_Node] = []
        self.commas = self.any_comma = self.dots = self.last_dot = self.inside = self.unread = False
        self.plain = True

    def close(self, end: int) -> _Pair:
        self.parts.append(self.part)
        inside = self.any_comma or self.dots or self.inside
        sequence = None
        if self.dots:
            if self.plain and not self.any_comma:
                sequence = _SEQUENCE.fullmatch("".join(c for c, _ in self.parts[0]))  # type: ignore[misc]
            if sequence is not None and sequence.group(4) is not None and (
                    sequence.group(4).islower() != sequence.group(5).islower()):
                # Letters of two cases: bash writes the signs between them.
                sequence = None
            kind = _RANGE if sequence is not None else _UNREAD
        elif self.commas:
            kind = _UNREAD if self.unread else _LIST
        else:
            kind = _UNREAD if inside else _AS_WRITTEN
        return _Pair(kind, self.start, end, self.parts, sequence, inside)


class _BraceReading(NamedTuple):
    """A word's brace pairs: its nodes, how many words they give, and whether
    any pair is a group bash expands."""
    nodes: list[_Node]
    names: int
    groups: bool


def _read_braces(word: list[tuple[str, int]]) -> _BraceReading | None:
    """A word's unquoted brace pairs, read in one pass with a stack; None when
    a pair has a form the check does not read as bash does. A brace that pairs
    with none leaves the word as written, unless the word holds a group."""
    if ("{", _PLAIN) not in word or ("}", _PLAIN) not in word:
        return _BraceReading([*word], 1, False)
    return _read_pairs(tuple(word))


# One check reads a word's braces several times (the floor's view, the
# command's words, the count): a word is read once.
@functools.lru_cache(maxsize=32)
def _read_pairs(word: tuple[tuple[str, int], ...]) -> _BraceReading | None:
    root = _Frame(-1)
    stack = [root]
    loose = groups = False
    for k, (c, how) in enumerate(word):
        frame = stack[-1]
        if how == _PLAIN and c == "{":
            stack.append(_Frame(k))
            continue
        if how == _PLAIN and c == "}" and frame is not root:
            stack.pop()
            pair = frame.close(k)
            parent = stack[-1]
            parent.part.append(pair)
            parent.last_dot = parent.plain = False
            parent.inside = parent.inside or pair.inside
            parent.unread = parent.unread or pair.kind == _UNREAD
            groups = groups or pair.kind in (_LIST, _RANGE, _UNREAD)
            continue
        if how == _PLAIN and c == "}":
            loose = True
        if frame is not root:
            if c == ",":
                frame.any_comma = True
                if how == _PLAIN:
                    frame.parts.append(frame.part)
                    frame.part = []
                    frame.commas = True
                    frame.last_dot = False
                    continue
            frame.dots = frame.dots or (c == "." and frame.last_dot)
            frame.last_dot = c == "."
            frame.plain = frame.plain and how == _PLAIN
        frame.part.append((c, how))
    if len(stack) > 1 or loose:
        # Bash pairs a brace with a later one only past a comma or two dots, so
        # a brace that pairs with none, beside either, is read as bash does
        # only when the word has neither.
        dot = (".", _PLAIN)
        if groups or (",", _PLAIN) in word or any(
                word[k] == dot and word[k + 1] == dot for k in range(len(word) - 1)):
            return None
        return _BraceReading([*word], 1, False)
    if root.unread:
        return None
    nodes = root.part
    return _BraceReading(nodes, _product(nodes),
                         any(isinstance(n, _Pair) and n.kind != _AS_WRITTEN for n in nodes))


def _write_braces(nodes: list[_Node], word: list[tuple[str, int]]) -> list[list[tuple[str, int]]]:
    """The words a word's nodes give, in bash's order."""
    words: list[list[tuple[str, int]]] = [[]]
    run: list[tuple[str, int]] = []
    for node in nodes:
        if not isinstance(node, _Pair):
            run.append(node)
            continue
        if node.kind == _AS_WRITTEN:
            run.extend(word[node.start:node.end + 1])
            continue
        if node.kind == _RANGE and node.sequence is not None:
            # A sequence's characters are written by bash, never an operator.
            alternatives = [[(ch, _QUOTED) for ch in item] for item in _sequence(node.sequence)]
        else:
            alternatives = [alt for part in node.parts for alt in _write_braces(part, word)]
        words = [w + run + a for w in words for a in alternatives]
        run = []
    return [w + run for w in words]


def _written(word: list[tuple[str, int]]) -> str:
    """One word's value as the view writes it: bare, or single-quoted when it
    holds a character that would read as structure or a quoted glob."""
    value = "".join(c for c, _ in word)
    if not value:
        return "''"
    if any(c in _SPECIAL for c in value) or any(q and c in _GLOB for c, q in word):
        return "'" + value.replace("'", "'\\''") + "'"
    return value


def _shell_items(text: str, escaped_quotes: list[int] | None = None,
                 ends: list[int] | None = None,
                 expansions: list[tuple[int, int, bool]] | None = None) -> list[str | list[tuple[str, int]]]:
    """``text`` read as the shell reads its words: each word a list of
    (character, how it came: ``_PLAIN``, ``_QUOTED`` or ``_EXPANDED``), and
    between the words the blanks, newlines and comments as written, and each
    operator character. Raises ``_Unreadable`` on an open quote. The start of
    each ANSI-C string that holds an escaped quote goes into
    ``escaped_quotes``, the end of each item in ``text`` into ``ends``, and
    each ``${…}`` a word holds, unquoted or in double quotes, into
    ``expansions`` as (start, end, inside double quotes)."""
    items: list[str | list[tuple[str, int]]] = []
    marks: list[int] = [] if ends is None else ends
    word: list[tuple[str, int]] | None = None
    # The end of the last ``${`` asked of ``expansion_end`` (``_expansion_end``).
    asked = [0]
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if word is None and c == "#" and (not items or (
                isinstance(items[-1], str) and items[-1][-1:] in (" ", "\t", "\n", ";", "&", "|", "("))):
            end = text.find("\n", i)
            end = n if end < 0 else end
            items.append(text[i:end])
            marks.append(end)
            i = end
            continue
        if c in _BLANK or c == "\n":
            if word is not None:
                items.append(word)
                marks.append(i)
                word = None
            items.append(c)
            marks.append(i + 1)
            i += 1
            continue
        if c in _OPERATOR and c in "<>" and i + 1 < n and text[i + 1] == "(":
            end = subst_end(text, i)[0]
            word = (word or []) + [(ch, _EXPANDED) for ch in text[i:end]]
            i = end
            continue
        if c in _OPERATOR:
            if word is not None:
                items.append(word)
                marks.append(i)
                word = None
            items.append(c)
            marks.append(i + 1)
            i += 1
            continue
        if word is None:
            word = []
        if c == "\\":
            if i + 1 < n and text[i + 1] == "\n":
                i += 2
                continue
            if i + 1 < n:
                word.append((text[i + 1], _QUOTED))
            i += 2
            continue
        if c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise _Unreadable
            word.extend((ch, _QUOTED) for ch in text[i + 1:end])
            i = end + 1
            continue
        if c == '"':
            i = _double_quoted(text, i + 1, word, expansions, asked)
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "'":
            value, end, escaped = _ansi_c(text, i + 2)
            if escaped and escaped_quotes is not None:
                escaped_quotes.append(i)
            i = end
            word.extend((ch, _QUOTED) for ch in value)
            continue
        if c == "$" and i + 1 < n and text[i + 1] == '"':
            i = _double_quoted(text, i + 2, word, expansions, asked)
            continue
        if c == "$":
            end = _expansion_end(text, i, False, asked)
            if expansions is not None and text.startswith("${", i):
                expansions.append((i, end, False))
            if escaped_quotes is not None and text.startswith("${", i) and _holds_escaped_quote(text[i:end]):
                escaped_quotes.append(i)
            how = _EXPANDED if _opens_expansion(text, i) else _QUOTED
            word.extend((ch, how) for ch in text[i:end])
            i = end
            continue
        if c == "`":
            end = backtick_end(text, i)[0]
            word.extend((ch, _EXPANDED) for ch in text[i:end])
            i = end
            continue
        word.append((c, _PLAIN))
        i += 1
    if word is not None:
        items.append(word)
        marks.append(n)
    return items


def case_arm(segment: str, keywords: frozenset[str] | set[str], negation: bool = True) -> str | None:
    """The command of the ``case`` arm ``segment`` opens, its label read as
    the shell reads one: past what may stand before a label (the keywords
    that take a command, ``keywords``, an opening paren, a function's head,
    ``time``, ``coproc`` and a ``case WORD in``), the label is the words and
    ``|`` up to the first unquoted ``)`` that closes no extglob group, whatever
    they hold, and the text after it is the arm's command; after labels in a
    row, the last one's. A word right before ``)`` or ``|`` is a label,
    whatever it spells. A ``!`` glued to a paren is a negation, or with
    ``negation`` false the start of a label's extglob group. None when the
    segment opens no arm, or nothing follows its label."""
    if ")" not in segment:
        return None
    ends: list[int] = []
    try:
        items = _shell_items(segment, ends=ends)
    except _Unreadable:
        return None
    n = len(items)

    def past_blanks(k: int, lines: bool = False) -> int:
        while k < n:
            item = items[k]
            if not isinstance(item, str) or not (
                    item in (" ", "\t") or lines and (item == "\n" or item.startswith("#"))):
                break
            k += 1
        return k

    def plain(k: int) -> str | None:
        item = items[k] if k < n else ""
        if isinstance(item, str) or any(how != _PLAIN for _, how in item):
            return None
        return "".join(c for c, _ in item)

    def before_a_label(k: int) -> int | None:
        # Past what may stand before a label; None when a ``case`` stops short
        # of its ``in``.
        while k < n:
            if items[k] == "(":
                k = past_blanks(k + 1)
                continue
            word = plain(k)
            follows = past_blanks(k + 1)
            if word is None or (follows < n and items[follows] in (")", "|")):
                return k
            if word == "!" and not negation and items[k + 1:k + 2] == ["("]:
                return k
            if word in keywords or word == "coproc":
                k = follows
            elif word == "time":
                k = past_blanks(follows + 1) if plain(follows) == "-p" else follows
            elif word == "case":
                if follows >= n or isinstance(items[follows], str):
                    return None
                k = past_blanks(follows + 1, lines=True)
                if plain(k) != "in":
                    return None
                k = past_blanks(k + 1, lines=True)
                # The label's own paren, then the label whatever it spells.
                return past_blanks(k + 1) if items[k:k + 1] == ["("] else k
            else:
                # A function's head: ``f()``, ``function f`` or ``function f()``.
                named = word == "function" and plain(follows) is not None
                if named:
                    k, follows = follows, past_blanks(follows + 1)
                closes = past_blanks(follows + 1)
                if items[follows:follows + 1] == ["("] and items[closes:closes + 1] == [")"]:
                    k = past_blanks(closes + 1, lines=True)
                elif named:
                    k = follows
                else:
                    return k
        return k

    def opens_a_group(k: int) -> bool:
        # An extglob group: a paren glued to a ``?``, ``*``, ``+``, ``@`` or ``!``.
        before = items[k - 1] if k else ""
        return (not isinstance(before, str) and ends[k - 1] == ends[k] - 1
                and before[-1] in (("?", _PLAIN), ("*", _PLAIN), ("+", _PLAIN), ("@", _PLAIN), ("!", _PLAIN)))

    arm: str | None = None
    k = past_blanks(0)
    # Labels in a row, each after what may open a command (a glued
    # ``if(true)then`` reads so too): one walk, the last arm kept.
    while True:
        at = before_a_label(k)
        if at is None:
            return arm
        k = at
        words = groups = 0
        while k < n and (groups or items[k] != ")"):
            item = items[k]
            if not isinstance(item, str):
                words += 1
            elif item == "(" and (groups or opens_a_group(k)):
                groups += 1
            elif item == ")":
                groups -= 1
            elif item not in (" ", "\t", "|"):
                return arm
            k += 1
        if k >= n or not words:
            return arm
        after = segment[ends[k]:].strip()
        if not after:
            return arm
        arm = after
        k = past_blanks(k + 1)


def ends_in_a_case_label(text: str) -> bool:
    """Whether ``text`` ends inside a ``case`` label: after its last plain
    ``case``, a word and ``in``, only words, blanks, newlines, ``|`` and the
    parens of an extglob group, each closed, follow, and no ``esac`` but one
    after a ``|``. True as well when the text is not read."""
    try:
        items = _shell_items(text)
    except _Unreadable:
        return True
    n = len(items)

    def plain(k: int) -> str | None:
        item = items[k] if k < n else ""
        if isinstance(item, str) or any(how != _PLAIN for _, how in item):
            return None
        return "".join(c for c, _ in item)

    def past_blanks(k: int) -> int:
        while k < n:
            item = items[k]
            if not isinstance(item, str) or not (item in (" ", "\t", "\n") or item.startswith("#")):
                break
            k += 1
        return k

    last = max((k for k in range(n) if plain(k) == "case"), default=None)
    if last is None:
        return False
    k = past_blanks(last + 1)
    if k >= n or isinstance(items[k], str):
        return False
    k = past_blanks(k + 1)
    if plain(k) != "in":
        return False
    groups = 0
    after_bar = False
    for at in range(k + 1, n):
        item = items[at]
        if not isinstance(item, str):
            if plain(at) == "esac" and not after_bar:
                return False
            after_bar = False
        elif item == "|":
            after_bar = True
        elif item == "(":
            groups += 1
        elif item == ")":
            groups -= 1
            if groups < 0:
                return False
        elif item not in (" ", "\t", "\n"):
            return False
    return groups == 0


def words_view(text: str) -> str | None:
    """``text`` with every shell word written as its value; None when the
    text is not a complete shell form. Operators, blanks, newlines and
    comments stay where they are; a substitution, a parameter expansion and a
    nested brace group are copied verbatim (their value is known only when
    the command runs)."""
    try:
        items = _shell_items(text)
    except _Unreadable:
        return None
    out: list[str] = []
    for item in items:
        if isinstance(item, str):
            out.append(item)
            continue
        expanded = _brace_words(item)
        if len(expanded) > 1:
            out.append(" ".join(_written(w) for w in expanded if w))
        else:
            out.append(_written(item))
    return "".join(out)


# ``${ param op word }`` whose operator hands the word on: unset or empty
# (``-``, ``:-``, ``=``, ``:=``), or set (``+``, ``:+``). Any parameter: a name,
# digits, a special one, a subscript, a leading ``!``.
_HANDS_A_DEFAULT = re.compile(r"\$\{!?(?:[A-Za-z_][A-Za-z0-9_]*|[0-9]+|[@*#?$!-])(?:\[[^]]*\])?(:?[-=+])(.*)\}",
                              re.DOTALL)
# A default's text inside double quotes, its own quotes removed (an escaped
# one stays a letter).
_NESTED_QUOTE = re.compile(r'(?<!\\)"')
# The characters of a default's word written escaped in the view: in the
# expansion they are letters, in a command's text they would be structure.
_DEFAULT_LETTERS = frozenset(";&|<>()#{}")
_DEFAULT_PASSES = 32
_NOT_SPLIT = ("export", "local", "declare", "typeset", "readonly")


class DefaultsTooDeep(Exception):
    """A default nested deeper than ``_DEFAULT_PASSES``: the view would hand
    back a text with a default still in it."""


def defaults_view(segment: str) -> str | None:
    """``segment`` with each ``${ param op word }`` whose operator hands the
    word on replaced by what bash gives there when it does: unquoted, the
    word's words as bash splits them; inside double quotes, the word as text
    there, its own quotes removed. A nested one is taken on the next pass, to
    ``_DEFAULT_PASSES``; one nested deeper raises ``DefaultsTooDeep``. Left
    out (``_defaults_left_out``): an unquoted default where bash does not
    split it, a heredoc's delimiter or a here-string's text; and a ``case``
    word, a ``[[ ]]`` test's own words and a ``(( ))`` test. None when
    nothing is replaced."""
    text, changed = segment, False
    for _ in range(_DEFAULT_PASSES):
        view = _defaults_once(text)
        if view is None:
            return text if changed else None
        text, changed = view, True
    if _defaults_once(text) is not None:
        raise DefaultsTooDeep
    return text


def _defaults_once(segment: str) -> str | None:
    spans: list[tuple[int, int, bool]] = []
    ends: list[int] = []
    try:
        items = _shell_items(segment, ends=ends, expansions=spans)
    except _Unreadable:
        return None
    if not spans:
        return None
    words = [k for k, item in enumerate(items) if not isinstance(item, str)]
    head = items[words[0]] if words else ""
    first = "" if isinstance(head, str) else "".join(c for c, _ in head)
    if first == "case" or first.startswith("(("):
        return None
    # A test's own words are left out; a redirection after its ``]]`` is read.
    after_test = 0
    if first == "[[":
        closes = next((k for k in words if items[k] == [("]", _PLAIN), ("]", _PLAIN)]), None)
        if closes is None:
            return None
        after_test = ends[closes]
    left_out = _defaults_left_out(items, ends, words)
    out, last, replaced = [], 0, False
    next_out = 0
    for start, end, quoted in spans:
        # Both lists run in the text's order: one walk over the words left out.
        while next_out < len(left_out) and left_out[next_out][1] <= start:
            next_out += 1
        if start < last or start < after_test or (next_out < len(left_out) and left_out[next_out][0] <= start
                                                  and (left_out[next_out][2] or not quoted)):
            continue
        m = _HANDS_A_DEFAULT.fullmatch(segment, start, end)
        if m is None:
            continue
        word = m.group(2)
        given = _NESTED_QUOTE.sub("", word) if quoted else _default_words(word)
        if given is None:
            continue
        out.append(segment[last:start])
        out.append(given)
        last, replaced = end, True
    return "".join(out) + segment[last:] if replaced else None


def _defaults_left_out(items: list[str | list[tuple[str, int]]], ends: list[int],
                       words: list[int]) -> list[tuple[int, int, bool]]:
    """The words of one command whose defaults the view leaves as they are, in
    the text's order, as (start, end, also inside double quotes): a heredoc's
    delimiter and a here-string's text, wholly; and, for an unquoted default
    (bash splits none of these), an assignment word before the command word
    and an assignment-like argument of a declaration command that is the
    command word itself. Every other word bash splits, an assignment-like one
    after the command word included."""
    left_out: list[tuple[int, int, bool]] = []
    command: str | None = None
    for k in words:
        start = ends[k - 1] if k else 0
        if _after_a_heredoc_operator(items, k):
            left_out.append((start, ends[k], True))
            continue
        if _after_a_redirection(items, k):
            continue
        item = items[k]
        bare = "" if isinstance(item, str) else "".join(c for c, how in item if how == _PLAIN)
        assignment = re.match(r"[A-Za-z_][A-Za-z0-9_]*(?:\[[^]]*\])?\+?=", bare) is not None
        if command is None and assignment:
            left_out.append((start, ends[k], False))
        elif command is None:
            # Only a declaration written plainly as the command word keeps its
            # arguments whole (``\\export``, ``command export`` split them).
            command = bare if len(bare) == len(item) else ""
        elif assignment and command in _NOT_SPLIT:
            left_out.append((start, ends[k], False))
    return left_out


def _after_a_redirection(items: list[str | list[tuple[str, int]]], k: int) -> bool:
    """The word ``items[k]`` is a redirection's word: an operator ``<`` or ``>``
    stands right before it, past blanks."""
    j = k - 1
    while j >= 0 and items[j] in (" ", "\t"):
        j -= 1
    return j >= 0 and items[j] in ("<", ">")


def _after_a_heredoc_operator(items: list[str | list[tuple[str, int]]], k: int) -> bool:
    """The word ``items[k]`` follows ``<<`` or ``<<<`` (a heredoc's delimiter, a
    here-string's text): bash hands it on as no word and no file."""
    j = k - 1
    while j >= 0 and items[j] in (" ", "\t"):
        j -= 1
    run = 0
    while j >= 0 and items[j] == "<":
        run += 1
        j -= 1
    return run >= 2


def _default_words(word: str) -> str | None:
    """An unquoted default's words as bash splits them, each written as it
    stands with its unquoted structure characters escaped, joined by a
    blank; None when the word is not one the word reader reads."""
    ends: list[int] = []
    try:
        items = _shell_items(word, ends=ends)
    except _Unreadable:
        return None
    pieces: list[str] = []
    current: list[str] = []
    for k, item in enumerate(items):
        start = ends[k - 1] if k else 0
        if isinstance(item, str) and item in (" ", "\t", "\n"):
            if current:
                pieces.append("".join(current))
            current = []
        elif isinstance(item, str):
            current.append("".join("\\" + c if c in _DEFAULT_LETTERS else c for c in item))
        else:
            current.append(word[start:ends[k]])
    if current:
        pieces.append("".join(current))
    return " ".join(pieces)


def has_shell_quoting(text: str) -> bool:
    """``text`` holds something the view would change: a quote, an escape
    or a brace group."""
    return any(c in text for c in "'\"\\{")


# --- the recursive delete of the root or the home ---------------------------

# The delete's name as a word of its own, or at the end of a program's name
# (``safe-rm``): never a flag's letters, as in a container's ``--rm``.
_RM_START = re.compile(r"(?:(?<![\w-])|(?<=\w-))rm(?=[ \t])")
_RM_TOKEN = re.compile(r"[ \t]+([^ \t\n;&|]{1,1024})")
# The delete's name with an expansion or a quote between its letters, which bash may give as nothing (an empty
# substitution, an unset variable): a text with the name's first letter right before a dollar sign, a quote sign
# or a substitution the check lifted out (a backtick's, one in a string the outer shell hands on) is read as
# words too, where each expansion and each such substitution is nothing (``_root_delete_words``).
RM_SPELLED_APART = re.compile(r"r(?:[$\"']|" + re.escape(PLACEHOLDER_PREFIX) + ")")
_HANDED_SUBSTITUTION = re.compile(re.escape(PLACEHOLDER_PREFIX) + r"\d+__")
# The home by its own name or by its variable: ``$HOME``, ``${HOME}``, or the
# braced variable with an operator that keeps its value while it is set (a
# default or a check, ``${HOME:?}``, ``${HOME:-x}``; an empty or slash pattern
# taken off, ``${HOME%/}``; the whole value from its start, ``${HOME:0}``).
_RM_HOME_VARIABLE = r"\$HOME|\$\{HOME(?::?[-=?][^}]*|%%?/?|##?|:0)?\}"
_RM_HOME = r"~|" + _RM_HOME_VARIABLE
_RM_ROOT = re.compile(r"(['\"]?)(?:/|(?:" + _RM_HOME + r")/?)(?:\*[^ \t\n;&|'\"]*)?\1")
# Where a word folds from: the root, the home's own name, the variable and a
# slash.
_RM_FOLDS = re.compile(r"/|~|(?:" + _RM_HOME_VARIABLE + r")/")
_RM_MAX_TOKENS = 33


def _root_operand(token: str) -> bool:
    """``token`` names the root or the home (``~`` or its variable,
    ``_RM_HOME_VARIABLE``), or a glob right under them, written as it is or with repeated slashes and
    dot segments (``//``, ``/./*``, ``/..``, ``$HOME/.``: the same directory
    to the kernel). Only a word that starts at the root or the home folds:
    ``./~`` is a file named ``~``, ``$HOME/..`` the folder above the home."""
    if _RM_ROOT.fullmatch(token):
        return True
    quote = token[0] if len(token) > 1 and token[0] in "'\"" and token[-1] == token[0] else ""
    body = token[1:-1] if quote else token
    if "/" not in body or not _RM_FOLDS.match(body):
        return False
    folded = posixpath.normpath(re.sub(r"/+", "/", body))
    return folded != body and bool(_RM_ROOT.fullmatch(folded))


def _long_flag(token: str, name: str) -> bool:
    """``token`` is ``--<name>`` or an abbreviation GNU rm accepts for it
    (``--rec``; one letter is unambiguous for the name rm takes here)."""
    body = token[2:].split("=", 1)[0]
    return bool(body) and name.startswith(body)


class RootDelete:
    """A recursive ``rm`` of the root or the home: the recursive flag
    anywhere in the flag run, alone or in a cluster, short or long, with
    the force flag or without it (``rm -rf /``, ``rm -r /``, ``rm -r -f /``,
    ``rm --recursive ~``, ``rm -v -rf /``): with no terminal to answer, rm
    asks nothing either way. An operand that is the root, the home (by
    ``~`` or its variable), or a glob right under them, quoted or not,
    before or after ``--``. The operand ends at a blank,
    a separator or the very end of the text: a newline ends the command's
    line, and the raw text the floor reads also holds heredoc data (the
    multi-line forms are read per segment). Each command is one bounded
    pass: the gate runs on the event loop. One command's words are read by
    ``root_delete_by_words`` too."""

    def search(self, text: str) -> bool | None:
        if "rm" not in text:
            return None
        for start in _RM_START.finditer(text):
            if self._command_at(text, start.end()):
                return True
        return None

    @staticmethod
    def _command_at(text: str, pos: int) -> bool:
        recursive = root = False
        options_done = False
        for _ in range(_RM_MAX_TOKENS):
            m = _RM_TOKEN.match(text, pos)
            if m is None:
                break
            token, pos = m.group(1), m.end()
            if token.startswith("#"):
                break
            ends_here = pos == len(text) or text[pos] in " \t;&|"
            if not options_done and token == "--":
                options_done = True
            elif not options_done and token.startswith("--"):
                recursive = recursive or _long_flag(token, "recursive")
            elif not options_done and token.startswith("-") and len(token) > 1:
                letters = token[1:]
                recursive = recursive or "r" in letters or "R" in letters
            elif ends_here and _root_operand(token):
                root = True
            if pos < len(text) and text[pos] in "\n;&|":
                break
        return recursive and root


# A command ends at these items of ``_shell_items``: a `&` ends one only where
# it is no part of a redirection (``2>&1``, ``&>f``).
_COMMAND_ENDS = frozenset({";", "|", "(", ")", "\n"})


def root_delete_by_words(text: str, *, command_line: bool) -> bool:
    """``RootDelete`` on the words of ``text``: each command's words without
    its redirections (``_read_segment``), and after a word ``rm`` the same
    flags and operands, each word whole, so a quoted or escaped character is
    a letter of its word wherever the text reading ends a token. A raw
    command (not ``command_line``) is read only when it holds no ``<<``: a
    heredoc's body is data. Text the word reader cannot read is left to the
    text reading."""
    if not command_line and "<<" in text:
        return False
    try:
        items = _shell_items(text)
    except _Unreadable:
        return False
    command: list[str | list[tuple[str, int]]] = []
    # The command's last item that is no blank: a `&` right after `>` or `<` is a redirection's.
    last: str | list[tuple[str, int]] = ""
    for k, item in enumerate([*items, ";"]):
        ends = isinstance(item, str) and (
            item in _COMMAND_ENDS or item.startswith("#")
            or (item == "&" and items[k + 1:k + 2] != [">"] and last not in (">", "<")))
        if not ends:
            command.append(item)
            if item not in (" ", "\t"):
                last = item
            continue
        if command and _root_delete_words(_read_segment(command).words):
            return True
        command, last = [], ""
    return False


def _root_delete_words(words: "tuple[ShellWord, ...]") -> bool:
    """After a word ``rm`` (a path to it included), the recursive flag and
    the root or the home among at most ``_RM_MAX_TOKENS`` words. The name is
    read with each expansion in it empty, as bash gives an empty
    substitution or an unset variable, and so is a substitution the check
    lifted out of the text (``path_shell_subst``'s placeholder)."""
    for at, shell_word in enumerate(words):
        if _HANDED_SUBSTITUTION.sub("", shell_word.value.replace(_VALUE, "")).rsplit("/", 1)[-1] != "rm":
            continue
        recursive = root = options_done = False
        for token in (w.written for w in words[at + 1:at + 1 + _RM_MAX_TOKENS]):
            if not options_done and token == "--":
                options_done = True
            elif not options_done and token.startswith("--"):
                recursive = recursive or _long_flag(token, "recursive")
            elif not options_done and token.startswith("-") and len(token) > 1:
                recursive = recursive or "r" in token[1:] or "R" in token[1:]
            elif _root_operand(token):
                root = True
        if recursive and root:
            return True
    return False


# --- awk and sed programs -----------------------------------------------------

# The commands whose program is a word of the command (or an option's value):
# what the program runs, writes and reads is read from its text
# (``program_effects``).
PROGRAM_COMMANDS = frozenset({"awk", "sed"})

# The streams awk and sed name without opening a file (gawk's special files,
# GNU sed's ``w /dev/stdout``) and the null device: no write and no read of a
# path.
_PROGRAM_STREAMS = frozenset({"/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/null"})
_PROGRAM_STREAM_PREFIX = "/dev/fd/"

# What stands in a program's text for a shell expansion inside it
# (``"${n}p"``): a value, known only when the command runs. A segment that
# holds the character itself is not read.
_VALUE = "\ue000"

# Expansions whose value holds no blank, quote or separator in any shell: a
# number (``$?``, ``$#``, ``$$``, ``$!``, ``${#name}``, ``${#name[@]}``) or the shell's option
# letters (``$-``). A run of them alone leaves a word as written.
_NO_COMMAND_TEXT = re.compile(r"(?:\$[?#$!-]|\$\{#(?:[A-Za-z_][A-Za-z0-9_]*(?:\[[@*]\])?|[0-9]+|[@*])?\})+")


# A placeholder the line does not spell (``xargs -I "$r"``): every word a
# second evaluation reads below its program is filled in. No word of a
# command line holds a NUL.
ANY_PLACEHOLDER = "\0"


def filled_word(text: str) -> str:
    """A placeholder for the word written ``text`` alone: a word the outer
    shell fills in, which ``find`` hands on quoted as text."""
    return ANY_PLACEHOLDER + text


class ShellWord(NamedTuple):
    """One word as the shell hands it to the command: ``written``, its value
    with each expansion left as written (``$x``); ``value``, the same with
    each expansion a ``_VALUE``; ``bare``, its first characters up to the
    first one quoted, escaped or given by an expansion (a redirection's
    operator is the shell's only when it stands there); ``chars``, each
    character with how it came, for its brace groups."""
    written: str
    value: str
    bare: str = ""
    chars: tuple[tuple[str, int], ...] = ()

    def after(self, start: int) -> "ShellWord":
        """The word from ``start`` on (past an option's own letters), each of
        its characters with how it came, so a mark stays a mark. Letters an
        expansion gave leave the rest a value."""
        if self.chars:
            return _shell_word(list(self.chars[start:]))
        if self.value[:start] != self.written[:start]:
            return ShellWord(self.written[start:], _VALUE)
        return ShellWord(self.written[start:], self.value[start:])

    def expanded_runs(self) -> list[str]:
        """Each run of the word's characters an expansion gives, as written
        (``${x:-y}``, ``$1``)."""
        runs: list[str] = []
        run = ""
        for c, how in (*self.chars, ("", _PLAIN)):
            if how == _EXPANDED:
                run += c
            elif run:
                runs.append(run)
                run = ""
        return runs

    def filled_in(self, *placeholders: str) -> bool:
        """The word is not whole as written: the shell that reads it fills
        something in before a second evaluation reads it as command text
        (an expansion other than ``_NO_COMMAND_TEXT``, a glob that file
        names fill, a tilde), or a program that hands it on replaces one of
        its ``placeholders`` anywhere in it, in quotes too
        (``ANY_PLACEHOLDER``: one no word can be checked for; ``filled_word``:
        this word, written so)."""
        for p in placeholders:
            if p == ANY_PLACEHOLDER or (p[1:] == self.written if p[:1] == ANY_PLACEHOLDER else p and p in self.written):
                return True
        run, square = "", False
        for k, (c, how) in enumerate((*self.chars, ("", _PLAIN))):
            if how == _EXPANDED:
                run += c
                continue
            if run and not _NO_COMMAND_TEXT.fullmatch(run):
                return True
            run = ""
            if how != _PLAIN or not c:
                continue
            if c in "*?" or (c == "]" and square):
                return True
            square = square or c == "["
            if c == "~" and (k == 0 or self.chars[k - 1] in (("=", _PLAIN), (":", _PLAIN))):
                return True
        return False


def _shell_word(item: list[tuple[str, int]]) -> ShellWord:
    value: list[str] = []
    for k, (c, how) in enumerate(item):
        if how != _EXPANDED:
            value.append(c)
        elif k == 0 or item[k - 1][1] != _EXPANDED:
            value.append(_VALUE)
    bare = 0
    while bare < len(item) and item[bare][1] == _PLAIN:
        bare += 1
    return ShellWord("".join(c for c, _ in item), "".join(value),
                     "".join(c for c, _ in item[:bare]), tuple(item))


# --- a segment's redirections --------------------------------------------------

# Bash's redirection operators, made of the operator characters the shell
# reader hands one at a time. The descriptor is the word right before the
# operator with no blank between: a number, or a name bash allocates
# (``{fd}``). ``<<-``'s ``-`` opens the word after ``<<``.
_REDIRECTIONS = (">", ">>", ">|", ">&", "&>", "&>>", "<", "<>", "<&", "<<", "<<<")
_DESCRIPTOR = re.compile(r"\d+|\{[A-Za-z_][A-Za-z0-9_]*\}")
# The word of a duplication that names no file: a descriptor, a descriptor
# moved (``1-``) or ``-`` (closed).
_DUPLICATE = re.compile(r"\d+-?|-")
_WRITES = frozenset({">", ">>", ">|", "&>", "&>>", "<>"})
_READS = frozenset({"<", "<>"})


class Redirection(NamedTuple):
    """One redirection of a segment as bash reads it: ``descriptor``, the
    number or ``{name}`` written right before the operator ("" for none);
    ``operator``, bash's operator; ``word``, the word after it past any blank
    or tab, read as bash reads a word (a file, a descriptor, a heredoc's
    delimiter or a here-string's text); None when no word follows."""
    descriptor: str
    operator: str
    word: ShellWord | None

    def file(self) -> ShellWord | None:
        """The file bash opens: the word of a write or a read, and the word of
        ``>&`` that is no descriptor (``>&f`` writes f, ``2>&1`` none). A
        heredoc's delimiter and a here-string's text are no file."""
        if self.word is None:
            return None
        if self.operator in _WRITES or self.operator in _READS:
            return self.word
        if self.operator == ">&" and not _DUPLICATE.fullmatch(self.word.written):
            return self.word
        return None

    def writes(self) -> bool:
        return self.file() is not None and self.operator != "<"

    def reads(self) -> bool:
        return self.file() is not None and self.operator in _READS


class SegmentReading(NamedTuple):
    """One segment as bash reads it, before it expands a word: the words it
    hands its command (its ``KEY=value`` words and the command's name among
    them), its redirections, in order, and whether it holds an ANSI-C string
    with an escaped quote (``$'it\\'s'``), whose end the check's other quote
    readers do not find as bash does."""
    words: tuple[ShellWord, ...]
    redirections: tuple[Redirection, ...]
    escaped_quote: bool = False


def segment_reading(segment: str) -> SegmentReading | None:
    """``segment``'s words and redirections as bash reads them (quotes
    removed, escapes, ``$'…'`` and ``$"…"`` read, comments left out); None
    when it is not a complete shell form. Every reader of a segment's words
    or of its redirections starts here."""
    return _segment_reading(segment, False)


def segment_redirections(segment: str) -> tuple[Redirection, ...]:
    """``segment``'s redirections (``segment_reading``). A segment with an
    open quote runs nothing, as bash refuses it: its redirections are read as
    if the quote closed at its end, so a guard still meets every file it
    names."""
    reading = _segment_reading(segment, False) or _segment_reading(segment, True)
    return reading.redirections if reading is not None else ()


def holds_unread_redirection(segment: str) -> bool:
    """``segment`` holds a ``<`` or a ``>`` and ``segment_redirections``
    cannot read it, even with a quote closed at its end: a file one of its
    redirections names would be found by no reader."""
    return ("<" in segment or ">" in segment) and (
        _segment_reading(segment, False) is None and _segment_reading(segment, True) is None)


def holds_escaped_ansi_quote(segment: str) -> bool:
    """``segment`` holds an ANSI-C string with an escaped quote, read as
    ``segment_redirections`` reads it."""
    reading = _segment_reading(segment, False) or _segment_reading(segment, True)
    return reading is not None and reading.escaped_quote


# One check reads a segment several times (its count, its command, its
# paths, its redirections): a segment is read once.
@functools.lru_cache(maxsize=32)
def _segment_reading(segment: str, closed: bool) -> SegmentReading | None:
    for end in ("'", '"') if closed else ("",):
        escaped: list[int] = []
        try:
            items = _shell_items(segment + end, escaped)
        except _Unreadable:
            continue
        return _read_segment(items)._replace(escaped_quote=bool(escaped))
    return None


def _read_segment(items: list[str | list[tuple[str, int]]]) -> SegmentReading:
    words: list[ShellWord] = []
    redirections: list[Redirection] = []
    k, n = 0, len(items)
    while k < n:
        item = items[k]
        if isinstance(item, str):
            if item in ("<", ">") or (item == "&" and k + 1 < n and items[k + 1] == ">"):
                k = _read_redirection(items, k, "", redirections)
            else:
                k += 1
            continue
        written = "".join(c for c, how in item if how == _PLAIN)
        if (len(written) == len(item) and _DESCRIPTOR.fullmatch(written)
                and k + 1 < n and items[k + 1] in ("<", ">")):
            k = _read_redirection(items, k + 1, written, redirections)
            continue
        words.append(_shell_word(item))
        k += 1
    return SegmentReading(tuple(words), tuple(redirections))


def _read_redirection(items: list[str | list[tuple[str, int]]], k: int, descriptor: str,
                      out: list[Redirection]) -> int:
    """``items[k]`` opens a redirection's operator: append the redirection
    and return the index past its word."""
    n = len(items)
    operator = str(items[k])
    k += 1
    while k < n:
        after = items[k]
        if not isinstance(after, str) or not any(op.startswith(operator + after) for op in _REDIRECTIONS):
            break
        operator += after
        k += 1
    word: list[tuple[str, int]] | None = None
    item = items[k] if k < n else None
    if operator == "<<" and isinstance(item, list) and item[:1] == [("-", _PLAIN)]:
        operator, word = "<<-", item[1:] or None
        k += 1
    if word is None:
        while k < n and items[k] in (" ", "\t"):
            k += 1
        item = items[k] if k < n else None
        if item == "(":
            # A comparison inside arithmetic (``(( a > (b) ))``, an arithmetic
            # expansion read as a command): no redirection.
            return k
        if isinstance(item, list):
            word = item
            k += 1
    out.append(Redirection(descriptor, operator, None if word is None else _shell_word(word)))
    return k


def redirections_last(segment: str) -> str | None:
    """``segment`` with the redirections written before its command's name
    moved after its words (``> f cmd`` is ``cmd > f``): bash performs a
    simple command's redirections wherever they stand. None when none stands
    there, or the segment is not a complete shell form."""
    ends: list[int] = []
    try:
        items = _shell_items(segment, ends=ends)
    except _Unreadable:
        return None
    moved: list[tuple[int, int]] = []
    k, n = 0, len(items)
    while k < n:
        item = items[k]
        start = ends[k - 1] if k else 0
        if isinstance(item, str):
            if item in ("<", ">") or (item == "&" and k + 1 < n and items[k + 1] == ">"):
                k = _read_redirection(items, k, "", [])
                moved.append((start, ends[k - 1]))
            elif item in (" ", "\t"):
                k += 1
            else:
                break
            continue
        written = "".join(c for c, how in item if how == _PLAIN)
        if (len(written) == len(item) and _DESCRIPTOR.fullmatch(written)
                and k + 1 < n and items[k + 1] in ("<", ">")):
            k = _read_redirection(items, k + 1, written, [])
            moved.append((start, ends[k - 1]))
            continue
        word = _shell_word(item).written
        if "=" in word and word.split("=", 1)[0].isidentifier():
            k += 1
            continue
        break
    if not moved or k >= n:
        return None
    # They go after the words and before a comment that ends the line.
    comment = next((ends[j - 1] if j else 0 for j in range(k, n)
                    if isinstance(items[j], str) and str(items[j]).startswith("#")), len(segment))
    rest = "".join(segment[a:b] for a, b in zip([0] + [b for _, b in moved], [a for a, _ in moved] + [comment],
                                                 strict=True))
    tail = f" {segment[comment:]}" if comment < len(segment) else ""
    return f"{rest.strip()} {' '.join(segment[a:b].strip() for a, b in moved)}{tail}"


def redirection_files(segment: str, *, writing: bool) -> list[ShellWord]:
    """The files ``segment``'s redirections write (``writing``) or read, each
    as bash opens it: the one file its brace group names (``>{a,}`` writes
    a); a target whose group names several or none, which bash refuses to
    open, or whose group the check does not read, as it is written."""
    files: list[ShellWord] = []
    for redirection in segment_redirections(segment):
        word = redirection.file()
        if word is None or not (redirection.writes() if writing else redirection.reads()):
            continue
        expanded = expanded_words(word)
        files.extend(expanded or [word])
    return files


def expanded_words(word: ShellWord) -> list[ShellWord] | None:
    """The words a word's brace groups give, as bash hands them to the
    command (a group's empty word is dropped); None for a pair the check does
    not read, or past ``_MAX_COMMAND_WORDS`` names."""
    chars = list(word.chars)
    reading = _read_braces(chars)
    if reading is None or reading.names > _MAX_COMMAND_WORDS:
        return None
    if not reading.groups:
        return [word]
    return [_shell_word(w) for w in _write_braces(reading.nodes, chars) if w]


def _handed_words(segment: str) -> list[ShellWord] | None:
    """The words one segment hands its command, before bash expands them:
    past its ``KEY=value`` words and the command's name, without its
    redirections; None when the segment is not a complete shell form."""
    reading = segment_reading(segment)
    if reading is None:
        return None
    words = list(reading.words)
    while words and "=" in words[0].written and words[0].written.split("=", 1)[0].isidentifier():
        words = words[1:]
    return words[1:]


def _readings(words: list[ShellWord]) -> list[_BraceReading] | None:
    readings = []
    for word in words:
        reading = _read_braces(list(word.chars))
        if reading is None:
            return None
        readings.append(reading)
    return readings


def brace_names(segment: str) -> int | None:
    """How many names the brace groups of the words one segment hands its
    command stand for, counted before any is written; None when a pair has a
    form the check does not read. A segment the shell reader cannot read has
    none."""
    words = _handed_words(segment)
    readings = _readings(words) if words is not None else []
    if readings is None:
        return None
    return min(sum(r.names for r in readings if r.groups), _COUNT_CAP)


def redirection_names(segment: str) -> int | None:
    """``brace_names`` for the files ``segment``'s redirections open: how
    many names their groups stand for, None for a pair of a form the check
    does not read."""
    words = [r.file() for r in segment_redirections(segment)]
    readings = _readings([word for word in words if word is not None])
    if readings is None:
        return None
    return min(sum(r.names for r in readings if r.groups), _COUNT_CAP)


def command_words(segment: str) -> list[ShellWord] | None:
    """The words one segment hands its command, past its ``KEY=value`` words
    and the command's name, without its redirections, each brace group
    expanded; None when the segment is not a complete shell form, holds a
    pair the check does not read, or its groups stand for more than
    ``_MAX_COMMAND_WORDS`` names in all. Every reader of a command's words
    starts here."""
    words = _handed_words(segment)
    readings = _readings(words) if words is not None else None
    if words is None or readings is None:
        return None
    if sum(r.names for r in readings if r.groups) > _MAX_COMMAND_WORDS:
        return None
    out: list[ShellWord] = []
    for word, reading in zip(words, readings, strict=True):
        if reading.groups:
            out.extend(_shell_word(w) for w in _write_braces(reading.nodes, list(word.chars)) if w)
        else:
            out.append(word)
    return out


class ProgramEffects(NamedTuple):
    """What an awk or sed command does beyond reading its input files, as its
    options and its program say. ``runs``: it can start a command or run code
    the gate does not see. ``unread``: its program, or the name of a file it
    writes, is not in the command's text (given only by a variable, read from
    a file, computed). ``reads``: the files the program names and the file a
    program is read from; ``writes``: the files the program names.
    ``operands``: its input files, which ``in_place`` (sed's ``-i``) writes."""
    runs: bool
    unread: bool
    reads: tuple[str, ...]
    writes: tuple[str, ...]
    operands: tuple[str, ...]
    in_place: bool


def _long_option(arg: str, names: tuple[str, ...]) -> tuple[bool, bool]:
    """(the long option ``arg`` is one of ``names``, its value is the next
    argument when it takes one). GNU's getopt takes any unambiguous prefix
    (``--fil=``), so a long option counts as every name it is a prefix of."""
    body, eq, _ = arg[2:].partition("=")
    if body and any(name.startswith(body) for name in names):
        return True, not eq
    return False, False


def _option_value(arg: ShellWord, args: list[ShellWord], k: int) -> tuple[ShellWord, int]:
    """A long option's value, fused (``--file=p``) or the next argument at
    ``k``; the index past it."""
    if "=" in arg.written:
        return arg.after(arg.written.index("=") + 1), k
    return (args[k] if k < len(args) else ShellWord("", "")), k + 1


def _given_by_a_variable(program: str) -> bool:
    """The program's text is only the value of shell expansions: none of it
    is in the command."""
    return _VALUE in program and not program.replace(_VALUE, "").strip()


def _a_file(name: str) -> bool:
    return bool(name) and name not in _PROGRAM_STREAMS and not name.startswith(_PROGRAM_STREAM_PREFIX)


def program_effects(name: str, segment: str, placeholders: tuple[str, ...] = ()) -> ProgramEffects:
    """What the awk or sed command ``segment`` runs, writes and reads (``name``
    is the command, one of ``PROGRAM_COMMANDS``): its options as the command's
    getopt reads them, then its program. The command check's tier and its path
    words both read this one answer. A segment the reader cannot split is
    read as running code the gate cannot see. A shell expansion inside the
    program is a value (``"${n}p"``, ``"NR==$n"``); a program sed or awk
    would read as an expansion is read as written (``'$d'``, ``"\\$p"``).
    ``placeholders``: what the program that hands the command on (``xargs``,
    ``find``) replaces in its words."""
    args = None if _VALUE in segment else command_words(segment)
    if args is None:
        return ProgramEffects(True, True, (), (), (), False)
    if name == "sed":
        return _sed_effects(args)
    return _awk_effects(args, placeholders)


# awk's long options by what they give (gawk accepts any unambiguous prefix,
# so a long option counts as every name it is a prefix of; its ``-W
# name[=value]`` is the same long option). The program from a file:
# ``--file``, ``--exec``; program text: ``--source``; code from elsewhere:
# ``--include`` (an awk file), ``--load`` (a native extension); a file awk
# writes itself, its value fused or none: ``--dump-variables``,
# ``--pretty-print``, ``--profile``, ``--debug``; a value: ``--assign``,
# ``--field-separator``.
_AWK_PROGRAM_LONG = ("file", "exec")
_AWK_SOURCE_LONG = ("source",)
_AWK_WRITES_LONG = ("dump-variables", "pretty-print", "profile", "debug")
_AWK_CODE_LONG = ("include", "load", *_AWK_WRITES_LONG)
_AWK_VALUE_LONG = ("assign", "field-separator")
# Short options, read as getopt reads a cluster (``-bf p.awk`` is ``-b -f
# p.awk``): the letters before the first one that takes a value are plain
# switches. ``-f``/``-E`` the program from a file, ``-i`` an awk file to
# include, ``-l`` an extension, ``-d``/``-o``/``-p``/``-D`` a file awk writes
# (their value only in the cluster itself), ``-e`` program text,
# ``-v``/``-F``/``-W`` a value (the rest of the cluster, or the next argument).
_AWK_VALUE_LETTERS = frozenset("eEfFilvW")
_AWK_OPTIONAL_LETTERS = frozenset("dDop")
# A call that starts a command or code the gate does not see: ``system(``,
# ``getline``, ``@load``, ``@include``, read on the whole program
# (deliberately broad: in a string too). gawk's indirect call ``@name(``
# (``f = "system"; @f("id")``) and a pipe are read on the program's tokens, so
# an address in a string still reads.
_AWK_RUNS = re.compile(r"\bsystem[ \t]*\(|\bgetline\b|@load\b|@include\b")
_AWK_WORD = re.compile(r"[A-Za-z_]\w*|[0-9]+(?:\.[0-9]*)?(?:[eE][+-]?[0-9]+)?|\.[0-9]+")
_AWK_OPERATORS = ("**=", ">>", "|&", "||", "&&", ">=", "<=", "==", "!=", "!~", "++", "--",
                  "+=", "-=", "*=", "/=", "%=", "^=", "**")
# A ``/`` is a division after a token that ends an operand: a name or a
# number, a string, a regular expression, ``)``, ``]``, a postfix ``++`` or
# ``--``. After any other token it opens a regular
# expression, as awk's grammar reads it: after an operator, a bracket, a
# newline, and after awk's words that an operand follows (``print``,
# ``printf``, ``return``, ``case``, …), which end none.
_AWK_OPERAND_ENDS = frozenset({")", "]", "++", "--"})
_AWK_KEYWORDS = frozenset({
    "BEGIN", "END", "BEGINFILE", "ENDFILE", "function", "func", "if", "else", "while", "for",
    "do", "break", "continue", "next", "nextfile", "exit", "return", "delete", "in", "print",
    "printf", "switch", "case", "default",
})


def _awk_cluster(arg: str) -> tuple[str, int]:
    """A single-dash argument read as a getopt cluster: the first letter
    that takes a value (or writes a file) and the index in ``arg`` where its
    fused value starts (``len(arg)`` when its value is the next argument);
    ("", 0) when every letter is a plain switch."""
    for i, ch in enumerate(arg[1:], start=2):
        if ch in _AWK_VALUE_LETTERS or ch in _AWK_OPTIONAL_LETTERS:
            return ch, i
    return "", 0


def _awk_w_kind(value: str) -> str:
    """What a ``-W name[=value]`` names: "program" (a program file, mawk's
    ``-W exec``), "code" (code from elsewhere, a file awk writes), "source"
    (program text), "" otherwise."""
    as_long = "--" + value
    if _long_option(as_long, _AWK_PROGRAM_LONG)[0]:
        return "program"
    if _long_option(as_long, _AWK_CODE_LONG)[0]:
        return "code"
    if _long_option(as_long, _AWK_SOURCE_LONG)[0]:
        return "source"
    return ""


def _awk_effects(args: list[ShellWord], placeholders: tuple[str, ...] = ()) -> ProgramEffects:
    """awk's options and program (``program_effects``). A program from a
    file, code from elsewhere and a file awk writes by an option run code the
    gate does not see; a program's file is a file awk reads. A program given
    by ``-f``, ``-E``, ``-e``, a long option or ``-W``'s ``exec``, ``file``
    or ``source`` leaves every operand an input file; ``-W exec`` with no
    ``=`` takes the next word for its file, as mawk does. A program word the
    outer shell or the program that hands the command on fills in
    (``ShellWord.filled_in``) is one the gate does not see whole."""
    programs: list[ShellWord] = []
    files: list[str] = []
    operands: list[ShellWord] = []
    runs = from_flag = False
    k = 0
    while k < len(args):
        word = args[k]
        arg = word.written
        k += 1
        if arg == "--":
            operands.extend(args[k:])
            break
        if not arg.startswith("-") or arg == "-":
            operands.append(word)
            continue
        if arg.startswith("--"):
            if _long_option(arg, _AWK_PROGRAM_LONG)[0]:
                file, k = _option_value(word, args, k)
                files.append(file.written)
                runs = from_flag = True
            elif _long_option(arg, _AWK_SOURCE_LONG)[0]:
                value, k = _option_value(word, args, k)
                from_flag = True
                programs.append(value)
            elif _long_option(arg, _AWK_WRITES_LONG)[0]:
                runs = True
            elif _long_option(arg, _AWK_CODE_LONG)[0]:
                _, k = _option_value(word, args, k)
                runs = True
            elif _long_option(arg, _AWK_VALUE_LONG)[0]:
                _, k = _option_value(word, args, k)
            continue
        letter, at = _awk_cluster(arg)
        value = word.after(at)
        if letter in _AWK_VALUE_LETTERS and at == len(arg):
            value = args[k] if k < len(args) else ShellWord("", "")
            k += 1
        if letter in ("f", "E"):
            files.append(value.written)
            runs = from_flag = True
        elif letter == "e":
            from_flag = True
            programs.append(value)
        elif letter in ("i", "l", *_AWK_OPTIONAL_LETTERS):
            runs = True
        elif letter == "W":
            kind = _awk_w_kind(value.written)
            given = value.after(value.written.index("=") + 1) if "=" in value.written else None
            if kind == "program":
                if given is None:
                    given = args[k] if k < len(args) else ShellWord("", "")
                    k += 1
                files.append(given.written)
                runs = from_flag = True
            elif kind == "code":
                runs = True
            elif kind == "source":
                from_flag = True
                programs.append(given if given is not None else ShellWord("", ""))
    if not from_flag and operands:
        programs.append(operands.pop(0))
    unread = False
    writes: list[str] = []
    for word in programs:
        program = word.value
        if _given_by_a_variable(program):
            unread = True
            continue
        unread = unread or word.filled_in(*placeholders)
        tokens = _awk_tokens(program)
        runs = runs or bool(_AWK_RUNS.search(program)) or _awk_tokens_run(tokens)
        targets, computed = _awk_print_targets(tokens)
        writes.extend(targets)
        unread = unread or computed or any(kind == "open" for kind, _ in tokens)
    return ProgramEffects(runs, unread, tuple(f for f in files if _a_file(f)),
                          tuple(w for w in writes if _a_file(w)),
                          tuple(w.written for w in operands), False)


def _awk_tokens(program: str) -> list[tuple[str, str]]:
    """An awk program as its tokens, each (kind, text): "str" (a string
    literal's body), "re" (a regular expression literal), "word" (a name or
    a number), "op" (an operator or a bracket) and "nl" (a newline);
    comments and blanks dropped. A ``/`` opens a regular expression where no
    operand ends (``_AWK_OPERAND_ENDS``); one that does not close on its
    line is an "open" token: the reader cannot tell it from a division."""
    out: list[tuple[str, str]] = []
    i, n = 0, len(program)
    while i < n:
        c = program[i]
        if c in " \t\r":
            i += 1
            continue
        if c == "\\" and program[i + 1:i + 2] == "\n":
            i += 2
            continue
        if c == "\n":
            out.append(("nl", c))
            i += 1
            continue
        if c == "#":
            j = program.find("\n", i)
            i = n if j < 0 else j
            continue
        if c == '"':
            j = i + 1
            while j < n and program[j] != '"':
                j += 2 if program[j] == "\\" else 1
            out.append(("str", program[i + 1:j]))
            i = j + 1
            continue
        if c == "/" and not _awk_operand_ended(out):
            j = i + 1
            while j < n and program[j] not in "/\n":
                if program[j] == "[":
                    j = _bracket_end(program, j)
                    if j < 0:
                        j = n
                    continue
                j += 2 if program[j] == "\\" else 1
            out.append(("re" if j < n and program[j] == "/" else "open", program[i + 1:j]))
            i = j + 1
            continue
        if c == _VALUE:
            out.append(("word", c))
            i += 1
            continue
        m = _AWK_WORD.match(program, i)
        if m:
            out.append(("word", m.group()))
            i = m.end()
            continue
        op = next((o for o in _AWK_OPERATORS if program.startswith(o, i)), c)
        out.append(("op", op))
        i += len(op)
    return out


def _awk_operand_ended(tokens: list[tuple[str, str]]) -> bool:
    """The last token ends an operand: a ``/`` after it is a division."""
    if not tokens:
        return False
    kind, text = tokens[-1]
    if kind in ("str", "re"):
        return True
    if kind == "word":
        return text not in _AWK_KEYWORDS
    return kind == "op" and text in _AWK_OPERAND_ENDS


def _awk_tokens_run(tokens: list[tuple[str, str]]) -> bool:
    """A pipe to or from a command (``|``, ``|&``; ``||`` aside) or gawk's
    indirect call (``@name(``)."""
    for k, (kind, text) in enumerate(tokens):
        if kind != "op":
            continue
        if text in ("|", "|&"):
            return True
        if (text == "@" and tokens[k + 1:k + 2] and tokens[k + 1][0] == "word"
                and tokens[k + 2:k + 3] == [("op", "(")]):
            return True
    return False


def _awk_print_targets(tokens: list[tuple[str, str]]) -> tuple[list[str], bool]:
    """The files a ``print`` or ``printf`` statement writes: its output
    redirect (``>`` or ``>>`` at the statement's own level, outside
    parentheses and brackets) with a string literal for its target; and
    whether some statement writes to a target that is no literal (a field,
    a variable, a concatenation). A comparison inside parentheses, a
    comparison in a pattern and a ``>`` inside a regular expression are no
    redirects."""
    targets: list[str] = []
    computed = False
    for k, (kind, text) in enumerate(tokens):
        if kind != "word" or text not in ("print", "printf"):
            continue
        depth = 0
        j = k + 1
        while j < len(tokens):
            kind_j, text_j = tokens[j]
            if kind_j == "nl" or (kind_j == "op" and depth == 0 and text_j in (";", "}", ")")):
                break
            if kind_j == "op" and text_j in ("(", "["):
                depth += 1
            elif kind_j == "op" and text_j in (")", "]"):
                depth -= 1
            elif kind_j == "op" and depth == 0 and text_j in (">", ">>"):
                end = j + 1
                while end < len(tokens) and not (
                        tokens[end][0] == "nl" or tokens[end] in (("op", ";"), ("op", "}"))):
                    end += 1
                target = tokens[j + 1:end]
                if len(target) == 1 and target[0][0] == "str" and _VALUE not in target[0][1]:
                    targets.append(target[0][1])
                else:
                    computed = True
                break
            j += 1
    return targets, computed


# sed's long options: a script (``--expression``), a script's file
# (``--file``), a value (``--line-length``), each its value fused or the next
# argument, and in place (``--in-place``, its suffix fused or none). GNU's
# getopt takes a prefix, as awk's does.
_SED_SCRIPT_LONG = ("expression",)
_SED_FILE_LONG = ("file",)
_SED_VALUE_LONG = ("line-length",)
_SED_IN_PLACE_LONG = ("in-place",)
# Short options, read as getopt reads a cluster: ``-e`` a script, ``-f`` a
# script's file, ``-l`` a line length (the rest of the cluster or the next
# argument); ``-i`` in place (BSD's ``-I`` too), its suffix the rest of the
# cluster, or BSD's separate empty one (``-i ''``).
_SED_VALUE_LETTERS = frozenset("efl")
_SED_IN_PLACE_LETTERS = frozenset("iI")
# The commands that take nothing after them, and those that take an
# optional number.
_SED_PLAIN = frozenset("{}=dDgGhHnNpPxzF")
_SED_NUMBERED = frozenset("qQlL")


def _sed_effects(args: list[ShellWord]) -> ProgramEffects:
    """sed's options and script (``program_effects``): every ``-e`` script,
    or the first operand when there is none, read as sed reads it; a script
    from a file (``-f``) is unread, and its file is a file sed reads. After
    BSD's separate empty suffix
    (``-i ''``) the first operand is the script to BSD's sed and a file to
    GNU's, which reads the empty word as its script: it is read as both."""
    scripts: list[str] = []
    files: list[str] = []
    operands: list[ShellWord] = []
    from_file = in_place = bsd_suffix = False
    k = 0
    while k < len(args):
        word = args[k]
        arg = word.written
        k += 1
        if arg == "--":
            operands.extend(args[k:])
            break
        if not arg.startswith("-") or arg == "-":
            operands.append(word)
            continue
        if arg.startswith("--"):
            if _long_option(arg, _SED_SCRIPT_LONG)[0]:
                value, k = _option_value(word, args, k)
                scripts.append(value.value)
            elif _long_option(arg, _SED_FILE_LONG)[0]:
                file, k = _option_value(word, args, k)
                files.append(file.written)
                from_file = True
            elif _long_option(arg, _SED_IN_PLACE_LONG)[0]:
                in_place = True
            elif _long_option(arg, _SED_VALUE_LONG)[0]:
                _, k = _option_value(word, args, k)
            continue
        for i, letter in enumerate(arg[1:], start=2):
            if letter in _SED_IN_PLACE_LETTERS:
                in_place = True
                if i == len(arg) and k < len(args) and args[k].written == "":
                    bsd_suffix = True
                    k += 1
                break
            if letter in _SED_VALUE_LETTERS:
                value = word.after(i)
                if i == len(arg):
                    value = args[k] if k < len(args) else ShellWord("", "")
                    k += 1
                if letter == "e":
                    scripts.append(value.value)
                elif letter == "f":
                    files.append(value.written)
                    from_file = True
                break
    if not scripts and not from_file and operands:
        scripts.append(operands[0].value if bsd_suffix else operands.pop(0).value)
    unread = from_file or any(_given_by_a_variable(s) for s in scripts)
    runs, script_reads, writes, readable = _sed_script(
        "\n".join(s for s in scripts if not _given_by_a_variable(s)))
    return ProgramEffects(runs, unread or not readable,
                          tuple(r for r in [*files, *script_reads] if _a_file(r)),
                          tuple(w for w in writes if _a_file(w)),
                          tuple(w.written for w in operands), in_place)


class _SedUnreadable(Exception):
    """The script is not one sed reads (an unknown command, an open part)."""


# Where a sed reads a bracket expression whole (``[/]``), as (in a regular
# expression of ``s`` or of an address, in a part of ``y``): GNU's sed and
# BSD's (a Mac's) in a regular expression, BSD's in ``y`` too; an older sed
# nowhere. A replacement holds none in any of them.
_SED_DIALECTS = ((True, False), (True, True), (False, False))


def _sed_script(script: str) -> tuple[bool, list[str], list[str], bool]:
    """A sed script as each sed reads it (``_SED_DIALECTS``): (it runs a
    command; the files it reads; the files it writes; it was read to its
    end). A reading that does not parse is one that sed refuses, so it runs
    nothing there. When the readings that parse agree, that is the answer;
    when they part, or none parses, the script is unread and every effect any
    reading saw is kept."""
    readings = [_sed_reading(script, *dialect) for dialect in _SED_DIALECTS]
    parsed = [r for r in readings if r[3]]
    if parsed and all(r[:3] == parsed[0][:3] for r in parsed):
        return parsed[0]
    runs = any(r[0] for r in readings)
    reads = sorted({p for r in readings for p in r[1]})
    writes = sorted({p for r in readings for p in r[2]})
    return runs, reads, writes, False


def _sed_reading(script: str, regex_brackets: bool, y_brackets: bool,
                 ) -> tuple[bool, list[str], list[str], bool]:
    """One sed's reading of a script (``_sed_script``): it runs a command
    (``e``, the ``e`` flag of ``s``); the files it reads (``r``, ``R``); the
    files it writes (``w``, ``W``, the ``w`` flag of ``s``); it was read to
    its end. The text of ``a``, ``i`` and ``c``, labels, branches, blocks and
    comments are read as sed reads them; a file name runs to the end of its
    line. ``regex_brackets`` and ``y_brackets``: where this sed reads a
    bracket expression whole."""
    runs = False
    reads: list[str] = []
    writes: list[str] = []
    i, n = 0, len(script)

    def line_end(j: int) -> int:
        end = script.find("\n", j)
        return n if end < 0 else end

    try:
        while i < n:
            if script[i] in " \t\n;":
                i += 1
                continue
            if script[i] == "#":
                i = line_end(i)
                continue
            i = _sed_addresses(script, i, regex_brackets)
            if i >= n:
                raise _SedUnreadable
            command = script[i]
            i += 1
            if command in _SED_PLAIN:
                if command == "{":
                    continue
            elif command in _SED_NUMBERED:
                while i < n and (script[i] in " \t" or _sed_number(script[i])):
                    i += 1
            elif command in ":btTv":
                while i < n and script[i] not in ";\n":
                    if script[i] == _VALUE:
                        raise _SedUnreadable
                    i += 1
            elif command in "aic":
                i = _sed_text_end(script, i)
            elif command in "rRwW":
                name = _sed_file_name(script[i:line_end(i)])
                (reads if command in "rR" else writes).append(name)
                i = line_end(i)
            elif command == "e":
                runs = True
                i = line_end(i)
            elif command in "sy":
                if i >= n or script[i] in "\n\\":
                    raise _SedUnreadable
                delimiter = script[i]
                first = regex_brackets if command == "s" else y_brackets
                i = _sed_part_end(script, i + 1, delimiter, brackets=first)
                i = _sed_part_end(script, i, delimiter, brackets=command == "y" and y_brackets)
                while command == "s" and i < n and script[i] in "gpiImMe0123456789":
                    runs = runs or script[i] == "e"
                    i += 1
                if command == "s" and i < n and script[i] == "w":
                    writes.append(_sed_file_name(script[i + 1:line_end(i)]))
                    i = line_end(i)
            else:
                raise _SedUnreadable
            while i < n and script[i] in " \t":
                i += 1
            if i < n and script[i] not in ";\n}#":
                raise _SedUnreadable
    except _SedUnreadable:
        return runs, reads, writes, False
    return runs, reads, writes, True


def _sed_number(c: str) -> bool:
    """A character of a number: a digit, or a shell expansion's value."""
    return c.isdigit() or c == _VALUE


def _sed_file_name(text: str) -> str:
    """The file a ``r``, ``R``, ``w`` or ``W`` command or the ``w`` flag
    names: the rest of its line. A name a shell expansion gives is not read."""
    if _VALUE in text:
        raise _SedUnreadable
    return text.strip()


def _sed_part_end(script: str, i: int, delimiter: str, *, brackets: bool) -> int:
    """The index past the ``delimiter`` that ends a part of an ``s`` or ``y``
    command or a regular expression address, from ``i``; a backslash takes
    the next character, and with ``brackets`` a bracket expression is read
    whole (``_bracket_end``). A part ends on its line."""
    n = len(script)
    while i < n:
        c = script[i]
        if c == "\\":
            i += 2
            continue
        if c == delimiter:
            return i + 1
        if c == "\n":
            raise _SedUnreadable
        if c == "[" and brackets:
            if delimiter == "]":
                raise _SedUnreadable
            i = _bracket_end(script, i)
            if i < 0:
                raise _SedUnreadable
            continue
        i += 1
    raise _SedUnreadable


def _bracket_end(text: str, i: int) -> int:
    """The index past the bracket expression that opens at ``text[i]``, as
    sed and awk read one: a ``^`` and then a ``]`` right after the opening
    stand for themselves, a class, an equivalence class or a collating
    element (``[:alpha:]``, ``[=a=]``, ``[.-.]``) is read whole, and a
    backslash is a character of its own; -1 when it does not close on its
    line."""
    n = len(text)
    j = i + 1
    if j < n and text[j] == "^":
        j += 1
    if j < n and text[j] == "]":
        j += 1
    while j < n and text[j] != "]":
        if text[j] == "\n":
            return -1
        if text[j] == "[" and j + 1 < n and text[j + 1] in ".:=":
            close = text.find(text[j + 1] + "]", j + 2)
            if close < 0 or "\n" in text[j:close]:
                return -1
            j = close + 2
            continue
        j += 1
    return -1 if j >= n else j + 1


def _sed_addresses(script: str, i: int, brackets: bool) -> int:
    """The index past a command's addresses (none, one or a range) and any
    ``!``; ``brackets``: as ``_sed_part_end``'s."""
    n = len(script)
    i = _sed_address(script, i, brackets)
    while i < n and script[i] in " \t":
        i += 1
    if i < n and script[i] == ",":
        i += 1
        while i < n and script[i] in " \t":
            i += 1
        if i < n and script[i] in "+~":
            i += 1
            while i < n and _sed_number(script[i]):
                i += 1
        else:
            i = _sed_address(script, i, brackets)
    while i < n and script[i] in " \t!":
        i += 1
    return i


def _sed_address(script: str, i: int, brackets: bool) -> int:
    """The index past one address at ``i`` (a line, ``first~step``, ``$``, a
    regular expression with its flags), or ``i`` when there is none."""
    n = len(script)
    if i < n and _sed_number(script[i]):
        while i < n and (_sed_number(script[i]) or script[i] == "~"):
            i += 1
        return i
    if i < n and script[i] == "$":
        return i + 1
    if i < n and script[i] in "/\\":
        if script[i] == "\\":
            if i + 1 >= n:
                raise _SedUnreadable
            i = _sed_part_end(script, i + 2, script[i + 1], brackets=brackets)
        else:
            i = _sed_part_end(script, i + 1, "/", brackets=brackets)
        while i < n and script[i] in "IM":
            i += 1
    return i


def _sed_text_end(script: str, i: int) -> int:
    """The index past the text of ``a``, ``i`` or ``c`` from ``i``: the rest
    of the line (GNU's one-line form, ``a text``), or after ``a\\`` the lines
    that follow while a line ends in a backslash."""
    n = len(script)
    while i < n and script[i] in " \t":
        i += 1
    if i < n and script[i] == "\\":
        i += 1
        if i < n and script[i] == "\n":
            i += 1
    while True:
        end = script.find("\n", i)
        if end < 0:
            return n
        line = script[i:end]
        if (len(line) - len(line.rstrip("\\"))) % 2 == 1:
            i = end + 1
            continue
        return end


# --- rsync and scp -----------------------------------------------------------

def remote_operand(arg: str) -> bool:
    """An ``rsync``/``scp`` operand that names another host, never a local
    path: ``rsync://…``, a bracketed host followed by ``:`` (``[::1]:p``,
    ``user@[::1]:p``), or a ``:`` at index 1 or later before the first ``/``
    (``host:p``, ``user@host:``, ``host::module``). A one-letter host before
    nothing, ``/`` or ``\\`` is a Windows drive (local); a leading ``:``,
    ``./a:b`` and ``dir/a:b`` are local."""
    if arg.lower().startswith("rsync://"):
        return True
    bracket = arg.find("[")
    if bracket >= 0 and (bracket == 0 or arg[bracket - 1] == "@"):
        close = arg.find("]", bracket)
        return close > 0 and arg[close + 1:close + 2] == ":"
    colon = arg.find(":")
    if colon < 1:
        return False
    slash = arg.find("/")
    if 0 <= slash < colon:
        return False
    return not (colon == 1 and arg[0].isalpha() and arg[2:3] in ("", "/", "\\"))


# rsync's short options that take a value, in a getopt cluster (``-avze
# ssh``): -B --block-size, -e --rsh, -f --filter, -M --remote-option,
# -T --temp-dir, -@ --modify-window. A letter after the first of them is
# part of that option's value. rsync takes no abbreviated long option.
_RSYNC_VALUE_LETTERS = frozenset("BefMT@")
_RSYNC_RSH = "--rsh"
# The remote shell rsync runs when none is named: naming it adds nothing.
_RSYNC_DEFAULT_RSH = "ssh"
# The command rsync runs on the other host in place of its own.
_RSYNC_PATH = "--rsync-path"
# rsync's long options whose value may be the next word.
_RSYNC_LONG_VALUES = frozenset({
    "--address", "--backup-dir", "--block-size", "--bwlimit", "--checksum-choice",
    "--checksum-seed", "--chmod", "--chown", "--compare-dest", "--compress-choice",
    "--compress-level", "--contimeout", "--copy-as", "--copy-dest", "--debug",
    "--early-input", "--exclude", "--exclude-from", "--files-from", "--filter",
    "--groupmap", "--iconv", "--include", "--include-from", "--info", "--link-dest",
    "--log-file", "--log-file-format", "--max-alloc", "--max-delete", "--max-size",
    "--min-size", "--modify-window", "--only-write-batch", "--out-format", "--outbuf",
    "--partial-dir", "--password-file", "--port", "--protocol", "--read-batch",
    "--remote-option", "--skip-compress", "--sockopts", "--stderr", "--stop-after",
    "--stop-at", "--suffix", "--temp-dir", "--timeout", "--usermap", "--write-batch",
})


def rsync_shell_option(arg: str) -> tuple[bool, str | None]:
    """Whether one rsync argument names the remote shell (``-e``, ``--rsh``,
    a cluster whose first value-taking letter is ``e``), with its value
    when the argument carries it (``-essh``, ``--rsh=ssh``), None when the
    value is the next word."""
    if arg == _RSYNC_RSH:
        return True, None
    if arg.startswith(_RSYNC_RSH + "="):
        return True, arg[len(_RSYNC_RSH) + 1:]
    if arg.startswith("--") or not arg.startswith("-"):
        return False, None
    for i, letter in enumerate(arg[1:], 1):
        if letter in _RSYNC_VALUE_LETTERS:
            return letter == "e", (arg[i + 1:] or None)
    return False, None


class RsyncWords(NamedTuple):
    """An ``rsync`` segment's arguments as rsync reads them: the remote
    shells it names, its ``--rsync-path`` commands and its operands."""
    shells: list[str]
    rsync_paths: list[str]
    operands: list[str]


def rsync_words(segment: str) -> RsyncWords:
    """Read an ``rsync`` segment (popt: options anywhere before ``--``; a
    long option's value fused or the next word). A long option this table
    does not know takes no value here, so its value reads as an operand: a
    stricter answer, never a looser one."""
    words = RsyncWords([], [], [])
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return words
    while tokens and "=" in tokens[0] and tokens[0].split("=", 1)[0].isidentifier():
        name, assigned = tokens.pop(0).split("=", 1)
        if name == "RSYNC_RSH":
            words.shells.append(assigned)
    k, done = 1, False
    while k < len(tokens):
        arg = tokens[k]
        k += 1
        if done or not arg.startswith("-") or arg == "-":
            words.operands.append(arg)
            continue
        if arg == "--":
            done = True
            continue
        is_shell, value = rsync_shell_option(arg)
        name, eq, fused = arg.partition("=")
        if is_shell or name == _RSYNC_PATH:
            if not is_shell:
                value = fused if eq else None
            if value is None:
                value, k = (tokens[k] if k < len(tokens) else ""), k + 1
            (words.shells if is_shell else words.rsync_paths).append(value)
        elif name in _RSYNC_LONG_VALUES and not eq:
            k += 1
        elif not arg.startswith("--"):
            letters = arg[1:]
            for i, letter in enumerate(letters):
                if letter in _RSYNC_VALUE_LETTERS:
                    k += 0 if letters[i + 1:] else 1
                    break
    return words


def rsync_remote_shells(segment: str) -> list[str]:
    """The remote shells an ``rsync`` segment names (``-e CMD``,
    ``--rsh=CMD``, a leading ``RSYNC_RSH=CMD``): rsync runs each as a
    command, so each is checked as one, never as a path. A bare ``ssh`` is
    the shell rsync runs anyway and is no extra command."""
    return [shell for shell in rsync_words(segment).shells
            if shell.strip() not in ("", _RSYNC_DEFAULT_RSH)]


def rsync_reaches_host(segment: str) -> bool:
    """Whether an ``rsync`` copies to or from another host (an operand on
    one): scp's gate, where a local copy keeps the edit tier."""
    return any(remote_operand(arg) for arg in rsync_words(segment).operands)


# scp's options that take a value (``-c -D -F -i -J -l -o -P -S -X``).
SCP_VALUE_LETTERS = frozenset("cDFiJloPSX")
# What a shell reads as more than one word, or as an expansion, in a path.
_SHELL_SEPARATORS = frozenset(";|&$`\n")
_SCP_SCHEME = "scp://"
_RSYNC_SCHEME = "rsync://"


def scp_operands(segment: str) -> list[str]:
    """An ``scp`` segment's operands (getopt: a value letter takes the rest
    of its cluster or the next word, ``--`` ends the options)."""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return []
    while tokens and "=" in tokens[0] and tokens[0].split("=", 1)[0].isidentifier():
        tokens.pop(0)
    operands: list[str] = []
    k, done = 1, False
    while k < len(tokens):
        arg = tokens[k]
        k += 1
        if done or not arg.startswith("-") or arg == "-":
            operands.append(arg)
        elif arg == "--":
            done = True
        else:
            for i, letter in enumerate(arg[1:], 1):
                if letter in SCP_VALUE_LETTERS:
                    k += 0 if arg[i + 1:] else 1
                    break
    return operands


def _remote_path(arg: str) -> str | None:
    """The path of a remote ``scp``/``rsync`` operand, as the far side gets
    it; None for an rsync server operand (``host::module``, ``rsync://``),
    which no shell reads."""
    low = arg.lower()
    if low.startswith(_RSYNC_SCHEME):
        return None
    if low.startswith(_SCP_SCHEME):
        tail = arg[len(_SCP_SCHEME):]
        return tail[tail.find("/") + 1:] if "/" in tail else ""
    close = arg.find("]") if arg.find("[") >= 0 else -1
    rest = arg[close + 2:] if close >= 0 else arg[arg.find(":") + 1:]
    return None if rest.startswith(":") else rest


def remote_shell_paths(cmd_name: str, segment: str) -> list[str]:
    """The remote paths of an ``scp`` or ``rsync`` that a shell on the far
    side may read as a command line: legacy scp (``-O``) and rsync's
    ``--old-args`` hand the path to the far side's shell, so a separator or
    an expansion in it runs there. Each is judged as the other host's
    command; a path with none of them is a file name either way."""
    if cmd_name == "scp":
        operands = scp_operands(segment)
    elif cmd_name == "rsync":
        operands = rsync_words(segment).operands
    else:
        return []
    paths = (_remote_path(arg) for arg in operands if remote_operand(arg))
    return [path for path in paths if path and any(c in _SHELL_SEPARATORS for c in path)]


def identity_scope(path: str) -> str:
    """The read path an scp identity (``-i``) is checked as: the folder that
    holds its ``.ssh`` directory, or the file itself when it is outside one.
    Running scp uses the key without disclosing it, as ssh does, so the key
    is judged for whose folder it sits in (another user's key stays
    refused), never by the rule that refuses every ``.ssh`` file a tool
    reads."""
    parts = path.split("/")
    for i, part in enumerate(parts):
        if part.lower() == ".ssh":
            return "/".join(parts[:i]) or ("/" if path.startswith("/") else ".")
    return path

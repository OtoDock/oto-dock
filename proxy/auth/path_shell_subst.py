"""Command-substitution and expansion scanner for the shell command gate.

A ``$( … )``, ``<( … )``, ``>( … )`` or backtick substitution restarts the
quoting context inside it, so neither the segment splitter nor shlex can see
through one from the outside: a ``|`` inside it belongs to the inner
command, a ``'`` inside ``"…"`` is literal there, and a ``"`` inside a
single-quoted span inside the substitution is literal too. The scanner
finds where each substitution ends and lifts it out into a placeholder
token, so the outer command is analysed with the substitution's text
removed and the inner command is classified on its own.

Placeholders are ordinary word characters: they survive shlex, they never
match a command tier (an outer command that IS a substitution stays
unknown) and they never resolve as a path (the gate skips any path token
carrying one).

``expansion_end`` is the one reader of where a ``${…}`` ends, as bash 5.1
reads it; ``subst_end`` and ``lift_substitutions`` ask it. It marks the
``${…}`` that a reader toggling at each quote, or another shell, reads
otherwise, and names bash 5.3's command form, which is lifted like a
substitution.
"""

from typing import NamedTuple

PLACEHOLDER_PREFIX = "__OTO_SUBST_"
# What follows ``${`` in bash 5.3's command form (``${ cmd; }``, ``${| cmd; }``).
COMMAND_FORM = (" ", "\t", "\n", "|")
# How many substitutions and expansions deep the scanners read, each a call
# of the other: past it the nested one reads as never closed, which its
# callers judge as the rest of the text (a command far deeper than the check
# reads, ``_MAX_BASH_DEPTH``), well under the interpreter's own limit.
_MAX_SCAN_LEVEL = 100


def has_placeholder(text: str) -> bool:
    return PLACEHOLDER_PREFIX in text


def fixed_part(text: str) -> str:
    """The text before its first substitution: what is known of a word whose
    rest the shell writes at run time."""
    return text.split(PLACEHOLDER_PREFIX, 1)[0]


def _placeholder(n: int) -> str:
    return f"{PLACEHOLDER_PREFIX}{n}__"


def backtick_end(s: str, i: int) -> tuple[int, bool]:
    """``s[i]`` is an opening backtick. Return ``(end, closed)``: the index
    just past the closing backtick, or ``len(s)`` when there is none.
    Quotes do not protect a backtick inside the old-style form; only a
    backslash does."""
    j, n = i + 1, len(s)
    while j < n:
        c = s[j]
        if c == "\\":
            j += 2
            continue
        if c == "`":
            return j + 1, True
        j += 1
    return n, False


class Expansion(NamedTuple):
    """Where a ``${…}`` ends. ``end``: the index past its closing brace as
    bash 5.1 reads it, ``len(s)`` when it never closes (``closed`` false).
    ``marked``: it holds a ``<(`` or ``>(`` (dash, ash and bash 3.2 end it at
    its first brace), or a single quote while it stands in double quotes or
    holds one (bash's POSIX mode takes a single quote there for a letter,
    and a reader that toggles at each quote misreads a nested string).
    ``command``: bash 5.3's command form, whose text is a command."""
    end: int
    closed: bool
    marked: bool
    command: bool


def expansion_end(s: str, i: int, quoted: bool = False) -> Expansion:
    """``s[i:i + 2]`` is ``${``, inside double quotes when ``quoted``. One pass
    with a stack of open contexts, so a nest of any depth ends: in a ``${…}``
    a backslash takes the next character, ``}`` closes, ``'`` opens a single
    quoted string and ``$'`` an ANSI-C one, ``"`` and ``$"`` a nested double
    quoted string, a backtick, ``$(``, ``<(`` and ``>(`` end where their own
    scanners say, ``${`` opens a nested one; in a nested string ``"`` closes
    and a single quote is a letter. The command form closes at a ``}`` after
    a list's end (``;``, ``&``, a newline)."""
    return _expansion_end(s, i, quoted, {})


def _expansion_end(s: str, i: int, quoted: bool, ends: dict[int, tuple[int, bool]],
                   level: int = 0) -> Expansion:
    n = len(s)
    command = s[i + 2:i + 3] in COMMAND_FORM
    if level > _MAX_SCAN_LEVEL:
        return Expansion(n, False, True, command)
    # Each open context: "}" a ${…} inside double quotes, "{" one outside them, '"' a nested string.
    stack = ["}" if quoted else "{"]
    single = double = paren = False
    # The command form's last character that is no blank, at its own level,
    # and the brace groups open in it.
    last = ";"
    groups = 0
    j = i + 2
    while j < n:
        c = s[j]
        top = stack[-1]
        if c == "\\":
            j += 2
            continue
        if top == '"':
            if c == '"':
                stack.pop()
                j += 1
            elif c == "`":
                j = backtick_end(s, j)[0]
            elif s.startswith("$(", j):
                j = _subst_end(s, j, ends, level + 1)[0]
            elif s.startswith("${", j):
                stack.append("}")
                j += 2
            else:
                single = single or c == "'"
                j += 1
            continue
        if command and len(stack) == 1:
            ends_a_list = last in (";", "&", "\n")
            if c not in (" ", "\t"):
                last = c
            if c == "{" and s[j + 1:j + 2] in (" ", "\t", "\n"):
                groups += 1
            if c == "}" and (not ends_a_list or groups):
                if ends_a_list:
                    groups -= 1
                j += 1
                continue
        if c == "}":
            stack.pop()
            j += 1
            if not stack:
                marked = not command and (paren or (single and (quoted or double)))
                return Expansion(j, True, marked, command)
        elif c == "'" or s.startswith("$'", j):
            single = True
            k = j + (2 if c == "$" else 1)
            while k < n and s[k] != "'":
                k += 2 if s[k] == "\\" and c == "$" else 1
            j = k + 1
        elif c == '"' or s.startswith('$"', j):
            double = True
            stack.append('"')
            j += 2 if c == "$" else 1
        elif c == "`":
            j = backtick_end(s, j)[0]
        elif s.startswith(("$(", "<(", ">("), j):
            paren = paren or c != "$"
            j = _subst_end(s, j, ends, level + 1)[0]
        elif s.startswith("${", j):
            stack.append(top)
            j += 2
        else:
            j += 1
    return Expansion(n, False, True, command)


def holds_a_quote_in_an_expansion(s: str) -> bool:
    """A ``${…}`` in ``s`` holds a single quote, read to the end bash gives
    it: the quote readings of the shells and of a reader that toggles at
    each quote may part ways after it."""
    j = s.find("${")
    while j >= 0:
        e = expansion_end(s, j)
        if s.find("'", j, e.end) >= 0:
            return True
        j = s.find("${", max(e.end, j + 2))
    return False


def subst_end(s: str, i: int) -> tuple[int, bool]:
    """``_subst_end`` with a memo of its own."""
    return _subst_end(s, i, {})


def _subst_end(s: str, i: int, ends: dict[int, tuple[int, bool]], level: int = 0) -> tuple[int, bool]:
    """``s[i:i + 2]`` opens a ``$(``, ``<(`` or ``>(`` substitution. Return
    ``(end, closed)``: the index just past the matching ``)``, or ``len(s)``
    when the parentheses never balance (the caller then treats the rest of
    the string as the inner command, which is never a silent allow).

    Tracks the quoting context INSIDE the substitution: parentheses inside
    quotes do not count, a nested ``$(`` or backtick is consumed whole, a
    ``${…}`` too where ``expansion_end`` marks nothing, and ``$((…))``
    arithmetic rides the same depth count. ``ends`` keeps each nested
    substitution's end, so a nest is read once whatever asks for it. Past
    ``_MAX_SCAN_LEVEL`` nested calls the substitution reads as never closed."""
    if i in ends:
        return ends[i]
    if level > _MAX_SCAN_LEVEL:
        return len(s), False
    j, n = i + 2, len(s)
    depth = 1
    in_s = in_d = False
    # A ``${`` is asked of ``expansion_end`` from here on: one inside a region
    # already asked is part of it.
    asked_to = 0
    while j < n:
        c = s[j]
        if c == "\\" and not in_s:
            j += 2
            continue
        if in_s:
            if c == "'":
                in_s = False
            j += 1
            continue
        if c == "'" and not in_d:
            in_s = True
            j += 1
            continue
        if c == '"':
            in_d = not in_d
            j += 1
            continue
        if c == "`":
            j, _ = backtick_end(s, j)
            continue
        if s[j:j + 2] == "$(" or (not in_d and s[j:j + 2] in ("<(", ">(")):
            j, _ = _subst_end(s, j, ends, level + 1)
            continue
        if s.startswith("${", j) and j >= asked_to:
            expansion = _expansion_end(s, j, in_d, ends, level + 1)
            asked_to = expansion.end
            if expansion.closed and not expansion.marked:
                j = expansion.end
                continue
        if in_d:
            j += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                ends[i] = (j + 1, True)
                return j + 1, True
        j += 1
    ends[i] = (n, False)
    return n, False


def lift_substitutions(s: str, *, quotes_are_literal: bool = False) -> tuple[str, list[str]]:
    """Replace every substitution in ``s`` with a placeholder token.

    Returns ``(lifted, inners)``: the outer text with placeholders, and the
    inner command strings in order. The OUTER quoting context is tracked
    (a substitution inside single quotes is literal, ``$(`` and backticks
    still open inside double quotes, process substitutions do not) unless
    ``quotes_are_literal`` — the heredoc-body rule, where quotes are data
    and only ``$(`` and backticks expand. A ``${…}`` is read to the end
    ``expansion_end`` gives it: bash 5.3's command form, when it closes, is
    lifted as a substitution, and in one inside double quotes that it marks
    nothing every quote is read as text."""
    out: list[str] = []
    inners: list[str] = []
    ends: dict[int, tuple[int, bool]] = {}
    i, n = 0, len(s)
    in_s = in_d = False
    # A ``${`` is asked of ``expansion_end`` from here on: one inside a region
    # already asked is part of it. Quotes are text up to ``literal_to``.
    asked_to = literal_to = 0
    while i < n:
        c = s[i]
        if c == "\\" and not in_s and i + 1 < n:
            out.append(s[i:i + 2])
            i += 2
            continue
        if not in_s and s.startswith("${", i) and i >= asked_to:
            expansion = _expansion_end(s, i, in_d, ends)
            asked_to = expansion.end
            if expansion.command and expansion.closed:
                start = i + (3 if s[i + 2] == "|" else 2)
                inners.append(s[start:expansion.end - 1])
                out.append(_placeholder(len(inners) - 1))
                i = expansion.end
                continue
            if in_d and expansion.closed and not expansion.marked:
                literal_to = expansion.end
        if not quotes_are_literal and i >= literal_to:
            if c == "'" and not in_d:
                in_s = not in_s
                out.append(c)
                i += 1
                continue
            if c == '"' and not in_s:
                in_d = not in_d
                out.append(c)
                i += 1
                continue
            if in_s:
                out.append(c)
                i += 1
                continue
        opens_paren = s[i:i + 2] == "$(" or (
            not in_d and not quotes_are_literal and s[i:i + 2] in ("<(", ">(")
        )
        if opens_paren:
            end, closed = _subst_end(s, i, ends)
            inners.append(s[i + 2:end - 1] if closed else s[i + 2:end])
            out.append(_placeholder(len(inners) - 1))
            i = end
            continue
        if c == "`":
            end, closed = backtick_end(s, i)
            inners.append(s[i + 1:end - 1] if closed else s[i + 1:end])
            out.append(_placeholder(len(inners) - 1))
            i = end
            continue
        out.append(c)
        i += 1
    return "".join(out), inners


def heredoc_line_commands(line: str) -> list[str]:
    """The commands an expanding heredoc body line runs: each ``$(…)`` or
    backtick substitution in it, re-wrapped as ``$(…)`` so the gate
    classifies it like any other substitution (inner checked, tier at
    least ``ask``). Quotes are data inside a heredoc body."""
    _, inners = lift_substitutions(line, quotes_are_literal=True)
    return ["$(" + inner + ")" for inner in inners if inner.strip()]

"""The PowerShell tool's command gate, the Windows-shell sibling of ``_check_bash``: the
cmdlet, verb and alias tier tables, the catastrophe patterns, the encoded-command and
shell-wrapper unwrap, the tokenizer and segment split, path extraction and the
per-segment classification."""

import base64
import bisect
import re

from auth import roles
from auth.check_call import _ADVICE
from auth.path_policy import (
    TIER_ADMIN,
    PathDecision,
    SecurityContext,
    _check_path_arg,
    _check_remote_bash_path,
    _check_remote_protected_path,
)
from auth.path_shell_env import ps_reveals_session_token
from auth.path_shell_floor import _NUL, _NUL_REASON, _key_command_refusal_ps
from auth.path_shell_segments import _MAX_BASH_DEPTH
from auth.path_shell_tiers import _TIER_ORDER, _asks_at_least

# ---------------------------------------------------------------------------
# PowerShell tool — command security (cross-platform exec-env hardening)
# ---------------------------------------------------------------------------
# Claude Code ships a DISTINCT ``PowerShell`` tool on Windows (and opt-in on
# Linux/macOS via CLAUDE_CODE_USE_POWERSHELL_TOOL). It is a ``shell`` role of
# the ``powershell`` dialect (core/events/tool_roles), so check_tool_access
# routes it here — an undeclared command tool is refused there outright,
# never allowed ungated (in dontAsk/auto, tasks + phone, that would have been
# unrestricted PowerShell on a satellite the agent runs on as the operator's
# OS user). So PowerShell goes through the SAME
# decision model as Bash (see _check_bash):
#   * _POWERSHELL_DANGEROUS_PATTERNS = the single hard-deny for non-admin
#     (catastrophic, never-legitimate forms only — bare-root recursive delete,
#     disk/volume format, raw drive write, HKLM nuke), re-scanned at every
#     encoded-command level;
#   * an unknown cmdlet → tier "ask" (prompt in default/acceptEdits, run in
#     dontAsk/auto) — never a hard-deny;
#   * Get-*/Select-*/… → "read" (auto-approve in default — kills the
#     prompt-on-every-command UX);
#   * destructive cmdlets (Remove-Item / Clear-Content / aliases) set
#     PathDecision.destructive → Pass-2 prompts even in acceptEdits;
#   * best-effort path extraction (-Path/-LiteralPath/positional + >/>>) routes
#     through the SAME cross-user path gate as Bash on shared-admin satellites
#     (path_policy_v2 normalizes Windows paths → the agent-config / OAuth / .ssh
#     denies apply to extracted args even when the raw-string backstops miss the
#     backslash form).
# PowerShell parsing is genuinely hard; the dangerous scan runs on the RAW string
# (robust to scriptblock/quote nesting via substring match — the safety floor),
# and anything unparseable falls to "ask" (the ASK-net).

# Approved-verb prefix → tier. Verbs are reliable intent signals for the read /
# exec / admin buckets; writers + destructives are handled by the explicit cmdlet
# sets below (which take precedence) because some verbs are ambiguous (Out-File
# writes but Out-String reads; Clear-Content truncates but Clear-Host is benign).
# Unknown verb → "ask".
_POWERSHELL_VERB_TIER: dict[str, str] = {
    # read / inspect
    "get": "read", "select": "read", "where": "read", "sort": "read",
    "measure": "read", "test": "read", "compare": "read", "find": "read",
    "search": "read", "show": "read", "format": "read", "read": "read",
    "resolve": "read", "trace": "read", "group": "read", "convertfrom": "read",
    "convertto": "read", "write": "read", "tee": "read", "split": "read",
    "join": "read", "out": "read",
    # edit / create
    "set": "edit", "new": "edit", "add": "edit", "copy": "edit", "move": "edit",
    "rename": "edit", "export": "edit", "import": "edit", "update": "edit",
    "save": "edit", "mount": "edit", "dismount": "edit", "compress": "edit",
    "expand": "edit", "edit": "edit", "checkpoint": "edit", "restore": "edit",
    # delete-ish verbs (the catastrophic forms are hard-denied; specific
    # destructive cmdlets — Remove-Item / Clear-Content — also set the
    # destructive flag below via _POWERSHELL_DESTRUCTIVE_CMDLETS).
    "remove": "edit", "clear": "edit", "reset": "edit",
    # execution / process / network / install
    "invoke": "extended", "start": "extended", "install": "extended",
    "uninstall": "extended", "register": "extended", "unregister": "extended",
    "enable": "extended", "disable": "extended", "wait": "extended",
    # host / service control (admin role on remote; admin-only on local)
    "stop": "admin", "restart": "admin", "suspend": "admin", "resume": "admin",
}


# Aliases → canonical cmdlet (lowercase). Only the ones that change the
# tier / destructiveness / path decision; unknown aliases fall to "ask".
_POWERSHELL_ALIASES: dict[str, str] = {
    "gci": "get-childitem", "ls": "get-childitem", "dir": "get-childitem",
    "gc": "get-content", "cat": "get-content", "type": "get-content",
    "gi": "get-item", "gp": "get-itemproperty", "gm": "get-member",
    "gps": "get-process", "ps": "get-process", "gsv": "get-service",
    "pwd": "get-location", "gl": "get-location", "gu": "get-unique",
    "select": "select-object", "where": "where-object", "?": "where-object",
    "foreach": "foreach-object", "%": "foreach-object", "sort": "sort-object",
    "measure": "measure-object", "group": "group-object",
    "fl": "format-list", "ft": "format-table", "fw": "format-wide",
    "echo": "write-output", "write": "write-output",
    "sc": "set-content", "set": "set-item",
    "cp": "copy-item", "copy": "copy-item", "mv": "move-item", "move": "move-item",
    "ren": "rename-item", "rni": "rename-item",
    "ni": "new-item", "md": "new-item", "mkdir": "new-item",
    "rm": "remove-item", "del": "remove-item", "rd": "remove-item",
    "ri": "remove-item", "erase": "remove-item", "rmdir": "remove-item",
    "rp": "remove-itemproperty",
    "iex": "invoke-expression", "icm": "invoke-command",
    "iwr": "invoke-webrequest", "irm": "invoke-restmethod",
    "saps": "start-process", "spps": "stop-process", "kill": "stop-process",
    "cd": "set-location", "sl": "set-location",
    "pushd": "push-location", "popd": "pop-location",
    "cls": "clear-host", "clear": "clear-host", "tee": "tee-object",
}


# Destructive cmdlets (canonical) — set PathDecision.destructive so Pass-2
# prompts EVEN in acceptEdits. These WIN over the verb tier, so Clear-Content is
# destructive while Clear-Host / Clear-Variable stay benign.
_POWERSHELL_DESTRUCTIVE_CMDLETS: set[str] = {
    "remove-item", "remove-itemproperty", "clear-content", "clear-item",
    "clear-itemproperty", "remove-partition",
}


# Explicit cmdlet → tier overrides for ambiguous-verb cmdlets (win over the verb
# map). Out-File / Out-Printer WRITE (verb "out" is otherwise read); the
# Clear-Host family + Write-Host/Output are console-only (verbs "clear"/"write").
_POWERSHELL_CMDLET_TIER: dict[str, str] = {
    "out-file": "edit", "out-printer": "edit", "tee-object": "edit",
    "clear-host": "read", "clear-variable": "read", "clear-history": "read",
    "set-location": "read", "push-location": "read", "pop-location": "read",
    "write-output": "read", "write-host": "read", "write-error": "read",
    "write-warning": "read", "write-verbose": "read", "write-debug": "read",
    "invoke-expression": "extended", "invoke-command": "extended",
    "invoke-webrequest": "extended", "invoke-restmethod": "extended",
}


# Path-bearing cmdlets → whether their path args are READ or WRITE targets (for
# the cross-user check on shared-admin). Best-effort: -Path / -LiteralPath /
# -FilePath / first positional; Copy/Move have a read SOURCE + a -Destination
# write (extracted separately). Unknown cmdlets contribute no path args (→ "ask").
_POWERSHELL_READ_PATH_CMDLETS: set[str] = {
    "get-content", "get-item", "get-childitem", "get-itemproperty",
    "test-path", "select-string", "import-csv", "import-clixml", "resolve-path",
    "copy-item", "move-item",   # SOURCE is a read (Destination handled below)
}


_POWERSHELL_WRITE_PATH_CMDLETS: set[str] = {
    "set-content", "add-content", "clear-content", "out-file", "new-item",
    "remove-item", "rename-item", "set-itemproperty", "export-csv",
    "export-clixml",
}


# Recurse / force flag fragments (PS accepts unambiguous param prefixes; -fo not
# bare -f which is ambiguous Filter-vs-Force and errors). Validated by tests.
_PS_RECURSE = r"-r(?:ecurse|ecurs|ecur|ecu|ec|e)?\b"


_PS_FORCE = r"-fo(?:rce|rc|r)?\b"


# Catastrophic, never-legitimate delete targets — BARE roots only (mirrors the
# Bash gate denying ``rm -rf /`` / ``~`` but NOT ``rm -rf ~/project``).
_PS_ROOT_TARGET = (
    r"(?:[A-Za-z]:[\\/]*|[\\/]+|~|\$home"
    r"|\$env:(?:systemroot|windir|userprofile|systemdrive|programfiles))"
    r"(?=[\"'\s;,|&)}]|$)"
)


# The same roots with a star right under one, as bash reads ``~/`` and ``~/*``:
# a drive or a bare root takes its separators and then at most a star, the home
# or a system folder its separators and a star. Each run of separators is read
# by one part alone, so the read stays linear (the gate runs on the event loop).
_PS_WHOLE_TARGET = (
    r"(?:(?:[A-Za-z]:[\\/]*|[\\/]+)(?:(?<=[\\/])\*)?"
    r"|(?:~|\$home|\$env:(?:systemroot|windir|userprofile|systemdrive|programfiles))(?:[\\/]+\*?)?)"
    r"(?=[\"'\s;,|&)}]|$)"
)


_PS_DELETE_CMDLET = r"\b(?:remove-item|ri|rm|del|erase|rd|rmdir)\b"


_PS_WHOLE_DELETE_REASON = ("Deleting a whole drive, a system folder, a whole home folder or a star pattern "
                           "right under one is blocked")


# A statement whose own command is a delete, with the recurse switch alone, of
# one of ``_PS_WHOLE_TARGET``: read on each statement (``_split_powershell_segments``),
# so a delete's name inside another word, or a home in the next statement, is
# no part of it. The raw line keeps the older pattern for both switches. A
# delete after a brace, a parenthesis or an assignment is no statement's own
# command here.
_PS_WHOLE_DELETE = re.compile(
    r"(?is)\s*(?:&\s*)?(?:remove-item|ri|rm|del|erase|rd|rmdir)(?=\s)"
    r"(?=.*?\s" + _PS_RECURSE + r")"
    r".*?[\"'\s]" + _PS_WHOLE_TARGET
)


_POWERSHELL_DANGEROUS_PATTERNS: list[tuple[re.Pattern, str]] = [
    # Recursive force-delete of a BARE drive/posix root or home (rm -rf / analog),
    # anywhere in the line; the recurse switch alone is read per statement
    # (``_PS_WHOLE_DELETE``).
    (re.compile(
        r"(?is)" + _PS_DELETE_CMDLET
        + r"(?=.*" + _PS_RECURSE + r")(?=.*" + _PS_FORCE + r")"
        + r".*?[\"'\s]" + _PS_ROOT_TARGET
    ), _PS_WHOLE_DELETE_REASON),
    # Disk / volume destruction (mkfs / dd-to-device analog).
    (re.compile(r"(?i)\bformat-volume\b"), "Format-Volume is blocked"),
    (re.compile(r"(?i)\b(?:clear-disk|initialize-disk|remove-partition)\b"),
     "Disk-clearing cmdlet is blocked"),
    (re.compile(r"(?i)\\\\\.\\physicaldrive"), "Raw physical-drive write is blocked"),
    # Registry hive nuke (HKLM recursive-force delete) — bricks Windows.
    (re.compile(
        r"(?is)\b(?:remove-item|ri)\b"
        + r"(?=.*" + _PS_RECURSE + r")(?=.*" + _PS_FORCE + r")"
        + r".*\bhk(?:lm|ey_local_machine):"
    ), "Recursive force-delete of HKLM registry is blocked"),
    # CMD-syntax catastrophes (cmd /c routes here too): `rd /s <root>`,
    # `format <drive>:`. PowerShell-syntax patterns above miss these.
    (re.compile(r"(?is)\b(?:rd|rmdir)\b(?=.*/s\b).*?[\s\"']" + _PS_ROOT_TARGET),
     "Recursive directory delete of a drive root (cmd) is blocked"),
    (re.compile(r"(?i)(?:^|[\s;&|])format\s+[a-z]:"), "Drive format (cmd) is blocked"),
]


# -EncodedCommand / -enc / -e <base64-utf16le> — decode + recurse so the
# dangerous scan sees the REAL command (else base64 hides it). Validated by tests.
_PS_ENCODED_RE = re.compile(r"(?i)-e(?:c|nc|ncodedcommand)?\b\s+([A-Za-z0-9+/=]{16,})")


# Codex on Windows wraps native commands as ``powershell.exe -Command '<inner>'``
# (also ``pwsh -c`` / ``cmd /c``). The satellite bridge ROUTES these to
# _check_powershell (codex_approvals._is_windows_shell_wrapper); here we unwrap the
# COMMON form so the inner command gets full analysis (cross-user path extraction
# etc.) instead of classifying the opaque ``powershell …`` token as "ask". Only
# the value-less startup switches (-NoProfile/-NonInteractive/…) are tolerated
# before -Command; an exotic switch form falls through to "ask" (safe — the raw
# dangerous scan + encoded-command decode already ran). Validated by tests.
_PS_SHELL_UNWRAP_RE = re.compile(
    r"""(?is)^\s*(?:[a-z]:)?[\\/]?(?:[^\s'"|&;\\/]+[\\/])*+"""
    r"""(?:(?:powershell|pwsh)(?:\.exe)?"""
    r"""(?:\s+-(?:noprofile|nop|nologo|noninteractive|nonint|mta|sta|windowstyle\s+\S+))*+"""
    r"""\s+-c(?:ommand)?"""
    r"""|cmd(?:\.exe)?\s+/c)"""
    # Linear-time tail (the input is also rstripped before matching): the old
    # ``(['"]?)(.*?)\1$`` backref form let a long interior space run re-split
    # against the lazy body quadratically (ReDoS on adversarial commands). The
    # explicit quoted/quoted/bare alternation is backtracking-free, and the
    # possessive ``\s++`` / ``*+`` on the prefix runs pin every ambiguous
    # boundary. Same semantics: an unterminated quote falls to the bare arm
    # (quote kept in the body), exactly like the empty-backref branch did.
    r"""\s++(?:'(.*)'|"(.*)"|(.*))$""",
)


def _ps_unwrap_shell(command: str) -> str | None:
    """``powershell[.exe] -Command '<inner>'`` / ``pwsh -c …`` / ``cmd /c …`` →
    ``<inner>`` (one layer); None if not a recognized wrapper."""
    m = _PS_SHELL_UNWRAP_RE.match(command.rstrip())
    if m is None:
        return None
    for g in (m.group(1), m.group(2), m.group(3)):
        if g is not None:
            return g
    return None


def _ps_tokenize(s: str) -> list[str]:
    """Whitespace-split a PowerShell segment, respecting '…'/"…" quotes and
    backtick (`) escapes (PS's escape char — NOT backslash, which is a literal
    path separator). Strips surrounding quotes off each token. Raises ValueError
    on an unclosed quote."""
    tokens: list[str] = []
    cur: list[str] = []
    have = False
    i, n = 0, len(s)
    in_single = in_double = False
    while i < n:
        ch = s[i]
        if ch == "`" and not in_single and i + 1 < n:
            cur.append(s[i + 1])
            have = True
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            have = True
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            have = True
            i += 1
            continue
        if ch in (" ", "\t", "\n", "\r") and not in_single and not in_double:
            if have:
                tokens.append("".join(cur))
                cur = []
                have = False
            i += 1
            continue
        cur.append(ch)
        have = True
        i += 1
    if in_single or in_double:
        raise ValueError("Unclosed quote in PowerShell command")
    if have:
        tokens.append("".join(cur))
    return tokens


# The characters after which a PowerShell word may start, outside quotes,
# beside its blanks (``_ps_ends_a_word``).
_PS_BEFORE_A_WORD = frozenset(" \t\r\n>;|&(){},")
# PowerShell's own quote characters: beside the two plain ones, the typographic
# quotes its tokenizer takes for the same.
_PS_SINGLE_QUOTES = "'\u2018\u2019\u201a\u201b"
_PS_DOUBLE_QUOTES = '"\u201c\u201d\u201e'
# A comment's sign, a typographic quote, a here-string's or a braced
# variable's opening, a bracket: the nearer reading of a line that holds none
# is the reading as written.
_PS_OWN_READING = re.compile("[#@({\u2018-\u201e]|\\$\\{")
# What each opening of a part closes with: a parenthesis, also of a
# subexpression (``$(``) and an array (``@(``), and a brace, of a script block
# or a hash literal (``@{``).
_PS_PART_CLOSERS = {"(": ")", "{": "}"}
_PS_LINE_END = re.compile(r"[\r\n]")
# Six signs are blanks to Python (``str.isspace``) and, by PowerShell's reference, letters to PowerShell: the
# separators below the space, the line separator and the paragraph separator.
_PS_PYTHONS_OWN_BLANKS = re.compile("[\x1c-\x1f\u2028\u2029]")
# A here-string's opening sign with nothing but blanks to its line's end, and
# the line that closes each kind: its quote sign first, then ``@``.
_PS_HERE_START = re.compile("@([" + _PS_SINGLE_QUOTES + "]|[" + _PS_DOUBLE_QUOTES + "])[^\\S\r\n]*(?=[\r\n])")
_PS_HERE_END = {True: re.compile("[\r\n][" + _PS_SINGLE_QUOTES + "]@"),
                False: re.compile("[\r\n][" + _PS_DOUBLE_QUOTES + "]@")}
_PS_ANY_QUOTE = re.compile("[" + _PS_SINGLE_QUOTES + _PS_DOUBLE_QUOTES + "]")


def _ps_ends_a_word(ch: str) -> bool:
    """Whether ``ch``, outside quotes, ends a PowerShell word: one of
    ``_PS_BEFORE_A_WORD`` or a blank as PowerShell counts blanks, every
    space of Unicode, the vertical tab and the form feed among them."""
    return ch in _PS_BEFORE_A_WORD or ch.isspace()


def _ps_here_string(command: str, i: int) -> tuple[int, str, tuple[int, int] | None]:
    """A here-string that opens at ``command[i]``: the index past its closing
    line, its value as one word in the plain quote of its kind, with no quote
    sign inside, and where the value starts and ends when it is of the double
    kind, whose subexpressions run (None for the single kind); ``(i, "",
    None)`` when none opens there. When no line closes it, the rest of the
    text is its value: PowerShell runs no such line, and one search a
    here-string keeps the read linear."""
    start = _PS_HERE_START.match(command, i)
    if start is None:
        return i, "", None
    single = start[1] in _PS_SINGLE_QUOTES
    end = _PS_HERE_END[single].search(command, start.end())
    body = start.end() + (2 if command.startswith("\r\n", start.end()) else 1)
    value_end, past = (len(command), len(command)) if end is None else (end.start(), end.end())
    quote = "'" if single else '"'
    return past, quote + _PS_ANY_QUOTE.sub("_", command[body:value_end]) + quote, None if single else (body, value_end)


def _ps_braced_variable_end(command: str, i: int) -> int:
    """Past the ``}`` of a braced variable (``${…}``) that opens at
    ``command[i]``, ``i`` when none opens there. When nothing closes it, the
    text's end: PowerShell runs no such line, and one scan a variable keeps
    the read linear. A backtick takes the next character with it."""
    if not command.startswith("${", i):
        return i
    j, n = i + 2, len(command)
    while j < n:
        if command[j] == "`":
            j += 2
        elif command[j] == "}":
            return j + 1
        else:
            j += 1
    return n


def _ps_comment_end(command: str, i: int, word_start: bool) -> int:
    """Where a PowerShell comment that starts at ``command[i]``, outside
    quotes, ends: a block comment (``<#``) past its ``#>``, a line comment
    (``#`` where a word may start) at its line's end, either one at the
    text's end when nothing ends it. ``i`` when no comment starts there."""
    if command.startswith("<#", i):
        end = command.find("#>", i + 2)
        return len(command) if end < 0 else end + 2
    if word_start and command[i] == "#":
        line_end = _PS_LINE_END.search(command, i)
        return line_end.start() if line_end else len(command)
    return i


# Where a later command of a statement starts, outside brackets and quotes: a
# leading word that takes a command, and ``in`` (``foreach``'s header).
_PS_TAKES_A_COMMAND = re.compile(r"(?i)(?:return|throw|exit)[^\S\r\n]+")
_PS_IN_WORD = re.compile(r"(?i)[^\S\r\n]in[^\S\r\n]+")
# Words that open or continue a statement of their own: its commands stand in its brackets.
_PS_KEYWORDS = frozenset({
    "if", "elseif", "else", "switch", "foreach", "for", "while", "do", "until", "try", "catch", "finally",
    "trap", "function", "filter", "param", "begin", "process", "end", "class", "enum", "data", "workflow",
})
# Each later command is read to its statement's end, so a statement gives a few at most.
_PS_LATER_COMMANDS = 4
_PS_LETTERS = re.compile(r"[A-Za-z]+")


def _ps_later_command_at(segment: str, j: int) -> int:
    """Where a command starts at ``segment[j]``, or past a ``return``,
    ``throw`` or ``exit`` there; -1 when no name, call sign or dot sign
    starts there, or a keyword does. The blanks before it are its caller's."""
    n = len(segment)
    lead = _PS_TAKES_A_COMMAND.match(segment, j)
    if lead:
        j = lead.end()
    if j >= n or not (segment[j].isalpha() or segment[j] == "&"
                      or (segment[j] == "." and segment[j + 1:j + 2] in (" ", "\t"))):
        return -1
    word = _PS_LETTERS.match(segment, j)
    if word and word[0].lower() in _PS_KEYWORDS and segment[word.end():word.end() + 1] != "-":
        return -1
    return j


def _ps_ends_a_pipeline(last: str, just: str, first: str) -> bool:
    """Whether a lone ``&`` ends its statement, by what the reading took
    into the statement before it: it does after a pipeline's text
    (PowerShell 7's background sign, and the separator of a line handed to
    ``cmd /c``). At the statement's start, after an opening bracket or after
    the call sign it is the call sign, after the statement's first ``=`` too
    when the statement starts with a variable, and glued to ``>`` it is a
    stream's merge (``2>&1``). ``last`` is the last sign the reading took as
    code, ``a`` for a word's letters (a quote, an escape), empty at the
    start; ``just`` the very last character it took as code, empty when that
    was no code; ``first`` the first sign since the start or the last
    opening bracket, with each ``=`` taken since after it."""
    if just == ">":
        return False
    if last == "=":
        return first != "$="
    return last not in ("", "(", "{", "&")


class _LaterCommands:
    """The later commands one reading of ``_split_powershell_segments``
    finds, each kept once under its statement's text, at most ``_PS_LATER_COMMANDS``
    a statement, each read to the statement's end. After an assignment
    sign, the word ``in`` or a closing bracket, outside quotes and brackets,
    the name is looked for at the next text the reading takes: past blanks,
    a comment and a line carried on (``_ps_later_command_at``)."""

    def __init__(self, command: str, into: dict[str, dict[str, None]], own_reading: bool) -> None:
        self.command, self.into, self.own_reading = command, into, own_reading
        self.waiting = -1  # from where a name is looked for, -1 when none is
        self.marks: list[int] = []  # where a name starts past a leading word, in the command
        self.starts: list[int] = []  # where each found name starts, in the statement being read
        self.found = 0
        self.busy = False  # waiting, or a mark ahead
        self.depth = 0  # the brackets the reading as written stands in
        self.quote = ""  # a typographic quote the reading as written holds open: its letters, not a word's

    def expect(self, at: int) -> None:
        if self.found < _PS_LATER_COMMANDS:
            self.waiting, self.busy = at, True

    def step(self, i: int, current: list[str], word_start: bool) -> None:
        """At ``command[i]``, before the reading takes it; ``word_start``: a
        word may start there, as the reading holds it."""
        c = self.command
        if 0 <= self.waiting <= i and not (
                (c[i].isspace() and c[i] not in "\r\n") or (c[i] == "`" and c[i + 1:i + 2] in ("\r", "\n"))
                or (self.own_reading and _ps_comment_end(c, i, word_start) > i)):
            self.waiting = -1
            j = _ps_later_command_at(c, i)
            if j >= 0 and j not in self.marks:
                bisect.insort(self.marks, j)
                self.found += 1
        while self.marks and i >= self.marks[0]:
            self.marks.pop(0)
            self.starts.append(sum(map(len, current)))
        self.busy = self.waiting >= 0 or bool(self.marks)

    def watch(self, ch: str, at: int, opened: bool) -> None:
        """``ch`` outside quotes, read at ``command[at]``: the nearer reading's
        brackets are its parts (``opened``), the reading as written counts its own."""
        if self.quote:
            self.quote = "" if ch in self.quote else self.quote
        elif ch in _PS_SINGLE_QUOTES or ch in _PS_DOUBLE_QUOTES:
            self.quote = _PS_SINGLE_QUOTES if ch in _PS_SINGLE_QUOTES else _PS_DOUBLE_QUOTES
        elif ch in "({":
            self.depth += 1
        elif ch in ")}":
            self.depth = max(self.depth - 1, 0)
            if not (opened or self.depth):
                self.expect(at + 1)
        elif opened or self.depth:
            return
        elif ch == "=":
            self.expect(at + 1)
        elif ch.isspace() and self.command[at + 1:at + 3].lower() == "in":
            word = _PS_IN_WORD.match(self.command, at)
            if word:
                self.expect(word.end())

    def end(self, joined: str, seg: str) -> None:
        texts = [text for text in (joined[at:].strip() for at in self.starts) if text]
        if seg and texts:
            self.into.setdefault(seg, {}).update(dict.fromkeys(texts))
        self.marks.clear()
        self.starts.clear()
        self.waiting, self.found, self.busy = -1, 0, False


def _split_powershell_segments(command: str, *, own_reading: bool = False,
                               parts: list[tuple[int, int]] | None = None, expandable: bool = False,
                               deepest: list[int] | None = None,
                               later: dict[str, dict[str, None]] | None = None) -> list[str]:
    """Split a PowerShell command into pipeline / statement segments on unquoted
    ``;`` ``|`` ``||`` ``&&``, a lone ``&`` after a pipeline (``_ps_ends_a_pipeline``) and newlines. PowerShell quoting differs from POSIX: backtick is
    the escape / line-continuation char (NOT backslash) and '…'/"…" delimit
    strings. Conservative: a separator inside ``$(...)`` / ``{...}`` splits
    there too, which only classifies the inner pieces separately, and a
    statement that starts at a brace or a parenthesis starts with it: the raw
    dangerous scan reads both switches in the whole string, and no raw scan
    reads the recurse switch alone (``_PS_WHOLE_DELETE``). The call sign
    and a stream's merge (``2>&1``) stay whole. Raises ValueError on an
    unclosed quote.

    With ``own_reading`` the command is read nearer to how PowerShell reads
    it, beside the text as written: a comment (``_ps_comment_end``) is a blank
    in its segment and opens no quote, a typographic quote is a quote and
    reaches the segment as the plain one, a here-string (where a word may
    start) is its value in the plain quote of its kind and a braced variable
    one word, each with no quote sign in it, and
    a quote that stays open raises nothing (the reading as written judges the
    line). It raises nothing at all: it runs outside the caller's ``try``.

    The nearer reading also tracks brackets, and collects into ``parts`` the
    range of ``command`` inside each outermost bracket a statement holds: a
    parenthesis, a subexpression (``$(…)``, in a double-quoted string or a
    double here-string too), an array (``@(…)``), a script block or a hash
    literal. Each part is a command of its own (``_check_powershell_string``),
    and one that never closes runs to the text's end. A double here-string
    that opens inside an open bracket is that bracket's part's to read, one
    level deeper. ``deepest`` keeps, in its one item, how many brackets deep
    the deepest text of the nearer reading stands, and the reading stops at
    the first text past ``_PS_MAX_BRACKETS``. ``expandable``: ``command``
    is a double here-string's value, whose quote signs are letters and whose
    subexpressions run.

    Each reading also keeps in ``later``, once under each statement, its text
    from each later place where a command starts, outside its quotes and brackets
    (``_ps_later_command_at``): after an assignment sign, after the word
    ``in``, and after a closing parenthesis or brace, at most
    ``_PS_LATER_COMMANDS`` a statement. A leading ``return``, ``throw`` or
    ``exit`` is the caller's to read on the statement."""
    segments: list[str] = []
    current: list[str] = []
    i, n = 0, len(command)
    in_single, in_double = False, expandable
    singles, doubles = (_PS_SINGLE_QUOTES, _PS_DOUBLE_QUOTES) if own_reading else ("'", '"')
    in_word = False  # in a word that no quote opened, as ``_ps_escapes_read`` reads it
    # The open brackets of the nearer reading, outermost first: each one's
    # closer, where its text starts, and whether it opened inside a string.
    opened: list[tuple[str, int, bool]] = []
    in_strings = 0  # how many of them opened inside a string: no statement ends there
    reach = 0  # how deep the deepest text stands: a bracket's closing sign is none of its text
    tracker = _LaterCommands(command, later, own_reading) if later is not None else None
    # What the reading took into the statement, for a lone ``&`` (``_ps_ends_a_pipeline``).
    last, just, first = "", "", ""

    def end_statement() -> None:
        nonlocal current, last, just, first
        last, just, first = "", "", ""
        joined = "".join(current)
        seg = joined.strip()
        if seg:
            segments.append(seg)
        if tracker is not None:
            tracker.end(joined, seg)
        current = []

    while i < n:
        ch = command[i]
        if tracker is not None and tracker.busy:
            tracker.step(i, current, not in_word)
        if opened and len(opened) > reach and not ch.isspace() and (in_single or in_double or ch != opened[-1][0]):
            reach = len(opened)
            if deepest is not None and reach > _PS_MAX_BRACKETS:
                break  # the check refuses text this deep, so the rest is not read (``_check_powershell_string``)
        if ch == "`" and not in_single and i + 1 < n:
            if not in_double:
                in_word = in_word or not command[i + 1].isspace()
            if not command[i + 1].isspace():
                last, first = "a", first or "a"
            just = ""
            current.append(ch)
            current.append(command[i + 1])
            i += 2
            continue
        if own_reading and in_double and ch == "$" and command[i + 1:i + 2] == "(":
            opened.append((")", i + 2, True))
            in_strings += 1
            current.append("$(")
            i, in_double, in_word = i + 2, False, False
            continue
        if ch in singles and not in_double:
            in_single = not in_single
            last, just, first = "a", "", first or "a"
            current.append("'")
            i += 1
            continue
        if ch in doubles and not in_single and not (expandable and not opened):
            in_double = not in_double
            last, just, first = "a", "", first or "a"
            current.append('"')
            i += 1
            continue
        if in_single or in_double:
            current.append(ch)
            i += 1
            continue
        if own_reading:
            end = _ps_comment_end(command, i, not in_word)
            if end > i:
                current.append(" ")
                just = ""
                i, in_word = end, False
                continue
            if ch == "@" and not in_word:
                end, word, value = _ps_here_string(command, i)
                if end > i:
                    if value is not None and parts is not None and not opened:
                        inner: list[tuple[int, int]] = []
                        _split_powershell_segments(command[value[0]:value[1]], own_reading=True, parts=inner,
                                                   expandable=True, deepest=deepest)
                        parts.extend((value[0] + a, value[0] + b) for a, b in inner)
                    current.append(word)
                    last, just, first = "a", "", first or "a"
                    i, in_word = end, True
                    continue
            elif ch == "$":
                end = _ps_braced_variable_end(command, i)
                if end > i:
                    current.append(_PS_ANY_QUOTE.sub("_", command[i:end]))
                    last, just, first = "a", "", first or "$"
                    i, in_word = end, True
                    continue
            if ch in _PS_PART_CLOSERS:
                opened.append((_PS_PART_CLOSERS[ch], i + 1, False))
                last, just, first = ch, "", ""
                current.append(ch)
                i, in_word = i + 1, False
                continue
            if opened and ch == opened[-1][0]:
                closer, start, in_string = opened.pop()
                if in_string:
                    in_strings -= 1
                    in_double = True
                if not opened and parts is not None:
                    parts.append((start, i))
                if not opened and not in_string and tracker is not None:
                    tracker.expect(i + 1)
                last, just = ch, ""
                current.append(ch)
                i, in_word = i + 1, False
                continue
            if in_strings and ch in "\r\n;|&":
                current.append(ch)
                i += 1
                continue
        # A newline / carriage-return is a PowerShell statement separator (a
        # backtick-newline continuation is consumed above), so later lines
        # can't inherit the first line's classification.
        if ch == "\n" or ch == "\r" or ch == ";":
            end_statement()
            i, in_word = i + 1, False
            continue
        if ch == "|":
            end_statement()
            i += 2 if (i + 1 < n and command[i + 1] == "|") else 1
            in_word = False
            continue
        if ch == "&" and i + 1 < n and command[i + 1] == "&":
            end_statement()
            i, in_word = i + 2, False
            continue
        if ch == "&" and _ps_ends_a_pipeline(last, just, first):
            end_statement()
            i, in_word = i + 1, False
            continue
        current.append(ch)
        in_word = not _ps_ends_a_word(ch)
        if not ch.isspace():
            last, first = ch, "" if ch in "({" else first + ch if ch == "=" else first or ch
        just = ch
        if tracker is not None:
            tracker.watch(ch, i, bool(opened))
        i += 1
    if (in_single or in_double) and not own_reading:
        raise ValueError("Unclosed quote in PowerShell command")
    if opened and parts is not None:
        parts.append((opened[0][1], n))
    if deepest is not None and reach > deepest[0]:
        deepest[0] = reach
    end_statement()
    return segments


# PowerShell 7's escape for a character by its code.
_PS_CODE_ESCAPE = re.compile(r"`u\{([0-9A-Fa-f]{1,6})\}")


def _ps_escapes_read(command: str) -> str:
    """``command`` with two backtick forms as PowerShell 7 reads them, its
    quotes read as ``_split_powershell_segments`` reads the text as written. A
    character by its code, outside single quotes, is the backtick and that character,
    which every reader here takes as the character. A backtick and the
    whitespace after it, a line break too, are a blank where a word may
    start; inside a word they are its letters and stay."""
    out: list[str] = []
    i, n = 0, len(command)
    quote = ""
    in_word = False  # in a word that no quote opened
    while i < n:
        ch = command[i]
        if ch == "`" and quote != "'" and i + 1 < n:
            m = _PS_CODE_ESCAPE.match(command, i)
            code = int(m[1], 16) if m else 0
            if not quote and not in_word and command[i + 1].isspace():
                out.append(" ")
                i += 3 if command[i + 1:i + 3] == "\r\n" else 2
                continue
            if m and (0 < code < 0xD800 or 0xDFFF < code <= 0x10FFFF):
                out.append("`" + chr(code))
                i = m.end()
            else:
                out.append(command[i:i + 2])
                i += 2
            in_word = in_word or not quote
            continue
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        else:
            in_word = not _ps_ends_a_word(ch)
        out.append(ch)
        i += 1
    return "".join(out)


def _ps_normalize_token(token: str) -> str:
    """Lowercase + strip path prefix / .exe / quotes + resolve alias → canonical
    cmdlet name for one PowerShell token."""
    t = token.strip("'\"")
    t = t.rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
    if t.lower().endswith(".exe"):
        t = t[:-4]
    low = t.lower()
    return _POWERSHELL_ALIASES.get(low, low)


def _ps_cmdlet_name(segment: str) -> str | None:
    """Canonical cmdlet name for a PS segment (alias-resolved, lowercase). Skips a
    leading call/dot-source operator (``&`` / ``.``) and a ``$var =`` assignment so
    the RHS command is classified. None for an empty segment."""
    seg = segment.strip()
    if not seg:
        return None
    if seg[:1] in ("&", ".") and (len(seg) == 1 or seg[1:2] in (" ", "\t", "\"", "'")):
        seg = seg[1:].strip()
    m = re.match(r"^\$[A-Za-z_][\w:]*\s*=\s*(.*)$", seg, re.DOTALL)
    if m:
        seg = m.group(1).strip()
    if not seg:
        return None
    try:
        first = _ps_tokenize(seg)[0]
    except (ValueError, IndexError):
        return None
    return _ps_normalize_token(first)


def _ps_is_literal_path(tok: str) -> bool:
    """True if ``tok`` is a static path we can cross-user-check (not a variable /
    subexpression / splat we cannot resolve)."""
    tok = tok.strip("'\"")
    if not tok or tok.startswith("-"):
        return False
    if "$" in tok or tok[:1] in ("(", "@", "{"):
        return False
    return True


_PS_PATH_FLAGS = frozenset({"-path", "-literalpath", "-filepath"})


# Value-LESS switch params: a following bareword is a positional path, NOT the
# flag's value. A flag NOT listed here is assumed value-taking → its next token
# is skipped for positional extraction (so e.g. ``-Value hi`` doesn't check ``hi``
# as a bogus out-of-scope path → false-deny). Erring toward "value-taking" only
# MISSES a cross-user check (safe residual); wrongly listing a value-flag here
# would false-deny its value.
_PS_SWITCH_FLAGS = frozenset({
    "-recurse", "-r", "-force", "-fo", "-whatif", "-confirm", "-verbose",
    "-debug", "-passthru", "-nonewline", "-append", "-wait", "-quiet",
    "-asjob", "-hidden", "-directory", "-file", "-readonly", "-followsymlink",
})


def _extract_powershell_paths(cmdlet: str, segment: str) -> tuple[list[str], list[str]]:
    """Best-effort literal path args for the cross-user gate → (reads, writes).
    Pulls -Path / -LiteralPath / -FilePath values, -Destination (always write),
    the first positional path (for path cmdlets) and ``>``/``>>`` targets. Skips
    variable / subexpression args (documented residual, same as Bash)."""
    reads: list[str] = []
    writes: list[str] = []
    writing = cmdlet in _POWERSHELL_WRITE_PATH_CMDLETS
    path_cmdlet = writing or cmdlet in _POWERSHELL_READ_PATH_CMDLETS
    try:
        tokens = _ps_tokenize(segment)
    except ValueError:
        tokens = []
    # Start after the cmdlet token (first token whose normalized form == cmdlet).
    start = 1
    for idx, raw in enumerate(tokens):
        if _ps_normalize_token(raw) == cmdlet:
            start = idx + 1
            break
    i = start
    positional_taken = False
    prev_was_value_flag = False  # previous token was a flag that likely TAKES a value
    while i < len(tokens):
        raw = tokens[i]
        low = raw.lower()
        if low in _PS_PATH_FLAGS:
            if i + 1 < len(tokens) and _ps_is_literal_path(tokens[i + 1]):
                (writes if writing else reads).append(tokens[i + 1])
            i += 2
            prev_was_value_flag = False
            continue
        if low == "-destination":
            if i + 1 < len(tokens) and _ps_is_literal_path(tokens[i + 1]):
                writes.append(tokens[i + 1])
            i += 2
            prev_was_value_flag = False
            continue
        if raw.startswith("-"):
            # A switch (-Recurse/-Force/…) leaves the NEXT bareword a positional
            # path; a value-taking flag (-Value/-Encoding/-Filter/…) consumes it.
            prev_was_value_flag = low not in _PS_SWITCH_FLAGS
            i += 1
            continue
        if (not prev_was_value_flag and path_cmdlet and not positional_taken
                and _ps_is_literal_path(raw)):
            positional_taken = True
            (writes if writing else reads).append(raw)
        prev_was_value_flag = False
        i += 1
    for rp in _ps_redirect_targets(segment):
        if rp != "/dev/null":
            writes.append(rp)
    return reads, writes


# A redirect's target that PowerShell computes when the line runs
# (``> (Join-Path $HOME 'x')``): a write to a file the check cannot read.
_PS_EXPRESSION = "\0expression"


def _ps_redirect_targets(segment: str) -> list[str]:
    """The files a PowerShell segment's redirections write (``>``, ``>>``,
    ``2>``, ``*>``), each read as PowerShell reads a word: its quotes
    removed, a backtick escaping the next character, a backslash a letter of
    the path. A merge (``2>&1``) writes none."""
    targets: list[str] = []
    i, n = 0, len(segment)
    quote = ""
    while i < n:
        c = segment[i]
        if quote:
            if c == "`" and quote == '"':
                i += 2
                continue
            if c == quote:
                quote = ""
            i += 1
            continue
        if c == "`":
            i += 2
            continue
        if c in "'\"":
            quote = c
            i += 1
            continue
        i += 1
        if c != ">":
            continue
        if i < n and segment[i] == ">":
            i += 1
        if i < n and segment[i] == "&":
            i += 1
            while i < n and segment[i].isdigit():
                i += 1
            continue
        while i < n and segment[i] in " \t":
            i += 1
        if segment[i:i + 1] == "(" or segment[i:i + 2] in ("$(", "@("):
            # An expression names the file when the line runs.
            targets.append(_PS_EXPRESSION)
            continue
        target, i = _ps_word(segment, i)
        if target:
            targets.append(target)
    return targets


def _ps_word(s: str, i: int) -> tuple[str, int]:
    """The PowerShell word at ``s[i]``, with its quotes removed (``''`` in
    single quotes is one quote), and the index past it: it ends at a blank,
    a newline, or an operator outside quotes."""
    out: list[str] = []
    n = len(s)
    quote = ""
    while i < n:
        c = s[i]
        if quote == "'":
            if c == "'" and s[i + 1:i + 2] == "'":
                out.append("'")
                i += 2
                continue
            if c == "'":
                quote = ""
            else:
                out.append(c)
            i += 1
            continue
        if c == "`" and i + 1 < n:
            out.append(s[i + 1])
            i += 2
            continue
        if quote == '"':
            if c == '"':
                quote = ""
            else:
                out.append(c)
            i += 1
            continue
        if c in "'\"":
            quote = c
            i += 1
            continue
        if c in " \t\r\n;|&<>(){}":
            break
        out.append(c)
        i += 1
    return "".join(out), i


def _classify_powershell_segment(
    segment: str, ctx: SecurityContext, *, native_paths: bool, depth: int,
    dangerous_only: bool = False,
) -> PathDecision:
    """Classify one PowerShell segment → PathDecision(allowed, tier, destructive).

    ``dangerous_only`` = the admin catastrophe-floor pass. The PS dangerous scan +
    the -EncodedCommand / shell-wrapper recursion all live in the caller
    (_check_powershell_string), so a segment carries no further dangerous content
    to recurse into — the floor pass simply returns allow (skipping tier /
    role-gate / cross-user PATH; admin is unrestricted beyond the floor)."""

    def _ps_path_decision(rp: str, *, writing: bool) -> PathDecision:
        if native_paths:
            return _check_remote_bash_path(rp, ctx, writing=writing)
        return _check_path_arg(rp, ctx, writing=writing)

    cmdlet = _ps_cmdlet_name(segment)
    if cmdlet is None:
        return PathDecision(allowed=True, permission_tier="read")

    # The floor on a machine still refuses the paths the remote resolver
    # marks protected (mirrors the Bash floor).
    if dangerous_only:
        if native_paths:
            reads, writes = _extract_powershell_paths(cmdlet, segment)
            for rp, writing in [(p, False) for p in reads] + [(p, True) for p in writes if p != _PS_EXPRESSION]:
                d = _check_remote_protected_path(rp, ctx, writing=writing)
                if d is not None:
                    return PathDecision(False, f"PowerShell denied: path '{rp}': {d.reason}")
        return PathDecision(allowed=True, permission_tier="read")

    destructive = cmdlet in _POWERSHELL_DESTRUCTIVE_CMDLETS
    tier = _POWERSHELL_CMDLET_TIER.get(cmdlet)
    if tier is None:
        verb = cmdlet.split("-", 1)[0] if "-" in cmdlet else ""
        tier = _POWERSHELL_VERB_TIER.get(verb, "ask")
    if destructive and _TIER_ORDER.get(tier, 0) < _TIER_ORDER["edit"]:
        tier = "edit"

    # Admin-tier role gating (host / service control) — mirror _classify_segment.
    if tier == TIER_ADMIN:
        if not ctx.placement.isolates_with_bwrap:
            if not roles.can_edit(ctx.role):
                return PathDecision(
                    False,
                    f"PowerShell denied: '{cmdlet}' is restricted to manager / "
                    f"editor / admin roles on a paired remote machine (current role: "
                    f"{ctx.role}).",
                )
        elif not roles.is_admin(ctx.role):
            return PathDecision(
                False,
                f"PowerShell denied: '{cmdlet}' requires platform admin role "
                f"(current role: {ctx.role}).",
            )

    reads, writes = _extract_powershell_paths(cmdlet, segment)
    for rp in reads:
        d = _ps_path_decision(rp, writing=False)
        if not d.allowed:
            return PathDecision(False, f"PowerShell denied: read path '{rp}' — {d.reason}")
    for rp in writes:
        if rp == _PS_EXPRESSION:
            if _TIER_ORDER.get(tier, 0) < _TIER_ORDER["ask"]:
                tier = "ask"
            continue
        d = _ps_path_decision(rp, writing=True)
        if not d.allowed:
            return PathDecision(False, f"PowerShell denied: write path '{rp}' — {d.reason}")
        if _TIER_ORDER.get(tier, 0) < _TIER_ORDER["edit"]:
            tier = "edit"

    return PathDecision(allowed=True, permission_tier=tier, destructive=destructive)


# How many brackets deep the check reads parts inside parts: a hash literal or
# arithmetic nests deeper than a command does, and each level reads its part.
_PS_MAX_BRACKETS = 16
# The refusal of text deeper than the bound: it names the bound, and its advice is a shell refusal's own.
_PS_TOO_DEEP = "PowerShell denied: this command nests brackets more than 16 deep, which the check does not read." + _ADVICE


def _check_powershell_string(
    command: str, ctx: SecurityContext, *, native_paths: bool, depth: int,
    dangerous_only: bool = False, part: bool = False, brackets: int = 0,
) -> PathDecision:
    """Check one PowerShell command string: _POWERSHELL_DANGEROUS_PATTERNS (raw,
    re-run at every level) + -EncodedCommand decode/recurse + per-segment
    classify, a command that starts later in a segment
    (``_split_powershell_segments``' ``later``), and each part a statement holds
    (``_split_powershell_segments``) as a command of its own, one bracket
    deeper. A refusal of either refuses the line and a destructive one marks
    it, which makes the line an edit at least. Of their own tiers only the
    admin tier is the line's: an everyday filter answers as its outer command.

    ``dangerous_only`` threads the admin catastrophe-floor pass through the
    recursion: the dangerous scan + encoded/wrapper unwrap still run at every
    level, but _classify_powershell_segment skips tier / role-gate / path.
    ``part``: ``command`` is a part of a line whose quotes were read whole, so
    a quote it leaves open is no refusal of its own, and a statement that
    starts with a quote sign is a string."""
    if depth > _MAX_BASH_DEPTH:
        return PathDecision(False, "PowerShell denied: command nesting too deep")
    if brackets > _PS_MAX_BRACKETS:
        return PathDecision(False, _PS_TOO_DEEP)
    command = command.strip()
    if not command:
        return PathDecision(allowed=True, permission_tier="read")
    for pattern, reason in _POWERSHELL_DANGEROUS_PATTERNS:
        if pattern.search(command):
            return PathDecision(False, f"PowerShell denied: {reason}")
    # -EncodedCommand <base64-utf16le> → decode + recurse so the dangerous scan
    # sees the real command. An undecodable blob → "ask" (prompts in
    # default/acceptEdits; the raw scan above already ran on the outer string).
    enc_tier, enc_destr, saw_enc = "read", False, False
    for m in _PS_ENCODED_RE.finditer(command):
        saw_enc = True
        try:
            inner = base64.b64decode(m.group(1)).decode("utf-16-le")
        except ValueError:
            inner = ""
        if not inner.strip():
            continue
        r = _check_powershell_string(inner, ctx, native_paths=native_paths, depth=depth + 1,
                                     dangerous_only=dangerous_only, brackets=brackets)
        if not r.allowed:
            return r
        t = r.permission_tier or "read"
        if _TIER_ORDER.get(t, 0) > _TIER_ORDER.get(enc_tier, 0):
            enc_tier = t
        enc_destr = enc_destr or r.destructive
    # Such a switch asks at least, and the line's statements are read as any line's: a word that
    # merely looks like one hides nothing.
    if saw_enc and _TIER_ORDER.get(enc_tier, 0) < _TIER_ORDER["ask"]:
        enc_tier = "ask"
    # Shell-wrapper unwrap (Codex's `powershell.exe -Command '<inner>'`, `cmd /c`)
    # → recurse on the inner so it gets full classification + cross-user paths.
    unwrapped = _ps_unwrap_shell(command)
    if unwrapped is not None and unwrapped.strip() and unwrapped != command:
        return _check_powershell_string(unwrapped, ctx, native_paths=native_paths, depth=depth + 1,
                                        dangerous_only=dangerous_only, brackets=brackets)
    later: dict[str, dict[str, None]] = {}
    try:
        segments = _split_powershell_segments(command, later=later)
        if "`" in command:
            # Beside each segment as it stands, the one PowerShell 7 reads: the
            # strictest answer stands.
            segments = list(dict.fromkeys([*segments, *_split_powershell_segments(_ps_escapes_read(command),
                                                                                  later=later)]))
    except ValueError as e:
        if not part:
            return PathDecision(False, f"PowerShell denied: {e}")
        segments = []
    parts: list[tuple[int, int]] = []
    deepest = [0]
    if _PS_OWN_READING.search(command) or (part and not segments):
        # Beside the text as written, the statements of the nearer reading (a
        # comment left out, a typographic quote a quote, a here-string and a
        # braced variable whole): the strictest answer stands, as for a bash line
        # with a comment (``path_shell._check_readings``).
        segments = list(dict.fromkeys([*segments, *_split_powershell_segments(
            command, own_reading=True, parts=parts, deepest=deepest, later=later)]))
        if _PS_PYTHONS_OWN_BLANKS.search(command):
            # A line that holds one is read once more with each as a letter of its word.
            segments = list(dict.fromkeys([*segments, *_split_powershell_segments(
                _PS_PYTHONS_OWN_BLANKS.sub("x", command), own_reading=True, parts=parts, deepest=deepest,
                later=later)]))
    max_tier, saw_destructive = ("read" if dangerous_only else enc_tier), enc_destr
    for segment in segments:
        if _PS_WHOLE_DELETE.match(segment):
            return PathDecision(False, f"PowerShell denied: {_PS_WHOLE_DELETE_REASON}")
        # A command that starts later in the statement: its refusals, its mark and an admin tier, as a part's.
        lead = _ps_later_command_at(segment, 0)
        for text in dict.fromkeys([*([segment[lead:]] if lead > 0 else []), *later.get(segment, ())]):
            if _PS_WHOLE_DELETE.match(text):
                return PathDecision(False, f"PowerShell denied: {_PS_WHOLE_DELETE_REASON}")
            res = _classify_powershell_segment(text, ctx, native_paths=native_paths, depth=depth,
                                               dangerous_only=dangerous_only)
            if not res.allowed:
                return res
            if res.permission_tier == TIER_ADMIN:
                max_tier = TIER_ADMIN
            saw_destructive = saw_destructive or res.destructive
        if part and _PS_ANY_QUOTE.match(segment):
            segment = "Write-Output " + segment
        denied = _key_command_refusal_ps(segment)
        if denied is not None:
            return denied
        res = _classify_powershell_segment(segment, ctx, native_paths=native_paths, depth=depth,
                                           dangerous_only=dangerous_only)
        if not res.allowed:
            return res
        if not dangerous_only and ps_reveals_session_token(segment):
            # Printing the session's own token asks (auth/path_shell_env.py).
            res = _asks_at_least(res)
        t = res.permission_tier or "read"
        if _TIER_ORDER.get(t, 0) > _TIER_ORDER.get(max_tier, 0):
            max_tier = t
        saw_destructive = saw_destructive or res.destructive
    if brackets + deepest[0] > _PS_MAX_BRACKETS:
        # Text past the bound is refused before any part is read: no level would read it.
        return PathDecision(False, _PS_TOO_DEEP)
    # Each part is read once from the text as written: a range both readings found, and a text two ranges hold.
    for inner in dict.fromkeys(command[start:end] for start, end in parts):
        if not inner.strip():
            continue
        res = _check_powershell_string(inner, ctx, native_paths=native_paths, depth=depth,
                                       dangerous_only=dangerous_only, part=True, brackets=brackets + 1)
        if not res.allowed:
            return res
        if res.permission_tier == TIER_ADMIN:
            max_tier = TIER_ADMIN
        saw_destructive = saw_destructive or res.destructive
    if saw_destructive and _TIER_ORDER.get(max_tier, 0) < _TIER_ORDER["edit"]:
        max_tier = "edit"
    return PathDecision(allowed=True, permission_tier=max_tier, destructive=saw_destructive)


def _check_powershell(command: str, ctx: SecurityContext) -> PathDecision:
    """Tiered PowerShell command security — the Windows-shell sibling of
    _check_bash, same defense-in-depth model (command policy is NOT the cross-user
    boundary; the per-segment PATH check is, on shared-admin satellites).

    Pipeline (mirrors _check_bash exactly):
      0.  OAuth-credential-dir backstop (raw) — universal deny.
      0b. Agent-config backstop (raw) — universal deny.
      1.  Empty → deny.
      2.  Admin on admin agent → catastrophe-floor only (recursive dangerous
          scan), else unrestricted (tier/path skipped).
      3.  Non-admin → _check_powershell_string (recursive): dangerous + encoded +
          classify.
    """
    if _NUL in command:
        return PathDecision(False, f"PowerShell denied: {_NUL_REASON}")
    from services import path_roles
    if path_roles.command_references_protected_path(command):
        return PathDecision(
            False,
            "PowerShell denied: command references OAuth credentials directory. "
            "Manage accounts in User Settings, Integrations.",
        )
    if path_roles.command_references_protected_agent_config(command):
        return PathDecision(False, "PowerShell denied: agent CLI config files are protected.")

    if not command.strip():
        return PathDecision(False, "Empty PowerShell command")

    native_paths = ctx.placement.needs_path_translation

    # Admin on admin agent: unrestricted for normal ops EXCEPT the
    # irreversible-catastrophe floor (Format-Volume, Clear-Disk, bare-root
    # recursive delete, …) — _POWERSHELL_DANGEROUS_PATTERNS still apply, run
    # recursively via the dangerous_only pass (so an encoded / `cmd /c`-wrapped
    # catastrophe is caught too). Mirrors _check_bash; admin can still run these by
    # hand on the box. (Cred + agent-config backstops above already ran.)
    if ctx.is_admin_agent and roles.is_admin(ctx.role):
        floor = _check_powershell_string(command, ctx, native_paths=native_paths, depth=0,
                                         dangerous_only=True)
        if not floor.allowed:
            return floor
        return PathDecision(allowed=True, permission_tier="admin")

    return _check_powershell_string(command, ctx, native_paths=native_paths, depth=0)

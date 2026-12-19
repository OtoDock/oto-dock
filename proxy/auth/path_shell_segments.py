"""How a Bash command string is cut and peeled down to the command each piece runs: the
recursion cap, the wrapper and shell-keyword tables, heredocs, the segment split, the
command name, prefix wrappers, ``sudo`` and ``bash -c`` unwrapped, the shell structure
around a command stripped, and ``find``'s words: its folders, its ``-exec`` clauses' inner
commands and its own delete."""

import functools
import re
import shlex
from typing import NamedTuple

from auth.path_shell_subst import (
    COMMAND_FORM,
    Expansion,
    backtick_end,
    expansion_end,
    heredoc_line_commands,
    subst_end,
)
from auth.path_shell_words import (
    ANY_PLACEHOLDER,
    ShellWord,
    command_words,
    ends_in_a_case_label,
    segment_reading,
)

# ---------------------------------------------------------------------------
# Command-policy v2 (cross-platform exec-env hardening)
# ---------------------------------------------------------------------------
# The bash gate is defense-in-depth, NOT a boundary: bwrap is the boundary
# locally; the PATH check is the only cross-user boundary on shared-admin
# satellites (and it's moot on local + user-paired). So:
#   * _DANGEROUS_PATTERNS is the ONLY hard-deny for non-admin (run at EVERY
#     recursion level, incl. unwrapped `bash -c` / command-substitution inners
#     — quotes/parens defeat a single raw-string scan, so we re-scan the inner).
#   * An unknown command → tier "ask" (prompt in default/acceptEdits, run in
#     dontAsk/auto) — never a hard-deny.
#   * Sub-shell wrappers + prefix wrappers are UNWRAPPED and the inner command
#     is re-checked; a command substitution `$(…)`/`` `…` ``/`<(…)` is lifted
#     out (auth/path_shell_subst.py), its inner recursively checked, and the
#     outer command classified with a placeholder in its place — its literal
#     paths still checked, its tier at least "ask" (the substituted value
#     feeds it).

# Recursion cap for unwrap / command-substitution nesting (pathological input).
_MAX_BASH_DEPTH = 8


# Sub-shell wrappers whose ``-c``/``-lc``/``-ic`` argument is a full command
# STRING to recurse into. ``bash -c "rm -rf /"`` must be re-checked against the
# dangerous patterns on the INNER (the trailing quote defeats the raw scan).
_SHELL_DASH_C: set[str] = {"bash", "sh", "zsh", "dash", "ksh", "ash"}
# Of them the shells that read a string as POSIX's sh does, which bash does
# not (``((``, ``[[`` and ``&>`` are no operators of theirs): ``sh`` is dash
# on Debian and busybox on Alpine, and bash on others.
_POSIX_SHELLS = frozenset({"sh", "dash", "ash"})
# And those that run commands in forms of their own the check does not read
# (zsh's ``=(cmd)``, ``() { cmd }``, ``repeat 1 cmd``): a string handed to
# one by name is never below "ask".
_UNREAD_SHELLS = frozenset({"zsh", "ksh"})


# Prefix wrappers: ``<wrapper> [opts] <real-cmd> <args>`` runs <real-cmd>. We
# strip the wrapper + its leading option/value/duration/assignment tokens and
# re-check the inner command, so ``timeout 60 cat x`` classifies as the inner
# `cat` (read → auto) and ``timeout 60 rm x`` as destructive. Best-effort: an
# odd wrapper form that doesn't strip cleanly lands the inner on a non-command
# token → "ask" (prompts in default/acceptEdits) — never a wrong auto-allow,
# because _DANGEROUS_PATTERNS already ran on the full raw string.
# ``RUNNER_WRAPPERS`` is the base the ssh reader (``path_shell_remote``) shares;
# each reader keeps its own additions: here ``xargs``, the ``command`` wrappers
# and ``sudo`` (whose inner the ssh reader leaves in its text, so an ssh behind
# it is judged as this host's).
RUNNER_WRAPPERS = frozenset({
    "timeout", "nohup", "time", "stdbuf", "nice", "ionice", "setsid", "env", "exec",
})


_PREFIX_WRAPPERS: frozenset[str] = RUNNER_WRAPPERS | {"xargs"}


# Each prefix wrapper's options that take a value, read as its getopt reads
# them (``getopt_words``): the value fused (``-sKILL``, ``--signal=KILL``),
# the rest of a cluster (``-vsKILL``) or the next word.
_WRAPPER_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string", "-a", "--argv0"}),
    "xargs": frozenset({"-I", "-d", "--delimiter", "-E", "-a", "--arg-file", "-L", "--max-lines",
                        "-n", "--max-args", "-P", "--max-procs", "-s", "--max-chars",
                        "--process-slot-var"}),
    "exec": frozenset({"-a"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid",
                         "-u", "--uid"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
}
# Options whose value is optional: only a fused one is theirs.
_WRAPPER_OPTIONAL_VALUES: dict[str, frozenset[str]] = {
    "xargs": frozenset({"-e", "-i", "-l"}),
}


# The options after which the reader cannot place what the inner does: the
# folder it runs in (``env -C``, so its relative paths), a file its arguments
# come from (``xargs -a``), a file the wrapper writes (``time -o``), a string
# of words it splits itself (``env -S``). The wrapper's answer is then never
# below "ask".
_WRAPPER_ASKING_OPTIONS: dict[str, frozenset[str]] = {
    "env": frozenset({"-C", "--chdir", "-S", "--split-string"}),
    "xargs": frozenset({"-a", "--arg-file"}),
    "time": frozenset({"-o", "--output"}),
}


# Wrappers that run a command and do something of their own the reader does
# not judge (``watch`` repeats it, ``flock`` takes a lock file, ``script``
# records a session file, ``busybox`` runs its own applet): the inner is
# judged as itself, and the wrapper's answer is never below "ask".
_ASKING_WRAPPERS = frozenset({"watch", "flock", "script", "busybox"})
# ``flock``'s and ``script``'s option whose value is the command string.
_WRAPPER_COMMAND = frozenset({"-c", "--command"})
_ASKING_VALUE_OPTIONS: dict[str, frozenset[str]] = {
    "watch": frozenset({"-n", "--interval", "-q", "--equexit", "-s", "--shotsdir"}),
    "flock": frozenset({"-E", "--conflict-exit-code", "-w", "--wait", "--timeout",
                        *_WRAPPER_COMMAND}),
    "script": frozenset({"-E", "--echo", "-I", "--log-in", "-O", "--log-out", "-B", "--log-io",
                         "-T", "--log-timing", "-m", "--logging-format", "-o", "--output-limit",
                         "-F", "-t", *_WRAPPER_COMMAND}),
}
_ASKING_OPTIONAL_VALUES: dict[str, frozenset[str]] = {"watch": frozenset({"-d"})}


# ``alias name=value``: each value is a command the name runs, judged where
# the alias is defined (``_unwrap_segment``); a later call of the name is
# judged as the word it is, as a call of a function the command defines is.
_ALIAS = "alias"


# ``trap 'cmd' EXIT`` keeps a command the shell runs later: it is judged as a
# command of its own, as an ``eval`` string is (``trap_command``).
_TRAP = "trap"
# ``mapfile -C 'cmd'`` (and ``readarray``) runs its callback as the lines are
# read, with two more words: the index and the line (``mapfile_callback``).
_MAPFILE = frozenset({"mapfile", "readarray"})
_MAPFILE_VALUE_OPTIONS = frozenset({"-d", "-u", "-n", "-O", "-C", "-c", "-s"})
# The structure words whose own words name a command the shell runs later:
# their words are counted as a command's.
_KEEPS_A_COMMAND = frozenset({_TRAP, *_MAPFILE})

# The shell's own variables whose value it runs later as code: the trace
# prompt under ``set -x`` (``PS4``) and the file a bash that runs a script or
# a string reads first (``BASH_ENV``). ``ENV`` is read only by an
# interactive shell in POSIX mode: a shell started interactive with a
# command string asks instead (``_shell_options``), and setting it is not
# judged.
_LATER_CODE_VARIABLES = frozenset({"PS4", "BASH_ENV"})
# A prompt expansion of a value (``${x@P}``): the shell expands the value
# again as a prompt, substitutions and all.
_PROMPT_EXPANSION = re.compile(r"\$\{[^}]*@P\}")
# The builtins (and ``env``) whose operands assign.
_ASSIGNING_BUILTINS = frozenset({"export", "declare", "local", "readonly", "typeset", "env"})
# The options of ``read`` and ``printf`` that take a value: ``read``'s names
# are its operands and ``-a``'s value, ``printf``'s is ``-v``'s.
_READ_VALUE_OPTIONS = frozenset({"-a", "-d", "-i", "-n", "-N", "-p", "-t", "-u"})
_PRINTF_VALUE_OPTIONS = frozenset({"-v"})
# The builtins that write a name an option gives: the options that take a
# value, and the one whose value is the name (``_written_names``).
_NAME_OPTIONS = {"read": (_READ_VALUE_OPTIONS, "-a"), "printf": (_PRINTF_VALUE_OPTIONS, "-v"),
                 "mapfile": (_MAPFILE_VALUE_OPTIONS, ""), "readarray": (_MAPFILE_VALUE_OPTIONS, ""),
                 "wait": (frozenset({"-p"}), "-p")}
# The loops whose header names the variable each word sets.
_LOOPS = frozenset({"for", "select"})
# A default that assigns one of ``_LATER_CODE_VARIABLES`` (``${PS4:=v}``,
# ``${BASH_ENV=v}``).
_ASSIGNING_DEFAULT = re.compile(r"\$\{(?:PS4|BASH_ENV):?=")
# A shell's long options that take the next word.
_SHELL_LONG_VALUE_OPTIONS = frozenset({"--rcfile", "--init-file"})
# A segment's text with its quotes and backslashes taken out: a cheap first
# look for a name bash reads past them.
_UNQUOTED = str.maketrans("", "", "'\"\\")

# ``coproc [NAME] command``: NAME only before a compound command.
_COPROC = "coproc"
_COMPOUND_OPENERS = frozenset({"{", "if", "while", "until", "for", "case", "select", "[[", "((", "function"})

# A shell's options that take the next word as their value (``bash -o
# pipefail``, ``--rcfile FILE``), and its long options that take none.
_SHELL_VALUE_LETTERS = frozenset("oO")
_SHELL_VALUE_LONG = frozenset({"--rcfile", "--init-file"})
# The words that read a file as commands in the shell itself, and the names of
# standard input such a word can read.
_SOURCES = frozenset({"source", "."})
_STANDARD_INPUT = frozenset({"/dev/stdin", "/dev/fd/0", "/proc/self/fd/0"})
_SHELL_FLAG_LONG = frozenset({
    "--norc", "--noprofile", "--login", "--posix", "--restricted", "--verbose", "--noediting",
    "--debugger", "--dump-strings", "--dump-po-strings", "--pretty-print", "--help", "--version",
})


# ``sudo [options] <cmd> <args>`` runs <cmd> as another user: the inner is
# judged as that command, never below "ask" (``_sudo_inner``). Its options that
# take a value, short (in a getopt cluster: ``-Hu postgres``) and long.
_SUDO = "sudo"
_SUDO_VALUE_OPTIONS = frozenset({
    *(f"-{letter}" for letter in "CDghpRrTtUu"),
    "--chdir", "--chroot", "--close-from", "--command-timeout", "--group", "--host",
    "--other-user", "--prompt", "--role", "--type", "--user",
})
# ``-e`` edits the files it names (write paths, ``_extract_path_args``); the
# options after which sudo runs nothing: it lists, validates or removes its
# timestamp, or prints its version or its help.
_SUDO_EDIT_LETTER = "e"
_SUDO_EDIT_LONG = frozenset({"--edit"})
_SUDO_NO_COMMAND_LETTERS = frozenset("KlVv")
_SUDO_NO_COMMAND_LONG = frozenset({"--list", "--remove-timestamp", "--validate", "--version",
                                   "--help"})
# The options that run the words through a shell (``-s``, ``-i``).
_SUDO_SHELL_LETTERS = frozenset("is")
_SUDO_SHELL_LONG = frozenset({"--shell", "--login"})


# ``eval <args>`` executes the joined args as a command string — recurse on the
# inner so the dangerous scan re-runs UNQUOTED (``eval "rm -rf /"`` defeats the
# raw scan via the trailing quote, exactly like ``bash -c``).
_EVAL_CMDS: set[str] = {"eval"}


# Shell control-flow keywords + no-op builtins — STRUCTURAL, not "unknown
# commands". Without this, ``for f in *.py; do cat $f; done`` would classify
# `for`/`do`/`done` as unknown → spurious prompts. Treated as read-tier with no
# path args (they don't read file content themselves). NOTE: ``eval``/``exec``/
# ``source``/``.`` are deliberately EXCLUDED — they execute/read and are handled
# as wrappers / readers so the inner command + file args are still checked.
_SHELL_STRUCTURAL: set[str] = {
    "for", "while", "until", "if", "then", "else", "elif", "fi", "do", "done",
    "case", "esac", "select", "function", "in", "{", "}", "[[", "]]", "!", "[",
    ":", "cd", "export", "set", "unset", "shift", "return", "local", "declare",
    "typeset", "readonly", "pushd", "popd", "dirs", "alias", "unalias", "wait",
    "trap", "exit", "break", "continue", "let",
    # stdin-to-variable builtins: ``while read -r line`` must stay quiet once
    # the leading ``while`` is peeled off (below) and ``read`` is what's left.
    "read", "mapfile", "readarray", "getopts",
}


# Keywords that take a COMMAND on the same line — ``do rm x``, ``then cat f``,
# ``if grep …``, ``! test …``, ``{ rm x``. They are structural themselves,
# but the command after them must be classified: returning "read" at the
# keyword hid ``do rm -rf …`` from the destructive flag and ``then cat
# /users/bob/…`` from the cross-user path check (2026-09-05).
# _strip_shell_structure peels them (and subshell parens / case labels) off
# before classification; ``for``/``case``/``function``/… are NOT here because
# what follows them is a word list, not a command.
_LEADING_KEYWORDS: set[str] = {
    "do", "then", "else", "elif", "if", "while", "until", "!", "{",
}


# A ``case`` pattern label opening a segment: ``a) cat f``, ``*) …``,
# ``x|y) …`` — peeled off like a leading keyword.
_CASE_LABEL_RE = re.compile(r"^[^\s(]+\)$")


# ``command <cmd>`` / ``builtin <cmd>`` run <cmd> (bypassing functions and
# aliases) — prefix wrappers, so ``command rm x`` classifies as ``rm``. The
# introspective ``command -v/-V <name>`` runs nothing and stays read tier.
_COMMAND_WRAPPERS: set[str] = {"command", "builtin"}

# Every name ``_unwrap_segment`` reads an inner command or a command string of.
_UNWRAPPED_NAMES = frozenset({*_EVAL_CMDS, _SUDO, _ALIAS, _COPROC, *_ASKING_WRAPPERS, *_SHELL_DASH_C,
                              *_PREFIX_WRAPPERS, *_COMMAND_WRAPPERS})


# Tokens that look like wrapper options/values/durations/assignments to skip
# while locating a prefix wrapper's inner command (best-effort — see above).
_DURATION_RE = re.compile(r"^\d+(\.\d+)?[smhd]?$")


# ---------------------------------------------------------------------------
# Bash command parsing helpers
# ---------------------------------------------------------------------------

# A queued heredoc body: its delimiter, strip_tabs for ``<<-``, whether a
# shell reads it, whether it is expanded, whether a shell of
# ``_POSIX_SHELLS`` reads it, and whether only a shell in parentheses does.
_Heredoc = tuple[str, bool, bool, bool, bool, bool]


def _heredoc_operator(command: str, i: int, current: list[str], pending_heredocs: list[_Heredoc],
                      closers: list[dict[int, int]], seen: list[str | int]) -> int:
    """A ``<<`` / ``<<-`` at ``i``: queue its body (``_Heredoc``) when it
    names a delimiter, keep the operator text in the segment; answers the
    index past it. ``closers``: the command's ``_subshell_parens``, made
    once when first asked; ``seen``: the segment's reading for a shell in
    parentheses (``_shell_in_parentheses``)."""
    j = i + 2
    strip_tabs = False
    if j < len(command) and command[j] == "-":
        strip_tabs = True
        j += 1
    k = j
    while k < len(command) and command[k] in " \t":
        k += 1
    delim: str | None = None
    expands = False  # an unquoted delimiter: the body is expanded
    if k < len(command) and command[k] in "'\"":
        q = command[k]
        end = command.find(q, k + 1)
        if end != -1:
            delim = command[k + 1:end]
            k = end + 1
    else:
        m = k
        while m < len(command) and command[m] not in " \t\n\r;|&<>()`":
            m += 1
        if m > k:
            expands = "\\" not in command[k:m]
            delim = command[k:m].replace("\\", "")
            k = m
    # Digit/`$`-leading "delimiters" are almost certainly arithmetic
    # shifts in disguise (`((x<<2))`) — treat the operator literally
    # rather than risk swallowing the rest of the command as body.
    if delim and not delim[0].isdigit() and not delim.startswith("$"):
        head = "".join(current)
        shell = _feeds_a_shell(head)
        in_parens = "" if shell else _shell_in_parentheses(head, command, i, closers, seen)
        pending_heredocs.append((delim, strip_tabs, shell or bool(in_parens), expands,
                                 _feeds_a_posix_shell(head) or in_parens in _POSIX_SHELLS, bool(in_parens)))
        current.append(command[i:k])
        return k
    current.append("<<")
    return i + 2


def _feeds_a_shell(text: str) -> bool:
    """A heredoc on the segment ``text`` feeds a shell its commands: the
    segment names a shell, or ``source`` or ``.`` with standard input."""
    tokens = text.split()
    return any(t.rsplit("/", 1)[-1] in _SHELL_DASH_C for t in tokens) or (
        any(t in _SOURCES for t in tokens) and any(t in _STANDARD_INPUT for t in tokens))


def _feeds_a_posix_shell(text: str) -> bool:
    """The segment ``text`` names a shell of ``_POSIX_SHELLS``: a heredoc on
    it feeds that shell its commands."""
    return any(t.rsplit("/", 1)[-1] in _POSIX_SHELLS for t in text.split())


# A word glued to the paren after it, and a redirection's operator, its word
# glued on or not.
_GLUED_TO_A_PAREN = re.compile(r"(?<![^\s(;|&])(?P<word>[^\s()|&;<>'\"`$\\]+)\)")
_REDIRECTION_WORD = re.compile(r"(?:\d*|\{\w+\})(?:<<<|<<-?|<>|>>|>\||[<>]&?|&>>?)")


def _subshell_parens(text: str) -> dict[int, int]:
    """Each closing paren outside quotes in ``text`` that may close a
    subshell, in order, with the index of the paren it closes: -1 when it
    closes nothing opened in ``text`` (a subshell opened before the text,
    or a ``case`` label's paren). Never the paren of a substitution (``$(``,
    ``<(``, ``>(``) or of an extglob group."""
    closers: dict[int, int] = {}
    opened: list[int] = []
    quote = ""
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            quote = "" if c == quote else quote
        elif c in "'\"":
            quote = c
        elif c == "(":
            # A substitution's or a group's paren is marked -2: its closer is its own.
            opened.append(-2 if text[i - 1:i] in ("$", "<", ">", "@", "!", "?", "*", "+") else i)
        elif c == ")":
            at = opened.pop() if opened else -1
            if at != -2:
                closers[i] = at
        i += 1
    return closers


def _redirections_ahead(words: list[str], tail: list[bool]) -> list[bool]:
    """Whether nothing but closing parens and redirections with their words
    follow from each of ``words`` on, and then ``tail``: the same for the
    words after them, from the first on (an operator takes the next word as
    its own)."""
    ahead = list(reversed(tail)) or [True]
    for word in reversed(words):
        operator = _REDIRECTION_WORD.match(word)
        if not word.strip(")"):
            ahead.append(ahead[-1])
        elif operator is None:
            ahead.append(False)
        else:
            ahead.append(ahead[-1] if operator.end() < len(word) else ahead[-2] if len(ahead) > 1 else True)
    return ahead[::-1]


class _RedirectionsAfter:
    """Whether nothing but closing parens and redirections with their words
    follow a place in ``text``, as shlex splits what follows: the text split
    once, for every place a segment is asked about."""

    __slots__ = ("_ahead", "_ends", "_stops", "_words", "text")

    def __init__(self, text: str) -> None:
        self.text = text
        words: list[str] = []
        self._ends: list[int] = []
        # Where each word ends, before the blanks after it.
        self._stops: list[int] = []
        self._words: list[str] | None = words
        at = 0
        try:
            while at < len(text):
                end = _past_tokens(text, at, 1)
                chunk = text[at:end]
                # A word with no quote and no backslash is its own text to shlex.
                words.extend(shlex.split(chunk) if any(c in chunk for c in "'\"\\") else chunk.split())
                self._stops.extend([at + len(chunk.rstrip())] * (len(words) - len(self._ends)))
                self._ends.extend([end] * (len(words) - len(self._ends)))
                at = end
        except ValueError:
            self._words = None
            return
        self._ahead = _redirections_ahead(words, [True])

    def after(self, at: int) -> bool:
        """Nothing but closing parens and redirections follow ``at``."""
        if self._words is None:
            return False
        # The first word that ends past ``at``.
        low, high = 0, len(self._ends)
        while low < high:
            middle = (low + high) // 2
            if self._ends[middle] <= at:
                low = middle + 1
            else:
                high = middle
        k = low
        if k == len(self._words):
            return not self.text[at:].strip()
        start = self._ends[k - 1] if k else 0
        if not self.text[start:at].strip():
            return self._ahead[k]
        # Inside a word: its closing parens there, then nothing, or one
        # operator with its word glued on or the next word as its own.
        rest = at
        while rest < self._stops[k] and self.text[rest] == ")":
            rest += 1
        if rest < self._stops[k]:
            operator = _REDIRECTION_WORD.match(self.text, rest)
            if operator is None:
                return False
            if operator.end() >= self._stops[k]:
                return self._ahead[k + 2] if k + 2 < len(self._ahead) else True
        return self._ahead[k + 1]


def _shell_glued_at_end(text: str, command: str, end: int, closers: list[dict[int, int]]) -> str:
    """The word that ``text``, a segment of ``command`` ending at ``end``,
    glues to a closing paren that closes a subshell, when it names a shell
    and nothing but redirections follow that paren (``(cat | bash) <<'EOF'``,
    ``(env bash) <<< 'cmd'``); '' for any other segment. A ``case`` label's
    paren closes nothing and a substitution's is its own: neither names the
    shell the parentheses feed. ``closers`` holds the command's
    ``_subshell_parens``, made once when first asked; the segment's words
    are split once, whatever the number of names glued in it."""
    after: _RedirectionsAfter | None = None
    for glued in reversed(list(_GLUED_TO_A_PAREN.finditer(text))):
        word = glued.group("word")
        if word.rsplit("/", 1)[-1] not in _SHELL_DASH_C:
            continue
        after = after or _RedirectionsAfter(text)
        if not after.after(glued.end()):
            continue
        if not closers:
            closers.append(_subshell_parens(command))
        at = command.rfind(f"{word})", 0, end)
        if at >= 0 and closers[0].get(at + len(word), -1) >= 0:
            return word
    return ""


def _shell_in_parentheses(head: str, command: str, end: int, closers: list[dict[int, int]],
                          seen: list[str | int]) -> str:
    """The shell a heredoc on the segment ``head`` (up to ``end`` in
    ``command``) feeds from parentheses around it that the tip did not see:
    a word with the parens that open its subshell taken off
    (``(bash -s) <<'EOF'``), or the word glued to the paren that closes them
    (``_shell_glued_at_end``). '' for none. Asked once for a segment:
    ``seen`` holds how far its text was read at an earlier heredoc and the
    two answers there, and only the text since is read."""
    scanned, glued, opened = (int(seen[0]), str(seen[1]), str(seen[2])) if seen else (0, "", "")
    new = head[scanned:]
    if glued and not _RedirectionsAfter(new).after(0):
        glued = ""
    glued = _shell_glued_at_end(new, command, end, closers) or glued
    for token in new.split():
        if not opened and token.startswith("(") and token.lstrip("(").rsplit("/", 1)[-1] in _SHELL_DASH_C:
            opened = token.lstrip("(").rsplit("/", 1)[-1]
    seen[:] = [len(head), glued, opened]
    return opened or glued.rsplit("/", 1)[-1]


def _shell_freed_of_its_paren(segment: str, command: str, end: int, closers: list[dict[int, int]]) -> list[str]:
    """``segment`` (of ``command``, ending at ``end``) with a blank before the
    paren glued to a shell's name, when that paren closes the parentheses
    around the shell and the segment sets standard input after it
    (``_shell_glued_at_end``): ``(bash) <<< 'cmd'`` as ``(bash ) <<< 'cmd'``,
    a segment beside it. The structure's peel reads ``bash)`` as a case
    label, and bash runs the shell on that input. No segment for any
    other."""
    word = _shell_glued_at_end(segment, command, end, closers)
    at = segment.rfind(f"{word})") if word else -1
    if at < 0 or "<" not in segment[at:]:
        return []
    at += len(word)
    return [f"{segment[:at]} {segment[at:]}"]


def _before_a_comment(line: str) -> list[str]:
    """The commands of a line with a comment, without the comment, which
    some readers of a segment's words cannot read; none of a line with no
    comment."""
    comments: list[str] = []
    try:
        segments = _split_command_segments(line, comments)
    except ValueError:
        return []
    return segments if comments else []


def _consume_heredocs(command: str, i: int, pending_heredocs: list[_Heredoc], segments: list[str], line: str,
                      shell_bodies: list[tuple[str, bool, bool]] | None = None, body_lines: bool = True,
                      read_as_data: bool = False) -> int:
    """The queued heredoc bodies from ``i`` (the start of the line after the
    operators' line), each up to its terminator line; answers the index past
    the last one. ``line`` is the line's last segment: a shell named after
    the operator (``<< EOF bash``) is read there. With ``shell_bodies``, each
    body a shell reads goes into that list whole, as the shell is handed it
    (``_body_as_read``), and whether a shell of ``_POSIX_SHELLS`` reads it.
    Without ``body_lines``, such a body's lines are no segments: the body
    goes into that list alone, and a line of it with a backslash gives its
    substitutions. With ``read_as_data``, the string around the command read
    its lines as data already: a body here that only a shell in parentheses
    reads is not read so again. Each body in the list says whether its lines
    were read as data, here or around."""
    for delim, strip_tabs, body_is_shell, expands, posix, in_parens in pending_heredocs:
        later = _feeds_a_shell(line)
        body_is_shell = body_is_shell or later
        posix = posix or _feeds_a_posix_shell(line)
        body: list[str] = []
        lifted_words: set[str] = set()
        while i < len(command):
            nl = command.find("\n", i)
            line = command[i:nl] if nl != -1 else command[i:]
            i = (nl + 1) if nl != -1 else len(command)
            check = line.rstrip("\r")
            if strip_tabs:
                check = check.lstrip("\t")
            if check == delim:
                break
            if body_is_shell:
                body.append(line.lstrip("\t") if strip_tabs else line)
                body_seg = bash_end(line) if body_lines else ""
                if body_seg:
                    segments.append(body_seg)
                    if line.strip() != body_seg:
                        # The line as written, beside its end read as bash reads it.
                        segments.append(line.strip())
                    segments.extend(_before_a_comment(body_seg))
            if expands and (not body_is_shell or in_parens and not read_as_data or not body_lines and "\\" in line):
                # A substitution the outer shell runs while it expands the
                # body: of a body no shell reads, of one only a shell in
                # parentheses reads (its data reading kept beside), and of
                # a body's line whose own lines are not judged here, where a
                # backslash may hide it from the shell inside.
                for lifted in _expanded_line_commands(line):
                    # A word lifted from the body (``: "${…}"``) is judged
                    # once for the body, however often it stands there.
                    if lifted.startswith(': "${'):
                        if lifted in lifted_words:
                            continue
                        lifted_words.add(lifted)
                    segments.append(lifted)
        if body_is_shell and body and shell_bodies is not None:
            # A shell named later on the line reads the body too, as the
            # tip read it: what it holds is owed its own data reading.
            shell_bodies.append((_body_as_read(body, expands), posix,
                                 read_as_data or expands and in_parens and not later))
    return i


def _body_as_read(lines: list[str], expands: bool) -> str:
    """A heredoc body's lines as the shell that reads them is handed them:
    joined, and under an unquoted delimiter with each backslash before a
    newline, ``$``, a backtick or a backslash taken off (and the newline with
    it), as the outer shell does. Its substitutions stay as written: the
    outer shell runs them, and they are judged where they stand."""
    text = "\n".join(lines)
    if not expands or "\\" not in text:
        return text
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n and text[i + 1] in "$`\\\n":
            if text[i + 1] != "\n":
                out.append(text[i + 1])
            i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _expanded_line_commands(line: str) -> list[str]:
    """The commands an expanding heredoc body line runs (``heredoc_line_commands``),
    the line itself when one of its substitutions ends inside a ``case``
    label (``ends_in_a_case_label``): the text after such a label is the
    arm's command, which the check reads where it lifts the line's
    substitutions as it lifts a segment's, each prompt expansion it
    expands, and each default that assigns PS4 or BASH_ENV."""
    commands = heredoc_line_commands(line)
    if any("case" in command and ends_in_a_case_label(command[2:-1]) for command in commands):
        commands.append(line.strip())
    # A prompt expansion the line expands, as a word of its own: the rule for
    # a value read again meets it (``reads_a_value_again``). A default that
    # assigns PS4 or BASH_ENV the same way, its value left out: the rule for
    # a later command meets it (``sets_a_later_command``).
    commands += [f': "{m.group(0)}"' for m in _PROMPT_EXPANSION.finditer(line) if not _escaped(line, m.start())]
    commands += [f': "{m.group(0)}}}"' for m in _ASSIGNING_DEFAULT.finditer(line) if not _escaped(line, m.start())]
    return commands


def _escaped(text: str, at: int) -> bool:
    """The character at ``at`` stands after an odd run of backslashes."""
    k = at
    while k > 0 and text[k - 1] == "\\":
        k -= 1
    return (at - k) % 2 == 1


def _opens_an_expansion(command: str, at: int) -> bool:
    """The ``$`` at ``at`` stands before a ``{``: it opens an expansion,
    unless it is the second ``$`` of the shell's own id (``$${`` is ``$$``
    and a brace). The run of ``$`` signs that ends there pairs from its
    start, and a backslash before the run takes its first one."""
    k = at
    while k > 0 and command[k - 1] == "$":
        k -= 1
    run = at - k + 1
    b = k
    while b > 0 and command[b - 1] == "\\":
        b -= 1
    if (k - b) % 2:
        run -= 1
    return run % 2 == 1


def _ends_in_the_background(command: str, i: int, current: list[str], expansions: int) -> bool:
    """The unquoted ``&`` at ``i`` (no ``&&``, no ``|&``) ends a command the
    shell runs in the background, whatever parens stand around it: it is no
    part of a redirection (``2>&1``, ``>&2``, ``<&3``, ``&>f``, ``&>>f``) or
    of a ``${…}`` the splitter saw open unquoted (``expansions``)."""
    if current[-1:] and current[-1][-1:] in (">", "<") or command[i + 1:i + 2] == ">":
        return False
    return not expansions


_NAME_SO_FAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_EXTGLOB = frozenset("@!*+?")
_CONSTRUCT_CHARS = frozenset("$([{)]}")
# Past these the reader keeps no more constructs (a line that opens more
# reads as one open construct) and looks for a subscript's name no further:
# each character costs the same however long the line.
_MAX_OPEN = 64
# On the stack past ``_MAX_OPEN``: no closer closes it, so the line stays open to its end.
_PAST_THE_CAP = "\0"
_MAX_NAME = 64


def _written_whole(command: str, i: int, expansion: Expansion) -> str:
    """The ``${…}`` at ``i``, as the reading at bash's end hands it on, so
    the readers after the splitter read it whole: bash 5.3's command form as
    a command substitution, any other with each quote written as an escaped
    letter (a substitution or a backtick in it is left as written)."""
    if expansion.command:
        start = i + (3 if command[i + 2] == "|" else 2)
        return "$(" + command[start:expansion.end - 1] + ")"
    out: list[str] = []
    j = i
    while j < expansion.end:
        c = command[j]
        if c == "\\":
            out.append(command[j:j + 2])
            j += 2
            continue
        if command.startswith("$(", j) or c == "`":
            end = (subst_end(command, j) if c == "$" else backtick_end(command, j))[0]
            out.append(command[j:end])
            j = end
            continue
        if c in ("'", '"'):
            out.append("\\")
        out.append(c)
        j += 1
    return "".join(out)


def _open_constructs(command: str, i: int, opened: list[str], current: list[str], word_at: int,
                     paren_ends: dict[int, int]) -> None:
    """Keep ``opened``, the closers of the constructs open at the unquoted
    ``command[i]`` in which bash reads a lone ``&`` as a letter of a word:
    ``$[``, ``((`` where a word starts and bash reads an arithmetic command
    (``_arithmetic_at``), ``[[`` where a word starts, a ``[`` glued to a name (a
    subscript), ``${``, an extglob group (``@(``, ``!(``, ``*(``, ``+(``,
    ``?(``), and a paren or a bracket inside one of them. A subshell, a group
    and a function body never open one, and ``$(``, ``<(`` and ``>(`` are
    taken whole before this reader sees them. A closer closes the innermost
    open construct it closes, and those inside it. Past ``_MAX_OPEN`` open
    constructs the line stays open to its end (``_PAST_THE_CAP``)."""
    if opened[-1:] == [_PAST_THE_CAP]:
        return
    ch, nxt, before = command[i], command[i + 1:i + 2], command[i - 1:i] if i else ""
    if before == "$" and ch in "[{" and (ch == "[" or _opens_an_expansion(command, i - 1)):
        return
    starts = len(current) == word_at
    if (ch == "(" and before == "(" and opened[-1:] == ["))"]) or (ch == "[" and before == "[" and opened[-1:] == ["]]"]):
        return
    closer = ""
    if ch == "$" and nxt == "[":
        closer = "]"
    elif ch == "$" and nxt == "{" and _opens_an_expansion(command, i):
        closer = "}"
    elif ch == "(" and nxt == "(" and starts and _arithmetic_at(command, i, paren_ends):
        closer = "))"
    elif ch == "[" and nxt == "[" and starts:
        closer = "]]"
    elif ch == "[" and (opened or (0 < len(current) - word_at <= _MAX_NAME
                                   and _NAME_SO_FAR.fullmatch("".join(current[word_at:])))):
        closer = "]"
    elif ch == "(" and (before in _EXTGLOB or (opened and opened[-1] != "}")):
        closer = ")"
    if closer:
        opened.append(closer if len(opened) < _MAX_OPEN else _PAST_THE_CAP)
    elif opened and ch in ")]}":
        for k in range(len(opened) - 1, -1, -1):
            closer = opened[k]
            if closer[0] == ch and (len(closer) == 1 or nxt == ch):
                del opened[k:]
                return


def _arithmetic_at(command: str, i: int, paren_ends: dict[int, int]) -> bool:
    """The two parens at ``i`` open an arithmetic command as ``is_arithmetic``
    reads them: the paren that closes the second is followed at once by
    another; else they are two subshells, whose separators cut. ``paren_ends``
    keeps the closing paren of each opening one the walks from such pairs
    read (``_paren_ends``, which stops where its first paren closes), and
    under the key -1 how far they read: a pair inside that stretch is read
    already, so each character is read once."""
    if i > paren_ends.get(-1, -1):
        paren_ends.update(_paren_ends(command, i))
        paren_ends[-1] = paren_ends.get(i, len(command))
    end = paren_ends.get(i + 1, -1)
    return end >= 0 and command[end + 1:end + 2] == ")"


def _ends_with_escape(text: str) -> bool:
    """``text`` ends with a backslash that escapes nothing, outside quotes and
    substitutions, as ``_split_command_segments`` reads them."""
    if not text.endswith("\\"):
        return False
    i, n = 0, len(text)
    in_single = in_double = False
    while i < n:
        ch = text[i]
        if ch == "\\" and not in_single:
            if i + 1 == n:
                return not in_double
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and (text.startswith("$(", i)
                                or (not in_double and text[i:i + 2] in ("<(", ">("))):
            i = subst_end(text, i)[0]
            continue
        elif ch == "`" and not in_single:
            i = backtick_end(text, i)[0]
            continue
        i += 1
    return False


def bash_end(command: str) -> str:
    """``command`` without the blanks around it, its very end read as bash
    reads a command string: a backslash that ends it escapes nothing and
    bash hands it to the command as itself (``rm x \\`` runs ``rm`` with
    ``x`` and ``\\``), so it is written escaped; one before the last newline
    joins the line to nothing and goes; one before a last blank keeps the
    blank as a word's character."""
    text = command.strip()
    if not _ends_with_escape(text):
        return text
    after = command[len(command.rstrip()):]
    if after.startswith(("\n", "\r\n")):
        return text[:-1].rstrip()
    if after:
        return text[:-1] + shlex.quote(after[0])
    return text + "\\"


def _keep_separator(kept: list[int] | None, opened: list[str], at: int, width: int, asked_to: int) -> None:
    """A separator ``width`` letters long at ``at``, cut while a construct in
    which bash reads it as letters stands open (``opened``), goes into
    ``kept`` to be handed to the reading beside as escaped letters, as the
    lone ``&`` is; not inside a ``${…}`` asked of ``expansion_end`` (it ends
    before ``asked_to``), which the reading at bash's end takes whole."""
    if opened and kept is not None and at >= asked_to:
        kept.extend(range(at, at + width))


def _split_command_segments(command: str, comments: list[str] | None = None,
                            shifts: list[str] | None = None, kept: list[int] | None = None,
                            marked: list[int] | None = None, bash_ends: bool = False,
                            shell_bodies: list[tuple[str, bool, bool]] | None = None, body_lines: bool = True,
                            read_as_data: bool = False) -> list[str]:
    """Split a shell command on unquoted ;, &&, ||, |, |&, a lone & and
    newlines into segments.

    Heredoc bodies (``cmd <<DELIM`` … ``DELIM``) are stdin DATA, not commands —
    they are consumed here and never become segments. Two exceptions: when
    the receiving line names a shell (``bash <<EOF`` executes its stdin),
    body lines keep per-line classification so the dangerous floor still
    sees them; and when the delimiter is unquoted the shell expands the
    body, so every ``$(…)`` and backtick substitution in it becomes its own
    segment (a quoted delimiter, ``<<'EOF'`` or ``<<\\EOF``, keeps the body
    literal).

    With ``comments``, each comment is left out of its segment, into that
    list: it ends at its line's end, opens no quote or heredoc and joins no
    line.
    Once one is left out, the text after a quote that stays open is left out
    too. With ``shifts``, a ``<<`` after two opening parens the line has not
    closed is read as a shift and no heredoc, into that list. With ``kept``,
    the index of each letter of a separator (a lone ``&``, ``;``, ``&&``,
    ``||``, ``|&``, ``|``) that ended a command while a construct in which
    bash reads it as letters of a word stood open (``$[``, ``((``, ``[[``, a
    subscript glued to a name, ``${``, an extglob group: ``_open_constructs``)
    goes into that list (``_keep_separator``). With ``marked``, the index of
    each ``${`` that ``expansion_end`` marks inside double quotes, or names
    bash 5.3's command form, goes into that list; with ``bash_ends``, such a
    ``${…}`` that closes is taken whole, to the end bash gives it, and
    written as ``_written_whole`` writes it, as is one in double quotes that
    holds a double quote. A ``${…}`` inside double quotes that it marks
    nothing and that closes is taken whole in every reading. With
    ``shell_bodies``, each heredoc body a shell reads goes into that list
    whole as well (``_consume_heredocs``), and without ``body_lines`` its
    lines are no segments; ``read_as_data``: the string around the command
    read its lines as data already.

    Returns stripped, non-empty command strings.
    Raises ValueError on unclosed quotes.
    """
    segments: list[str] = []
    current: list[str] = []
    i = 0
    in_single = False
    in_double = False
    # Heredocs declared on the current line, in order: (delimiter, strip_tabs
    # for <<-, body-is-shell, body-expands). Bodies start after the line's
    # newline.
    pending_heredocs: list[_Heredoc] = []
    # Where a word may start, by the length of ``current``: a blank inside the
    # open ``${…}`` starts none. What may be a comment ends at ``comment_to``.
    word_at = 0
    expansions = 0
    # The ``${`` opened inside double quotes of the current segment and not
    # closed there.
    quoted_expansions = 0
    comment_to = 0
    # The pairs of unquoted parens the line opened and has not closed.
    pairs = 0
    # The closers of the constructs open on this line (``_open_constructs``).
    opened: list[str] = []
    # The closing paren of each opening one, each read once (``_arithmetic_at``).
    paren_ends: dict[int, int] = {}
    # A ``${`` inside double quotes is asked of ``expansion_end`` from here on:
    # one inside a region already asked is part of it.
    asked_to = 0
    # The command's ``_subshell_parens``, made once when first asked, and the
    # segment's reading for a shell in parentheses so far.
    closers: list[dict[int, int]] = []
    parens_seen: list[str | int] = []

    def flush() -> None:
        nonlocal word_at, quoted_expansions
        quoted_expansions = 0
        # A segment's end is read as a command's: an escaped blank right
        # before the separator is a word of one blank.
        seg = bash_end("".join(current))
        if seg:
            segments.append(seg)
            segments.extend(_shell_freed_of_its_paren(seg, command, i, closers))
        current.clear()
        parens_seen.clear()
        word_at = 0

    while i < len(command):
        ch = command[i]

        # Backslash escape (outside single quotes). A backslash-newline pair
        # is a line continuation: the shell removes both (inside double
        # quotes too), so the segment continues on the next line — keeping
        # the pair left a dangling backslash at the end of the segment when
        # the next line opened with a pipe, and every later shlex pass
        # failed on it. Before a CR the backslash escapes the CR, and the
        # newline after it ends the command.
        if ch == "\\" and not in_single and i + 1 < len(command):
            if command[i + 1] == "\n":
                i += 2
                continue
            current.append(ch)
            current.append(command[i + 1])
            i += 2
            continue

        # Quote tracking
        if ch == "'" and not in_double:
            in_single = not in_single
            current.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            current.append(ch)
            i += 1
            continue

        # A command substitution is consumed whole: a `|`, `;`, `&&` or a
        # newline inside it belongs to the inner command, and the quoting
        # context restarts inside it (a `'` inside `"…"` is literal, a `$(`
        # inside `"…"` is not). ``$((…))`` rides the same scan, so a `<<`
        # bit shift can't read as a heredoc operator.
        if not in_single and (
            command[i:i + 2] == "$("
            or (not in_double and command[i:i + 2] in ("<(", ">("))
        ):
            end, _closed = subst_end(command, i)
            current.append(command[i:end])
            i = end
            continue
        if ch == "`" and not in_single:
            end, _closed = backtick_end(command, i)
            current.append(command[i:end])
            i = end
            continue

        if (not in_single and ch == "$" and command[i + 1:i + 2] == "{" and i >= asked_to
                and ((in_double and _opens_an_expansion(command, i))
                     or ((marked is not None or bash_ends) and command[i + 2:i + 3] in COMMAND_FORM))):
            expansion = expansion_end(command, i, in_double)
            asked_to = expansion.end
            # One in double quotes that holds a double quote is read a second
            # time written whole too: the readers after the splitter that
            # toggle at each quote then take it for one word.
            nested = (in_double and expansion.closed and not expansion.marked
                      and command.find('"', i + 2, expansion.end) >= 0)
            if expansion.closed and (expansion.marked or expansion.command or nested):
                if marked is not None:
                    marked.append(i)
                if bash_ends:
                    current.append(_written_whole(command, i, expansion))
                    i = expansion.end
                    continue
            if expansion.closed and in_double and not expansion.marked:
                # The shells end it at the same brace: a quote, a separator
                # or a newline inside it ends nothing.
                current.append(command[i:expansion.end])
                i = expansion.end
                continue

        # Inside quotes: consume literally. A ``${`` inside double quotes is
        # an expansion all the same, and a quote inside it ends no word for
        # bash: a lone ``&`` after that quote still stands inside it.
        if in_single or in_double:
            current.append(ch)
            i += 1
            if in_double:
                if ch == "$" and command[i:i + 1] == "{" and _opens_an_expansion(command, i - 1):
                    quoted_expansions += 1
                elif ch == "}":
                    quoted_expansions = max(0, quoted_expansions - 1)
            continue

        if ch == "#" and len(current) == word_at and i >= comment_to:
            end = command.find("\n", i)
            comment_to = end if end >= 0 else len(command)
            comment = command[i:comment_to]
            if comments is not None:
                comments.append(comment)
                i = comment_to
                continue

        # <<< here-string: an inline word, not a heredoc — pass through.
        if ch == "<" and command[i:i + 3] == "<<<":
            current.append("<<<")
            i += 3
            continue

        # << / <<- heredoc operator: parse the delimiter and queue the body
        # for consumption at this line's newline.
        if ch == "<" and command[i:i + 2] == "<<":
            if shifts is not None and pairs:
                # Maybe a shift inside arithmetic (``(( x <<= n ))``).
                shifts.append("<<")
                current.append("<<")
                i += 2
                continue
            i = _heredoc_operator(command, i, current, pending_heredocs, closers, parens_seen)
            continue

        # Unquoted separator detection
        # A newline / carriage-return is a statement separator: without this,
        # the later lines of a multi-line command inherit the FIRST line's
        # tier / path / role classification (shlex collapses \n to whitespace),
        # which is a gate bypass on remote / no-bwrap execution. A line
        # continuation (\<newline>) was already joined by the backslash
        # handler above, so it never reaches this branch.
        if ch == "\n" or ch == "\r":
            pairs = 0
            opened.clear()
            line = "".join(current)
            flush()
            i += 1
            # Heredoc bodies follow this line: consume each queued one up to
            # its terminator line. Data bodies vanish; shell bodies keep
            # per-line classification (appended as segments); an expanded
            # body contributes each of its substitutions as a segment.
            i = _consume_heredocs(command, i, pending_heredocs, segments, line, shell_bodies, body_lines,
                                  read_as_data)
            pending_heredocs = []
            continue
        if ch == ";":
            _keep_separator(kept, opened, i, 1, asked_to)
            flush()
            i += 1
            continue
        if ch == "&" and i + 1 < len(command) and command[i + 1] == "&":
            _keep_separator(kept, opened, i, 2, asked_to)
            flush()
            i += 2
            continue
        if ch == "&" and _ends_in_the_background(command, i, current, expansions + quoted_expansions):
            # A lone `&` runs what stands before it in the background and
            # ends it, as `;` does: the command after it is a segment.
            if opened and kept is not None:
                kept.append(i)
            flush()
            i += 1
            continue
        if ch == "|" and current and current[-1] == ">":
            # `>|`: a redirection past noclobber, not a pipe.
            current.append(ch)
            i += 1
            continue
        if ch == "|" and i + 1 < len(command) and command[i + 1] == "|":
            _keep_separator(kept, opened, i, 2, asked_to)
            flush()
            i += 2
            continue
        if ch == "|" and i + 1 < len(command) and command[i + 1] == "&":
            # `|&` — pipe both stdout+stderr (bash). Split like a plain pipe so
            # the second segment isn't left with a stray leading `&`.
            _keep_separator(kept, opened, i, 2, asked_to)
            flush()
            i += 2
            continue
        if ch == "|":
            _keep_separator(kept, opened, i, 1, asked_to)
            flush()
            i += 1
            continue

        if ch in "()" and current[-1:] == [ch]:
            pairs = pairs + 1 if ch == "(" else max(0, pairs - 1)
        # An opening paren starts a word where one may start (but a regex's,
        # ``=~ (``) and after ``=``.
        starts_a_word = ch in " \t)" or ch == "(" and (
            current[-1:] == ["="] or len(current) == word_at and "=~" not in command[max(0, i - 4):i])
        if i >= comment_to and ch in _CONSTRUCT_CHARS:
            _open_constructs(command, i, opened, current, word_at, paren_ends)
        current.append(ch)
        i += 1
        if ch == "$" and command[i:i + 1] == "{" and _opens_an_expansion(command, i - 1):
            expansions += 1
        elif ch == "}":
            expansions = max(0, expansions - 1)
        elif starts_a_word and not expansions:
            word_at = len(current)

    if in_single or in_double:
        if not comments:
            raise ValueError("Unclosed quote in command")
        current.clear()

    flush()
    return segments


def _extract_command_name(segment: str) -> str | None:
    """The base command name of one segment: its first word that is no
    ``KEY=value`` assignment, as bash reads it (``segment_reading``: past
    its redirections, ``bash<<<x`` is ``bash``), its path prefix stripped
    (``/usr/bin/ls`` is ``ls``; a leading ``\\rm`` is ``rm``) and a Windows
    ``.exe`` suffix, so a residual ``.exe`` invocation that reaches the Bash
    checker classifies on its bare name."""
    reading = segment_reading(segment)
    if reading is None:
        return None
    for word in reading.words:
        token = word.written
        if "=" in token and not token.startswith("-") and token[:token.index("=")].isidentifier():
            continue
        glued = _glued_to_a_paren(segment, token)
        if glued:
            return glued
        name = token.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]
        if name.lower().endswith(".exe"):
            name = name[:-4]
        return name
    return None


def _glued_to_a_paren(segment: str, name: str) -> str | None:
    """The first word of ``segment`` as shlex reads it, when it is ``name``
    with a paren glued to it (``if(true)then``, ``!(cmd``): the shell reads
    no keyword there, so the word is no structure word. None otherwise."""
    if name + "(" not in segment and name + ")" not in segment:
        return None
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return None
    for token in tokens:
        if "=" in token and not token.startswith("-") and token[:token.index("=")].isidentifier():
            continue
        glued = token != name and token.startswith(name) and token[len(name):len(name) + 1] in ("(", ")")
        return token if glued else None
    return None


def _drop_leading_tokens(s: str, count: int) -> str:
    """Return ``s`` with the first ``count`` whitespace-delimited (quote-aware)
    tokens removed, preserving the remainder VERBATIM (quotes + redirects)."""
    return s[_past_tokens(s, 0, count):]


def _past_tokens(s: str, i: int, count: int) -> int:
    """The index past the first ``count`` whitespace-delimited (quote-aware)
    tokens of ``s`` from ``i``, and the blanks after them."""
    n, dropped = len(s), 0
    while dropped < count and i < n:
        while i < n and s[i].isspace():
            i += 1
        in_s = in_d = False
        while i < n:
            c = s[i]
            if c == "\\" and not in_s and i + 1 < n:
                i += 2
                continue
            if c == "'" and not in_d:
                in_s = not in_s
                i += 1
                continue
            if c == '"' and not in_s:
                in_d = not in_d
                i += 1
                continue
            if not in_s and not in_d and c.isspace():
                break
            i += 1
        dropped += 1
    while i < n and s[i].isspace():
        i += 1
    return i


class Unwrapped(NamedTuple):
    """How ``_unwrap_segment`` says to re-check a wrapper's inner: ``kind``
    "string" (a command string to recurse on), "segment" (the wrapper-stripped
    remainder, verbatim) or "none" (not a wrapper); ``asks``: the wrapper's
    own answer is never below "ask" (``sudo``). ``posix``, of a string: True
    when a shell that may read it as POSIX's sh does runs it (a shell of
    ``_POSIX_SHELLS``, ``watch``, and ``flock -c``, ``script -c`` and ``sudo``
    with ``-s`` or ``-i``, which hand it the person's shell), False when
    another shell named runs it, None when it runs in the line's own shell
    (``eval``, ``alias``). ``placeholder``, of a segment: what the wrapper
    replaces in its command's words before it runs it (``xargs -I R``)."""
    kind: str
    inner: str
    asks: bool = False
    posix: bool | None = None
    placeholder: str = ""


class Option(NamedTuple):
    """One option as getopt reads it: ``name`` (``-x`` for a short letter,
    ``--name`` for a long one, as written) and its ``value`` (None for a
    switch); ``at``, the index of the word that holds the value, and
    ``start``, where in it the value starts (-1 and 0 for a switch)."""
    name: str
    value: str | None
    at: int = -1
    start: int = 0


def getopt_words(rest: list[str], takes_value: frozenset[str],
                 optional: frozenset[str] = frozenset()) -> tuple[list[Option], int]:
    """The options at the head of ``rest`` as a command's getopt reads them:
    short ones clustered (``-qc CMD`` is ``-q -c CMD``), a value fused, the
    rest of the cluster or the next word for an option in ``takes_value``,
    only a fused one for an option in ``optional``; long ones by their name,
    the value after ``=`` or the next word. ``--`` and the first word that is
    no option end them. Answers the options in order and the index in
    ``rest`` of the first word after them."""
    options: list[Option] = []
    j = 0
    while j < len(rest):
        arg = rest[j]
        if arg == "--":
            j += 1
            break
        if not arg.startswith("-") or arg == "-":
            break
        j += 1
        if arg.startswith("--"):
            name, eq, fused = arg.partition("=")
            if eq:
                options.append(Option(name, fused, j - 1, len(name) + 1))
            elif name in takes_value:
                options.append(Option(name, rest[j] if j < len(rest) else "", j))
                j += 1
            else:
                options.append(Option(name, None))
            continue
        for i, letter in enumerate(arg[1:], start=2):
            name = "-" + letter
            if name in takes_value and not arg[i:]:
                options.append(Option(name, rest[j] if j < len(rest) else "", j))
                j += 1
                break
            if name in takes_value or name in optional:
                options.append(Option(name, arg[i:] or None, j - 1 if arg[i:] else -1, i))
                break
            options.append(Option(name, None))
    return options, j


def sudo_options(rest: list[str]) -> tuple[int, str]:
    """``sudo``'s options as its getopt reads them (``getopt_words``): the
    index in ``rest`` of the first word after them, and what sudo does with
    the words from there: "run" a command, "shell" (``-s``, ``-i``: run them
    through a shell), "edit" (``-e``: the files it edits) or "none" (``-l``,
    ``-v``, ``-K``, ``-V``, ``--help``: no command)."""
    options, j = getopt_words(rest, _SUDO_VALUE_OPTIONS)
    mode = "run"
    for option in options:
        letter = option.name[1:] if not option.name.startswith("--") else ""
        if letter == _SUDO_EDIT_LETTER or option.name in _SUDO_EDIT_LONG:
            mode = "edit"
        elif letter in _SUDO_NO_COMMAND_LETTERS or option.name in _SUDO_NO_COMMAND_LONG:
            return j, "none"
        elif (letter in _SUDO_SHELL_LETTERS or option.name in _SUDO_SHELL_LONG) and mode == "run":
            mode = "shell"
    return j, mode


def _sudo_inner(segment: str, idx: int, rest: list[str]) -> Unwrapped:
    """``sudo``'s inner command, the first word after its options
    (``sudo_options``), never below "ask". With ``-s`` or ``-i`` the words
    run through a shell: a command string, re-checked as ``eval``'s is. A form
    that runs no command (``-e``, whose files are write paths, ``-l``,
    ``-v``), an interactive shell and a bare ``sudo`` are not unwrapped:
    ``sudo`` itself is classified (unknown, "ask")."""
    j, mode = sudo_options(rest)
    if j >= len(rest) or mode in ("edit", "none"):
        return Unwrapped("none", segment)
    if mode == "shell":
        return Unwrapped("string", " ".join(rest[j:]), asks=True, posix=True)
    return Unwrapped("segment", _drop_leading_tokens(segment, idx + 1 + j), asks=True)


def _asking_wrapper_inner(cmd: str, segment: str, idx: int, rest: list[str]) -> Unwrapped:
    """The inner of ``watch``, ``flock``, ``script`` or ``busybox``, never
    below "ask", their options read as their getopt reads them
    (``getopt_words``): ``watch``'s words run through a shell (a command
    string); ``flock FILE CMD`` or ``flock FILE -c STRING``; ``script -c
    STRING`` or BSD's ``script FILE CMD``; ``busybox APPLET``. A form with no
    command (an interactive ``script``, ``flock`` on a descriptor) is not
    unwrapped."""
    none = Unwrapped("none", segment)
    options, j = getopt_words(rest, _ASKING_VALUE_OPTIONS.get(cmd, frozenset()),
                              _ASKING_OPTIONAL_VALUES.get(cmd, frozenset()))
    if cmd in ("flock", "script"):
        for option in options:
            if option.name in _WRAPPER_COMMAND:
                return Unwrapped("string", option.value, asks=True, posix=True) if option.value else none
    if j >= len(rest):
        return none
    if cmd == "watch":
        return Unwrapped("string", " ".join(rest[j:]), asks=True, posix=True)
    if cmd in ("flock", "script"):
        # The first word is the lock or session file; a command follows it.
        if cmd == "flock" and rest[j].isdigit():
            return none
        j += 1
        if j < len(rest) and rest[j] in _WRAPPER_COMMAND:
            given = rest[j + 1] if j + 1 < len(rest) else ""
            return Unwrapped("string", given, asks=True, posix=True) if given else none
        if j >= len(rest):
            return none
    return Unwrapped("segment", _drop_leading_tokens(segment, idx + 1 + j), asks=True)


def _unwrap_segment(segment: str, placeholders: tuple[str, ...] = ()) -> Unwrapped:
    """Detect a wrapper and say how to re-check the inner (``Unwrapped``):
      "string", <cmd string> — ``<shell> -c '<str>'`` / ``eval <args>``:
          recurse on the inner command STRING (re-runs the dangerous scan
          UNQUOTED — closes the ``bash -c "rm -rf /"`` quote-evasion).
      "segment", <remaining>  — prefix wrapper (timeout/xargs/env/exec/nohup/…):
          re-classify the wrapper-stripped remainder (verbatim).
      "none", segment         — not a wrapper.
    ``sudo``, ``watch``, ``flock``, ``script`` and ``busybox``, and a
    listed wrapper with an option the reader cannot place, are wrappers
    whose answer is never below "ask". An ``alias``'s values are command
    strings. ``placeholders``: what the programs that hand this segment on
    replace in its words (``_fills_in``). Best-effort: an odd wrapper form
    lands the inner on a non-command token → classified "ask" (prompts) —
    never a wrong auto-allow, because _DANGEROUS_PATTERNS already ran on
    the full raw command.
    """
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return Unwrapped("none", segment)
    if not tokens:
        return Unwrapped("none", segment)
    idx = 0  # skip leading VAR=val assignments to find the command token
    while idx < len(tokens):
        t = tokens[idx]
        if "=" in t and not t.startswith("-") and t[:t.index("=")].isidentifier():
            idx += 1
            continue
        break
    if idx >= len(tokens):
        return Unwrapped("none", segment)
    cmd = tokens[idx].rsplit("/", 1)[-1]
    rest = tokens[idx + 1:]

    if cmd in _EVAL_CMDS:
        # `eval <args>`: the shell concatenates the args with spaces and
        # re-parses, so the UNQUOTED join is the real command string.
        return (Unwrapped("string", " ".join(rest), asks=_fills_in(segment, cmd, placeholders)) if rest
                else Unwrapped("none", segment))

    if cmd == _SUDO:
        return _sudo_inner(segment, idx, rest)

    if cmd == _ALIAS:
        values = [t.split("=", 1)[1] for t in rest if "=" in t and not t.startswith("-")]
        asks = _fills_in(segment, cmd, placeholders)
        return (Unwrapped("string", "\n".join(values), asks=asks) if values or asks
                else Unwrapped("none", segment))

    if cmd == _COPROC:
        return Unwrapped("segment", coproc_command(segment, rest, idx)) if rest else Unwrapped("none", segment)

    if cmd in _ASKING_WRAPPERS:
        return _asking_wrapper_inner(cmd, segment, idx, rest)

    if cmd in _SHELL_DASH_C:
        return _shell_string(segment, cmd, placeholders)

    if cmd in _PREFIX_WRAPPERS:
        options, j = getopt_words(rest, _WRAPPER_VALUE_OPTIONS.get(cmd, frozenset()),
                                  _WRAPPER_OPTIONAL_VALUES.get(cmd, frozenset()))
        asking = _WRAPPER_ASKING_OPTIONS.get(cmd, frozenset())
        asks = any(option.name in asking for option in options)
        # Then its own words before the command: a duration (``timeout``),
        # ``{}``, an assignment or ``-`` (``env``).
        while j < len(rest):
            t = rest[j]
            if (_DURATION_RE.match(t) or t in ("{}", "-")
                    or ("=" in t and t[:t.index("=")].isidentifier())):
                j += 1
                continue
            break
        if j >= len(rest):
            return Unwrapped("none", segment)  # bare wrapper → classify the wrapper token
        replace = _xargs_replace(options) if cmd == "xargs" else ""
        if replace:
            replace = _replace_as_handed(segment, placeholders) or replace
        return Unwrapped("segment", _drop_leading_tokens(segment, idx + 1 + j), asks=asks, placeholder=replace)

    if cmd in _COMMAND_WRAPPERS:
        # `command [-pvV] <cmd> …`: the flags come first; `-v`/`-V` (also in a
        # bundle like `-pv`) only DESCRIBE <cmd> → not a wrapper, read tier.
        j = 0
        while j < len(rest) and rest[j].startswith("-"):
            if "v" in rest[j][1:] or "V" in rest[j][1:]:
                return Unwrapped("none", segment)
            j += 1
        if j >= len(rest):
            return Unwrapped("none", segment)
        return Unwrapped("segment", _drop_leading_tokens(segment, idx + 1 + j))
    return Unwrapped("none", segment)


def handed_strings(segment: str, cmd: str) -> list[ShellWord]:
    """The words of ``segment`` (its command ``cmd``) that a second
    evaluation reads as command text: every word ``eval`` joins, every
    operand ``alias`` keeps (its name's side too: ``alias "$x"`` defines
    what the value holds), a shell's ``-c`` string, and the command ``trap``
    or ``mapfile -C`` keeps, by its place among the words. Nothing for a
    segment the word reader does not read."""
    words = command_words(segment) or []
    if cmd in _EVAL_CMDS:
        return words
    if cmd == _ALIAS:
        return [word for word in words if not word.written.startswith("-")]
    if cmd in _SHELL_DASH_C:
        shell = _shell_options(words)
        return words[shell.operand:shell.operand + 1] if shell.dash_c else []
    if cmd == _TRAP:
        at = trap_operand([word.written for word in words])
        return words[at:at + 1] if at is not None else []
    if cmd in _MAPFILE:
        options, _ = getopt_words([word.written for word in words], _MAPFILE_VALUE_OPTIONS)
        kept = [option for option in options if option.name == "-C" and option.at >= 0]
        return [words[kept[-1].at].after(kept[-1].start)] if kept and kept[-1].value else []
    return []


class ShellOptions(NamedTuple):
    """A shell's options as it reads them (``_shell_options``): whether one
    is ``-c``, the index of its first operand (the ``-c`` string, or a script
    file whose own words follow), and whether it may start interactive
    (``-i`` in any cluster, or ``-o interactive``; ``+i`` and ``+o
    interactive`` turn it off; an option word the outer shell fills in, long
    or short, or a value it fills in for an option that takes one, may be
    either, so it counts)."""
    dash_c: bool
    operand: int
    interactive: bool


def _shell_options(words: list[ShellWord], placeholders: tuple[str, ...] = ()) -> ShellOptions:
    """The options of a shell, from the words it is handed. ``-o`` and
    ``-O``, and their ``+`` forms, take the next word; ``--rcfile`` and
    ``--init-file`` too; ``--`` and ``-`` end the options. Before ``-c`` a
    word the outer shell fills in ends nothing: its value may be an option,
    ``-i`` too. After it, the first such word is the string. A word a
    program that hands the shell on fills in (``placeholders``) may be an
    option the same way. A filled value counts quoted too: the word reader
    gives ``"$f"`` and ``$f`` the same word."""
    dash_c = interactive = filled = False
    j = 0
    while j < len(words):
        arg = words[j].written
        j += 1
        if arg in ("--", "-"):
            break
        if arg.startswith("--"):
            filled = filled or words[j - 1].filled_in(*placeholders)
            if arg in _SHELL_LONG_VALUE_OPTIONS:
                filled = filled or (j < len(words) and words[j].filled_in(*placeholders))
                j += 1
        elif arg[:1] in "-+" and len(arg) > 1:
            on = arg[0] == "-"
            dash_c = dash_c or (on and "c" in arg[1:])
            filled = filled or words[j - 1].filled_in(*placeholders)
            if "i" in arg[1:]:
                interactive = on
            if arg[-1] in "oO":
                if j < len(words):
                    filled = filled or words[j].filled_in(*placeholders)
                if arg[-1] == "o" and j < len(words) and words[j].written == "interactive":
                    interactive = on
                j += 1
        elif dash_c or not words[j - 1].filled_in():
            return ShellOptions(dash_c, j - 1, interactive or filled)
        else:
            filled = True
    return ShellOptions(dash_c, j, interactive or filled)


def sets_a_later_command(segment: str) -> bool:
    """``segment`` sets one of ``_LATER_CODE_VARIABLES``, whose value the
    shell reads as code later, whatever the value: an assignment before a
    command or alone; an operand of a builtin that assigns or of ``env``,
    for ``BASH_ENV`` with no value too (``export BASH_ENV``); a name a
    builtin writes (``_written_names``); the name of a ``for`` or ``select``
    loop; a default that assigns (``${PS4:=v}``); behind the keyword
    ``time`` too (``_after_time``). A prompt's variables are
    not among them: no prompt is shown. A name counts as bash reads it: an
    assignment's name is bare (``P'S'4=v`` is a command word), an
    operand's has its quotes removed (``export P'S'4=v`` sets ``PS4``). Not
    read: a nameref."""
    # A name the line does not spell whole, which the word reader decodes: a
    # piece in ``$'…'`` or a brace group (a comma or two dots in the segment).
    # A plain test, one pass over the text.
    if not (any(name in segment.translate(_UNQUOTED) for name in _LATER_CODE_VARIABLES)
            or "$'" in segment or ("{" in segment and ("," in segment or ".." in segment))):
        return False
    reading = segment_reading(segment)
    if reading is None:
        return False

    def later(word: str) -> bool:
        return "=" in word and word.split("=", 1)[0].rstrip("+") in _LATER_CODE_VARIABLES

    words = [*reading.words, *(r.word for r in reading.redirections if r.word is not None)]
    if any(_ASSIGNING_DEFAULT.search(run) for word in words for run in word.expanded_runs()):
        return True
    for word in reading.words[_after_time(reading.words):]:
        if not ("=" in word.bare and word.bare.split("=", 1)[0].rstrip("+").isidentifier()):
            break
        if later(word.written):
            return True
    name, rest = _extract_command_name(segment), command_words(segment) or []
    if name in _LOOPS:
        return bool(rest) and rest[0].written in _LATER_CODE_VARIABLES
    names = _written_names(name or "", rest)
    if name in _ASSIGNING_BUILTINS:
        return any(later(word.written) or (word.written == "BASH_ENV" and name != "env") for word in names)
    return any(word.written in _LATER_CODE_VARIABLES for word in names)


def _after_time(words: tuple[ShellWord, ...]) -> int:
    """Where the assignments of a pipeline start behind the keyword ``time``
    (its ``-p`` and ``--`` read past): 0 for a line that does not start with
    it. ``time PS4=v cmd`` assigns for ``cmd``, as the line with no ``time``
    does. A ``!`` after ``time`` needs nothing here: the wrapper hands
    ``! PS4=v cmd`` on, and the structure peel takes the ``!``."""
    if not words or words[0].written != "time":
        return 0
    at = 1
    while at < len(words) and words[at].written in ("-p", "--"):
        at += 1
    return at


def reads_a_value_again(segment: str) -> bool:
    """``segment`` has the shell read a value again as code: a prompt
    expansion (``${x@P}``) in a word, a redirection's target or a
    here-string (a here-document's line: ``_expanded_line_commands``), or an
    expansion standing where a builtin takes a name whose subscript bash
    evaluates: a name ``declare`` or its kin assigns, one ``read``,
    ``printf -v`` or ``wait -p`` writes, one ``-v`` of a test looks up."""
    if "$" not in segment:
        return False
    reading = segment_reading(segment)
    if reading is None:
        return False
    expanded = [*reading.words, *(r.word for r in reading.redirections if r.word is not None)]
    if any(_PROMPT_EXPANSION.search(word.written) and word.filled_in() for word in expanded):
        return True
    cmd, rest = _extract_command_name(segment), command_words(segment) or []

    def named(word: ShellWord) -> bool:
        name = word.written.split("=", 1)[0]
        return ShellWord(name, "", "", tuple(word.chars[:len(name)])).filled_in()

    if cmd in _ASSIGNING_BUILTINS - {"env"}:
        # bash evaluates a name's subscript where the builtin assigns it.
        return any(named(word) for word in _written_names(cmd, rest) if "=" in word.written)
    if cmd in ("read", "printf", "wait"):
        return any(named(word) for word in _written_names(cmd, rest))
    if cmd in ("test", "[", "[["):
        return any(word.written == "-v" and named(value) for word, value in zip(rest, rest[1:], strict=False))
    return False


def _written_names(cmd: str, rest: list[ShellWord]) -> list[ShellWord]:
    """The words that name what a builtin (``cmd``, its words ``rest``)
    writes, the one list both rules read: ``read``'s operands and ``-a``'s
    value, ``printf -v``'s, the array ``mapfile`` and ``readarray`` fill,
    ``wait -p``'s (their options read by ``getopt_words``, a value fused or
    not), and every operand of ``export``, ``declare``, ``local``,
    ``readonly`` and ``typeset`` (``NAME=value`` or a bare name) and every
    ``NAME=value`` word of ``env``. An option's other values (a prompt, a
    delimiter, a time) are no names."""
    if cmd == "env":
        return [word for word in rest if "=" in word.written and not word.written.startswith("-")]
    if cmd in _ASSIGNING_BUILTINS:
        return [word for word in rest if not word.written.startswith(("-", "+"))]
    if cmd not in _NAME_OPTIONS:
        return []
    takes, letter = _NAME_OPTIONS[cmd]
    options, j = getopt_words([word.written for word in rest], takes)
    named = [rest[o.at].after(o.start) for o in options if o.name == letter and o.at >= 0]
    operands = rest[j:] if cmd == "read" else rest[j:j + 1] if cmd in _MAPFILE else []
    return named + operands


def _fills_in(segment: str, cmd: str, placeholders: tuple[str, ...] = ()) -> bool:
    """A word ``handed_strings`` gives is not whole as written: the outer
    shell, or a program that hands the segment on and replaces one of
    ``placeholders`` in its words, fills it in before the second evaluation
    reads it, so that reading is never below "ask" (``ShellWord.filled_in``)."""
    return any(word.filled_in(*placeholders) for word in handed_strings(segment, cmd))


def _replace_as_handed(segment: str, placeholders: tuple[str, ...] = ()) -> str:
    """``xargs``'s replace string as the shell hands it on, from the line's
    words (``-I $'%'`` replaces ``%``), or ``ANY_PLACEHOLDER`` for one the
    outer shell fills in (``-I "$r"``, ``--replace="$r"``) or a program that
    hands the segment on fills in (``placeholders``: a word of a ``find``
    clause the outer shell filled in): no word can be checked for it. ""
    for a line the word reader does not read."""
    words = command_words(segment) or []
    options, _ = getopt_words([word.written for word in words], _WRAPPER_VALUE_OPTIONS["xargs"],
                              _WRAPPER_OPTIONAL_VALUES["xargs"])
    # A fused value is filled in when its word is: find hands such a word on whole.
    if any(option.name in ("-I", "-i", "--replace") and option.at >= 0
           and any(word.filled_in(*placeholders) for word in (words[option.at].after(option.start), words[option.at]))
           for option in options):
        return ANY_PLACEHOLDER
    return _xargs_replace(options)


def _xargs_replace(options: list[Option]) -> str:
    """The string ``xargs`` replaces in its command's words with each line
    it reads (``-I R``, ``-iR``, ``--replace=R``; ``{}`` for a bare ``-i``
    or ``--replace``), or "" when it replaces none."""
    replace = ""
    for option in options:
        if option.name == "-I":
            replace = option.value or ""
        elif option.name in ("-i", "--replace"):
            replace = option.value or "{}"
    return replace


def _shell_string(segment: str, shell: str, placeholders: tuple[str, ...] = ()) -> Unwrapped:
    """A shell's ``-c`` string, the one ``handed_strings`` gives: the first
    operand of the words the line hands the shell (``shell``) when one of
    its options is ``-c``, its redirections left out (``bash -c >f 'cmd'``
    runs ``cmd``), never below "ask" for a shell of
    ``_UNREAD_SHELLS``, for a shell started interactive (it reads its own
    files first, and in POSIX mode the file ``ENV`` names), and for a
    string the outer shell or a program that hands the segment on fills in
    (``ShellWord.filled_in``). A shell with no string or a script file is
    not unwrapped."""
    handed = handed_strings(segment, shell)
    if not handed:
        return Unwrapped("none", segment)
    interactive = _shell_options(command_words(segment) or [], placeholders).interactive
    return Unwrapped("string", handed[0].written,
                     asks=shell in _UNREAD_SHELLS or interactive or handed[0].filled_in(*placeholders),
                     posix=shell in _POSIX_SHELLS)


def mapfile_callback(words: list[str]) -> str | None:
    """The callback ``mapfile`` or ``readarray`` keeps (``-C``), from the
    words it is handed, as bash's getopt reads them (``-tC cmd``, ``-Ccmd``,
    ``-c 1 -C cmd``); None when it keeps none."""
    options, _ = getopt_words(words, _MAPFILE_VALUE_OPTIONS)
    kept = [option.value for option in options if option.name == "-C"]
    return kept[-1] if kept and kept[-1] else None


def coproc_command(segment: str, rest: list[str], idx: int) -> str:
    """The command a ``coproc`` runs, verbatim: past ``coproc`` and its NAME,
    which bash reads only before a compound command (``coproc NAME { cmd;
    }``); before a simple command the first word is the command."""
    def opens(word: str) -> bool:
        return word in _COMPOUND_OPENERS or word.startswith("(")
    named = len(rest) >= 2 and not opens(rest[0]) and opens(rest[1])
    return _drop_leading_tokens(segment, idx + (2 if named else 1))


def _paren_ends(text: str, start: int) -> dict[int, int]:
    """For each ``(`` from ``start`` on, the index of the ``)`` that closes
    it, quotes and escapes read, in one pass; a paren the text never closes
    is left out."""
    ends: dict[int, int] = {}
    opened: list[int] = []
    i, n = start, len(text)
    in_single = in_double = False
    while i < n:
        ch = text[i]
        if ch == "\\" and not in_single:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double and ch == "(":
            opened.append(i)
        elif not in_single and not in_double and ch == ")" and opened:
            ends[opened.pop()] = i
            if not opened and start in ends:
                break
        i += 1
    return ends


def _paren_end(text: str, start: int) -> int:
    """The index of the ``)`` that closes the ``(`` at ``start``, quotes and
    escapes read; -1 when the text holds none."""
    return _paren_ends(text, start).get(start, -1)


def _past_opening_parens(text: str, i: int) -> int:
    """The index in ``text`` past the subshell parens that open it at ``i``,
    each read once: at the two parens of an arithmetic command when one opens
    among them. The parens are mapped only where two open together."""
    ends: dict[int, int] | None = None
    n = len(text)
    while i < n and text[i] == "(":
        if text[i + 1:i + 2] == "(" and ends is None:
            ends = _paren_ends(text, i)
        end = ends.get(i + 1, -1) if ends is not None else -1
        if text[i + 1:i + 2] == "(" and end >= 0 and text[end + 1:end + 2] == ")":
            return i
        i += 1
        while i < n and text[i].isspace():
            i += 1
    return i


# One check asks this of a segment several times (its structure, its count,
# its redirections): a text is read once.
@functools.lru_cache(maxsize=32)
def is_arithmetic(text: str) -> bool:
    """``text`` opens an arithmetic command, as bash reads two opening
    parens: the paren that closes the second one is followed at once by
    another (``((x+1))``); else they are a subshell inside a subshell
    (``((cmd) )``), whose commands run."""
    text = text.lstrip()
    if not text.startswith("(("):
        return False
    end = _paren_end(text, 1)
    return end >= 0 and text[end + 1:end + 2] == ")"


def redirections_of_a_test(text: str) -> str:
    """The text after a ``[[ … ]]`` or ``(( … ))`` test's end (its
    redirections), "" when the text holds no end: inside the test ``<`` and
    ``>`` compare. ``[[`` ends at its first unquoted word ``]]``, ``((`` where
    its parentheses close."""
    text = text.lstrip()
    if text.startswith("(("):
        end = _paren_end(text, 0)
        return "" if end < 0 else text[end + 1:]
    if not text.startswith("[["):
        return text
    i, n, start = 2, len(text), 2
    in_single = in_double = False
    while i <= n:
        ch = text[i] if i < n else " "
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double and (ch.isspace() or ch in "<>|&;()"):
            if text[start:i] == "]]":
                return text[i:]
            start = i + 1
        elif not in_single and (text.startswith("$(", i) or ch == "`"):
            i = (subst_end(text, i) if ch == "$" else backtick_end(text, i))[0]
            continue
        i += 1
    return ""


def shell_stdin_commands(segment: str) -> list[str] | None:
    """The commands a here-string on standard input hands a shell that reads
    its commands there (``bash <<< 'cmd'``, ``bash -s a <<< 'cmd'``): [] when
    the shell runs a ``-c`` string or a script instead, or no here-string
    feeds it; None when its options are not read with certainty."""
    reading = segment_reading(segment)
    if reading is None:
        return None
    here: str | None = None
    for redirection in reading.redirections:
        descriptor = redirection.descriptor
        if (redirection.operator == "<<<" and (descriptor == "" or descriptor.isdigit() and int(descriptor) == 0)
                and redirection.word is not None):
            here = redirection.word.written
    if here is None:
        return []
    handed = command_words(segment)
    if handed is None:
        return None
    args = [word.written for word in handed]
    if _extract_command_name(segment) in _SOURCES:
        # ``source`` and ``.`` read the file they name: standard input is the here-string.
        operands = args[1:] if args[:1] == ["--"] else args
        return [here] if operands[:1] and operands[0] in _STANDARD_INPUT else []
    j = 0
    while j < len(args):
        arg = args[j]
        j += 1
        if arg in ("--", "-"):
            break
        if arg.startswith("--"):
            if arg in _SHELL_VALUE_LONG:
                j += 1
            elif arg not in _SHELL_FLAG_LONG:
                return None
            continue
        if arg[:1] not in "-+" or len(arg) == 1:
            j -= 1
            break
        letters = arg[1:]
        if not letters.isalpha():
            return None
        if "c" in letters and arg[0] == "-":
            return []
        if "s" in letters and arg[0] == "-":
            return [here]
        if any(letter in _SHELL_VALUE_LETTERS for letter in letters[:-1]):
            return None
        if letters[-1] in _SHELL_VALUE_LETTERS:
            j += 1
    return [here] if j >= len(args) else []


def trap_command(words: list[str]) -> str | None:
    """The command ``trap`` keeps, from the words it is handed
    (``trap_operand``)."""
    at = trap_operand(words)
    return words[at] if at is not None else None


def trap_operand(words: list[str]) -> int | None:
    """The index of the command ``trap`` keeps among the words it is handed,
    as bash reads them: none after ``-p`` or ``-l`` (it shows), and of the
    operands after ``--`` the first, when two or more follow and it is no
    reset (``-``), no ignore (empty) and no number (every operand is then a
    signal)."""
    at = 1 if words[:1] == ["--"] else 0
    if not at and words[:1] and words[0].startswith("-") and words[0] != "-":
        return None
    rest = words[at:]
    if len(rest) < 2 or rest[0] in ("-", "") or rest[0].isdigit():
        return None
    return at


def _unquoted_trailing_paren(s: str) -> bool:
    """``s`` ends with a ``)`` that is outside quotes and not backslash-escaped
    (``make )`` yes; ``echo ")"`` / ``echo \\)`` no)."""
    in_s = in_d = False
    last_unquoted = False
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if c == "\\" and not in_s and i + 1 < n:
            i += 2
            last_unquoted = False
            continue
        if c == "'" and not in_d:
            in_s = not in_s
        elif c == '"' and not in_s:
            in_d = not in_d
        last_unquoted = c == ")" and not in_s and not in_d
        i += 1
    return last_unquoted


def _before_closing_parens(text: str) -> str:
    """``text`` before the run of unquoted ``)`` that ends it, the run read
    once; an escaped paren or blank is the last word's and stays."""
    end = len(text)
    while end and (text[end - 1] == ")" or text[end - 1].isspace()):
        end -= 1
    if (end - len(text[:end].rstrip("\\"))) % 2:
        end += 1
        while text[end:end + 1].isspace():
            end += 1
    return bash_end(text[:end])


# A function's head at the start of a segment (``name()``, ``name ()``,
# ``function name``, ``function name()``): the body's first command follows
# it (``f() { cat x`` reads as ``{ cat x``, then ``cat x``).
_FUNCTION_HEAD = re.compile(
    r"\s*(?:function\s+(?P<keyword>[^\s(){}<>;&|'\"`$\\]+)(?:\s*\(\s*\))?"
    r"|(?P<name>[^\s(){}<>;&|'\"`$\\=]+)\s*\(\s*\))\s*")


def _strip_shell_structure(segment: str, glued_negation: bool = False) -> str:
    """Peel the shell STRUCTURE off a segment so the command it wraps is what
    gets classified: subshell parens (``( cd a``, ``make )``, ``(cd a``),
    leading keywords that take a command (``do rm x``, ``then cat f``,
    ``if ! grep …`` — repeated until stable), ``case`` labels (``a) cat
    f``) and a function's head (``f() { cat x``: its body is classified
    where it stands). With ``glued_negation`` a ``!`` glued to a paren
    comes off too (bash runs the subshell, where with ``extglob`` on the
    text is a pattern), and so does a ``time`` with its ``-p`` and ``--``,
    after which bash takes the ``!`` as the reserved word. Returns "" when the segment was nothing but structure
    (``do``, ``then``, ``(``, ``f() {``). ``((…))`` arithmetic is returned
    whole (structural, nothing runs; the caller handles it). A ``$(…)``
    never reaches here — the caller lifted it into a placeholder token
    first."""
    return _peel_structure(segment, glued_negation)[0]


def _ends_in_its_own_paren(text: str, pos: int) -> bool:
    """The word at ``pos`` in ``text`` ends in a closing paren outside quotes
    and escapes: a case label's, or a subshell's. A paren that a quote or a
    backslash holds is a letter of the word, which is then a command's name."""
    return _unquoted_trailing_paren(text[pos:_past_tokens(text, pos, 1)].rstrip())


def _redirected_word(text: str, pos: int) -> bool:
    """The word at ``pos`` is glued to closing parens and a redirection's
    operator follows them: a command in parentheses, not a case label, if
    nothing else follows (``_before_redirected_closing_parens``)."""
    past = _past_tokens(text, pos, 1)
    word = text[pos:past].rstrip()
    stem = word.rstrip(")")
    rest = past
    while rest < len(text) and (text[rest] == ")" or text[rest].isspace()):
        rest += 1
    return bool(stem) and stem != word and _REDIRECTION_WORD.match(text, rest) is not None


def _before_redirected_closing_parens(text: str, pos: int, after: list[_RedirectionsAfter]) -> str:
    """``text`` with blanks for the run of closing parens that ends the
    command at ``pos``, when at least one redirection and nothing else
    follows the run (``cat a) 2>&1`` as ``cat a  2>&1``, ``bash) <<< x`` as
    ``bash  <<< x``): the parens close subshells opened before ``pos``, and
    bash applies their redirections to the command. A substitution's paren
    and a group's are their own. '' for any other text. One pass: the text
    is scanned once and its words after the run are split once (``after``
    keeps them for the text), every paren of the run comes off at once, and
    each index of the text stays where it was."""
    closers = [c for c, at in _subshell_parens(text).items() if c >= pos and at < pos]
    if not closers:
        return ""
    end = closers[-1] + 1
    if _REDIRECTION_WORD.match(text[end:].lstrip()) is None:
        return ""
    if not after or after[0].text is not text:
        after[:] = [_RedirectionsAfter(text)]
    if not after[0].after(end):
        return ""
    # Parens apart by blanks alone are one run: only what stands between two
    # parens is asked of the words after them.
    first = len(closers) - 1
    while first and (not text[closers[first - 1] + 1:closers[first]].strip()
                     or after[0].after(closers[first - 1] + 1)):
        first -= 1
    letters = list(text)
    for c in closers[first:]:
        letters[c] = " "
    return "".join(letters)


def _peel_structure(segment: str, glued_negation: bool = False) -> tuple[str, int]:
    """``_strip_shell_structure``, and where the text it answers starts in
    the stripped segment."""
    text = segment.strip()
    # The peel walks ``text`` by position: what comes off its front is never
    # copied. The words of the text left are the words read before, less what
    # came off, and its end is the same end: a run of keywords, labels, parens
    # and function heads is read once.
    pos, n = 0, len(text)
    # Where ``text`` starts in the stripped segment: the closing parens'
    # trim takes the text from ``pos`` on.
    base = 0
    known: tuple[int, list[str] | None, int, int, bool] | None = None
    # What follows each word glued to closing parens, read once for the text.
    after: list[_RedirectionsAfter] = []
    while pos < n:
        if text.startswith("((", pos) and is_arithmetic(text[pos:]):
            return text[pos:], base + pos
        if known is not None and known[0] == pos:
            _, tokens, at, cut, closes = known
        else:
            rest = text[pos:]
            try:
                tokens = shlex.split(rest)
            except ValueError:
                tokens = None
            at = cut = 0
            closes = rest.endswith(")") and _unquoted_trailing_paren(rest)
        past = None
        if text.startswith("(", pos):
            past = _past_opening_parens(text, pos)
        elif glued_negation and text.startswith("!(", pos):
            past = pos + 1
        else:
            head = _FUNCTION_HEAD.match(text, pos)
            if head is not None:
                past = head.end()
        if past is not None:
            moved = None if tokens is None else _words_past(tokens, at, cut, text[pos:past])
            known = None if moved is None else (past, tokens, moved[0], moved[1], closes)
            pos = past
            continue
        # A leading keyword comes off before a trailing paren: the parens of
        # ``if (( n > 3 ))`` are an arithmetic test's own.
        if tokens is not None:
            if at == len(tokens):
                return "", base + pos
            if tokens[at][cut:] in _LEADING_KEYWORDS:
                pos = _past_tokens(text, pos, 1)
                known = (pos, tokens, at + 1, 0, closes)
                continue
            if glued_negation and not cut and tokens[at] == "time":
                taken = 1
                while at + taken < len(tokens) and tokens[at + taken] in ("-p", "--"):
                    taken += 1
                pos = _past_tokens(text, pos, taken)
                known = (pos, tokens, at + taken, 0, closes)
                continue
        if closes:
            base += pos
            text, pos, known = _before_closing_parens(text[pos:]), 0, None
            n = len(text)
            continue
        if tokens is None:
            return text[pos:], base + pos
        first = tokens[at][cut:]
        if _CASE_LABEL_RE.match(first) and _ends_in_its_own_paren(text, pos):
            parted = _before_redirected_closing_parens(text, pos, after) if _redirected_word(text, pos) else ""
            if parted:
                text, n, known = parted, len(parted), None
                continue
            pos = _past_tokens(text, pos, 1)
            known = (pos, tokens, at + 1, 0, closes)
            continue
        # One-line ``case $x in a) cmd ;; …``: the first label and its
        # command share the ``case`` segment — peel ``case WORD in LABEL)``.
        if (first == "case" and len(tokens) - at >= 4 and tokens[at + 2] == "in"
                and _CASE_LABEL_RE.match(tokens[at + 3])):
            pos = _past_tokens(text, pos, 4)
            known = (pos, tokens, at + 4, 0, closes)
            continue
        # A subshell's closing parens with its redirections after them: the
        # command inside is read without them, its redirections kept.
        if ")" in text[pos:]:
            text = _before_redirected_closing_parens(text, pos, after) or text
        break
    return text[pos:], base + pos


# A ``[[`` where a shell of ``_POSIX_SHELLS`` reads a command: a name it
# looks up like any other, written as a command word the check does not know.
_POSIX_TEST_WORD = "posix-test-word"
_BLANK = frozenset(" \t\n\r")


def posix_reading(segment: str) -> str:
    """``segment`` as a shell of ``_POSIX_SHELLS`` reads it, written as bash
    reads the same commands: two opening parens where its command starts,
    which bash reads as an arithmetic test (``((cmd))``), open two
    subshells; a ``[[`` there is a command of that name; and ``&>`` and
    ``&>>`` outside quotes end the command at the ``&`` (``echo a &> f cmd``
    runs ``echo a`` in the background, then ``cmd`` with its output in f).
    The command starts past the structure ``_strip_shell_structure`` peels.
    The stripped segment when none of the three stands in it."""
    text = _split_background_writes(segment.strip())
    body, at = _peel_structure(text)
    if body.startswith("((") and text.startswith("((", at):
        return text[:at] + "( ( " + text[at + 2:]
    if body.startswith("[[") and text.startswith("[[", at) and text[at + 2:at + 3] in ("", *_BLANK):
        return text[:at] + _POSIX_TEST_WORD + text[at + 2:]
    return text


def _split_background_writes(text: str) -> str:
    """``text`` with a blank after the ``&`` of each ``&>`` and ``&>>``
    outside quotes and escapes: no ``&&``, ``|&``, ``>&`` or ``<&``."""
    if "&>" not in text:
        return text
    out: list[str] = []
    i, n = 0, len(text)
    in_single = in_double = False
    while i < n:
        c = text[i]
        if c == "\\" and not in_single:
            out.append(text[i:i + 2])
            i += 2
            continue
        if c == "'" and not in_double:
            in_single = not in_single
        elif c == '"' and not in_single:
            in_double = not in_double
        elif (c == "&" and not in_single and not in_double and text[i + 1:i + 2] == ">"
              and text[i - 1:i] not in ("&", "|", ">", "<")):
            out.append("& ")
            i += 1
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _words_past(tokens: list[str], at: int, cut: int, dropped: str) -> tuple[int, int] | None:
    """Where shlex's words of a text stand (the word, the letters already off
    it) once ``dropped`` comes off its front; None when ``dropped`` holds a
    quote or an escape, or does not match the words letter for letter."""
    for c in dropped:
        if c.isspace():
            if cut:
                return None
            continue
        if c in "'\"\\`$" or at >= len(tokens) or tokens[at][cut:cut + 1] != c:
            return None
        cut += 1
        if cut == len(tokens[at]):
            at, cut = at + 1, 0
    return at, cut


def _is_command_less(segment: str) -> bool:
    """The segment runs NO command word: only ``KEY=value`` assignments and/or
    redirects (``F=/x``, ``x=1 y=2``, ``F=x > out``, ``> out``). Such a segment
    is shell structure like ``export F=/x`` — not an unparseable command."""
    reading = segment_reading(segment)
    if reading is None or not (reading.words or reading.redirections):
        return False
    for word in reading.words:
        t = word.written
        if "=" not in t or t.startswith("-"):
            return False
        if not t[:t.index("=")].isidentifier():
            return False
    return True


# find's words, across GNU find, BSD find and bfs (the find of a Claude Code
# session, which takes a folder anywhere in the command). Every other word that
# is no operator and does not start with "-" is a folder find searches.
_FIND_OPERATORS = frozenset({"(", ")", "!", ",", "--"})
_FIND_FOLDER_OPTION = "-f"
_FIND_NO_VALUE = frozenset({
    "-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x",
    "-a", "-and", "-o", "-or", "-not", "-exclude",
    "-acl", "-capable", "-color", "-nocolor", "-daystart", "-delete", "-rm", "-empty",
    "-executable", "-readable", "-writable", "-false", "-true", "-follow", "-hidden",
    "-nohidden", "-ignore_readdir_race", "-noignore_readdir_race", "-ls", "-mount",
    "-noerror", "-nogroup", "-nouser", "-noleaf", "-print", "-print0", "-printx",
    "-prune", "-quit", "-sparse", "-status", "-unique", "-warn", "-nowarn", "-xattr",
    "-xdev", "-help", "--help", "-version", "--version",
})
_FIND_ONE_VALUE = frozenset({
    "-D", "-S",
    "-amin", "-Bmin", "-cmin", "-mmin", "-atime", "-Btime", "-ctime", "-mtime",
    "-anewer", "-Bnewer", "-cnewer", "-mnewer", "-newer",
    "-asince", "-Bsince", "-csince", "-msince", "-since",
    "-context", "-files0-from", "-flags", "-fstype", "-gid", "-uid", "-group", "-user",
    "-ilname", "-iname", "-ipath", "-iregex", "-iwholename", "-inum", "-links", "-lname",
    "-name", "-path", "-wholename", "-perm", "-regex", "-regextype", "-samefile", "-size",
    "-type", "-xtype", "-used", "-xattrname", "-limit", "-maxdepth", "-mindepth",
    "-fls", "-fprint", "-fprint0", "-printf",
})
_FIND_ONE_VALUE_PATTERN = re.compile(r"-newer[aBcmt][aBcmt]")
_FIND_TWO_VALUES = frozenset({"-fprintf"})
# The optimisation level and the thread count, each one word.
_FIND_WORD_PATTERN = re.compile(r"-O(\d+|fast)|-j\d+")
# A number that may follow -depth and -exit.
_FIND_OPTIONAL_NUMBER = frozenset({"-depth", "-exit"})
_NUMBER = re.compile(r"[-+]?\d+")
# find's own delete: -rm is the same action in bfs.
_FIND_DELETE = frozenset({"-delete", "-rm"})
_FIND_EXEC_FLAGS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})


class FindWords(NamedTuple):
    """find's words, read once: each clause's words and where they stand
    among the words handed to find (``spans``)."""
    folders: list[str]
    clauses: list[list[str]]
    deletes: bool
    spans: tuple[tuple[int, ...], ...] = ()


def _find_words(args: list[str]) -> FindWords:
    """find's words past its name: every folder it searches, wherever it
    stands (before its tests, after a leading option or ``--``, after a test,
    the value of ``-f``); each ``-exec``, ``-execdir``, ``-ok`` or ``-okdir``
    clause, up to the ``;`` that ends it or a ``+`` right after ``{}``; and
    whether find deletes by itself (``-delete``, ``-rm``). A test's value is
    neither a folder, a clause nor a delete. After a word the table does not
    know, the next word is a folder, and so is ``.``."""
    folders: list[str] = []
    clauses: list[list[str]] = []
    spans: list[tuple[int, ...]] = []
    deletes = unknown = False
    i = 0
    while i < len(args):
        word = args[i]
        i += 1
        if word in _FIND_DELETE:
            deletes = True
        elif word in _FIND_OPERATORS or word in _FIND_NO_VALUE or _FIND_WORD_PATTERN.fullmatch(word):
            continue
        elif word in _FIND_EXEC_FLAGS:
            clause: list[str] = []
            start = i
            while i < len(args) and args[i] != ";" and not (args[i] == "+" and clause[-1:] == ["{}"]):
                clause.append(args[i])
                i += 1
            spans.append(tuple(range(start, i)))
            i += 1
            clauses.append(clause)
        elif not word.startswith("-"):
            folders.append(word)
        elif word == _FIND_FOLDER_OPTION:
            folders.extend(args[i:i + 1])
            i += 1
        elif word in _FIND_ONE_VALUE or _FIND_ONE_VALUE_PATTERN.fullmatch(word):
            i += 1
        elif word in _FIND_TWO_VALUES:
            i += 2
        elif word in _FIND_OPTIONAL_NUMBER:
            if i < len(args) and _NUMBER.fullmatch(args[i]):
                i += 1
        else:
            unknown = True
    if unknown:
        folders.append(".")
    return FindWords(folders, clauses, deletes, tuple(spans))


def _find_segment_words(segment: str) -> FindWords:
    """``_find_words`` of a segment that runs find: the words it hands find
    (``command_words``)."""
    words = command_words(segment)
    if words is None:
        return FindWords([], [], False)
    return _find_words([word.written for word in words])


def _find_has_delete(segment: str) -> bool:
    return _find_segment_words(segment).deletes


def _find_clauses(segment: str) -> list[list[ShellWord]]:
    """Each ``-exec``, ``-execdir``, ``-ok`` or ``-okdir`` clause of the find
    ``segment`` runs, its words as the shell hands them (``_find_words``)."""
    words = command_words(segment)
    if words is None:
        return []
    return [[words[i] for i in span] for span in _find_words([word.written for word in words]).spans]


def find_filled_words(segment: str) -> list[str]:
    """The words of the find ``segment``'s clauses the outer shell fills in
    (``ShellWord.filled_in``), as written: find hands them on as text, and a
    second evaluation reads them filled in (``filled_word``)."""
    return list(dict.fromkeys(word.written for clause in _find_clauses(segment) for word in clause
                              if word.filled_in()))


def _find_exec_inners(segment: str, handed: str = "") -> list[str]:
    """For ``find … -exec CMD … ;|+``, every clause's inner ``CMD …`` string,
    in order: a line may run several, and each carries its own tier. With
    ``handed``, each ``{}`` stands as that word (the file find hands the
    command) instead of being left out. Each word is quoted as text: a word
    the outer shell fills in is carried beside as a placeholder
    (``find_filled_words``)."""
    inners: list[str] = []
    for clause in _find_clauses(segment):
        cut = [shlex.quote(handed) if word.written == "{}" else shlex.quote(word.written)
               for word in clause if word.written != "{}" or handed]
        if cut:
            inners.append(" ".join(cut))
    return inners

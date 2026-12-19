"""git commands that only read, for the gate's read-only profiles.

``git`` is edit tier in the shell classifier as a family (``path_shell``): a
push, a commit or a checkout changes things. Two of the gate's stages need
some of it anyway. A check's judge reads a repository's state (status, diff,
log, …: ``git_read_refusal``), and Plan runs git's version check alone
(``is_git_version``). The command is read token by token: a repository's
config or a flag can make a reading subcommand run a program (a pager, a diff
or text conversion driver) or write a file, and ``branch``, ``remote``,
``tag``, ``stash`` and ``worktree`` change things in most of their forms. A
judge's git shows what the repository holds, never what a program the
repository names would print: ``diff``, ``show``, ``log`` and ``blame`` run
only with ``--no-textconv``, ``diff`` also with ``--no-ext-diff``, and no
form that shows a signature, a format the repository's settings name or a
submodule's own diff runs.
"""

from __future__ import annotations

import re
import shlex

_GIT = "git"
_GLOBAL_WITH_VALUE = frozenset({"-C", "--git-dir", "--work-tree"})
_READ_SUBCOMMANDS = frozenset({
    "status", "diff", "log", "show", "blame", "rev-parse", "ls-files", "ls-tree",
    "describe", "shortlog", "grep", "cat-file",
})
# The forms of these that only list ("" is the subcommand alone).
_LISTING_FORMS = {
    "branch": frozenset({"", "-a", "-r", "-v", "-vv", "--all", "--remotes", "--list", "-l",
                         "--show-current", "--verbose", "--no-color"}),
    "remote": frozenset({"", "-v", "--verbose"}),
    "stash": frozenset({"list"}),
    "tag": frozenset({"-l", "--list"}),
    "worktree": frozenset({"list"}),
}
# Long options of the reading subcommands that write a file, run a program or
# read outside the repository. git accepts an unambiguous abbreviation of a
# long option (``--open`` is ``--open-files-in-pager``, ``--textc`` is
# ``--textconv``), so a name is compared by prefix both ways.
_UNSAFE_LONG = ("--output", "--open-files-in-pager", "--ext-diff", "--textconv",
                "--filters", "--no-index", "--exec")
# ``-O<pager>`` (grep) runs a program, and short options bundle
# (``-iO<pager>`` is ``-i -O<pager>``), so a single-dash token is read letter
# by letter for it; a token led by ``-c`` stays refused, as before.
_PAGER_SHORT = "O"
_LED_SHORT = "c"
_SHELL_JOINERS = frozenset("\n\r|;&<>`$")
# The reading subcommands a repository's attributes can hand to a program,
# and the flags that keep each from it.
_NEEDS_FLAGS = {
    "diff": ("--no-textconv", "--no-ext-diff"),
    "show": ("--no-textconv",),
    "log": ("--no-textconv",),
    "blame": ("--no-textconv",),
}
# A signature check runs the repository's signing program.
_SIGNATURE_FLAG = "--show-signature"
_SIGNATURE_LETTERS = "%G"
# A format's name that git does not build in is one the repository's settings
# may define (``pretty.<name>``), with a signature in it; git also takes a
# prefix of a name, so only a whole built-in name, a format of its own
# (``format:``, ``tformat:``) or a string with a placeholder is read.
_FORMAT_OPTIONS = ("--format", "--pretty")
_BUILT_IN_FORMATS = frozenset({"oneline", "short", "medium", "full", "fuller", "reference", "email",
                               "mboxrd", "raw"})
_OWN_FORMATS = ("format:", "tformat:")
# A submodule's diff runs the submodule's own git, without the judge's flags.
_SUBMODULE_OPTION = "--submodule"
_SUBMODULE_DIFF = "diff"
#: The judge's refusal of a reading git command without its flags.
FLAGS_SENTENCE = "Run git diff, git show, git log and git blame with --no-textconv. Add --no-ext-diff to git diff."
#: The judge's refusal of a format the repository's settings may name, or a
#: submodule's own diff.
FORMAT_SENTENCE = ("Name a log format by one of git's own names, or write format: with your own letters. "
                   "Leave out --submodule=diff.")
#: The judge's refusal of anything that is not a read.
JUDGE_REFUSAL = "a judge reads, it does not write — report the finding instead"
_VERSION_RE = re.compile(r"[ \t]*git[ \t]+(?:--version|version)[ \t]*")


def is_git_version(command: str) -> bool:
    """Whether ``command`` is git's version check and nothing else."""
    return bool(command) and _VERSION_RE.fullmatch(command) is not None


def git_read_refusal(command: str) -> str:
    """Why a judge may not run ``command``: "" when it is one git invocation
    that only reads and shows what the repository holds; ``FLAGS_SENTENCE``
    for a reading subcommand without its flags; ``JUDGE_REFUSAL`` for any
    other command."""
    if not command or any(ch in _SHELL_JOINERS for ch in command):
        return JUDGE_REFUSAL
    try:
        tokens = shlex.split(command)
    except ValueError:
        return JUDGE_REFUSAL
    if not tokens or tokens[0] != _GIT:
        return JUDGE_REFUSAL
    i = 1
    while i < len(tokens) and tokens[i].startswith("-"):
        flag = tokens[i]
        if flag in _GLOBAL_WITH_VALUE and i + 1 < len(tokens):
            i += 2
        elif flag == "--no-pager" or flag.split("=", 1)[0] in ("--git-dir", "--work-tree"):
            i += 1
        else:
            return JUDGE_REFUSAL
    if i >= len(tokens):
        return JUDGE_REFUSAL
    sub, rest = tokens[i], tokens[i + 1:]
    if sub in _LISTING_FORMS:
        forms = _LISTING_FORMS[sub]
        listing = all(tok in forms for tok in rest) if rest else "" in forms
        return "" if listing else JUDGE_REFUSAL
    if sub not in _READ_SUBCOMMANDS or any(_unsafe_option(tok) for tok in rest):
        return JUDGE_REFUSAL
    if any(_names_a_program(tok) for tok in rest):
        return FORMAT_SENTENCE
    if any(tok.startswith(_SIGNATURE_FLAG) or _SIGNATURE_LETTERS in tok for tok in rest):
        return JUDGE_REFUSAL
    options = rest[:rest.index("--")] if "--" in rest else rest
    if not all(flag in options for flag in _NEEDS_FLAGS.get(sub, ())):
        return FLAGS_SENTENCE
    return ""


def _names_a_program(token: str) -> bool:
    """Whether ``token`` asks for a format that the repository's settings
    may name, or for a submodule's own diff: both start what the judge's
    flags keep a plain read from. An option's name is compared by prefix,
    as git takes it."""
    if not token.startswith("--") or "=" not in token:
        return False
    name, value = token.split("=", 1)
    if len(name) > 2 and any(option.startswith(name) for option in _FORMAT_OPTIONS):
        # An empty format prints no header, and names nothing.
        return bool(value) and not (value.lower() in _BUILT_IN_FORMATS or value.startswith(_OWN_FORMATS)
                                    or "%" in value)
    return len(name) > 2 and _SUBMODULE_OPTION.startswith(name) and value == _SUBMODULE_DIFF


def _unsafe_option(token: str) -> bool:
    """Whether ``token`` names an option that writes a file, runs a program
    or reads outside the repository. A bare ``--`` is no option; the tokens
    after it are still read (a path that looks like an option is refused,
    the safe side)."""
    if token == "--":
        return False
    if token.startswith("--"):
        name = token.split("=", 1)[0]
        return any(u.startswith(name) or name.startswith(u) for u in _UNSAFE_LONG)
    if token.startswith("-") and len(token) > 1:
        return token[1] == _LED_SHORT or _PAGER_SHORT in token[1:]
    return False

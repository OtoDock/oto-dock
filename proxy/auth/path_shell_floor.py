"""The command floor: what every session is refused whatever its role, an admin on an
admin agent included. The catastrophe patterns, the host-state patterns and where they
ask instead, the two writes that end the host, the NUL byte, the ``otodock`` command's
API key verbs (Bash and PowerShell), and the pseudo-paths no gate checks."""

import posixpath
import re
import shlex

from auth import roles
from auth.path_policy import PathDecision, SecurityContext
from auth.path_shell_remote import local_view
from auth.path_shell_subst import fixed_part, has_placeholder
from auth.path_shell_words import (
    RM_SPELLED_APART,
    RootDelete,
    has_shell_quoting,
    root_delete_by_words,
    words_view,
)

# ---------------------------------------------------------------------------
# The command floor: the catastrophe patterns refuse for every role on every
# host (an admin on an admin agent included); the host-state patterns refuse
# where the command runs on a host that does not let them ask
# (``_host_state_asks``, ``_floor_denial``).
# ---------------------------------------------------------------------------

# The two writes that end the machine or the satellite running the session:
# the kernel's SysRq trigger and the system power state (``_ends_the_host``).
_ENDS_THE_HOST_REASON = "Write to /proc/sysrq-trigger or /sys/power/state blocked"


# A /proc path that is one of the session's own descriptors (``tee
# /proc/self/fd/2``), the same object as /dev/fd/N: not host state.
_PROC_FD_RE = re.compile(r"^/proc/(?:self|thread-self|\d+)/fd/\d+$")


def _normalised(path: str) -> str:
    """A write target as the kernel resolves its spelling: quotes and
    backslash escapes dropped, repeated slashes and `.` and `..` components
    folded (lexically; a link on the way is not followed)."""
    p = path.replace("'", "").replace('"', "").replace("\\", "")
    if not p.startswith("/"):
        return p
    return posixpath.normpath("/" + p.lstrip("/"))


def _ends_the_host(path: str) -> bool:
    """``path`` names the SysRq trigger (``/proc/sysrq-trigger``, or the
    bare name after a ``cd /proc``) or the power state (``/sys/power/state``),
    either also through a ``/proc/<pid>/root``."""
    p = _normalised(path)
    if p in ("/proc/sysrq-trigger", "sysrq-trigger", "/sys/power/state"):
        return True
    return p.startswith("/proc/") and p.endswith(("/root/proc/sysrq-trigger",
                                                 "/root/sys/power/state"))


def _host_state_path(path: str) -> bool:
    """``path`` is under /proc or /sys, a descriptor of the session's own
    excepted."""
    p = _normalised(path)
    under = p in ("/proc", "/sys") or p.startswith(("/proc/", "/sys/"))
    return under and not _PROC_FD_RE.match(p)


# A ``sysctl`` that sets a value writes the kernel's settings under
# /proc/sys (``path_shell_paths._sysctl_paths``): refused with this sentence
# where the floor refuses host state.
_SYSCTL_REASON = "sysctl changes the computer's own settings, which this session may not change."


def _host_state_write_floor(paths, *, asks: bool,
                            command: str = "") -> tuple[PathDecision | None, bool]:
    """The floor on a segment's parsed write targets (its write paths and
    redirect targets), each on its normalised path, which reaches what the
    raw patterns cannot see (a quoted path, a `..`, a ``>&`` target): a write
    to the SysRq trigger or the power state is refused everywhere; another
    write under /proc or /sys is refused where the host-state patterns
    refuse (``command`` ``sysctl`` names the computer's settings) and makes
    the call destructive where they ask. Returns (the denial or None,
    destructive)."""
    destructive = False
    for rp in paths:
        if has_placeholder(rp):
            rp = fixed_part(rp)
        if not rp or _is_pseudo_path(rp):
            continue
        if _ends_the_host(rp):
            return PathDecision(False, f"Bash denied: {_ENDS_THE_HOST_REASON}"), False
        if _host_state_path(rp):
            if not asks:
                root = "/proc" if _normalised(rp).startswith("/proc") else "/sys"
                reason = _SYSCTL_REASON if command == "sysctl" else f"Write to {root} blocked"
                return PathDecision(False, f"Bash denied: {reason}"), False
            destructive = True
    return None, destructive


class _TargetWrite:
    """A write to the SysRq trigger or the power state in the raw text, read
    the way the other floor patterns read it (heredoc data, quoted text): a
    redirection into it (``>``, ``>>``, ``>|``, ``>&``, ``&>``, a numbered
    stream), a ``tee`` or ``dd of=`` onto it, or the last operand of a copy;
    each candidate word is judged on its normalised path. A path assembled at
    run time (a variable, a glob, a substitution's output) or an interpreter's
    own write is not in the text and not seen. Each context is one linear
    pass with bounded words: the gate runs on the event loop."""

    _WORD = r"[^\s<>;&|()`]{1,1024}"
    _REDIRECT = re.compile(r">[>|&]?[ \t]*(" + _WORD + ")")
    _DD_OF = re.compile(r"\bof=(" + _WORD + ")")
    _OPERANDS = r"((?:[ \t]+[^\s<>;&|()`#][^\s<>;&|()`]{0,1023}){1,33})"
    _TEE = re.compile(r"\btee\b" + _OPERANDS)
    _COPY = re.compile(r"\b(?:cp|mv|install|ln|rsync)\b" + _OPERANDS)

    def search(self, text: str) -> bool | None:
        plain = text.replace("'", "").replace('"', "").replace("\\", "")
        if "sysrq-trigger" not in plain and "power" not in plain:
            return None
        for regex in (self._REDIRECT, self._DD_OF):
            if any(_ends_the_host(m.group(1)) for m in regex.finditer(text)):
                return True
        for m in self._TEE.finditer(text):
            if any(_ends_the_host(w) for w in m.group(1).split()):
                return True
        if any(_ends_the_host(m.group(1).split()[-1]) for m in self._COPY.finditer(text)):
            return True
        return None


_ROOT_DELETE_REASON = "Deleting the root, a whole home folder or a star pattern right under one is blocked"


# A floor entry: a compiled pattern, or a matcher with the same ``search``.
_Matcher = re.Pattern[str] | _TargetWrite | RootDelete


_CATASTROPHE_PATTERNS: list[tuple[_Matcher, str]] = [
    # Recursive delete at root or home: the recursive flag anywhere in the
    # flag run, short or long, with the force flag or without it, and the
    # root or the home (``~`` or its variable, or a glob right under them,
    # quoted or not) among the operands (``path_shell_words.RootDelete``).
    (RootDelete(), _ROOT_DELETE_REASON),

    # Fork bombs
    (re.compile(r":\(\)\s*\{.*\|.*\}"), "Fork bomb detected"),

    # Direct device writes
    (re.compile(r">\s*/dev/(?:sd[a-z]|nvme|vd[a-z]|xvd[a-z])"), "Direct device write blocked"),
    (re.compile(r"\bdd\b.*\bof\s*=\s*/dev/"), "dd to device blocked"),

    # A write to the SysRq trigger or the power state.
    (_TargetWrite(), _ENDS_THE_HOST_REASON),

    # Sensitive file reads. A `\b` before the leading slash needs a word
    # character before it, which a space or a quote is not.
    (re.compile(r"\bcat\b.*(?<![\w/])/etc/shadow\b"), "Reading /etc/shadow blocked"),
]


# The floor's patterns that judge the state of the host the command RUNS on
# (its /proc, its /sys, its kernel modules). They read a command's local view
# (``path_shell_remote.local_view``): the words an ``ssh`` sends to another
# host are that host's matter, and the remote command asks instead of being
# refused (``_classify_command``). On a paired machine with full filesystem
# access they ask too (``_host_state_asks``). Every catastrophe pattern
# refuses wherever the command runs.
_HOST_STATE_PATTERNS: list[tuple[_Matcher, str]] = [
    (re.compile(r">[|&]?\s*/proc/"), "Write to /proc blocked"),
    (re.compile(r">[|&]?\s*/sys/"), "Write to /sys blocked"),
    (re.compile(r"\b(insmod|modprobe|rmmod)\b"), "Kernel module operations blocked"),
]


# A NUL byte: no shell argument can carry one, so a command holding one is
# refused in every context (an undeclared tool's argument too).
_NUL = "\x00"


_NUL_REASON = "a command holding a NUL byte is refused"


# Every floor pattern, for the callers that judge text with no host (an
# undeclared tool's arguments: ``path_policy._unknown_tool_dangerous_scan``).
_DANGEROUS_PATTERNS: list[tuple[_Matcher, str]] = _CATASTROPHE_PATTERNS + _HOST_STATE_PATTERNS


def _host_state_asks(ctx: SecurityContext) -> bool:
    """The host-state patterns ask instead of refusing: on a paired machine
    whose pairing grants full filesystem access (paired for host management;
    its path gate admits every host path), for a role the admin tier admits
    there (``_classify_command``'s gate for docker, systemctl and ssh, so the
    ``ssh`` rule already held for exactly these roles). A compute machine's
    sandbox, a machine with home-only access and a lower role keep the
    refusal."""
    placement = ctx.placement
    return (not placement.isolates_with_bwrap and placement.allow_full_fs
            and roles.can_edit(ctx.role))


def _catastrophe_seen(text: str, *, words: bool) -> str | None:
    """The reason of the first catastrophe pattern ``text`` matches, read as
    written and, with ``words``, as the shell reads its words
    (``path_shell_words.words_view``: quotes removed, escapes and ``$'…'``
    decoded, brace groups expanded). A root delete's words are read whole
    too (``root_delete_by_words``), in the text and in its view, where a
    word that holds a special letter is quoted again and stays one word.
    The words are a second reading, never instead of the first."""
    for pattern, reason in _CATASTROPHE_PATTERNS:
        if pattern.search(text):
            return reason
    view = words_view(text) if words and has_shell_quoting(text) else None
    if view == text:
        view = None
    for reading in (text, view):
        if reading is not None and ("rm" in reading or RM_SPELLED_APART.search(reading)) \
                and root_delete_by_words(reading, command_line=words):
            return _ROOT_DELETE_REASON
    if view is not None:
        for pattern, reason in _CATASTROPHE_PATTERNS:
            if pattern.search(view):
                return reason
    return None


def _floor_denial(text: str, *, remote_host: bool = False,
                  host_asks: bool = False, words: bool = False) -> PathDecision | None:
    """The catastrophe floor on ``text``: every catastrophe pattern on the
    whole text (``words``: on its shell words too, for a text that is one
    command: a segment, never the raw command with its heredoc data) and,
    for a command this host runs, the host-state patterns on its local
    view. ``remote_host``: the text runs on another host; ``host_asks``:
    this host lets them ask (``_host_state_asks``). Either way the caller
    weighs a host-state match (``_host_state_seen``)."""
    reason = _catastrophe_seen(text, words=words)
    if reason is not None:
        return PathDecision(False, f"Bash denied: {reason}")
    if remote_host or host_asks:
        return None
    local = local_view(text)
    for pattern, reason in _HOST_STATE_PATTERNS:
        if pattern.search(local):
            return PathDecision(False, f"Bash denied: {reason}")
    return None


# The ``otodock`` command's verbs that use a person's API key
# (``satellite/terminal/otodock_api.py``). The key sits under the machine's own
# OtoDock folder, which a session's paths are refused; the command reads it
# itself, so the plain shapes of its verbs are refused in every session, an
# admin's included: the command, a wrapper or an interpreter in front of it,
# any letter case. A guard, never a boundary: a command built from a variable
# or handed to ``xargs``, and a session's own program, are not seen here.
_KEY_COMMAND_VERBS = frozenset({"login", "logout", "agents", "chat", "tasks", "files", "notify"})


_KEY_COMMAND_NAMES = frozenset({"otodock", "otodock.cmd", "otodock.py", "otodock_api.py",
                                "otodock_api"})


_KEY_VERBS_REFUSED = "the otodock command's API key verbs do not run in an agent's session"


_KEY_COMMAND_WORD = "otodock"


# What a shell drops from a word: Bash's quotes and backslash, PowerShell's
# quotes and backtick.
_BASH_QUOTING_RE = re.compile(r"['\"\\]")


_PS_QUOTING_RE = re.compile(r"['\"`]")


# The letters a PowerShell backtick turns into a control character, never
# into the letter itself.
_PS_ESCAPE_LETTERS = frozenset("0abefnrtuv")


def _names_a_key_verb(words: list[str]) -> bool:
    """A word that names the command with a key verb right after it,
    wherever it stands: ``env -u X otodock chat``, ``python3 otodock.py
    chat``, ``OTODOCK chat`` and ``python3 -m terminal.otodock_api chat``
    read as ``otodock chat``. A word names it by its base name, or by the
    last part of a dotted module name."""
    for i, word in enumerate(words[:-1]):
        name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
        if ((name in _KEY_COMMAND_NAMES or name.rsplit(".", 1)[-1] in _KEY_COMMAND_NAMES)
                and words[i + 1] in _KEY_COMMAND_VERBS):
            return True
    return False


def _key_command_refusal(segment: str) -> PathDecision | None:
    """``otodock chat ...`` and its kin in a session: a person's API key is
    not an agent's to use. Read as the shell reads the segment's words, so
    ``oto''dock`` and ``o\\todock`` are the command too; a segment that does
    not parse is left to the rest of the gate."""
    view = words_view(segment)
    text = _BASH_QUOTING_RE.sub("", segment) if view is None else view
    if _KEY_COMMAND_WORD not in text.lower():
        return None
    try:
        words = shlex.split(segment if view is None else view)
    except ValueError:
        return None
    if _names_a_key_verb(words):
        return PathDecision(False, f"Bash denied: {_KEY_VERBS_REFUSED}")
    return None


def _powershell_words(segment: str) -> list[str]:
    """A PowerShell segment's words as that shell reads them: quotes are
    dropped wherever they stand (``oto''dock`` is ``otodock``), a backtick
    gives the next character (a control character for an escape letter),
    and a blank ends a word only outside quotes."""
    words: list[str] = []
    word: list[str] = []
    started = False
    quote = ""
    i, n = 0, len(segment)
    while i < n:
        ch = segment[i]
        if ch == "`" and quote != "'" and i + 1 < n:
            i += 1
            started = True
            word.append("\x00" if segment[i] in _PS_ESCAPE_LETTERS else segment[i])
        elif quote:
            if ch == quote:
                quote = ""
            else:
                word.append(ch)
        elif ch in "'\"":
            quote = ch
            started = True
        elif ch.isspace():
            if started:
                words.append("".join(word))
                word, started = [], False
        else:
            started = True
            word.append(ch)
        i += 1
    if started:
        words.append("".join(word))
    return words


def _key_command_refusal_ps(segment: str) -> PathDecision | None:
    """``_key_command_refusal`` for a PowerShell segment."""
    if _KEY_COMMAND_WORD not in _PS_QUOTING_RE.sub("", segment).lower():
        return None
    if _names_a_key_verb(_powershell_words(segment)):
        return PathDecision(False, f"PowerShell denied: {_KEY_VERBS_REFUSED}")
    return None


def _host_state_seen(text: str) -> bool:
    """A host-state pattern in the part of ``text`` that runs on the host
    ``text`` itself runs on."""
    local = local_view(text)
    return any(pattern.search(local) for pattern, _ in _HOST_STATE_PATTERNS)


# Redirect targets that are not files: the null device and the standard
# streams (``/dev/fd/N`` is the same object as a numbered stream), and Bash's
# network pseudo-devices, which are sockets governed by the sandbox network
# namespace locally (the LAN is blackholed there, exactly as for curl) and by
# the operator's pairing decision on a satellite. None of them goes through
# the path gate (on a satellite the home band would deny ``< /dev/null``),
# and none is a catastrophe-floor matter.
_PSEUDO_PATHS = frozenset({"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr"})

# A stream's own name and nothing below it: a numbered stream, and a network
# name with one word for the host and one for the port (a variable's name
# too). A longer word, or a ``.`` or ``..`` in either place, is a path.
_STREAM_NAME = re.compile(r"/dev/fd/\d+|/dev/(?:tcp|udp)/(?!\.\.?/)[^/]+/(?!\.\.?$)[^/]+")


def _is_pseudo_path(rp: str) -> bool:
    return rp in _PSEUDO_PATHS or _STREAM_NAME.fullmatch(rp) is not None


# Devices whose read gives bytes and opens no file of anyone's: zeros and
# random bytes. A read of one, as an argument or through an input redirect,
# is a stream; a write to one is judged as a path.
_READ_DEVICES = frozenset({"/dev/zero", "/dev/urandom", "/dev/random"})


def _is_read_device(rp: str) -> bool:
    return rp in _READ_DEVICES

"""Shell command-execution gate: Bash, PowerShell, and WebFetch.

Classifies each command into a permission tier, extracts and RBAC-checks its
path arguments (cross-user / credential / agent-config backstops), and blocks
catastrophic forms outright. Driven by ``auth.path_policy.check_tool_access``;
the core data structures and path RBAC it builds on live in
``auth.path_policy``.
"""

import contextlib
import functools
import ipaddress
import re
import shlex
import urllib.parse
from collections.abc import Callable, Iterator

from auth import roles
from auth.path_policy import (
    _ALLOW,
    TIER_ADMIN,
    TIER_ASK,
    TIER_EDIT,
    TIER_EXTENDED,
    TIER_READ,
    PathDecision,
    SecurityContext,
    _check_path_arg,
    _check_remote_bash_path,
    _check_remote_protected_path,
)
from auth.path_shell_env import (
    command_reveals_session_token,
    reveals_session_token,
)
from auth.path_shell_floor import (
    _CATASTROPHE_PATTERNS as _CATASTROPHE_PATTERNS,
    _DANGEROUS_PATTERNS as _DANGEROUS_PATTERNS,
    _ENDS_THE_HOST_REASON as _ENDS_THE_HOST_REASON,
    _HOST_STATE_PATTERNS as _HOST_STATE_PATTERNS,
    _NUL as _NUL,
    _NUL_REASON as _NUL_REASON,
    _catastrophe_seen as _catastrophe_seen,
    _floor_denial,
    _host_state_asks as _host_state_asks,
    _host_state_seen,
    _host_state_write_floor,
    _is_pseudo_path,
    _is_read_device,
    _key_command_refusal as _key_command_refusal,
    _key_command_refusal_ps as _key_command_refusal_ps,
)
from auth.path_shell_hosts import SSH_COMMANDS, local_refusal, rsync_shell_commands
from auth.path_shell_paths import (
    _extract_input_redirects,
    _extract_path_args as _extract_path_args,
    _extract_redirect_targets as _extract_redirect_targets,
    unread_paths,
)
from auth.path_shell_powershell import (
    _POWERSHELL_DANGEROUS_PATTERNS as _POWERSHELL_DANGEROUS_PATTERNS,
    _check_powershell as _check_powershell,
)
from auth.path_shell_remote import remote_command
from auth.path_shell_segments import (
    _EVAL_CMDS,
    _KEEPS_A_COMMAND,
    _LEADING_KEYWORDS,
    _MAX_BASH_DEPTH,
    _POSIX_SHELLS,
    _SHELL_DASH_C,
    _SHELL_STRUCTURAL,
    _SOURCES,
    _TRAP,
    _UNWRAPPED_NAMES,
    _extract_command_name,
    _fills_in,
    _find_exec_inners,
    _find_has_delete,
    _is_command_less,
    _split_command_segments as _split_command_segments,
    _strip_shell_structure,
    _unwrap_segment,
    bash_end,
    find_filled_words,
    is_arithmetic,
    mapfile_callback,
    posix_reading,
    reads_a_value_again,
    redirections_of_a_test,
    sets_a_later_command,
    shell_stdin_commands,
    trap_command,
)
from auth.path_shell_subst import (
    PLACEHOLDER_PREFIX,
    has_placeholder,
    holds_a_quote_in_an_expansion,
    lift_substitutions,
)
from auth.path_shell_tiers import (
    _BASH_TIER_ADMIN,
    _BASH_TIER_EDIT,
    _BASH_TIER_EXTENDED,
    _BASH_TIER_READ,
    _TIER_ORDER as _TIER_ORDER,
    _asks_at_least,
    _is_destructive_command,
    _tier_at_least,
)
from auth.path_shell_words import (
    _MAX_COMMAND_WORDS,
    PROGRAM_COMMANDS,
    DefaultsTooDeep,
    brace_names,
    case_arm,
    command_words,
    defaults_view,
    ends_in_a_case_label,
    filled_word,
    holds_escaped_ansi_quote,
    holds_unread_redirection,
    identity_scope,
    program_effects,
    redirection_names,
    redirections_last,
    remote_operand as remote_operand,
    remote_shell_paths,
    rsync_reaches_host,
    rsync_words,
    segment_reading,
    segment_redirections,
)
from core.session.external_identity import is_external_ctx

# Hostnames always treated as private (no DNS resolution needed)
_PRIVATE_HOSTNAMES = {"localhost"}
_PRIVATE_SUFFIXES = (".local", ".internal")


# Combined lookup: command name -> tier string
_BASH_COMMAND_TIER: dict[str, str] = {}
for _cmd in _BASH_TIER_READ:
    _BASH_COMMAND_TIER[_cmd] = TIER_READ
for _cmd in _BASH_TIER_EDIT:
    _BASH_COMMAND_TIER[_cmd] = TIER_EDIT
for _cmd in _BASH_TIER_EXTENDED:
    _BASH_COMMAND_TIER[_cmd] = TIER_EXTENDED
for _cmd in _BASH_TIER_ADMIN:
    _BASH_COMMAND_TIER[_cmd] = TIER_ADMIN


# The word ``case`` in a substitution's text, and an ``esac`` that may end it
# before the substitution's own closing paren.
_CASE_WORD = re.compile(r"(?<![\w$])case(?!\w)")
_CASE_END = re.compile(r"(?<![\w$])esac\s*\)")


# A command string's key in the check's memo: its text, depth, pass, reading,
# shell (``posix``) and the placeholders in scope.
_MemoKey = tuple[str, int, bool, bool, bool, bool, bool, bool, tuple[str, ...]]


class _Names:
    """The names the brace groups of one command an agent sends stand for,
    its inner commands' too: one count for the one check, handed down the
    recursion (``_brace_refusal``). ``comments`` and ``shifts``: the comments
    this reading of the command leaves out and the ``<<`` it reads as shifts,
    None for the reading that does neither (``_check_readings``). ``memo``:
    the answers of the command strings this check judged, one for the whole
    check; ``second``: this reading stands beside the first (the kept ``&``,
    a default's words) and asks the memo before it judges a command string,
    all the way down. The first reading never asks it, so its count of names
    stays whole. ``placeholders``: what the programs that hand the command
    being judged on (``xargs -I R``, ``find``'s ``{}``) replace in its words
    before they run it, for the inner checks below them (``handing``): the
    one walk of the check carries them, and its depth cap bounds them."""

    __slots__ = ("comments", "count", "memo", "placeholders", "second", "shifts")

    def __init__(self, comments: list[str] | None = None, shifts: list[str] | None = None,
                 memo: "dict[_MemoKey, PathDecision] | None" = None, second: bool = False,
                 placeholders: tuple[str, ...] = ()) -> None:
        self.comments = comments
        self.shifts = shifts
        self.count = 0
        self.memo = memo
        self.second = second
        self.placeholders = placeholders

    def beside(self) -> "_Names":
        """The names of a reading beside this one: the same comment and shift
        reading, a fresh count, the same memo, asked, the same placeholders."""
        return _Names([] if self.comments is not None else None, [] if self.shifts is not None else None,
                      self.memo, True, self.placeholders)

    @contextlib.contextmanager
    def handing(self, *placeholders: str) -> Iterator["_Names"]:
        """``placeholders`` in scope for the inner checks of the block: the
        command a program hands on, which replaces them in that command's
        words."""
        before = self.placeholders
        added = tuple(p for p in dict.fromkeys(placeholders) if p and p not in before)
        if added:
            self.placeholders = (*before, *added)
        try:
            yield self
        finally:
            self.placeholders = before


def _classify_segment(
    segment: str, ctx: SecurityContext, *, native_paths: bool, depth: int,
    dangerous_only: bool = False, remote_host: bool = False,
    host_asks: bool = False, names: _Names | None = None, posix: bool = False,
) -> PathDecision:
    """Classify one pipeline segment → PathDecision(allowed, permission_tier,
    destructive). Command substitutions are lifted out first: each inner is
    checked on its own through the full recursion (dangerous scan, tiers,
    paths), then the outer command is classified with a placeholder token in
    each substitution's place — its literal paths are still checked, a path
    token that carries a placeholder is never checked (it is not a literal),
    and the segment's tier is at least "ask", since the substituted value
    feeds the outer command. A placeholder the agent typed itself gets the
    same floor, so the marker can never buy an auto-allow.

    ``dangerous_only`` = the admin catastrophe-floor pass: still recurse through
    substitutions / wrappers / ``find -exec`` so the dangerous scan (in
    _check_command_string) reaches every nested level, but SKIP the tier /
    admin-role-gate / cross-user PATH checks — an admin-on-admin agent is
    unrestricted beyond the irreversible-catastrophe floor. Allows anything the
    floor doesn't deny.

    ``remote_host``: the segment runs on another host (an ``ssh``'s remote
    command, always with ``dangerous_only``): only the catastrophe patterns
    refuse there. ``host_asks``: the host-state patterns ask on this host
    (``_host_state_asks``); the caller weighs their matches. ``names``: the
    whole command's count of names. ``posix``: the segment stands in a
    string a shell of ``_POSIX_SHELLS`` may read (``_check_command_string``),
    and so does each command it runs."""
    if names is None:
        names = _Names()
    lifted, inners = lift_substitutions(segment)
    beside: list[str] = []
    if holds_a_quote_in_an_expansion(segment):
        # Past a single quote inside a `${ }` the shells' quote readings and
        # the lifter's may part ways: every substitution, lifted again with
        # quotes read as text, is judged beside the first.
        lifted_first = set(inners)
        beside = [inner for inner in lift_substitutions(segment, quotes_are_literal=True)[1]
                  if inner not in lifted_first]
    labelled = [k for k, inner in enumerate(inners) if _CASE_WORD.search(inner) and ends_in_a_case_label(inner)]
    if len(labelled) > _MAX_BASH_DEPTH - depth:
        # Bash reads each such substitution as opening inside the one before
        # it, to its ``esac``: more of them than the levels left is a nest
        # too deep.
        return PathDecision(False, _NESTING_REASON)
    for k in labelled:
        # The paren that ended this substitution was a case label's (a label
        # needs no opening paren): the text after it, to the last ``esac``
        # before a closing paren, is the arm's command, judged beside as a
        # command string.
        after = lifted.split(f"{PLACEHOLDER_PREFIX}{k}__", 1)[-1]
        closes = [m.start() for m in _CASE_END.finditer(after)]
        arm = after[:closes[-1]] if closes else after
        if arm.strip():
            beside.append(arm)
    second = names.beside() if beside else names
    sub_tier, sub_destructive = "read", False
    for k, inner in enumerate(inners + beside):
        if not inner.strip():
            continue
        r = _check_command_string(inner, ctx, native_paths=native_paths, depth=depth + 1,
                                  dangerous_only=dangerous_only, remote_host=remote_host,
                                  host_asks=host_asks, names=names if k < len(inners) else second,
                                  posix=posix)
        if not r.allowed:
            return r
        t = r.permission_tier or "read"
        if _TIER_ORDER.get(t, 0) > _TIER_ORDER.get(sub_tier, 0):
            sub_tier = t
        sub_destructive = sub_destructive or r.destructive
    if inners:
        # The lifted text is a new normalised form of the segment: the
        # catastrophe floor runs on it like on every other one.
        denied = _floor_denial(lifted, remote_host=remote_host, host_asks=host_asks,
                               words=True)
        if denied is not None:
            return denied
    outer = _classify_command(lifted, ctx, native_paths=native_paths, depth=depth,
                              dangerous_only=dangerous_only, remote_host=remote_host,
                              host_asks=host_asks, names=names, posix=posix)
    if not outer.allowed:
        return outer
    if dangerous_only:
        return PathDecision(allowed=True, permission_tier=outer.permission_tier,
                            destructive=outer.destructive or sub_destructive)
    if not inners and not beside and not has_placeholder(segment):
        return outer
    tier = "ask"
    for t in (outer.permission_tier or "read", sub_tier):
        if _TIER_ORDER.get(t, 0) > _TIER_ORDER.get(tier, 0):
            tier = t
    return PathDecision(allowed=True, permission_tier=tier,
                        destructive=outer.destructive or sub_destructive)


def _beside(own: PathDecision, inner: PathDecision) -> PathDecision:
    """A word's own redirections (``own``, allowed) beside the command it
    runs or keeps (``inner``): a refusal of the command stands, else the
    higher tier of the two, destructive when either is."""
    if not inner.allowed:
        return inner
    tier = max(own.permission_tier or "read", inner.permission_tier or "read",
               key=lambda t: _TIER_ORDER.get(t, 0))
    return PathDecision(allowed=True, permission_tier=tier,
                        destructive=own.destructive or inner.destructive)


def _remote_protected_denial(
    cmd_name: str | None, segment: str, ctx: SecurityContext,
) -> PathDecision | None:
    """The admin floor's one path check on a machine: every path argument
    (when ``cmd_name`` names a command), redirect target and input redirect
    of the segment goes through the remote resolver, and a path it marks
    protected is refused. The tier, the role gate and the home band stay
    skipped for that admin."""
    reads: list[str] = []
    writes: list[str] = []
    if cmd_name:
        r, w = _extract_path_args(cmd_name, segment)
        reads.extend(r)
        writes.extend(w)
    writes.extend(_extract_redirect_targets(segment))
    reads.extend(_extract_input_redirects(segment))
    for rp, writing in [(p, False) for p in reads] + [(p, True) for p in writes]:
        if _is_pseudo_path(rp) or has_placeholder(rp):
            continue
        d = _check_remote_protected_path(rp, ctx, writing=writing)
        if d is not None:
            return PathDecision(False, f"Bash denied: path '{rp}': {d.reason}")
    return None


# ``_CommandCheck.find_exec`` reads the commands these two hand on: find's
# ``-exec`` clauses, rsync's remote shell.
_FIND = "find"
_RSYNC = "rsync"


# The commands whose segment the check reads more of than the command's own
# paths, by the tables the steps of ``_classify_command_tier`` dispatch on: a
# wrapper's inner command or string, a kept command, the commands find, rsync
# and a shell's standard input hand on, another host's command and paths,
# and a program awk or sed may run commands from.
_HANDS_A_COMMAND_ON = frozenset({*_UNWRAPPED_NAMES, *_KEEPS_A_COMMAND, _FIND, _RSYNC, *_SOURCES,
                                 *SSH_COMMANDS, *PROGRAM_COMMANDS})


# The word that stands for a file find or xargs hands its inner command:
# whether the command writes it decides whether the whole command edits.
_HANDED_FILE = "/handed-file"


def _peeled_command(inner: str) -> tuple[str | None, str]:
    """The command string ``inner`` behind the prefix words the check peels
    (``_unwrap_segment``: ``env``, ``nice``, ``timeout``, ``command``), as
    many as the check's levels (``_MAX_BASH_DEPTH``): its command's name and
    its text."""
    for _ in range(_MAX_BASH_DEPTH + 1):
        unwrapped = _unwrap_segment(inner)
        if unwrapped.kind != "segment" or not unwrapped.inner.strip() or len(unwrapped.inner) >= len(inner):
            break
        inner = unwrapped.inner
    return _extract_command_name(inner), inner


def _writes_handed_file(inner: str) -> bool:
    """Whether the command string ``inner`` writes the file ``_HANDED_FILE``
    names in it, by the command's own path arguments (``sed -i``, ``sort -o``,
    a command that writes its operands), behind the prefix words the check
    peels (``_peeled_command``)."""
    name, inner = _peeled_command(inner)
    return bool(name) and _HANDED_FILE in _extract_path_args(name or "", inner)[1]


def _runs_handed_file(inner: str) -> bool:
    """Whether the command string ``inner`` is an awk or sed whose program is
    the file ``_HANDED_FILE`` names (``find -exec awk '{}'``: its name is
    read as the program), behind the prefix words the check peels
    (``_peeled_command``)."""
    name, inner = _peeled_command(inner)
    return name in PROGRAM_COMMANDS and program_effects(name or "", inner, (_HANDED_FILE,)).unread


class _CommandCheck:
    """One segment's classification context: the session, where the command
    runs, the recursion depth, the floor flags and the string's shell
    (``posix``), and what the find -exec and ssh checks found for the tier,
    the destructive flag and the folders find writes."""

    find_exec_destructive: bool
    find_exec_tier: str
    find_written: list[str]
    ssh_destructive: bool

    def __init__(self, ctx: SecurityContext, *, native_paths: bool, depth: int,
                 dangerous_only: bool, remote_host: bool, host_asks: bool,
                 names: _Names, posix: bool = False) -> None:
        self.ctx = ctx
        self.names = names
        self.posix = posix
        self.native_paths = native_paths
        self.depth = depth
        self.dangerous_only = dangerous_only
        self.remote_host = remote_host
        self.host_asks = host_asks
        self.state_asks = host_asks or remote_host

    def bash_path_decision(self, rp: str, *, writing: bool) -> PathDecision:
        """A path argument against the remote resolver on a machine, the
        local path policy otherwise."""
        if self.native_paths:
            return _check_remote_bash_path(rp, self.ctx, writing=writing)
        return _check_path_arg(rp, self.ctx, writing=writing)

    def structural_decision(self, seg: str) -> PathDecision:
        """Read-tier decision for a segment that runs no command — but the
        shell still performs its REDIRECTS (``F=x > f`` creates f, ``done <
        f`` reads f, ``: > f`` truncates), so those are checked like a
        command's. Inside ``[[ … ]]`` and ``(( … ))`` ``<``/``>`` compare:
        only the redirections after the test's end are judged."""
        # The floor meets every target the whole segment names, a test's
        # comparisons included; the path rules meet those after its end.
        whole = seg
        head = seg.lstrip()
        if head.startswith("[[") or is_arithmetic(head):
            seg = redirections_of_a_test(head)
        denied, state_destructive = _host_state_write_floor(
            _extract_redirect_targets(whole), asks=self.state_asks)
        if denied is not None:
            return denied
        if self.dangerous_only:
            if self.native_paths and not self.remote_host:
                denied = _remote_protected_denial(None, whole, self.ctx)
                if denied is not None:
                    return denied
            return PathDecision(allowed=True, permission_tier="read", destructive=state_destructive)
        tier = "read"
        for rp in _extract_redirect_targets(seg):
            if _is_pseudo_path(rp) or has_placeholder(rp):
                continue
            d = self.bash_path_decision(rp, writing=True)
            if not d.allowed:
                return PathDecision(False, f"Bash denied: redirect target '{rp}' — {d.reason}")
            tier = _written_tier(tier, rp, self.ctx.placement.home_dir)
        for rp in _extract_input_redirects(seg):
            if _is_pseudo_path(rp) or _is_read_device(rp) or has_placeholder(rp):
                continue
            d = self.bash_path_decision(rp, writing=False)
            if not d.allowed:
                return PathDecision(False, f"Bash denied: input redirect '{rp}' — {d.reason}")
        return PathDecision(allowed=True, permission_tier=tier, destructive=state_destructive)

    def unparsed(self, segment: str) -> PathDecision:
        """A segment whose words the word reader does not read
        (``unread_paths``): the floor judges each path it writes, in the floor
        pass as in every other, and on a machine each path the remote resolver
        marks protected. Outside the floor pass each path is checked, and the
        command's role gate, tier and destructive mark are its name's."""
        unread = unread_paths(segment)
        denied, state_destructive = _host_state_write_floor(unread.writes, asks=self.state_asks)
        if denied is not None:
            return denied
        paths = [(rp, False) for rp in unread.reads] + [(rp, True) for rp in unread.writes]
        paths = [(rp, writing) for rp, writing in paths if not (_is_pseudo_path(rp) or has_placeholder(rp))]
        if self.dangerous_only:
            if self.native_paths and not self.remote_host:
                for rp, writing in paths:
                    d = _check_remote_protected_path(rp, self.ctx, writing=writing)
                    if d is not None:
                        return PathDecision(False, f"Bash denied: path '{rp}': {d.reason}")
            return PathDecision(allowed=True, permission_tier="read", destructive=state_destructive)
        tier = max(TIER_ASK, _BASH_COMMAND_TIER.get(unread.name, TIER_ASK), key=lambda t: _TIER_ORDER.get(t, 0))
        gate = self.role_gate(unread.name, tier, segment)
        if gate is not None:
            return gate
        for rp, writing in paths:
            if not writing and _is_read_device(rp):
                continue
            d = self.bash_path_decision(rp, writing=writing)
            if not d.allowed:
                return PathDecision(
                    False,
                    f"Bash denied: could not parse command, and it names "
                    f"'{rp}' — {d.reason}",
                )
        return PathDecision(allowed=True, permission_tier=tier,
                            destructive=state_destructive or _is_destructive_command(unread.name))

    def kept_command(self, cmd_name: str, segment: str) -> PathDecision:
        """``trap`` and ``mapfile -C`` (``readarray``): the command each keeps
        is checked as a command of its own, as an ``eval`` string is, and the
        word's own redirects as a structure word's (the shell performs them
        when it sets the trap or reads the lines). A callback runs with two
        more words: the index, a number, and the line read, which the shell
        writes at run time: it is written as a variable, a word judged as the
        name it is. A kept command the outer shell fills in asks at least
        (``_fills_in``)."""
        words = command_words(segment)
        if words is None:
            # As a command's words: refused with the reason when a brace pair
            # is the cause.
            return _brace_refusal([segment], _Names()) or self.unparsed(segment)
        own = self.structural_decision(segment)
        written = [word.written for word in words]
        if cmd_name == _TRAP:
            kept = trap_command(written)
        else:
            kept = mapfile_callback(written)
            if kept is not None:
                kept = f'{kept} 0 "$line"'
        if kept is None or not own.allowed:
            return own
        decision = _beside(own, _check_command_string(
            kept, self.ctx, native_paths=self.native_paths, depth=self.depth + 1,
            dangerous_only=self.dangerous_only, remote_host=self.remote_host,
            host_asks=self.host_asks, names=self.names, posix=self.posix))
        return _asks_at_least(decision) if _fills_in(segment, cmd_name, self.names.placeholders) else decision

    def find_exec(self, cmd_name: str, segment: str) -> PathDecision | None:
        """``find -exec <cmd>``, rsync's remote shell (``-e <cmd>``) and the
        commands a here-string hands a shell (``bash <<< 'cmd'``): the inner
        command checked as a command of its own, in the shell the
        here-string feeds; its destructiveness and its highest tier recorded.
        A shell whose options are not read with certainty is refused."""
        self.find_exec_destructive = False
        self.find_exec_tier = ""
        self.find_written = []
        inners: list[str] = []
        posix = self.posix
        handed: tuple[str, ...] = ()
        if cmd_name == _FIND:
            # Each clause as find hands it, its words as text; a word the
            # outer shell fills in rides beside as a placeholder, so the one
            # walk marks the string it becomes at any depth.
            inners = _find_exec_inners(segment)
            handed = ("{}", *map(filled_word, find_filled_words(segment)))
        elif cmd_name == _RSYNC:
            inners = rsync_shell_commands(segment)
        elif cmd_name in _SHELL_DASH_C or cmd_name in _SOURCES:
            fed = shell_stdin_commands(segment)
            if fed is None:
                return PathDecision(False, _SHELL_STDIN_REASON)
            inners = fed
            if cmd_name in _SHELL_DASH_C:
                posix = cmd_name in _POSIX_SHELLS
        for exec_inner in inners:
            # find replaces ``{}`` in the clause's words with each file's name.
            with self.names.handing(*handed):
                r = _check_command_string(exec_inner, self.ctx, native_paths=self.native_paths,
                                          depth=self.depth + 1,
                                          dangerous_only=self.dangerous_only,
                                          remote_host=self.remote_host,
                                          host_asks=self.host_asks, names=self.names, posix=posix)
            if not r.allowed:
                return r
            self.find_exec_destructive = self.find_exec_destructive or r.destructive
            inner_tier = r.permission_tier or "read"
            if _TIER_ORDER.get(inner_tier, 0) > _TIER_ORDER.get(self.find_exec_tier, 0):
                self.find_exec_tier = inner_tier
        if cmd_name == _FIND and any(map(_runs_handed_file, _find_exec_inners(segment, _HANDED_FILE))) and (
                _TIER_ORDER.get(self.find_exec_tier, 0) < _TIER_ORDER["ask"]):
            # A file's name find hands a program as its program.
            self.find_exec_tier = "ask"
        if cmd_name == _FIND and (_find_has_delete(segment) or any(
                map(_writes_handed_file, _find_exec_inners(segment, _HANDED_FILE)))):
            # A file find hands the command is written in place, or find
            # deletes it itself: the whole command edits, and each folder it
            # searches is written.
            self.find_written = _extract_path_args(cmd_name, segment)[0] or ["."]
            if _TIER_ORDER.get(self.find_exec_tier, 0) < _TIER_ORDER["edit"]:
                self.find_exec_tier = "edit"
            # The floor meets those folders in every pass, before the path
            # rules, as it meets a direct write.
            denied, state_destructive = _host_state_write_floor(
                self.find_written, asks=self.state_asks, command=cmd_name)
            if denied is not None:
                return denied
            self.find_exec_destructive = self.find_exec_destructive or state_destructive
            if not self.dangerous_only:
                for folder in self.find_written:
                    if has_placeholder(folder):
                        continue
                    d = self.bash_path_decision(folder, writing=True)
                    if not d.allowed:
                        return PathDecision(False, f"Bash denied: write path '{folder}' — {d.reason}")
        return None

    def ssh_remote(self, cmd_name: str, segment: str) -> PathDecision | None:
        """``ssh``'s remote command, rsync's ``--rsync-path`` and a remote
        path a far side's shell reads (``remote_shell_paths``): checked as
        the other host's; their destructiveness recorded."""
        self.ssh_destructive = False
        remotes = ([remote_command(segment)] if cmd_name == "ssh"
                   else rsync_words(segment).rsync_paths if cmd_name == _RSYNC else [])
        remotes += remote_shell_paths(cmd_name, segment)
        for remote in remotes:
            if remote:
                r = _check_command_string(remote, self.ctx, native_paths=self.native_paths,
                                          depth=self.depth + 1,
                                          dangerous_only=True, remote_host=True,
                                          names=self.names)
                if not r.allowed:
                    return r
                self.ssh_destructive = self.ssh_destructive or r.destructive
        return None

    def floor_pass(self, cmd_name: str, segment: str) -> PathDecision | None:
        """The floor pass's answer (``None`` outside it)."""
        if self.dangerous_only:
            if self.native_paths and not self.remote_host:
                denied = _remote_protected_denial(cmd_name, segment, self.ctx)
                if denied is not None:
                    return denied
            denied, state_destructive = _host_state_write_floor(
                [*_extract_path_args(cmd_name, segment)[1], *_extract_redirect_targets(segment)],
                asks=self.state_asks, command=cmd_name)
            if denied is not None:
                return denied
            return PathDecision(allowed=True, permission_tier="read",
                                destructive=self.find_exec_destructive or self.ssh_destructive
                                or state_destructive)
        return None

    def role_gate(self, cmd_name: str, tier: str, segment: str) -> PathDecision | None:
        """The admin tier's role gate (``None`` when the role passes); in a
        compute machine's sandbox the attached SSH hosts' opening, whose option
        files are path-checked here."""
        if tier == TIER_ADMIN:
            if not self.ctx.placement.isolates_with_bwrap:
                if not roles.can_edit(self.ctx.role):
                    return PathDecision(
                        False,
                        f"Bash denied: '{cmd_name}' is restricted to manager / "
                        f"editor / admin roles on a paired remote machine (current role: "
                        f"{self.ctx.role}).",
                    )
            elif not roles.is_admin(self.ctx.role):
                reach = local_refusal(cmd_name, segment, self.ctx)
                if reach.refusal is not None:
                    return PathDecision(False, f"Bash denied: {reach.refusal}")
                for rp, writing in [(identity_scope(p), False) for p in reach.reads] + [
                        (p, True) for p in reach.writes]:
                    d = self.bash_path_decision(rp, writing=writing)
                    if not d.allowed:
                        use = "writes" if writing else "reads"
                        return PathDecision(False, f"Bash denied: '{cmd_name}' {use} '{rp}' — {d.reason}")
        return None

    def path_checks(self, cmd_name: str, segment: str, tier: str,
                    destructive: bool) -> PathDecision:
        """The path arguments and redirects, then the command's answer."""
        read_paths, write_paths = _extract_path_args(cmd_name, segment)
        denied, state_destructive = _host_state_write_floor(
            [*write_paths, *_extract_redirect_targets(segment)], asks=self.state_asks,
            command=cmd_name)
        if denied is not None:
            return denied
        destructive = destructive or state_destructive
        for rp in read_paths:
            if has_placeholder(rp) or _is_read_device(rp):
                continue
            d = self.bash_path_decision(rp, writing=False)
            if not d.allowed:
                return PathDecision(False, f"Bash denied: read path '{rp}' — {d.reason}")
        for rp in write_paths:
            if has_placeholder(rp):
                continue
            d = self.bash_path_decision(rp, writing=True)
            if not d.allowed:
                return PathDecision(False, f"Bash denied: write path '{rp}' — {d.reason}")
            tier = _written_tier(tier, rp, self.ctx.placement.home_dir)

        for rp in _extract_redirect_targets(segment):
            if _is_pseudo_path(rp) or has_placeholder(rp):
                continue
            d = self.bash_path_decision(rp, writing=True)
            if not d.allowed:
                return PathDecision(False, f"Bash denied: redirect target '{rp}' — {d.reason}")
            tier = _written_tier(tier, rp, self.ctx.placement.home_dir)
        for rp in _extract_input_redirects(segment):
            if _is_pseudo_path(rp) or _is_read_device(rp) or has_placeholder(rp):
                continue
            d = self.bash_path_decision(rp, writing=False)
            if not d.allowed:
                return PathDecision(False, f"Bash denied: input redirect '{rp}' — {d.reason}")

        return PathDecision(allowed=True, permission_tier=tier, destructive=destructive)


def _written_tier(tier: str, path: str, home: str) -> str:
    """The tier of a command that writes ``path``: an edit at least, and an
    ask at least for a shell's startup file, which runs before every later
    command with no judging (``path_roles.is_shell_startup_file``; ``home``,
    the placement's own)."""
    from services import path_roles
    least = "ask" if path_roles.is_shell_startup_file(path, home) else "edit"
    return least if _TIER_ORDER.get(tier, 0) < _TIER_ORDER[least] else tier


@functools.lru_cache(maxsize=32)
def _shlex_splits(segment: str) -> bool:
    """shlex splits ``segment`` (a quote it reads closes)."""
    try:
        shlex.split(segment)
    except ValueError:
        return False
    return True


def _classify_command(
    segment: str, ctx: SecurityContext, *, native_paths: bool, depth: int,
    dangerous_only: bool = False, remote_host: bool = False,
    host_asks: bool = False, names: _Names | None = None, posix: bool = False,
) -> PathDecision:
    """``_classify_command_tier``, and a segment that prints the session's
    own token asks (``auth/path_shell_env.py``: a guard, the token's reach
    is the boundary), as does one that sets a variable the shell runs later
    as code or has the shell read a value again as code
    (``sets_a_later_command``, ``reads_a_value_again``). Read on the segment
    with its shell structure peeled; a wrapper's inner command comes back
    here by the recursion. The floor pass and another host's command carry
    no tier to raise."""
    decision = _classify_command_tier(
        segment, ctx, native_paths=native_paths, depth=depth, dangerous_only=dangerous_only,
        remote_host=remote_host, host_asks=host_asks, names=names, posix=posix)
    if decision.allowed and not _shlex_splits(segment):
        # Text shlex cannot split is also judged as text that does not parse,
        # as the check judged it before the word reader: the stricter stands.
        unread = _CommandCheck(ctx, native_paths=native_paths, depth=depth, dangerous_only=dangerous_only,
                               remote_host=remote_host, host_asks=host_asks,
                               names=names or _Names()).unparsed(segment)
        decision = _beside(decision, unread)
    peeled = _strip_shell_structure(segment) or segment
    if decision.allowed and (sets_a_later_command(peeled) or reads_a_value_again(peeled)):
        # A value the shell runs as code, later or here, judged nowhere:
        # never below ask.
        decision = _asks_at_least(decision)
    if dangerous_only or remote_host:
        return decision
    if reveals_session_token(peeled):
        return _asks_at_least(decision)
    return decision


def _classify_command_tier(
    segment: str, ctx: SecurityContext, *, native_paths: bool, depth: int,
    dangerous_only: bool = False, remote_host: bool = False,
    host_asks: bool = False, names: _Names | None = None, posix: bool = False,
) -> PathDecision:
    """Classify a segment whose substitutions were already lifted: shell
    structure, wrappers, the command's tier, role gate and path arguments.
    An ``ssh`` segment's remote command is judged as the other host's
    (``_CommandCheck.ssh_remote``) besides the segment's own classification.
    A string a wrapper hands a shell it names is read as that shell's
    (``Unwrapped.posix``), any other in the segment's own shell."""
    if names is None:
        names = _Names()
    check = _CommandCheck(ctx, native_paths=native_paths, depth=depth,
                          dangerous_only=dangerous_only, remote_host=remote_host,
                          host_asks=host_asks, names=names, posix=posix)

    # 1. Shell structure — subshell parens, leading keywords (``do``/``then``/
    #    ``if``/``!``/``{``) and case labels are peeled off so the command
    #    they wrap is what gets classified (``do rm -rf x`` is destructive,
    #    ``then cat /users/bob/x`` is a cross-user read — both used to hide
    #    behind the keyword's read tier). A segment that was nothing but
    #    structure (``do``, ``then``, ``(``) is read tier.
    body = _strip_shell_structure(segment)
    if not body:
        return check.structural_decision(segment)
    if body != segment.strip():
        # Re-run the catastrophe floor on the peeled body, as every unwrap
        # level does: ``( rm -rf / )`` hides the bare root behind the closing
        # paren's boundary in the raw scan.
        denied = _floor_denial(body, remote_host=remote_host, host_asks=host_asks, words=True)
        if denied is not None:
            return denied
    # A simple command's redirections stand anywhere: those written before
    # its name are read after its words (``> f cmd`` is ``cmd > f``).
    segment = redirections_last(body) or body
    refusal = _unread_command_refusal(segment)
    if refusal is not None:
        return refusal

    # 2. Wrappers — recurse on the inner command string, or re-classify the
    #    wrapper-stripped remainder; a wrapper whose own answer asks (``sudo``)
    #    raises the inner's to it.
    unwrapped = _unwrap_segment(segment, names.placeholders)
    inner = unwrapped.inner
    wrapped: PathDecision | None = None
    if unwrapped.kind == "string":
        # The line that hands a string to a shell or keeps one (``bash -c``,
        # ``eval``, ``alias``, ``sudo -s``, ``flock -c``) performs its own
        # redirections around it: judged as a structure word's.
        own = check.structural_decision(segment)
        if not own.allowed:
            return own
        wrapped = _beside(own, _check_command_string(
            inner, ctx, native_paths=native_paths, depth=depth + 1, dangerous_only=dangerous_only,
            remote_host=remote_host, host_asks=host_asks, names=names,
            posix=posix if unwrapped.posix is None else unwrapped.posix))
    elif unwrapped.kind == "segment" and inner != segment and inner.strip():
        # A wrapper is a level of the command's nesting, as a command string
        # is: the levels of both count together against one cap.
        if depth >= _MAX_BASH_DEPTH:
            return PathDecision(False, _NESTING_REASON)
        with names.handing(unwrapped.placeholder):
            wrapped = _classify_segment(inner, ctx, native_paths=native_paths, depth=depth + 1,
                                        dangerous_only=dangerous_only, remote_host=remote_host,
                                        host_asks=host_asks, names=names, posix=posix)
        if (wrapped.allowed and _extract_command_name(segment) == "xargs"
                and _writes_handed_file(f"{inner} {_HANDED_FILE}")):
            # xargs hands its command the names it reads: a command that
            # writes them in place edits.
            wrapped = _tier_at_least(wrapped, "edit")
    if wrapped is not None:
        return _asks_at_least(wrapped) if unwrapped.asks else wrapped

    # 3. Plain command. A segment with no command word (``F=/x``, ``x=1 y=2``,
    #    ``> out``) is structure — exactly like ``export F=/x`` — not a parse
    #    failure; ``((…))`` arithmetic runs nothing either.
    if is_arithmetic(segment) or _is_command_less(segment):
        return check.structural_decision(segment)
    cmd_name = _extract_command_name(segment)
    if cmd_name is None:
        # Text the check cannot split (an odd quote): the floor pass lets it
        # through (admin is unrestricted); for everyone else it is an unknown
        # command, which asks, after every token that looks like a path is
        # checked as a write.
        return check.unparsed(segment)

    # A call of a function this command defines is judged as the word it
    # is, whatever the function: its body was judged where it stands, each
    # of its commands on its own.

    # Shell control-flow keywords / no-op builtins → structural, read tier
    # (their redirects still checked); the command a trap keeps is a command.
    if cmd_name in _KEEPS_A_COMMAND:
        return check.kept_command(cmd_name, segment)
    if cmd_name in _SHELL_STRUCTURAL:
        return check.structural_decision(segment)
    if command_words(segment) is None:
        # Words the check does not read: refused with the reason when a brace
        # pair is the cause, else judged as a command that does not parse.
        return _brace_refusal([segment], _Names()) or check.unparsed(segment)

    # find -exec <cmd> — recurse the inner (carries the dangerous scan to it, in
    # BOTH modes) so `find . -exec rm -rf / \;` is dangerous-denied; capture the
    # inner destructiveness and the highest inner tier for the non-admin tier
    # below: an exec clause never lowers the tier its command has on its own.
    decision = check.find_exec(cmd_name, segment)
    if decision is not None:
        return decision

    # ssh — the remote command runs on the other host: its catastrophes are
    # refused, a host-state write there asks (destructive) instead.
    decision = check.ssh_remote(cmd_name, segment)
    if decision is not None:
        return decision

    # Floor pass: the dangerous scan (in the caller) + the recursions above are the
    # whole check — skip tier / role-gate / path (admin unrestricted beyond it).
    # On a machine the floor still refuses the paths the remote resolver marks
    # protected (the machine's own OtoDock state, the OAuth credentials, the
    # agent's CLI config): those hold for every role, the admin's included —
    # but not in a command another host runs.
    decision = check.floor_pass(cmd_name, segment)
    if decision is not None:
        return decision

    # ===== Non-admin: tier classification + admin-role-gate + path checks =====
    # Unknown command → "ask" (prompt in default/acceptEdits, run in dontAsk/auto)
    # — NEVER a hard-deny. Known commands keep their tier.
    tier = _BASH_COMMAND_TIER.get(cmd_name) or "ask"
    if cmd_name in PROGRAM_COMMANDS:
        # awk and sed read at the read tier unless their program can start a
        # command (awk's ``system(``, a pipe, ``getline``; sed's ``e``) or runs
        # code the gate cannot see, or the program is not in the text (given
        # only by a variable, read from a file). A file the program writes is
        # a write path (``path_checks``).
        effects = program_effects(cmd_name, segment, names.placeholders)
        if effects.runs:
            tier = TIER_EXTENDED
        elif effects.unread:
            tier = TIER_ASK
    if _TIER_ORDER.get(check.find_exec_tier, 0) > _TIER_ORDER.get(tier, 0):
        tier = check.find_exec_tier
    if cmd_name == _RSYNC and rsync_reaches_host(segment):
        tier = TIER_ADMIN

    # Admin-tier role gating (host-touching ops — docker/systemctl/ssh/apt).
    # A compute machine's sandbox: admin, and ssh/scp/rsync to the agent's
    # attached hosts for a manager or editor. A paired remote machine: open to
    # manager/editor/admin (pairing is a trust act; the path policy is the real
    # boundary there).
    decision = check.role_gate(cmd_name, tier, segment)
    if decision is not None:
        return decision

    destructive = (_is_destructive_command(cmd_name) or check.find_exec_destructive
                   or check.ssh_destructive)
    if cmd_name == _FIND and _find_has_delete(segment):
        destructive = True

    return check.path_checks(cmd_name, segment, tier, destructive)


_SHELL_STDIN_REASON = (
    "Bash denied: OtoDock cannot tell whether this shell runs the text it is given. "
    "Write the commands with bash -c instead.")
_BRACE_LIMIT_REASON = (
    f"Bash denied: the words of this command stand for more than {_MAX_COMMAND_WORDS:,} names. "
    "Write fewer names in one command, or use a loop.")
_NESTING_REASON = "Bash denied: command nesting too deep"
_QUOTE_REASON = (
    "Bash denied: a $'…' string in this command holds an escaped quote, which OtoDock does not read. "
    "Write that text in double quotes instead.")
_REDIRECTION_REASON = (
    "Bash denied: a redirection in this command has no file after it, so the shell would refuse "
    "the line. Write the file after the operator.")
_UNREAD_COMMAND_REASON = (
    "Bash denied: OtoDock cannot read a word of this command, a ${ } that holds a quote, so it cannot "
    "check what this command hands on. Put that word's value in a variable on a line of its own first, "
    "and use the variable in the command.")
_UNREAD_REDIRECTION_REASON = (
    "Bash denied: OtoDock cannot read a word of this command, a ${ } that holds a quote, so it cannot "
    "check its redirections. Put that word's value in a variable on a line of its own first, and use "
    "the variable in the command.")
_BRACE_FORM_REASON = (
    "Bash denied: a word of this command uses braces in a form OtoDock cannot check. "
    "Write the names out, or put the word in quotes when its braces are plain text.")


def _quote_refusal(segments: list[str]) -> PathDecision | None:
    """An ANSI-C string that holds an escaped quote (``$'it\\'s'``): the
    check's other quote readers end it where bash does not, so a command is
    refused rather than read with two readings of its quotes."""
    if any(holds_escaped_ansi_quote(segment) for segment in segments):
        return PathDecision(False, _QUOTE_REASON)
    return None


def _redirection_refusal(segments: list[str]) -> PathDecision | None:
    """A redirection with no word after it (``echo hi >``): bash refuses the
    whole line, so the check reads none of it. A segment that holds a ``<``
    or a ``>`` and whose redirections cannot be read
    (``holds_unread_redirection``): no reader would find the file one names."""
    for segment in segments:
        body = _strip_shell_structure(segment)
        # Inside a test, < and > compare: only its end's redirections count.
        text = redirections_of_a_test(body) if body.startswith("[[") or is_arithmetic(body) else segment
        if any(r.word is None for r in segment_redirections(text)):
            return PathDecision(False, _REDIRECTION_REASON)
        if holds_unread_redirection(text):
            return PathDecision(False, _UNREAD_REDIRECTION_REASON)
    return None


def _unread_command_refusal(segment: str) -> PathDecision | None:
    """A segment the word reader gives up on (``segment_reading``), of a
    command that hands a command on (``_HANDS_A_COMMAND_ON``, its name as
    ``unread_paths`` reads it): no step that reads the inner command sees
    it, so it is refused, in the floor pass too. A plain command's such
    segment is judged by ``unparsed``; a brace pair or a count of names the
    check does not take has its own reason (``_brace_refusal``)."""
    if segment_reading(segment) is not None or unread_paths(segment).name not in _HANDS_A_COMMAND_ON:
        return None
    return PathDecision(False, _UNREAD_COMMAND_REASON)


def _brace_refusal(segments: list[str], names: _Names) -> PathDecision | None:
    """The refusal for one command's brace groups, before any of its words is
    written: a pair of a form the check does not read, in a word or in a
    redirection's target, or more than ``_MAX_COMMAND_WORDS`` names in all
    the words and targets of the command an agent sends, its inner commands'
    too (``names``, the one count). A loop's list and the other structure
    words are no command's words, but those of a word that keeps a command
    (``trap``, ``mapfile -C``) are; ``eval``'s are counted in the command it
    runs, and inside a ``[[`` or ``((`` test ``<`` and ``>`` compare."""
    for segment in segments:
        body = _strip_shell_structure(segment)
        count: int | None = 0
        if body and not is_arithmetic(body) and not _is_command_less(body):
            name = _extract_command_name(body)
            if name is not None and (name not in _SHELL_STRUCTURAL or name in _KEEPS_A_COMMAND):
                count = brace_names(body)
                if count is not None and name in _EVAL_CMDS:
                    count = 0
        redirections = (redirections_of_a_test(body) if body.startswith("[[") or is_arithmetic(body)
                        else segment)
        if count is not None:
            more = redirection_names(redirections)
            count = None if more is None else count + more
        if count is None:
            return PathDecision(False, _BRACE_FORM_REASON)
        names.count += count
        if names.count > _MAX_COMMAND_WORDS:
            return PathDecision(False, _BRACE_LIMIT_REASON)
    return None


def _check_command_string(
    command: str, ctx: SecurityContext, *, native_paths: bool, depth: int,
    dangerous_only: bool = False, remote_host: bool = False,
    host_asks: bool = False, names: _Names | None = None, posix: bool = False, body: bool = False,
    read_as_data: bool = False,
) -> PathDecision:
    """``_check_one_command_string``, its answer kept in the check's memo
    (``_Names.memo``), which a reading beside the first asks first."""
    if names is None:
        names = _Names()
    key = (command, depth, dangerous_only, remote_host, host_asks, names.comments is None, names.shifts is None,
           posix, names.placeholders)
    if names.second and names.memo is not None and key in names.memo:
        return names.memo[key]
    decision = _check_one_command_string(command, ctx, native_paths=native_paths, depth=depth,
                                         dangerous_only=dangerous_only, remote_host=remote_host,
                                         host_asks=host_asks, names=names, posix=posix, body=body,
                                         read_as_data=read_as_data)
    # Judged without the data reading the string around it made, the
    # answer is owed to no other reading of the same text.
    if names.memo is not None and not read_as_data:
        names.memo[key] = decision
    return decision


def _check_one_command_string(
    command: str, ctx: SecurityContext, *, native_paths: bool, depth: int,
    dangerous_only: bool = False, remote_host: bool = False,
    host_asks: bool = False, names: _Names | None = None, posix: bool = False, body: bool = False,
    read_as_data: bool = False,
) -> PathDecision:
    """Check one command string: _DANGEROUS_PATTERNS (re-run at EVERY recursion
    level) + per-segment classify. Recursed for ``bash -c``/``eval`` inners +
    command substitutions, so quote/paren-hidden dangerous content is caught.

    ``dangerous_only`` threads the admin catastrophe-floor pass through the whole
    recursion: the dangerous scan still runs at every level, but _classify_segment
    skips tier / role-gate / path (see its docstring).

    ``remote_host``: the string is an ``ssh``'s remote command, run on another
    host. ``host_asks``: the host it runs on lets the host-state patterns ask
    (``_host_state_asks``). Either way its catastrophes are refused and a
    host-state match (a /proc or /sys write, a kernel module) makes the
    decision destructive instead of refused. ``names``: the count of names of
    the command an agent sends, which every inner command adds to.

    ``posix``: a shell of ``_POSIX_SHELLS`` may run the string (a road of
    ``Unwrapped.posix``), and runs every command read inside it: its
    segments, substitutions, ``eval`` and ``trap`` strings, function bodies
    and ``case`` arms, until a wrapper names another shell.

    A heredoc body a shell reads is judged beside its lines as one command
    string of that shell, a level deeper, as ``bash -c`` hands one: a quoted
    or escaped newline continues a command there (``shell_bodies``). The
    first refusal among them stands. ``body``: the string is such a body,
    whose lines the string around it judged, its own bodies' lines too: each
    body inside it is judged whole, and its lines are not judged again.
    ``read_as_data``: the string around it read its lines as data too."""
    if depth > _MAX_BASH_DEPTH:
        return PathDecision(False, _NESTING_REASON)
    if names is None:
        names = _Names()
    command = bash_end(command)
    if not command:
        return PathDecision(allowed=True, permission_tier="read")
    # Dangerous patterns — the universal hard-deny (incl. admin-on-admin, via the
    # dangerous_only floor pass). Re-run here so an unwrapped inner (whose
    # quotes/parens defeated the outer raw scan, e.g. `bash -c "rm -rf /"`) is
    # still caught. The host-state patterns read the command's local view:
    # the words an ``ssh`` sends to another host are judged as that host's.
    denied = _floor_denial(command, remote_host=remote_host, host_asks=host_asks)
    if denied is not None:
        return denied
    state_asks = remote_host or host_asks
    state_seen = state_asks and _host_state_seen(command)
    kept: list[int] = []
    marked: list[int] = []
    shell_bodies: list[tuple[str, bool, bool]] = []
    try:
        segments = _split_command_segments(command, names.comments, names.shifts, kept, marked,
                                           shell_bodies=shell_bodies, body_lines=not body,
                                           read_as_data=read_as_data)
    except ValueError as e:
        # Such a string is one reason the splitter finds the quotes uneven.
        return _quote_refusal([command]) or PathDecision(False, f"Bash denied: {e}")
    if not segments:
        return PathDecision(allowed=True, permission_tier="read", destructive=state_seen)
    # Every pass: the admin agent's own pass still judges the protected
    # paths and the floor's, which words the check does not read would hide.
    refusal = (_quote_refusal(segments) or _brace_refusal(segments, names)
               or _redirection_refusal(segments))
    if refusal is not None:
        return refusal
    judge = functools.partial(_judge_segment, ctx=ctx, native_paths=native_paths, depth=depth,
                              dangerous_only=dangerous_only, remote_host=remote_host, host_asks=host_asks,
                              posix=posix)
    decision = _judge_segments(segments, judge, names, state_seen)
    if decision.allowed and shell_bodies:
        # The memo does not tell a body from the same text handed by ``-c``:
        # served there, a body's answer leaves out only the reading line by
        # line of a body inside it, which refuses a quoted text over its
        # lines that no shell runs as a command.
        beside = names.beside()
        for text, posix_body, as_data in dict.fromkeys(shell_bodies):
            if not decision.allowed:
                break
            decision = _beside(decision, _check_command_string(
                text, ctx, native_paths=native_paths, depth=depth + 1, dangerous_only=dangerous_only,
                remote_host=remote_host, host_asks=host_asks, names=beside, posix=posix_body or (body and posix),
                body=True, read_as_data=as_data))
    if decision.allowed and (kept or marked):
        # The command read again beside the first: each separator bash reads
        # as letters of a word handed on as escaped letters, and each
        # `${ }` that `expansion_end` marks taken to the end bash gives it.
        pieces: list[str] = []
        at_last = 0
        for at in kept:
            pieces += [command[at_last:at], "\\"]
            at_last = at
        text = "".join(pieces) + command[at_last:]
        second = names.beside()
        try:
            again = _split_command_segments(text, second.comments, second.shifts, bash_ends=True)
        except ValueError:
            again = []
        first = set(segments)
        decision = _beside(decision, _judge_segments([g for g in again if g not in first], judge, second, False))
    if not decision.allowed:
        return decision
    if not dangerous_only and not remote_host and command_reveals_session_token(command):
        # Read on the whole command too: a here-document's body is no
        # segment, and ``cd /proc/self && cat environ`` names the file in two.
        return _asks_at_least(decision)
    return decision


def _judge_segment(segment: str, names: _Names, *, ctx: SecurityContext, native_paths: bool, depth: int,
                   dangerous_only: bool, remote_host: bool, host_asks: bool, arms: bool = True,
                   posix: bool = False) -> PathDecision:
    """One segment of a command string: the catastrophe floor on it (a
    segment is a normalised form the raw scan never saw: a joined line
    continuation, a lifted heredoc substitution), the key command's
    refusal, then its classification (``_classify_segment``). A host-state
    match that asks is weighed here too. A segment whose ``${ }`` hands on a
    default is judged as well with that default written in
    (``defaults_view``), and one that opens a ``case`` arm with the arm's
    command (``case_arm``), the stricter answer kept. Bash refuses a label
    right after a label, so the arm is judged once, with no label read in it
    by ``case_arm`` (``arms`` false): one reading of the segment, whatever
    its labels. In a string a shell of ``_POSIX_SHELLS`` may read
    (``posix``), the segment as that shell reads it (``posix_reading``) is
    judged beside as a command string of that shell."""
    denied = _floor_denial(segment, remote_host=remote_host, host_asks=host_asks,
                           words=True) or _key_command_refusal(segment)
    if denied is not None:
        return denied
    res = _classify_segment(segment, ctx, native_paths=native_paths, depth=depth,
                            dangerous_only=dangerous_only, remote_host=remote_host,
                            host_asks=host_asks, names=names, posix=posix)
    if res.allowed and (remote_host or host_asks) and _host_state_seen(segment):
        res = PathDecision(allowed=True, permission_tier=res.permission_tier, destructive=True)
    peeled = _strip_shell_structure(segment)
    # The view reads the command a keyword, a group or a case label wraps, so
    # an assignment after ``then`` is one before the command word.
    try:
        view = defaults_view(peeled) if res.allowed else None
    except DefaultsTooDeep:
        # A default nested past the view's passes is refused as a nest too
        # deep, in every pass: no reading hands its words on.
        return PathDecision(False, _NESTING_REASON)
    if view is not None:
        # What a default hands on, judged beside the segment as written.
        beside = names.beside()
        res = _beside(res, _floor_denial(view, remote_host=remote_host, host_asks=host_asks, words=True)
                      or _classify_segment(view, ctx, native_paths=native_paths, depth=depth,
                                           dangerous_only=dangerous_only, remote_host=remote_host,
                                           host_asks=host_asks, names=beside, posix=posix))
    if posix and res.allowed:
        # Written as bash reads what that shell runs.
        text = posix_reading(segment)
        if text != segment.strip():
            # A form the reading opens may hold the next one: each reading is
            # a level of the command's nesting, against the one cap, and the
            # readings of the segment after it count that level too. A head
            # that still opens a form at every level left is refused before
            # any level is judged.
            depth += 1
            ahead = text
            for _ in range(_MAX_BASH_DEPTH - depth + 1):
                ahead, before = posix_reading(ahead), ahead.strip()
                if ahead == before:
                    break
            else:
                return PathDecision(False, _NESTING_REASON)
            res = _beside(res, _check_command_string(
                text, ctx, native_paths=native_paths, depth=depth, dangerous_only=dangerous_only,
                remote_host=remote_host, host_asks=host_asks, names=names.beside(), posix=True))
    if not res.allowed or is_arithmetic(peeled):
        # An arithmetic command opens no case arm: its parens are its own.
        return res
    if arms:
        # A case label read as the shell reads it, whatever it holds: the
        # arm's command, judged beside the segment as the structure peels it.
        # A ``!`` glued to a paren is read both ways: a negation, and a
        # label's extglob group.
        found = [case_arm(segment, _LEADING_KEYWORDS)]
        if "!(" in segment:
            found.append(case_arm(segment, _LEADING_KEYWORDS, negation=False))
        for arm in dict.fromkeys(found):
            if arm is not None and res.allowed and _strip_shell_structure(arm) != peeled:
                res = _beside(res, _judge_segment(arm, names.beside(), ctx=ctx, native_paths=native_paths,
                                                  depth=depth, dangerous_only=dangerous_only, remote_host=remote_host,
                                                  host_asks=host_asks, arms=False, posix=posix))
    if res.allowed and "!(" in segment:
        # A negation glued to a subshell: bash runs the subshell's command.
        # Every glued negation at the front comes off in the one peel, and the
        # command is judged beside the segment as written.
        inner = _strip_shell_structure(segment, glued_negation=True)
        if inner != peeled:
            res = _beside(res, _judge_segment(inner, names.beside(), ctx=ctx, native_paths=native_paths, depth=depth,
                                              dangerous_only=dangerous_only, remote_host=remote_host,
                                              host_asks=host_asks, arms=arms, posix=posix))
    return res


def _judge_segments(segments: list[str], judge: Callable[[str, _Names], PathDecision], names: _Names,
                    state_seen: bool) -> PathDecision:
    """Each segment through ``judge``: the first refusal, else the highest
    tier, destructive when any is (or ``state_seen``)."""
    max_tier = "read"
    saw_destructive = state_seen
    for segment in segments:
        res = judge(segment, names)
        if not res.allowed:
            return res
        t = res.permission_tier or "read"
        if _TIER_ORDER.get(t, 0) > _TIER_ORDER.get(max_tier, 0):
            max_tier = t
        saw_destructive = saw_destructive or res.destructive
    return PathDecision(allowed=True, permission_tier=max_tier, destructive=saw_destructive)


def _check_readings(
    command: str, ctx: SecurityContext, *, native_paths: bool, host_asks: bool,
    dangerous_only: bool = False,
) -> PathDecision:
    """``_check_command_string`` on the command an agent sends. One with a
    comment, or a ``<<`` after two opening parens, is read twice: without the
    comment and with the ``<<`` as a shift, then as it is written, the ``<<``
    as a heredoc. The stricter answer stands, so neither reading hides the
    text after a ``#`` or a ``<<`` that the other judges."""
    def read(names: _Names) -> PathDecision:
        return _check_command_string(command, ctx, native_paths=native_paths, depth=0,
                                     dangerous_only=dangerous_only, host_asks=host_asks, names=names)

    comments: list[str] = []
    shifts: list[str] = []
    memo: dict[_MemoKey, PathDecision] = {}
    without = read(_Names(comments, shifts, memo))
    if not comments and not shifts:
        return without
    whole = read(_Names(memo=memo))
    return _beside(whole, without) if whole.allowed else whole


def _check_bash(command: str, ctx: SecurityContext) -> PathDecision:
    """Tiered Bash command security (exec-env v2).

    Command-type policy is defense-in-depth, NOT the cross-user boundary — bwrap
    is the boundary locally; the per-segment PATH check is the only cross-user
    boundary on shared-admin satellites (moot on local + user-paired). So:
      * unknown commands → "ask" (prompt in default/acceptEdits, run in
        dontAsk/auto) — NEVER a hard-deny (the LLM can't get past a hard-deny; a
        human can approve a prompt);
      * _DANGEROUS_PATTERNS is the UNIVERSAL hard-deny (incl. admin-on-admin via
        the dangerous_only floor pass), re-checked at every unwrap level
        (`bash -c`/`eval`/`$()` inners);
      * sub-shell wrappers + prefix wrappers + command substitutions are
        UNWRAPPED and the inner re-checked, instead of blanket-denied;
      * destructive commands (rm/dd/shred/find -delete/…) set
        PathDecision.destructive → Pass-2 prompts even in acceptEdits.

    Pipeline:
      0.  OAuth-credential-dir backstop (raw) — universal deny.
      0b. Agent-config backstop (raw) — universal deny.
      1.  Empty → deny.
      2.  Admin on admin agent → catastrophe-floor only (recursive dangerous
          scan), else unrestricted (tier/path skipped).
      3.  Non-admin → _check_readings, _check_command_string (recursive):
          dangerous + classify.
    """
    # No shell argument can carry a NUL: a command holding one is refused
    # in every context, before anything reads a path of it.
    if _NUL in command:
        return PathDecision(False, f"Bash denied: {_NUL_REASON}")
    # 0/0b. Defense-in-depth backstops on the RAW command (catch literal refs
    # anywhere, incl. inside quotes/substitutions as substrings — robust to
    # wrapping). Universal, BEFORE the admin fast-path. See
    # path_roles.command_references_protected_path / _agent_config docstrings.
    from services import path_roles
    if path_roles.command_references_protected_path(command):
        return PathDecision(
            False,
            "Bash denied: command references OAuth credentials directory. "
            "Manage accounts in User Settings, Integrations.",
        )
    if path_roles.command_references_protected_agent_config(command):
        return PathDecision(False, "Bash denied: agent CLI config files are protected.")

    if not command.strip():
        return PathDecision(False, "Empty bash command")

    # A person's or an admin's machine sees its own paths, and has NO bwrap →
    # the path-policy gate IS the boundary, so path args route through
    # path_policy_v2 (home / full-FS for satellite-host, per-role RBAC for
    # in-tree). A sandboxed session keeps agent-tree RBAC (bwrap is the real
    # boundary). Threaded into the recursion via _classify_segment; the admin
    # tier's role gate reads the sandbox itself.
    native_paths = ctx.placement.needs_path_translation
    host_asks = _host_state_asks(ctx)

    # Admin on admin agent: unrestricted for normal ops (tier / cross-user PATH
    # checks skipped) EXCEPT the irreversible-catastrophe floor — _DANGEROUS_PATTERNS
    # still apply, run recursively via the dangerous_only pass so a wrapped
    # `bash -c "rm -rf /"` / `$(rm -rf /)` is caught too. The admin-only agent is
    # the highest-value prompt-injection target and these patterns are never a
    # legitimate agent-issued action; the admin can still run them by hand on the
    # box. (The cred + agent-config backstops above already ran.)
    # A judge session (``ctx.read_only``) is never fast-pathed:
    # its gate mode admits the read tier only, so every command must be
    # classified, an admin's on an admin agent included.
    if ctx.is_admin_agent and roles.is_admin(ctx.role) and not getattr(ctx, "read_only", False):
        floor = _check_readings(command, ctx, native_paths=native_paths, host_asks=host_asks,
                                dangerous_only=True)
        if not floor.allowed:
            return floor
        return PathDecision(allowed=True, permission_tier="admin")

    return _check_readings(command, ctx, native_paths=native_paths, host_asks=host_asks)


# ---------------------------------------------------------------------------
# WebFetch — SSRF prevention
# ---------------------------------------------------------------------------


def _check_webfetch(url: str, ctx: SecurityContext) -> PathDecision:
    """Block WebFetch to private/internal IPs for non-admin agents.

    An external session (a phone caller who is not a platform user) may
    fetch the public web from a compute machine's sandbox, where the netns
    blackholes every private range regardless of what a hostname resolves
    to. On a paired machine there is no netns and this gate sees only literal
    addresses, so external sessions get no WebFetch there at all.
    """
    if ctx.is_admin_agent and roles.is_admin(ctx.role):
        return _ALLOW
    if is_external_ctx(ctx) and not ctx.placement.isolates_with_bwrap:
        return PathDecision(
            False, "WebFetch is not available on external routes on a remote machine",
        )

    try:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname or ""
    except ValueError:
        return PathDecision(False, "WebFetch denied: malformed URL")

    if not hostname:
        return PathDecision(False, "WebFetch denied: no hostname in URL")

    # Check literal hostnames
    if hostname.lower() in _PRIVATE_HOSTNAMES:
        return PathDecision(False, "WebFetch denied: private/internal address")
    for suffix in _PRIVATE_SUFFIXES:
        if hostname.lower().endswith(suffix):
            return PathDecision(False, "WebFetch denied: private/internal address")

    # Check if hostname is an IP address in private ranges.
    # A ValueError means not an IP literal — allow (Anthropic's server-side
    # has its own protections).
    with contextlib.suppress(ValueError):
        ip = ipaddress.ip_address(hostname)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return PathDecision(False, "WebFetch denied: private/internal address")

    return _ALLOW

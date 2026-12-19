"""Which words of a Bash segment are paths: the per-command read and write tables, each
command family's operand rules (copies, grep, pattern-first readers, awk and sed by their
program reader, tee, tar, find, sudo's edit and sysctl's writes), the redirect and
input-redirect targets, and the path-looking tokens of a segment shlex refused."""

import posixpath
import re
import shlex
from typing import NamedTuple

from auth.path_shell_segments import _find_words, sudo_options
from auth.path_shell_words import (
    PROGRAM_COMMANDS,
    command_words,
    expanded_words,
    identity_scope,
    program_effects,
    redirection_files,
    remote_operand,
    rsync_shell_option,
    segment_reading,
)

# ---------------------------------------------------------------------------
# Path extraction categories for Bash commands
# ---------------------------------------------------------------------------

# All positional args are read paths (value-flag values skipped)
_READ_PATH_COMMANDS: set[str] = {
    "cat", "head", "tail", "less", "more", "file", "stat",
    "wc", "md5sum", "sha256sum", "sha1sum",
    "diff", "tree", "du", "readlink", "ls",
    # Analyzable readers — so a casual `sort /users/OTHER/x` is path-checked.
    "sort", "uniq", "cut", "column", "nl", "tac",
    # Readers / transforms — positional args are read paths, so a
    # cross-user `base64 /users/OTHER/x` is gated like `cat`.
    "base64", "base32", "xxd", "od", "hexdump", "strings",
    "cmp", "comm", "join", "paste", "fold", "fmt", "rev",
    # `source FILE` / `. FILE` read + execute a script — gate the file arg as a
    # cross-user read (the execution itself is the interpreter residual, tier
    # "ask"). Only triggers when the segment STARTS with `source`/`.`.
    "source", ".",
}


# All positional args are write paths
_WRITE_PATH_COMMANDS: set[str] = {
    "rm", "rmdir", "touch", "mkdir",
}


# Source/dest: last positional = write, rest = read. An rsync or scp operand
# that names another host (``path_shell_words.remote_operand``) is no path.
_COPY_COMMANDS: set[str] = {"cp", "mv", "ln", "install", "rsync", "scp"}


_REMOTE_COPY_COMMANDS: set[str] = {"rsync", "scp"}


# Copy-family flags whose value is the next token (never a path operand).
_COPY_VALUE_FLAGS: dict[str, set[str]] = {
    "cp": {"-S", "--suffix"},
    "mv": {"-S", "--suffix"},
    "ln": {"-S", "--suffix"},
    "install": {"-S", "--suffix", "-m", "--mode", "-o", "--owner", "-g", "--group"},
    "scp": {"-c", "-D", "-F", "-i", "-J", "-l", "-o", "-P", "-S", "-X"},
    "rsync": {"--rsync-path"},
}


# Of those, the ones whose value is a local file the command reads (scp's
# identity and its ssh config), checked as a read path, separate or fused.
_COPY_READ_VALUE_FLAGS: dict[str, set[str]] = {"scp": {"-F", "-i"}}


# What the copy family's option loop waits for in the next argument.
_EXPECT_TARGET = "target"


_EXPECT_VALUE = "value"


def _read_value(flag: str, value: str) -> str:
    return identity_scope(value) if flag == "-i" else value


# First positional is a pattern (not a path), rest are read paths
_GREP_COMMANDS: set[str] = {"grep", "egrep", "fgrep"}


# Pattern-first readers: the first POSITIONAL is the pattern (jq filter, rg
# regex), the rest are read paths — UNLESS the pattern was supplied via a flag
# (see _PROGRAM_FLAGS_BY_CMD), in which case EVERY positional is a read path.
# awk and sed are read by their program reader (``path_shell_words.program_effects``).
_PROGRAM_FIRST_READ_COMMANDS: set[str] = {"jq", "rg"}


# Flags that SUPPLY the program/pattern (so there is no inline positional one);
# their value is consumed, not treated as a path.
_PROGRAM_FLAGS_BY_CMD: dict[str, set[str]] = {
    "rg":  {"-e", "--regexp", "-f", "--file"},
    "jq":  {"-f", "--from-file"},
}


# Flags whose value is a WRITE path (vs the read-path positionals), e.g.
# `sort -o OUT in.txt` writes OUT.
_WRITE_VALUE_FLAGS_BY_CMD: dict[str, set[str]] = {
    "sort": {"-o", "--output"},
}


# Per-command flags that take a non-path value as the next token.
# Without this table, `head -c 8 file.txt` would parse `8` as a path
# (rejected because no file named "8" exists in the agent's scope), so a
# legitimate `head -c 8` env-introspection command would fail. The fused form
# (`--bytes=8`, `-c8`) is already handled by the existing "starts with
# `-`" skip; this table only needs the SEPARATED form (`-c 8`,
# `--bytes 8`). Add entries as new commands surface this issue.
_VALUE_FLAGS_BY_CMD: dict[str, set[str]] = {
    "head": {"-c", "-n", "--bytes", "--lines"},
    "tail": {"-c", "-n", "--bytes", "--lines"},
    "tree": {"-L", "-P", "-I"},
    "du":   {"-d", "-B", "--max-depth", "--block-size", "--threshold"},
    "stat": {"-c", "--format", "--printf"},
    "diff": {"-x", "--exclude", "-I", "--ignore-matching-lines"},
    "ls":   {"-w", "-T", "--width", "--tabsize", "--block-size"},
    # Readers (skip non-path flag values so e.g. `cut -f 1 file`, `sort -k 2
    # file`, `rg -A 3 PAT path` don't parse the value as a bogus path → deny).
    "sort": {"-k", "-t", "-S", "-T", "--key", "--field-separator",
             "--buffer-size", "--temporary-directory"},
    "uniq": {"-f", "-s", "-w", "--skip-fields", "--skip-chars", "--check-chars"},
    "cut":  {"-d", "-f", "-c", "-b", "--delimiter", "--fields",
             "--characters", "--bytes", "--output-delimiter"},
    "column": {"-c", "-s", "-o", "--columns", "--separator",
               "--output-separator", "--table-columns"},
    "nl":   {"-b", "-d", "-f", "-h", "-i", "-l", "-n", "-s", "-v", "-w"},
    "tac":  {"-s", "--separator"},
    "jq":   {"-L", "--indent", "--arg", "--argjson", "--slurpfile", "--rawfile"},
    "rg":   {"-A", "-B", "-C", "--after-context", "--before-context",
             "--context", "-m", "--max-count", "-g", "--glob", "-t", "--type",
             "-T", "--type-not", "--max-depth", "-M", "--max-columns", "-r",
             "--replace", "-E", "--encoding", "--color", "--colors"},
    # `find` handled separately (positional path BEFORE flags; existing
    # "break on first `-` token" rule covers its many value-flags
    # naturally).
}


def _extract_redirect_targets(segment: str) -> list[str]:
    """The files a segment's redirections write, as bash reads each target
    (``redirection_files``): ``>``, ``>>``, ``>|``, ``&>``, ``&>>``, ``<>``
    and ``>&`` to a word that is no descriptor (``2>&1`` and ``>&-`` write
    none)."""
    return [word.written for word in redirection_files(segment, writing=True)]


def _write_value(arg: str, write_flags: set[str], value_flags: set[str]) -> str | None:
    """The file a write-value flag in ``arg`` names: its value when it is
    written into the token (``-oFILE``, ``-uoFILE``, ``--output=FILE`` and a
    prefix of the long name), ``""`` when it is the next token, None when
    ``arg`` names no such flag. In a run of short flags, a flag that takes a
    value of its own ends the run (``-ko`` gives ``o`` to ``-k``)."""
    if arg.startswith("--"):
        name, sep, value = arg.partition("=")
        if len(name) > 2 and any(f.startswith("--") and f.startswith(name) for f in write_flags):
            return value if sep else ""
        return None
    if not arg.startswith("-") or len(arg) < 2:
        return None
    for i, letter in enumerate(arg[1:], start=2):
        if f"-{letter}" in write_flags:
            return arg[i:]
        if f"-{letter}" in value_flags:
            return None
    return None


def _read_command_paths(cmd_name: str, args: list[str], read_paths: list[str],
                        write_paths: list[str]) -> None:
    """A read command: every positional is a read path but a value flag's
    value; a write-value flag's value (``sort -o FILE``, ``sort -oFILE``) is a
    write path."""
    # Skip the token AFTER a flag that takes a non-path value (e.g.
    # the `8` in `head -c 8 file.txt`). Without this, the `8` gets
    # path-validated and the command is denied. See
    # _VALUE_FLAGS_BY_CMD docstring. A WRITE-value flag (`sort -o FILE`)
    # routes its value to write_paths instead of read_paths.
    value_flags = _VALUE_FLAGS_BY_CMD.get(cmd_name, set())
    write_value_flags = _WRITE_VALUE_FLAGS_BY_CMD.get(cmd_name, set())
    skip_next = False
    write_next = False
    for arg in args:
        if write_next:
            write_next = False
            write_paths.append(arg)
            continue
        if skip_next:
            skip_next = False
            continue
        target = _write_value(arg, write_value_flags, value_flags)
        if target is not None:
            if target:
                write_paths.append(target)
            else:
                write_next = True
            continue
        if arg in value_flags:
            skip_next = True
            continue
        if not arg.startswith("-"):
            read_paths.append(arg)


def _dd_paths(cmd_name: str, args: list[str], read_paths: list[str],
              write_paths: list[str]) -> None:
    """dd: ``if=`` names the file it reads and ``of=`` the file it writes."""
    for arg in args:
        if arg.startswith("if="):
            read_paths.append(arg[3:])
        elif arg.startswith("of="):
            write_paths.append(arg[3:])


def _grep_paths(cmd_name: str, args: list[str], read_paths: list[str],
                write_paths: list[str]) -> None:
    """grep, egrep, fgrep: the first positional is the pattern, the rest are
    read paths."""
    # First positional is the pattern (skip), rest are file paths
    positional = [a for a in args if not a.startswith("-")]
    for p in positional[1:]:
        read_paths.append(p)


def _program_first_paths(cmd_name: str, args: list[str], read_paths: list[str],
                         write_paths: list[str]) -> None:
    """jq, rg: the first positional is the pattern unless a flag names it;
    the other positionals are read paths."""
    # Skip value-flag values; the first POSITIONAL is the pattern UNLESS
    # supplied via a flag (-e/-f), in which case EVERY positional is a read
    # path. (Without value-flag skipping, `rg -A 3 PAT /path` would parse
    # `3`/`PAT` as files and falsely deny; without the flag check,
    # `rg -e PAT /path` would drop `/path`.)
    value_flags = _VALUE_FLAGS_BY_CMD.get(cmd_name, set())
    program_flags = _PROGRAM_FLAGS_BY_CMD.get(cmd_name, set())
    positional = []
    skip_next = False
    pattern_from_flag = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in program_flags:
            pattern_from_flag = True
            skip_next = True  # its value is the pattern/script, not a path
            continue
        if arg in value_flags:
            skip_next = True
            continue
        if not arg.startswith("-"):
            positional.append(arg)
    files = positional if pattern_from_flag else positional[1:]
    read_paths.extend(files)


def _find_paths(cmd_name: str, args: list[str], read_paths: list[str],
                write_paths: list[str]) -> None:
    """find: every folder it searches, as ``_find_words`` reads them."""
    read_paths.extend(_find_words(args).folders)


def _write_command_paths(cmd_name: str, args: list[str], read_paths: list[str],
                         write_paths: list[str]) -> None:
    """A write command: every positional is a write path."""
    for arg in args:
        if not arg.startswith("-"):
            write_paths.append(arg)


def _copy_paths(cmd_name: str, args: list[str], read_paths: list[str],
                write_paths: list[str]) -> None:
    """cp, mv, install, ln, rsync, scp: the sources are read paths, the
    destination (and each source's name under it) a write path; mv's sources
    are writes too. An rsync or scp operand on another host is no path here:
    a remote source is not read and a remote destination not written, but a
    remote source's name still lands under a local destination."""
    # Last non-flag = destination (write), rest = sources (read), unless
    # `-t DIR` / `--target-directory=DIR` names the destination up front
    # (not rsync, where -t is --times). A directory destination receives
    # DEST/<basename of each source>, so that path is write-checked too:
    # the literal DEST alone would let `cp x/settings.json .claude` past
    # the protected-file check. `mv` removes its sources: writes as well.
    value_flags = _COPY_VALUE_FLAGS.get(cmd_name, set())
    read_value_flags = _COPY_READ_VALUE_FLAGS.get(cmd_name, set())
    takes_target = cmd_name not in _REMOTE_COPY_COMMANDS
    positional = []
    target_dir: str | None = None
    dest: str | None
    expect: str | None = None
    options_done = False
    for arg in args:
        if expect is not None:
            if expect == _EXPECT_TARGET:
                target_dir = arg
            elif expect in read_value_flags:
                read_paths.append(_read_value(expect, arg))
            expect = None
            continue
        if options_done or not arg.startswith("-") or arg == "-":
            positional.append(arg)
        elif arg == "--":
            options_done = True
        elif arg in read_value_flags:
            expect = arg
        elif cmd_name == "rsync" and (shell := rsync_shell_option(arg))[0]:
            # The remote shell is a command, checked as one (``find_exec``).
            expect = _EXPECT_VALUE if shell[1] is None else None
        elif arg[:2] in read_value_flags and len(arg) > 2:
            read_paths.append(_read_value(arg[:2], arg[2:]))
        elif takes_target and arg == "--target-directory":
            expect = _EXPECT_TARGET
        elif takes_target and arg.startswith("--target-directory="):
            target_dir = arg.split("=", 1)[1]
        elif arg in value_flags:
            expect = _EXPECT_VALUE
        elif takes_target and not arg.startswith("--") and "t" in arg[1:]:
            # A short cluster: `-t DIR`, `-rt DIR`, `-tDIR`.
            rest = arg[arg.index("t", 1) + 1:]
            if rest:
                target_dir = rest
            else:
                expect = _EXPECT_TARGET
    if target_dir is not None:
        sources, dest = positional, target_dir
    elif len(positional) >= 2:
        sources, dest = positional[:-1], positional[-1]
    else:
        sources, dest = [], (positional[0] if positional else None)
    local = sources
    if cmd_name in _REMOTE_COPY_COMMANDS:
        local = [src for src in sources if not remote_operand(src)]
        if dest is not None and remote_operand(dest):
            dest = None
    read_paths.extend(local)
    if cmd_name == "mv":
        write_paths.extend(sources)
    if dest is not None:
        write_paths.append(dest)
        for src in sources:
            base = posixpath.basename(src.rstrip("/"))
            if base.strip("."):  # no basename for `.` / `..`
                write_paths.append(posixpath.join(dest, base))


def _tee_paths(cmd_name: str, args: list[str], read_paths: list[str],
               write_paths: list[str]) -> None:
    """tee: every positional is a write path."""
    for arg in args:
        if not arg.startswith("-"):
            write_paths.append(arg)


def _mode_owner_paths(cmd_name: str, args: list[str], read_paths: list[str],
                      write_paths: list[str]) -> None:
    """chmod, chown, chgrp: the first positional is the mode or owner, the rest
    are write paths."""
    # First positional is mode/owner, rest are target paths
    positional = [a for a in args if not a.startswith("-")]
    if len(positional) >= 2:
        for p in positional[1:]:
            write_paths.append(p)


def _tar_paths(cmd_name: str, args: list[str], read_paths: list[str],
               write_paths: list[str]) -> None:
    """tar: ``-C DIR`` is a write path, ``-f FILE`` a read path."""
    for i, arg in enumerate(args):
        if arg in ("-C", "--directory") and i + 1 < len(args):
            write_paths.append(args[i + 1])
        elif arg in ("-f", "--file") and i + 1 < len(args):
            read_paths.append(args[i + 1])


def _sudo_edit_paths(cmd_name: str, args: list[str], read_paths: list[str],
                     write_paths: list[str]) -> None:
    """``sudo -e`` and ``sudoedit``: the files it edits are write paths (a
    command sudo runs is judged as its own, ``_unwrap_segment``)."""
    j, mode = sudo_options(args)
    if mode == "edit" or cmd_name == "sudoedit":
        write_paths.extend(args[j:])


# The folder of the kernel's settings that ``sysctl`` reads and writes.
_SYSCTL_ROOT = "/proc/sys"
# sysctl's options whose value is the next argument (a pattern), and the ones
# that load settings from files into the kernel.
_SYSCTL_VALUE_FLAGS = frozenset({"-r", "--pattern"})
_SYSCTL_LOAD_FLAGS = frozenset({"-p", "--load", "--system"})


def _sysctl_paths(cmd_name: str, args: list[str], read_paths: list[str],
                  write_paths: list[str]) -> None:
    """sysctl: a ``key=value`` word (with or without ``-w``) writes the key
    under ``/proc/sys`` (dots or slashes between its parts); ``-p``,
    ``--load`` and ``--system`` write ``/proc/sys`` itself. A key it only
    reads is no path."""
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
            continue
        if arg in _SYSCTL_VALUE_FLAGS:
            skip_next = True
        elif arg.split("=", 1)[0] in _SYSCTL_LOAD_FLAGS or (
                arg.startswith("-") and not arg.startswith("--") and "p" in arg[1:]):
            write_paths.append(_SYSCTL_ROOT)
        elif not arg.startswith("-") and "=" in arg:
            key = arg.split("=", 1)[0].strip()
            write_paths.append(posixpath.join(_SYSCTL_ROOT, key.replace(".", "/")
                                              if "/" not in key else key.lstrip("/")))


def _extract_path_args(
    cmd_name: str, segment: str
) -> tuple[list[str], list[str]]:
    """Extract (read_paths, write_paths) from a command segment.

    Returns lists of raw path strings needing validation.
    Does NOT extract redirect targets (handled separately).
    """
    words = command_words(segment)
    if words is None:
        return [], []
    return _command_paths(cmd_name, [word.written for word in words], segment)


def _command_paths(cmd_name: str, args: list[str], segment: str) -> tuple[list[str], list[str]]:
    """(read_paths, write_paths) of a command's words, by the command's own
    rules."""
    read_paths: list[str] = []
    write_paths: list[str] = []

    # --- Command-specific path extraction ---

    if cmd_name in _READ_PATH_COMMANDS:
        _read_command_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name in _GREP_COMMANDS:
        _grep_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name in _PROGRAM_FIRST_READ_COMMANDS:
        _program_first_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name == "find":
        _find_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name in _WRITE_PATH_COMMANDS:
        _write_command_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name in _COPY_COMMANDS:
        _copy_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name in PROGRAM_COMMANDS:
        # awk and sed: the input files (written by sed's -i), and the files
        # the program itself reads and writes.
        effects = program_effects(cmd_name, segment)
        (write_paths if effects.in_place else read_paths).extend(effects.operands)
        read_paths.extend(effects.reads)
        write_paths.extend(effects.writes)
    elif cmd_name == "tee":
        _tee_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name in ("chmod", "chown", "chgrp"):
        _mode_owner_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name == "tar":
        _tar_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name in ("sudo", "sudoedit"):
        _sudo_edit_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name == "sysctl":
        _sysctl_paths(cmd_name, args, read_paths, write_paths)
    elif cmd_name == "dd":
        _dd_paths(cmd_name, args, read_paths, write_paths)

    return read_paths, write_paths


def _extract_input_redirects(segment: str) -> list[str]:
    """The files a segment's redirections read (``<`` and ``<>``), as bash
    reads each target; a heredoc and a here-string read none."""
    return [word.written for word in redirection_files(segment, writing=False)]


_PATH_TOKEN_PREFIXES = ("/", "~", "./", "../")


def _path_looking_tokens(segment: str) -> list[str]:
    """The tokens of a segment shlex refused that could be paths: every
    whitespace-delimited word with a path prefix (surrounding quotes and a
    dangling backslash stripped) plus every redirect target. The direction
    is unknown, so the caller checks them all as writes."""
    found: list[str] = []
    for word in segment.split():
        tok = word.strip("'\"").rstrip("\\")
        if tok.startswith(_PATH_TOKEN_PREFIXES):
            found.append(tok)
    found.extend(_extract_redirect_targets(segment))
    found.extend(_extract_input_redirects(segment))
    return found


# A redirection's operator as shlex leaves it at a word's head: alone, its
# file the next word, or with its file in the same word.
_REDIRECTION = re.compile(r"\d*(?:<<<|<<-|<<|<>|<&|>>|>\||>&|&>>|&>|<|>)")


def shlex_words(segment: str) -> list[str] | None:
    """A segment's words as shlex splits it, past its ``KEY=value`` words,
    the command's name first, each word's brace group expanded where the word
    alone reads as one; None when shlex cannot split it. The guard for a
    segment the word reader does not read: the check read every command's
    words this way before that reader, a ``#`` as a letter."""
    try:
        tokens = shlex.split(segment)
    except ValueError:
        return None
    while tokens and "=" in tokens[0] and tokens[0].split("=", 1)[0].isidentifier():
        tokens = tokens[1:]
    words = tokens[:1]
    for token in tokens[1:]:
        read = segment_reading(token) if "{" in token else None
        expanded = expanded_words(read.words[0]) if read is not None and len(read.words) == 1 else None
        words.extend(word.written for word in expanded) if expanded else words.append(token)
    return words


class UnreadPaths(NamedTuple):
    """What a segment the word reader does not read names: its command's
    name, and the paths it reads and writes."""
    name: str
    reads: list[str]
    writes: list[str]


def unread_paths(segment: str) -> UnreadPaths:
    """A segment the word reader does not read: every word with a path prefix
    and every redirection's file, judged as written (``_path_looking_tokens``),
    and, where shlex splits the text, its command's name, its paths by the
    command's own rules (``_command_paths``) and each redirection's file. A
    command that hands a command on (awk and sed among them) never gets here:
    such a segment is refused (``path_shell._unread_command_refusal``)."""
    words = shlex_words(segment) or [""]
    args: list[str] = []
    reads: list[str] = []
    writes: list[str] = []
    pending = ""
    for word in words[1:]:
        operator = _REDIRECTION.match(word)
        if pending or operator is not None:
            if pending:
                op, file, pending = pending, word, ""
            else:
                assert operator is not None
                op, file = operator.group(), word[operator.end():]
                pending = "" if file else op
            if not file or "<<" in op or (op.endswith("&") and (file.isdigit() or file == "-")):
                continue
            if "<" in op:
                reads.append(file)
            if "<" not in op or op.endswith("<>"):
                writes.append(file)
        else:
            args.append(word)
    name = words[0].rsplit("/", 1)[-1]
    if name:
        command_reads, command_writes = _command_paths(name, args, segment)
        reads.extend(command_reads)
        writes.extend(command_writes)
    return UnreadPaths(name, reads, [*_path_looking_tokens(segment), *writes])

"""Path role resolution for MCP path env vars.

MCPs declare path-bearing env vars in their manifest's ``path_env`` field,
mapping env var names to predefined role names. The framework auto-resolves
each role to a sandbox-style virtual path (e.g. ``/users/{u}/workspace``)
based on the session's user/agent scope and the user's access level
(viewer/manager/admin). The sandbox-style value is then translated to a real
filesystem path by:

- **Local sandbox**: bwrap mount namespace (already in place)
- **Remote satellite**: ``satellite/path_translator.py`` rewrites to the
  satellite's ``{agent_dir}/...`` paths before the MCP subprocess spawns

This is the single source of truth for "where should this MCP write/read
files in this session". MCP authors declare a role and never have to think
about user-vs-agent scope, viewer-vs-manager, or local-vs-remote target.

A ``path_env`` entry is one of two shapes:

- **Shorthand single-role** — the entry is ``{"role": ..., "subpath": ...}``.
- **Multi-value** — ``{"values": [{"role": ...}, ...], "join": ":"}``. Each
  entry resolves independently; empty resolutions are dropped before the
  remaining values are joined with ``join``. Used for allowlist-style env
  vars (``ALLOWED_FILE_DIRS`` etc.) that need to mirror the full set of
  bwrap mount roots accessible in this session.
"""

from __future__ import annotations

import fnmatch
import functools
import posixpath
import re
from pathlib import Path

from auth.roles import OWNER_TIER, WORKSPACE_TIER
from core import layout
from core.layers.codex import session_text
from core.sandbox import sandbox_render, session_config_dir as _session_config_dir

# Literal token left in path values for session-scoped roles. Expanded at
# subprocess-spawn time by the bwrap launcher (local) and the satellite
# path translator (remote) — both have ``session_id`` available there.
SESSION_ID_TOKEN = "{session_id}"


# ---------------------------------------------------------------------------
# OAuth token protection
# ---------------------------------------------------------------------------

def is_protected_credentials_path(path: Path | str) -> bool:
    """Return True if any segment of ``path`` is one of the folder names
    earlier releases gave a session's OAuth token copies
    (``mcp_registry.get_protected_credentials_subpaths``).

    Used by both the dashboard file API and the agent permission hook to
    refuse what those releases may have left on a disk.

    Robust against:
      * Relative paths (split on '/' OS-independently via ``pathlib``)
      * Absolute paths
      * Path traversal — caller should ``.resolve()`` first when comparing
        against a known-trusted prefix; this function just inspects the
        segments as given.
      * Empty / falsy input (returns False)
      * Lookalike folder names — only EXACT subpath matches count, so
        ``my-design-tokens/`` is safe while ``google-tokens/`` is
        protected. The set is a frozen list of names, not a glob pattern.
      * A name in another case, on every system (``_folded``)
    """
    if not path:
        return False
    # Lazy import: mcp_registry imports from this module, would cycle.
    from services.mcp import mcp_registry

    protected = mcp_registry.get_protected_credentials_subpaths()
    if not protected:
        return False
    try:
        parts = _folded(Path(str(path)).parts)
    except (TypeError, ValueError):
        return False
    return not {name.casefold() for name in protected}.isdisjoint(parts)


def _folded(parts: tuple[str, ...]) -> tuple[str, ...]:
    """``parts`` without their case: the disks of Windows and of most Macs
    open a protected folder by any case of its name, and on a disk that keeps
    case the twin is an odd name nobody loses by its refusal. Never a scope
    root's own name (``_at_scope_root``): a Mac's and a Windows computer's
    ``/Users/<name>`` is the person's home, not the agent's ``users``, and a
    twin of a root inside the agent's tree is no place of the session."""
    return tuple(folded_name(part) for part in parts)


def folded_name(name: str) -> str:
    """One name without its case. Upper case first: Windows folds the dotless
    i onto i, which ``casefold`` alone leaves. Unicode's other forms of a
    letter (a composed one, a character a disk drops) are not folded."""
    return name.upper().casefold()


def command_references_protected_path(command: str) -> bool:
    """Substring-match a bash command for the protected folder names.

    Catches the common ``cat /workspace/google-tokens/x.json`` /
    ``cp .../google-tokens/...`` shapes used in prompt-injection
    payloads. Does NOT defeat variable-indirection obfuscation
    (``X=google-tokens; cat $X/x.json``) — accepted residual; a
    determined attacker with full bash already lives inside the
    agent's bwrap and could exfiltrate via legitimate OAuth tool
    calls anyway.

    Boundaries: each subpath must appear preceded by a non-word
    boundary (``/`` ``\\`` ``"`` ``'`` whitespace or start) so a folder
    legitimately named ``my-google-tokens-stuff`` (substring match)
    doesn't trigger.
    """
    if not command:
        return False
    from services.mcp import mcp_registry
    protected = mcp_registry.get_protected_credentials_subpaths()
    if not protected:
        return False
    import re as _re
    for sub in protected:
        # Match the subpath as a complete path component: preceded by
        # path-segment-or-quote boundary, followed by '/' or end-of-arg.
        pattern = (
            r'(?:^|[\s/\\"\'=])'  # boundary before
            + _re.escape(sub)
            + r'(?:/|$|[\s"\']\s*)'  # boundary after
        )
        if _re.search(pattern, command, _re.IGNORECASE):
            return True
    return False


# ---------------------------------------------------------------------------
# Agent-config protection — the agent's OWN session config files
# ---------------------------------------------------------------------------

# The platform's own hook and interceptor scripts, copied into every
# session's ``.claude`` / ``.codex`` dir, executable, and run on every tool
# call: writable, they would let an agent remove the permission authority
# for the rest of the session (no bwrap behind it on a satellite). The same
# set the sandbox binds read-only over them (``SandboxBuilder._hook_file_binds``).
_HOOK_SCRIPTS = frozenset(_session_config_dir.BOUND_SCRIPTS)
_CODEX_SECRET_FILES = frozenset({"config.toml", "auth.json"})


def is_protected_agent_config_path(path: Path | str, *, writing: bool = False) -> bool:
    """True if ``path`` is a platform-generated CLI config file carrying THIS
    session's own secrets — the broker capability token (``OTO_MCP_FETCH_TOKEN``),
    the swapped-in HTTP bearer (local), the session JWT (``PROXY_API_KEY``),
    the Codex model token (``auth.json``), and instance-config field values —
    or, for a WRITE, one of the files the permission system itself runs from.

    Matched: ``.claude/*.json``, the names Claude Code declares as a session's
    own (``SessionHomeSpec.own_files``: the account record's backups, with all
    their folder holds) and ``.codex/{config.toml,auth.json}`` located at
    a session SCOPE ROOT — i.e. the ``.claude``/``.codex`` dir sits directly under
    ``users/<u>/``, ``workspace/`` or ``knowledge/`` (where the platform points
    ``CLAUDE_CONFIG_DIR``/``CODEX_HOME``), or directly under ``/tmp``, the
    sandbox's ``HOME`` (``/tmp/.claude.json`` included), in case a CLI ever
    falls back to it. With ``writing`` the set widens to the scope-root dir
    itself and EVERY direct child of it, plus a package's ``__init__`` one
    level down: the hook scripts run as ``python3 <dir>/permission_gate.py``,
    which puts ``<dir>`` first on ``sys.path``, so a planted ``json.py`` (or
    ``json/__init__.py``) there would run inside the gate; and a directive
    file there (``CLAUDE.md``, ``AGENTS.md``) is read by every session the
    dir configures. Everything under a scope-root ``.claude/dev-mods`` (or
    ``.codex/dev-mods``: the rule needs no engine branch) is a write too: Claude Code 2.1.287+ loads a mod Claude writes there after a
    hot-reload prompt, and a mod's handlers run ahead of the platform's
    gate. A ``.claude``/``.codex``
    nested deeper (e.g. ``workspace/<repo>/.claude/settings.json``) is NOT
    matched, so an agent working on a repo that itself uses Claude Code /
    Codex can still read and edit that repo's config — those files hold none
    of the session's secrets and run none of its hooks.

    Prompt-injection / casual-read defense: blocks "read your own config
    and paste the token in chat" plus accidental reads via Read / cat / grep /
    MCP path-args. NOT a malicious-MCP boundary — a native same-uid MCP can
    ``open()`` the file directly, unmediated by path policy (everything in
    one session shares a single trust domain).

    The folder and what is below it are compared without their case
    (``_folded``). Handles Path or str (host, sandbox-virtual, or satellite-absolute form); callers
    should ``.resolve()`` host paths first.
    """
    if not path:
        return False
    try:
        parts = Path(str(path)).parts
    except (TypeError, ValueError):
        return False
    if len(parts) < 2:
        return False
    low = _folded(parts)
    dotdir, name = low[-2], low[-1]
    if dotdir == "tmp" and name == ".claude.json":
        return len(parts) == 3 and parts[0] == "/"
    if _in_session_home(parts, writing=writing):
        return True
    for i in range(len(parts) - 2):
        if low[i] == _STATE_DIRS[0] and low[i + 1] in _store_names() and _at_scope_root(parts[:i]):
            return True
    if writing:
        if name in _STATE_DIRS:
            return _at_scope_root(parts[:-1])
        for i in range(len(parts) - 2):
            if (((low[i] in _STATE_DIRS and low[i + 1] == _DEV_MODS_DIR)
                 or (low[i] == _STATE_DIRS[1] and low[i + 1] == _RULES_DIR))
                    and _at_scope_root(parts[:i])):
                return True
        if (len(parts) >= 3 and low[-3] in _STATE_DIRS and name.startswith("__init__.")
                and _at_scope_root(parts[:-3])):
            return True
        return dotdir in _STATE_DIRS and _at_scope_root(parts[:-2])
    if dotdir == ".claude":
        if not name.endswith(".json") and name not in _store_names():
            return False
    elif dotdir == ".codex":
        # A session's own files and a thread's record: its text and tool
        # tokens, guarded as config.toml is.
        if name not in _CODEX_SECRET_FILES and not session_text.is_session_file(name):
            return False
    else:
        return False
    return _at_scope_root(parts[:-2])


_STATE_DIRS = (".claude", ".codex")


def is_shell_startup_file(path: Path | str, home: str = "") -> bool:
    """``path`` names a file a shell an engine starts reads before every
    command, in a home (``~``, ``$HOME``, ``/tmp`` the sandbox's, ``/root``,
    ``/var/root``, ``/home/<name>``, ``/Users/<name>``, and ``home``, the one
    the placement names): a write to it asks at least. zsh's files count in
    ``.config/zsh`` of a home too, the common place its ``ZDOTDIR`` names.
    The path is read as the shell resolves it, its ``..`` taken out, a glob
    in its last part matched against the names (``_glob_names``), and the
    name without its case. Not read: a file such a file sources, a path
    relative to the home folder, a ``ZDOTDIR`` elsewhere, a glob in a folder
    of the path, and a glob that matches only with ``dotglob`` set."""
    try:
        parts = Path(posixpath.normpath(str(path))).parts
    except (TypeError, ValueError):
        return False
    if len(parts) < 2:
        return False
    low = _folded(parts)
    for name in _glob_names(low[-1]):
        name = name.removesuffix(".zwc")
        if name in _STARTUP_NAMES and (_a_home(low[:-1], home) or (
                name in _ZSH_NAMES and low[-3:-1] == (".config", "zsh") and _a_home(low[:-3], home))):
            return True
        if (name.endswith("profile.ps1") and len(low) >= 4 and low[-2] == "powershell"
                and low[-3] == ".config" and _a_home(low[:-3], home)):
            return True
    return False


def _glob_names(part: str) -> list[str]:
    """Every startup file name a glob in a path's last part can match, as bash
    matches a file name (a leading dot matched only by a dot written first;
    ``[^x]`` is bash's ``[!x]``; a class in brackets is read as any one
    character), or ``part`` itself: ``.bashr[c]`` and ``.b*`` write
    ``.bashrc`` when it is there. A part longer than ``_GLOB_PART_MAX`` is no
    name's own spelling: it is taken to match every name, and no pattern is
    built from it."""
    if not any(c in part for c in "*?["):
        return [part]
    if len(part) > _GLOB_PART_MAX:
        return list(_GLOB_NAMES)
    pattern = _BRACKET_CLASS.sub("?", part).replace("[^", "[!")
    return [name for name in _GLOB_NAMES
            if fnmatch.fnmatchcase(name, pattern) and (part[:1] == "." or name[:1] != ".")] or [part]


def _a_home(low: tuple[str, ...], home: str = "") -> bool:
    if len(low) == 1:
        return low[0] in _HOME_WORDS
    if low[0] != "/":
        return False
    if home and low == _folded(Path(posixpath.normpath(home)).parts):
        return True
    return low[1:] in ((_TMP_DIR,), ("root",), ("var", "root")) or (len(low) == 3 and low[1] in ("home", "users"))


def _in_session_home(parts: tuple[str, ...], *, writing: bool) -> bool:
    """A session's home in a scope's state dir (``core/sandbox/session_home``:
    ``<scope root>/.claude/own/<id>/``) holds that session's sign-in, its
    account record and its settings: every direct file of a home, and all
    below a name the engines declare there (the account record's backups),
    is guarded for reads and writes, and a home itself for a write (``own`` is a direct
    child of the state dir, guarded below). The engine reads its mods from
    the home's ``dev-mods``, so everything under it is a write, as under the
    store's. The home's links reach the store's folders (the conversations,
    the skills), under their own rules."""
    from core.sandbox import session_home
    low = _folded(parts)
    for i in range(len(parts) - 2):
        if low[i] in _STATE_DIRS and low[i + 1] == session_home.OWN and _at_scope_root(parts[:i]):
            rest = low[i + 2:]
            if not session_home.valid_id(rest[0]):
                return False
            if len(rest) == 2 or (writing and len(rest) == 1) or (len(rest) > 2 and rest[1] in _home_names()):
                return True
            return writing and rest[1] == _DEV_MODS_DIR
    return False


@functools.cache
def _home_names() -> frozenset[str]:
    """The names the engines declare as a session's own in its home
    (``SessionHomeSpec.own_files``), without their case: a folder's name
    with all it holds."""
    return frozenset(folded_name(name) for name in _declared_names())


@functools.cache
def _store_names() -> frozenset[str]:
    """The names Claude Code declares as a session's own, which a session
    that runs from its scope's ``.claude`` folder (the platform's own
    sandbox makes no home) keeps there: guarded there as in a home."""
    return frozenset(folded_name(name) for name in _declared_names(claude_only=True))


def _declared_names(*, claude_only: bool = False) -> list[str]:
    from core.layers.cli.layer import _CLI_CAPABILITIES
    from core.layers.codex.capabilities import _CODEX_CAPABILITIES
    engines = (_CLI_CAPABILITIES,) if claude_only else (_CLI_CAPABILITIES, _CODEX_CAPABILITIES)
    return sorted({name for caps in engines if caps.auth.session_home is not None
                   for name in caps.auth.session_home.own_files})


# Where Claude Code 2.1.287+ keeps the mods Claude writes during a session
# (judged under either state dir: the rule needs no engine branch).
_DEV_MODS_DIR = "dev-mods"
# A scope's Codex store's ``rules`` folder: a Codex session's home links
# it, and Codex reads its ``default.rules`` to let a command skip its own
# approval and sandbox. Written by Codex itself, never through a tool.
# Claude Code's folder of that name holds instructions and no home links it:
# it keeps the role matrix.
_RULES_DIR = "rules"

# The files a shell an engine starts reads before it runs a command, in the
# person's home (``is_shell_startup_file``): the render's one list (bash's,
# zsh's and POSIX sh's login file), and their compiled ``.zwc``.
# PowerShell's profiles stand under ``.config/powershell``.
_STARTUP_NAMES = frozenset(sandbox_render.HOME_STARTUP_FILES)
_HOME_WORDS = frozenset({"~", "$home", "${home}"})
# A glob longer than this in a path's last part is taken to match every name
# below: a startup file's name is short, and the matcher looks for a closing
# bracket from each opening one.
_GLOB_PART_MAX = 256
# A bracket that holds a class (``[[:alpha:]]``), read as any one character.
_BRACKET_CLASS = re.compile(r"\[[^\]]*\[:[a-z]+:\][^\]]*\]")

# The names a glob in a path's last part is matched against: the startup
# files, their compiled forms and PowerShell's two profile names.
_GLOB_NAMES = (*sorted(_STARTUP_NAMES), *sorted(n + ".zwc" for n in _STARTUP_NAMES), "profile.ps1",
               "microsoft.powershell_profile.ps1")

# zsh's own startup files, read from its ``ZDOTDIR`` when one is set.
_ZSH_NAMES = frozenset(sandbox_render.ZSH_STARTUP_FILES)


# The scope roots that are no mount of a person's or the agent's folder: the
# sandbox's HOME, an outside caller's own folder in the sandbox, and on disk
# an outside caller's tree, ``externals/<channel>/<id>`` or
# ``externals/<channel>/_ephemeral/<session>``.
_TMP_DIR = "tmp"
_CALLER_DIR = "caller"
_EXTERNALS_DIR = "externals"
_EXTERNAL_DEPTHS = (2, 3)


def _at_scope_root(before: tuple[str, ...]) -> bool:
    """Whether a ``.claude``/``.codex`` dir under ``before`` is a session's
    own (a scope root), not one nested in a repo under workspace/ (a
    third-party config, secret-free)."""
    if not before:
        return False
    if before[-1] in (layout.WORKSPACE, layout.KNOWLEDGE):
        return True
    if len(before) >= 2 and before[-2] == layout.USERS:  # users/<username>/.<dir>
        return True
    if before == ("/", _TMP_DIR):  # the sandbox HOME
        return True
    # An external caller's tree — CLAUDE_CONFIG_DIR / CODEX_HOME of a phone
    # session that is not a platform user: sandbox-virtual ``/caller/.<dir>``,
    # host ``externals/<channel>/<id>/.<dir>`` or the ephemeral
    # ``externals/<channel>/_ephemeral/<session>/.<dir>``.
    if before[-1] == _CALLER_DIR and len(before) <= 2:
        return True
    if _EXTERNALS_DIR in before:
        rest = before[before.index(_EXTERNALS_DIR) + 1:]
        if len(rest) in _EXTERNAL_DEPTHS:
            return True
    return False


# ---------------------------------------------------------------------------
# The agent's checks folder — changed only by a person
# ---------------------------------------------------------------------------

#: What a write into the agent's checks folder is told.
AGENT_CHECKS_REFUSED = "A check changes only through a card in the chat or the agent's Checks page."


def is_agent_checks_path(path: Path | str, agent_dir: Path | str, *, with_parent: bool = False) -> bool:
    """True for the agent's checks folder (``config/checks``,
    ``services/checks/documents.py``) and anything below it, anchored at the
    sandbox's root (``/config/checks``) or at ``agent_dir``, the agent's own
    folder in the form of the place that judges: the platform's resolved
    ``AGENTS_DIR/<agent>``, a computer's ``<agents_dir>/<agent>`` (``""``:
    the sandbox's form alone). A write INTO the ``config`` folder that names
    no check is no match: a shell's copy or extraction names its target
    folder. ``with_parent`` adds the ``config`` folder itself, for the sync,
    where a change at that name replaces the folder that holds the checks.
    A ``config/checks`` anywhere else, a project's in a workspace, is no
    match, and so is a relative path. Either slash separates, as on Windows,
    and the case is folded (``_folded``). Asked for a write alone: a read of
    a check stays open."""
    if not path:
        return False
    from services.checks.documents import CHECKS_DIR_NAME
    folder = _folded((layout.CONFIG, CHECKS_DIR_NAME))
    parts = _anchored_parts(path)
    for base in (("/",), _anchored_parts(agent_dir) if agent_dir else ()):
        if base and parts[:len(base)] == base:
            rest = parts[len(base):]
            if rest[:2] == folder or (with_parent and rest == folder[:1]):
                return True
    return False


def _anchored_parts(path: Path | str) -> tuple[str, ...]:
    """``path``'s parts without their case, either slash a separator and its
    dots folded by text; an absolute path's first part is ``/`` (a drive's
    letter is a Windows path's first part)."""
    text = str(path).replace("\\", "/")
    parts = _folded(tuple(p for p in posixpath.normpath(text).split("/") if p))
    return ("/", *parts) if text.startswith("/") else parts


def in_session_state_dir(path: Path | str) -> bool:
    """True for a scope-root ``.claude``/``.codex`` dir or anything under it:
    the engines' own state (the subscription login, the MCP config with the
    session token, the hook scripts), which the files API serves to nobody."""
    if not path:
        return False
    parts = Path(str(path)).parts
    return any(part in _STATE_DIRS and _at_scope_root(parts[:i])
               for i, part in enumerate(_folded(parts)))


#: The answer to a write beneath a ``.git`` part of an agent's folder.
GIT_PART_REFUSED = "OtoDock does not write into a folder named .git."


def git_part(path: Path | str) -> bool:
    """True for a path with a part named ``.git`` at any depth, in any case
    and with any trailing dots or spaces (which Windows drops): a
    repository's own folder, which no server writer creates or writes
    beneath. ``.gitignore`` and ``x.git`` are no such part."""
    if not path:
        return False
    return any(folded_name(part).rstrip(". ") == ".git" for part in _BG_PATH_SPLIT.split(str(path)))


def git_parts_of(_rel_dir: str, names: list[str]) -> list[str]:
    """The names of one folder that are ``.git`` parts: a tree copy's
    ``ignore`` (``safe_fs.copytree_beneath``), which leaves them out."""
    return [n for n in names if git_part(n)]


_BG_PATH_SPLIT = re.compile(r"[\\/]+")


def is_claude_bg_output_path(path: Path | str, session_id: str) -> bool:
    """True for THIS session's Claude Code CLI background-command output file.

    The CLI writes ``run_in_background`` Bash output to
    ``$HOME/claude-<uid>/<cwd-hash>/<session>/tasks/<id>.output``. Under the
    sandbox's ``HOME=/tmp`` that's ``/tmp/claude-1000/.../tasks/<id>.output``
    (Linux); on a satellite it's ``…/AppData/Local/Temp/claude/…/tasks/<id>.output``
    (Windows) or the macOS ``$TMPDIR`` equivalent. Structural match: a
    ``claude``/``claude-*`` segment, then ``session_id`` as a later segment,
    then a ``tasks`` segment, and a ``.output`` suffix, so it holds across
    OSes (and raw vs forward-slash forms). The session-id equality is the
    capability, as in ``is_session_runtime_path``: another session on the
    same host (another platform user on a shared-admin satellite) can never
    name this session's UUID, so the carve admits only the caller's own
    ephemeral task output. An empty id matches nothing. Callers MUST still
    run the credential / agent-config / cross-user denies first; this only
    widens, never narrows.
    """
    sid = (session_id or "").lower()
    if not sid:
        return False
    parts = [p.lower() for p in _BG_PATH_SPLIT.split(str(path)) if p]
    if not parts or not parts[-1].endswith(".output"):
        return False
    try:
        claude_i = next(i for i, p in enumerate(parts)
                        if p == "claude" or p.startswith("claude-"))
        sid_i = parts.index(sid, claude_i + 1)
    except (StopIteration, ValueError):
        return False
    return "tasks" in parts[sid_i + 1:-1]


def is_session_runtime_path(
    path: Path | str, root: str, session_id: str, *,
    case_insensitive: bool = False,
) -> bool:
    """True when ``path`` lies inside THIS session's Claude-CLI runtime tree.

    The tree is ``<root>/<cwd-slug>/<session_id>/…`` — scratchpad and
    background-task outputs. ``root`` is the CLI's per-user runtime root
    (``<tempdir>/claude-<uid>``: reported by a satellite's capabilities
    probe) and ``session_id`` must appear as a path segment below it —
    the root itself is not the tree. The session-id equality is the
    capability: another session (another platform user on a shared-admin
    satellite, another sandbox on the proxy) can never name this session's
    UUID. Forward- and back-slash forms match; ``case_insensitive`` is for
    Windows / macOS roots. Widening-only — callers MUST run the credential /
    agent-config / cross-user / ``.env`` denies first.
    """
    if not root or not session_id:
        return False
    c = str(path).replace("\\", "/").rstrip("/")
    p = str(root).replace("\\", "/").rstrip("/")
    if case_insensitive:
        c, p = c.lower(), p.lower()
    if not p or not (c == p or c.startswith(p + "/")):
        return False
    rel = c[len(p):].strip("/")
    if not rel:
        return False
    return session_id.lower() in rel.split("/")


# Scope-root-anchored match for the raw-command backstop below — same boundary
# as ``is_protected_agent_config_path`` (a repo's nested ``.claude``/``.codex``
# config is NOT matched), so the two never diverge. The raw text cannot tell
# a read from a write, so it carries the WRITE set: a Bash reference to a
# hook script is refused in both directions. Anything under a state dir's
# ``own`` (the sessions' homes, each with its sign-in) is refused whole.
_HOOK_SCRIPTS_ALT = "|".join(re.escape(s) for s in sorted(_HOOK_SCRIPTS))
_AGENT_CONFIG_CMD_RE = re.compile(
    r'(?:^|[\s/\\"\'=])'                                   # boundary before
    r'(?:(?:users/[^/\s"\']+|workspace|knowledge|tmp)/'    # session scope root
    # The folder and what is below it in any case, the scope root as written.
    r'(?i:\.(?:claude/(?:[^/\s"\']*\.json|(?:dev-mods|own)(?:/[^\s"\';|&)<>]*)?|' + _HOOK_SCRIPTS_ALT + r')'
    r'|codex/(?:config\.toml|auth\.json|hooks\.json|(?:dev-mods|own)(?:/[^\s"\';|&)<>]*)?|'
    + _HOOK_SCRIPTS_ALT + r')))'
    r'|tmp/(?i:\.claude\.json))'                           # the sandbox HOME's own
    r'(?:$|[\s"\';|&)<>])'                                 # boundary after
)


def command_references_protected_agent_config(command: str) -> bool:
    """Raw-text backstop for ``is_protected_agent_config_path``: catch a
    bash command referencing the agent's own scope-root CLI config
    (``users/<u>/.claude/*.json``, ``workspace/.codex/config.toml``, …) or
    the hook scripts and settings the permission system runs from BEFORE
    the admin-on-admin-agent bash fast-path, so the deny is universal —
    mirrors the credentials ``command_references_protected_path`` placement.
    This matches on the RAW command BEFORE any unwrap, so a literal reference
    wrapped in ``bash -c "cat .codex/auth.json"`` / ``$(cat …/auth.json)`` is
    still caught (the path is a substring of the raw command). The accepted
    residual is STRING-ASSEMBLY indirection only (``X=.claude; cat /users/u/$X/
    c.json`` / ``$(printf …)``-assembled paths), which no static regex can
    catch. The exec-env command policy no longer hard-blocks ``eval``/``bash -c``
    (it unwraps + re-checks them), so the boundary here is the raw-string
    regex + the single-trust-domain contract, NOT an allowlist that forbids
    indirection primitives. An ``open()`` from an interpreter (``python3 -c``)
    was always an unguarded indirection channel — the residual is unchanged."""
    if not command:
        return False
    return bool(_AGENT_CONFIG_CMD_RE.search(command))


_GLOB_LETTERS = re.compile(r"([*?\[\]\\])")


def _state_read_globs() -> list[str]:
    """What ``is_protected_agent_config_path`` refuses to read below one
    scope root, in the engine's rule form (a ``*`` is one name, never a
    slash), built from the names the judge and the engines keep: the
    ``.claude/*.json`` files, the ``.codex`` files with a session's secrets
    and its records (``session_text``'s suffixes), and the names the engines
    declare in a session's home (``SessionHomeSpec.own_files``), by name in
    either state dir, Claude Code's also in the store's ``.claude``. The
    engine reads a rule as a folder's too: a declared folder (the account
    record's backups) is refused with all it holds, and no rule names a
    home's other folders, so a file below them (a skill's second file, a
    plan) stays readable. A home's other direct files are the path judge's
    alone."""
    from core.sandbox import session_home
    claude, codex = _STATE_DIRS
    own = _declared_names()
    suffixes = (session_text.PROFILE_SUFFIX, session_text.SESSION_SUFFIX, session_text.RECORD_SUFFIX)
    return [f"{claude}/*.json",
            *(f"{claude}/{name}" for name in _declared_names(claude_only=True) if not name.endswith(".json")),
            *(f"{codex}/{name}" for name in sorted(_CODEX_SECRET_FILES)),
            *(f"{codex}/*{suffix}" for suffix in suffixes),
            *(f"{state}/{session_home.OWN}/*/{name}" for state in _STATE_DIRS for name in own)]


def engine_read_denials(agent_root: str = "") -> list[str]:
    """What the path judge refuses to read in a session's own state, as
    Claude Code's ``Read(...)`` deny rules: the engine then refuses the same
    files on the reads no hook sees (a file a loaded skill names). The rules
    depend on the scope roots alone, so every session of a scope may share
    them (the scope's settings file). ``agent_root`` is the agent's folder on
    a computer, ``<agents_dir>/<agent>``, either slash, a drive letter
    written as the engine writes it (``C:`` becomes ``/c``); ``""`` is the
    sandbox, whose roots are the mount points, an outside caller's folder and
    the sandbox's HOME. A lookalike state folder outside these roots holds no
    secret of a session: the path judge alone refuses it."""
    if agent_root:
        root = re.sub(r"[\\/]+", "/", agent_root).rstrip("/")
        if re.match(r"^[A-Za-z]:", root):
            root = f"/{root[0].lower()}{root[2:]}"
        root = _GLOB_LETTERS.sub(r"\\\1", root)
        roots = [f"{root}/{layout.WORKSPACE}", f"{root}/{layout.KNOWLEDGE}", f"{root}/{layout.USERS}/*",
                 *(f"{root}/{_EXTERNALS_DIR}" + "/*" * depth for depth in _EXTERNAL_DEPTHS)]
        extra: list[str] = []
    else:
        roots = [f"/{layout.WORKSPACE}", f"/{layout.KNOWLEDGE}", f"/{layout.USERS}/*", f"/{_CALLER_DIR}",
                 f"/{_TMP_DIR}"]
        extra = [f"Read(//{_TMP_DIR}/.claude.json)"]
    return [f"Read(/{r}/{g})" for r in roots for g in _state_read_globs()] + extra


# Public role names. Every manifest path_env entry must reference one of
# these. The list is intentionally small — keeping community MCPs aligned
# with platform conventions and avoiding ad-hoc paths.
ROLES = (
    "workspace",
    "user_root",
    "shared_workspace",
    "config",
    "knowledge_dir",
)


# Access levels recognized when resolving role-gated paths.
# ``""`` denotes either an agent-scoped session (no user) or an unknown
# access level — both treated restrictively.
#
# Two distinct tiers (`/config/` is OWNER-ONLY, but `/workspace/`
# is collaborative).
#   - ``WORKSPACE_TIER`` (contributor+editor+manager+admin) gates ``shared_workspace`` —
#     they need the path rendered so MCPs writing to /workspace/ work.
#   - ``OWNER_TIER`` (manager+admin) gates ``config`` — editor/viewer
#     get empty (no /config/ in their session at all).
# Both are the authority's (``auth/roles``).

# Where an external caller's private tree is mounted (one fixed name — a
# session only ever sees its own caller). Owned by external_identity.
_EXTERNAL_HOME = "/caller"


def resolve_role(
    role: str,
    *,
    username: str = "",
    user_role: str = "",
    subpath: str = "",
    force_config: bool = False,
    external: bool = False,
) -> str:
    """Resolve a role name (+optional subpath) to a sandbox-style virtual path.

    ``external`` = an external caller's session WITH a private tree mounted
    at /caller (``core/session/external_identity.py``): ``workspace`` and
    ``user_root`` resolve there, ``shared_workspace`` follows the route role
    like a user session, ``config`` is never offered, credentials stay
    agent-scope. ``username`` is "" on such sessions.

    The return value contains the literal token ``{session_id}`` for
    session-scoped roles; the caller (bwrap launcher or satellite path
    translator) is responsible for expanding it at process-spawn time.

    May return an empty string when the role does not apply to the current
    session (e.g. ``config`` for a viewer, ``user_root`` for an agent-scoped
    task). Callers using multi-value ``path_env`` drop empty values before
    joining; callers using shorthand single-role entries get the empty
    string as-is and SHOULD treat it as "this MCP cannot be configured for
    this session" — but the expectation is that MCPs match a role to their
    scope correctly via the manifest.

    Args:
        role: one of ``ROLES``.
        username: session's username; empty string for agent-scoped sessions
            (tasks/meetings/phone).
        user_role: the user's access level (``"viewer"``, ``"manager"``,
            ``"admin"``, or ``""`` for agent-scoped / unknown). Only the
            ``shared_workspace`` and ``config`` roles consult this — the
            other roles ignore it.
        subpath: optional for
            ``workspace``, ``user_root``, ``shared_workspace`` — appended
            under the role's directory when set. Ignored for ``config``.

    Returns:
        Sandbox-style virtual path (always absolute, leading ``/``) or ``""``.

    Raises:
        ValueError if ``role`` is unknown.
    """
    # Subpath is optional for workspace/user_root/shared_workspace (subdir
    # within the role's directory). Ignored for config.
    sp = subpath.lstrip("/") if subpath else ""

    if role == "workspace":
        if external:
            base = f"{_EXTERNAL_HOME}/{layout.WORKSPACE}"
        else:
            base = layout.virtual_workspace(username)
        return f"{base}/{sp}" if sp else base

    if role == "user_root":
        # User-scoped sessions: the user's own dir (under which workspace,
        # context, .keys, etc. live). An external caller's tree plays the
        # same part. Agent-scoped sessions have no user dir; return empty so
        # multi-value callers drop the entry.
        if external:
            base = _EXTERNAL_HOME
        elif not username:
            return ""
        else:
            base = layout.virtual_user_root(username)
        return f"{base}/{sp}" if sp else base

    if role == "shared_workspace":
        # The agent-shared workspace mount. Available to:
        #   - workspace-tier user-scoped sessions (mounted alongside their
        #     own user dir)
        #   - agent-scoped sessions (the only workspace they have)
        #   - external callers with a private tree, per the route role
        # Viewer user-scoped / viewer external: no access; return empty.
        if external:
            if user_role not in WORKSPACE_TIER:
                return ""
            base = layout.V_WORKSPACE
        elif not username:
            base = layout.V_WORKSPACE  # agent-scoped
        elif user_role in WORKSPACE_TIER:
            base = layout.V_WORKSPACE
        else:
            return ""
        return f"{base}/{sp}" if sp else base

    if role == "config":
        if external:
            return ""  # never an owner-tier surface for a caller
        # Agent config dir. OWNER-only (manager/admin sessions). Editor +
        # viewer get empty — config is not mounted in their bwrap, not visible
        # in their dashboard tree. config shapes agent BEHAVIOR (prompt, MCP
        # wiring, auto-loaded context) which is owner curation.
        #
        # ``force_config`` is the shared-only path: an owner-tier human chatting
        # with a Shared-only agent mounts in the AGENT scope (``username==""``
        # here), but is still the manager and DOES get /config. The visibility
        # resolver passes ``force_config=config_visible`` so this stays in
        # lock-step with the bwrap mount.
        if force_config or (username and user_role in OWNER_TIER):
            return layout.V_CONFIG
        return ""

    if role == "knowledge_dir":
        # Agent knowledge dir. Central reference library curated by owners
        # (RW for manager/admin; RO for editor/viewer; RO for agent-scope
        # sessions). Universally available — unlike workspace, knowledge
        # reads from the SAME dir regardless of session scope.
        return f"{layout.V_KNOWLEDGE}/{sp}" if sp else layout.V_KNOWLEDGE

    raise ValueError(f"Unknown path role: {role!r}; valid roles: {ROLES}")


def resolve_path_env_entry(
    decl,
    *,
    username: str = "",
    user_role: str = "",
) -> str:
    """Resolve a single ``path_env`` entry (shorthand or multi-value) to a string.

    For shorthand entries (``decl.role`` set), this returns the role's
    resolved path verbatim — possibly the empty string if the role doesn't
    apply to the session.

    For multi-value entries (``decl.values`` non-empty), each item resolves
    independently; empty resolutions are dropped before the remaining items
    are joined with ``decl.join``. If every item resolves empty, the entry
    resolves to the empty string.

    Args:
        decl: a ``PathEnvDecl`` (or dict-shaped raw manifest data).
        username: session's username; empty for agent-scoped sessions.
        user_role: access level; see ``resolve_role``.

    Returns:
        Resolved env var value, possibly empty.
    """
    # Accept either the PathEnvDecl dataclass (production) or a raw dict
    # (tests, ad-hoc). NOTE: don't use hasattr(decl, "values") to distinguish
    # — every dict has a `.values()` method, which would falsely resolve to
    # the builtin instead of a missing values key. Dispatch on isinstance.
    is_dict = isinstance(decl, dict)

    if is_dict:
        raw_values = decl.get("values") or []
    else:
        raw_values = getattr(decl, "values", None) or []

    if raw_values:
        join = decl.get("join") if is_dict else getattr(decl, "join", None)
        if not join:
            join = ":"
        resolved: list[str] = []
        for item in raw_values:
            if isinstance(item, dict):
                item_role = item.get("role", "")
                item_subpath = item.get("subpath", "")
            else:
                item_role = getattr(item, "role", "")
                item_subpath = getattr(item, "subpath", "")
            if not item_role:
                continue
            value = resolve_role(
                item_role,
                username=username,
                user_role=user_role,
                subpath=item_subpath,
            )
            if value:
                resolved.append(value)
        return join.join(resolved)

    if is_dict:
        role = decl.get("role", "")
        subpath = decl.get("subpath", "")
    else:
        role = getattr(decl, "role", "")
        subpath = getattr(decl, "subpath", "")
    if not role:
        return ""
    return resolve_role(
        role, username=username, user_role=user_role, subpath=subpath,
    )


def resolve_path_env(
    path_env: dict,
    *,
    username: str = "",
    user_role: str = "",
) -> dict[str, str]:
    """Resolve every entry in a manifest's ``path_env`` field to env var values.

    Empty resolutions (e.g. ``shared_workspace`` for a viewer) are still
    included as empty-string env vars so the MCP can detect "this scope has
    no value for X" and react accordingly. If you want only non-empty
    values, filter the result.

    Args:
        path_env: dict mapping env var name → ``PathEnvDecl`` (or a raw
            manifest dict).
        username: session's username; empty for agent-scoped sessions.
        user_role: access level (``"viewer"``/``"manager"``/``"admin"``/``""``).

    Returns:
        ``{env_var_name: virtual_path_or_empty}`` ready to inject into MCP env.
        Values may contain the ``{session_id}`` literal token.
    """
    out: dict[str, str] = {}
    for env_var, decl in path_env.items():
        out[env_var] = resolve_path_env_entry(
            decl, username=username, user_role=user_role,
        )
    return out


def get_multi_value_envs(path_env: dict) -> dict[str, str]:
    """Return ``{env_var: separator}`` for every multi-value path_env entry.

    Used by the proxy's start_session payload to tell the satellite which
    env vars to split during translation. See
    ``satellite/path_translator.py::translate_env``.
    """
    out: dict[str, str] = {}
    for env_var, decl in path_env.items():
        if isinstance(decl, dict):
            raw_values = decl.get("values") or []
            if not raw_values:
                continue
            join = decl.get("join") or ":"
        else:
            raw_values = getattr(decl, "values", None) or []
            if not raw_values:
                continue
            join = getattr(decl, "join", None) or ":"
        out[env_var] = join
    return out


def expand_session_id(value: str, session_id: str) -> str:
    """Expand the ``{session_id}`` literal token in a resolved path value.

    Called by:
      - the local bwrap launcher when preparing the agent's session env
      - ``satellite/path_translator.py`` when preparing satellite-spawned MCP env

    Idempotent if the token isn't present.
    """
    if SESSION_ID_TOKEN in value:
        return value.replace(SESSION_ID_TOKEN, session_id)
    return value


def expand_session_id_in_env(env: dict[str, str], session_id: str) -> dict[str, str]:
    """Apply ``expand_session_id`` to every value in an env dict.

    Returns a NEW dict (does not mutate the input). Non-string values are
    passed through unchanged.
    """
    out = dict(env)
    for key, value in list(out.items()):
        if isinstance(value, str):
            out[key] = expand_session_id(value, session_id)
    return out

"""The rules of a manifest: what of an agent's tree a sync lists at all. The dotted
folders it keeps, what an engine's home syncs, the files each host writes for itself,
and the marker-confirmed build folders (``validate_ignore_rules``,
``compiled_ignore_matcher``). And how a manifest's reply is read (``reply_entries``).
Whom a listed path may travel to is ``core/remote/sync``'s.

Standard library and ``layout`` alone: the paired computer's program runs a byte
copy (``satellite/_vendored/sync_rules.py``, ``scripts/sync-satellite-code.sh``),
so both sides list a tree by the same rules.
"""

import fnmatch
import hashlib
import os
import re
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from stat import S_ISLNK

from . import layout

#: The rules' word a manifest names (``rules``): a platform whose own word is
#: another reads an absence in that manifest as unknown, never as a delete.
#: It moves with every table and predicate here that decides what a tree
#: lists, and with nothing else (``test_the_rules_word_moves_with_a_table``
#: holds it): a comment or a docstring leaves it as it is.
RULES = "r3"

# Dotted directories that ARE included in the manifest despite starting
# with ``.``. The default ``not d.startswith(".")`` filter would drop
# every hidden dir; this whitelist is the carve-out for dirs the platform
# legitimately needs to keep in sync with the satellite.
#
# ``.credentials`` is deliberately NOT here: an earlier release may have
# left OAuth token files under it on a satellite's disk, and they must
# never sync up.
#
# - ``.claude`` — Claude Code CLI per-user dir. Mixed authority:
#   ``settings.json`` + the hook scripts are HOST-LOCAL (regenerated at every
#   session start on whichever host runs it — the proxy's
#   ``core/layers/cli/config_dir.ensure_persistent_claude_dir`` for local sessions, the satellite's
#   ``CLISession.start`` / ``_write_cli_hooks`` for remote ones — and the
#   platform copy carries sandbox-internal ``/users/{u}/.claude`` hook paths
#   that are invalid on a satellite; never synced, see
#   ``_CLAUDE_HOST_LOCAL_FILES``). ``projects/<hash>/<sid>.jsonl`` is
#   satellite-authoritative (claude-code writes session state there) and STAYS
#   synced. Including ``.claude`` in the manifest lets the diff see (but not
#   delete — see ``sync/paths.SATELLITE_OWNED_SUBPATHS``) the satellite-authored bits.
# - ``.codex`` — mixed authority for the Codex CLI: ``auth.json`` is
#   platform-authoritative; ``config.toml`` / ``AGENTS.md`` / ``hooks.json``
#   are HOST-LOCAL (regenerated at every session start on whichever host runs
#   it — never synced, see ``_CODEX_HOST_LOCAL_FILES``); ``sessions/`` is
#   satellite-authoritative.
INCLUDE_DOTTED_DIRS = {".claude", ".codex"}

# Under an ENGINE HOME (the ``.claude``/``.codex`` directly under a scope
# root: ``workspace/.claude``, ``users/<u>/.codex``) only the folders a
# person authors sync: the skills, and the CLI's user-level commands,
# agents, output styles and prompts (the home is the CLI's config dir, so
# it reads them under its user setting source). Every other child there is
# the CLI's own: runtime dirs ``_CLI_RUNTIME_CHILD_DIRS`` names and the ones it does
# not (``state``, ``thread-writer-locks``, the ``bin`` wrappers) and direct
# files rewritten per session or per turn (``history.jsonl``,
# ``installation_id``, ``.claude.json``, the model catalog cache). Listed
# by one side only, they were scrubbed at every merge and recreated at the
# next session. A ``.claude``/``.codex`` nested deeper (a repository's
# checked-in project config) keeps the general rules.
_ENGINE_HOME_SYNCED_CHILDREN = {
    ".claude": frozenset({"skills", "commands", "agents", "output-styles"}),
    ".codex": frozenset({"prompts", "skills"}),
}


def _engine_home_children(rel_dir: str, *, folds: bool = False) -> frozenset[str] | None:
    """The synced children of ``rel_dir`` when it is an engine home
    (``workspace/.claude``, ``workspace/.codex``, ``users/<u>/.claude``,
    ``users/<u>/.codex``, agent-relative with forward slashes), else None.
    ``folds``: the folder is on a computer whose file system folds names, so
    its parts are read by layout's rule for names there (``Workspace`` is
    ``workspace``)."""
    parts = [layout.name_on(part, folds=folds) for part in rel_dir.split("/")]
    if len(parts) == 2 and parts[0] == layout.WORKSPACE:
        return _ENGINE_HOME_SYNCED_CHILDREN.get(parts[1])
    if len(parts) == 3 and parts[0] == layout.USERS:
        return _ENGINE_HOME_SYNCED_CHILDREN.get(parts[2])
    return None


def _is_engine_home(rel_dir: str) -> bool:
    return _engine_home_children(rel_dir) is not None


def is_unsynced_engine_home_path(rel_path: str, *, folds: bool = False) -> bool:
    """True for a path under an engine home the allowlist leaves to the host:
    a direct file there, or anything under a child other than its
    ``_ENGINE_HOME_SYNCED_CHILDREN`` (the child itself included). ``folds``
    as ``_engine_home_children``'s."""
    parts = rel_path.replace("\\", "/").split("/")
    for i in (2, 3):
        if len(parts) > i:
            allowed = _engine_home_children("/".join(parts[:i]), folds=folds)
            if allowed is not None:
                return layout.name_on(parts[i], folds=folds) not in allowed
    return False


def is_person_made_engine_file(rel_path: str) -> bool:
    """True for a file inside a folder a person authors under an engine folder
    (``.claude/commands``, ``.codex/prompts`` and the like), at any depth: a
    repository's own included."""
    parts = rel_path.replace("\\", "/").split("/")
    return any(allowed is not None and i + 2 < len(parts) and parts[i + 1] in allowed
               for i, allowed in ((i, _ENGINE_HOME_SYNCED_CHILDREN.get(p)) for i, p in enumerate(parts)))


SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", ".cache", ".mypy_cache", ".pytest_cache"}

# Directories that are immediate children of a ``.claude``/``.codex`` CLI dir and
# hold pure host-local RUNTIME state with zero sync value — session transcripts
# (the satellite-owned ``projects``/``sessions`` resume JSONLs, tens of MB we'd
# otherwise hash every manifest only to skip in the diff), temp dirs, caches,
# shell snapshots, backups. They churn constantly (``.codex/.tmp`` alone can hold
# thousands of files), so they are PRUNED during the walk — never manifested,
# never synced. Under an engine home only a person's own folders sync
# (``_ENGINE_HOME_SYNCED_CHILDREN``).
_CLI_RUNTIME_CHILD_DIRS = frozenset({
    "projects", "sessions",                  # session transcripts (resume state)
    # Claude Code task store (``tasks/<session-id>/<n>.json``) — per-machine
    # runtime state exactly like the transcripts: the CLI keys it by the
    # session id that ``--resume`` keeps, so it must live and die with the
    # host that runs the session, never sync.
    "tasks",
    ".tmp", "tmp", "cache",                  # temp + caches
    "shell-snapshots", "shell_snapshots",    # host-specific shell env
    "backups", "debug", "telemetry", "session-env", "plans",
    # Claude Code plugins dir: ``marketplaces/`` holds cloned marketplace
    # repos (hundreds of docs/examples — pure refetchable cache) and installs
    # are per-machine. Pushing the tree floods a satellite off the socket
    # mid-sync.
    "plugins",
    # Per-session ssh key dirs ($OTO_SSH_KEY_DIR): the public halves each
    # start writes (session_config_dir.materialize_ssh_public_keys), and an
    # earlier release's private files until the boot's sweep removes them.
    # Syncing them would carry those files to every satellite of the agent.
    "ssh",
})


def is_runtime_child(parent_name: str, child_name: str) -> bool:
    """True for a runtime-cruft dir that is an immediate child of an engine
    config dir (``INCLUDE_DOTTED_DIRS``)."""
    return parent_name in INCLUDE_DOTTED_DIRS and child_name in _CLI_RUNTIME_CHILD_DIRS


# The marker of each host's in-flight hook-file writes
# (``core/sandbox/session_config_dir.WRITE_TEMP_MARKER``; the program's
# ``config.WRITE_TEMP_MARKER`` is the same, the engine-contract test).
WRITE_TEMP_MARKER = ".oto-tmp-"


def _is_cli_runtime_cruft_file(parent_name: str, file_name: str) -> bool:
    """True for CLI backup/corrupted state files directly under an engine
    config dir (e.g. ``.claude.json.backup.<ts>``), and for a hook-file
    write's temp there or in its ``bin/`` (``.<name>.oto-tmp-<hex>``) —
    host-local, never synced."""
    if file_name.startswith(".") and WRITE_TEMP_MARKER in file_name:
        return parent_name in INCLUDE_DOTTED_DIRS or parent_name == "bin"
    if parent_name not in INCLUDE_DOTTED_DIRS:
        return False
    return ".backup." in file_name or ".corrupted." in file_name


# Codex app-server keeps per-machine SQLite *runtime state* directly in
# CODEX_HOME — versioned DB families (``state_N``, ``logs_N``, ``goals_N``,
# ``memories_N``, …) plus their ``-wal``/``-shm`` sidecars. Each host — the
# platform AND every satellite — owns its own copies, which every session of
# that host's store shares (``CODEX_SQLITE_HOME``). New DB families appear with
# codex releases, so match EVERY SQLite file directly under ``.codex/`` —
# nothing legitimate to sync is ever SQLite there. These NEVER sync, in EITHER
# direction — excluded from every manifest/snapshot below. This is stronger than
# ``sync/paths.SATELLITE_OWNED_SUBPATHS`` (which only blocks satellite→platform *deletes*):
# the SQLite must also never be pushed platform→satellite.
_CODEX_RUNTIME_GLOBS = ("*.sqlite*",)

# Per-session REGENERATED Codex config — each host writes its own at session
# start (the proxy's ``_write_config_toml`` for local sessions; the satellite
# from the ``start_session`` payload for remote ones, with rewritten paths,
# SENTINEL bearer tokens and broker fetch tokens instead of real secrets).
# Syncing them would copy the platform's ``config.toml`` (its session token
# as ``PROXY_API_KEY`` and in the gateway entries' headers; before the
# credential gateway, a real vendor bearer in ``http_headers``) onto every
# satellite; Windows Defender flagged exactly that file — and ping-ponged
# content between hosts on every session. Host-local, NEVER synced, either
# direction. ``auth.json`` joined after the writeback audit: the
# subscription pool's DB tokens are the source of truth (its own refresh
# worker), both paths regenerate auth.json at session start (local
# ``_write_auth_json``; remote via the ``start_session`` ``auth_json``
# payload), and nothing ever reads the file back — syncing it was redundant
# and could clobber a daemon-refreshed token mid-session. ``models.json`` is
# the per-session model catalog of a local-model session (a host-absolute
# path in config.toml points at it; each host writes its own).
_CODEX_HOST_LOCAL_FILES = frozenset({
    "config.toml", "AGENTS.md", "hooks.json", "auth.json", "models.json",
})

# Per-session REGENERATED Claude Code config — each host writes its own at
# session start (the proxy's ``core/layers/cli/config_dir.ensure_persistent_claude_dir`` for local sessions;
# the satellite's ``CLISession.start`` via ``_write_cli_hooks`` /
# ``_write_hook_scripts`` for remote ones). The platform copy carries
# sandbox-internal hook paths (e.g. ``/users/{u}/.claude/permission_gate.py``)
# that are meaningless on a satellite, which immediately regenerates them with
# its own paths before the CLI launches — so syncing them is at best redundant
# and at worst leaves broken paths if startup is interrupted. Host-local, NEVER
# synced, either direction. Mirrors ``_CODEX_HOST_LOCAL_FILES``. (``projects/`` —
# the session ``.jsonl`` — is satellite-authoritative and STAYS synced.)
_CLAUDE_HOST_LOCAL_FILES = frozenset({
    "settings.json", "permission_gate.py", "tool_result_forwarder.py",
    "subagent_tracker.py", "stop_tracker.py", "stdio_path_interceptor.py",
    "usage_report.py", "mcp-config.json", "system-prompt.md",
    # Claude CLI OAuth credential file. Each host's copy is written by the
    # platform itself — at session start (local: the CLI layer; remote: the
    # satellite from the ``credentials_json`` start payload) and on every
    # rotation by the token fan-out (local write / ``credentials_update``
    # push). Syncing it would ping-pong content between hosts on every
    # rotation and race the dedicated push channel. Mirrors .codex auth.json
    # in _CODEX_HOST_LOCAL_FILES. (``auth.json`` stays excluded too — legacy
    # interactive-TUI login state a stray /login could leave behind.)
    ".credentials.json",
    "auth.json",
})

# The per-session MCP config copies, rewritten at every session start and
# carrying that session's own token and broker fetch tokens: the satellite's
# ``mcp-config-<session_id[:12]>.json`` (0.5.132+), the proxy's
# ``<agent>-<sha256(user_sub)[:12]>-<session_id[:12]>.json``
# (``session_config_dir._session_copy_path``), and the shared names earlier
# releases wrote (``mcp-config.json``, ``<agent>-<sha256(user_sub)[:12]>.json``).
# Host-local like the set above: synced, the proxy would push its local
# session's copies to a satellite and scrub the satellite's own as push-only
# extras.
_CLAUDE_HOST_LOCAL_RE = re.compile(
    r"^(?:mcp-config(?:-[^/]{1,12})?|[A-Za-z0-9._-]+-[0-9a-f]{12}(?:-[^/]{1,12})?)\.json$"
)


def is_host_local_config_name(name: str) -> bool:
    """A file name in an engine home that each host writes its own of at
    session start (``_CLAUDE_HOST_LOCAL_FILES``, ``_CODEX_HOST_LOCAL_FILES``)."""
    return name in _CLAUDE_HOST_LOCAL_FILES or name in _CODEX_HOST_LOCAL_FILES


def is_session_copy_name(name: str) -> bool:
    """A file name of a tool config copy in an engine home
    (``_CLAUDE_HOST_LOCAL_RE``): a session's own, named with the session's
    first twelve characters, or an earlier release's shared one."""
    return bool(_CLAUDE_HOST_LOCAL_RE.match(name))


def is_codex_runtime_state(rel_path: str, is_session_file: Callable[[str], bool]) -> bool:
    """True for host-local ``.codex`` files that never sync in either
    direction: the app-server's per-machine SQLite runtime, the per-session
    regenerated config files (``_CODEX_HOST_LOCAL_FILES``), and a session's
    own Codex files and a thread's record (``is_session_file``: each tree
    keeps ``session_text`` at its own place)."""
    parts = rel_path.replace("\\", "/").split("/")
    if len(parts) < 2 or parts[-2] != ".codex":
        return False
    if parts[-1] in _CODEX_HOST_LOCAL_FILES or is_session_file(parts[-1]):
        return True
    return any(fnmatch.fnmatch(parts[-1], g) for g in _CODEX_RUNTIME_GLOBS)


def _is_claude_runtime_state(rel_path: str) -> bool:
    """True for host-local ``.claude`` config files that must never sync in
    either direction (``_CLAUDE_HOST_LOCAL_FILES``, ``_CLAUDE_HOST_LOCAL_RE``).
    Matches only DIRECT children of ``.claude/`` — so
    ``.claude/projects/<hash>/<sid>.jsonl`` is unaffected."""
    parts = rel_path.replace("\\", "/").split("/")
    if len(parts) < 2 or parts[-2] != ".claude":
        return False
    return parts[-1] in _CLAUDE_HOST_LOCAL_FILES or bool(_CLAUDE_HOST_LOCAL_RE.match(parts[-1]))


def _is_venv_dir(path: Path) -> bool:
    """True if ``path`` is a real Python venv root (contains pyvenv.cfg).
    Lets the manifest skip actual venvs precisely while still syncing a
    workspace dir merely named ``venv``/``bin``/``Scripts`` (no pyvenv.cfg)."""
    try:
        return (path / "pyvenv.cfg").is_file()
    except (OSError, PermissionError):
        return False


# ---------------------------------------------------------------------------
# Sync-ignore rules: marker-confirmed generated-dir exclusion (1.5).
#
# The proxy is the table's SOURCE (``config.SYNC_IGNORE_RULES``, shipped to
# satellites in the auth_result policy handshake; proxies >= 1.5, satellites
# >= 0.5.110) and applies the SAME table to its own per-machine manifest
# walk, or the diff churns. A dir is excluded from every sync surface iff a
# rule MATCHES and no VETO applies:
#   * in-dir marker — the dir's own listing contains a marker entry
#     (``CACHEDIR.TAG`` only with the spec signature; ``CMakeCache.txt``;
#     ``project.assets.json``; dir marker ``meson-info``);
#   * named rule — dir name equals ``rule.dir`` exactly AND a sibling
#     manifest (e.g. ``Cargo.toml`` next to ``target/``) appears in the
#     PARENT's listing;
#   * veto — the dir's OWN top-level listing contains a source manifest
#     (``CMakeLists.txt``, ``package.json``, …) → NEVER excluded. Catches
#     in-tree builds (``cmake .`` drops CMakeCache.txt into the source
#     root). Veto evidence must be files that THEMSELVES SYNC — never
#     ``.git`` (SKIP_DIRS): the platform's copy lacks it, and both walks
#     MUST reach identical decisions or the diff churns.
#
# ALL evidence is evaluated from walk LISTINGS by exact string compare /
# ``fnmatchcase`` — never filesystem probes or case-folding ``fnmatch``:
# the satellite may sit on case-insensitive NTFS while the platform's walk
# runs on Linux, and any decision divergence between the two walks
# misattributes whole trees as deletes.
#
# Rules never fire on the walk root, its depth-1 children, or any dir
# named workspace/config/users (a stray CACHEDIR.TAG written into
# ``workspace/`` must not desync the whole agent).
#
# Table evolution contract: ``version`` stays 1 permanently for proxy-only
# ADDITIVE data edits; any format/semantic change requires a new version
# AND a new SATELLITE_VERSION capability gate (satellites reject unknown
# versions → legacy, so the proxy must then send legacy-computed manifests
# to them too).
# ---------------------------------------------------------------------------

_CACHEDIR_SIG = b"Signature: 8a477f597d28d172789f06886806bc55"
_RULE_PROTECTED_DIR_NAMES = frozenset({layout.WORKSPACE, layout.CONFIG, layout.USERS})
# Validation caps — a compromised/buggy proxy must not be able to ship a
# table that turns every per-turn walk into an O(#rules) CPU sink.
_RULES_MAX_LIST = 64
_RULES_MAX_MARKERS = 16
_RULES_MAX_STR = 128
_RULES_MAX_SERIALIZED = 32 * 1024


def validate_ignore_rules(raw) -> dict | None:
    """Shape-validate a rule table → normalized copy, or None (the caller
    unsets the key → legacy behavior). Never raises. Refuses: unknown
    version, oversized tables (caps above), path separators in any name, and
    named rules WITHOUT sibling evidence (a bare-name rule is exactly the
    false-positive class this design exists to avoid). The satellite runs
    this on the handshake payload; the proxy runs it ONCE on its own
    ``config.SYNC_IGNORE_RULES`` (dev-typo guard) before sending/applying."""
    try:
        if not isinstance(raw, dict) or raw.get("version") != 1:
            return None
        import json as _json
        if len(_json.dumps(raw)) > _RULES_MAX_SERIALIZED:
            return None

        def _name_ok(s) -> bool:
            return (isinstance(s, str) and 0 < len(s) <= _RULES_MAX_STR
                    and "/" not in s and "\\" not in s and s not in (".", ".."))

        def _strs(v) -> list[str]:
            if v is None:
                return []
            if not isinstance(v, list) or len(v) > _RULES_MAX_LIST:
                raise ValueError
            for s in v:
                if not _name_ok(s):
                    raise ValueError
            return list(v)

        markers_raw = raw.get("in_dir_markers") or []
        if not isinstance(markers_raw, list) or len(markers_raw) > _RULES_MAX_MARKERS:
            return None
        markers: list[dict] = []
        for m in markers_raw:
            if not isinstance(m, dict):
                return None
            kind = "file" if "file" in m else ("dir" if "dir" in m else None)
            if kind is None or not _name_ok(m.get(kind)):
                return None
            entry = {kind: m[kind]}
            if m.get("signed"):
                entry["signed"] = True
            markers.append(entry)

        named_raw = raw.get("named") or []
        if not isinstance(named_raw, list) or len(named_raw) > _RULES_MAX_LIST:
            return None
        named: list[dict] = []
        for n in named_raw:
            if not isinstance(n, dict) or not _name_ok(n.get("dir")):
                return None
            siblings = _strs(n.get("siblings"))
            sibling_globs = _strs(n.get("sibling_globs"))
            if not siblings and not sibling_globs:
                return None
            named.append({"dir": n["dir"], "siblings": siblings,
                          "sibling_globs": sibling_globs})

        return {
            "version": 1,
            "in_dir_markers": markers,
            "named": named,
            "veto_files": _strs(raw.get("veto_files")),
            "veto_globs": _strs(raw.get("veto_globs")),
        }
    except (ValueError, TypeError):
        return None


class _IgnoreMatcher:
    """Compiled rule table (see the block comment above). Immutable after
    construction, safe to share across walks."""

    __slots__ = ("file_markers", "signed_markers", "dir_markers", "named",
                 "veto_files", "veto_globs")

    def __init__(self, rules: dict):
        file_m: set[str]
        signed_m: set[str]
        dir_m: set[str]
        file_m, signed_m, dir_m = set(), set(), set()
        for m in rules.get("in_dir_markers") or []:
            if "file" in m:
                (signed_m if m.get("signed") else file_m).add(m["file"])
            else:
                dir_m.add(m["dir"])
        self.file_markers = frozenset(file_m)
        self.signed_markers = frozenset(signed_m)
        self.dir_markers = frozenset(dir_m)
        named: dict[str, list] = {}
        for n in rules.get("named") or []:
            named.setdefault(n["dir"], []).append(
                (frozenset(n.get("siblings") or ()),
                 tuple(n.get("sibling_globs") or ())))
        self.named = named
        self.veto_files = frozenset(rules.get("veto_files") or ())
        self.veto_globs = tuple(rules.get("veto_globs") or ())

    def named_match(self, dir_name: str, parent_files: list[str]) -> bool:
        """True if ``dir_name`` matches a named rule with sibling evidence
        present in the parent's file listing (exact / fnmatchcase)."""
        rule_list = self.named.get(dir_name)
        if not rule_list:
            return False
        for siblings, globs in rule_list:
            for f in parent_files:
                if f in siblings or any(
                        fnmatch.fnmatchcase(f, g) for g in globs):
                    return True
        return False

    def has_in_dir_marker(self, files: list[str], dirs: list[str],
                          read_tag: Callable[[str], bytes]) -> bool:
        """``read_tag(name)`` gives the first bytes of a signed marker in this
        folder, ``b""`` when it cannot be read (fail toward syncing)."""
        for f in files:
            if f in self.file_markers:
                return True
            if f in self.signed_markers and read_tag(f) == _CACHEDIR_SIG:
                return True
        return any(d in self.dir_markers for d in dirs)

    def is_vetoed(self, files: list[str]) -> bool:
        """True if the dir's own top-level listing contains source-manifest
        evidence — the dir is then NEVER excluded."""
        for f in files:
            if f in self.veto_files or any(
                    fnmatch.fnmatchcase(f, g) for g in self.veto_globs):
                return True
        return False


_matcher_lock = threading.Lock()
_matcher_cache: tuple[str, _IgnoreMatcher] | None = None


def compiled_ignore_matcher(rules: dict | None) -> "_IgnoreMatcher | None":
    """Compile (with a single-entry cache — one active table per proxy) a
    VALIDATED rule table. None/invalid → None → legacy walk. The cache is
    keyed by the table's canonical JSON and swapped atomically: walks run in
    threads while a new table lands."""
    global _matcher_cache
    if not rules:
        return None
    import json as _json
    try:
        key = _json.dumps(rules, sort_keys=True)
    except (TypeError, ValueError):
        return None
    with _matcher_lock:
        cached = _matcher_cache
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        matcher = _IgnoreMatcher(rules)
    except (KeyError, TypeError):
        return None
    with _matcher_lock:
        _matcher_cache = (key, matcher)
    return matcher


# -- the one walk ------------------------------------------------------------------
#
# Both sides list a tree with it: what one side lists and the other does not
# is read as a delete. What differs on purpose is a side's (``WalkSide``).

#: Why a folder's files are unknown, not absent (a manifest's ``skipped``).
UNREADABLE_DIR = "unreadable_dir"
LINK = "link"


class WalkSide:
    """What one side of a sync does apart around the one walk
    (``walk_folders``, ``walk_files``). The defaults do none of it."""

    #: The host folds names: an engine home's folders are read by layout's
    #: rule for names there (a scope folder a person re-cased is the same).
    folds = False
    #: Folder names never entered at the tree's top (the platform's own trees).
    pruned_at_top: frozenset[str] = frozenset()

    def refused(self, rel_dir: str, dirs: list[str], files: list[str]) -> str | None:
        """None when the folder visited at ``rel_dir`` (``"."`` the top) is
        still a folder reached with no link, ``dirs`` and ``files`` its names
        as listed; else why nothing below it is listed: a word of a manifest's
        ``skipped`` (``LINK``: its files are unknown), ``""`` (it is gone)."""
        return None

    def head(self, rel: str, size: int) -> bytes:
        """A marker file's first ``size`` bytes, ``b""`` when it cannot be
        read (fail toward syncing)."""
        return b""

    def link_like(self, path: Path) -> bool:
        """A child folder the walk must not follow, which ``os.walk`` would
        (a Windows junction: ``islink`` is False for one)."""
        return False

    def skipped(self, rel_dir: str, why: str) -> None:
        """A folder whose files are unknown, not absent (``UNREADABLE_DIR``,
        ``LINK``), ``""`` for the tree itself."""

    def excluded(self, rel_dir: str) -> None:
        """A folder a rule of the table left out."""

    def is_session_file(self, name: str) -> bool:
        """A Codex session's own file or a thread's record
        (``is_codex_runtime_state``): each tree keeps ``session_text``."""
        return False


def walk_folders(top: Path, matcher: "_IgnoreMatcher | None",
                 side: WalkSide) -> Iterator[tuple[Path, str, list[str]]]:
    """The one walk of a sync tree: ``(path, rel_dir, files)`` for each folder
    it lists after every folder rule (SKIP_DIRS, real venvs, hidden folders,
    an engine's runtime folders, an engine home's allowlist, the rule table),
    ``rel_dir`` with forward slashes, ``"."`` for the top, and the folder's
    file names as listed. A walk lists by name: ``side.refused`` judges each
    folder where it stands, so one swapped for a link since its listing gives
    nothing below it.

    The rule table's mechanics: named matches are flagged as CANDIDATES at
    the parent's visit (sibling evidence = the parent's ``files``); the
    exclusion is decided at the folder's OWN visit, where its listing gives
    marker and veto evidence. A marker's first bytes are read with one bound
    on both sides, the marker's own length."""
    candidates: set[str] = set()

    def unlistable(err: OSError) -> None:
        # A folder removed under the walk is gone, not unknown.
        if not err.filename or isinstance(err, (FileNotFoundError, NotADirectoryError)):
            return
        try:
            rel = Path(err.filename).relative_to(top).as_posix()
        except ValueError:
            return
        side.skipped("" if rel == "." else rel, UNREADABLE_DIR)

    for walked, dirs, files in os.walk(top, onerror=unlistable):
        path = Path(walked)
        rel = path.relative_to(top)
        rel_dir = rel.as_posix()
        why = side.refused(rel_dir, dirs, files)
        if why is not None:
            dirs[:] = []
            if why:
                side.skipped("" if rel_dir == "." else rel_dir, why)
            continue
        if matcher is not None:
            was_candidate = rel_dir in candidates
            candidates.discard(rel_dir)

            def read_tag(name: str, folder: str = rel_dir) -> bytes:
                return side.head(f"{folder}/{name}", len(_CACHEDIR_SIG))

            if (len(rel.parts) >= 2
                    and path.name not in _RULE_PROTECTED_DIR_NAMES
                    and (was_candidate or matcher.has_in_dir_marker(files, dirs, read_tag))
                    and not matcher.is_vetoed(files)):
                side.excluded(rel_dir)
                dirs[:] = []
                continue
        dirs[:] = [
            d for d in dirs
            if d not in SKIP_DIRS and not _is_venv_dir(path / d)
            and (not d.startswith(".") or d in INCLUDE_DOTTED_DIRS)
            and not is_runtime_child(path.name, d)
        ]
        synced_children = _engine_home_children(rel_dir, folds=side.folds)
        if synced_children is not None:
            # Only the person's own folders sync under an engine home.
            dirs[:] = [d for d in dirs if layout.name_on(d, folds=side.folds) in synced_children]
            files[:] = []
        if rel_dir == "." and side.pruned_at_top:
            dirs[:] = [d for d in dirs if d not in side.pruned_at_top]
        links = [d for d in dirs if side.link_like(path / d)]
        if links:
            dirs[:] = [d for d in dirs if d not in links]
            for d in links:
                side.skipped((rel / d).as_posix(), LINK)
        if matcher is not None:
            for d in dirs:
                if matcher.named_match(d, files):
                    candidates.add((rel / d).as_posix())
        yield path, rel_dir, files


def walk_files(top: Path, matcher: "_IgnoreMatcher | None",
               side: WalkSide) -> Iterator[tuple[Path, str, os.stat_result | None]]:
    """Every file of the one walk the file rules keep, as ``(path, rel,
    lstat)``: the host-local runtime state, an engine's cruft and a
    transfer's staging (``.partial``, whoever named it so) are never listed,
    nor a link (it cannot travel as content, and would land as a regular
    file on the other side). ``lstat`` is the listing's own, None when it
    failed: such a file is the caller's to read, and its read fails it (the
    program lists it ``unreadable``, the platform leaves it out). Anything
    but a regular file is the caller's to leave out."""
    for path, rel_dir, files in walk_folders(top, matcher, side):
        prefix = "" if rel_dir == "." else rel_dir + "/"
        for name in files:
            rel = prefix + name
            if (is_codex_runtime_state(rel, side.is_session_file) or _is_claude_runtime_state(rel)
                    or _is_cli_runtime_cruft_file(path.name, name) or name.endswith(".partial")):
                continue
            f = path / name
            try:
                st: os.stat_result | None = os.lstat(f)
            except OSError:
                st = None
            if st is not None and S_ISLNK(st.st_mode):
                continue
            yield f, rel, st


# A file's size, and its time in nanoseconds, fit in 63 bits. No number of a reply
# is used before it was held against them: a whole number of any length compares.
_SIZE_END = 2 ** 63
_SECONDS_END = _SIZE_END / 1e9


def _is_size(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < _SIZE_END


def _is_whole(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and abs(value) < _SIZE_END


def _is_time(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and abs(value) < _SECONDS_END


def reply_entries(reply) -> list[dict] | None:
    """The entries of a manifest's reply, the one reader of it. None for a
    reply that cannot be read whole: an entry dropped in silence reads as a
    file the machine does not have, and a missing file as a delete. So is a
    reply with no ``files``: a tree with no file says an empty list.

    A file is ``{"path", "hash", "size", "mtime", "stat"}``, ``stat`` its size
    and ``mtime_ns`` as a push expects them, the whole numbers of the machine's
    own stat. A file that does not name all three (``size``, ``mtime`` and a
    whole ``mtime_ns``) has no numbers: its size and mtime 0, its stat None.
    What the machine could not read is ``{"path", "skipped": <why>, "dir":
    bool}``, a folder's ``""`` being the whole tree. A file with no hash is one
    of those: nobody may act on it."""
    files = reply.get("files") if isinstance(reply, dict) else None
    if not isinstance(files, list):
        return None
    out: list[dict] = []
    for entry in files:
        if not isinstance(entry, dict):
            return None
        path, skipped, is_dir = entry.get("path"), entry.get("skipped"), entry.get("dir") is True
        if not isinstance(path, str) or (not path and not (skipped and is_dir)):
            return None
        file_hash = entry.get("hash")
        if skipped or not isinstance(file_hash, str) or not file_hash:
            out.append({"path": path, "dir": bool(skipped) and is_dir,
                        "skipped": skipped if isinstance(skipped, str) and skipped else "unreadable"})
            continue
        size, mtime, mtime_ns = entry.get("size"), entry.get("mtime"), entry.get("mtime_ns")
        known = _is_size(size) and _is_time(mtime) and _is_whole(mtime_ns)
        out.append({"path": path, "hash": file_hash, "size": size if known else 0,
                    "mtime": float(mtime or 0.0) if known else 0.0,
                    "stat": {"size": size, "mtime_ns": mtime_ns} if known else None})
    return out


def other_rules(reply) -> bool:
    """Whether a manifest's reply was made by rules other than these
    (``RULES``): then an absence in it is unknown, never a delete. Only a reply
    that names this very word was made by these rules. One that names another,
    a word that is not text or none at all, was not."""
    word = reply.get("rules") if isinstance(reply, dict) else None
    return word != RULES


def self_hash() -> str:
    """SHA256 of this module's source: used by the satellite drift check."""
    try:
        with open(__file__, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""

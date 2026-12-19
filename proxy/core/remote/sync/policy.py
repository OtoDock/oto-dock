"""Which way a synced path may travel and for whom: another person's or a sensitive
path, the push-only defaults, a canonical relative path, the engines' machinery, a
knowledge library's mirror, what a machine may write back, and what a target sees."""

from auth import roles
from core import layout
from core.remote.sync.paths import is_platform_only_tree
from core.sync_rules import INCLUDE_DOTTED_DIRS
from services.infra.path_confinement import PathOutsideRoot, normalize_rel_path

# Paths blacklisted for user-paired satellite syncs. The role-v2 model
# moved all OAuth tokens to `users/{u}/.credentials/{provider}-tokens/`
# (user-scope) and `knowledge/.credentials/` (agent-scope). The legacy
# `workspace/credentials/` and `.cache/oauth/` locations from before role-v2
# are no longer used — dropped in the role-v2 cleanup.
_SENSITIVE_PATH_PREFIXES: tuple[str, ...] = (
    "service-accounts/",
)


def _is_other_user_or_sensitive(rel_path: str, target_username: str) -> bool:
    """Return True if this path must NOT sync to a user-paired satellite.

    Blacklist rules:
      * `users/{u}/...` where `{u}` != ``target_username`` — other users' data
        (their workspace, their `.credentials/{provider}-tokens/`, etc.)
      * Any path beginning with `service-accounts/` — platform-level
        service-account credentials (only used by agent-scope sessions,
        which are refused on user-paired machines)
      * `knowledge/.credentials/` — agent-scope service-account tokens

    The role-based `config/` filter is handled separately in
    ``compute_manifest`` via the ``target_role`` parameter — non-owner
    sessions never see config files even on their own paired laptop.
    """
    parts = rel_path.split("/")
    if parts and parts[0] == layout.USERS and len(parts) >= 2:
        if parts[1] != target_username:
            return True
    if is_platform_only_tree(rel_path):
        return True  # callers' trees, releases, snapshots never leave the proxy host
    for prefix in _SENSITIVE_PATH_PREFIXES:
        if rel_path.startswith(prefix):
            return True
    # ``.credentials`` as a SEGMENT, not a literal prefix — a re-rooted
    # credentials dir (e.g. under a knowledge-library mirror) must stay
    # just as unsyncable as ``knowledge/.credentials/`` itself. Mirrors
    # never contain one (projector exclusion) — defense-in-depth.
    if layout.CREDENTIALS_DIR in parts:
        return True
    return False


# Default platform-authoritative dir PREFIX (matched via str.startswith).
# `config/` is owner-authored agent behaviour (agent.md, context/ docs)
# — STATIC: written at install + owner edits, NOT regenerated per
# session. (Memory lives under knowledge/ + users/, not here.) By default it's pushed DOWN to satellites (and satellite-only
# extras scrubbed), but an owner-tier session (manager/admin WITH a username —
# the machine owner's on user-paired targets, the session human's on
# admin-shared targets) curates it on its remote machine, so
# `_initial_workspace_sync` drops it from this set for those sessions to let
# edits sync back (mirroring can_write_back).
# The platform-minted/regenerated `.claude`/`.codex` live in
# DEFAULT_PUSH_ONLY_SEGMENTS and stay push-only for EVERY session.
DEFAULT_PUSH_ONLY_PREFIXES: tuple[str, ...] = (
    "config/",  # owner-authored agent config (prompts, context, cron)
)


DEFAULT_PUSH_ONLY_SEGMENTS: tuple[str, ...] = (
    ".claude",  # CLI per-user config: settings.json, hooks, system prompt
    ".codex",   # Codex per-user config: config.toml, AGENTS.md, auth.json
    # OAuth token files no longer sync at all (per-session broker delivery,
    # see INCLUDE_DOTTED_DIRS) — kept here so ``can_write_back`` keeps
    # refusing satellite-side token writes, defense-in-depth.
    ".credentials",
)


def _is_push_only(path: str, prefixes: set[str], segments: set[str]) -> bool:
    """Decide if a relpath is platform-authoritative."""
    if any(path.startswith(p) for p in prefixes):
        return True
    parts = path.split("/")
    return any(seg in parts for seg in segments)


def is_canonical_rel_path(rel_path: str) -> bool:
    """Syntactic gate for an agent-tree-relative path from the wire/hooks.

    A legit path is always ``relative_to(agent_dir).as_posix()`` —
    forward-slash, no leading '/', no '..' / '.' / NUL / backslash, and its
    first segment is one of the four agent-tree scopes. Reject anything else
    so the scope a caller judges (``parts[0]``) is exactly the scope the
    write later resolves to; otherwise an editor could launder
    ``workspace/../config/x`` past the workspace rule (within-tree scope
    escalation), and a mistranslated satellite-host absolute like
    ``C:/Users/.../workspace/x`` would mkdir a junk ``C:/`` chain inside the
    platform's agent dir (``relative_to`` alone can't catch it — on Linux
    ``C:`` is just a directory name). Shared by ``can_write_back`` and the
    ``pull_through`` / ``push_back`` hook flows.
    """
    if not rel_path or "\\" in rel_path:
        return False
    try:
        if normalize_rel_path(rel_path) != rel_path:  # a leading or trailing slash
            return False
    except PathOutsideRoot:  # a NUL, an empty or dot segment
        return False
    return bool(layout.head_of(rel_path))


def is_engine_machinery_path(rel_path: str) -> bool:
    """True when ``rel_path`` sits under CLI/Codex machinery or credentials —
    the structurally push-only segments ``can_write_back`` denies for EVERY
    role. Engines rewrite their own runtime state mid-turn (e.g. codex
    refreshes ``.codex/models_cache.json`` every turn), so the satellite
    reports these as ordinary ``file_changed`` writes and the denial is
    routine, not a policy anomaly — the applier logs them quietly instead of
    WARNING (observed 2026-07-09: recurring write-back-denied noise per
    codex turn)."""
    parts = rel_path.split("/")
    return any(p in INCLUDE_DOTTED_DIRS or p == layout.CREDENTIALS_DIR for p in parts)


def library_mirror_source(rel_path: str) -> str | None:
    """The source-agent slug when ``rel_path`` lies inside the
    knowledge-library mirror NAMESPACE (``knowledge/shared/<source>/…``, the
    bare ``knowledge/shared/<source>`` folder included), ``""`` for the bare
    ``knowledge/shared`` itself (it exists only for mirrors, and no source
    owns it), else None. Which LIBRARY of that source covers the path —
    libraries are per-subtree — is :func:`library_for_mirror_rel`."""
    parts = rel_path.split("/")
    if len(parts) >= 2 and parts[0] == layout.KNOWLEDGE and parts[1] == "shared":
        return parts[2] if len(parts) >= 3 else ""
    return None


def library_for_mirror_rel(
    rel_path: str, libraries,
) -> tuple[str, str] | None:
    """The ``(source_agent, subdir)`` library whose mirror subtree contains
    ``rel_path`` (``knowledge/shared/<source>/<source-rel>``), else None.

    ``libraries`` is an iterable of ``(source_agent, subdir)`` pairs
    (``subdir == ''`` = whole-folder share). Matching is SEGMENT-WISE
    (``rel_parts[:n] == subdir_parts``) — a library ``marketing`` never
    authorizes a sibling ``marketing-extra``. Kept dependency-free
    (mirrors ``db_knowledge_libraries.subtree_covers``) so this module
    stays storage-import-free.
    """
    parts = rel_path.split("/")
    if len(parts) < 3 or parts[0] != layout.KNOWLEDGE or parts[1] != "shared":
        return None
    src, sub_parts = parts[2], parts[3:]
    for lib_src, lib_subdir in libraries or ():
        if lib_src != src:
            continue
        if not lib_subdir:
            return (lib_src, lib_subdir)
        prefix = lib_subdir.split("/")
        if sub_parts[: len(prefix)] == prefix:
            return (lib_src, lib_subdir)
    return None


def can_write_back(rel_path: str, role: str, username: str,
                   mount_username: str | None = None, *,
                   writable_libraries: (
                       frozenset[tuple[str, str]] | set[tuple[str, str]] | None
                   ) = None,
                   knowledge_rw: bool = False,
                   by_person: bool = False,
                   ) -> bool:
    """Can a satellite session with this role + username write this
    agent-tree-relative path BACK to the platform?

    ``by_person``: the person's own edit in the dashboard (the office editor
    reads this rule), who writes the agent's checks folder as the file editor
    does; the line on that folder holds a session's change from a computer.

    ``mount_username`` is the session's MOUNT identity (``SecurityContext.
    mount_username`` — "" for agent-scope mounts including Shared-only human
    chats). It gates ONLY the per-user-dir rule below; ``username`` stays the
    REAL human for the config/knowledge curation rule. ``None`` (legacy
    callers, machine-pairing identities) falls back to ``username``.

    This is the SINGLE source of truth for the satellite→platform write
    direction, used at BOTH enforcement layers — the per-turn ``file_changed``
    applier (``core/remote/satellite_connection.py``) and the initial-sync
    ``diff_manifests`` to_pull decision. It mirrors the native-tool
    per-role write matrix enforced by the permission gate.

    SECURITY: ``role``/``username`` MUST come from the proxy-side authenticated
    ``SecurityContext`` (``get_session_security``), never from the satellite's
    wire payload. This is the **only** filesystem-write gate for Codex remote
    sessions — Codex has no per-tool permission hooks, so a Codex
    editor/viewer agent CAN write outside its scope on the satellite disk;
    this predicate is what stops those writes from reaching the platform.

    ``rel_path`` is forward-slash, relative to the agent root (e.g.
    ``"knowledge/x.md"``, ``"users/alice/workspace/y.md"``). Fail-closed:
    empty / unclassifiable paths return ``False``.

    ``knowledge_rw`` is the session's manager-provenance flag
    (``SecurityContext.knowledge_rw`` — agent-scope scheduled/one-time/
    trigger fires whose creator is a per-agent manager or platform admin).
    It substitutes for the ``bool(username)`` human-curation requirement on
    the knowledge tier ONLY — the owner-tier role check still applies, and
    every other path class is untouched.
    """
    if not is_canonical_rel_path(rel_path):
        return False
    from services import path_roles  # lazy: it loads the engines' package
    if path_roles.git_part(rel_path):
        # No server writer writes beneath a repository's own folder.
        return False
    parts = rel_path.split("/")
    # 1. CLI/Codex machinery (settings.json, hooks, AGENTS.md, auth.json,
    #    config.toml, AND session *.jsonl under projects/ or sessions/) +
    #    ``.credentials/`` OAuth tokens are NEVER accepted back — they're
    #    platform-authoritative / satellite-owned and (credentials) secret. The
    #    platform is the sole source of truth for all three, for every role.
    if is_engine_machinery_path(rel_path):
        return False
    # The platform-only trees never reach a satellite, so nothing under them
    # can come back from one.
    if is_platform_only_tree(rel_path):
        return False
    owner_tier = roles.can_manage(role)
    top = parts[0]
    # 1b. Knowledge-library mirrors (``knowledge/shared/<source>/…``) — the
    #     covering attachment's writable flag decides, ON TOP of the
    #     knowledge curation tier below. ``writable_libraries`` is the
    #     session agent's set of RW-attached ``(source, subdir)`` pairs,
    #     resolved by the caller from the attachments table
    #     (``db_knowledge_libraries.writable_pairs_for``); callers that
    #     don't carry it (``None``) fail closed for mirror paths — a
    #     mirror write must never ride a legacy code path that predates
    #     libraries. Matching is segment-wise per library subtree.
    if library_mirror_source(rel_path) is not None:
        if library_for_mirror_rel(rel_path, writable_libraries) is None:
            return False
        return owner_tier and (bool(username) or knowledge_rw)
    # 2. Agent config + knowledge — owner curation only. Requires owner-tier
    #    (manager/admin) AND a real username. ``username`` here is the REAL
    #    human from the SecurityContext (a Shared-only human chat keeps it set;
    #    only ``mount_username`` blanks on scope) — so an owner-tier human
    #    curates knowledge/config from any scope, mirroring the local mounts
    #    (owner-tier humans mount both RW via ``config_visible``). SERVICE
    #    sessions (tasks / phone / triggers — no human) carry username == ""
    #    and mount knowledge RO, so the username gate blocks exactly them —
    #    EXCEPT a manager-provenance task fire (``knowledge_rw``), which may
    #    write knowledge/ (never config/: that stays human-manager-only).
    #    The agent's checks folder never comes back, for any role: a check
    #    changes only through a person (the path rule judges its sandbox form).
    if top == layout.KNOWLEDGE:
        return owner_tier and (bool(username) or knowledge_rw)
    if top == layout.CONFIG:
        from services import path_roles  # lazy: it loads the engines' package
        return owner_tier and bool(username) and (
            by_person or not path_roles.is_agent_checks_path(f"/{rel_path}", "", with_parent=True))
    # 3. Shared agent workspace — the workspace tier (viewer is read-only here).
    if top == layout.WORKSPACE:
        return roles.can_write_workspace(role)
    # 4. Per-user dirs — own dir only, any role, keyed on the MOUNT identity
    #    (a Shared-only human chat has no per-user dirs; its mount_username
    #    "" denies every users/ write-back). (Stricter than local for
    #    admin-on-admin-agent cross-user writes — intentionally not synced back
    #    from a remote satellite; revisit if a real workflow needs it.)
    if top == layout.USERS:
        mu = username if mount_username is None else mount_username
        if len(parts) < 2 or not mu:
            return False
        return parts[1] == mu
    # 5. Anything else (root-level / unknown) — fail closed.
    return False


def should_sync_to_target(rel_path: str, username: str | None, role: str) -> bool:
    """Should this agent-tree-relative path be PUSHED to a satellite whose active
    session has this ``(username, role)``?

    Push-direction mirror of the two inline isolation filters in
    ``compute_manifest`` — the SINGLE source of truth for "may this machine
    receive this file", shared by ``compute_manifest`` (the session-start manifest)
    and ``services/remote/workspace_fanout.py`` (the per-write active-session fan-out), so
    a file ships under identical policy whether it lands at session start or mid-turn.

    Rules (behavior-preserving extraction of ``compute_manifest``):
      * ``username is None`` ⇒ admin-shared target — no per-user filter (mirrors
        ``compute_manifest``'s ``target_username is not None`` guard). The fan-out
        always passes a concrete username (a real slug, or ``""`` for agent-scope),
        so a user-paired / agent-scope target only receives ``users/{own}`` + shared
        paths, never another user's data.
      * Other users' data + agent-scope credentials (``_is_other_user_or_sensitive``)
        never sync to a user-scoped target.
      * ``config/`` is owner-tier only (``roles.can_manage``); a non-owner
        target (editor, viewer, ``""`` — a user-paired machine whose owner
        holds no row —, any word the table does not know) never receives the
        agent's prompt/context files. An agent-scope session on an
        admin-paired machine carries the agent's own ``manager`` and does.

    A path that is not its own clean form (``users/bob/../alice/x``, a leading
    or trailing slash) is never pushed: the rules above judge its first
    segments, the machine would write another file.

    NOTE: this governs the PUSH direction (platform → satellite). The satellite →
    platform WRITE direction is the separate ``can_write_back`` predicate above.
    """
    try:
        if normalize_rel_path(rel_path) != rel_path:
            return False
    except PathOutsideRoot:
        return False
    if is_platform_only_tree(rel_path):
        return False  # callers' trees, releases, snapshots never leave the proxy host
    if username is not None and _is_other_user_or_sensitive(rel_path, username):
        return False
    owner_tier = roles.can_manage(role)
    if not owner_tier and rel_path.startswith("config/"):
        return False
    return True

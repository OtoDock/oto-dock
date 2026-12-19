"""Role-based file access policy for the permission hook.

Validates tool calls against a session's SecurityContext (role, username, agent).
Called by the permission hook endpoint (api/hooks/hooks.py) BEFORE the existing
mode-based logic.

Two-pass gate:
  Pass 1 (this module): path allowed for role+agent? → DENY or CONTINUE
  Pass 2 (existing):    mode-based logic (default/acceptEdits/plan/dontAsk)
"""

import contextlib
import ntpath
import posixpath
import re
from dataclasses import dataclass, replace as _dc_replace
from pathlib import Path

import config
from auth import check_call, roles
from auth.patch_files import patch_files, unknown_header
from auth.security_context import (
    PRESS_MEMBER as PRESS_MEMBER,
    PRESS_NONE as PRESS_NONE,
    SecurityContext as SecurityContext,
)
from core import host_os, layout
from core.events import tool_roles

# str-typed readers: a duck-typed / mocked context must never look external
# (a truthy stand-in attribute would otherwise become a host path).
from core.session.external_identity import (
    caller_home_of,
    external_home_of,
    is_external_ctx,
)

#: The name the permission hook imports the patch reader by.
_patch_files = patch_files

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PathDecision:
    """Result of a path policy check."""

    allowed: bool
    reason: str = ""
    permission_tier: str = ""  # "", "read", "edit", "extended", "admin", "ask"
    # Bash: the command runs a destructive op (rm / dd / shred / truncate /
    # find -delete / ...). Tracked SEPARATELY from permission_tier (it is NOT
    # an ordinal level) so a destructive command sharing a pipeline with a
    # higher tier — e.g. ``rm x && curl …`` — still forces a prompt in
    # acceptEdits instead of being masked by the pipeline's max tier. Pass-2
    # prompts whenever this is set, except in dontAsk/auto. See _check_bash.
    destructive: bool = False
    # Remote satellites only: the tool input with its sandbox-virtual / `~`
    # path arg rewritten to the satellite-host form the native tool must
    # actually use. The permission hook returns it as PreToolUse
    # ``updatedInput`` so the CLI executes against the real path. None =
    # leave the input untouched.
    updated_input: dict | None = None


_ALLOW = PathDecision(allowed=True)

# The bash command tiers a decision carries (``_BASH_COMMAND_TIER`` in
# auth/path_shell.py); the permission hook allows or prompts by them.
TIER_READ = "read"
TIER_EDIT = "edit"
TIER_EXTENDED = "extended"
TIER_ADMIN = "admin"
TIER_ASK = "ask"

# External sessions (a phone caller who is not a platform user) never get a
# shell — a shell reaches what the caller cannot hear: the MCP processes'
# credentials (config.toml, ``/proc/*/environ``), token files, the proxy
# with the session token. Three layers enforce it: the permission-hook
# floor (``api/hooks/permission.py``: every tool whose ROLE is ``shell`` —
# ``core/events/tool_roles``), the CLI argv ``--disallowedTools`` and the
# settings.json deny list (the engine's own shell names, from its
# descriptor: ``core/layers/cli``). Direct LLM has no shell; an external
# Codex session has no shell tool at all (``[features] shell_tool = false``)
# and runs this gate as its PreToolUse hook — its file writes arrive as
# ``apply_patch`` (``_check_apply_patch``). A check's judge session
# never writes: the engine's write tools are
# denied the same three ways (the ``judge`` gate mode by role, the argv, the
# settings deny list); the shell stays for its read tier, which the gate
# polices per command.
#
# ``WebSearch`` and ``WebFetch`` are NOT floored (2026-09-08): a caller can
# already hear anything the session can read (the shared space as viewer,
# their own tree), so a query or a URL carries nothing the phone line does
# not, and the direct engine already gives callers the provider's web
# tools. ``WebFetch`` keeps its SSRF gate (``path_shell._check_webfetch``)
# and the local sandbox netns still blackholes private ranges; on a remote
# target, where there is no netns and the gate is literal-URL only, the
# gate denies ``WebFetch`` to external sessions outright.

# ---------------------------------------------------------------------------
# Resolved path constants (computed once at import)
# ---------------------------------------------------------------------------

_AGENTS_DIR = config.AGENTS_DIR.resolve()
_PROXY_DIR = config.BASE_DIR.resolve()
_HOME = Path.home().resolve()
_PLANS_DIR = (_HOME / ".claude" / "plans").resolve()

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _path_under(resolved: Path, parent: Path) -> bool:
    """Check if resolved is equal to or inside parent: the same anchor, and
    parent's parts leading resolved's. It reads each part once, so it costs a
    straight line of the path's length, however many folders a session's
    path names. Exact letter case, and both are paths of this machine's
    kind: no caller hands a Windows path or a text."""
    depth = len(parent.parts)
    return resolved.anchor == parent.anchor and resolved.parts[:depth] == parent.parts


def _parts_under(resolved: Path, parent: Path) -> tuple[str, ...] | None:
    """The parts of resolved below parent, or None when it is not under it:
    ``relative_to`` builds every parent of a session's path."""
    return resolved.parts[len(parent.parts):] if _path_under(resolved, parent) else None


def _resolve_path(raw: str) -> Path:
    """Resolve a raw path to absolute, following symlinks and normalizing '..'.
    A ``~name`` of an account this machine lacks stays the literal name, as
    the shell leaves it (``Path.expanduser`` raises on it), and a path no
    file can have (a NUL in it: ``realpath`` raises) stays the lexical one,
    which nothing can open."""
    p = Path(raw)
    if str(p).startswith("~"):
        with contextlib.suppress(RuntimeError):
            p = p.expanduser()
    if not p.is_absolute():
        p = _AGENTS_DIR / p
    try:
        return p.resolve()
    except ValueError:
        return Path(posixpath.normpath(str(p)))


def _translate_sandbox_path(raw_path: str, ctx: SecurityContext) -> str:
    """Translate sandbox-internal path to host path for defense-in-depth checks.

    Inside the sandbox, the CLI sees paths like /workspace/, /config/,
    /knowledge/, /users/alice/. This maps them back to host paths so
    _check_read_path and _check_write_path can validate correctly.

    All sessions are sandboxed.
    """
    agent_dir = _AGENTS_DIR / ctx.agent

    # ``~`` — the sandbox's HOME is /tmp for every local session (the shell
    # expands it there; the file tools do not expand it at all). A remote
    # session never reaches here with a tilde: path_policy_v2 expands it
    # to the satellite's home.
    if ctx.placement.isolates_with_bwrap and (raw_path == "~" or raw_path.startswith("~/")):
        return "/tmp" + raw_path[1:]

    # /caller/ — a person's private tree: an external caller's own, or the
    # tree a wrap-up writes up (``caller_home_of``). A session without one
    # has no /caller at all: the raw path is returned untranslated and
    # resolves outside every allowed root.
    if raw_path == "/caller" or raw_path.startswith("/caller/"):
        caller_home = caller_home_of(ctx)
        if not caller_home:
            return raw_path
        rest = raw_path[len("/caller"):].lstrip("/")
        return str(Path(caller_home) / rest) if rest else caller_home

    # /config/ — agent config dir (manager/admin RW; editor/viewer RO)
    if layout.under(raw_path, layout.V_CONFIG):
        return str(agent_dir / raw_path[1:])

    # /knowledge/ — agent reference library (manager/admin RW; everyone else RO).
    # Universal across user-scope and agent-scope sessions.
    if layout.under(raw_path, layout.V_KNOWLEDGE):
        return str(agent_dir / raw_path[1:])

    # /workspace/ — agent workspace (manager/admin/editor RW; viewer RO; agent-scoped RW)
    if layout.under(raw_path, layout.V_WORKSPACE):
        return str(agent_dir / raw_path[1:])

    # /users/{username}/ — all user roles (viewer/editor/manager/admin); a
    # bare ``/users`` is deliberately not a root here (it resolves outside
    # every allowed dir, as it always did)
    if raw_path.startswith(layout.V_USERS + "/"):
        return str(agent_dir / raw_path[1:])

    # /screenshots/ — MCP conditional mount
    if raw_path.startswith("/screenshots/") or raw_path == "/screenshots":
        return raw_path  # will be resolved against actual mount path

    return raw_path


def _session_cwd_anchor(ctx: SecurityContext) -> Path:
    """Host equivalent of the sandbox session cwd — ``/users/{u}`` for user
    mounts, ``/workspace`` for agent-scope (sandbox.get_cwd pins these)."""
    agent_dir = _AGENTS_DIR / ctx.agent
    if caller_home_of(ctx):
        return Path(caller_home_of(ctx))
    if ctx.mount_username:
        return layout.user_dir(agent_dir, ctx.mount_username)
    return agent_dir / layout.WORKSPACE


def _resolve_candidates(raw_path: str, ctx: SecurityContext) -> list[Path]:
    """Host-path candidates for one tool path argument.

    A RELATIVE path is what the tool will resolve against the sandbox
    session cwd — ``base64 'workspace/downloads/x'`` in local Bash reads
    ``/users/{u}/workspace/downloads/x`` — so that anchor comes first. The
    historical agents-relative anchor stays as the second candidate: it is
    what resolves the display form ("<slug>/users/…") and must not break.
    Each candidate is checked independently by the caller; the sandbox
    mount, not this hook, is the hard local boundary.
    """
    translated = _translate_sandbox_path(raw_path, ctx)
    primary = _resolve_path(translated)
    if (
        translated != raw_path
        or raw_path.startswith("~")
        or Path(raw_path).is_absolute()
    ):
        return [primary]
    cwd_anchored = (_session_cwd_anchor(ctx) / raw_path).resolve()
    if cwd_anchored == primary:
        return [primary]
    # A ``..``-leading path is never the display form (that starts with the
    # agent's slug): the agents-relative anchor would only climb out of the
    # agents dir into whatever sits next to it.
    if posixpath.normpath(raw_path).startswith(".."):
        return [cwd_anchored]
    return [cwd_anchored, primary]


def _check_path_arg(
    raw_path: str, ctx: SecurityContext, *, writing: bool,
) -> PathDecision:
    """Role-check one tool path argument across its resolution candidates.
    Allows when any candidate passes; a denial reports the cwd-anchored
    interpretation (the one the tool actually accesses). Another account's
    home (``~name``) is refused with the reason a machine's resolver gives."""
    from services.path_policy_v2 import is_other_user_tilde
    if is_other_user_tilde(raw_path):
        return PathDecision(False, "cannot resolve another OS user's home directory")
    first: PathDecision | None = None
    for cand in _resolve_candidates(raw_path, ctx):
        decision = (
            _check_write_path(cand, ctx) if writing
            else _check_read_path(cand, ctx)
        )
        if decision.allowed:
            return decision
        if first is None:
            first = decision
    return first or PathDecision(False, "path could not be resolved")


#: Why a patch is refused whose call names a folder that cannot be read: the
#: folder is asked first, so no name in the patch changes the answer.
_NO_FOLDER = "apply_patch denied: the folder this patch is applied in could not be read."
_DRIVE_NAME = re.compile(r"[A-Za-z]:")


def _folder_unreadable(cwd: str | None) -> bool:
    """The call names a folder, and it is no path a file can be under."""
    return cwd is not None and (not isinstance(cwd, str) or not cwd or "\x00" in cwd)


def _in_folder(raw: str, cwd: str | None, windows: bool) -> str:
    """``raw`` as Codex opens it from ``cwd``, the folder its call names: a
    relative name below that folder, a ``~`` name too (Codex does not expand
    it: the file lands in a folder named ``~`` there). An absolute name, and
    every name of a call that names no folder, as it is."""
    if cwd is None or not raw or raw.startswith("/"):
        return raw
    if not windows:
        return posixpath.join(cwd, raw)
    if raw.startswith("\\") or _DRIVE_NAME.match(raw):
        return raw
    return ntpath.join(cwd, raw)


def _check_apply_patch(tool_input: dict | str, ctx: SecurityContext, cwd: str | None = None) -> PathDecision:
    """Role-check every path a Codex ``apply_patch`` call names on a LOCAL
    sandbox. A relative path is judged in ``cwd``, the folder Codex's call
    names, when it names one; else it resolves the way the file tools' do
    (cwd-anchored candidates — ``_check_path_arg``)."""
    from services import path_policy_v2 as _v2
    if _folder_unreadable(cwd):
        return PathDecision(False, _NO_FOLDER)
    for kind, raw, checks in _patch_files(tool_input):
        name = _in_folder(raw, cwd, windows=False)
        why = _v2.native_text_refusal(raw, ctx.placement) or _v2.native_text_refusal(name, ctx.placement)
        if why:
            return PathDecision(False, f"apply_patch denied for {kind} {name}: {why}")
        for writing in checks:
            decision = _check_path_arg(name, ctx, writing=writing)
            if not decision.allowed:
                return PathDecision(False, f"apply_patch denied for {kind} {name}: {decision.reason}")
    return _ALLOW


#: What a refused patch on a machine is written with.
_PATCH_HEADERS = ("Name each file with '*** Add File: ', '*** Update File: ' or '*** Delete File: ', and a new "
                  "name with '*** Move to: '.")

_REMOTE_BANDS = (
    "inside the agent tree write under workspace/ or your own folder; outside "
    "it only under the OS user's home, unless the machine allows the full "
    "filesystem"
)


def _is_virtual_form(raw_path: str, policy_ctx) -> bool:
    """A sandbox-virtual (``/workspace/…``, ``/users/{u}/…``) or ``~`` path:
    what the LLM writes, not what a satellite's native tools can open."""
    from services import path_policy_v2 as _v2
    return (
        _v2.classify_path(_v2.normalize_path(raw_path))
        == "sandbox_virtual"
        or raw_path == "~" or raw_path.startswith("~/")
    )


def _check_apply_patch_remote(tool_input: dict | str, ctx: SecurityContext,
                              cwd: str | None = None) -> PathDecision:
    """Role-check a Codex ``apply_patch`` on a satellite the way Write/Edit
    are checked there: every patched path goes through the remote resolver,
    so a satellite-host path inside the synced tree translates back and takes
    the per-role RBAC, and one outside it takes the home band and
    ``allow_full_fs``. The patch text cannot be rewritten (the paths are
    inside it, and the gate rewrites no patch for Codex),
    so a sandbox-virtual or ``~`` path is denied with the satellite-host
    form named. A relative path is judged in ``cwd``, the folder Codex's
    call names, when it names one, as the absolute path it makes there;
    else it anchors at the session's own root, where ``..`` takes the
    resolver's deterministic deny. A folder that cannot be read refuses the
    patch. An admin on an admin agent
    keeps the fast path's reach (no home band) but not the protected set.
    A patch in which the reader finds no file, or a header it does not know,
    is refused for every role: nothing else stands between it and the disk.
    """
    files = _patch_files(tool_input)
    unknown = unknown_header(tool_input)
    if unknown:
        return PathDecision(False, f"apply_patch denied: {unknown[:80]!r} is no file header the platform knows. "
                                   f"{_PATCH_HEADERS}")
    if not files:
        return PathDecision(False, f"apply_patch denied: this patch names no file. {_PATCH_HEADERS}")
    if _folder_unreadable(cwd):
        return PathDecision(False, _NO_FOLDER)
    from services import path_policy_v2 as _v2
    policy_ctx = _v2.context_from_security(ctx)
    if ctx.is_admin_agent and roles.is_admin(ctx.role):
        policy_ctx = _dc_replace(
            policy_ctx, placement=_dc_replace(policy_ctx.placement, allow_full_fs=True))
    windows = ctx.placement.os_family == host_os.WINDOWS
    for kind, raw, checks in files:
        name = _in_folder(raw, cwd, windows)
        for writing in checks:
            res = _v2.resolve_path_for_session(policy_ctx, name, writing=writing)
            why = (_v2.native_text_refusal(raw, ctx.placement) or _v2.native_text_refusal(name, ctx.placement)
                   or _v2.refusal_of(res, ctx.placement))
            if why:
                return PathDecision(False, f"apply_patch denied for {kind} {name}: {why}")
            if _is_virtual_form(name, policy_ctx):
                return PathDecision(
                    False,
                    f"apply_patch denied for {kind} {name}: Codex edits the "
                    f"machine's own filesystem; state the path as {res.access_path}",
                )
            decision = enforce_agent_tree_rbac(res, ctx, writing=writing)
            if not decision.allowed:
                return PathDecision(
                    False,
                    f"apply_patch denied for {kind} {name}: {decision.reason} "
                    f"({_REMOTE_BANDS})",
                )
    return _ALLOW


def _is_other_users_dir(resolved: Path, username: str) -> bool:
    """Return True if path is inside another user's directory.

    Detects paths matching .../users/{someone}/... and checks if {someone}
    matches the current username. Returns True if:
    - Path is in any user dir and username is empty (agent-scoped tasks)
    - Path is in a different user's dir
    """
    parts = resolved.parts
    for i, part in enumerate(parts):
        if part == layout.USERS and i + 1 < len(parts):
            dir_owner = parts[i + 1]
            if not username or dir_owner != username:
                return True
    return False


#: The sandbox's ``/tmp``: a private per-sandbox tmpfs that is also the
#: agent's ``HOME`` (``core/sandbox/sandbox.py``), resolved once so a host
#: whose ``/tmp`` is a symlink compares equal to a resolved candidate.
_SANDBOX_TMP = Path("/tmp").resolve()


def _is_local_tmp_path(resolved: Path, ctx: SecurityContext) -> bool:
    """``resolved`` is under the sandbox's ``/tmp`` on a LOCAL target: the
    agent's ``HOME``, the CLI's runtime tree (scratchpad, background-task
    outputs) and any scratch file. The tmpfs is private to the sandbox, so
    no other session's or user's data is there; the CLI state that would
    live under it if a CLI fell back to ``$HOME`` is kept by the protected
    set (``path_roles.is_protected_agent_config_path`` knows ``/tmp`` as a
    scope root). Widening-only: callers run the credential / agent-config /
    cross-user / ``.env`` denies first. A remote target never takes it — the
    OS user's home boundary is the operator's pairing decision, and the
    session's own runtime tree is admitted by ``path_policy_v2`` there.

    The check runs on the PROXY-host resolution of the path, and the
    sandbox's ``/tmp`` shares only its name with the host's: an install (or
    the test suite) whose data dir sits under ``/tmp`` must keep the role
    matrix for the agent tree, so a path inside it, or inside the proxy
    dir, never takes this rule."""
    if not ctx.placement.isolates_with_bwrap or not _path_under(resolved, _SANDBOX_TMP):
        return False
    return not (_path_under(resolved, _AGENTS_DIR) or _path_under(resolved, _PROXY_DIR))


# ---------------------------------------------------------------------------
# Read path validation
# ---------------------------------------------------------------------------


# The opening word of a denial, by whether the path was asked for a write.
_DENIED = ("Read denied", "Write denied")


def _press_denial(resolved: Path, ctx: SecurityContext, writing: bool) -> PathDecision | None:
    """An app button's press that reaches no folder of the agent
    (``PRESS_NONE``): every path but the sandbox's own ``/tmp``. Precedes the
    admin shortcut, so no role a context carries can widen it."""
    if getattr(ctx, "press_reach", "") != PRESS_NONE or _is_local_tmp_path(resolved, ctx):
        return None
    return PathDecision(False, f"{_DENIED[writing]}: this button's call reaches none of the agent's files")


def _agent_state_denial(resolved: Path, ctx: SecurityContext, writing: bool) -> PathDecision | None:
    """An engine's state (a scope-root ``.claude`` or ``.codex`` and below)
    for a context with no person below the editor tier, and for an app
    button's session at any reach and role: the sandbox masks it for those
    contexts (``SandboxBuilder._agent_state_masks``), and a tool that
    resolves its paths here (a Docker tool, outside bwrap) meets the same
    wall. An outside session keeps its own rules."""
    from services import path_roles
    if is_external_ctx(ctx):
        return None
    if not getattr(ctx, "app_press", False) and (ctx.username or roles.can_edit(ctx.role)):
        return None
    parts = _parts_under(resolved, (_AGENTS_DIR / ctx.agent).resolve())
    if parts is None or not path_roles.in_session_state_dir("/".join(parts)):
        return None
    return PathDecision(False, f"{_DENIED[writing]}: the agent's engine state is not open to this session")


def _checks_write_denial(resolved: Path, ctx: SecurityContext) -> PathDecision | None:
    """A write into the agent's own checks folder (``path_roles.
    is_agent_checks_path``), for every role, an admin on an admin agent
    included: a check changes only through a person. The sandbox binds the
    folder read-only too; on a paired computer this rule and the sync's
    (``can_write_back``) stand without it."""
    from services import path_roles
    if not path_roles.is_agent_checks_path(resolved, (_AGENTS_DIR / ctx.agent).resolve()):
        return None
    return PathDecision(False, f"Write denied: {path_roles.AGENT_CHECKS_REFUSED}")


def _check_read_path(resolved: Path, ctx: SecurityContext) -> PathDecision:
    """Validate a read operation against the security context."""
    # OAuth credential files are protected for EVERY role (including
    # admin-on-admin-agent). The OAuth connect/disconnect UI is the
    # intended management surface; raw token JSON has no UX value and
    # exposing it via Read enables prompt-injection exfiltration. See
    # path_roles.is_protected_credentials_path docstring.
    from services import path_roles
    if path_roles.is_protected_credentials_path(resolved):
        return PathDecision(
            False,
            "Read denied: OAuth credentials are protected. "
            "Manage accounts in User Settings, Integrations.",
        )

    # The agent's OWN CLI config (.claude/*.json, .codex/config.toml|
    # auth.json at a scope root) carries this session's secrets — the broker
    # cap-token, the swapped-in HTTP bearer, the session JWT, the model
    # token. Deny reads (Read / cat / grep route here) so a prompt-injected
    # agent can't read its own config and leak the token in chat. Protected for
    # EVERY role incl. admin-on-admin-agent (no UX value, only exfil risk).
    if path_roles.is_protected_agent_config_path(resolved):
        return PathDecision(
            False,
            "Read denied: agent CLI config files are protected.",
        )

    denied = _press_denial(resolved, ctx, False) or (
        _agent_state_denial(resolved, ctx, False) if getattr(ctx, "app_press", False) else None)
    if denied is not None:
        return denied

    # Admin on admin agent: unrestricted, never for a button's session (above).
    if ctx.is_admin_agent and roles.is_admin(ctx.role):
        return _ALLOW

    # Block other users' dirs first. MOUNT identity, not attribution: a
    # Shared-only human chat (username set, session_scope "agent") has NO
    # per-user dirs at all, so every users/ path is foreign to it.
    if _is_other_users_dir(resolved, ctx.mount_username):
        return PathDecision(False, "Access denied: cannot read other users' files")

    # External sessions (a phone caller who is not a platform user): the
    # shared agent memory is not theirs (it is masked out of the mount as
    # well), and under externals/ only their own tree is theirs.
    if is_external_ctx(ctx):
        denied = _external_read_denial(resolved, ctx)
        if denied is not None:
            return denied
    denied = _own_engine_denial(resolved, ctx) or _agent_state_denial(resolved, ctx, False)
    if denied is not None:
        return denied
    if getattr(ctx, "wrapup", ""):
        denied = _wrapup_read_denial(resolved, ctx)
        if denied is not None:
            return denied

    # Claude Code CLI background-command output: the agent's own ephemeral task
    # output (HOME=/tmp → /tmp/claude-<uid>/.../tasks/<id>.output). Safe to read
    # — its own command output in its per-session tmpfs, no cross-user surface.
    # Ordered AFTER the OAuth-credential, agent-config, and cross-user denies so
    # it can never weaken them (a .output file can't match those anyway). Covers
    # Read + bash cat/tail/head/grep — their path args all route through here.
    if path_roles.is_claude_bg_output_path(resolved, ctx.cli_session_id):
        return _ALLOW

    # The sandbox's private /tmp on a local target (HOME, the CLI's runtime
    # tree, scratch files) — same slot and same reasoning as the rule above;
    # see _is_local_tmp_path. Remote sessions get their own runtime tree
    # from path_policy_v2 (satellite-reported root) instead.
    if _is_local_tmp_path(resolved, ctx):
        return _ALLOW

    # Helper: check access for a single agent dir based on role
    def _check_agent_read(agent_name: str) -> bool:
        agent_dir = (_AGENTS_DIR / agent_name).resolve()

        # Agent-scoped context (no username): workspace/ + knowledge/
        # (NOT config — config is human-owner curation only). An external
        # caller additionally reads their own tree.
        if not ctx.username:
            if _path_under(resolved, (agent_dir / layout.WORKSPACE).resolve()):
                return True
            if _path_under(resolved, (agent_dir / layout.KNOWLEDGE).resolve()):
                return True
            if caller_home_of(ctx) and _path_under(
                    resolved, Path(caller_home_of(ctx)).resolve()):
                return True
            return False

        # Read access:
        # - own user dir (RW for self; the write check enforces self-only —
        #   MOUNT identity: no personal grant on an agent-scope mount)
        # - workspace/ (collaborative space — all roles)
        # - knowledge/ (reference library — all roles)
        # - config/ (agent behavior — OWNER ONLY: manager/admin)
        # The write check (_check_write_path) discriminates further on
        # workspace + knowledge.
        if ctx.mount_username and _path_under(
                resolved, layout.user_dir(agent_dir, ctx.mount_username).resolve()):
            return True
        if _path_under(resolved, (agent_dir / layout.WORKSPACE).resolve()):
            return True
        if _path_under(resolved, (agent_dir / layout.KNOWLEDGE).resolve()):
            return True
        if _path_under(resolved, (agent_dir / layout.CONFIG).resolve()):
            # OWNER tier only: manager / admin. Editor + viewer denied.
            return roles.can_manage(ctx.role)
        return False

    # Current agent
    if _check_agent_read(ctx.agent):
        return _ALLOW

    # Plan files — handled by sandbox per-user isolation

    # Camoufox screenshots flow through `mcp_output_relocation` into a
    # per-session subdir under the agent's workspace
    # (`/users/{u}/workspace/.screenshots/{sid}/` or
    # `/workspace/.screenshots/{sid}/`), already covered by the workspace
    # mount checks above — no dedicated screenshot allowlist is needed.

    return PathDecision(False, "Read access denied: path outside allowed scope for your role")


# ---------------------------------------------------------------------------
# Write path validation
# ---------------------------------------------------------------------------

# Subdirs of a user's own ``users/{u}/`` dir that accept writes. The dir
# ROOT is reserved — mirrors the RO-root + RW-subdir bwrap mount in
# core/sandbox/sandbox.py::_role_mount_table (keep the two sets in step).
# ``.credentials`` is deliberately absent: its writes are already denied
# above via ``is_protected_credentials_path`` (MCP processes write tokens
# in place, but they bypass this hook entirely).
_USER_DIR_WRITABLE_SUBDIRS: tuple[str, ...] = (
    *layout.USER_SUBDIRS, ".claude", ".codex",
)
#: An external caller (a phone caller who is not a platform user) writes
#: only its files and context. Its CLI config dir (``/caller/.claude`` /
#: ``/caller/.codex``) holds the permission hook itself, the settings deny
#: list and the session's config — never a tool-write target (the CLI's
#: own process state writes there without going through a tool).
_EXTERNAL_WRITABLE_SUBDIRS: tuple[str, ...] = layout.USER_SUBDIRS
#: The engines' state folders in a person's tree.
_ENGINE_STATE_DIRS: tuple[str, ...] = (".claude", ".codex")

# Paths that are NEVER writable (even admin on admin agent).
# Protects the permission system itself and sensitive infrastructure.
_ALWAYS_DENY_WRITE: list[Path] = [
    (_HOME / ".claude" / "settings.json").resolve(),
    (_HOME / ".claude" / "settings.local.json").resolve(),
    (_HOME / ".claude" / "rules").resolve(),
    _PROXY_DIR,  # entire proxy dir (source, .env, sessions, hooks)
    (_HOME / ".ssh").resolve(),
]


def _is_memory_file(resolved: Path) -> bool:
    """True when the path lives inside a memory scope dir — any path under
    ``knowledge/memory/`` (agent scope) or ``users/{u}/context/memory/``
    (user scope), including the generated ``MEMORY.md`` index.

    Agents write memory ONLY through the ``memory`` MCP tool → proxy
    ``/v1/internal/memory/op`` (role matrix, locking, git attribution,
    index regen) — never via their regular Write/Edit tools. Reads stay
    allowed (the content is in their prompt anyway). Humans hand-edit
    these files via the dashboard / satellites under the normal folder
    roles; the index self-heals.
    """
    parts = resolved.parts
    for i, seg in enumerate(parts):
        if seg != "memory" or i == 0:
            continue
        prev = parts[i - 1]
        if prev == layout.KNOWLEDGE:
            return True
        # users/{u}/context/memory and externals/<channel>/<caller>/context/memory
        if prev == layout.CONTEXT and i >= 2 and (
                layout.USERS in parts[:i] or "externals" in parts[:i]):
            return True
    return False


def _external_read_denial(resolved: Path, ctx: SecurityContext) -> PathDecision | None:
    """External-session read rules that precede every grant, the mounts'
    twin for a tool that reads through the proxy (a Docker tool resolves
    its paths here, outside bwrap): the shared agent memory never, the
    shared workspace never, of the knowledge only the folders a manager
    picked (``outside_knowledge``, each through ``outside_picks.
    knowledge_parts``, so the memory and the credentials never), and under
    externals/ only the person's
    own tree. ``None`` = nothing to deny here."""
    agent_dir = (_AGENTS_DIR / ctx.agent).resolve()
    if _path_under(resolved, (agent_dir / layout.KNOWLEDGE / "memory").resolve()):
        return PathDecision(
            False,
            "Read denied: shared agent memory is not available on external routes",
        )
    if _path_under(resolved, (agent_dir / layout.WORKSPACE).resolve()):
        return PathDecision(False, "Read denied: the shared workspace is not open to outside people")
    knowledge = (agent_dir / layout.KNOWLEDGE).resolve()
    if _path_under(resolved, knowledge):
        from services.mcp.outside_picks import knowledge_parts
        picked = [knowledge.joinpath(*parts) for parts in
                  map(knowledge_parts, getattr(ctx, "outside_knowledge", ()) or ()) if parts]
        if not any(_path_under(resolved, folder) for folder in picked):
            return PathDecision(False, "Read denied: this knowledge folder is not open to outside people")
    if _path_under(resolved, (agent_dir / "externals").resolve()):
        home = Path(ctx.external_home).resolve() if external_home_of(ctx) else None
        if home is None or not _path_under(resolved, home):
            return PathDecision(False, "Access denied: another caller's files")
    return None


def _external_write_verdict(resolved: Path, ctx: SecurityContext) -> PathDecision | None:
    """The external-caller write rules, the shared agent memory and another
    caller's tree refused first. ``None`` = no external rule decides."""
    if is_external_ctx(ctx):
        denied = _external_read_denial(resolved, ctx)
        if denied is not None:
            return PathDecision(False, denied.reason.replace("Read denied", "Write denied"))
        if not getattr(ctx, "outside_files_write", False):
            # The files pick at Read only: nothing is written during the
            # conversation (the engines' write tools are floored too; this
            # is where a patch and a Direct builtin are judged).
            return PathDecision(False, "Write denied: writing files is not open to outside people on this line")
        if external_home_of(ctx):
            home = Path(ctx.external_home).resolve()
            if _path_under(resolved, home):
                if resolved != home:
                    for sub in _EXTERNAL_WRITABLE_SUBDIRS:
                        if _path_under(resolved, home / sub):
                            return _ALLOW
                return PathDecision(
                    False,
                    "Write denied: the root of the caller folder is reserved; "
                    "only its workspace/ and context/ subfolders are writable "
                    "on this line.",
                )
        # Nothing of the agent is written from an outside session, whatever
        # role word the context carries: no shared workspace, no knowledge.
        return PathDecision(False, "Write denied: outside people write only their own folder on this line")
    return None


def _own_engine_denial(resolved: Path, ctx: SecurityContext) -> PathDecision | None:
    """What a session that runs from its own scratch engine home (the wrap-up
    after a conversation, the agent's own phone line) never reaches, to read or
    to write, through its own tools or a Docker tool's path: the engine state
    every agent-scope session keeps (``workspace/.claude``, ``workspace/.codex``:
    earlier calls', tasks' and workers' transcripts). The mounts hide it; this
    is their twin. ``None`` = nothing to deny here."""
    if not (ctx.open_line or ctx.wrapup):
        return None
    agent_dir = (_AGENTS_DIR / ctx.agent).resolve()
    if any(_path_under(resolved, agent_dir / layout.WORKSPACE / d) for d in _ENGINE_STATE_DIRS):
        return PathDecision(False, "Access denied: the engine's state of the agent's other sessions")
    return None


def _wrapup_read_denial(resolved: Path, ctx: SecurityContext) -> PathDecision | None:
    """The wrap-up after a conversation reads what an agent-scope run reads,
    but under externals/ only the tree of the person it is for. ``None`` =
    nothing to deny here."""
    agent_dir = (_AGENTS_DIR / ctx.agent).resolve()
    if _path_under(resolved, (agent_dir / "externals").resolve()):
        home = Path(ctx.wrapup_home).resolve() if ctx.wrapup_home else None
        if home is None or not _path_under(resolved, home):
            return PathDecision(False, "Access denied: another caller's files")
        # The engine state of the person's calls: the mounts hide it under
        # the run's own scratch state, and the policy names it the same.
        if any(_path_under(resolved, home / d) for d in _ENGINE_STATE_DIRS):
            return PathDecision(False, "Access denied: the engine's state of this person's calls")
    return None


def _wrapup_write_verdict(resolved: Path, ctx: SecurityContext) -> PathDecision | None:
    """The wrap-up after a conversation writes only the files of the person
    it is for: their tree's ``workspace/`` and ``context/``, never its
    ``context/memory/`` (the memory tool writes that through the platform)
    and nothing of the agent's. ``None`` = not a wrap-up."""
    if not getattr(ctx, "wrapup", ""):
        return None
    refused = PathDecision(False, "Write denied: after a conversation the agent writes only in this person's folder")
    if not ctx.wrapup_home:
        return refused
    home = Path(ctx.wrapup_home).resolve()
    if _path_under(resolved, home / layout.CONTEXT / "memory"):
        return PathDecision(False, "Write denied: this person's memory is written with the memory tool")
    if any(_path_under(resolved, home / sub) for sub in _EXTERNAL_WRITABLE_SUBDIRS):
        return _ALLOW
    return refused


def _mirror_verdict(resolved: Path, ctx: SecurityContext, agent_dir: Path) -> bool | None:
    """Knowledge-library mirrors (knowledge/shared/<source>/…) sit
    inside knowledge but are decided by the covering attachment's
    writable flag, not the session's knowledge tier alone — a
    read-only mirror gets a clean policy denial here instead of
    the kernel's bare EROFS. The shared/ root itself is
    projector-owned: never hand-writable. Libraries are per
    SUBTREE — matching is segment-wise (a library ``marketing``
    never authorizes ``marketing-extra``); a path under the slug
    but outside every attached subtree is denied.
    ``None`` = not a mirror-namespace path."""
    shared_root = (agent_dir / layout.KNOWLEDGE / "shared").resolve()
    rel_parts = _parts_under(resolved, shared_root)
    if rel_parts is None:
        return None
    if not rel_parts:
        return False
    src, sub_parts = rel_parts[0], list(rel_parts[1:])
    for entry in (ctx.knowledge_libraries or ()):
        e_src, e_subdir, e_writable = entry[0], entry[1], bool(entry[2])
        if e_src != src or not e_writable:
            continue
        prefix = e_subdir.split("/") if e_subdir else []
        if sub_parts[: len(prefix)] == prefix:
            return True
    return False


def _check_agent_write(resolved: Path, ctx: SecurityContext, agent_name: str) -> bool:
    """Write access for a single agent dir based on role."""
    agent_dir = (_AGENTS_DIR / agent_name).resolve()

    # Agent-scoped context (no username): workspace/ for the workspace
    # tier, and — ONLY for manager-provenance task fires
    # (ctx.knowledge_rw) — the knowledge tree, under the same
    # per-attachment mirror rule as the owner tier (attachment writable
    # AND provenance, both required). /config stays denied
    # (human-manager-only), memory/ was denied earlier (_is_memory_file
    # precedes this branch).
    if not ctx.username:
        if _path_under(resolved, (agent_dir / layout.WORKSPACE).resolve()):
            # The sandbox's own rule for this mount (read-only below the
            # workspace tier): service sessions run as a manager, while
            # a viewer's own task on a Shared-only agent and an external
            # caller (always a viewer, phone_identity.
            # EXTERNAL_ROUTE_ROLE) keep their role here.
            return roles.can_write_workspace(ctx.role)
        if ctx.knowledge_rw:
            mirror = _mirror_verdict(resolved, ctx, agent_dir)
            if mirror is not None:
                return mirror
            return _path_under(resolved, (agent_dir / layout.KNOWLEDGE).resolve())
        return False

    # Viewer — and any role the table does not know — only own user dir +
    # plans (no workspace, no config, no knowledge). Closed, never open.
    if not roles.can_write_workspace(ctx.role):
        return False

    # Editor / contributor: workspace/ is writable (collaborative);
    # config/ and knowledge/ stay owner-only (they shape agent BEHAVIOR,
    # not workspace state).
    if not roles.can_manage(ctx.role):
        return _path_under(resolved, (agent_dir / layout.WORKSPACE).resolve())

    # Manager / admin (owner tier): workspace/ + config/ + knowledge/
    if _path_under(resolved, (agent_dir / layout.WORKSPACE).resolve()):
        return True
    if _path_under(resolved, (agent_dir / layout.CONFIG).resolve()):
        return True
    mirror = _mirror_verdict(resolved, ctx, agent_dir)
    if mirror is not None:
        return mirror
    if _path_under(resolved, (agent_dir / layout.KNOWLEDGE).resolve()):
        return True
    return False


def _check_write_path(resolved: Path, ctx: SecurityContext) -> PathDecision:
    """Validate a write operation against the security context."""
    # Memory dirs are agent-writable ONLY through the memory tool (the
    # internal API writes server-side and bypasses path policy).
    if _is_memory_file(resolved):
        return PathDecision(
            False,
            "Write denied: memory files are managed by the platform. "
            "Use the `memory` tool to save or revise memories.",
        )

    # OAuth credential files are protected for EVERY role. See
    # _check_read_path for rationale.
    from services import path_roles
    if path_roles.is_protected_credentials_path(resolved):
        return PathDecision(
            False,
            "Write denied: OAuth credentials are protected. "
            "Manage accounts in User Settings, Integrations.",
        )

    # The agent's own CLI config, and the hook scripts and settings the
    # permission system runs from (``.claude/*.json``, the hook scripts,
    # ``.codex/{config.toml,auth.json,hooks.json}`` at a scope root): a
    # session that could rewrite them would remove its own gate for the
    # rest of the session. Every role, admin on admin agent included; the
    # platform writes them proxy-side, never through a tool.
    if path_roles.is_protected_agent_config_path(resolved, writing=True):
        return PathDecision(False, "Write denied: agent CLI config files are protected.")

    # Always-deny targets (even admin on admin agent)
    for deny_path in _ALWAYS_DENY_WRITE:
        if _path_under(resolved, deny_path):
            return PathDecision(False, "Write denied: protected system path")
    # Also deny any file named .env regardless of location
    if resolved.name == ".env":
        return PathDecision(False, "Write denied: .env files are protected")

    denied = (_checks_write_denial(resolved, ctx) or _own_engine_denial(resolved, ctx)
              or _press_denial(resolved, ctx, True) or _agent_state_denial(resolved, ctx, True))
    if denied is not None:
        return denied

    # Admin on admin agent: allow everything else
    if ctx.is_admin_agent and roles.is_admin(ctx.role):
        return _ALLOW

    # Block other users' dirs (MOUNT identity — see the read-path comment).
    if _is_other_users_dir(resolved, ctx.mount_username):
        return PathDecision(False, "Write denied: cannot write to other users' files")

    # External sessions: only their own caller tree under externals/, and
    # only its known subdirs (the root is reserved, like a user dir's root).
    decision = _external_write_verdict(resolved, ctx) or _wrapup_write_verdict(resolved, ctx)
    if decision is not None:
        return decision

    # The sandbox's private /tmp on a local target (HOME, the CLI's runtime
    # tree, scratch files): admitted read + write. Ordered AFTER the memory /
    # OAuth-credential / agent-config / always-deny / .env / cross-user
    # denies above so it can never weaken them. See _is_local_tmp_path;
    # remote gets its own runtime tree from path_policy_v2.
    if _is_local_tmp_path(resolved, ctx):
        return _ALLOW

    # Plan files — handled by sandbox per-user isolation

    # Own user dir: writable by all roles, but only within the known
    # subdirs — the dir ROOT is reserved (the dashboard file browser shows
    # it; strays land next to workspace/ and context/). Mirrors the
    # RO-root + RW-subdir bwrap mount, which is what actually stops the
    # hook-bypassing writers (Codex native tools, Bash, MCP processes).
    if ctx.mount_username:
        own_dir = layout.user_dir(_AGENTS_DIR / ctx.agent, ctx.mount_username).resolve()
        if _path_under(resolved, own_dir):
            for sub in _USER_DIR_WRITABLE_SUBDIRS:
                if _path_under(resolved, own_dir / sub):
                    return _ALLOW
            return PathDecision(
                False,
                "Write denied: the root of your personal folder is "
                "reserved. Write files under its workspace/ subfolder "
                "(or context/ for personal context documents).",
            )

    # Current agent
    if _check_agent_write(resolved, ctx, ctx.agent):
        return _ALLOW

    if ctx.role == roles.VIEWER:
        return PathDecision(False, "Write denied: viewers can only write to personal folders and plans")
    if ctx.role == roles.CONTRIBUTOR:
        return PathDecision(False, "Write denied: contributors write the shared workspace and their personal folders only (knowledge is owner-only)")
    if ctx.role == roles.EDITOR:
        return PathDecision(False, "Write denied: editors cannot modify agent knowledge (owner-only). Agent config is not visible to editors at all.")
    return PathDecision(False, "Write denied: path outside allowed scope for your role")


def check_host_path_access(
    host_path: Path, ctx: SecurityContext, *, writing: bool = False,
) -> PathDecision:
    """Per-role + cross-user RBAC for an already-resolved HOST path under the
    agent tree (``AGENTS_DIR/{agent}/...``). Public wrapper over the read/write
    path checks so hook handlers that resolve an agent-supplied path can
    re-impose the role matrix + the cross-user boundary."""
    return _check_write_path(host_path, ctx) if writing else _check_read_path(host_path, ctx)


def enforce_agent_tree_rbac(
    resolution, ctx: SecurityContext, *, writing: bool = False,
) -> PathDecision:
    """Re-impose per-user/role RBAC on a ``path_policy_v2`` resolution.

    ``path_policy_v2`` is deliberately DB/auth-free — it applies only the
    credential / home-dir / full-FS bands and ADMITS any in-tree path including
    ``/users/OTHER/...``. So EVERY caller that resolves an agent-supplied path
    (the resolve-path / resolve-tool-arg-paths hooks, the display/preview/media
    pull, remote Bash) MUST run this to restore the cross-user + role boundary:
    a viewer still can't read ``/config`` or write ``/knowledge``, and NO role
    may touch another user's ``/users/{other}`` dir. A non-``agent_tree``
    resolution (a satellite-host path) is already gated by the home/full-FS
    policy upstream → ``_ALLOW``."""
    ref = getattr(resolution, "path_ref", None)
    if ref is not None and ref.kind == "agent_tree":
        sandbox_virtual = resolution.sandbox_relative or ("/" + ref.value)
        resolved = _resolve_path(_translate_sandbox_path(sandbox_virtual, ctx))
        return check_host_path_access(resolved, ctx, writing=writing)
    return _ALLOW


def _check_remote_bash_path(
    raw_path: str, ctx: SecurityContext, *, writing: bool,
) -> PathDecision:
    """Validate one Bash path argument on a REMOTE satellite via the remote
    path framework — the SAME two-band policy the file tools use:

      * sandbox-virtual (``/workspace``, ``/users/{u}``, ``/knowledge``,
        ``/config``) → translate to the agent tree and apply per-role RBAC
        (a viewer still can't write ``/knowledge``, etc.).
      * satellite-host absolute (``C:/Users/...``, ``/home/...``, ``/etc/...``)
        → admit per ``remote_machines.allow_full_fs`` (home-only vs full-FS).

    Local sessions never call this (their bwrap mount is the real boundary).
    """
    from services import path_policy_v2 as _v2
    policy_ctx = _v2.context_from_security(ctx)
    res = _v2.resolve_path_for_session(policy_ctx, raw_path, writing=writing, shell_word=True)
    if not res.allowed:
        return PathDecision(False, res.error or "path denied by machine policy")
    # Inside the synced agent tree → per-role + cross-user RBAC; a satellite-host
    # path is already home/full-FS-gated (shared with every hook path handler).
    return enforce_agent_tree_rbac(res, ctx, writing=writing)


def _check_remote_protected_path(
    raw_path: str, ctx: SecurityContext, *, writing: bool,
) -> PathDecision | None:
    """The universal denials of one shell path on a REMOTE machine, for the
    admin floor: the remote resolver's ``protected`` refusals (the machine's
    own OtoDock state, the OAuth credentials, the agent's CLI config) and
    nothing else: the role matrix and the home band stay skipped there."""
    from services import path_policy_v2 as _v2
    res = _v2.resolve_path_for_session(
        _v2.context_from_security(ctx), raw_path, writing=writing, shell_word=True,
    )
    if not res.allowed and res.protected:
        return PathDecision(False, res.error)
    return None


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------

# The tool vocabulary is ``core/events/tool_roles``: this gate dispatches on
# a tool's ROLE (shell / read / glob / search / write / delete / web_fetch /
# …), its PAYLOAD kind (a command, a file path, a search path, a patch, a
# URL) and, for a shell, its DIALECT — never on a name. "Monitor" is Claude
# Code's background-command runner ("same permission rules as Bash",
# bash-flavored on all platforms) and presents tool_name="Monitor" to the
# hook; PowerShell is Windows-native (also Lin/Mac opt-in): both are role
# ``shell``, dialects posix and powershell, and route through the command
# gate (dangerous-deny / tier / cross-user path / credential backstops) in
# every mode. A tool the vocabulary does not know is refused outright when
# it carries a command (``tool_roles.SHELL_PAYLOAD_KEYS`` — the fail-closed
# rule: a future shell-like tool must be declared, never run ungated) and
# otherwise gets the catastrophe net below.


def _unknown_tool_dangerous_scan(tool_input: dict) -> "PathDecision":
    """Cross-platform catastrophe net for an UNDECLARED tool with a
    structured payload (no command key — those are refused before this
    runs). Scans string arg values for the POSIX + PowerShell dangerous
    patterns ONLY — never the credential / agent-config regex (that would
    false-deny natural-language tool args). Allows otherwise."""
    for value in tool_input.values():
        if not isinstance(value, str) or not value:
            continue
        if _NUL in value:
            return PathDecision(False, f"Denied (dangerous command): {_NUL_REASON}")
        for pattern, reason in _DANGEROUS_PATTERNS:
            if pattern.search(value):
                return PathDecision(False, f"Denied (dangerous command): {reason}")
        # The same catastrophes written through shell quoting (``$'/'``).
        seen = _catastrophe_seen(value, words=True)
        if seen is not None:
            return PathDecision(False, f"Denied (dangerous command): {seen}")
        for pattern, reason in _POWERSHELL_DANGEROUS_PATTERNS:
            if pattern.search(value):
                return PathDecision(False, f"Denied (dangerous command): {reason}")
    return _ALLOW


def _protected_tool_path_denial(
    tool_name: str, tool_input: dict, ctx: SecurityContext,
) -> PathDecision | None:
    """The universal denies of a file tool's path, for the caller that skips
    the role matrix: OAuth credentials, the agent's own CLI config (read and
    write) and, on a write, the platform's hook scripts and settings and the
    agent's checks folder (``_checks_write_denial``). A local
    path is checked on its resolved candidates; a satellite path through the
    remote resolver, whose ``protected`` flag marks exactly these denials."""
    if tool_roles.payload_of(tool_name) not in (tool_roles.FILE_PATH, tool_roles.SEARCH_PATH):
        return None
    raw_path = tool_roles.payload_value(tool_name, tool_input)
    if not raw_path:
        return None
    writing = tool_roles.writes(tool_name)
    verb = "Write" if writing else "Read"
    if ctx.placement.needs_path_translation:
        from services import path_policy_v2 as _v2
        res = _v2.resolve_path_for_session(
            _v2.context_from_security(ctx), raw_path, writing=writing,
        )
        why = _v2.refusal_of(res, ctx.placement) if res.allowed or res.protected else ""
        return PathDecision(False, f"{verb} denied: {why}") if why else None
    from services import path_roles
    for cand in _resolve_candidates(raw_path, ctx):
        if path_roles.is_protected_credentials_path(cand):
            return PathDecision(
                False,
                f"{verb} denied: OAuth credentials are protected. "
                "Manage accounts in User Settings, Integrations.",
            )
        if path_roles.is_protected_agent_config_path(cand, writing=writing):
            return PathDecision(False, f"{verb} denied: agent CLI config files are protected.")
        denied = _checks_write_denial(cand, ctx) if writing else None
        if denied is not None:
            return denied
    return None


#: What the card of a write with no path says.
NO_PATH_WRITE_REASON = "Write denied: this change names no file, so it cannot be checked. Try it again."
#: What a call whose input is no object meets (no engine sends one).
NOT_AN_OBJECT_REASON = "Denied: this call's input is not a set of named values, so it cannot be checked."


_GLOB_WILD = re.compile(r"[*?\[{]")
_DRIVE = re.compile(r"[A-Za-z]:[\\/]")


def _glob_place(pattern: str, tool_input: dict) -> str:
    """The place a glob's pattern names beyond its search path, or "": the
    folders before its first wild letter, for a pattern from a root (``/``,
    ``~``, a drive, a leading backslash, a network share) or one with a
    ``..`` part, the latter folded against the search's path when the call
    names one."""
    if not pattern:
        return ""
    head = _GLOB_WILD.split(pattern, 1)[0]
    # Windows reads a leading backslash as the drive's root and two as a
    # network share's name, as it reads a drive letter: rooted, either slash.
    windows = _DRIVE.match(head) is not None or head.startswith("\\")
    rooted = windows or head.startswith(("/", "~"))
    seps = "/\\" if windows else "/"
    if not rooted and ".." not in re.split("[" + re.escape(seps) + "]", head):
        return ""
    cut = max(head.rfind(c) for c in seps)
    fixed = head[:cut] if cut > 0 else head[:1] if cut == 0 else head
    if _DRIVE.match(head) and len(fixed) == 2:
        fixed = head[:3]
    base = tool_input.get("path")
    if rooted or not isinstance(base, str) or not base:
        return fixed
    if _DRIVE.match(base):
        return ntpath.normpath(ntpath.join(base, fixed))
    return posixpath.normpath(posixpath.join(base, fixed))


def check_tool_access(
    tool_name: str,
    tool_input: dict,
    ctx: SecurityContext,
    *,
    cwd: str | None = None,
) -> tuple["PathDecision", str | None]:
    """Check whether a tool call is allowed given the security context.

    Returns (PathDecision, new_plan_filename_or_None).
    The second element is non-None when a Write creates a new plan file
    that should be added to the session's allowed plan set.

    ``cwd``: the folder an engine's call for a patch names, which the
    patch's relative file names are judged in (None: the call names none).

    MCP tools (mcp__*), internal tools, and tools without file paths
    are always allowed (they're gated by per-agent mcp-config.json
    and mode-based logic respectively).
    """
    # Every rule below reads the input's named values: one that is no object
    # is refused here, for every tool, rather than raise in a caller.
    if not isinstance(tool_input, dict):
        return PathDecision(False, NOT_AN_OBJECT_REASON), None

    # MCP tools: separate processes, gated by per-agent mcp-config.json
    if tool_name.startswith("mcp__"):
        return _ALLOW, None

    role = tool_roles.role_of(tool_name)
    payload = tool_roles.payload_of(tool_name)

    # An UNDECLARED tool, ahead of everything (the admin fast path included):
    # with a command payload it is refused — a shell-like tool the platform
    # does not route must never run ungated, on any placement, in any mode;
    # with a structured payload it gets the catastrophe net.
    if not role:
        if tool_roles.carries_command(tool_input):
            return PathDecision(
                False,
                f"{tool_name} is not a tool this platform knows; a command tool "
                "must be declared in core/events/tool_roles.py",
            ), None
        return _unknown_tool_dangerous_scan(tool_input or {}), None

    # Shell tools — full command gate (dangerous-deny + tier + cross-user
    # path + credential / agent-config backstops). Placed BEFORE the admin
    # fast-path + remote _ALLOW so the backstops fire for every caller; the
    # admin-on-admin fast path lives INSIDE _check_bash / _check_powershell
    # (after the backstops), matching the pre-existing contract. bwrap
    # restricts the filesystem locally; the gate restricts command types +
    # path args (the only cross-user gate on a satellite).
    if role == tool_roles.SHELL:
        command = tool_roles.payload_value(tool_name, tool_input)
        # No system runs a longer line: such a command is refused unread.
        if check_call.over_door(command):
            return PathDecision(False, check_call.sentence(check_call.SIZE, tool_name)), None
        if tool_roles.dialect_of(tool_name) == tool_roles.POWERSHELL:
            return _check_powershell(command, ctx), None
        return _check_bash(command, ctx), None

    # A URL fetch: SSRF prevention
    if role == tool_roles.WEB_FETCH:
        return _check_webfetch(tool_roles.payload_value(tool_name, tool_input), ctx), None

    # A patch (Codex's apply_patch): the patch text names its files. Each
    # one gets the Read/Write role check, so a patch cannot read a protected
    # file (an "Update" with a "Move to" is a copy) or write outside the
    # caller's writable subfolders. On a satellite the paths resolve the way
    # Write/Edit resolve there (home band, allow_full_fs, in-tree RBAC).
    if payload == tool_roles.PATCH:
        if ctx.placement.needs_path_translation:
            return _check_apply_patch_remote(tool_input, ctx, cwd), None
        return _check_apply_patch(tool_input, ctx, cwd), None

    # The Codex approval bridge gates a multi-file change as one file-path
    # write whose ``_codex_paths`` lists every file (``file_path`` is the
    # first). Each extra path takes the same decision as a write of its own,
    # so no file of the change escapes the gate; the mode logic then runs
    # once.
    extra_paths = (tool_input.get("_codex_paths")
                   if role == tool_roles.WRITE and payload == tool_roles.FILE_PATH else None)
    if extra_paths is not None and not isinstance(extra_paths, list):
        return PathDecision(False, NO_PATH_WRITE_REASON), None
    for extra in (extra_paths or [])[1:]:
        if not isinstance(extra, str) or not extra:
            return PathDecision(False, NO_PATH_WRITE_REASON), None  # an entry that names no file would go unchecked
        decision, _ = check_tool_access(tool_name, {"file_path": extra}, ctx)
        if not decision.allowed:
            return decision, None

    # A write that names no file (a Codex change whose approval arrived with
    # no path to it, a malformed call): the path is all the checks below
    # read, the protected set included, so there is nothing to allow it on.
    if tool_roles.writes(tool_name) and payload == tool_roles.FILE_PATH \
            and not tool_roles.payload_value(tool_name, tool_input):
        return PathDecision(False, NO_PATH_WRITE_REASON), None

    # A glob's pattern can name a place beyond its search path: that place is
    # judged as the search's own place would be, in every placement.
    place = _glob_place(tool_roles.glob_pattern(tool_name, tool_input), tool_input)
    if place:
        decision, _ = check_tool_access(tool_name, {"path": place}, ctx)
        if not decision.allowed:
            return decision, None

    # An engine's file tool opens a path by its own reading of the text: every
    # check below, the admin fast path's too, judges the text it opens.
    if payload in (tool_roles.FILE_PATH, tool_roles.SEARCH_PATH):
        from services import path_policy_v2 as _v2
        why = _v2.native_text_refusal(tool_roles.payload_value(tool_name, tool_input), ctx.placement)
        if why:
            return PathDecision(False, why), None

    # Admin on admin agent: skip the role matrix — never the universal
    # protected set, which the read and write checks below enforce for
    # everyone else (Bash gets it from its own raw-command backstops).
    if ctx.is_admin_agent and roles.is_admin(ctx.role):
        return (_protected_tool_path_denial(tool_name, tool_input, ctx) or _ALLOW), None

    # Remote satellites: delegate to the remote path-policy framework.
    # The satellite hosts its own filesystem the proxy has no direct
    # access to; the framework applies a two-band policy:
    #
    #   - INSIDE the satellite's synced agent tree: translate the
    #     satellite-host path back to sandbox-virtual form and apply
    #     normal per-role RBAC so a viewer still can't write to
    #     /knowledge/, an editor still can't write to /config/, etc.
    #   - OUTSIDE the synced tree: admit paths under the OS user's
    #     home directory by default, plus any path when the machine's
    #     ``allow_full_fs`` policy is True. Reject everything else.
    if ctx.placement.needs_path_translation:
        if payload not in (tool_roles.FILE_PATH, tool_roles.SEARCH_PATH):
            # The shells, the URL fetch, the patch and the MCP tools were
            # checked above; every other declared tool is structured.
            return _ALLOW, None
        # A notebook edit carries its path as `notebook_path`: the payload
        # table names the key, so notebook writes get the same remote policy.
        _path_key = tool_roles.payload_key(tool_name, tool_input)
        raw_path = tool_input.get(_path_key, "") if _path_key else ""
        if not raw_path:
            return _ALLOW, None
        policy_ctx = _v2.context_from_security(ctx)
        is_write = tool_roles.writes(tool_name)
        resolution = _v2.resolve_path_for_session(
            policy_ctx, raw_path, writing=is_write,
        )
        why = _v2.refusal_of(resolution, ctx.placement)
        if why:
            return PathDecision(False, why), None
        # Native CLI tools (Read/Write/Edit/Glob/Grep) execute on the
        # satellite and pass the LLM's path verbatim to the OS — a
        # sandbox-virtual form (`/workspace/...`, `/users/{u}/...`) misses
        # there (Linux/macOS: ENOENT; Windows: a silent drive-rooted
        # miswrite at `C:\users\...`), and `~/...` is shell syntax the file
        # tools don't expand. The resolver already computed the
        # satellite-host equivalent, so hand it back as a rewritten tool
        # input: the permission hook returns it as PreToolUse
        # ``updatedInput`` and the call runs against the real path.
        _updated_input = None
        if resolution.access_path and _path_key and _is_virtual_form(raw_path, policy_ctx):
            _updated_input = {**tool_input, _path_key: resolution.access_path}
        # In-tree paths: defer to local RBAC against the sandbox-virtual
        # form (same admission semantics whether the LLM wrote
        # /workspace/foo.png or the host equivalent under the agent's
        # synced root).
        #
        # Note: this validates against the PROXY-side host path
        # (`_AGENTS_DIR/<slug>/...`), not the satellite-host path the
        # native tool will actually use. This works correctly because
        # the role-based RBAC checks are STRUCTURAL — they ask "is this
        # path under /workspace/ or /knowledge/ or /config/?" and apply
        # the per-role allow/deny rules. The directory structure under
        # the agent root is identical on the proxy and the satellite
        # (`workspace/`, `users/{u}/`, `config/`, `knowledge/`), so a
        # path that the proxy classifies as `/knowledge/foo` IS in the
        # `/knowledge/` subtree on the satellite too. No FS-ACL checks
        # against the actual disk happen here — those would require the
        # path to literally exist on the proxy which it usually doesn't
        # for remote sessions. Don't refactor this without preserving
        # the structural-equivalence invariant.
        if resolution.path_ref and resolution.path_ref.kind == "agent_tree":
            sandbox_virtual = resolution.sandbox_relative or (
                "/" + resolution.path_ref.value
            )
            translated = _translate_sandbox_path(sandbox_virtual, ctx)
            resolved = _resolve_path(translated)
            decision = (
                _check_write_path(resolved, ctx) if is_write
                else _check_read_path(resolved, ctx)
            )
            if decision.allowed and _updated_input is not None:
                decision = _dc_replace(decision, updated_input=_updated_input)
            return decision, None
        # Satellite-host path admitted by home / full-FS policy — no
        # additional role check (the per-machine policy IS the gate).
        # (`~/...` still lands here after expansion — return the expanded
        # host path so the file tools, which don't do tilde expansion,
        # actually reach it.)
        if _updated_input is not None:
            return PathDecision(allowed=True, updated_input=_updated_input), None
        return _ALLOW, None

    # A file-path tool (a read, a write, a delete; a notebook edit names its
    # arg `notebook_path` — the payload table knows)
    if payload == tool_roles.FILE_PATH:
        raw_path = tool_roles.payload_value(tool_name, tool_input)
        if not raw_path:
            return _ALLOW, None  # a read with no path errors by itself (a write was refused above)
        # Translate sandbox-internal paths to host paths for validation
        translated = _translate_sandbox_path(raw_path, ctx)
        resolved = _resolve_path(translated)

        # Plan file isolation: sandbox isolates plans per-user — allow all
        # plan file ops; a write there registers the plan's name.
        if _path_under(resolved, _PLANS_DIR):
            new_plan = resolved.name if tool_roles.writes(tool_name) else None
            return _ALLOW, new_plan

        return _check_path_arg(raw_path, ctx, writing=tool_roles.writes(tool_name)), None

    # A search tool (a glob, a grep) — the 'path' key, optional
    if payload == tool_roles.SEARCH_PATH:
        raw_path = tool_roles.payload_value(tool_name, tool_input)
        if not raw_path:
            return _ALLOW, None  # defaults to cwd, within scope
        return _check_path_arg(raw_path, ctx, writing=False), None

    # Every other declared tool (a subagent, the task list, the checklist,
    # tool discovery, …) carries a structured payload: allow.
    return _ALLOW, None


# ---------------------------------------------------------------------------
# Sibling-module facade
# ---------------------------------------------------------------------------
# The shell command-gate and the prompt builder live in sibling modules to keep
# this file readable; re-export the symbols the dispatcher above + external
# callers reference. (Imported at the bottom so the sibling modules can import
# this module's core symbols without a cycle.)
from auth.path_prompt import (  # noqa: F401
    _build_execution_environment_section,
    build_permission_context as build_permission_context,
)
from auth.path_shell import (
    _DANGEROUS_PATTERNS,
    _NUL,
    _NUL_REASON,
    _POWERSHELL_DANGEROUS_PATTERNS,
    _catastrophe_seen,
    _check_bash,
    _check_powershell,
    _check_webfetch,
)

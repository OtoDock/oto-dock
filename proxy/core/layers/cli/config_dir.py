"""The Claude Code CLI's per-session config dir — ``.claude`` under a
session's scope root: ``settings.json`` (the platform's four hooks, the
built-in tools the platform denies, the session's own denials), the hook
scripts and the stdio interceptor, the skills dir.

The engine's body of what ``core/sandbox/session_config_dir`` keeps generic
(where the dir lives, what every engine installs). Reached through
``CLIExecutionLayer.prepare_config_dir``; two other callers ask for THIS
tree by name and say why where they do — the app buttons' headless exec and
Direct LLM, which keep their plans dir and in-process MCP config home in it.
Never imports ``layer.py`` (the package ``__init__`` would close a cycle).
"""

from __future__ import annotations

import json
import logging
import posixpath
import stat
from pathlib import Path

from core.layers.cli import cli_start_settings
from core.sandbox import session_config_dir as scd
from services import path_roles

logger = logging.getLogger("otodock.sandbox")


# Claude Code CLI built-in tools that are denied on this platform.
#
# These tools either:
#   (a) reach the user's claude.ai personal account (Cron*, RemoteTrigger,
#       PushNotification, mcp__claude_ai_*) — agents on this platform must
#       not act on the user's claude.ai account.
#   (b) collide with platform features (RemoteTrigger ↔ our triggers,
#       Cron* ↔ our schedules, PushNotification ↔ our notifications).
#   (c) are server-side context irrelevant (ScheduleWakeup is for Claude
#       Code's local /loop dynamic mode).
#
# The platform's own equivalents (tasks, schedules, notifications,
# triggers, google-workspace MCP) replace each of these with a per-user
# permissioned, scoped version. The Task* family (TaskCreate / TaskGet /
# TaskList / TaskUpdate / TaskOutput / TaskStop) is intentionally KEPT —
# those are Claude Code's session-internal todo tracking, useful and
# distinct from our persistent task system. Shipped to a satellite as the
# start payload's ``disallowed_tools`` (``remote.py``), so a remote session
# denies the same set.
DISALLOWED_BUILTIN_TOOLS = [
    # Claude.ai cron jobs (collides with our schedules)
    "CronCreate",
    "CronDelete",
    "CronList",
    # Claude.ai webhook triggers (collides with our triggers)
    "RemoteTrigger",
    # Claude.ai push notifications (collides with our notifications)
    "PushNotification",
    # /loop dynamic-mode helper — server-side agent context, irrelevant
    "ScheduleWakeup",
    # Claude.ai personal-account integrations — we have our own
    # google-workspace MCP with per-user OAuth on the platform
    "mcp__claude_ai_Gmail__authenticate",
    "mcp__claude_ai_Gmail__complete_authentication",
    "mcp__claude_ai_Google_Calendar__authenticate",
    "mcp__claude_ai_Google_Calendar__complete_authentication",
    "mcp__claude_ai_Google_Drive__authenticate",
    "mcp__claude_ai_Google_Drive__complete_authentication",
    # "Skill" was denied here until 2026-07 ("parallel memory path"). It is
    # now ALLOWED: platform-managed on-demand skills are materialized into
    # .claude/skills/ (skills_materializer) and the Skill tool is their
    # activation surface. The no-parallel-memory guarantee moved from tool
    # denial to reconciliation — agent-written skill content is reverted /
    # quarantined at every session start. Unmanaged skill SOURCES stay
    # closed elsewhere: bundled CLI skills via
    # CLAUDE_CODE_DISABLE_BUNDLED_SKILLS=1 and plugin skills via the
    # "enabledPlugins" entries (both cli_start_settings, on every side).
    # Claude.ai artifacts: the tool publishes to the signed-in claude.ai
    # account, which on a pool login is the pool owner's; the platform's
    # apps and display artifacts are the in-platform equivalent.
    "Artifact",
    "ArtifactComments",
    "ArtifactData",
    "ArtifactCheck",
]


def build_settings(sandbox_claude_dir: str, *, cleanup_days: int = 0) -> dict:
    """The ``settings.json`` a session runs with, on sandbox-internal paths
    (``cli_start_settings.settings``, the one copy the satellite runs too).

    ``sandbox_claude_dir`` is the sandbox-internal ``.claude`` path
    (``/users/alice/.claude``, ``/caller/.claude`` or ``/workspace/.claude``).
    The file is the scope's, shared by every session of that scope, and the
    CLI reloads it live, so it carries only the platform-wide deny list and
    the state files the path judge refuses to read, which depend on the
    scope roots alone (``path_roles.engine_read_denials``): a
    session's own denials (an external caller's shell, a judge's write
    tools) ride its argv and the hook floor, or a judge would take the write
    tools off the judged person's live chats.

    The platform's own values: Claude Code's sandbox off (the platform
    already wraps the CLI in a bwrap of its own, SandboxBuilder), the status
    line always (the platform ships its script), every start part, and the
    hook waits of ``session_config_dir``. ``cleanup_days`` is the window of
    Claude Code's own clean-up (``retention.engine_record_days``).
    """
    # Each hook runs the sandbox's python, named by its resolved path (a
    # bare name would take a directory earlier on PATH) in isolated mode (no
    # PYTHON* variable, no user site, no script directory on the path), so
    # nothing the agent sets in its environment changes what a hook executes.
    py = scd.sandbox_python()
    from core.session.start_context import HOOK_PARTS

    return cli_start_settings.settings(
        lambda script: f'{py} -I "{sandbox_claude_dir}/{script}"',
        gate_timeout=scd.LONG_HOOK_TIMEOUT_S,
        stop_timeout=scd.STOP_HOOK_TIMEOUT_S,
        deny=[*DISALLOWED_BUILTIN_TOOLS, *path_roles.engine_read_denials()],
        status_line=True,
        start_parts=HOOK_PARTS,
        inner_sandbox_off=True,
        cleanup_days=cleanup_days,
    )


def _remove_cli_memory(agent_name: str, claude_dir: Path) -> None:
    """Remove ``projects/<project>/memory`` of an engine folder beneath the
    agent's real folder (``core.agent_folder``), never through a link below
    it: the projects are the real folders of one listing, a ``memory``
    folder goes with its tree and a link or a file at that name goes alone
    (a link's target stays). A failure is logged and never stops the
    start."""
    from core.agent_folder import beneath_agent
    from services.infra import safe_fs
    try:
        root, base = beneath_agent(claude_dir, agent_name)
        rel = posixpath.join(base, "projects")
        projects = []
        for step in safe_fs.walk_beneath(root, rel):
            projects = list(step.dirs)
            break
    except OSError:
        return
    for proj in projects:
        target = f"{rel}/{proj}/memory"
        try:
            st = safe_fs.lstat_beneath(root, target)
            if stat.S_ISDIR(st.st_mode):
                safe_fs.rmtree_beneath(root, target, missing_ok=True)
            else:
                safe_fs.unlink_beneath(root, target, missing_ok=True)
        except FileNotFoundError:
            continue
        except OSError:
            logger.debug("CLI memory folder %s/%s not removed", claude_dir, proj, exc_info=True)


def ensure_persistent_claude_dir(
    agent_name: str,
    *,
    username: str = "",
    scope: str = "user",
    external_home=None,
    outside_picks=None,
    kind_rule=None,
) -> Path:
    """Create or refresh the persistent ``.claude`` dir for a session and
    return its host path (``session_config_dir.scope_config_dir`` says
    where: the user's tree, the agent workspace, or an external caller's
    private tree, mounted at ``/caller/.claude``).

    Writes ``settings.json`` (the hooks, the platform-wide deny list, the
    window of Claude Code's own clean-up) and the hook scripts. Plans and
    session data the CLI creates are left untouched. The window is a
    database read: never on the event loop.
    """
    claude_dir, sandbox_claude_dir = scd.scope_config_dir(
        agent_name, ".claude", username=username, scope=scope, external_home=external_home,
    )

    # Defensive cleanup: Claude Code CLI's built-in auto-memory (slash
    # ``/memory`` command + auto-imports from ``MEMORY.md``) writes to
    # ``.claude/projects/{cwd-encoded}/memory/`` and runs PARALLEL to our
    # otodock memory system (topic files under ``knowledge/memory/`` +
    # ``users/{u}/context/memory/``). Two coexisting memory systems confuses
    # the LLM (it doesn't know which is canonical) and persists facts the
    # platform never gates. Wipe each session start so otodock-memory is
    # the only durable memory the agent sees. Session
    # JSONLs (sibling files in ``projects/{id}/``) are left untouched —
    # only the ``memory/`` subdir is removed.
    _remove_cli_memory(agent_name, claude_dir)

    from services.infra import retention
    settings = build_settings(sandbox_claude_dir, cleanup_days=retention.engine_record_days())
    scd.write_if_changed(claude_dir / "settings.json",
                         (json.dumps(settings, indent=2) + "\n").encode())
    scd.install_hook_scripts(claude_dir)

    # Reconcile the platform-managed on-demand skills dir (fail-soft — a
    # skills problem must never block a session start). See
    # skills_materializer for the full protocol.
    from core.sandbox.skills_materializer import materialize_skills_for_sandbox
    materialize_skills_for_sandbox(agent_name, claude_dir, username=username,
                                   outside_picks=outside_picks, kind_rule=kind_rule)

    scd.restrict_dir(agent_name, claude_dir)

    logger.debug(
        "Prepared .claude/ dir: %s "
        "(agent=%s, user=%s)",
        claude_dir, agent_name, username or '(none)'
    )
    return claude_dir

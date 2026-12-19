"""The start settings of a Claude Code session, in one copy for the platform
and a paired computer: the ``settings.json`` it runs with (``settings``),
the environment flags every spawn sets (``spawn_env``) and the command line
flags every spawn passes (``START_FLAGS``).

Each side calls these with its own values and writes what they return where
it writes today: the platform's ``config_dir.build_settings``, ``spawn.py``
and ``sandbox/env_builder.py``; the satellite's ``cli_session`` (a headless
session, its terminal's settings and a pushed file written back) and
``terminal/pty_session``. Its own values are the hook commands (the
platform's sandbox python in isolated mode, the satellite's
``config.hook_command``), its hook waits, the deny list it holds or was
shipped, whether the status line's script is there and how many start parts
the platform serves. Nothing here reads or writes a file, and no credential
passes through: the terminal's key helper, which carries the API key, stays
with each side's spawn.

Standard library only, Python 3.10: the satellite carries a byte-identical
copy (``scripts/sync-satellite-code.sh``, ``SHARED_CLI_START_SETTINGS_HASH``).
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Callable, Sequence


def self_hash() -> str:
    """SHA256 of this module's source: the satellite's drift check."""
    try:
        with open(__file__, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


# Claude Code's built-in plugins (2.1.287 and later ship "mods": plugins
# whose handlers can change the CLI's behaviour and run ahead of a
# non-managed PreToolUse hook). An empty ``enabledPlugins`` map leaves the
# built-ins ON (verified: ``cc-plugin-plugin-authoring`` loaded under the
# platform's settings and its skill reached the session), and a remote
# feature flag can switch on a built-in that shipped dark, so only the four
# the platform wants stay on — ``cc-plugin-agents-md`` (AGENTS.md),
# ``cc-plugin-diff`` (/diff), ``cc-plugin-telemetry`` and the managed-only
# ``cc-plugin-sec-default`` (the deny-first guard) — and every other built-in
# the binary names is off by name, so no flag can add a skill, an agent, a
# tool, an MCP server, a command or a reply-mod. ``agents-md`` and
# ``telemetry`` load on 2.1.281 too; older CLIs ignore an id they do not know.
DISABLED_BUILTIN_PLUGINS = (
    "cc-plugin-plugin-authoring@builtin",
    "cc-plugin-you-should-know@builtin",
    "cc-plugin-claude-test@builtin",
    "cc-plugin-mods-guide@builtin",
    "cc-plugin-mermaid@builtin",
    "cc-plugin-responsive-mode@builtin",
    "cc-plugin-tips@builtin",
    # 2.1.306: charts drawn in the transcript, a chart tool and charts under
    # MCP results. 2.1.312: the developer docs of platform.claude.com as an
    # HTTP MCP server, with a claude-api skill. Both dark behind remote flags.
    "cc-plugin-easel@builtin",
    "cc-plugin-claude-platform@builtin",
    # 2.1.322: the account-email check, on under these settings, refuses a
    # shell command holding the signed-in email and a User-Agent without
    # asking. The platform's gate judges commands; a refusal of its own ends
    # an unattended run's call with no card to answer.
    "cc-plugin-privacy@builtin",
    # 2.1.333 made the terminal's progress bar, the tab title's mark, the
    # example prompts and the spinner's and turn-end words built-ins, and the
    # words mod also runs headless. buddy, keep-awake and plan load only
    # behind a remote flag. The managed-only cc-plugin-hipaa-default is a
    # guard like sec-default and stays.
    "cc-plugin-verbs@builtin",
    "cc-plugin-example-prompts@builtin",
    "cc-plugin-promos@builtin",
    "cc-plugin-terminal-progress@builtin",
    "cc-plugin-title-mark@builtin",
    "cc-plugin-buddy@builtin",
    "cc-plugin-keep-awake@builtin",
    "cc-plugin-plan@builtin",
)

# The events that carry a finished call's result to the forwarder, the card's
# one source on a headless chat. Claude Code runs PostToolUse for a call that
# succeeded and PostToolUseFailure for one that failed: a non-zero exit it
# reads as an error, a command stopped by a signal (the memory guard's stop),
# a missing file, an MCP error (probed on 2.1.312 and 2.1.325). A refused or
# interrupted call runs neither.
TOOL_RESULT_EVENTS = ("PostToolUse", "PostToolUseFailure")

# Every spawn, headless or terminal. Claude Code 2.1.267 and later records the
# system prompt on a conversation's first request and re-sends the record on
# every later request and on --resume; the platform re-sends the prompt file
# on every start on purpose (a fresh persona, memory topics, skills, the
# client context), so the recording is off. Only the platform's
# settings.json is read: a plugin a person enables from a terminal at the
# local scope lands in settings.local.json, which the platform never
# rewrites. Only the tool servers ``--mcp-config`` names start, the
# platform's own: one that the account record, a plugin, a folder's
# ``.mcp.json`` or a claude.ai account names never does (measured on
# 2.1.325 and 2.1.346; with no ``--mcp-config`` none starts). The flags exist
# on 2.1.281.
START_FLAGS = ("--system-prompt-snapshot", "off", "--setting-sources", "user", "--strict-mcp-config")


def spawn_env(bash: str) -> dict[str, str]:
    """The environment flags every Claude Code spawn sets, over whatever the
    spawn's environment carried before. ``bash`` is the side's root-owned
    bash (``codex_start_settings.root_bash``, the one the permission check
    reads and Codex's lines go to), "" for none."""
    return {
        # Claude Code's own auto memory off: the platform's memory (topic
        # files injected by the prompt builder, written through memory-mcp) is
        # the one store. Paired with ``autoMemoryEnabled: false`` in
        # ``settings`` and the start's removal of the CLI's memory folders.
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
        # The CLI's own updater off, so an install keeps the platform's pin
        # (VERSIONS.md). Paired with ``autoUpdates: false`` in ``settings``.
        "DISABLE_AUTOUPDATER": "1",
        # The platform is the only skill source: the CLI's bundled skills and
        # workflows ship outside its install, approval and version pinning.
        # Platform skills arrive as the materialized .claude/skills/.
        "CLAUDE_CODE_DISABLE_BUNDLED_SKILLS": "1",
        # Claude Code 2.1.219 lets sub-agents spawn nested sub-agents (depth
        # 3) by default. A nested one is invisible to the platform (stream-json
        # shows it only under --forward-subagent-text, never passed), so it
        # would spend with no badge, widget or task accounting: depth 1.
        "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH": "1",
        # Claude Code 2.1.233 removed the Todo and Task tools on the newer
        # models; the dashboard's live todo checklist is fed by their frames.
        "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1",
        # The advisor tool (a remote flag on a claude.ai login) is a second
        # model call the result frame does not count: the platform could
        # neither meter nor show it.
        "CLAUDE_CODE_DISABLE_ADVISOR_TOOL": "1",
        # Claude Code connects its stdio tools a few at a time (3 by default)
        # and holds the first turn until all are connected; a program that
        # really starts takes a second or more. Twice the cores, 3 to 16,
        # start together. A stand-in's fingerprint leaves the name out
        # (``stdio_path_interceptor``).
        "MCP_SERVER_CONNECTION_BATCH_SIZE": str(min(16, max(3, 2 * (os.cpu_count() or 1)))),
        # The shell Claude Code runs each command in, whatever shell the
        # person's account names. Claude Code resolves it once per process
        # and keeps a value only when it names bash or zsh: "" (Windows, no
        # root-owned bash at the two paths) leaves the account's shell.
        "CLAUDE_CODE_SHELL": bash,
        # A program Claude Code hands each command to (and its hooks and
        # tool servers), and a script it sources before each command: either
        # would decide what runs, so none, whoever's environment named one.
        # Claude Code takes "" for unset.
        "CLAUDE_CODE_SHELL_PREFIX": "",
        "CLAUDE_ENV_FILE": "",
        # A chat goes on with another of the pool's sign-ins by design (the
        # pool's failover, and its swap under a running process). Without
        # this Claude Code stops before it continues a session that another
        # account or key began, and a terminal asks first. A variable and not
        # the flag: an older CLI ignores an unknown variable and refuses an
        # unknown flag, so a computer between two pins still starts.
        "CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG": "1",
        # When auto mode cannot check a call, the call is refused either way.
        # Without this Claude Code marks the reply an error and exits 1 when
        # the process's input closes on it. With it the reply keeps its old
        # shape and the exit code stays 0.
        "CLAUDE_CODE_DISABLE_UNCHECKED_ACTIONS_ERROR": "1",
        # A command's shell, and the start-up files it reads, start only once
        # the gate has answered the call, so the start-up file rule acts
        # before anything of the command runs.
        "CLAUDE_CODE_DISABLE_SHELL_HEAD_START": "1",
    }


def _hook(command: str, timeout: int, **extra: object) -> list[dict]:
    """One event's entry: every call (empty matcher), one command."""
    return [{"matcher": "", "hooks": [{"type": "command", "command": command, "timeout": timeout, **extra}]}]


def settings(
    hook: Callable[[str], str],
    *,
    gate_timeout: int,
    stop_timeout: int,
    deny: Sequence[str] | None,
    status_line: bool,
    start_parts: int,
    inner_sandbox_off: bool = False,
    cleanup_days: int = 0,
) -> dict:
    """The ``settings.json`` a Claude Code session runs with.

    ``hook`` names the command that runs a hook script, by the script's file
    name. ``gate_timeout`` and ``stop_timeout`` are the side's waits on the
    gate and on the Stop hook (an hour past the platform's own wait on a
    person, so the platform answers first). ``deny`` is the built-in tools
    the platform denies on every session (none or empty: no deny block).
    ``status_line`` writes the terminal's status line command, which only a
    terminal runs. ``start_parts`` is the number of start entries (none at
    0). ``inner_sandbox_off`` turns Claude Code's own sandbox off, for a
    session the platform's sandbox already wraps. ``cleanup_days`` is the
    window of Claude Code's own clean-up (none at 0: the CLI's 30 days).
    """
    out: dict = {}
    if inner_sandbox_off:
        # Nested in the platform's own bwrap, Claude Code's sandbox is
        # redundant and has failed on nested namespaces in 2.1.x.
        # failIfUnavailable=False keeps the CLI starting if a build turns it
        # back on and it cannot set up.
        out["sandbox"] = {"enabled": False, "failIfUnavailable": False}
    out.update({
        # Claude Code's auto memory off (``/memory`` and the auto-import of
        # ``.claude/projects/{cwd}/memory/MEMORY.md``): the platform's memory
        # is the one store, and two would split the agent's view. CLAUDE.md
        # imports still work. Paired with the environment flag in
        # ``spawn_env``.
        "autoMemoryEnabled": False,
        # The CLI's own updater off, paired with the environment flag.
        "autoUpdates": False,
        # The platform is the only skill source: with the Skill tool allowed,
        # no marketplace plugin is enabled and every built-in but the four
        # the platform keeps is off by name. The spawns read this file alone
        # (``START_FLAGS``), so a plugin enabled from a terminal at the local
        # scope never outranks it.
        "enabledPlugins": {plugin: False for plugin in DISABLED_BUILTIN_PLUGINS},
        # Claude Code 2.1.275 and later syncs the skills and plugins of the
        # signed-in claude.ai account into the session. Sessions run on pool
        # accounts: a pool owner's personal skills must not reach every
        # user's agent. Older CLIs ignore the keys (probed on 2.1.263).
        "syncClaudeAiSkills": False,
        "syncClaudeAiPlugins": False,
        # The account's claude.ai connectors (Claude Docs, Google Drive, ...)
        # would load as MCP servers in every session and act on the pool
        # owner's account. The platform's own MCPs ride --mcp-config.
        "disableClaudeAiConnectors": True,
        # Plan keeps Claude Code's plain plan semantics: with auto mode
        # available (a claude.ai login) the CLI otherwise sends a call it does
        # not read as read-only to its own reviewer, a model call the
        # platform neither shows nor counts, which can refuse what the gate
        # allowed in Plan. Off, such a call becomes the CLI's ask, which a
        # headless Plan spawn answers from the gate's record and a terminal
        # shows as its own question. 2.1.296 knows the key.
        "useAutoModeDuringPlan": False,
        # A command a skill's or a custom command's text holds (a ```! block
        # or an inline !`...`) would run when the skill loads, before the
        # gate sees a call: Claude Code puts a placeholder there instead. A
        # skill's scripts still run when the agent runs them, through the
        # gate. Read in 2.1.325's code; an older CLI ignores the key.
        "disableSkillShellExecution": True,
        # Claude Code's Remote Control, which a claude.ai sign-in would offer
        # at a terminal's start, stays off whichever pool sign-in runs it, and
        # no question at the start takes a terminal's first typed prompt.
        "disableRemoteControl": True,
        # Skills reach a session through the platform's own pipeline alone:
        # a tool server's own skills would load past it, on whatever server an
        # agent connects. Read by 2.1.346; an older CLI ignores the key.
        "disableDirectMcpSkills": True,
    })
    if cleanup_days > 0:
        # The one number every sweep of Claude Code's own clean-up takes
        # (transcripts, edited files' copies, plans, its history): the
        # platform's session retention, so its record of a chat goes when
        # the platform's own does.
        out["cleanupPeriodDays"] = cleanup_days
    if deny:
        # The platform-wide list alone: the file is the scope's, shared by
        # every session of it, and the CLI reloads it live, so a session's own
        # denials ride its argv and the gate.
        out["permissions"] = {"deny": list(deny)}
    if status_line:
        # A terminal's status line command receives the account's windows
        # after each answer; the script posts them as the session's report
        # and draws nothing. A headless run never calls it.
        out["statusLine"] = {"type": "command", "command": hook("usage_report.py"), "padding": 0}
    hooks: dict = {
        # Claude Code 2.1.295 and later blocks the call when the gate cannot
        # start, times out or exits non-zero (older CLIs ignore the key). The
        # gate alone: on the other events exit 2 means "keep going", the
        # unsafe side of a tracker's failure.
        "PreToolUse": _hook(hook("permission_gate.py"), gate_timeout, onFailure="block"),
        **{event: _hook(hook("tool_result_forwarder.py"), 10) for event in TOOL_RESULT_EVENTS},
        # A sub-agent's end, fore- or background: the platform's sub-agent
        # registry closes it without reading the output.
        "SubagentStop": _hook(hook("subagent_tracker.py"), 10),
        # The turn's end: a terminal's transcript and the platform's turn_end
        # verdict, which may hold the turn open (its wait is the gate's; the
        # platform bounds it itself).
        "Stop": _hook(hook("stop_tracker.py"), stop_timeout),
    }
    if start_parts > 0:
        # A terminal's start asks the platform for the start's riding part,
        # one entry per part, since Claude Code inlines a hook's context only
        # up to 10,000 characters. In a headless session, which gets the
        # start on its first turn, the script answers only a compaction
        # inside a turn.
        start = hook("start_context.py")
        hooks["SessionStart"] = [{
            "matcher": "",
            "hooks": [{"type": "command", "command": f"{start} {i} {start_parts}", "timeout": 20}
                      for i in range(1, start_parts + 1)],
        }]
    out["hooks"] = hooks
    return out

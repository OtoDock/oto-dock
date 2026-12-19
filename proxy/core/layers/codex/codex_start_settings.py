"""The start settings of a Codex session, in one copy for the platform and a
paired computer: its ``hooks.json`` (``hooks``), the lines of the
``[features]`` table its ``config.toml`` carries (``feature_keys``), the
terminal's flags (``terminal_flags``), the environment every Codex spawn
sets (``spawn_env``) and the model provider words.

Each side calls these with its own values and writes what they return where
it writes today: the platform's ``config_dir.write_hooks`` and ``spawn.py``;
the satellite's ``codex_session`` (a headless session, its terminal's hooks
and a pushed file written back), ``codex_files`` and
``terminal/codex_pty_session``. Its own values are the hook commands (the
platform's sandbox python in isolated mode, the satellite's
``config.codex_hook_command`` with its Windows wrapper), its hook waits, the
sandbox's approval and the reviewer's flags (``codex_approvals``, which each
side imports beside this module), the box's network flags and the folders.
Nothing here reads or writes a file (``root_bash`` looks at a bash's owner),
and no credential passes through. The config's TOML is checked where it is
written (the platform parses it with ``tomllib``).

Standard library only, Python 3.10: the satellite carries a byte-identical
copy (``scripts/sync-satellite-code.sh``, ``SHARED_CODEX_START_SETTINGS_HASH``).
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Callable, Sequence

#: Where a computer keeps the bash that runs a Codex line and a Claude
#: Code command (``root_bash``), in the order they are tried.
BASH_PATHS = ("/bin/bash", "/usr/bin/bash")


def spawn_env() -> dict[str, str]:
    """The environment variables every Codex spawn sets over its
    environment, on the platform, a compute machine and a paired computer
    alike: ``OTO_BASH``, the bash the permission gate hands each shell line
    to (``root_bash``; empty where there is none, assigned so no inherited
    value wins). The one place a later variable of every Codex session goes,
    as ``cli_start_settings.spawn_env`` is Claude Code's."""
    return {"OTO_BASH": root_bash()}


def root_bash() -> str:
    """The first of ``BASH_PATHS`` that root owns and no one else can
    change, "" when there is none (Windows, a computer with no bash in
    those places). The permission gate reads bash: Codex runs a line in the
    shell its model names for the call, so the gate hands each line it lets
    through to this bash, and every Claude Code spawn names it as the shell
    (``cli_start_settings.spawn_env``), so a line runs as it was read."""
    if os.name == "nt":
        return ""
    return next((path for path in BASH_PATHS if _root_owned(path)), "")


#: As many links as the system follows to resolve one path.
_MAX_LINKS = 40


def _root_owned(path: str) -> bool:
    """``path`` leads to an executable file root owns, resolved name by
    name as the system resolves it: each folder it passes and each link of a
    chain of links, hop by hop, is root's, and no folder or file but a link
    is writable by a group or by others."""
    try:
        if not _root_only(os.lstat("/")):
            return False
        here, todo, hops = "/", [c for c in path.split("/") if c], 0
        while todo:
            part = todo.pop(0)
            if part in (".", ".."):
                here = os.path.dirname(here) if part == ".." else here
                continue
            name = os.path.join(here, part)
            st = os.lstat(name)
            if stat.S_ISLNK(st.st_mode):
                hops += 1
                target = os.readlink(name)
                if st.st_uid != 0 or hops > _MAX_LINKS:
                    return False
                todo = [c for c in target.split("/") if c] + todo
                here = "/" if target.startswith("/") else here
                continue
            if not _root_only(st):
                return False
            here = name
        st = os.stat(here)
        return here != "/" and stat.S_ISREG(st.st_mode) and os.access(here, os.X_OK)
    except OSError:
        return False


def _root_only(st: os.stat_result) -> bool:
    return st.st_uid == 0 and not st.st_mode & 0o022


def bash_wrapped(bash: str, line: str) -> str:
    """``line`` as three quoted words that start ``bash`` on it, a text each
    shell Codex can start for a call reads as that one command or not at
    all: every shell of the sh family and zsh hand bash the line byte for
    byte (zsh with ``CSH_JUNKIE_QUOTES`` refuses a line with a newline, and
    runs nothing), and PowerShell meets two string literals in a row and
    runs nothing. A quote of the line is written as a quote in double
    quotes and a newline right after a backslash in double quotes, so
    Codex's own reader of a nested ``bash -c`` still takes each word as a
    literal. The permission gate's twin (``hooks/permission_gate.py``) is
    held equal by a test."""
    out = []
    for i, ch in enumerate(line):
        if ch == "'":
            out.append("'\"'\"'")
        elif ch == "\n" and i and line[i - 1] == "\\":
            out.append("'\"\n\"'")
        else:
            out.append(ch)
    return f"'{bash}' '-c' '{''.join(out)}'"


def self_hash() -> str:
    """SHA256 of this module's source: the satellite's drift check."""
    try:
        with open(__file__, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


#: The two model providers a session's config.toml can name: Codex's built-in
#: one, and the table a local OpenAI-compatible endpoint gets
#: (``[model_providers.<LOCAL_PROVIDER>]``).
BUILT_IN_PROVIDER = "openai"
LOCAL_PROVIDER = "oto_local"


def configured_provider(local: bool) -> str:
    """The model provider a session's config.toml configures: the local
    endpoint's when the session runs on one, else Codex's built-in one. What
    a resume compares a thread's recorded provider with."""
    return LOCAL_PROVIDER if local else BUILT_IN_PROVIDER


def hooks(
    hook: Callable[[str], str],
    *,
    gate_timeout: int,
    stop_timeout: int,
    session_text: bool,
    start_context: bool,
) -> dict:
    """The ``hooks.json`` of a Codex session.

    Codex's schema: ``{"hooks": {"<Event>": [{"matcher": <regex>, "hooks":
    [{"type": "command", "command": <cmd>, "timeout": <s>}]}]}}`` (a list
    in place of the object is refused, and the floor then never loads). The
    same four events and scripts as Claude Code's settings: Codex passes the
    same stdin shapes and accepts the same outputs (the ``hookSpecificOutput``
    deny on PreToolUse, the legacy ``{"decision": "block", "reason"}`` on
    Stop, the only shape it takes there), so one decision authority serves
    every surface. Empty matcher: every tool.

    ``hook`` names the command that runs a hook script, by the script's file
    name. ``gate_timeout`` and ``stop_timeout`` are the side's waits on the
    gate and on the Stop hook. ``session_text`` adds the ``SessionStart``
    entry that gives a resumed thread its session's text once
    (``hooks/session_text.py``), ``start_context`` the one that gives a
    terminal's start its riding part (``hooks/start_context.py``, part 1 of
    1); with neither there is no ``SessionStart``. ``additionalContextLimit``
    0: Codex otherwise trims a hook's added text to a 2,500-token preview
    (codex-rs ``hooks/src/output_spill.rs``), and the text is 10k to 35k
    tokens.
    """
    def _hook(script: str, timeout: int) -> list[dict]:
        return [{"matcher": "", "hooks": [{"type": "command", "command": hook(script), "timeout": timeout}]}]

    events: dict = {
        "PreToolUse": _hook("permission_gate.py", gate_timeout),
        "PostToolUse": _hook("tool_result_forwarder.py", 10),
        # A sub-agent's end feeds the platform's sub-agent registry.
        "SubagentStop": _hook("subagent_tracker.py", 10),
        # The turn-end verdict, which may hold the turn open.
        "Stop": _hook("stop_tracker.py", stop_timeout),
    }
    starts = [{"type": "command", "command": hook(script), "timeout": timeout, "additionalContextLimit": 0}
              for script, timeout, on in (("session_text.py", 10, session_text),
                                          ("start_context.py", 20, start_context)) if on]
    if starts:
        events["SessionStart"] = [{"matcher": "", "hooks": starts}]
    return {"hooks": events}


def feature_keys(*, hooks: bool, kept: Sequence[str] = ()) -> list[str]:
    """The keys of a session's ``[features]`` table, the header not
    included: Codex's curated-plugins sync off (every app-server start
    otherwise clones OpenAI's plugins repository while the MCPs spawn, and
    an agent's tools come from its ``[mcp_servers.*]`` sections), the
    signed-in ChatGPT account's own apps off (an agent has only the tools
    its managers gave it, whoever's account the session runs on), each
    skill's description shown to the model (Codex 0.176 shows only a skill's
    name and path by default, and an agent's skills say when they apply in
    their description; 0.170.0 knows the key), the keys of a table the
    platform shipped (``kept``, in its order), and, with ``hooks``, Codex's
    hook system on, so the PreToolUse gate runs as the command-level floor
    (default-on upstream, written on purpose; the older ``codex_hooks`` key
    is deprecated)."""
    return ["plugins = false", "apps = false", "omit_skill_descriptions = false", *kept,
            *(["hooks = true"] if hooks else [])]


#: The workspace-write sandbox's network switch, in Codex's config.
BOX_NETWORK_KEY = "sandbox_workspace_write.network_access"


def box_network_flags() -> list[str]:
    """The Codex terminal's switch for its box's network: off, in every
    mode, as a chat's turn sends it (``build_sandbox_policy``). In a
    terminal the platform's hook does not judge a command at all (it defers
    everything above the read tier to the terminal's own prompt, and Codex's
    hook only prints a refusal), and Codex asks only when a command crosses
    its box. Off, the terminal's own prompt judges the crossing. Said
    outright, so a resumed thread never keeps another answer."""
    return ["-c", f"{BOX_NETWORK_KEY}=false"]


def terminal_flags(
    *,
    sandbox_mode: str,
    approval: str,
    cwd: str,
    model: str,
    reviewer_flags: Sequence[str],
    effort: str,
    profile: str = "",
) -> list[str]:
    """The Codex terminal's flags, which precede the optional prompt
    (``codex [opts] [PROMPT]``, ``codex resume <thread> [opts]``).

    ``--no-alt-screen``: inline, as Claude Code's terminal, keeping the
    viewer's scrollback. The command-level floor runs through ``hooks.json``
    (the config has ``hooks = true``) with ``--dangerously-bypass-hook-trust``
    (the platform vets the hook source). ``--no-daemon``: Codex 0.157 starts
    a shared background server (its own Codex install, outside the pin) for
    an eligible terminal; the trust flag already keeps this one out of it,
    and the flag also drops the line it printed at start (0.156.1 knows it).
    ``sandbox_mode`` and ``approval`` come from the session's mode, as the
    app-server's; ``reviewer_flags`` name its reviewer; the box's network is
    off on every side (``box_network_flags``); ``profile`` is the session's
    own profile (``session_text``), none when empty.
    """
    flags = [
        "--no-alt-screen",
        "-s", sandbox_mode,
        "-a", approval,
        "--dangerously-bypass-hook-trust",
        "--no-daemon",
        "-C", cwd,
    ]
    if model:
        flags += ["-m", model]
    flags += list(reviewer_flags)
    flags += box_network_flags()
    if effort:
        flags += ["-c", f'model_reasoning_effort="{effort}"']
    if profile:
        flags += ["-p", profile]
    return flags

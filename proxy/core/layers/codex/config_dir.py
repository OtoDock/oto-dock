"""Codex's per-session config dir — ``.codex`` (``CODEX_HOME``) under a
session's scope root: ``hooks.json`` (the same four events and the same
four scripts as Claude's ``settings.json``, in Codex's schema), the hook
scripts and the stdio interceptor, the skills dir.

The engine's body of what ``core/sandbox/session_config_dir`` keeps generic
(where the dir lives, what every engine installs); reached through
``CodexCLIExecutionLayer.prepare_config_dir``. The ``config.toml`` a session
runs with is written by the layer at spawn (``layer.py``) — this is the
persistent part. The satellite's ``codex_session.py`` writes hooks.json from
the same builder (``codex_start_settings``) with its own commands.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from core.layers.codex import codex_start_settings
from core.sandbox import session_config_dir as scd

logger = logging.getLogger("otodock.sandbox")


def build_hooks(sandbox_codex_dir: str) -> dict:
    """The ``hooks.json`` content for the Codex CLI hook system
    (``codex_start_settings.hooks``, the one copy the satellite runs too),
    naming the scripts in ``sandbox_codex_dir``.

    Runs for INTERACTIVE Codex sessions (``[features] hooks = true``
    + ``--dangerously-bypass-hook-trust``) and for every app-server thread
    (trusted per thread via ``thread/start.config``; ``session.py``): an
    unattended session's gate judges every call, a dashboard chat's only the
    turns Codex runs under ``never`` (Don't Ask, auto), while the JSON-RPC
    approval bridge asks the person in the others (a Codex PreToolUse hook
    cannot say "ask"). The platform's own values: both ``SessionStart``
    entries (a resumed thread's text and a terminal's start), and the hook
    waits of ``session_config_dir``.
    """
    # The interpreter by its resolved path, as Claude's settings name it.
    py = scd.sandbox_python()
    return codex_start_settings.hooks(
        lambda script: f'{py} -I "{sandbox_codex_dir}/{script}"',
        gate_timeout=scd.LONG_HOOK_TIMEOUT_S,
        stop_timeout=scd.STOP_HOOK_TIMEOUT_S,
        session_text=True,
        start_context=True,
    )


def write_hooks(folder: Path, sandbox_codex_dir: str) -> None:
    """``hooks.json`` in ``folder``, the folder the engine reads (the
    session's home, else the store), naming the store's scripts by
    ``sandbox_codex_dir``."""
    scd.write_if_changed(folder / "hooks.json",
                         (json.dumps(build_hooks(sandbox_codex_dir), indent=2) + "\n").encode())


def ensure_persistent_codex_dir(
    agent_name: str,
    *,
    username: str = "",
    scope: str = "user",
    external_home=None,
    outside_picks=None,
    kind_rule=None,
) -> Path:
    """Create or refresh the persistent ``.codex`` dir for a Codex CLI
    session and return its host path (the same scoping as Claude's dir —
    ``session_config_dir.scope_config_dir``). Writes the hook scripts; the
    skills dir is reconciled (``$CODEX_HOME/skills``; Codex's vendored
    ``.system`` builtins are never touched). ``hooks.json`` is the start's
    (``write_hooks``), in the folder the engine reads: a session's home
    when it has one, so the store holds none a terminal would read as its
    project's."""
    codex_dir, _sandbox_codex_dir = scd.scope_config_dir(
        agent_name, ".codex", username=username, scope=scope, external_home=external_home,
    )
    scd.install_hook_scripts(codex_dir)

    # Fail-soft; see skills_materializer for the full protocol.
    from core.sandbox.skills_materializer import materialize_skills_for_sandbox
    materialize_skills_for_sandbox(agent_name, codex_dir, username=username,
                                   outside_picks=outside_picks, kind_rule=kind_rule)

    scd.restrict_dir(agent_name, codex_dir)

    logger.debug(
        "Prepared .codex/ dir: %s "
        "(agent=%s, user=%s)",
        codex_dir, agent_name, username or '(none)'
    )
    return codex_dir

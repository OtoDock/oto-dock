"""The environment a Codex app-server daemon starts with."""

from __future__ import annotations

import os

#: Every platform start's. Codex's sign-out (a terminal's ``/logout``, the
#: daemon's account logout) removes the home's ``auth.json`` and then asks
#: OpenAI to end the token it held, which every session of the account
#: shares. The address it asks is read from this variable at the pinned
#: version (``login/src/auth/revoke.rs``), and no client can send to this
#: value: the sign-out ends that session's sign-in and nothing leaves the
#: machine. Set last, so no session's own environment turns it back.
LOCAL_SIGN_OUT = {"CODEX_REVOKE_TOKEN_URL_OVERRIDE": "off"}


def daemon_env(session_id: str, agent_name: str, *, username: str, user_role: str,
               codex_bin: str, extra_env: dict[str, str]) -> dict[str, str]:
    """The app-server daemon's environment: the session env, the codex
    binary's folder on PATH (systemd has a minimal PATH), the subscription
    and credential variables, the hook words and, last, the shell's
    command-line token: the environment of the spawn plan a machine runs."""
    from core.layers.codex.codex_start_settings import spawn_env
    from core.sandbox.env_builder import build_session_env
    env = build_session_env(session_id, agent_name, username=username, user_role=user_role)
    codex_dir = os.path.dirname(os.path.realpath(codex_bin))
    if codex_dir and codex_dir not in env.get("PATH", ""):
        env["PATH"] = codex_dir + ":" + env.get("PATH", "/usr/bin:/bin")
    env.update(extra_env)  # subscription auth (CODEX_HOME, etc.)
    # The variables every Codex spawn sets, over the extra env as the paired
    # program lays them.
    env.update(spawn_env())
    # Under Codex the gate prints a deny, and for a shell line it lets
    # through an allow that carries the line into bash (Codex takes an allow
    # only with a rewrite); the PostToolUse forwarder would double every
    # tool card the JSON-RPC stream already renders, so it exits early.
    # Hooks inherit this env.
    env["OTO_HOOK_DENY_ONLY"] = "1"
    env["OTO_HOOK_NO_FORWARD"] = "1"
    # ``less`` is a read, so it starts with no card, and Codex calls no
    # hook for what is then typed into it: its shell and editor escapes
    # are off. A guard for the one pager, never the boundary.
    env["LESSSECURE"] = "1"
    env.update(LOCAL_SIGN_OUT)
    # The gate judges every call of every session (an attended chat's
    # too: the bridge takes only what crosses the sandbox). The flag is
    # popped so a value an older release set never reaches the child.
    env.pop("OTO_HOOK_BRIDGED", None)
    # Last, over the final session token: the shell's command-line token.
    from auth.session_token import attach_cli_token
    attach_cli_token(env)
    return env

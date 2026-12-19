"""Shared environment builder for agent subprocesses.

Builds a minimal, allowlisted environment for sandboxed agent sessions.
Proxy-internal secrets (JWT_SECRET, VAPID keys, OIDC credentials, DATABASE_URL)
are never passed. PROXY_API_KEY is replaced with a session-scoped JWT token.

Used by all 3 execution layers: CLI, Codex, Direct LLM.
"""

import os

import config
from auth.session_token import create_session_token

# Prefixes of env vars safe to pass to agent subprocesses.
# Everything else is excluded (proxy secrets, OIDC, DB credentials).
_ALLOWLIST_PREFIXES = (
    "PATH", "HOME", "USER", "SHELL",
    "LANG", "LC_", "TERM", "TZ",
    "NODE", "NPM_", "NVM_",
    "PYTHON", "SSL_CERT", "REQUESTS_CA",
    "http_proxy", "https_proxy", "no_proxy",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",
)


def build_session_env(
    session_id: str,
    agent_name: str,
    credential_env: dict[str, str] | None = None,
    username: str = "",
    user_role: str = "",
    user_sub: str = "",
) -> dict[str, str]:
    """Build a minimal env for an agent subprocess with session-scoped auth.

    - Allowlisted system vars only (PATH, LANG, NODE_*, etc.)
    - Session JWT token as PROXY_API_KEY (not the master key)
    - PROXY_URL for hook callbacks
    - Standard ``OTO_*`` platform env vars (incl. ``OTO_SESSION_ID``) auto-
      injected for every stdio MCP — community MCPs read these for scope-
      aware behavior with zero manifest declaration. See
      ``proxy/core/sandbox/oto_env.py``.
    - Per-user/infra MCP credentials from credential_resolver + manifest-
      declared ``path_env`` values from config_builder. All workspace path
      env vars come from manifest declarations or the OTO_* set — no
      hardcoded defaults here. See proxy/services/path_roles.py.
    """
    # Start with allowlisted system vars
    env: dict[str, str] = {}
    for key, value in os.environ.items():
        if any(key.startswith(prefix) for prefix in _ALLOWLIST_PREFIXES):
            env[key] = value

    # Session-scoped auth (replaces master PROXY_API_KEY).
    #
    # ``user_sub`` is encoded inside the JWT so when an agent subprocess
    # (e.g. mcps-mcp, schedules-mcp, notifications-mcp) calls back into the
    # proxy, the auth path resolves the call to the real user owning the
    # session instead of a synthetic ``session:<sid>`` placeholder. When
    # ``user_sub`` is empty (agent-scope service sessions with no human
    # owner) the auth path falls back to the legacy placeholder.
    #
    # If the caller doesn't pass ``user_sub`` and we have ``username``,
    # look up the user_sub by username — most local-session call sites
    # don't have user_sub on hand but always have username.
    platform_role = ""
    if not user_sub and username:
        from storage.pg import get_conn
        with get_conn() as conn:
            row = conn.execute(
                "SELECT sub, role FROM users WHERE username = %s", (username,),
            ).fetchone()
        if row:
            user_sub = row["sub"]
            platform_role = row["role"] or ""
    elif user_sub:
        from storage import database as _env_db
        platform_role = (_env_db.get_user(user_sub) or {}).get("role") or ""
    from core.session.session_state import get_session_security
    if platform_role and getattr(get_session_security(session_id), "role_cap", ""):
        # A session built below its person's role is a platform member there.
        from auth import roles
        platform_role = roles.MEMBER
    env["PROXY_URL"] = f"http://127.0.0.1:{config.PORT}"
    env["PROXY_API_KEY"] = create_session_token(session_id, agent_name, user_sub)

    # Prevent "nested session" detection in dev
    env.pop("CLAUDECODE", None)

    # The flags every Claude Code spawn sets (auto memory, the updater, the
    # bundled skills and the advisor tool off, nested sub-agents at depth 1,
    # the todo tools on, the tools' connection window): one copy with the
    # satellite's spawns. Paired with the session's settings.json
    # (core/layers/cli/config_dir.py).
    from core.layers.cli.cli_start_settings import spawn_env
    from core.layers.codex.codex_start_settings import root_bash
    env.update(spawn_env(root_bash()))

    # Standard OTO_* platform env vars (incl. OTO_SESSION_ID) — community MCPs
    # read these for scope-aware paths without per-manifest declarations.
    from core.sandbox.oto_env import build_oto_env, resolve_memory_and_scope
    memory_user, memory_agent, default_scope = resolve_memory_and_scope(
        agent_name, username=username, user_role=user_role,
    )
    # External sessions (a phone caller who is not a platform user): the
    # layers register the SecurityContext before the spawn, so the caller's
    # facts are read from it here — one place instead of every spawn site.
    ext_ctx = None
    if session_id:
        from core.session.session_state import get_session_security
        ext_ctx = get_session_security(session_id)
    from core.session.external_identity import external_home_of, is_external_ctx
    is_external = is_external_ctx(ext_ctx)
    env.update(build_oto_env(
        agent_name=agent_name,
        username=username,
        user_sub=user_sub,
        user_role=user_role,
        platform_role=platform_role,
        session_id=session_id,
        memory_user_enabled=memory_user,
        memory_agent_enabled=memory_agent,
        default_scope=default_scope,
        task_type="",  # env_builder is for chat / non-task sessions
        external=is_external,
        external_home_mounted=bool(is_external and external_home_of(ext_ctx)),
        external_channel=(getattr(ext_ctx, "external_channel", "") or "") if is_external else "",
        external_id=(getattr(ext_ctx, "external_id", "") or "") if is_external else "",
        external_verified=bool(getattr(ext_ctx, "external_verified", False)) if is_external else False,
        wrapup=bool(getattr(ext_ctx, "wrapup", "")),
        wrapup_person=bool(getattr(ext_ctx, "wrapup_home", "")),
        # The builders read the word off the event loop and pass it in the
        # credential environment; a spawn here reads nothing.
        persona_parts=(credential_env or {}).get("OTO_PERSONA_PARTS", ""),
    ))

    # Per-user/infra MCP credentials from credential_resolver +
    # manifest-declared path_env values from config_builder. These come
    # AFTER OTO_* so a manifest can override an OTO_ var if it really
    # wants (rare; typically manifests use distinct env names).
    if credential_env:
        env.update(credential_env)

    return env

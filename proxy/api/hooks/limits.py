"""The permission authority's reading of a tool limit (``services/mcp/tool_limits``)
and of a tool the start left out (``services/mcp/tool_envs``): one branch of
``decide_tool_permission``, before the path gate and every mode branch, for
every session kind and engine. The limit rides the session's security
context, resolved at its build; a tool the limit leaves out is refused
whether or not the engine was told to hide it."""

from __future__ import annotations

from services.mcp import tool_envs, tool_limits


def left_out_refusal(tool_name: str) -> str:
    """The refusal of a call to a function of a package the start could not
    read (``tool_envs``), "" when the call may go on. With no manifest no
    tier holds, so it is refused in every mode, before any tier is read. A
    Codex name keeps its sanitised server key, matched too."""
    if not tool_name.startswith("mcp__"):
        return ""
    keys = tool_envs.unreadable_keys()
    if not keys:
        return ""
    from core.layers.codex import tool_names
    server = tool_name.split("__", 2)[1]
    key = next((k for k in sorted(keys) if server in (k, tool_names.sanitized_server_name(k))), "")
    return tool_envs.unreadable_reason(key) if key else ""


def limit_refusal(ctx, tool_name: str) -> str:
    """The refusal of a call to a function the session's limits leave out,
    "" when the call may go on. An MCP tool's name is ``mcp__<server>__<fn>``
    as the engine's layer canonicalised it; a Codex name the mapping did not
    meet keeps its sanitised server key, so a pair is also matched by that
    spelling: the reading fails closed, never open."""
    if not tool_name.startswith("mcp__"):
        return ""
    parts = tool_name.split("__", 2)
    server, function = (parts[1] if len(parts) >= 2 else ""), (parts[2] if len(parts) >= 3 else "")
    pairs = getattr(ctx, "tool_limits", ()) or ()
    if not pairs or not server:
        return ""
    if tool_limits.limited(pairs, server) is None:
        from core.layers.codex import tool_names
        for key, names in pairs:
            if tool_names.sanitized_server_name(key) == server:
                pairs = ((server, names),)
                break
    return tool_limits.refusal(pairs, server, function)

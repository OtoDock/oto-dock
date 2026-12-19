"""Tests for the mcps-mcp meta-MCP (mcps/custom/mcps-mcp/server.py).

Covers:
- The permission matrix at module load (viewer / manager / admin × user-scope;
  agent-scope; internal-agent guard).
- Tool result formatting and the underlying HTTP shape (mocked AsyncClient).
- Cache invalidation on mutating calls.

The MCP lives outside ``proxy/``'s import path. We load it through
``tests._paths.load_mcp_server`` (its folder on ``sys.path`` while it loads,
so its sibling ``_tool_args`` imports) and reset env vars around each test
(the permission matrix is resolved at module load).
"""

from __future__ import annotations

import asyncio
import os

import httpx

from tests._paths import CUSTOM_MCPS, load_mcp_server

MCP_DIR = CUSTOM_MCPS / "mcps-mcp"

_READ = {"list_enabled_mcps", "list_available_mcps", "list_community_mcps", "list_community_skills"}
_REQUESTS = {"request_mcp_install", "request_mcp_access", "request_skill_install",
             "disable_mcp_for_agent", "get_request_status", "cancel_my_request"}


def _load_server(env: dict[str, str]):
    """Load ``mcps-mcp/server.py`` fresh with the supplied env vars.

    Always returns a fresh module — the permission matrix is captured at
    import time, so each test needs its own load.
    """
    # Wipe stale OTO_* vars so a missing key in ``env`` doesn't bleed in
    # from a prior test.
    for key in list(os.environ):
        if key.startswith("OTO_") or key in {"PROXY_URL", "PROXY_API_KEY", "MCPS_MCP_PROXY_URL"}:
            os.environ.pop(key, None)
    os.environ.update(env)
    return load_mcp_server(MCP_DIR)


# ───────────────────────────────────────────────────────────────────────────
# Permission matrix
# ───────────────────────────────────────────────────────────────────────────


class TestPermissionMatrix:
    def test_viewer_has_no_tools(self):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "viewer",
        })
        assert m.ENABLED_TOOLS == set()

    def test_manager_sees_full_tool_set(self):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "OTO_CAN_EDIT_AGENT": "true",
            "OTO_USER_SUB": "sub-alice",
        })
        assert m.ENABLED_TOOLS == {
            "list_enabled_mcps",
            "list_available_mcps",
            "list_community_mcps",
            "list_community_skills",
            "request_mcp_install",
            "request_mcp_access",
            "request_skill_install",
            "disable_mcp_for_agent",
            "get_request_status",
            "cancel_my_request",
            "validate_mcp_package",
        }

    def test_editor_gets_the_authoring_check_tool_only(self):
        """The editor tier authors packages (the mcp-authoring skill's
        audience) and hands them to an admin; it manages no MCP."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "editor", "OTO_CAN_EDIT_AGENT": "true",
            "OTO_USER_SUB": "sub-alice",
        })
        assert m.ENABLED_TOOLS == {"validate_mcp_package"}

    def test_contributor_has_no_tools(self):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "contributor", "OTO_CAN_WRITE_WORKSPACE": "true",
        })
        assert m.ENABLED_TOOLS == set()

    def test_admin_sees_same_set_as_manager(self):
        """Admin power operations (platform-wide install without an agent
        target; cross-agent enable) live in the dashboard, not mcps-mcp.
        Admin chat-level tool set is intentionally identical to manager
        — one coherent flow per the smart-routed request handler."""
        admin = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "admin", "OTO_CAN_MANAGE_AGENT": "true",
            "OTO_CAN_EDIT_AGENT": "true",
            "OTO_USER_SUB": "sub-alice",
        })
        manager = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "OTO_CAN_EDIT_AGENT": "true",
            "OTO_USER_SUB": "sub-alice",
        })
        assert admin.ENABLED_TOOLS == manager.ENABLED_TOOLS
        # Explicit assertion the removed tools are gone.
        assert "install_mcp_admin" not in admin.ENABLED_TOOLS
        assert "enable_mcp_admin" not in admin.ENABLED_TOOLS

    def test_a_session_whose_token_names_nobody_cannot_disable(self):
        """Foot-gun guard: a session with no person (the agent's own phone
        line, a run) must not turn off an MCP the agent needs on its next
        run, whatever role it carries. The change would be platform-wide,
        not session-local."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "agent",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true", "OTO_CAN_EDIT_AGENT": "true",
            "OTO_USER_SUB": "",
        })
        assert m.ENABLED_TOOLS == _READ

    def test_a_session_whose_token_names_nobody_reads_only(self):
        """No person in the token: the check route refuses a caller with
        none, so the list tools alone."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "agent",
            "OTO_ROLE": "", "OTO_CAN_EDIT_AGENT": "true",
        })
        assert m.ENABLED_TOOLS == _READ

    def test_a_shared_only_chat_checks_a_package_and_requests_nothing(self):
        """A Shared-only agent's chat mounts the agent's scope and its token
        names the person whose turn built the session (OTO_USER_SUB). The
        editor tier gets the check tool, as in a person's own scope. No
        request tool: a request is one person's own act, made from that
        person's own chat or from the dashboard."""
        def tools(role: str) -> set[str]:
            return _load_server({
                "OTO_AGENT_NAME": "pa", "OTO_SCOPE": "agent", "OTO_ROLE": role,
                "OTO_CAN_MANAGE_AGENT": "true" if role in ("manager", "admin") else "false",
                "OTO_CAN_EDIT_AGENT": "true",
                "OTO_USER_SUB": "sub-alice",
            }).ENABLED_TOOLS
        assert tools("editor") == tools("manager") == tools("admin") == _READ | {"validate_mcp_package"}

    def test_the_matrix_at_both_scopes(self):
        """Every scope, every role, a person or nobody. The tier flags come
        from the proxy's own role rule (``core/sandbox/oto_env.py``), the
        person from the token's subject: the check tool needs the editor
        tier and a person at either scope, the request tools a manager in
        their own scope."""
        from auth import roles
        check = {"validate_mcp_package"}
        expected = {
            ("user", "admin"): _READ | _REQUESTS | check,
            ("user", "manager"): _READ | _REQUESTS | check,
            ("user", "editor"): check,
            ("user", "contributor"): set(),
            ("user", "viewer"): set(),
            ("agent", "admin"): _READ | check,
            ("agent", "manager"): _READ | check,
            ("agent", "editor"): _READ | check,
            ("agent", "contributor"): _READ,
            ("agent", "viewer"): _READ,
        }
        for (scope, role), want in expected.items():
            for sub in ("sub-alice", ""):
                m = _load_server({
                    "OTO_AGENT_NAME": "pa", "OTO_SCOPE": scope, "OTO_ROLE": role,
                    "OTO_CAN_MANAGE_AGENT": "true" if roles.can_manage(role) else "false",
                    "OTO_CAN_EDIT_AGENT": "true" if roles.can_edit(role) else "false",
                    "OTO_USER_SUB": sub,
                })
                assert m.ENABLED_TOOLS == (want if sub else want - check), (scope, role, sub)

    def test_validate_package_renders_the_verdict(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa", "OTO_SCOPE": "user",
            "OTO_ROLE": "editor", "OTO_CAN_EDIT_AGENT": "true", "OTO_USER_SUB": "sub-alice",
            "PROXY_URL": "http://test", "PROXY_API_KEY": "k",
        })
        seen = {}

        async def fake_request(self, method, url, **kw):
            seen["method"], seen["url"], seen["json"] = method, url, kw.get("json")
            seen["timeout"] = kw.get("timeout")
            return _mock_response({
                "ok": False,
                "errors": ["lib/.env: a .env file is refused at install"],
                "warnings": ["README.md is missing"],
                "summary": {"name": "weather-tools"},
            })
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
        text = asyncio.run(m.call_tool("validate_mcp_package", {"path": "/workspace/weather-tools"}))[0].text
        assert seen["method"] == "POST" and seen["url"].endswith("/v1/mcps/local-package/validate")
        assert seen["json"] == {"path": "/workspace/weather-tools"}
        # A remote session's folder is read from its machine first, under
        # the platform's 60 s deadline: the call outwaits it and the check.
        assert seen["timeout"] == 120.0
        assert text.startswith("❌ Package is not valid yet")
        assert "lib/.env" in text and "README.md is missing" in text

        async def fake_ok(self, method, url, **kw):
            return _mock_response({
                "ok": True, "errors": [], "warnings": [],
                "summary": {"name": "weather-tools", "runtime": "node", "source": "npm:weather",
                            "skills": ["weather-usage"]},
            })
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_ok)
        text = asyncio.run(m.call_tool("validate_mcp_package", {"path": "/workspace/weather-tools"}))[0].text
        assert text.startswith("✅ Package `weather-tools` is valid (node, npm:weather)")
        assert "weather-usage" in text and "Admin → MCP Servers → Install" in text
        assert "path is required" in asyncio.run(m.call_tool("validate_mcp_package", {}))[0].text

    def test_validate_package_retries_only_a_connection_that_never_opened(self, monkeypatch):
        """A timeout or a 5xx is the folder read failing or running long: a
        second attempt would only repeat it. Another tool keeps its retry."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa", "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true", "OTO_CAN_EDIT_AGENT": "true",
            "OTO_USER_SUB": "sub-alice",
            "PROXY_URL": "http://test", "PROXY_API_KEY": "k",
        })
        verdict = {"ok": True, "errors": [], "warnings": [], "summary": {"name": "weather-tools"}}
        calls: list[str] = []

        def _serve(*outcomes):
            pending = list(outcomes)
            calls.clear()

            async def fake_request(self, method, url, **kw):
                calls.append(url)
                outcome = pending.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
                return _mock_response(*outcome)
            monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        async def _no_wait(_s):
            return None
        monkeypatch.setattr(m.asyncio, "sleep", _no_wait)

        def _validate():
            return asyncio.run(m.call_tool(
                "validate_mcp_package", {"path": "/workspace/weather-tools"}))[0].text

        _serve(httpx.ReadTimeout("slow"), (verdict,))
        assert _validate().startswith("❌ Error: network:") and len(calls) == 1
        _serve(({"detail": "'laptop' did not list the package folder, retry in a moment"}, 503),
               (verdict,))
        text = _validate()
        assert text.startswith("❌ Error: The package was not validated. 'laptop' did not list") and len(calls) == 1
        _serve(httpx.ConnectError("refused"), (verdict,))
        assert _validate().startswith("✅ Package `weather-tools` is valid") and len(calls) == 2

        _serve(({"detail": "busy"}, 503), ({"id": 7, "status": "cancelled"},))
        out = asyncio.run(m.call_tool("cancel_my_request", {"request_id": 7}))[0].text
        assert "#7 cancelled" in out and len(calls) == 2
        _serve(httpx.ReadTimeout("slow"), ({"id": 7, "status": "cancelled"},))
        out = asyncio.run(m.call_tool("cancel_my_request", {"request_id": 7}))[0].text
        assert "#7 cancelled" in out and len(calls) == 2

    def test_list_tools_filters_to_enabled(self):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
        })
        tool_names = {t.name for t in asyncio.run(m.list_tools())}
        assert tool_names == m.ENABLED_TOOLS

    def test_request_tool_schemas_mark_reason_required(self):
        """Both request tools must declare reason as a required arg so MCP
        clients (Claude Code / Codex) surface a validation error to the LLM
        instead of silently dropping a contextless request on the admin."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
        })
        tools = {t.name: t for t in asyncio.run(m.list_tools())}
        for name in ("request_mcp_install", "request_mcp_access"):
            schema = tools[name].inputSchema
            assert "mcp_name" in schema["required"]
            assert "reason" in schema["required"]

    def test_call_tool_rejects_unknown_name(self):
        """Defense-in-depth: an MCP client invoking a tool that isn't in
        ENABLED_TOOLS gets a soft error, not a crash."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
        })
        out = asyncio.run(m.call_tool("ghost_tool", {"mcp_name": "x"}))
        assert "not available" in out[0].text


# ───────────────────────────────────────────────────────────────────────────
# HTTP-mocked tool behavior
# ───────────────────────────────────────────────────────────────────────────


def _mock_response(json_payload, status: int = 200) -> httpx.Response:
    req = httpx.Request("GET", "http://x")
    return httpx.Response(
        status_code=status,
        json=json_payload,
        request=req,
    )


class TestToolBehavior:
    def test_list_enabled_mcps_renders_table(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        payload = {"mcps": [
            {"name": "schedules-mcp", "category": "core", "description": "Tasks",
             "enabled": True},
            {"name": "nextcloud", "category": "community", "description": "Cloud",
             "enabled": False},
        ]}
        async def fake_request(self, method, url, **kw):
            return _mock_response(payload)
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool("list_enabled_mcps", {}))
        text = out[0].text
        assert "schedules-mcp" in text
        assert "nextcloud" not in text  # disabled row filtered out
        assert "**pa**" in text

    def test_list_available_mcps_two_sections(self, monkeypatch):
        """The re-sourced listing (2026-08-16): registry-backed endpoint with
        include_unauthorized, NOT the community catalog — zip installs must
        appear. Rows split into enable-directly vs requires-admin."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        payload = {"mcps": [
            # zip-installed auto-mode MCP, not enabled → "Enable directly"
            {"name": "bluesky-mcp", "category": "community",
             "description": "Bluesky posting", "enabled": False,
             "authorized": True},
            # explicit-mode without instance coverage → "Requires admin"
            {"name": "prometheus", "category": "community",
             "description": "Metrics", "enabled": False,
             "authorized": False},
            # already enabled → not listed at all
            {"name": "schedules-mcp", "category": "core",
             "description": "Tasks", "enabled": True, "authorized": True},
        ]}
        seen: dict = {}
        async def fake_request(self, method, url, **kw):
            seen["url"] = str(url)
            seen["params"] = kw.get("params")
            return _mock_response(payload)
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool("list_available_mcps", {}))
        text = out[0].text
        # Sourced from the agent MCPs endpoint, not /v1/community/mcps.
        assert "/v1/agents/pa/mcps" in seen["url"]
        assert (seen["params"] or {}).get("include_unauthorized") == "true"
        assert "Enable directly" in text
        assert "Requires admin authorization" in text
        assert "bluesky-mcp" in text
        assert "prometheus" in text
        assert "schedules-mcp" not in text  # enabled rows filtered out
        # The direct section must come before the needs-admin section.
        assert text.index("bluesky-mcp") < text.index("prometheus")

    def test_list_available_mcps_all_enabled_message(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        payload = {"mcps": [
            {"name": "schedules-mcp", "category": "core",
             "description": "Tasks", "enabled": True, "authorized": True},
        ]}
        async def fake_request(self, method, url, **kw):
            return _mock_response(payload)
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool("list_available_mcps", {}))
        assert "already enabled" in out[0].text
        assert "list_community_mcps" in out[0].text

    def test_list_community_mcps_filter_and_status(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        payload = {"mcps": [
            {"name": "email-server", "category": "productivity",
             "description": "Email", "tags": ["email"],
             "installed": False, "enabled_for_agents": []},
            {"name": "prometheus", "category": "infrastructure",
             "description": "Metrics", "tags": ["monitoring"],
             "installed": True, "enabled_for_agents": []},
            {"name": "nextcloud", "category": "infrastructure",
             "description": "Cloud", "tags": ["files"],
             "installed": True, "enabled_for_agents": ["pa"]},
        ]}
        async def fake_request(self, method, url, **kw):
            return _mock_response(payload)
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool("list_community_mcps", {"category": "infrastructure"}))
        text = out[0].text
        assert "prometheus" in text
        assert "nextcloud" in text
        assert "email-server" not in text  # filtered out by category
        assert "installed_not_enabled" in text  # prometheus row
        assert "enabled_for_agent" in text  # nextcloud row

    def test_list_community_mcps_search(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        payload = {"mcps": [
            {"name": "email-server", "description": "Email via IMAP/SMTP",
             "tags": [], "installed": False, "enabled_for_agents": []},
            {"name": "prometheus", "description": "Metrics", "tags": [],
             "installed": False, "enabled_for_agents": []},
        ]}
        async def fake_request(self, method, url, **kw):
            return _mock_response(payload)
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
        out = asyncio.run(m.call_tool("list_community_mcps", {"search": "imap"}))
        text = out[0].text
        assert "email-server" in text
        assert "prometheus" not in text

    def test_request_routes_to_admin_when_mcp_not_visible(self, monkeypatch):
        """MCP isn't in this agent's visible set → POST falls through to the
        admin request queue (not installed OR explicit-mode without instance)."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        # Prime the cache so we can confirm invalidation.
        m._cache_put("catalog:pa", {"mcps": []})
        seen: list[tuple[str, str, dict]] = []

        async def fake_request(self, method, url, **kw):
            seen.append((method, url, kw))
            if method == "GET" and "/v1/agents/pa/mcps" in url and "mcp-requests" not in url:
                # Visibility check: MCP isn't visible to this agent.
                return _mock_response({"mcps": [
                    {"name": "schedules-mcp", "enabled": True},
                ]})
            return _mock_response({"id": 42, "status": "pending"}, status=200)
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool(
            "request_mcp_install",
            {"mcp_name": "email-server", "reason": "user wants to send invoices"},
        ))
        text = out[0].text
        assert "#42" in text
        assert "email-server" in text
        # 2 calls: GET visibility check, then POST request.
        post_calls = [c for c in seen if c[0] == "POST"]
        assert len(post_calls) == 1
        assert "/v1/agents/pa/mcp-requests" in post_calls[0][1]
        assert post_calls[0][2]["json"] == {
            "mcp_name": "email-server",
            "reason": "user wants to send invoices",
        }
        # Cache must have been wiped so the next list reflects the change.
        assert m._cache_get("catalog:pa") is None

    def test_request_self_serves_when_visible_not_enabled(self, monkeypatch):
        """The exact bug the user hit: auto-mode MCP installed + visible to
        the agent but not toggled on → mcps-mcp must PUT to enable directly,
        NOT bother the admin with a request."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        seen: list[tuple[str, str, dict]] = []

        async def fake_request(self, method, url, **kw):
            seen.append((method, url, kw))
            if method == "GET" and "/v1/agents/pa/mcps" in url and "mcp-requests" not in url:
                return _mock_response({"mcps": [
                    {"name": "schedules-mcp", "enabled": True},
                    {"name": "email-server", "enabled": False},
                ]})
            # PUT to enable
            return _mock_response({"mcps": ["schedules-mcp", "email-server"]})
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool(
            "request_mcp_access",
            {"mcp_name": "email-server", "reason": "user wants email"},
        ))
        text = out[0].text
        assert "enabled" in text.lower()
        assert "no admin approval needed" in text.lower()
        # PUT was called, no POST to mcp-requests.
        methods = [c[0] for c in seen]
        urls = [c[1] for c in seen]
        assert "PUT" in methods
        assert not any("mcp-requests" in u for u in urls)
        # PUT body included email-server.
        put_call = next(c for c in seen if c[0] == "PUT")
        assert "email-server" in put_call[2]["json"]["mcps"]

    def test_request_no_op_when_already_enabled(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        seen: list[tuple[str, str]] = []

        async def fake_request(self, method, url, **kw):
            seen.append((method, url))
            return _mock_response({"mcps": [
                {"name": "email-server", "enabled": True},
            ]})
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool(
            "request_mcp_access",
            {"mcp_name": "email-server", "reason": "x"},
        ))
        text = out[0].text
        assert "already enabled" in text.lower()
        # No POST, no PUT.
        assert all(m == "GET" for m, _u in seen)

    def test_request_blocks_missing_mcp_name(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
        })
        out = asyncio.run(m.call_tool("request_mcp_install", {"reason": "x"}))
        assert "mcp_name is required" in out[0].text

    def test_request_blocks_missing_reason(self, monkeypatch):
        """Tool-layer required gate even though API accepts empty."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
        })
        out = asyncio.run(m.call_tool(
            "request_mcp_install", {"mcp_name": "email-server"},
        ))
        assert "reason is required" in out[0].text

    def test_disable_removes_mcp_from_enabled_list(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        seen: list[tuple[str, str, dict]] = []

        async def fake_request(self, method, url, **kw):
            seen.append((method, url, kw))
            if method == "GET" and "/v1/agents/pa/mcps" in url and "mcp-requests" not in url:
                return _mock_response({"mcps": [
                    {"name": "schedules-mcp", "enabled": True},
                    {"name": "email-server", "enabled": True},
                    {"name": "nextcloud", "enabled": False},
                ]})
            return _mock_response({"mcps": ["schedules-mcp"]})
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool(
            "disable_mcp_for_agent", {"mcp_name": "email-server"},
        ))
        text = out[0].text
        assert "disabled" in text.lower()
        # PUT body excludes email-server but keeps the other enabled MCPs.
        put_call = next(c for c in seen if c[0] == "PUT")
        assert "schedules-mcp" in put_call[2]["json"]["mcps"]
        assert "email-server" not in put_call[2]["json"]["mcps"]
        # Disabled-already row not pulled into the new set.
        assert "nextcloud" not in put_call[2]["json"]["mcps"]

    def test_disable_no_op_when_already_disabled(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        seen: list[tuple[str, str]] = []

        async def fake_request(self, method, url, **kw):
            seen.append((method, url))
            return _mock_response({"mcps": [
                {"name": "email-server", "enabled": False},
            ]})
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool(
            "disable_mcp_for_agent", {"mcp_name": "email-server"},
        ))
        text = out[0].text
        assert "already disabled" in text.lower()
        # GET only, no PUT.
        assert all(meth == "GET" for meth, _u in seen)

    def test_disable_no_op_when_not_visible(self, monkeypatch):
        """MCP isn't in the agent's visible set — friendly message, no write."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        seen: list[tuple[str, str]] = []

        async def fake_request(self, method, url, **kw):
            seen.append((method, url))
            return _mock_response({"mcps": [
                {"name": "schedules-mcp", "enabled": True},
            ]})
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool(
            "disable_mcp_for_agent", {"mcp_name": "email-server"},
        ))
        text = out[0].text
        assert "nothing to disable" in text.lower()
        assert all(meth == "GET" for meth, _u in seen)

    def test_cancel_request_calls_endpoint(self, monkeypatch):
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "manager", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        seen: list[tuple[str, str]] = []
        async def fake_request(self, method, url, **kw):
            seen.append((method, url))
            return _mock_response({"id": 7, "status": "cancelled"})
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)
        out = asyncio.run(m.call_tool("cancel_my_request", {"request_id": 7}))
        assert "#7 cancelled" in out[0].text
        assert seen[-1][0] == "POST"
        assert "/v1/agents/pa/mcp-requests/7/cancel" in seen[-1][1]

    def test_admin_session_uses_smart_routed_request(self, monkeypatch):
        """Admin sessions go through the same smart-routed
        ``request_mcp_install`` path as managers — direct enable when
        visible, queue when not. Confirms the removal of the dedicated
        ``install_mcp_admin`` / ``enable_mcp_admin`` tools didn't leave
        admins without a working chat-level enable path."""
        m = _load_server({
            "OTO_AGENT_NAME": "pa",
            "OTO_SCOPE": "user",
            "OTO_ROLE": "admin", "OTO_CAN_MANAGE_AGENT": "true",
            "PROXY_URL": "http://test",
            "PROXY_API_KEY": "k",
        })
        seen: list[tuple[str, str]] = []

        async def fake_request(self, method, url, **kw):
            seen.append((method, url))
            if method == "GET" and "/v1/agents/pa/mcps" in url and "mcp-requests" not in url:
                # MCP visible-not-enabled → direct enable.
                return _mock_response({"mcps": [
                    {"name": "email-server", "enabled": False},
                ]})
            return _mock_response({"mcps": ["email-server"]})
        monkeypatch.setattr(httpx.AsyncClient, "request", fake_request)

        out = asyncio.run(m.call_tool(
            "request_mcp_install",
            {"mcp_name": "email-server", "reason": "admin testing"},
        ))
        text = out[0].text
        assert "enabled" in text.lower()
        assert "no admin approval needed" in text.lower()
        # No POST to mcp-requests — admin went through direct-enable path.
        assert not any("mcp-requests" in u for _m, u in seen)


# ───────────────────────────────────────────────────────────────────────────
# Core-MCP auto-assignment filter (agent creation time)
# ───────────────────────────────────────────────────────────────────────────


class TestCoreMcpAutoAssignment:
    """Validates the agents.py core-MCP auto-assignment filter. We don't spin up
    the FastAPI router — we exercise the filter expression with stub manifests.
    ``exclude_from`` does NOT gate assignment (``phone`` / ``task`` are
    session-time hints); every core auto-assign MCP is assigned to every agent."""

    def _stub_manifest(self, *, name, category="core", mode="auto", exclude=()):
        class M:
            pass
        m = M()
        m.name = name
        m.category = category
        m.assignment_mode = mode
        m.exclude_from = list(exclude)
        return m

    def test_all_core_auto_mcps_assigned_regardless_of_exclude_from(self):
        manifests = {
            "schedules-mcp": self._stub_manifest(name="schedules-mcp"),
            "mcps-mcp": self._stub_manifest(name="mcps-mcp", exclude=["phone"]),
            "explicit-mcp": self._stub_manifest(name="explicit-mcp", mode="explicit"),
            "community-x": self._stub_manifest(name="community-x", category="community"),
        }
        core_mcps = [
            name for name, m in manifests.items()
            if m.category == "core"
            and m.assignment_mode != "explicit"
        ]
        assert set(core_mcps) == {"schedules-mcp", "mcps-mcp"}


# ───────────────────────────────────────────────────────────────────────────
# Manifest sanity
# ───────────────────────────────────────────────────────────────────────────


def test_manifest_declares_expected_shape():
    """Catch silly drift in the manifest (wrong category) early instead of at
    runtime."""
    import json
    manifest = json.loads((MCP_DIR / "manifest.json").read_text())
    assert manifest["name"] == "mcps-mcp"
    assert manifest["category"] == "core"
    assert manifest["server"]["transport"] == "stdio"
    # Not in scheduled tasks or meetings: browsing/requesting marketplace
    # MCPs is a human management flow — a background task would fill the
    # request queue with nobody asking, and every meeting participant would
    # pay the tool-schema cost each turn. "external" (2026-09): never on a
    # phone caller's session either.
    assert manifest["exclude_from"] == ["task", "meeting", "external"]

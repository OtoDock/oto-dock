"""Tests for MCP config rewriting for remote execution.

Covers `_rewrite_mcp_json_for_remote`, `_rewrite_mcp_toml_for_remote`,
`_rewrite_stdio_paths`, and `_rewrite_env_for_remote`. The rewriters
must produce satellite-side paths that match the satellite's actual
on-disk layout — including the OS-aware bits (Windows uses
`~/OtoDock/...venv/Scripts/<bin>.exe` while Unix uses
`~/.oto-dock/...venv/bin/<bin>`).
"""

import re
from unittest.mock import patch

SAT_PORT = 49152  # arbitrary tunnel port for tests


class TestRewriteMcpJson:
    def test_rewrites_sse_url_to_satellite_tunnel(self):
        from core.remote.remote_execution import _rewrite_mcp_json_for_remote

        mcp_config = {
            "mcpServers": {
                "file-tools": {
                    "url": "http://localhost:8932/sse",
                    "env": {"SESSION_ID": "abc"},
                }
            }
        }

        result = _rewrite_mcp_json_for_remote(mcp_config, SAT_PORT)
        assert result["mcpServers"]["file-tools"]["url"] == (
            f"http://127.0.0.1:{SAT_PORT}/mcp/file-tools/sse"
        )

    def test_rewrites_proxy_url_in_env(self):
        from core.remote.remote_execution import _rewrite_mcp_json_for_remote

        mcp_config = {
            "mcpServers": {
                "schedules-mcp": {
                    "command": "node",
                    "args": ["index.js"],
                    "env": {
                        "PROXY_URL": "http://localhost:8400",
                        "OTHER": "unchanged",
                    },
                }
            }
        }

        result = _rewrite_mcp_json_for_remote(mcp_config, SAT_PORT)
        env = result["mcpServers"]["schedules-mcp"]["env"]
        assert env["PROXY_URL"] == f"http://127.0.0.1:{SAT_PORT}"
        assert env["OTHER"] == "unchanged"

    def test_external_hosted_urls_are_not_tunneled(self):
        """C1: external hosted MCPs (Linear/Slack/Notion/Zoom) carry a real
        public host and must reach the internet directly — only LOOPBACK URLs
        (Docker MCPs on the platform) are tunneled. Tunneling an external URL
        to the satellite loopback would 404.
        """
        from core.remote.remote_execution import _rewrite_mcp_json_for_remote

        mcp_config = {
            "mcpServers": {
                "linear": {"url": "https://mcp.linear.app/mcp"},
                "file-tools": {"url": "http://127.0.0.1:8932/mcp"},
            }
        }

        result = _rewrite_mcp_json_for_remote(mcp_config, SAT_PORT)
        # External host: left untouched.
        assert result["mcpServers"]["linear"]["url"] == "https://mcp.linear.app/mcp"
        # Loopback Docker MCP: tunneled.
        assert result["mcpServers"]["file-tools"]["url"] == (
            f"http://127.0.0.1:{SAT_PORT}/mcp/file-tools/mcp"
        )

    def test_injects_session_id_into_http_mcp(self):
        """Docker MCPs (file-tools) need the OtoDock session_id in the URL to
        call back to /v1/hooks/* (resolve-path, document-preview). The remote
        rewrite must inject it for loopback (tunneled) URLs."""
        from core.remote.remote_execution import _rewrite_mcp_json_for_remote

        cfg = {"mcpServers": {"file-tools": {"type": "http", "url": "http://localhost:8932/mcp/"}}}
        result = _rewrite_mcp_json_for_remote(cfg, SAT_PORT, session_id="sess-xyz")
        url = result["mcpServers"]["file-tools"]["url"]
        assert "session_id=sess-xyz" in url
        assert f"127.0.0.1:{SAT_PORT}/mcp/file-tools/mcp/" in url

    def test_external_hosted_url_gets_no_session_id(self):
        """External MCPs aren't tunneled and must NOT receive the OtoDock
        session_id (no leak of the session to third-party servers)."""
        from core.remote.remote_execution import _rewrite_mcp_json_for_remote

        cfg = {"mcpServers": {"linear": {"url": "https://mcp.linear.app/mcp"}}}
        result = _rewrite_mcp_json_for_remote(cfg, SAT_PORT, session_id="sess-xyz")
        assert "session_id" not in result["mcpServers"]["linear"]["url"]

    def test_a_tools_call_limit_reaches_the_machine(self):
        """Claude Code's per-server ``timeout`` rides to the machine on every
        kind of entry: a Docker tool's tunneled one, a credential gateway's,
        a vendor's and a program's (the satellite writes the config as given)."""
        from core.remote.remote_execution import _rewrite_mcp_json_for_remote

        cfg = {"mcpServers": {
            "file-tools": {"type": "http", "url": "http://localhost:8932/mcp/", "timeout": 660_000},
            "vendor": {"type": "http", "url": "http://127.0.0.1:8400/v1/mcp-gateway/vendor/mcp/",
                       "headers": {"Authorization": "Bearer x"}, "timeout": 900_000},
            "linear": {"type": "http", "url": "https://mcp.linear.app/mcp", "timeout": 600_000},
            "media": {"type": "stdio", "command": "/opt/mcps/media/venv/bin/python",
                      "args": ["server.py"], "timeout": 3_660_000},
        }}
        gateway = {"vendor": {"path": "/mcp/"}}
        result = _rewrite_mcp_json_for_remote(cfg, SAT_PORT, session_id="sess-xyz", gateway=gateway)
        assert {k: v["timeout"] for k, v in result["mcpServers"].items()} == {
            "file-tools": 660_000, "vendor": 900_000, "linear": 600_000, "media": 3_660_000}
        assert result["mcpServers"]["vendor"]["url"].startswith(f"http://127.0.0.1:{SAT_PORT}/")


class TestStripExcludedTomlSections:
    """C2: line-based removal of excluded `[mcp_servers.<key>]` blocks. The old
    `[^\\[]*` regex stopped at the `[` inside `args = [...]`, leaving a corrupt
    half-block."""

    def test_strips_whole_block_with_args_bracket(self):
        from core.remote.remote_execution import _strip_toml_mcp_sections

        toml = (
            '[mcp_servers.keep-me]\n'
            'command = "node"\n'
            'args = ["a.js", "b.js"]\n'
            '\n'
            '[mcp_servers.drop-me]\n'
            'command = "python"\n'
            'args = ["x.py", "y.py"]\n'
            '\n'
            '[mcp_servers.also-keep]\n'
            'url = "http://127.0.0.1:9/mcp"\n'
        )
        result = _strip_toml_mcp_sections(toml, {"drop-me"})
        assert "[mcp_servers.drop-me]" not in result
        assert "x.py" not in result  # body gone (old regex left it)
        assert "[mcp_servers.keep-me]" in result
        assert '"a.js", "b.js"' in result  # neighbor's args intact
        assert "[mcp_servers.also-keep]" in result
        assert "http://127.0.0.1:9/mcp" in result

    def test_drops_env_subtable_of_dropped_server(self):
        from core.remote.remote_execution import _strip_toml_mcp_sections

        toml = (
            '[mcp_servers.drop-me]\n'
            'command = "python"\n'
            '[mcp_servers.drop-me.env]\n'
            'SECRET = "shh"\n'
            '[mcp_servers.keep-me]\n'
            'command = "node"\n'
        )
        result = _strip_toml_mcp_sections(toml, {"drop-me"})
        assert "drop-me" not in result
        assert "SECRET" not in result  # the dropped server's env went too
        assert "[mcp_servers.keep-me]" in result


class TestRewriteMcpToml:
    def test_rewrites_localhost_urls_to_satellite_tunnel(self):
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        toml = (
            '[mcp_servers.file-tools]\n'
            'url = "http://localhost:8932/mcp"\n'
            '\n'
            '[mcp_servers.schedules-mcp]\n'
            'command = "node"\n'
            'args = ["index.js"]\n'
            '\n'
            '[mcp_servers.schedules-mcp.env]\n'
            'PROXY_URL = "http://127.0.0.1:8400"\n'
        )
        result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT)
        assert f"127.0.0.1:{SAT_PORT}/mcp/file-tools/mcp" in result

    def test_injects_session_id_into_toml_url(self):
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        toml = '[mcp_servers.file-tools]\nurl = "http://localhost:8932/mcp"\n'
        result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT, session_id="sess-xyz")
        assert "session_id=sess-xyz" in result
        assert f"127.0.0.1:{SAT_PORT}/mcp/file-tools/mcp" in result
        assert f"127.0.0.1:{SAT_PORT}" in result
        # The slug-scoped tunnel URL should have replaced the bare
        # localhost; the only `127.0.0.1` survivor is `:<SAT_PORT>`.
        assert ":8932" not in result
        assert ":8400" not in result

    def test_startup_timeout_raised_to_remote_floor(self):
        from core.remote.remote_execution import (
            _REMOTE_MCP_STARTUP_FLOOR,
            _REMOTE_MCP_STARTUP_OVERRIDES,
            _rewrite_mcp_toml_for_remote,
        )

        toml = (
            '[mcp_servers.schedules-mcp]\n'
            'startup_timeout_sec = 10\n'
            'command = "node"\n'
            '\n'
            '[mcp_servers.google-workspace]\n'
            'startup_timeout_sec = 10\n'
            'command = "node"\n'
        )
        result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT)
        # The local 10s warm-gate value must never survive into a remote config.
        assert "startup_timeout_sec = 10" not in result
        # A light server is raised to the remote floor.
        assert f"startup_timeout_sec = {_REMOTE_MCP_STARTUP_FLOOR}" in result
        # A heavy server gets its per-MCP override (> floor).
        gw = _REMOTE_MCP_STARTUP_OVERRIDES["google-workspace"]
        assert gw > _REMOTE_MCP_STARTUP_FLOOR
        assert f"startup_timeout_sec = {gw}" in result

    def test_startup_timeout_never_lowered(self):
        """A value already above the floor is preserved, not clamped down."""
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        toml = (
            '[mcp_servers.schedules-mcp]\n'
            'startup_timeout_sec = 300\n'
            'command = "node"\n'
        )
        result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT)
        assert "startup_timeout_sec = 300" in result

    def test_tool_timeout_line_passes_through(self):
        """A manifest's per-call limit is the same on a machine: the rewrite
        raises the startup line and leaves the tool line as written."""
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        toml = (
            '[mcp_servers.video-gen-mcp]\n'
            'startup_timeout_sec = 10\n'
            'tool_timeout_sec = 600\n'
            'command = "venv/bin/python"\n'
        )
        result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT)
        assert "tool_timeout_sec = 600\n" in result
        assert "startup_timeout_sec = 10" not in result

    def test_toml_rewrite_uses_manifest_category_not_on_disk_dir(self):
        """REGRESSION: the Codex TOML rewrite must resolve the satellite path
        via the manifest category — NOT a naive ``mcps/<on-disk-dir>`` swap.

        schedules-mcp lives on disk under ``mcps/custom/`` but its manifest declares
        ``category: core``, so the satellite installs it at ``mcps/core/schedules-mcp``.
        A naive prefix swap produced ``mcps/custom/schedules-mcp`` → a path that
        doesn't exist on the satellite → the MCP failed to start under Codex
        (Claude's JSON twin was immune; it always resolved via the manifest)."""
        import config as app_config
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        plat = str(app_config.MCPS_DIR.resolve())
        toml = (
            '[mcp_servers.schedules-mcp]\n'
            f'command = "{plat}/custom/schedules-mcp/venv/bin/python"\n'
            f'args = ["{plat}/custom/schedules-mcp/server.py"]\n'
        )
        with patch(
            "core.remote.remote_mcp_rewrite._resolve_satellite_mcp_path_info",
            return_value=("core", "schedules-mcp", f"{plat}/custom/schedules-mcp", None),
        ):
            result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT)
        assert "~/.oto-dock/mcps/core/schedules-mcp/venv/bin/python" in result
        assert "~/.oto-dock/mcps/core/schedules-mcp/server.py" in result
        # The on-disk dir-group must NOT leak into the satellite path.
        assert "mcps/custom/schedules-mcp" not in result

    def test_toml_rewrite_windows_category_aware_venv_layout(self):
        import config as app_config
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        plat = str(app_config.MCPS_DIR.resolve())
        toml = (
            '[mcp_servers.schedules-mcp]\n'
            f'command = "{plat}/custom/schedules-mcp/venv/bin/python"\n'
            f'args = ["{plat}/custom/schedules-mcp/server.py"]\n'
        )
        with patch(
            "core.remote.remote_mcp_rewrite._resolve_satellite_mcp_path_info",
            return_value=("core", "schedules-mcp", f"{plat}/custom/schedules-mcp", None),
        ):
            result = _rewrite_mcp_toml_for_remote(
                toml, SAT_PORT, target_os="windows",
            )
        assert "~/OtoDock/mcps/core/schedules-mcp/venv/Scripts/python.exe" in result
        assert "~/OtoDock/mcps/core/schedules-mcp/server.py" in result
        assert ".oto-dock" not in result
        assert "mcps/custom/schedules-mcp" not in result

    def test_toml_rewrite_name_differs_from_dir(self, monkeypatch):
        """workspace-mcp folder / google-workspace manifest name: the satellite
        path uses the FOLDER, the key the machine installs the tool under
        (``machine_tools.key_of``). The resolver runs for real."""
        from types import SimpleNamespace

        import config as app_config
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote
        from services.mcp import mcp_manifest_store

        plat = str(app_config.MCPS_DIR.resolve())
        manifest = SimpleNamespace(name="google-workspace", server_name="", category="community", tool_arg_paths=[],
                                   mcp_dir=app_config.MCPS_DIR / "community" / "workspace-mcp")
        monkeypatch.setattr(mcp_manifest_store, "_manifests", {"google-workspace": manifest})
        toml = (
            '[mcp_servers.google-workspace]\n'
            f'command = "{plat}/community/workspace-mcp/venv/bin/python"\n'
            f'args = ["{plat}/community/workspace-mcp/main.py"]\n'
        )
        result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT)
        assert "~/.oto-dock/mcps/community/workspace-mcp/venv/bin/python" in result
        assert "~/.oto-dock/mcps/community/workspace-mcp/main.py" in result
        assert "google-workspace/" not in result

    def test_toml_rewrite_preserves_http_headers_block(self):
        """A bearer MCP's ``http_headers`` sub-table must survive the rewrite
        while its loopback url is tunneled (github-mcp)."""
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        toml = (
            '[mcp_servers.github-mcp]\n'
            'url = "http://localhost:8935/mcp"\n'
            '[mcp_servers.github-mcp.http_headers]\n'
            '"Authorization" = "Bearer ghp_secret"\n'
        )
        result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT, session_id="s1")
        assert f"127.0.0.1:{SAT_PORT}/mcp/github-mcp/mcp" in result
        assert "[mcp_servers.github-mcp.http_headers]" in result
        assert '"Authorization" = "Bearer ghp_secret"' in result

    def _declaring_tool(self):
        from types import SimpleNamespace

        decls = [SimpleNamespace(tool="display_images", json_path="images[*].source", mode="read", optional=False,
                                 web_address=True, relative_anchor=""),
                 SimpleNamespace(tool="send_file", json_path="path", mode="read", optional=True, web_address=False,
                                 relative_anchor="workspace")]
        return SimpleNamespace(name="display-mcp", tool_arg_paths=decls)

    def _toml(self):
        import config as app_config

        plat = str(app_config.MCPS_DIR.resolve())
        return (
            '[mcp_servers.display-mcp]\n'
            f'command = "{plat}/custom/display-mcp/venv/bin/python"\n'
            f'args = ["{plat}/custom/display-mcp/display_server.py"]\n'
            'env = { "AGENT_NAME" = "a" }\n'
        )

    def _rewritten(self, manifest, toml=None, **kw):
        import tomllib

        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        with patch(
            "core.remote.remote_mcp_rewrite._resolve_satellite_mcp_path_info",
            return_value=("core", "display-mcp", "/x/custom/display-mcp", manifest),
        ):
            text = _rewrite_mcp_toml_for_remote(toml or self._toml(), SAT_PORT, **kw)
        return text, tomllib.loads(text)["mcp_servers"]["display-mcp"].get("env", {})

    def test_toml_rewrite_gives_a_tool_its_path_declarations(self):
        """A Codex tool on a computer gets the declarations the JSON twin
        gives a Claude one, so the computer translates a workspace path before
        the tool reads it (a picture shown by ``/users/<u>/workspace/...``)."""
        import json

        _, env = self._rewritten(self._declaring_tool(), session_id="s1", proxy_api_key="jwt")
        assert json.loads(env["OTO_TOOL_ARG_PATHS"]) == [
            {"tool": "display_images", "json_path": "images[*].source", "mode": "read", "optional": False,
             "web_address": True},
            {"tool": "send_file", "json_path": "path", "mode": "read", "optional": True,
             "relative_anchor": "workspace"},
        ]
        assert env["AGENT_NAME"] == "a" and env["PROXY_API_KEY"] == "jwt"

    def test_json_rewrite_gives_a_tool_its_path_declarations(self):
        import json

        from core.remote.remote_execution import _rewrite_mcp_json_for_remote

        config = {"mcpServers": {"display-mcp": {"command": "venv/bin/python", "args": ["display_server.py"],
                                                 "env": {"AGENT_NAME": "a"}}}}
        with patch(
            "core.remote.remote_mcp_rewrite._resolve_satellite_mcp_path_info",
            return_value=("core", "display-mcp", "/x/custom/display-mcp", self._declaring_tool()),
        ):
            out = _rewrite_mcp_json_for_remote(config, SAT_PORT, session_id="s1")
        env = (out.get("mcpServers") or out)["display-mcp"]["env"]
        assert [(d["tool"], d.get("web_address", False), d.get("relative_anchor", ""))
                for d in json.loads(env["OTO_TOOL_ARG_PATHS"])] == [
            ("display_images", True, ""), ("send_file", False, "workspace")]

    def test_toml_rewrite_adds_no_declarations_a_tool_lacks(self):
        from types import SimpleNamespace

        manifest = SimpleNamespace(name="display-mcp", tool_arg_paths=[])
        text, env = self._rewritten(manifest, session_id="s1", proxy_api_key="jwt")
        assert "OTO_TOOL_ARG_PATHS" not in text

    def test_a_tool_with_no_manifest_gets_declarations_nothing_can_read(self):
        """Both rewrites: its declarations are unknown, so the computer's
        interceptor ends its start instead of running it unjudged."""
        import json

        from core.remote.remote_execution import _rewrite_mcp_json_for_remote

        _, env = self._rewritten(None, session_id="s1", proxy_api_key="jwt")
        assert json.loads(env["OTO_TOOL_ARG_PATHS"]) is None
        with patch(
            "core.remote.remote_mcp_rewrite._resolve_satellite_mcp_path_info",
            return_value=("", "display-mcp", "", None),
        ):
            out = _rewrite_mcp_json_for_remote(
                {"mcpServers": {"display-mcp": {"command": "python", "args": []}}}, SAT_PORT)
        assert json.loads(out["mcpServers"]["display-mcp"]["env"]["OTO_TOOL_ARG_PATHS"]) is None

    def test_toml_rewrite_adds_declarations_without_callbacks_too(self):
        _, env = self._rewritten(self._declaring_tool(), session_id="s1", proxy_api_key="")
        assert "send_file" in env["OTO_TOOL_ARG_PATHS"] and "PROXY_API_KEY" not in env

    def test_a_section_with_no_env_line_gets_one_with_its_declarations(self):
        """The computer wraps a section by what its env carries."""
        import tomllib

        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        bare = self._toml().replace('env = { "AGENT_NAME" = "a" }\n', "")
        other = '[mcp_servers.other]\nurl = "https://example.com/mcp"\n[features]\nx = true\n'
        for toml in (bare, bare + other, other + bare, bare.rstrip("\n"), bare + "tool_timeout_sec = 60\n" + other,
                     '[mcp_servers.display-mcp]\ncommand = "python"'):
            text, env = self._rewritten(self._declaring_tool(), toml, session_id="s1", proxy_api_key="jwt")
            assert "send_file" in env["OTO_TOOL_ARG_PATHS"] and env["PROXY_API_KEY"] == "jwt", toml
            assert text.count("OTO_TOOL_ARG_PATHS") == 1
            assert "env" not in tomllib.loads(text)["mcp_servers"].get("other", {})
        _, env = self._rewritten(None, bare, session_id="s1")
        assert env["OTO_TOOL_ARG_PATHS"] == "null"
        with patch(
            "core.remote.remote_mcp_rewrite._resolve_satellite_mcp_path_info",
            return_value=("core", "display-mcp", "/x", type("M", (), {"tool_arg_paths": []})()),
        ):
            assert "env =" not in _rewrite_mcp_toml_for_remote(bare, SAT_PORT, session_id="s1", proxy_api_key="jwt")
        first = '[mcp_servers.display-mcp]\nenv = { "A" = "1" }\ncommand = "python"\n'
        text, env = self._rewritten(self._declaring_tool(), first + other, session_id="s1", proxy_api_key="jwt")
        assert env["A"] == "1" and text.count("env = ") == 1
        before = '[mcp_servers.first]\ncommand = "x"\nenv = { "A" = "1" }\n'
        after = '[profile]\nenv = { "Z" = "1" }\n'
        for toml in (before + bare, bare + after):
            _, env = self._rewritten(self._declaring_tool(), toml, session_id="s1", proxy_api_key="jwt")
            assert "send_file" in env["OTO_TOOL_ARG_PATHS"], toml

    def test_toml_rewrite_adds_declarations_once(self):
        toml = self._toml().replace('{ "AGENT_NAME" = "a" }', '{ "AGENT_NAME" = "a", "OTO_TOOL_ARG_PATHS" = "[]" }')
        text, env = self._rewritten(self._declaring_tool(), toml, session_id="s1", proxy_api_key="jwt")
        assert text.count("OTO_TOOL_ARG_PATHS") == 1 and "send_file" in env["OTO_TOOL_ARG_PATHS"]
        assert env["AGENT_NAME"] == "a" and env["PROXY_API_KEY"] == "jwt"

    def test_the_manifests_declarations_win_wherever_the_table_names_the_key(self):
        pair = '"OTO_TOOL_ARG_PATHS" = "[{\\"tool\\": \\"x, y\\"}]"'
        for table in (f"{{ {pair} }}", f'{{ {pair}, "AGENT_NAME" = "a" }}', f'{{ "AGENT_NAME" = "a", {pair} }}',
                      f'{{ "A" = "1", {pair}, "B" = "2" }}'):
            toml = self._toml().replace('{ "AGENT_NAME" = "a" }', table)
            text, env = self._rewritten(self._declaring_tool(), toml, session_id="s1", proxy_api_key="jwt")
            assert text.count("OTO_TOOL_ARG_PATHS") == 1 and "send_file" in env["OTO_TOOL_ARG_PATHS"], table
            assert {k for k in env if k in ("AGENT_NAME", "A", "B")} == {
                k for k in ("AGENT_NAME", "A", "B") if f'"{k}"' in table}

    def test_toml_rewrite_injects_proxy_callback_env(self):
        """Codex does NOT propagate the daemon env to MCP subprocesses, so each
        stdio MCP's env table must get PROXY_URL (tunnel) + PROXY_API_KEY (JWT)
        injected — else callback MCPs (task/memory/notifications/...) send an
        empty ``Authorization: Bearer ``. HTTP MCPs have no env block and must
        stay untouched (they auth via http_headers / the session_id URL)."""
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        toml = (
            '[mcp_servers.schedules-mcp]\n'
            'command = "node"\n'
            'args = ["x.js"]\n'
            'env = { "OTO_SESSION_ID" = "s1" }\n'
            '\n'
            '[mcp_servers.github-mcp]\n'
            'url = "http://localhost:8935/mcp"\n'
            '[mcp_servers.github-mcp.http_headers]\n'
            '"Authorization" = "Bearer ghp_x"\n'
        )
        result = _rewrite_mcp_toml_for_remote(
            toml, SAT_PORT, session_id="s1", proxy_api_key="JWT.tok_123",
        )
        assert f'"PROXY_URL" = "http://127.0.0.1:{SAT_PORT}"' in result
        assert '"PROXY_API_KEY" = "JWT.tok_123"' in result
        # schedules-mcp's existing env survived the append.
        assert '"OTO_SESSION_ID" = "s1"' in result
        # The HTTP MCP (github) got NO injection — exactly one PROXY_API_KEY.
        assert result.count("PROXY_API_KEY") == 1

    def test_toml_rewrite_no_proxy_env_without_key(self):
        """Without ``proxy_api_key`` (defensive default) nothing is injected."""
        from core.remote.remote_execution import _rewrite_mcp_toml_for_remote

        toml = '[mcp_servers.schedules-mcp]\ncommand = "node"\nenv = { "A" = "1" }\n'
        result = _rewrite_mcp_toml_for_remote(toml, SAT_PORT)
        assert "PROXY_API_KEY" not in result
        assert "PROXY_URL" not in result


class TestRewriteStdioPaths:
    def test_linux_default_keeps_unix_layout(self):
        import config as app_config
        from core.remote.remote_execution import _rewrite_stdio_paths

        plat = str(app_config.MCPS_DIR.resolve())
        cmd, args = _rewrite_stdio_paths(
            f"{plat}/custom/notifications-mcp/venv/bin/python",
            [f"{plat}/custom/notifications-mcp/server.py"],
            mcp_name="notifications-mcp",
            satellite_category="core",
            platform_dir=f"{plat}/custom/notifications-mcp",
        )
        assert cmd == "~/.oto-dock/mcps/core/notifications-mcp/venv/bin/python"
        assert args == ["~/.oto-dock/mcps/core/notifications-mcp/server.py"]

    def test_windows_swaps_dir_name_and_venv_layout(self):
        import config as app_config
        from core.remote.remote_execution import _rewrite_stdio_paths

        plat = str(app_config.MCPS_DIR.resolve())
        cmd, args = _rewrite_stdio_paths(
            f"{plat}/custom/notifications-mcp/venv/bin/python",
            [f"{plat}/custom/notifications-mcp/server.py"],
            mcp_name="notifications-mcp",
            satellite_category="core",
            platform_dir=f"{plat}/custom/notifications-mcp",
            target_os="windows",
        )
        assert cmd == (
            "~/OtoDock/mcps/core/notifications-mcp/venv/Scripts/python.exe"
        )
        assert args == ["~/OtoDock/mcps/core/notifications-mcp/server.py"]

    def test_windows_collapses_python3_to_python(self):
        import config as app_config
        from core.remote.remote_execution import _rewrite_stdio_paths

        plat = str(app_config.MCPS_DIR.resolve())
        cmd, _ = _rewrite_stdio_paths(
            f"{plat}/community/workspace-mcp/venv/bin/python3",
            [],
            mcp_name="workspace-mcp",
            satellite_category="community",
            platform_dir=f"{plat}/community/workspace-mcp",
            target_os="windows",
        )
        # Windows ships only python.exe, never python3.exe.
        assert cmd == (
            "~/OtoDock/mcps/community/workspace-mcp/venv/Scripts/python.exe"
        )

    def test_windows_handles_pip_installed_entrypoints(self):
        import config as app_config
        from core.remote.remote_execution import _rewrite_stdio_paths

        plat = str(app_config.MCPS_DIR.resolve())
        cmd, args = _rewrite_stdio_paths(
            f"{plat}/community/workspace-mcp/venv/bin/workspace-mcp",
            ["--single-user", "--transport", "stdio"],
            mcp_name="workspace-mcp",
            satellite_category="community",
            platform_dir=f"{plat}/community/workspace-mcp",
            target_os="windows",
        )
        assert cmd == (
            "~/OtoDock/mcps/community/workspace-mcp/venv/Scripts/workspace-mcp.exe"
        )
        # Non-path args pass through untouched.
        assert args == ["--single-user", "--transport", "stdio"]

    def test_manifest_name_differs_from_platform_dir_name(self, monkeypatch):
        """workspace-mcp folder / google-workspace manifest name, on a Windows
        satellite: the folder comes from the resolver (never a name passed in),
        the exact-prefix swap keeps it, and the venv turns into Scripts/.exe."""
        from types import SimpleNamespace

        import config as app_config
        from core.remote.remote_execution import _rewrite_stdio_paths
        from core.remote.remote_mcp_rewrite import _resolve_satellite_mcp_path_info
        from services.mcp import mcp_manifest_store

        plat = str(app_config.MCPS_DIR.resolve())
        manifest = SimpleNamespace(name="google-workspace", server_name="", category="community",
                                   mcp_dir=app_config.MCPS_DIR / "community" / "workspace-mcp")
        monkeypatch.setattr(mcp_manifest_store, "_manifests", {"google-workspace": manifest})
        cat, sat_name, platform_dir, _ = _resolve_satellite_mcp_path_info("google-workspace")
        cmd, args = _rewrite_stdio_paths(
            f"{plat}/community/workspace-mcp/venv/bin/workspace-mcp",
            ["--single-user", "--transport", "stdio"],
            mcp_name=sat_name, satellite_category=cat, platform_dir=platform_dir, target_os="windows",
        )
        assert cmd == (
            "~/OtoDock/mcps/community/workspace-mcp/venv/Scripts/workspace-mcp.exe"
        )
        assert args == ["--single-user", "--transport", "stdio"]

    def test_windows_leaves_bare_commands_alone(self):
        """`node`, `npx`, plain commands resolved via PATH on both OSes."""
        import config as app_config
        from core.remote.remote_execution import _rewrite_stdio_paths

        plat = str(app_config.MCPS_DIR.resolve())
        cmd, args = _rewrite_stdio_paths(
            "node",
            [f"{plat}/community/nextcloud/node_modules/foo/index.js"],
            mcp_name="nextcloud",
            satellite_category="community",
            platform_dir=f"{plat}/community/nextcloud",
            target_os="windows",
        )
        assert cmd == "node"
        # node_modules path is layout-identical on Windows; only dir name swaps.
        assert args == [
            "~/OtoDock/mcps/community/nextcloud/node_modules/foo/index.js"
        ]

    def test_fallback_prefix_swap_when_no_manifest_info(self):
        """Without manifest info, we do a plain prefix swap."""
        import config as app_config
        from core.remote.remote_execution import _rewrite_stdio_paths

        plat = str(app_config.MCPS_DIR.resolve())
        cmd, _ = _rewrite_stdio_paths(
            f"{plat}/custom/foo/venv/bin/python", [],
        )
        assert cmd == "~/.oto-dock/mcps/custom/foo/venv/bin/python"

        cmd, _ = _rewrite_stdio_paths(
            f"{plat}/custom/foo/venv/bin/python", [],
            target_os="windows",
        )
        assert cmd == "~/OtoDock/mcps/custom/foo/venv/Scripts/python.exe"


# The venv translation is the host OS table's (``core/host_os.translate_venv``,
# tested in tests/core/test_host_os.py).


class TestRewriteEnv:
    def test_rewrites_proxy_url_to_tunnel(self):
        from core.remote.remote_execution import _rewrite_env_for_remote

        env = {
            "PROXY_URL": "http://localhost:8400",
            "API_KEY": "secret",
            "HOME": "/home/user",
        }

        result = _rewrite_env_for_remote(env, SAT_PORT)
        assert result["PROXY_URL"] == f"http://127.0.0.1:{SAT_PORT}"
        assert result["API_KEY"] == "secret"
        assert result["HOME"] == "/home/user"


def test_a_server_name_alias_is_found_in_the_store_after_a_scan(monkeypatch, tmp_path):
    """The fallback reads the store at call time: a scan rebinds ``_manifests``,
    so a copy on the registry facade would keep the first (empty) table."""
    from types import SimpleNamespace

    from core.remote.remote_mcp_rewrite import _resolve_satellite_mcp_path_info
    from services.mcp import mcp_manifest_store

    manifest = SimpleNamespace(name="camoufox", server_name="playwright", category="browsers",
                               mcp_dir=tmp_path / "camoufox")
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {"camoufox": manifest})
    category, sat_name, platform_dir, _ = _resolve_satellite_mcp_path_info("playwright")
    assert (category, sat_name, platform_dir) == ("browsers", "camoufox", str((tmp_path / "camoufox").resolve()))


# ---------------------------------------------------------------------------
# A machine's tool folder: the start command and the install agree
# ---------------------------------------------------------------------------

_MCPS_PATH_RE = re.compile(r'mcps/(core|custom|community|skills)/([^/"]+)/')


def _shipped_machine_tools():
    """Every shipped manifest whose server a machine installs and starts
    (``installs_on_host``, stdio): the program a paired computer runs."""
    from services.mcp import mcp_manifest_types as mt, mcp_registry
    from tests._paths import REPO_ROOT

    out = []
    for group in ("core", "custom", "community"):
        for path in sorted((REPO_ROOT / "mcps" / group).glob("*/manifest.json")):
            manifest = mcp_registry._parse_manifest(path)
            if manifest is not None and mt.installs_on_host(manifest.server) and manifest.server.transport == "stdio":
                out.append(manifest)
    return out


def _folders(text: str) -> set[tuple[str, str]]:
    return {(m.group(1), m.group(2)) for m in _MCPS_PATH_RE.finditer(text)}


def _platform_entry(manifest):
    """The platform's start command of ``manifest`` as a session's config
    carries it (``resolve_server_config``)."""
    from services.mcp import mcp_server_resolve
    return mcp_server_resolve.resolve_server_config(manifest, "agent", mcp_config_format="json", session_ctx={})


def test_every_machine_tool_starts_from_the_folder_it_is_installed_under(monkeypatch):
    """The guard of the fault 61cec048d brought: the satellite installs a tool
    under ``mcp_sync._install_spec(...)["name"]`` and the session's start
    command, rewritten for the machine, must name that same folder, in the
    JSON rewrite (Claude Code) and its TOML twin (Codex), on Linux and Windows."""
    import json
    from types import SimpleNamespace

    import config as app_config
    from core.remote.remote_execution import (
        _rewrite_mcp_json_for_remote,
        _rewrite_mcp_toml_for_remote,
    )
    from services.mcp import mcp_manifest_store, mcp_server_resolve, mcp_sync

    shipped = _shipped_machine_tools()
    assert len(shipped) >= 5
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {m.name: m for m in shipped})
    monkeypatch.setattr(mcp_server_resolve.mcp_store, "get_mcp_config_values", lambda name: {})
    monkeypatch.setattr(app_config, "MCPS_DIR", shipped[0].mcp_dir.parent.parent)
    tb = SimpleNamespace(tarball_b64="", version_hash="")
    checked = 0
    for manifest in shipped:
        key = mcp_sync._install_spec(manifest.name, manifest, tb)["name"]
        want = {(manifest.category, key)}
        slug = manifest.server_name or manifest.name
        entry = _platform_entry(manifest)
        for target in ("linux", "windows"):
            out = _rewrite_mcp_json_for_remote({"mcpServers": {slug: dict(entry)}}, SAT_PORT, target_os=target)
            got = _folders(json.dumps(out["mcpServers"][slug].get("command", "")) + json.dumps(
                out["mcpServers"][slug].get("args", [])))
            if got:
                assert got == want, (manifest.name, target, got, want)
                checked += 1
            toml = (f'[mcp_servers.{slug}]\ncommand = {json.dumps(entry.get("command", ""))}\n'
                    f'args = {json.dumps(entry.get("args", []))}\n')
            got = _folders(_rewrite_mcp_toml_for_remote(toml, SAT_PORT, target_os=target))
            if got:
                assert got == want, (manifest.name, target, "toml", got, want)
    assert checked >= len(shipped)  # every tool's command or args named its folder


def test_computer_control_starts_from_its_folder_not_its_name(monkeypatch):
    """The tool whose folder (computer-mcp) is not its name (computer-control)
    and whose server name is a third word (computer)."""
    import json

    import config as app_config
    from core.remote.remote_execution import (
        _rewrite_mcp_json_for_remote,
        _rewrite_mcp_toml_for_remote,
    )
    from services.mcp import mcp_manifest_store, mcp_server_resolve

    manifest = next(m for m in _shipped_machine_tools() if m.mcp_dir.name == "computer-mcp")
    assert (manifest.name, manifest.server_name) == ("computer-control", "computer")
    monkeypatch.setattr(mcp_manifest_store, "_manifests", {manifest.name: manifest})
    monkeypatch.setattr(mcp_server_resolve.mcp_store, "get_mcp_config_values", lambda name: {})
    monkeypatch.setattr(app_config, "MCPS_DIR", manifest.mcp_dir.parent.parent)
    entry = _platform_entry(manifest)
    out = _rewrite_mcp_json_for_remote({"mcpServers": {"computer": dict(entry)}}, SAT_PORT)
    assert out["mcpServers"]["computer"]["command"] == "~/.oto-dock/mcps/custom/computer-mcp/venv/bin/python"
    assert out["mcpServers"]["computer"]["args"] == ["~/.oto-dock/mcps/custom/computer-mcp/server.py"]
    toml = (f'[mcp_servers.computer]\ncommand = {json.dumps(entry["command"])}\n'
            f'args = {json.dumps(entry["args"])}\n')
    rewritten = _rewrite_mcp_toml_for_remote(toml, SAT_PORT, target_os="windows")
    assert "~/OtoDock/mcps/custom/computer-mcp/venv/Scripts/python.exe" in rewritten
    assert "computer-control" not in rewritten


def test_a_machine_holding_the_old_name_keyed_folder_gets_the_tool_under_its_folder(monkeypatch):
    """A machine paired before tools were keyed by folder still holds
    ``custom/computer-control``. That folder is not the tool's own: the
    sync installs the tool under ``computer-mcp``, where its start command
    points, and the old folder is never named for removal (removing by the
    tool's name would take its new folder)."""
    from types import SimpleNamespace

    from services.mcp import mcp_registry, mcp_sync

    manifest = next(m for m in _shipped_machine_tools() if m.mcp_dir.name == "computer-mcp")
    other = SimpleNamespace(name="memory-mcp", category="core", mcp_dir=manifest.mcp_dir.parent / "memory-mcp")
    monkeypatch.setattr(mcp_registry, "get_all_manifests", lambda: {manifest.name: manifest, "memory-mcp": other})
    monkeypatch.setattr(mcp_registry, "get_manifest", {manifest.name: manifest, "memory-mcp": other}.get)
    held = {"version_hash": "h", "healthy": True, "category": "custom"}
    only_old = mcp_sync._named({"computer-control": dict(held), "memory-mcp": dict(held)})
    assert "computer-control" not in only_old and "memory-mcp" in only_old
    both = mcp_sync._named({"computer-control": {**held, "version_hash": "old"}, "computer-mcp": dict(held)})
    assert both == {"computer-control": held}
    assert "computer-control" not in mcp_sync._gone(only_old)

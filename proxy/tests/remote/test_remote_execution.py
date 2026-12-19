"""Regression tests for core/remote/remote_execution.py."""

from __future__ import annotations

import pytest


def test_load_hook_scripts_loads_all_hooks():
    """Regression: after the core/ -> core/remote/ subpackage move,
    ``_load_hook_scripts`` computed ``hooks_dir`` from a stale ``__file__``
    parent-count (and its ``app_config.PROXY_DIR`` primary branch never fired —
    config only exposes ``HOOKS_DIR``), so it resolved to ``proxy/core/hooks``
    (absent) and returned an EMPTY dict. Remote/satellite sessions therefore ran
    with NO permission_gate / tool_result_forwarder / subagent_tracker hooks.

    Pin that all four hook scripts (the one HOOK_SCRIPTS list the local
    sandbox installs — the Stop hook joined for satellite 0.5.121) load from
    the real proxy/hooks dir with non-empty content.
    """
    from core.remote import remote_start_payload as re
    from core.sandbox.session_config_dir import HOOK_SCRIPTS

    re._HOOK_SCRIPTS_CACHE = None  # bypass the module-level cache
    try:
        scripts = re._load_hook_scripts()
    finally:
        re._HOOK_SCRIPTS_CACHE = None  # don't leak forced state to other tests

    assert set(HOOK_SCRIPTS) == {"permission_gate.py", "tool_result_forwarder.py",
                                 "subagent_tracker.py", "stop_tracker.py",
                                 "credential_helper.py", "session_text.py",
                                 "usage_report.py", "start_context.py"}
    for name in HOOK_SCRIPTS:
        assert name in scripts, f"hook script not loaded: {name}"
        assert scripts[name].strip(), f"hook script empty: {name}"


def test_the_stop_script_a_machine_receives_reports_background_kinds():
    """A machine's terminal reports its background work with the script the
    start payload carries: no satellite change, no version gate."""
    from core.remote import remote_start_payload as re

    re._HOOK_SCRIPTS_CACHE = None
    try:
        script = re._load_hook_scripts()["stop_tracker.py"]
    finally:
        re._HOOK_SCRIPTS_CACHE = None
    assert '"background_kinds"' in script and "def _background_kinds(" in script


class TestRestoreAdoptedCredentials:
    """Adopt-time counterpart of _bind_subscription: the in-memory binding,
    fan-out target and catch-up fan-out are restored from persisted state."""

    def _ctx(self, mount_username):
        class _C:
            pass
        c = _C()
        c.mount_username = mount_username
        return c

    def test_registers_target_and_repairs_rotation(self, monkeypatch):
        from core.remote.remote_execution import RemoteExecutionLayer
        from core.session import session_state
        from services.engines import subscription_pool, token_fanout
        from storage.billing import subscription_store

        calls = {}

        def _restore(sid):
            calls["restored"] = sid
            return "sub-9"

        monkeypatch.setattr(subscription_pool, "restore_session_binding", _restore)
        monkeypatch.setattr(subscription_store, "get_credential_data",
                            lambda sub_id: {"oauth_token": {"accessToken": "at"}})
        monkeypatch.setattr(session_state, "get_session_security",
                            lambda sid: self._ctx("alice"))
        monkeypatch.setattr(token_fanout, "register_session_target",
                            lambda sid, target: calls.__setitem__("target", target))
        monkeypatch.setattr(subscription_pool, "fan_out_current_token",
                            lambda sub_id: calls.__setitem__("fanned", sub_id))

        RemoteExecutionLayer._restore_adopted_credentials("sess-a", "mach-1", "pa", "claude-code-cli")
        t = calls["target"]
        assert t.layer == "claude-code-cli"
        assert t.machine_id == "mach-1"
        assert t.agent_name == "pa"
        assert t.dir_relative == "users/alice/.claude"
        assert calls["fanned"] == "sub-9"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("stored, target", [
        ({"api_key": "sk-stand-in"}, False),
        ({"oauth_token": {"accessToken": "at"}}, True),
        ({"relay": True}, False),
    ], ids=["key", "login", "relay"])
    async def test_a_key_is_never_a_renewal_target_at_a_start_or_after_a_restart(self, monkeypatch, stored,
                                                                                  target):
        """A Codex session's key rides its sign-in file, which nothing ever
        renews: it is a renewal target at neither door, a login at both."""
        from core.execution_layer import AgentConfig
        from core.remote.remote_execution import RemoteExecutionLayer
        from core.session import session_state
        from services.engines import subscription_pool, token_fanout
        from storage.billing import subscription_store

        registered: list[str] = []
        monkeypatch.setattr(subscription_store, "get_credential_data", lambda sub_id: stored)
        monkeypatch.setattr(subscription_pool, "bind_session", lambda *a, **k: None)
        monkeypatch.setattr(subscription_pool, "restore_session_binding", lambda sid: "sub-k")
        monkeypatch.setattr(subscription_pool, "bound_folder", lambda sid: "")
        monkeypatch.setattr(subscription_pool, "fan_out_current_token", lambda sub_id: None)
        monkeypatch.setattr(session_state, "get_session_security", lambda sid: self._ctx("alice"))
        monkeypatch.setattr(token_fanout, "register_session_target", lambda sid, t: registered.append(sid))
        config = AgentConfig(agent_name="pa", execution_path="codex-cli", subscription_id="sub-k",
                             sandbox_host_claude_dir="/agents/pa/users/alice/.codex", execution_target="local")
        renews = await RemoteExecutionLayer._sign_in_renews(config, True)
        RemoteExecutionLayer._bind_subscription("sess-k", config, "codex-cli", True, renews=renews,
                                                local_file=True)
        assert registered == (["sess-k"] if target else [])
        registered.clear()
        RemoteExecutionLayer._restore_adopted_credentials("sess-k", "mach-1", "pa", "codex-cli")
        assert registered == (["sess-k"] if target else [])

    def test_agent_scope_uses_workspace_dir(self, monkeypatch):
        from core.remote.remote_execution import RemoteExecutionLayer
        from core.session import session_state
        from services.engines import subscription_pool, token_fanout
        from storage.billing import subscription_store

        calls = {}
        monkeypatch.setattr(subscription_pool, "restore_session_binding",
                            lambda sid: "sub-1")
        monkeypatch.setattr(subscription_store, "get_credential_data",
                            lambda sub_id: {"oauth_token": {"accessToken": "x"}})
        monkeypatch.setattr(session_state, "get_session_security", lambda sid: None)
        monkeypatch.setattr(token_fanout, "register_session_target",
                            lambda sid, target: calls.__setitem__("target", target))
        monkeypatch.setattr(subscription_pool, "fan_out_current_token",
                            lambda sub_id: None)

        RemoteExecutionLayer._restore_adopted_credentials("sess-b", "m", "pa", "claude-code-cli")
        assert calls["target"].dir_relative == "workspace/.claude"

    @pytest.mark.parametrize("local_file", [False, True])
    def test_a_session_in_its_own_home_is_targeted_there(self, monkeypatch, local_file):
        """Rebuilt from the folder the binding was made with, never by the
        formula: a session's home is its own."""
        import os

        import config as app_config
        from core.remote.remote_execution import RemoteExecutionLayer
        from core.session import session_state
        from services.engines import subscription_pool, token_fanout
        from storage.billing import subscription_store

        sid = "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0"
        root = os.path.realpath(app_config.get_agent_dir("pa"))
        calls = {}
        monkeypatch.setattr(subscription_pool, "restore_session_binding", lambda s: "sub-1")
        monkeypatch.setattr(subscription_pool, "bound_folder",
                            lambda s: f"{root}/users/alice/.claude/own/{sid}")
        monkeypatch.setattr(subscription_store, "get_credential_data",
                            lambda sub_id: {"oauth_token": {"accessToken": "x"}})
        monkeypatch.setattr(session_state, "get_session_security", lambda s: self._ctx("alice"))
        monkeypatch.setattr(token_fanout, "register_session_target",
                            lambda s, target: calls.__setitem__("target", target))
        monkeypatch.setattr(subscription_pool, "fan_out_current_token", lambda sub_id: None)

        RemoteExecutionLayer._restore_adopted_credentials(sid, "m", "pa", "claude-code-cli",
                                                          local_file=local_file)
        if local_file:
            assert calls["target"].host_dir == f"{root}/users/alice/.claude/own/{sid}"
        else:
            assert calls["target"].dir_relative == f"users/alice/.claude/own/{sid}"

    def test_api_key_subscription_skips_registration(self, monkeypatch):
        from core.remote.remote_execution import RemoteExecutionLayer
        from services.engines import subscription_pool, token_fanout
        from storage.billing import subscription_store

        calls = {}
        monkeypatch.setattr(subscription_pool, "restore_session_binding",
                            lambda sid: "sub-2")
        monkeypatch.setattr(subscription_store, "get_credential_data",
                            lambda sub_id: {"api_key": "k"})
        monkeypatch.setattr(token_fanout, "register_session_target",
                            lambda sid, target: calls.__setitem__("target", target))

        RemoteExecutionLayer._restore_adopted_credentials("sess-c", "m", "pa", "claude-code-cli")
        assert "target" not in calls

    def test_no_binding_is_quiet_noop(self, monkeypatch):
        from core.remote.remote_execution import RemoteExecutionLayer
        from services.engines import subscription_pool

        monkeypatch.setattr(subscription_pool, "restore_session_binding",
                            lambda sid: None)
        RemoteExecutionLayer._restore_adopted_credentials("sess-d", "m", "pa", "claude-code-cli")

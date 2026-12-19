"""Live sessions follow the account selection: the rebind itself and the selection endpoints
that trigger it."""

import json
import time
from unittest.mock import patch

import pytest

from services.engines import pool_rebind
from tests._pool_store import pool_store

# ---------------------------------------------------------------------------
# Selection-change rebinding — live sessions follow the account checkboxes
# ---------------------------------------------------------------------------


class TestSelectionRebind:
    """``rebind_delisted_sessions``: a session bound to a subscription that the
    owner benched (use_personal off), an admin pulled from the pool
    (contribute_platform off / disabled), or that was deleted, is re-homed onto
    the currently-selected account by rewriting its credential file in place —
    the fix for live/interactive sessions staying on a removed account until a
    proxy restart."""

    def _reset(self):
        from services.engines import subscription_pool as pool, token_fanout as tf
        pool._session_subscriptions.clear()
        pool._session_binding_ctx.clear()
        pool._session_token_expiry.clear()
        pool._issued_token_expiry.clear()
        pool._refresh_backoff.clear()
        pool._throttled_until.clear()
        tf._targets.clear()

    def setup_method(self):
        self._reset()

    def teardown_method(self):
        self._reset()

    def _row(self, sub_id, *, layer="claude-code-cli", auth_type="oauth",
             owner_sub="u1", provider="anthropic"):
        return {
            "id": sub_id,
            "layer": layer,
            "provider": provider,
            "auth_type": auth_type,
            "owner_sub": owner_sub,
            "is_primary": 0,
            "status": "active",
            "active_sessions": 0,
        }

    def _fresh_oauth_cred(self, token):
        expires = int((time.time() + 8 * 3600) * 1000)
        return {
            "oauth_token": {
                "accessToken": token,
                "refreshToken": "rt",
                "expiresAt": expires,
                "scopes": ["user:inference"],
                "subscriptionType": "max",
                "rateLimitTier": "",
            }
        }

    def _bind_claude_session(self, sid, sub_id, scope_sub, host_dir):
        from services.engines import subscription_pool as pool, token_fanout as tf
        pool.bind_session(sid, sub_id, layer="claude-code-cli", user_sub=scope_sub)
        tf.register_session_target(
            sid, tf.CredentialFileTarget(layer="claude-code-cli", host_dir=str(host_dir)))

    def test_bind_records_ctx_and_release_pops_it(self):
        from services.engines import subscription_pool as pool
        with pool_store() as store:
            pool.bind_session("s1", "A", layer="claude-code-cli", user_sub="u1")
            assert pool._session_binding_ctx["s1"] == ("claude-code-cli", "u1")
            pool.release_subscription("s1")
            assert "s1" not in pool._session_binding_ctx
            store.decrement_active_sessions.assert_called_once_with("A")

    def test_bind_without_ctx_is_not_tracked(self):
        from services.engines import subscription_pool as pool
        pool.bind_session("s1", "A")  # legacy signature — no acquisition ctx
        assert "s1" not in pool._session_binding_ctx
        # agent-scope is an EXPLICIT empty string, distinct from unstamped
        pool.bind_session("s2", "A", layer="claude-code-cli", user_sub="")
        assert pool._session_binding_ctx["s2"] == ("claude-code-cli", "")

    @pool_store()
    def test_selection_contains_truth_table(self, store):
        from services.engines.subscription_pool import _selection_contains
        own = self._row("A")
        pool_api = self._row("P", auth_type="api_key", owner_sub="admin-1")
        pool_oauth = self._row("Q", auth_type="oauth", owner_sub="admin-1")

        # personal row present → selected, regardless of platform auth
        store.list_personal.return_value = [own]
        assert _selection_contains("A", "claude-code-cli", "u1") is True

        # not personal + platform auth off → delisted even if pooled
        store.list_personal.return_value = []
        store.get_user_allow_platform_auth.return_value = False
        store.list_platform_pool.return_value = [pool_api]
        assert _selection_contains("P", "claude-code-cli", "u1") is False

        # borrowable API pool credential counts for user scope with auth on
        store.get_user_allow_platform_auth.return_value = True
        assert _selection_contains("P", "claude-code-cli", "u1") is True

        # an admin OAuth pool sub is NEVER part of a user-scope selection
        store.list_platform_pool.return_value = [pool_oauth]
        assert _selection_contains("Q", "claude-code-cli", "u1") is False
        # ... but IS part of the agent-scope selection
        assert _selection_contains("Q", "claude-code-cli", "") is True

    @pool_store()
    def test_rebind_moves_session_onto_new_personal_account(self, store, tmp_path):
        """The reported bug: bench account A, enable account B — the live
        session's credential file is rewritten with B's token, no restart."""
        from services.engines import subscription_pool as pool
        a = self._row("A")
        b = self._row("B")
        cred_b = self._fresh_oauth_cred("tok-b")
        store.list_personal.return_value = [b]          # A benched, B selected
        store.get_user_allow_platform_auth.return_value = False
        store.get_subscription.return_value = a         # old row still exists
        store.get_credential_data.return_value = cred_b

        self._bind_claude_session("s1", "A", "u1", tmp_path)
        moved = pool.rebind_delisted_sessions(reason="test")

        assert moved == 1
        assert pool.get_session_subscription("s1") == "B"
        written = json.loads((tmp_path / ".credentials.json").read_text())
        assert written["claudeAiOauth"]["accessToken"] == "tok-b"
        assert written["claudeAiOauth"]["refreshToken"] == ""  # pool = sole rotator
        assert pool._session_token_expiry["s1"] == cred_b["oauth_token"]["expiresAt"]
        # Counters: acquire's +1 cancelled, then per-session +B/-A on the ack.
        inc = [c.args[0] for c in store.increment_active_sessions.call_args_list]
        dec = [c.args[0] for c in store.decrement_active_sessions.call_args_list]
        assert inc.count("B") - dec.count("B") == 1
        assert dec.count("A") == 1

    @pool_store()
    def test_rebind_noop_while_subscription_still_selected(self, store, tmp_path):
        from services.engines import subscription_pool as pool
        store.list_personal.return_value = [self._row("A")]
        self._bind_claude_session("s1", "A", "u1", tmp_path)

        assert pool.rebind_delisted_sessions() == 0
        assert pool.get_session_subscription("s1") == "A"
        assert not (tmp_path / ".credentials.json").exists()
        store.increment_active_sessions.assert_not_called()

    @pool_store()
    def test_rebind_failsoft_without_replacement(self, store, tmp_path):
        """Account deleted before its successor was connected: the session
        keeps its current credentials (nothing to swap to) and the periodic
        pass retries until a replacement appears."""
        from services.engines import subscription_pool as pool
        store.list_personal.return_value = []
        store.get_user_allow_platform_auth.return_value = False
        store.get_subscription.return_value = None      # row deleted
        self._bind_claude_session("s1", "A", "u1", tmp_path)

        assert pool.rebind_delisted_sessions(reason="delete") == 0
        assert pool.get_session_subscription("s1") == "A"
        assert not (tmp_path / ".credentials.json").exists()

    @pool_store()
    def test_rebind_never_borrows_admin_oauth_for_user_scope(self, store, tmp_path):
        """ToS guarantee holds through rebinding: a user-scope session is left
        stuck rather than re-homed onto an admin OAuth pool subscription."""
        from services.engines import subscription_pool as pool
        admin_oauth = self._row("Q", auth_type="oauth", owner_sub="admin-1")
        store.list_personal.return_value = []
        store.get_user_allow_platform_auth.return_value = True
        store.list_platform_pool.return_value = [admin_oauth]
        store.get_subscription.return_value = self._row("A")
        self._bind_claude_session("s1", "A", "u1", tmp_path)

        assert pool.rebind_delisted_sessions() == 0
        assert pool.get_session_subscription("s1") == "A"
        assert not (tmp_path / ".credentials.json").exists()

    @pool_store()
    def test_rebind_agent_scope_follows_platform_pool(self, store, tmp_path):
        """Admin pulls account A out of the agent pool — agent-scope sessions
        re-home onto the remaining pool account (OAuth allowed at agent scope)."""
        from services.engines import subscription_pool as pool
        b = self._row("B", owner_sub="admin-1")
        store.list_platform_pool.return_value = [b]     # A no longer pooled
        store.get_subscription.return_value = self._row("A", owner_sub="admin-1")
        store.get_credential_data.return_value = self._fresh_oauth_cred("tok-pool")
        self._bind_claude_session("s1", "A", "", tmp_path)  # "" = agent scope

        assert pool.rebind_delisted_sessions() == 1
        assert pool.get_session_subscription("s1") == "B"
        written = json.loads((tmp_path / ".credentials.json").read_text())
        assert written["claudeAiOauth"]["accessToken"] == "tok-pool"

    @pool_store()
    def test_rebind_skips_sessions_without_credential_file(self, store):
        """Env-injected credentials (API key) are frozen at exec — nothing to
        rewrite; the session follows the new selection at its next spawn."""
        from services.engines import subscription_pool as pool
        store.list_personal.return_value = [self._row("B")]
        store.get_user_allow_platform_auth.return_value = False
        pool.bind_session("s1", "A", layer="claude-code-cli", user_sub="u1")
        # no register_session_target — API-key sessions never register

        assert pool.rebind_delisted_sessions() == 0
        assert pool.get_session_subscription("s1") == "A"
        store.increment_active_sessions.assert_not_called()

    @pool_store()
    def test_rebind_skips_unstamped_bindings(self, store, tmp_path):
        """No acquisition context recorded — never guess the scope (a wrong
        guess could re-home a user-scope session onto an admin OAuth sub)."""
        from services.engines import subscription_pool as pool, token_fanout as tf
        store.list_personal.return_value = []
        pool.bind_session("s1", "A")  # legacy bind, no ctx
        tf.register_session_target(
            "s1", tf.CredentialFileTarget(layer="claude-code-cli", host_dir=str(tmp_path)))

        assert pool.rebind_delisted_sessions() == 0
        assert pool.get_session_subscription("s1") == "A"
        store.list_personal.assert_not_called()

    @pool_store()
    def test_rebind_api_key_replacement_cannot_hot_swap(self, store, tmp_path):
        """The only replacement is an API key — env-frozen, undeliverable to a
        live OAuth-file session. Counters net zero, binding unchanged."""
        from services.engines import subscription_pool as pool
        b = self._row("B", auth_type="api_key")
        store.list_personal.return_value = [b]
        store.get_user_allow_platform_auth.return_value = False
        store.get_subscription.return_value = self._row("A")
        store.get_credential_data.return_value = {"api_key": "sk-b"}
        self._bind_claude_session("s1", "A", "u1", tmp_path)

        assert pool.rebind_delisted_sessions() == 0
        assert pool.get_session_subscription("s1") == "A"
        assert not (tmp_path / ".credentials.json").exists()
        inc = [c.args[0] for c in store.increment_active_sessions.call_args_list]
        dec = [c.args[0] for c in store.decrement_active_sessions.call_args_list]
        assert inc.count("B") == dec.count("B")  # acquire's seat fully undone
        assert dec.count("A") == 0

    @pool_store()
    def test_rebind_never_rewrites_a_live_codex_sessions_auth_json(self, store, tmp_path):
        """Codex refuses another account's ``auth.json`` under a live process at
        its next 401, so a delisted account's Codex session keeps its file and
        its binding until its next spawn."""
        from services.engines import subscription_pool as pool, token_fanout as tf
        b = self._row("B", layer="codex-cli", provider="openai")
        cred = self._fresh_oauth_cred("tok-codex")
        cred["codex_auth_blob"] = {
            "auth_mode": "chatgpt",
            "tokens": {"access_token": "old", "refresh_token": "rt",
                       "id_token": "idt", "account_id": "acc-1"},
        }
        store.list_personal.return_value = [b]
        store.get_user_allow_platform_auth.return_value = False
        store.get_subscription.return_value = self._row(
            "A", layer="codex-cli", provider="openai")
        store.get_credential_data.return_value = cred
        pool.bind_session("s1", "A", layer="codex-cli", user_sub="u1")
        tf.register_session_target(
            "s1", tf.CredentialFileTarget(layer="codex-cli", host_dir=str(tmp_path)))

        assert pool.rebind_delisted_sessions() == 0
        assert pool.get_session_subscription("s1") == "A"
        assert not (tmp_path / "auth.json").exists()

    @pool_store()
    def test_on_written_guard_ignores_released_sessions(self, store, tmp_path, monkeypatch):
        """A session that closes between the snapshot and the file write must
        not be re-inserted into the binding maps (that would leak a seat)."""
        from services.engines import subscription_pool as pool, token_fanout as tf
        store.list_personal.return_value = [self._row("B")]
        store.get_user_allow_platform_auth.return_value = False
        store.get_subscription.return_value = self._row("A")
        store.get_credential_data.return_value = self._fresh_oauth_cred("tok-b")
        self._bind_claude_session("s1", "A", "u1", tmp_path)

        def fake_fan_out(sids, *, layer, payload, on_written, **kw):
            with pool._session_maps_lock:  # session dies just before the write
                pool._session_subscriptions.pop("s1")
            for sid in sids:
                on_written(sid)

        monkeypatch.setattr(tf, "fan_out", fake_fan_out)
        assert pool.rebind_delisted_sessions() == 0
        assert pool.get_session_subscription("s1") is None
        dec = [c.args[0] for c in store.decrement_active_sessions.call_args_list]
        assert dec.count("A") == 0  # the swap's -A never ran for a dead session

    @pool_store()
    def test_rebind_groups_share_one_replacement(self, store, tmp_path):
        """Two sessions of the same scope re-home onto the SAME account (their
        scope-shared credential file must not flap between accounts)."""
        from services.engines import subscription_pool as pool
        store.list_personal.return_value = [self._row("B"), self._row("C")]
        store.get_user_allow_platform_auth.return_value = False
        store.get_subscription.return_value = self._row("A")
        store.get_credential_data.return_value = self._fresh_oauth_cred("tok")
        store.get_subscription_consumption.return_value = 0.0
        self._bind_claude_session("s1", "A", "u1", tmp_path / "d1")
        self._bind_claude_session("s2", "A", "u1", tmp_path / "d2")

        assert pool.rebind_delisted_sessions() == 2
        assert (pool.get_session_subscription("s1")
                == pool.get_session_subscription("s2"))

    def test_schedule_rebind_without_running_loop_is_noop(self):
        from services.engines import subscription_pool as pool
        pool.schedule_rebind("unit-test")  # no loop — must not raise

    def test_rebind_never_raises(self):
        from services.engines import subscription_pool as pool
        with patch.object(pool_rebind, "_rebind_delisted_sessions",
                          side_effect=RuntimeError("boom")):
            assert pool.rebind_delisted_sessions() == 0


# ---------------------------------------------------------------------------
# Selection-mutation endpoints trigger a live-session rebind
# ---------------------------------------------------------------------------


class TestSelectionRebindHooks:
    """Every endpoint that mutates the account selection schedules a rebind
    pass so live sessions follow the change without a proxy restart."""

    def _admin(self):
        from types import SimpleNamespace
        return SimpleNamespace(sub="u1", role="admin", is_admin=True)

    def _member(self):
        from types import SimpleNamespace
        return SimpleNamespace(sub="u1", role="member", is_admin=False)

    def _run(self, coro):
        import asyncio
        return asyncio.run(coro)

    def test_user_update_schedules_rebind(self):
        import api.admin.execution_layers as api_mod
        req = api_mod.UpdateSubscriptionRequest(use_personal=False)
        with patch.object(api_mod, "subscription_store") as store, \
             patch.object(api_mod, "subscription_pool") as pool_mock:
            store.get_subscription.return_value = {"id": "A", "owner_sub": "u1"}
            store.update_subscription.return_value = {"id": "A"}
            self._run(api_mod.user_update_subscription(
                "claude-code-cli", "A", req, user=self._member()))
            pool_mock.schedule_rebind.assert_called_once()

    def test_user_delete_schedules_rebind(self):
        import api.admin.execution_layers as api_mod
        with patch.object(api_mod, "subscription_store") as store, \
             patch.object(api_mod, "subscription_pool") as pool_mock:
            store.get_subscription.return_value = {"id": "A", "owner_sub": "u1"}
            self._run(api_mod.user_delete_subscription(
                "claude-code-cli", "A", user=self._member()))
            pool_mock.schedule_rebind.assert_called_once()

    def test_admin_update_schedules_rebind(self):
        import api.admin.execution_layers as api_mod
        req = api_mod.UpdateSubscriptionRequest(contribute_platform=False)
        with patch.object(api_mod, "subscription_store") as store, \
             patch.object(api_mod, "subscription_pool") as pool_mock:
            store.get_subscription.return_value = {"id": "A", "owner_sub": "u1"}
            store.update_subscription.return_value = {"id": "A"}
            self._run(api_mod.admin_update_subscription(
                "claude-code-cli", "A", req, user=self._admin()))
            pool_mock.schedule_rebind.assert_called_once()

    def test_admin_delete_schedules_rebind(self):
        import api.admin.execution_layers as api_mod
        with patch.object(api_mod, "subscription_store") as store, \
             patch.object(api_mod, "subscription_pool") as pool_mock:
            store.get_subscription.return_value = {
                "id": "A", "owner_sub": "u1", "active_sessions": 0,
            }
            store.delete_subscription.return_value = True
            pool_mock.reconcile_active_sessions.return_value = (0, 0)
            self._run(api_mod.admin_delete_subscription(
                "claude-code-cli", "A", user=self._admin()))
            pool_mock.schedule_rebind.assert_called_once()

    # --- the delete judges on LIVE sessions, not the stored counter (#3) ---

    def test_admin_delete_proceeds_past_a_stale_counter(self):
        import api.admin.execution_layers as api_mod
        with patch.object(api_mod, "subscription_store") as store, \
             patch.object(api_mod, "subscription_pool") as pool_mock:
            store.get_subscription.return_value = {
                "id": "A", "owner_sub": "u1", "active_sessions": 3,
            }
            store.delete_subscription.return_value = True
            pool_mock.reconcile_active_sessions.return_value = (3, 0)
            res = self._run(api_mod.admin_delete_subscription(
                "claude-code-cli", "A", user=self._admin()))
            assert res == {"deleted": True}
            pool_mock.reconcile_active_sessions.assert_called_once_with("A")
            store.delete_subscription.assert_called_once_with("A")

    def test_admin_delete_refuses_live_sessions_without_force(self):
        from fastapi import HTTPException

        import api.admin.execution_layers as api_mod
        with patch.object(api_mod, "subscription_store") as store, \
             patch.object(api_mod, "subscription_pool") as pool_mock:
            store.get_subscription.return_value = {
                "id": "A", "owner_sub": "u1", "active_sessions": 2,
            }
            pool_mock.reconcile_active_sessions.return_value = (2, 2)
            with pytest.raises(HTTPException) as exc:
                self._run(api_mod.admin_delete_subscription(
                    "claude-code-cli", "A", user=self._admin()))
            assert exc.value.status_code == 409
            assert "2 live session" in exc.value.detail
            assert "force=true" in exc.value.detail
            store.delete_subscription.assert_not_called()
            pool_mock.schedule_rebind.assert_not_called()

    def test_admin_delete_force_removes_and_rehomes(self):
        import api.admin.execution_layers as api_mod
        with patch.object(api_mod, "subscription_store") as store, \
             patch.object(api_mod, "subscription_pool") as pool_mock:
            store.get_subscription.return_value = {
                "id": "A", "owner_sub": "u1", "active_sessions": 2,
            }
            store.delete_subscription.return_value = True
            pool_mock.reconcile_active_sessions.return_value = (2, 2)
            res = self._run(api_mod.admin_delete_subscription(
                "claude-code-cli", "A", force=True, user=self._admin()))
            assert res == {"deleted": True}
            store.delete_subscription.assert_called_once_with("A")
            pool_mock.schedule_rebind.assert_called_once()

    def test_platform_auth_toggle_schedules_rebind(self):
        import api.admin.execution_layers as api_mod
        req = api_mod.SetPlatformAuthRequest(allowed=False)
        with patch.object(api_mod, "subscription_store"), \
             patch.object(api_mod, "subscription_pool") as pool_mock:
            self._run(api_mod.admin_set_platform_auth(
                "u2", req, user=self._admin()))
            pool_mock.schedule_rebind.assert_called_once()

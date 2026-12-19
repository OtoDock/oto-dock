"""Which account a session gets from the subscription pool.

Covers:
- the default execution layer for a creator
- pool acquisition priority (user > platform) and the blocked-message reason
- headroom routing and rate-limit failover
- the pool caps at the acquisition point
- local-only narrowing
"""

import json
import time
from unittest.mock import patch

import pytest

from services.engines.pool_moves import Cause
from tests._pool_store import pool_store

# ---------------------------------------------------------------------------
# Subscription Pool
# ---------------------------------------------------------------------------


class TestDefaultExecutionLayerForCreator:
    """Auto-default engine picked for a new/installed agent.

    Rule: first of (claude-code-cli, codex-cli) connected on BOTH the platform
    pool AND the creator's own account; never direct-llm; fall back to
    claude-code-cli.
    """

    @pool_store()
    def test_claude_when_both_connected(self, mock_store):
        from services.engines.subscription_pool import (
            default_execution_layer_for_creator,
        )
        # Platform + personal both have claude.
        mock_store.list_platform_pool.side_effect = lambda layer: [{"id": "p"}] if layer == "claude-code-cli" else []
        mock_store.list_personal.side_effect = lambda layer, sub: [{"id": "u"}] if layer == "claude-code-cli" else []
        assert default_execution_layer_for_creator("user-1") == "claude-code-cli"

    @pool_store()
    def test_claude_wins_when_both_engines_available(self, mock_store):
        from services.engines.subscription_pool import (
            default_execution_layer_for_creator,
        )
        # claude AND codex fully available → claude (first in priority order).
        mock_store.list_platform_pool.side_effect = lambda layer: [{"id": "p"}]
        mock_store.list_personal.side_effect = lambda layer, sub: [{"id": "u"}]
        assert default_execution_layer_for_creator("user-1") == "claude-code-cli"

    @pool_store()
    def test_codex_when_claude_missing_personal(self, mock_store):
        from services.engines.subscription_pool import (
            default_execution_layer_for_creator,
        )
        # Platform has both; user only has codex personally → claude fails the
        # BOTH test, codex passes.
        mock_store.list_platform_pool.side_effect = lambda layer: [{"id": "p"}]
        mock_store.list_personal.side_effect = lambda layer, sub: [{"id": "u"}] if layer == "codex-cli" else []
        assert default_execution_layer_for_creator("user-1") == "codex-cli"

    @pool_store()
    def test_codex_when_claude_missing_platform(self, mock_store):
        from services.engines.subscription_pool import (
            default_execution_layer_for_creator,
        )
        # User has both personally; platform only pools codex.
        mock_store.list_platform_pool.side_effect = lambda layer: [{"id": "p"}] if layer == "codex-cli" else []
        mock_store.list_personal.side_effect = lambda layer, sub: [{"id": "u"}]
        assert default_execution_layer_for_creator("user-1") == "codex-cli"

    @pool_store()
    def test_fallback_claude_when_nothing_connected(self, mock_store):
        from services.engines.subscription_pool import (
            default_execution_layer_for_creator,
        )
        mock_store.list_platform_pool.return_value = []
        mock_store.list_personal.return_value = []
        assert default_execution_layer_for_creator("user-1") == "claude-code-cli"

    @pool_store()
    def test_fallback_when_only_platform_connected(self, mock_store):
        from services.engines.subscription_pool import (
            default_execution_layer_for_creator,
        )
        # Platform has claude+codex but the creator has NO personal sub → BOTH
        # test fails for every candidate → fall back to claude (documented edge).
        mock_store.list_platform_pool.side_effect = lambda layer: [{"id": "p"}]
        mock_store.list_personal.side_effect = lambda layer, sub: []
        assert default_execution_layer_for_creator("user-1") == "claude-code-cli"

    @pool_store()
    def test_direct_llm_is_never_queried_or_returned(self, mock_store):
        from services.engines.subscription_pool import (
            default_execution_layer_for_creator,
        )
        # Even if direct-llm were "available" everywhere, it's not a candidate.
        mock_store.list_platform_pool.side_effect = lambda layer: [{"id": "p"}] if layer == "direct-llm" else []
        mock_store.list_personal.side_effect = lambda layer, sub: [{"id": "u"}] if layer == "direct-llm" else []
        result = default_execution_layer_for_creator("user-1")
        assert result == "claude-code-cli"  # fallback, not direct-llm
        # direct-llm is never even probed.
        probed_layers = {c.args[0] for c in mock_store.list_platform_pool.call_args_list}
        assert "direct-llm" not in probed_layers


class TestSubscriptionPool:
    """Tests for subscription_pool.acquire_subscription priority logic."""

    def _make_sub(self, **overrides):
        base = {
            "id": "sub-1",
            "layer": "claude-code-cli",
            "provider": "anthropic",
            "auth_type": "api_key",
            "owner_sub": "",
            "is_primary": 1,
            "status": "active",
            "active_sessions": 0,
        }
        base.update(overrides)
        return base

    @pool_store()
    def test_user_subscription_takes_priority(self, mock_store):
        from services.engines.subscription_pool import (
            _session_subscriptions,
            acquire_subscription,
        )
        _session_subscriptions.clear()

        user_sub = self._make_sub(id="user-sub", owner_sub="user-1")
        mock_store.list_personal.return_value = [user_sub]
        mock_store.list_platform_pool.return_value = []
        mock_store.get_credential_data.return_value = {"api_key": "sk-user"}

        handle = acquire_subscription("claude-code-cli", "user-1")
        assert handle is not None
        assert handle.subscription_id == "user-sub"
        assert handle.api_key == "sk-user"

    @pool_store()
    def test_platform_pool_when_no_user_sub(self, mock_store):
        from services.engines.subscription_pool import (
            _session_subscriptions,
            acquire_subscription,
        )
        _session_subscriptions.clear()

        # No personal subs; a borrowable (api_key) sub is in the platform pool.
        mock_store.list_personal.return_value = []
        mock_store.list_platform_pool.return_value = [self._make_sub(id="plat-1")]
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.get_credential_data.return_value = {"api_key": "sk-plat"}

        handle = acquire_subscription("claude-code-cli", "user-1")
        assert handle is not None
        assert handle.subscription_id == "plat-1"
        mock_store.increment_active_sessions.assert_called_once_with("plat-1")

    @pool_store()
    def test_platform_denied_when_user_disabled(self, mock_store):
        from services.engines.subscription_pool import (
            _session_subscriptions,
            acquire_subscription,
        )
        _session_subscriptions.clear()

        mock_store.list_personal.return_value = []
        mock_store.get_user_allow_platform_auth.return_value = False

        handle = acquire_subscription("claude-code-cli", "user-1")
        assert handle is None

    @pool_store()
    def test_none_when_no_active_subs(self, mock_store):
        from services.engines.subscription_pool import (
            _session_subscriptions,
            acquire_subscription,
        )
        _session_subscriptions.clear()

        # Personal empty; platform pool empty (disabled subs aren't returned by it).
        mock_store.list_personal.return_value = []
        mock_store.list_platform_pool.return_value = []
        mock_store.get_user_allow_platform_auth.return_value = True

        handle = acquire_subscription("claude-code-cli", "user-1")
        assert handle is None

    @pool_store()
    def test_user_cannot_borrow_admin_oauth(self, mock_store):
        """The core ToS guarantee: a user with no personal sub never receives an
        admin OAuth subscription from the pool (only borrowable API types)."""
        from services.engines.subscription_pool import (
            _session_subscriptions,
            acquire_subscription,
        )
        _session_subscriptions.clear()

        mock_store.list_personal.return_value = []
        # Pool holds ONLY an admin OAuth sub — not borrowable.
        mock_store.list_platform_pool.return_value = [
            self._make_sub(id="admin-oauth", auth_type="oauth", owner_sub="admin-1")
        ]
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.get_credential_data.return_value = {
            "oauth_token": {"accessToken": "tok", "expiresAt": 0}
        }

        handle = acquire_subscription("claude-code-cli", "user-1")
        assert handle is None
        mock_store.increment_active_sessions.assert_not_called()

    @pool_store()
    def test_agent_scope_may_use_oauth_pool(self, mock_store):
        """Agent-scope (user_sub None) uses the full pool, OAuth included."""
        from services.engines.subscription_pool import (
            _session_subscriptions,
            acquire_subscription,
        )
        _session_subscriptions.clear()

        future_ms = int((time.time() + 7200) * 1000)
        mock_store.list_platform_pool.return_value = [
            self._make_sub(id="admin-oauth", auth_type="oauth", owner_sub="admin-1")
        ]
        mock_store.get_credential_data.return_value = {
            "oauth_token": {"accessToken": "agent-tok", "expiresAt": future_ms}
        }

        handle = acquire_subscription("claude-code-cli", None)
        assert handle is not None
        assert handle.subscription_id == "admin-oauth"
        assert handle.oauth_access_token == "agent-tok"
        mock_store.list_personal.assert_not_called()

    @pool_store()
    def test_empty_user_sub_is_agent_scope(self, mock_store):
        """user_sub='' must be treated as agent-scope, never matching owner_sub='' infra."""
        from services.engines.subscription_pool import (
            _session_subscriptions,
            acquire_subscription,
        )
        _session_subscriptions.clear()

        mock_store.list_platform_pool.return_value = []
        handle = acquire_subscription("claude-code-cli", "")
        assert handle is None
        # personal lookup never runs for a blank sub (it's agent-scope)
        mock_store.list_personal.assert_not_called()

    def test_release_decrements(self):
        from services.engines.subscription_pool import (
            _session_subscriptions,
            bind_session,
            release_subscription,
        )
        _session_subscriptions.clear()

        with pool_store() as mock_store:
            bind_session("sess-1", "sub-1")
            assert _session_subscriptions["sess-1"] == "sub-1"

            release_subscription("sess-1")
            mock_store.decrement_active_sessions.assert_called_once_with("sub-1")
            assert "sess-1" not in _session_subscriptions

    def test_release_noop_for_unknown_session(self):
        from services.engines.subscription_pool import (
            _session_subscriptions,
            release_subscription,
        )
        _session_subscriptions.clear()

        with pool_store() as mock_store:
            release_subscription("unknown")
            mock_store.decrement_active_sessions.assert_not_called()


# ---------------------------------------------------------------------------
# Blocked-message reason classification
# ---------------------------------------------------------------------------


class TestUserScopeBlockReason:
    """The reason classification behind the 'no subscription' dashboard message
    (subscription_pool.user_scope_block_reason + NoSubscriptionError)."""

    @pool_store()
    def test_auth_off(self, mock_store):
        from services.engines.subscription_pool import user_scope_block_reason
        mock_store.list_personal.return_value = []  # no own sub in these scenarios
        mock_store.get_user_allow_platform_auth.return_value = False
        assert user_scope_block_reason("claude-code-cli", "u") == "auth_off"

    @pool_store()
    def test_no_pool(self, mock_store):
        from services.engines.subscription_pool import user_scope_block_reason
        mock_store.list_personal.return_value = []  # no own sub in these scenarios
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.list_platform_pool.return_value = []
        assert user_scope_block_reason("claude-code-cli", "u") == "no_pool"

    @pool_store()
    def test_admin_oauth_only(self, mock_store):
        from services.engines.subscription_pool import user_scope_block_reason
        mock_store.list_personal.return_value = []  # no own sub in these scenarios
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.list_platform_pool.return_value = [{"auth_type": "oauth"}]
        assert user_scope_block_reason("claude-code-cli", "u") == "admin_oauth_only"

    @pool_store()
    def test_borrowable_present_returns_none(self, mock_store):
        from services.engines.subscription_pool import user_scope_block_reason
        mock_store.list_personal.return_value = []  # no own sub in these scenarios
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.list_platform_pool.return_value = [{"auth_type": "api_key"}]
        assert user_scope_block_reason("claude-code-cli", "u") == "none"

    @pool_store()
    def test_own_expired_row_classifies_as_own_sub_expired(self, mock_store):
        """A dead own account must say "reconnect", never the generic
        connect-an-account copy (an expired row once reported
        admin_oauth_only)."""
        from services.engines.subscription_pool import user_scope_block_reason

        def _personal(layer, user_sub, provider=None, *, any_status=False):
            return [{"id": "s1", "status": "expired"}] if any_status else []

        mock_store.list_personal.side_effect = _personal
        assert user_scope_block_reason("claude-code-cli", "u") == "own_sub_expired"

    @pool_store()
    def test_disabled_only_row_does_not_say_reconnect(self, mock_store):
        """An admin-DISABLED row is not a dead grant — telling the user to
        reconnect would be false AND point at the revive-a-disabled-row hole."""
        from services.engines.subscription_pool import user_scope_block_reason

        def _personal(layer, user_sub, provider=None, *, any_status=False):
            return [{"id": "s1", "status": "disabled"}] if any_status else []

        mock_store.list_personal.side_effect = _personal
        mock_store.get_user_allow_platform_auth.return_value = False
        assert user_scope_block_reason("claude-code-cli", "u") == "auth_off"

    def test_error_carries_reason_and_friendly_message(self):
        from services.engines.subscription_pool import NoSubscriptionError
        for reason in ("auth_off", "admin_oauth_only", "no_pool", "none",
                       "own_sub_expired"):
            err = NoSubscriptionError(reason)
            assert err.reason == reason
            words = str(err)
            # One plain sentence: the dashboard shows it beside the connect
            # button, the task run and the meeting's card carry it as is.
            assert words.endswith(".") and words.count(".") == 1, words
            assert not set(words) & set(";→—"), words


# ---------------------------------------------------------------------------
# Headroom routing + rate-limit failover
# ---------------------------------------------------------------------------


class TestHeadroomRoutingAndFailover:
    def _sub(self, sid, **o):
        base = {"id": sid, "layer": "direct-llm", "provider": "anthropic",
                "auth_type": "api_key", "owner_sub": "", "is_primary": 0,
                "status": "active", "active_sessions": 0}
        base.update(o)
        return base

    @pool_store()
    def test_routes_to_least_consumed(self, mock_store):
        from services.engines import subscription_pool as sp
        sp._session_subscriptions.clear(); sp._throttled_until.clear()
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        # sub-a has consumed more this period → sub-b (least consumed) wins.
        mock_store.get_subscription_consumption.side_effect = (
            lambda sid, since: {"sub-a": 9.0, "sub-b": 1.0}[sid]
        )
        handle = sp.acquire_subscription("direct-llm", None, provider="anthropic")
        assert handle.subscription_id == "sub-b"

    @staticmethod
    def _tiered_consumption(by_sub: dict):
        """side_effect for the two-tier key: by_sub maps sid → (5h, 7d). The
        window is identified from the `since` bound itself (the short window's
        start is within the last day; the 7-day one isn't)."""
        from datetime import datetime, timedelta, timezone
        def _consumption(sid, since):
            is_short = (datetime.fromisoformat(since)
                        > datetime.now(timezone.utc) - timedelta(days=1))
            return by_sub[sid][0 if is_short else 1]
        return _consumption

    @pool_store()
    def test_recent_burn_outranks_weekly_total(self, mock_store):
        """The 5h window is the PRIMARY key: an account hammered in the last
        hours loses to one whose big spend is days old — its provider-side
        rolling window has real headroom again. (The single 7-day key kept
        routing to the recently-hammered account after everyone's
        reset.)"""
        from services.engines import subscription_pool as sp
        sp._session_subscriptions.clear(); sp._throttled_until.clear()
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        mock_store.get_subscription_consumption.side_effect = self._tiered_consumption(
            {"sub-a": (5.0, 10.0),   # busy right now, light week
             "sub-b": (0.5, 90.0)})  # heavy week, but idle for hours
        handle = sp.acquire_subscription("direct-llm", None, provider="anthropic")
        assert handle.subscription_id == "sub-b"

    @pool_store()
    def test_weekly_total_breaks_short_window_ties(self, mock_store):
        # Post-reset (or overnight) every account reads ~0 in the 5h window —
        # the 7-day tier then spreads by weekly-cap headroom.
        from services.engines import subscription_pool as sp
        sp._session_subscriptions.clear(); sp._throttled_until.clear()
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        mock_store.get_subscription_consumption.side_effect = self._tiered_consumption(
            {"sub-a": (0.0, 50.0), "sub-b": (0.0, 2.0)})
        handle = sp.acquire_subscription("direct-llm", None, provider="anthropic")
        assert handle.subscription_id == "sub-b"

    # -- Provider windows: drain the account that resets first ----------------

    _FAR_MS = 4_102_444_800_000  # 2100-01-01, never inside the refresh runway

    def _oauth(self, sid, **o):
        return self._sub(sid, layer="claude-code-cli", auth_type="oauth", **o)

    @staticmethod
    def _window_row(*, seven=10.0, seven_in_days=3.0, five=5.0, five_in_hours=2.0,
                    scoped=None, reached=""):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        return {
            "observed_at": now.isoformat(), "source": "poll",
            "five_hour_pct": five,
            "five_hour_resets_at": (now + timedelta(hours=five_in_hours)).isoformat(),
            "seven_day_pct": seven,
            "seven_day_resets_at": (now + timedelta(days=seven_in_days)).isoformat(),
            "data": {"scoped": scoped or [], "reached": reached, "plan": "max"},
        }

    def _two_oauth(self, mock_store, samples, *, cons=None):
        from services.engines import subscription_pool as sp
        sp._session_subscriptions.clear(); sp._throttled_until.clear()
        sp._session_scope_keys.clear(); sp._scope_recent.clear()
        mock_store.list_platform_pool.return_value = [self._oauth("sub-a"), self._oauth("sub-b")]
        mock_store.get_credential_data.return_value = {
            "oauth_token": {"accessToken": "tok", "expiresAt": self._FAR_MS}}
        mock_store.get_subscription_consumption.side_effect = (
            lambda sid, since: (cons or {"sub-a": 1.0, "sub-b": 1.0})[sid])
        mock_store.latest_window_samples.return_value = samples
        return sp

    @patch("services.engines.subscription_windows.is_enabled", return_value=True)
    @pool_store()
    def test_drains_the_account_that_resets_first(self, mock_store, _on):
        """Quota left in a window when it closes is lost: the account whose
        weekly window resets soonest is used first, even when it has consumed
        more so far."""
        sp = self._two_oauth(mock_store, {
            "sub-a": self._window_row(seven=10.0, seven_in_days=5.0),
            "sub-b": self._window_row(seven=60.0, seven_in_days=2.0),
        }, cons={"sub-a": 1.0, "sub-b": 9.0})
        handle = sp.acquire_subscription("claude-code-cli", None)
        assert handle.subscription_id == "sub-b"

    @patch("services.engines.subscription_windows.is_enabled", return_value=True)
    @pool_store()
    def test_exhausted_account_is_skipped(self, mock_store, _on):
        sp = self._two_oauth(mock_store, {
            "sub-a": self._window_row(seven=10.0, seven_in_days=5.0),
            "sub-b": self._window_row(five=95.0, seven=60.0, seven_in_days=2.0),
        })
        assert sp.acquire_subscription("claude-code-cli", None).subscription_id == "sub-a"
        # The vendor's reached flag counts the same way.
        mock_store.latest_window_samples.return_value["sub-b"] = self._window_row(
            seven=60.0, seven_in_days=2.0, reached="seven_day")
        assert sp.acquire_subscription("claude-code-cli", None).subscription_id == "sub-a"

    @patch("services.engines.subscription_windows.is_enabled", return_value=True)
    @pool_store()
    def test_scoped_window_only_blocks_its_family(self, mock_store, _on):
        from datetime import datetime, timedelta, timezone
        until = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        sp = self._two_oauth(mock_store, {
            "sub-a": self._window_row(seven=10.0, seven_in_days=5.0),
            "sub-b": self._window_row(seven=55.0, seven_in_days=2.0, reached="scoped:fable",
                                      scoped=[{"key": "fable", "label": "Fable", "pct": 100.0,
                                               "resets_at": until, "active": True}]),
        })
        assert sp.acquire_subscription("claude-code-cli", None,
                                       model="claude-fable-5-2").subscription_id == "sub-a"
        assert sp.acquire_subscription("claude-code-cli", None,
                                       model="claude-sonnet-5").subscription_id == "sub-b"
        assert sp.acquire_subscription("claude-code-cli", None).subscription_id == "sub-b"

    @patch("services.engines.subscription_windows.is_enabled", return_value=True)
    @pool_store()
    def test_all_exhausted_falls_back_to_the_one_that_frees_first(self, mock_store, _on):
        sp = self._two_oauth(mock_store, {
            "sub-a": self._window_row(five=95.0, five_in_hours=1.0, seven=10.0, seven_in_days=1.0),
            "sub-b": self._window_row(five=10.0, seven=99.0, seven_in_days=3.0),
        })
        # Neither has headroom; sub-a's session window frees in an hour,
        # sub-b's week in three days.
        assert sp.acquire_subscription("claude-code-cli", None).subscription_id == "sub-a"

    @patch("services.engines.subscription_windows.is_enabled", return_value=True)
    @pool_store()
    def test_sampled_subscription_beats_a_sample_less_key(self, mock_store, _on):
        """A subscription drains before a pay-per-token key, whatever the
        recorded cost says."""
        sp = self._two_oauth(mock_store, {
            "sub-b": self._window_row(seven=70.0, seven_in_days=2.0),
        }, cons={"sub-a": 0.0, "sub-b": 50.0})
        mock_store.list_platform_pool.return_value = [
            self._sub("sub-a", layer="claude-code-cli", auth_type="api_key"),
            self._oauth("sub-b"),
        ]
        mock_store.get_credential_data.side_effect = lambda sid: (
            {"api_key": "k"} if sid == "sub-a"
            else {"oauth_token": {"accessToken": "tok", "expiresAt": self._FAR_MS}})
        assert sp.acquire_subscription("claude-code-cli", None).subscription_id == "sub-b"

    @patch("services.engines.subscription_windows.is_enabled", return_value=False)
    @pool_store()
    def test_windows_off_keeps_the_least_consumed_key(self, mock_store, _off):
        sp = self._two_oauth(mock_store, {
            "sub-a": self._window_row(seven=10.0, seven_in_days=5.0),
            "sub-b": self._window_row(seven=60.0, seven_in_days=2.0),
        }, cons={"sub-a": 1.0, "sub-b": 9.0})
        assert sp.acquire_subscription("claude-code-cli", None).subscription_id == "sub-a"
        mock_store.latest_window_samples.assert_not_called()

    # -- A usage-limit ending rests the account until its window resets ------

    @staticmethod
    def _limit(window="five_hour", in_s=7200.0):
        from datetime import datetime, timedelta, timezone

        from core.events import turn_ending
        at = (datetime.now(timezone.utc) + timedelta(seconds=in_s)).isoformat()
        return turn_ending.TurnEnding(reason=turn_ending.LIMIT, resets_at=at, window=window)

    def _rested(self, mock_store):
        """Two OAuth accounts with no window samples (the rests act alone),
        sess-1 bound to sub-a."""
        sp = self._two_oauth(mock_store, {})
        sp._throttled_hard.clear(); sp._window_rests.clear(); sp._scoped_rests.clear()
        sp._unexplained.clear()
        sp.bind_session("sess-1", "sub-a", layer="claude-code-cli", user_sub="")
        return sp

    def _clear(self, sp):
        sp._session_subscriptions.clear(); sp._session_binding_ctx.clear()
        sp._throttled_until.clear(); sp._throttled_hard.clear()
        sp._window_rests.clear(); sp._scoped_rests.clear(); sp._unexplained.clear()

    @pool_store()
    def test_an_account_wide_limit_rests_until_its_reset(self, mock_store):
        sp = self._rested(mock_store)
        try:
            sp.rest_after_limit("sess-1", self._limit("five_hour", in_s=7200), "")
            assert abs(sp._throttled_until["sub-a"] - (time.time() + 7200)) < 5
            assert "sub-a" in sp._throttled_hard
            for model in ("claude-fable-5-2", "claude-sonnet-5", ""):
                assert sp.acquire_subscription(
                    "claude-code-cli", None, model=model).subscription_id == "sub-b"
        finally:
            self._clear(sp)

    @pool_store()
    def test_the_rest_is_bounded_by_the_windows_declared_length(self, mock_store):
        sp = self._rested(mock_store)
        try:
            sp.rest_after_limit("sess-1", self._limit("five_hour", in_s=30 * 86400), "")
            assert sp._throttled_until["sub-a"] <= time.time() + 5 * 3600 + 5
        finally:
            self._clear(sp)

    @pool_store()
    def test_a_limit_without_a_window_or_a_future_reset_keeps_the_cooldown(self, mock_store):
        from core.events import turn_ending
        sp = self._rested(mock_store)
        try:
            for ending in (self._limit("", in_s=7200), self._limit("five_hour", in_s=-60),
                           self._limit("an_unknown_window", in_s=7200),
                           turn_ending.TurnEnding(reason=turn_ending.LIMIT, window="five_hour")):
                sp._throttled_until.clear(); sp._throttled_hard.clear()
                sp.rest_after_limit("sess-1", ending, "")
                until = sp._throttled_until["sub-a"]
                assert abs(until - (time.time() + sp._THROTTLE_COOLDOWN_S)) < 5, ending
                assert "sub-a" in sp._throttled_hard and "sub-a" not in sp._window_rests
        finally:
            self._clear(sp)

    @pool_store()
    def test_a_model_scoped_limit_rests_only_that_scope(self, mock_store):
        sp = self._rested(mock_store)
        try:
            sp.rest_after_limit("sess-1", self._limit("scoped:fable", in_s=86400), "")
            assert "sub-a" not in sp._throttled_until
            assert sp.acquire_subscription(
                "claude-code-cli", None, model="claude-fable-5-2").subscription_id == "sub-b"
            mock_store.get_subscription_consumption.side_effect = (
                lambda sid, since: {"sub-a": 0.0, "sub-b": 9.0}[sid])
            assert sp.acquire_subscription(
                "claude-code-cli", None, model="claude-sonnet-5").subscription_id == "sub-a"
        finally:
            self._clear(sp)

    @pool_store()
    def test_every_account_resting_falls_back_to_the_one_that_frees_first(self, mock_store):
        sp = self._rested(mock_store)
        try:
            sp.bind_session("sess-2", "sub-b", layer="claude-code-cli", user_sub="")
            sp.rest_after_limit("sess-1", self._limit("seven_day", in_s=3 * 86400), "")
            sp.rest_after_limit("sess-2", self._limit("five_hour", in_s=3600), "")
            assert sp.acquire_subscription("claude-code-cli", None).subscription_id == "sub-b"
            # A single account still serves, so the person sees the vendor's
            # own limit message.
            mock_store.list_platform_pool.return_value = [self._oauth("sub-a")]
            assert sp.acquire_subscription("claude-code-cli", None).subscription_id == "sub-a"
        finally:
            self._clear(sp)

    @pool_store()
    def test_other_errors_keep_their_cooldowns_and_never_shorten_a_rest(self, mock_store):
        sp = self._rested(mock_store)
        try:
            sp.rest_after_limit("sess-1", None, "API Error: 529 Overloaded")
            assert sp._throttled_until["sub-a"] <= time.time() + sp._OVERLOAD_COOLDOWN_S
            assert "sub-a" not in sp._throttled_hard
            sp._throttled_until.clear()
            sp.rest_after_limit("sess-1", None, "Error 429: rate_limit_error")
            assert abs(sp._throttled_until["sub-a"] - (time.time() + sp._THROTTLE_COOLDOWN_S)) < 5
            sp._throttled_until.clear(); sp._throttled_hard.clear()
            # A headless turn that ended on the vendor's brief throttle (an error ending,
            # no limit): the short rest, never the class that moves the account's chats.
            from core.events import turn_ending
            brief = "API Error: Server is temporarily limiting requests (not your usage limit)"
            sp.rest_after_limit("sess-1", turn_ending.TurnEnding(reason=turn_ending.ERROR, detail=brief), brief)
            assert sp._throttled_until["sub-a"] <= time.time() + sp._OVERLOAD_COOLDOWN_S
            assert "sub-a" not in sp._throttled_hard
            sp._throttled_until.clear()
            sp.rest_after_limit("sess-1", None, "connection reset by peer")
            assert "sub-a" not in sp._throttled_until
            sp.rest_after_limit("sess-1", self._limit("seven_day", in_s=86400), "")
            sp.rest_after_limit("sess-1", None, "API Error: 529 Overloaded")
            sp.mark_subscription_throttled("sess-1")
            assert sp._throttled_until["sub-a"] > time.time() + 86000
            assert sp._window_rests["sub-a"][0] == "seven_day"
        finally:
            self._clear(sp)

    @pool_store()
    def test_a_fresh_reading_with_headroom_ends_the_rest_early(self, mock_store):
        from datetime import datetime, timedelta, timezone

        from core.execution_layer import Scoped, Window
        from services.engines import subscription_windows as sw
        sp = self._rested(mock_store)
        specs = sw.window_specs("claude-code-cli")
        now = datetime.now(timezone.utc)

        def reading(five, *, fable=None, ago_s=-1.0, reached=""):
            w = sw.Windows(specs=specs, observed_at=now - timedelta(seconds=ago_s),
                           reached=reached)
            w.windows["five_hour"] = Window(five, now + timedelta(hours=2))
            w.windows["seven_day"] = Window(20.0, now + timedelta(days=3))
            if fable is not None:
                w.scoped.append(Scoped("fable", "Fable", fable, now + timedelta(days=3)))
            return w
        try:
            sp.rest_after_limit("sess-1", self._limit("five_hour", in_s=7200), "")
            sp.rest_after_limit("sess-1", self._limit("scoped:fable", in_s=86400), "")
            # Still full, reached, or read before the limit landed: the rest holds.
            for w in (reading(100.0), reading(20.0, reached="five_hour"),
                      reading(20.0, ago_s=60.0)):
                sp.clear_rests_with_headroom("sub-a", w)
                assert sp._is_throttled("sub-a")
            sp.clear_rests_with_headroom("sub-a", reading(20.0))
            assert not sp._is_throttled("sub-a") and "sub-a" not in sp._throttled_hard
            assert ("sub-a", "fable") in sp._scoped_rests  # no reading of it yet
            sp.clear_rests_with_headroom("sub-a", reading(20.0, fable=99.0))
            assert ("sub-a", "fable") in sp._scoped_rests
            sp.clear_rests_with_headroom("sub-a", reading(20.0, fable=40.0))
            assert ("sub-a", "fable") not in sp._scoped_rests
            # A plain cooldown is no window's rest: a reading never ends it.
            sp.mark_subscription_throttled("sess-1")
            sp.clear_rests_with_headroom("sub-a", reading(20.0))
            assert sp._is_throttled("sub-a")
        finally:
            self._clear(sp)


# ---------------------------------------------------------------------------
# Pool caps at the acquisition chokepoint
# ---------------------------------------------------------------------------


class TestPoolCapEnforcement:
    """``acquire_subscription(enforce_caps=True)`` against the pool's
    subscription cap (services.billing.pool_caps): ``stop`` refuses BOTH
    scopes, ``continue`` drops the OAuth accounts and takes a key, nothing
    left raises the same, and the live-session re-homing passes
    ``enforce_caps=False``."""

    def _sub(self, sid, auth="oauth", owner="admin-1", **o):
        base = {"id": sid, "layer": "claude-code-cli", "provider": "anthropic",
                "auth_type": auth, "owner_sub": owner, "is_primary": 0,
                "status": "active", "active_sessions": 0}
        base.update(o)
        return base

    @staticmethod
    def _status(*, scope, allowed, on_reached="stop", hits=("week_pct",)):
        from services.billing.pool_caps import CapStatus
        s = CapStatus(scope=scope, target="u" if scope == "user" else "",
                      layer="claude-code-cli", configured=True, accounts=1,
                      on_reached=on_reached, allowed=allowed,
                      hits=[] if allowed else list(hits))
        s.caps["week_pct"], s.readings["week_pct"] = 50.0, 52.0
        return s

    @staticmethod
    def _reset(sp):
        sp._session_subscriptions.clear()
        sp._scope_recent.clear()
        sp._throttled_until.clear()

    def _creds(self, mock_store):
        future_ms = int((time.time() + 7200) * 1000)

        def _cred(sid):
            if sid.startswith("key"):
                return {"api_key": "sk-key"}
            return {"oauth_token": {"accessToken": "tok", "expiresAt": future_ms}}
        mock_store.get_credential_data.side_effect = _cred

    @pool_store()
    def test_stop_refuses_both_scopes_without_borrowing(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_personal.return_value = [self._sub("own", owner="u")]
        mock_store.list_platform_pool.return_value = [self._sub("key-1", "api_key")]
        mock_store.get_user_allow_platform_auth.return_value = True
        self._creds(mock_store)
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="user", allowed=False)):
            with pytest.raises(sp.NoSubscriptionError) as ei:
                sp.acquire_subscription("claude-code-cli", "u")
        assert ei.value.reason == "pool_cap"
        assert str(ei.value).startswith("Your Claude subscription cap is reached: the week is at 52%")
        assert "User Settings, Usage" in str(ei.value)
        mock_store.list_platform_pool.assert_not_called()
        mock_store.increment_active_sessions.assert_not_called()

        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="platform", allowed=False)) as ev:
            with pytest.raises(sp.NoSubscriptionError) as ei:
                sp.acquire_subscription("claude-code-cli", None)
        ev.assert_called_once_with("platform", "", "claude-code-cli")
        assert "The agent pool's Claude subscription cap is reached" in str(ei.value)
        assert "Admin, Usage" in str(ei.value)
        mock_store.increment_active_sessions.assert_not_called()

    @pool_store()
    def test_continue_drops_oauth_and_takes_a_key(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_personal.return_value = [
            self._sub("own", owner="u"), self._sub("key-own", "api_key", owner="u")]
        mock_store.list_platform_pool.return_value = [
            self._sub("pool-oauth"), self._sub("key-pool", "api_key")]
        self._creds(mock_store)
        cont = dict(allowed=False, on_reached="continue")
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="user", **cont)):
            h = sp.acquire_subscription("claude-code-cli", "u")
        assert h.subscription_id == "key-own" and h.auth_type == "api_key"
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="platform", **cont)):
            h = sp.acquire_subscription("claude-code-cli", None)
        assert h.subscription_id == "key-pool"

    @pool_store()
    def test_continue_borrows_when_the_user_owns_only_oauth(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_personal.return_value = [self._sub("own", owner="u")]
        mock_store.list_platform_pool.return_value = [self._sub("key-pool", "api_key")]
        mock_store.get_user_allow_platform_auth.return_value = True
        self._creds(mock_store)
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="user", allowed=False,
                                                    on_reached="continue")):
            h = sp.acquire_subscription("claude-code-cli", "u")
        assert h.subscription_id == "key-pool"

    @pool_store()
    def test_continue_with_nothing_left_names_the_missing_key(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_personal.return_value = [self._sub("own", owner="u")]
        mock_store.get_user_allow_platform_auth.return_value = False
        self._creds(mock_store)
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="user", allowed=False,
                                                    on_reached="continue")):
            with pytest.raises(sp.NoSubscriptionError) as ei:
                sp.acquire_subscription("claude-code-cli", "u")
        assert ei.value.reason == "pool_cap"
        assert "There is no API key to continue on" in str(ei.value)
        mock_store.list_platform_pool.return_value = [self._sub("pool-oauth")]
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="platform", allowed=False,
                                                    on_reached="continue")):
            with pytest.raises(sp.NoSubscriptionError) as ei:
                sp.acquire_subscription("claude-code-cli", None)
        assert "Setup, AI Engines" in str(ei.value)
        mock_store.increment_active_sessions.assert_not_called()

    @pool_store()
    def test_enforce_caps_false_and_a_failed_evaluation_spawn_as_before(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_platform_pool.return_value = [self._sub("pool-oauth")]
        self._creds(mock_store)
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="platform", allowed=False)) as ev:
            h = sp.acquire_subscription("claude-code-cli", None, enforce_caps=False)
        assert h.subscription_id == "pool-oauth"
        ev.assert_not_called()
        with patch.object(sp._pool_caps, "evaluate", side_effect=RuntimeError("db")):
            h = sp.acquire_subscription("claude-code-cli", None)
        assert h.subscription_id == "pool-oauth"

    @pool_store()
    def test_rehoming_never_evaluates_the_cap(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_platform_pool.return_value = [self._sub("pool-oauth")]
        mock_store.get_subscription.return_value = self._sub("old")
        self._creds(mock_store)
        replacements: dict = {}
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="platform", allowed=False)) as ev, \
             patch("services.engines.token_fanout.session_target", return_value=None):
            sp._move_scope_group("old", "claude-code-cli", "", ["s1"], cause=Cause.DELISTED,
                                 reason="", replacements=replacements, moved=[],
                                 stuck_log=lambda *_: None)
        ev.assert_not_called()

    @pool_store()
    def test_block_reason_reads_the_cap_first(self, mock_store):
        from services.engines import subscription_pool as sp
        mock_store.list_personal.return_value = [self._sub("own", owner="u")]
        mock_store.get_user_allow_platform_auth.return_value = False
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="user", allowed=False)):
            assert sp.user_scope_block_reason("claude-code-cli", "u") == "pool_cap"
        with patch.object(sp._pool_caps, "evaluate",
                          return_value=self._status(scope="user", allowed=True)):
            assert sp.user_scope_block_reason("claude-code-cli", "u") == "auth_off"

    @pool_store()
    def test_cap_continue_available(self, mock_store):
        from services.engines import subscription_pool as sp
        mock_store.list_personal.return_value = [self._sub("own", owner="u")]
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.list_platform_pool.return_value = [self._sub("pool-oauth")]
        assert not sp.cap_continue_available("claude-code-cli", "u")
        assert not sp.cap_continue_available("claude-code-cli", None)
        mock_store.list_platform_pool.return_value = [self._sub("key-pool", "api_key")]
        assert sp.cap_continue_available("claude-code-cli", "u")
        assert sp.cap_continue_available("claude-code-cli", None)
        mock_store.get_user_allow_platform_auth.return_value = False
        assert not sp.cap_continue_available("claude-code-cli", "u")
        mock_store.list_personal.return_value = [self._sub("key-own", "api_key", owner="u")]
        assert sp.cap_continue_available("claude-code-cli", "u")

    def test_pool_cap_error_message_default(self):
        from services.engines.subscription_pool import NoSubscriptionError
        err = NoSubscriptionError("pool_cap")
        assert err.reason == "pool_cap" and "Usage page" in str(err)
        assert str(NoSubscriptionError("pool_cap", "custom")) == "custom"


class TestLocalOnlyNarrowing:
    """``acquire_subscription(allowed_auth=...)``: the local-only rule's
    backstop. A subscription is refused on an engine the agent restricts to
    local models, a local server's row is taken, and nothing left raises
    ``local_only`` for BOTH scopes (an agent-scope spawn must never start on
    the credential file its scope dir still holds)."""

    def _sub(self, sid, auth="oauth", owner="u", provider="openai"):
        return {"id": sid, "layer": "codex-cli", "provider": provider,
                "auth_type": auth, "owner_sub": owner, "is_primary": 0,
                "status": "active", "active_sessions": 0}

    @staticmethod
    def _reset(sp):
        sp._session_subscriptions.clear()
        sp._scope_recent.clear()
        sp._throttled_until.clear()

    @pool_store()
    def test_a_subscription_is_refused_and_a_local_row_taken(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_personal.return_value = [self._sub("own-login")]
        mock_store.list_platform_pool.return_value = [self._sub("local-1", "local_endpoint", owner="admin-1", provider="ollama")]
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.get_credential_data.return_value = {"endpoint_url": "http://ollama:11434"}
        handle = sp.acquire_subscription("codex-cli", "u", allowed_auth=sp._LOCAL_AUTH_TYPES)
        assert handle is not None and handle.subscription_id == "local-1"
        assert handle.auth_type == "local_endpoint"

    @pool_store()
    def test_nothing_local_raises_for_both_scopes(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_personal.return_value = [self._sub("own-login")]
        mock_store.list_platform_pool.return_value = [self._sub("pool-key", "api_key", owner="admin-1")]
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.get_credential_data.return_value = {"api_key": "sk"}
        for sub in ("u", None):
            with pytest.raises(sp.NoSubscriptionError) as ei:
                sp.acquire_subscription("codex-cli", sub, allowed_auth=sp._LOCAL_AUTH_TYPES)
            assert ei.value.reason == "local_only"
            assert "only local models" in str(ei.value)
        # Without the narrowing the same rows serve both scopes.
        assert sp.acquire_subscription("codex-cli", "u") is not None

    @pool_store()
    def test_resolve_subscription_env_narrows_from_the_agent_row(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_personal.return_value = [self._sub("own-login")]
        mock_store.list_platform_pool.return_value = []
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.list_models.return_value = []
        mock_store.get_credential_data.return_value = {"oauth_token": {"accessToken": "tok", "expiresAt": int((time.time() + 7200) * 1000)}}
        agent = {"slug": "demo", "execution_path": "codex-cli", "execution_paths": "",
                 "local_only_engines": json.dumps(["codex-cli"])}
        with pytest.raises(sp.NoSubscriptionError) as ei:
            sp.resolve_subscription_env("codex-cli", "u", model="gpt-6.1-sol", agent_info=agent)
        assert ei.value.reason == "local_only"


def test_a_person_the_platform_does_not_know_borrows_nothing():
    """The Platform Auth switch lends the shared keys only to a person the
    platform knows who has it on: a name with no person behind it borrows
    nothing, whoever passed it."""
    from storage.billing import subscription_store
    assert subscription_store.get_user_allow_platform_auth("nobody-the-platform-knows") is False
    assert subscription_store.get_user_allow_platform_auth("user-viewer") is False
    subscription_store.set_user_allow_platform_auth("user-viewer", True)
    assert subscription_store.get_user_allow_platform_auth("user-viewer") is True

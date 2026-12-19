"""Which account a session stays on: scope-sticky selection and persisted bindings, the binding
restored after a restart, the seats of abandoned spawns with the live count, and a sticky
account that yields to exhaustion."""

import time
from unittest.mock import patch

import psycopg
import pytest

from services.engines import pool_acquire, pool_bindings
from tests._pool_store import pool_store

# ---------------------------------------------------------------------------
# Scope-sticky selection + persisted bindings
# ---------------------------------------------------------------------------


class TestScopeStickyAndPersistedBindings:
    def _sub(self, sid, **o):
        base = {"id": sid, "layer": "claude-code-cli", "provider": "anthropic",
                "auth_type": "api_key", "owner_sub": "", "is_primary": 0,
                "status": "active", "active_sessions": 0}
        base.update(o)
        return base

    @staticmethod
    def _pin(mock_store, sub):
        # Both reads of the persisted binding: the scope's latest inside the boot
        # grace window, the live rows after it (a worker older than ten minutes).
        mock_store.get_scope_binding.return_value = sub
        mock_store.list_scope_bindings.return_value = [{"session_id": "", "subscription_id": sub}]

    @staticmethod
    def _reset(sp):
        # Every map a candidate's eligibility reads: a test on another xdist
        # worker's schedule may have rested or throttled sub-a before this one.
        sp._session_subscriptions.clear()
        sp._session_binding_ctx.clear()
        sp._session_scope_keys.clear()
        sp._scope_recent.clear()
        sp._throttled_until.clear()
        sp._throttled_hard.clear()
        sp._window_rests.clear()
        sp._scoped_rests.clear()
        sp._auth_fail_streaks.clear()
        sp._refresh_backoff.clear()
        sp._scope_rebalance_last.clear()

    def test_credential_scope_key_shape(self):
        from services.engines import subscription_pool as sp
        assert sp.credential_scope_key("local", "/a/.claude") == "local:/a/.claude"
        assert sp.credential_scope_key("", "/a/.claude") == "local:/a/.claude"
        assert sp.credential_scope_key("m-1", "/a/.claude") == "m-1:/a/.claude"
        assert sp.credential_scope_key("local", "") == ""  # no domain, no sticky

    @pool_store()
    def test_sticky_reuses_live_scope_account_over_headroom(self, mock_store):
        """A scope with a LIVE session on sub-a must reuse sub-a even though
        sub-b has more headroom — two accounts alternating over one shared
        credential file is the last-write-wins / silent-401 hazard."""
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        # Headroom says sub-b; the live scope binding says sub-a.
        mock_store.get_subscription_consumption.side_effect = (
            lambda sid, since: {"sub-a": 9.0, "sub-b": 0.0}[sid]
        )
        sp.bind_session("sess-live", "sub-a", layer="claude-code-cli",
                        user_sub="", scope_key="local:/agents/dev/.claude")
        handle = sp.acquire_subscription(
            "claude-code-cli", None, sticky_scope="local:/agents/dev/.claude")
        assert handle.subscription_id == "sub-a"
        self._reset(sp)

    @pool_store()
    def test_sticky_ignored_when_pinned_sub_delisted(self, mock_store):
        # The pinned account is no longer a candidate (unticked/deleted): the
        # spawn falls through to the normal headroom pick — never a dead pin.
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_platform_pool.return_value = [self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        mock_store.get_subscription_consumption.side_effect = lambda sid, since: 0.0
        sp.bind_session("sess-live", "sub-gone", layer="claude-code-cli",
                        user_sub="", scope_key="local:/agents/dev/.claude")
        handle = sp.acquire_subscription(
            "claude-code-cli", None, sticky_scope="local:/agents/dev/.claude")
        assert handle.subscription_id == "sub-b"
        self._reset(sp)

    @pool_store()
    def test_sticky_covers_acquire_to_bind_race(self, mock_store):
        # Spawn A acquired but hasn't bound yet; spawn B in the same scope must
        # still land on A's account (the _scope_recent claim).
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        calls = {"n": 0}
        def _consumption(sid, since):
            # First acquisition (4 calls: 2 candidates × 2 windows) prefers
            # sub-b; if B re-ran headroom it would prefer sub-a — the sticky
            # claim must prevent that flip.
            calls["n"] += 1
            first = {"sub-a": 5.0, "sub-b": 0.0}
            second = {"sub-a": 0.0, "sub-b": 5.0}
            return (first if calls["n"] <= 4 else second)[sid]
        mock_store.get_subscription_consumption.side_effect = _consumption
        h1 = sp.acquire_subscription(
            "claude-code-cli", None, sticky_scope="local:/agents/dev/.claude")
        h2 = sp.acquire_subscription(
            "claude-code-cli", None, sticky_scope="local:/agents/dev/.claude")
        assert h1.subscription_id == h2.subscription_id == "sub-b"
        self._reset(sp)

    @pool_store()
    def test_sticky_from_persisted_binding_post_restart(self, mock_store):
        # Maps empty (proxy restarted) but the store still holds the scope's
        # binding: a surviving session may hold the file — reuse its account.
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        mock_store.get_subscription_consumption.side_effect = (
            lambda sid, since: {"sub-a": 9.0, "sub-b": 0.0}[sid]
        )
        self._pin(mock_store, "sub-a")
        handle = sp.acquire_subscription(
            "claude-code-cli", None, sticky_scope="local:/agents/dev/.claude")
        assert handle.subscription_id == "sub-a"
        self._reset(sp)

    @pool_store()
    def test_user_scope_sticky_never_returns_admin_oauth(self, mock_store):
        # The scope's pinned account is an admin OAuth sub (agent-scope session
        # bound it) — a USER-scope borrower must not get it via stickiness;
        # the borrowable filter still governs.
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_personal.return_value = []
        mock_store.get_user_allow_platform_auth.return_value = True
        mock_store.list_platform_pool.return_value = [
            self._sub("sub-oauth", auth_type="oauth"),
            self._sub("sub-key", auth_type="api_key"),
        ]
        mock_store.get_credential_data.return_value = {"api_key": "k", "access_token": "t"}
        mock_store.get_subscription_consumption.side_effect = lambda sid, since: 0.0
        self._pin(mock_store, "sub-oauth")
        handle = sp.acquire_subscription(
            "claude-code-cli", "user-1", sticky_scope="local:/agents/dev/.claude")
        assert handle.subscription_id == "sub-key"
        self._reset(sp)

    @pool_store()
    def test_sticky_reuses_throttled_account(self, mock_store):
        # The shared-file constraint dominates a resting account: sticky reuses
        # it (the provider's own error governs) instead of splitting the file.
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        mock_store.get_subscription_consumption.side_effect = lambda sid, since: 0.0
        sp.bind_session("sess-live", "sub-a", layer="claude-code-cli",
                        user_sub="", scope_key="local:/agents/dev/.claude")
        sp._throttled_until["sub-a"] = time.time() + 600
        handle = sp.acquire_subscription(
            "claude-code-cli", None, sticky_scope="local:/agents/dev/.claude")
        assert handle.subscription_id == "sub-a"
        self._reset(sp)

    @pool_store()
    def test_bind_persists_and_release_deletes(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        sp.bind_session("sess-p", "sub-x", layer="claude-code-cli",
                        user_sub="u-1", scope_key="local:/a/.claude")
        mock_store.upsert_session_binding.assert_called_once_with(
            "sess-p", "sub-x",
            layer="claude-code-cli", user_sub="u-1", scope_key="local:/a/.claude", model="",
        )
        assert sp._session_scope_keys["sess-p"] == "local:/a/.claude"
        sp.release_subscription("sess-p")
        mock_store.delete_session_binding.assert_called_with("sess-p")
        assert "sess-p" not in sp._session_scope_keys
        self._reset(sp)

    @pool_store()
    def test_get_session_subscription_reads_through_store(self, mock_store):
        # Post-restart usage attribution: the map is empty but the persisted
        # row still names the account (kills the source_key='default' leak).
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.get_session_binding.return_value = {
            "session_id": "sess-old", "subscription_id": "sub-z",
            "layer": "claude-code-cli", "user_sub": "", "scope_key": "k",
            "bound_at": "2026-07-10T00:00:00+00:00"}
        assert sp.get_session_subscription("sess-old") == "sub-z"
        mock_store.get_session_binding.return_value = None
        assert sp.get_session_subscription("sess-unknown") is None
        # Store failure → None, never an exception on the usage path.
        mock_store.get_session_binding.side_effect = psycopg.OperationalError("db down")
        assert sp.get_session_subscription("sess-err") is None
        self._reset(sp)

    @pool_store()
    def test_throttled_sub_skipped(self, mock_store):
        from services.engines import subscription_pool as sp
        sp._session_subscriptions.clear(); sp._throttled_until.clear()
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        mock_store.get_subscription_consumption.side_effect = lambda sid, since: 0.0
        sp._throttled_until["sub-a"] = time.time() + 600  # sub-a recently hit a limit
        handle = sp.acquire_subscription("direct-llm", None, provider="anthropic")
        assert handle.subscription_id == "sub-b"
        sp._throttled_until.clear()

    @pool_store()
    def test_mark_throttled_via_session(self, mock_store):
        from services.engines import subscription_pool as sp
        sp._session_subscriptions.clear(); sp._throttled_until.clear()
        sp.bind_session("sess-1", "sub-x")
        sp.mark_subscription_throttled("sess-1", cooldown_s=300)
        assert sp._is_throttled("sub-x") is True
        sp._throttled_until.clear()

    def test_looks_like_limit_error(self):
        from services.engines.subscription_pool import looks_like_limit_error
        assert looks_like_limit_error("Error 429: rate_limit_error")
        assert looks_like_limit_error("You have hit your usage limit")
        assert looks_like_limit_error("Overloaded")
        assert not looks_like_limit_error("connection reset by peer")
        assert not looks_like_limit_error("")

    @pool_store()
    def test_all_throttled_falls_back_not_blocked(self, mock_store):
        """When every eligible sub is resting, _select de-prioritises rather than
        hard-blocks — a single-account install still gets a handle over a transient
        529 (the provider's own retry then governs). Regression for the 529→15-min
        lockout that surfaced as a misleading 'no subscription'."""
        from services.engines import subscription_pool as sp
        sp._session_subscriptions.clear(); sp._throttled_until.clear()
        mock_store.list_platform_pool.return_value = [self._sub("sub-a")]
        mock_store.get_credential_data.return_value = {"api_key": "k"}
        mock_store.get_subscription_consumption.side_effect = lambda sid, since: 0.0
        sp._throttled_until["sub-a"] = time.time() + 600  # the only sub is resting
        handle = sp.acquire_subscription("direct-llm", None, provider="anthropic")
        assert handle is not None and handle.subscription_id == "sub-a"
        sp._throttled_until.clear()

    def test_throttle_cooldown_classifies_overload_vs_limit(self):
        """A transient 529 overload must get a SHORT cooldown, not the 15-min lockout
        a real rate/usage limit gets — so an immediate retry isn't blocked."""
        from services.engines import subscription_pool as sp
        assert sp.throttle_cooldown_for("API Error: 529 Overloaded") == sp._OVERLOAD_COOLDOWN_S
        assert sp._OVERLOAD_COOLDOWN_S <= 60 < sp._THROTTLE_COOLDOWN_S
        assert sp.throttle_cooldown_for("Error 429: rate_limit_error") == sp._THROTTLE_COOLDOWN_S
        assert sp.throttle_cooldown_for("You have hit your usage limit") == sp._THROTTLE_COOLDOWN_S
        # Claude Code's usage-credits wording of the limit notice (in the 2.1.281 binary
        # too).
        assert sp.throttle_cooldown_for("You're out of usage credits. Switch to another model") == sp._THROTTLE_COOLDOWN_S
        # The org's wording of the same notice (a Team or Enterprise login).
        assert sp.throttle_cooldown_for("Your org is out of usage · add funds to continue") == sp._THROTTLE_COOLDOWN_S
        assert sp.throttle_cooldown_for("connection reset by peer") is None
        assert sp.throttle_cooldown_for("") is None
        # The vendor's brief throttle, in Claude Code's own sentence: the provider is
        # busy, the account has room. Its words hold "usage limit" and it comes with
        # a 429; it is the short class all the same.
        brief = ("API Error: Server is temporarily limiting requests (not your usage limit) "
                 "\u00b7 429 this may be a temporary capacity issue.")
        assert sp.throttle_cooldown_for(brief) == sp._OVERLOAD_COOLDOWN_S

    def test_a_provider_outage_rests_the_account_ten_seconds(self):
        """The words that end a turn as the provider's outage rest its account the overload's brief nudge: one
        reader of the provider's words (``turn_ending.is_provider_down_text``)."""
        from core.events import turn_ending
        from services.engines import subscription_pool as sp
        for text in ("API Error: 503 Service Unavailable", "API Error: 500 Internal server error",
                     '{"type":"error","error":{"type":"overloaded_error","message":"Overloaded"}}',
                     "<title>Attention Required! | Cloudflare</title>"):
            assert turn_ending.is_provider_down_text(text)
            assert sp.throttle_cooldown_for(text) == sp._OUTAGE_COOLDOWN_S == sp._OVERLOAD_COOLDOWN_S
        with patch("services.engines.pool_rests._OUTAGE_COOLDOWN_S", None):
            assert sp.throttle_cooldown_for("API Error: 529 Overloaded") is None
            assert sp.throttle_cooldown_for("Error 429: rate_limit_error") == sp._THROTTLE_COOLDOWN_S

    def test_a_bare_number_is_no_outage(self):
        """A number alone is no status, and a sign-in that ended is no outage."""
        from services.engines import subscription_pool as sp
        assert sp.throttle_cooldown_for("line 529 of the log") is None
        assert sp.throttle_cooldown_for("API Error: 401 authentication_error, overloaded") is None

    @pool_store()
    def test_block_reason_throttled_when_own_sub_resting(self, mock_store):
        """A user who owns a resting sub is told to retry, not to 'connect an account'."""
        from services.engines import subscription_pool as sp
        sp._throttled_until.clear()
        mock_store.list_personal.return_value = [self._sub("sub-own")]
        sp._throttled_until["sub-own"] = time.time() + 60
        assert sp.user_scope_block_reason("claude-code-cli", "user-1") == "throttled"
        assert "try again" in sp.NoSubscriptionError("throttled").args[0].lower()
        sp._throttled_until.clear()


# ---------------------------------------------------------------------------
# Restore binding after proxy restart (Mode C re-adopt)
# ---------------------------------------------------------------------------


class TestRestoreSessionBinding:
    def _clear_maps(self):
        from services.engines import subscription_pool as sp
        with sp._session_maps_lock:
            sp._session_subscriptions.clear()
            sp._session_binding_ctx.clear()
            sp._session_scope_keys.clear()
            sp._session_token_expiry.clear()

    def test_restores_maps_and_seat_from_persisted_row(self, temp_db):
        from services.engines import subscription_pool as sp
        from storage.billing import subscription_store as store

        sub = store.add_subscription(
            "claude-code-cli", "anthropic", "oauth", owner_sub="u1",
            credential_data={"oauth_token": {"accessToken": "at"}},
        )
        sp.bind_session("sess-r1", sub["id"], layer="claude-code-cli",
                        user_sub="u1", scope_key="local:/x")
        # Simulate restart: in-memory maps die, counters reset.
        self._clear_maps()
        store.reset_active_sessions()

        restored = sp.restore_session_binding("sess-r1")
        assert restored == sub["id"]
        with sp._session_maps_lock:
            assert sp._session_subscriptions["sess-r1"] == sub["id"]
            assert sp._session_binding_ctx["sess-r1"] == ("claude-code-cli", "u1")
            assert sp._session_scope_keys["sess-r1"] == "local:/x"
        row = store.get_subscription(sub["id"])
        assert row["active_sessions"] == 1

    def test_idempotent_when_binding_live(self, temp_db):
        from services.engines import subscription_pool as sp
        from storage.billing import subscription_store as store

        sub = store.add_subscription(
            "claude-code-cli", "anthropic", "oauth", owner_sub="u1",
            credential_data={},
        )
        sp.bind_session("sess-r2", sub["id"])
        store.reset_active_sessions()
        # Binding already live in memory: no seat re-take, same id back.
        assert sp.restore_session_binding("sess-r2") == sub["id"]
        assert store.get_subscription(sub["id"])["active_sessions"] == 0
        self._clear_maps()

    def test_no_persisted_row_returns_none(self, temp_db):
        from services.engines import subscription_pool as sp
        self._clear_maps()
        assert sp.restore_session_binding("sess-never-bound") is None


# ---------------------------------------------------------------------------
# Seats of abandoned spawns + the honest live count (public issue #3)
# ---------------------------------------------------------------------------


class TestUnboundSeatAndLiveCount:
    """A seat acquired by resolve_subscription_env is only released by a
    later release_subscription when bind_session ran for that session id;
    every spawn abandoned in between must give it back itself."""

    def _reset(self, sp):
        with sp._session_maps_lock:
            sp._session_subscriptions.clear()
            sp._session_binding_ctx.clear()
            sp._session_scope_keys.clear()
            sp._session_token_expiry.clear()
            sp._scope_recent.clear()

    @pool_store()
    def test_unbound_seat_decrements_and_drops_claim(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        sp._scope_recent["mach:/a/.codex"] = ("sub-S", time.time())
        sp.release_unbound_seat("sub-S", "mach:/a/.codex")
        mock_store.decrement_active_sessions.assert_called_once_with("sub-S")
        assert "mach:/a/.codex" not in sp._scope_recent
        # Never touches bindings; an empty subscription is a no-op.
        mock_store.delete_session_binding.assert_not_called()
        sp.release_unbound_seat("", "mach:/a/.codex")
        mock_store.decrement_active_sessions.assert_called_once()
        self._reset(sp)

    @pool_store()
    def test_claim_of_another_subscription_is_kept(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        sp._scope_recent["mach:/a/.codex"] = ("sub-OTHER", time.time())
        sp.release_unbound_seat("sub-S", "mach:/a/.codex")
        mock_store.decrement_active_sessions.assert_called_once_with("sub-S")
        assert sp._scope_recent["mach:/a/.codex"][0] == "sub-OTHER"
        self._reset(sp)

    @pool_store()
    def test_stale_binding_under_the_id_is_released_too(self, mock_store):
        # The layers never fail after binding, so a binding already under an
        # abandoned spawn's id belongs to the dead session it was re-warming:
        # release_config_seat returns that seat AND the new one.
        from types import SimpleNamespace

        from core.config import config_builder
        from services.engines import subscription_pool as sp
        self._reset(sp)
        sp.bind_session("sess-b", "sub-OLD", layer="codex-cli", user_sub="",
                        scope_key="mach:/a/.codex")
        cfg = SimpleNamespace(subscription_id="sub-NEW", execution_target="mach",
                              sandbox_host_claude_dir="/a/.codex")
        config_builder.release_config_seat("sess-b", cfg)
        decs = [c.args[0] for c in mock_store.decrement_active_sessions.call_args_list]
        assert decs == ["sub-OLD", "sub-NEW"]
        mock_store.delete_session_binding.assert_called_once_with("sess-b")
        assert not sp.session_bound("sess-b")
        self._reset(sp)

    @pool_store()
    def test_keep_binding_returns_only_the_new_seat(self, mock_store):
        # A task round riding a warm session / a phone reconnect reusing its
        # pre-warmed session: the id is a LIVE session's — its binding stays.
        from types import SimpleNamespace

        from core.config import config_builder
        from services.engines import subscription_pool as sp
        self._reset(sp)
        sp.bind_session("sess-warm", "sub-S", layer="codex-cli", user_sub="",
                        scope_key="mach:/a/.codex")
        cfg = SimpleNamespace(subscription_id="sub-S", execution_target="mach",
                              sandbox_host_claude_dir="/a/.codex")
        config_builder.release_config_seat("sess-warm", cfg, keep_binding=True)
        mock_store.decrement_active_sessions.assert_called_once_with("sub-S")
        mock_store.delete_session_binding.assert_not_called()
        assert sp.session_bound("sess-warm")
        self._reset(sp)

    @pool_store()
    def test_boot_grace_counts_persisted_bindings(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        sp.bind_session("s1", "sub-S")
        mock_store.list_binding_session_ids.return_value = ["s1", "s-satellite"]
        with patch.object(pool_bindings, "within_boot_grace", return_value=True):
            assert sp.live_session_count("sub-S") == 2
        with patch.object(pool_bindings, "within_boot_grace", return_value=False):
            assert sp.live_session_count("sub-S") == 1
        self._reset(sp)

    @pool_store()
    def test_resolve_env_failure_after_acquire_returns_the_seat(self, mock_store):
        # A failure between the acquire and the returned env (here the
        # local-model catalog read) must not leave a seat nobody can release.
        from services.engines import subscription_pool as sp
        self._reset(sp)
        mock_store.list_platform_pool.return_value = [{
            "id": "sub-L", "layer": "codex-cli", "provider": "ollama",
            "auth_type": "local_endpoint", "active_sessions": 0, "status": "active",
        }]
        mock_store.get_credential_data.return_value = {"endpoint_url": "http://x:11434"}
        with patch("core.layers.codex.local_model_catalog.local_model_rows_json",
                   side_effect=RuntimeError("db down")), \
             patch("config.get_model_provider", return_value="ollama"):
            with pytest.raises(RuntimeError):
                sp.resolve_subscription_env("codex-cli", None, model="qwen-x",
                                            sticky_scope="local:/a/.codex")
        mock_store.increment_active_sessions.assert_called_once_with("sub-L")
        mock_store.decrement_active_sessions.assert_called_once_with("sub-L")
        assert "local:/a/.codex" not in sp._scope_recent
        self._reset(sp)

    @pool_store()
    def test_live_count_is_bindings_plus_fresh_claims(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        sp.bind_session("s1", "sub-S")
        sp.bind_session("s2", "sub-S")
        sp.bind_session("s3", "sub-T")
        sp._scope_recent["k1"] = ("sub-S", time.time())
        sp._scope_recent["k2"] = ("sub-S", time.time() - sp._SCOPE_RECENT_TTL_S - 1)
        assert sp.live_session_count("sub-S") == 3
        assert sp.live_session_count("sub-T") == 1
        assert sp.live_session_count("sub-none") == 0
        self._reset(sp)

    @pool_store()
    def test_reconcile_lowers_a_stale_counter_only(self, mock_store):
        from services.engines import subscription_pool as sp
        self._reset(sp)
        sp.bind_session("s1", "sub-S")
        mock_store.get_subscription.return_value = {"id": "sub-S", "active_sessions": 4}
        mock_store.lower_active_sessions.return_value = True
        assert sp.reconcile_active_sessions("sub-S") == (4, 1)
        mock_store.lower_active_sessions.assert_called_once_with("sub-S", 1)
        # Reads lower than live (a seat the map does not see) → untouched.
        mock_store.lower_active_sessions.reset_mock()
        mock_store.get_subscription.return_value = {"id": "sub-S", "active_sessions": 0}
        assert sp.reconcile_active_sessions("sub-S") == (0, 1)
        mock_store.lower_active_sessions.assert_not_called()
        self._reset(sp)

    def test_release_config_seat_uses_the_layers_scope_key(self):
        from types import SimpleNamespace

        from core.config import config_builder
        with patch.object(config_builder, "subscription_pool") as pool:
            pool.scope_key_for.side_effect = (
                lambda t, d, h="": f"{t}:{h or d}" if (h or d) else "")
            pool.session_bound.return_value = False
            cfg = SimpleNamespace(subscription_id="sub-S", execution_target="mach-1",
                                  sandbox_host_claude_dir="/a/.codex")
            config_builder.release_config_seat("sess-x", cfg)
            pool.release_unbound_seat.assert_called_once_with(
                "sub-S", "mach-1:/a/.codex")
            pool.release_subscription.assert_not_called()
            pool.release_unbound_seat.reset_mock()
            # A session with a home of its own gives back the seat its home took.
            config_builder.release_config_seat("sess-h", SimpleNamespace(
                subscription_id="sub-S", execution_target="mach-1",
                sandbox_host_claude_dir="/a/.claude", session_home="/a/.claude/own/s-0000001"))
            pool.release_unbound_seat.assert_called_once_with(
                "sub-S", "mach-1:/a/.claude/own/s-0000001")
            pool.release_unbound_seat.reset_mock()
            config_builder.release_config_seat(
                "sess-y", SimpleNamespace(subscription_id=""))
            pool.release_unbound_seat.assert_not_called()

    def test_prune_orphan_bindings(self, temp_db):
        from storage.billing import subscription_store as store
        live = store.add_subscription("codex-cli", "openai", "oauth", owner_sub="u1",
                                      credential_data={})
        store.upsert_session_binding("sess-live", live["id"], layer="codex-cli",
                                     user_sub="", scope_key="k")
        store.upsert_session_binding("sess-ghost", "vanished-sub", layer="codex-cli",
                                     user_sub="", scope_key="k")
        assert store.prune_orphan_session_bindings() == 1
        assert store.get_session_binding("sess-live") is not None
        assert store.get_session_binding("sess-ghost") is None
        assert store.prune_orphan_session_bindings() == 0

    def test_lower_active_sessions_never_raises(self, temp_db):
        from storage.billing import subscription_store as store
        sub = store.add_subscription("codex-cli", "openai", "oauth", owner_sub="u1",
                                     credential_data={})
        for _ in range(3):
            store.increment_active_sessions(sub["id"])
        assert store.lower_active_sessions(sub["id"], 1) is True
        assert store.get_subscription(sub["id"])["active_sessions"] == 1
        assert store.lower_active_sessions(sub["id"], 2) is False
        assert store.get_subscription(sub["id"])["active_sessions"] == 1


class TestStickyYieldsToExhaustion:
    """A scope pin the vendor will refuse is no pin: when another candidate
    can serve the spawn's model the spawn goes there and a rebalance pass
    is scheduled; when every candidate is out of window the pin holds."""

    def _sub(self, sid):
        return {"id": sid, "layer": "claude-code-cli", "provider": "anthropic",
                "auth_type": "oauth", "owner_sub": "", "is_primary": 0,
                "status": "active", "active_sessions": 0}

    @staticmethod
    def _row(**o):
        from datetime import datetime, timedelta, timezone
        now = datetime.now(timezone.utc)
        row = {"observed_at": now.isoformat(), "source": "poll",
               "five_hour_pct": 5.0, "five_hour_resets_at": (now + timedelta(hours=2)).isoformat(),
               "seven_day_pct": 10.0, "seven_day_resets_at": (now + timedelta(days=3)).isoformat(),
               "data": {"scoped": [], "reached": "", "plan": "max"}}
        row.update(o)
        return row

    def _pool(self, mock_store, rows):
        from services.engines import subscription_pool as sp
        sp._session_subscriptions.clear(); sp._session_binding_ctx.clear()
        sp._session_scope_keys.clear(); sp._scope_recent.clear(); sp._throttled_until.clear()
        mock_store.list_platform_pool.return_value = [self._sub("sub-a"), self._sub("sub-b")]
        mock_store.get_credential_data.return_value = {
            "oauth_token": {"accessToken": "tok", "expiresAt": int((time.time() + 7200) * 1000)}}
        mock_store.get_subscription_consumption.side_effect = lambda sid, since: 0.0
        mock_store.latest_window_samples.side_effect = lambda ids: {
            sid: rows[sid] for sid in ids if sid in rows}
        sp.bind_session("sess-live", "sub-a", layer="claude-code-cli",
                        user_sub="", scope_key="local:/agents/dev/.claude")
        return sp

    @patch("services.engines.subscription_windows.is_enabled", return_value=True)
    @pool_store()
    def test_exhausted_pin_yields_when_another_account_can_serve(self, mock_store, _on):
        sp = self._pool(mock_store, {"sub-a": self._row(five_hour_pct=97.0), "sub-b": self._row()})
        with patch.object(pool_acquire, "schedule_rebalance") as reb:
            h = sp.acquire_subscription("claude-code-cli", None, model="claude-fable-5-2",
                                        sticky_scope="local:/agents/dev/.claude")
        assert h.subscription_id == "sub-b"
        reb.assert_called_once_with("sticky account exhausted")
        assert sp._scope_recent["local:/agents/dev/.claude"][0] == "sub-b"

    @patch("services.engines.subscription_windows.is_enabled", return_value=False)
    @pool_store()
    def test_a_pin_resting_for_the_model_yields(self, mock_store, _off):
        sp = self._pool(mock_store, {})
        sp._scoped_rests.clear()
        sp._scoped_rests[("sub-a", "fable")] = (time.time() + 86400, time.time())
        try:
            with patch.object(pool_acquire, "schedule_rebalance") as reb:
                h = sp.acquire_subscription("claude-code-cli", None, model="claude-fable-5-2",
                                            sticky_scope="local:/agents/dev/.claude")
            assert h.subscription_id == "sub-b"
            reb.assert_called_once_with("sticky account exhausted")
            sp._scope_recent.clear()
            h = sp.acquire_subscription("claude-code-cli", None, model="claude-sonnet-5",
                                        sticky_scope="local:/agents/dev/.claude")
            assert h.subscription_id == "sub-a"
        finally:
            sp._scoped_rests.clear()

    @patch("services.engines.subscription_windows.is_enabled", return_value=True)
    @pool_store()
    def test_pin_holds_when_every_account_is_out_for_the_model(self, mock_store, _on):
        fable_full = {"scoped": [{"key": "fable", "label": "Fable", "pct": 100.0,
                                  "resets_at": "2099-01-01T00:00:00+00:00", "active": True}],
                      "reached": "scoped:fable", "plan": "max"}
        sp = self._pool(mock_store, {"sub-a": self._row(five_hour_pct=97.0),
                                     "sub-b": self._row(data=fable_full)})
        with patch.object(pool_acquire, "schedule_rebalance") as reb:
            h = sp.acquire_subscription("claude-code-cli", None, model="claude-fable-5-2",
                                        sticky_scope="local:/agents/dev/.claude")
        assert h.subscription_id == "sub-a"
        reb.assert_not_called()
        # A Sonnet spawn in the same scope has somewhere to go.
        with patch.object(pool_acquire, "schedule_rebalance") as reb:
            h = sp.acquire_subscription("claude-code-cli", None, model="claude-sonnet-5",
                                        sticky_scope="local:/agents/dev/.claude")
        assert h.subscription_id == "sub-b"
        reb.assert_called_once()
        sp._session_subscriptions.clear(); sp._session_binding_ctx.clear()
        sp._session_scope_keys.clear(); sp._scope_recent.clear()

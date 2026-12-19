"""The engines' OAuth sign-in and a token's life: PKCE and the auth URL, the code exchange,
an access token's refresh, the OAuth state and the env vars a session gets."""

import base64
import hashlib
import json
import time
from unittest.mock import MagicMock, patch

import pytest

from tests._pool_store import pool_store

# ---------------------------------------------------------------------------
# PKCE & Auth URL
# ---------------------------------------------------------------------------


class TestPKCE:
    def test_generate_pkce_returns_tuple(self):
        from core.layers.cli.oauth import generate_pkce

        verifier, challenge = generate_pkce()
        assert isinstance(verifier, str)
        assert isinstance(challenge, str)

    def test_verifier_length(self):
        from core.layers.cli.oauth import generate_pkce

        verifier, _ = generate_pkce()
        # 32 bytes base64url-encoded = 43 chars (no padding)
        assert len(verifier) == 43

    def test_challenge_is_s256_of_verifier(self):
        from core.layers.cli.oauth import generate_pkce

        verifier, challenge = generate_pkce()
        expected_hash = hashlib.sha256(verifier.encode()).digest()
        expected = base64.urlsafe_b64encode(expected_hash).rstrip(b"=").decode()
        assert challenge == expected

    def test_unique_per_call(self):
        from core.layers.cli.oauth import generate_pkce

        v1, c1 = generate_pkce()
        v2, c2 = generate_pkce()
        assert v1 != v2
        assert c1 != c2

    def test_build_auth_url_contains_required_params(self):
        from core.layers.cli.oauth import CLIENT_ID, build_auth_url

        url = build_auth_url("test-challenge", "test-state")
        assert "platform.claude.com/oauth/authorize" in url
        assert "response_type=code" in url
        assert f"client_id={CLIENT_ID}" in url
        assert "code_challenge=test-challenge" in url
        assert "code_challenge_method=S256" in url
        assert "state=test-state" in url

    def test_build_auth_url_encodes_redirect_uri(self):
        from core.layers.cli.oauth import build_auth_url

        url = build_auth_url("c", "s")
        # redirect_uri should be URL-encoded
        assert "redirect_uri=https%3A%2F%2F" in url

    def test_build_auth_url_encodes_scopes(self):
        from core.layers.cli.oauth import build_auth_url

        url = build_auth_url("c", "s")
        # Scopes should be encoded (spaces as +)
        assert "scope=org%3Acreate_api_key" in url


# ---------------------------------------------------------------------------
# Token exchange (mocked)
# ---------------------------------------------------------------------------


class TestTokenExchange:
    def test_exchange_success(self):
        from core.layers.cli.oauth import exchange_code

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "sk-ant-oat01-test",
            "refresh_token": "sk-ant-ort01-test",
            "expires_in": 28800,
            "scope": "user:inference user:profile",
            "subscriptionType": "max",
            "rateLimitTier": "default_claude_max_5x",
        }

        with patch("httpx.post", return_value=mock_resp):
            result = exchange_code("auth-code", "verifier")
            assert result["access_token"] == "sk-ant-oat01-test"
            assert result["refresh_token"] == "sk-ant-ort01-test"
            assert result["subscriptionType"] == "max"

    def test_exchange_failure_raises(self):
        from core.layers.cli.oauth import exchange_code

        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.text = '{"error":{"type":"invalid_grant","message":"Code expired"}}'
        mock_resp.json.return_value = {"error": {"type": "invalid_grant", "message": "Code expired"}}

        with patch("httpx.post", return_value=mock_resp):
            with pytest.raises(ValueError, match="Code expired"):
                exchange_code("bad-code", "verifier")

    def test_exchange_sends_correct_headers(self):
        from core.layers.cli.oauth import exchange_code

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "t"}
        mock_resp.request = MagicMock()
        mock_resp.request.headers = {"content-type": "application/json"}

        with patch("httpx.post", return_value=mock_resp) as mock_post:
            exchange_code("code", "verifier")
            call_kwargs = mock_post.call_args
            headers = call_kwargs.kwargs.get("headers") or call_kwargs[1].get("headers", {})
            assert headers["Content-Type"] == "application/json"

    def test_exchange_sends_json_body(self):
        from core.layers.cli.oauth import exchange_code

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"access_token": "t"}
        mock_resp.request = MagicMock()
        mock_resp.request.headers = {"content-type": "application/json"}

        with patch("httpx.post", return_value=mock_resp) as mock_post:
            exchange_code("code", "verifier", state="test-state")
            call_kwargs = mock_post.call_args
            # httpx uses content= for pre-serialized body
            content = call_kwargs.kwargs.get("content")
            assert content is not None
            body = json.loads(content)
            assert body["grant_type"] == "authorization_code"
            assert body["state"] == "test-state"


# ---------------------------------------------------------------------------
# OAuth access token extraction + refresh
# ---------------------------------------------------------------------------


class TestTokenRefresh:
    @pool_store()
    def test_handle_extracts_access_token_from_oauth(self, mock_store):
        from services.engines.subscription_pool import _build_handle

        future_ms = int((time.time() + 28700) * 1000)  # fresh — above the spawn runway
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-valid",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": future_ms,
            }
        }

        sub = {
            "id": "s1", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = _build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-valid"
        assert handle.api_key is None

    @pool_store()
    def test_handle_extracts_api_key(self, mock_store):
        from services.engines.subscription_pool import _build_handle

        mock_store.get_credential_data.return_value = {"api_key": "sk-ant-api-test"}

        sub = {
            "id": "s1", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "api_key", "owner_type": "platform",
        }
        handle = _build_handle(sub)
        assert handle.api_key == "sk-ant-api-test"
        assert handle.oauth_access_token is None

    @patch("httpx.post")
    @pool_store()
    def test_refresh_called_when_token_expired(self, mock_store, mock_post):
        from services.engines.subscription_pool import _build_handle

        past_ms = int((time.time() - 3600) * 1000)  # 1 hour ago
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-expired",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": past_ms,
            }
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "sk-ant-oat01-new",
            "refresh_token": "sk-ant-ort01-new",
            "expires_in": 28800,
        }
        mock_post.return_value = mock_resp

        sub = {
            "id": "s1", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = _build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-new"
        mock_store.update_credential_data.assert_called_once()

    @patch("httpx.post")
    @pool_store()
    def test_refresh_within_5min_buffer(self, mock_store, mock_post):
        from services.engines.subscription_pool import _build_handle

        # Expires in 4 minutes (within 5-min buffer)
        soon_ms = int((time.time() + 240) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-expiring",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": soon_ms,
            }
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "sk-ant-oat01-refreshed",
            "refresh_token": "sk-ant-ort01-refreshed",
            "expires_in": 28800,
        }
        mock_post.return_value = mock_resp

        sub = {
            "id": "s1", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = _build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-refreshed"

    @pool_store()
    def test_no_refresh_when_token_has_full_runway(self, mock_store):
        from services.engines.subscription_pool import _build_handle

        future_ms = int((time.time() + 28700) * 1000)  # above the spawn runway
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-valid",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": future_ms,
            }
        }

        sub = {
            "id": "s1", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = _build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-valid"
        mock_store.update_credential_data.assert_not_called()

    @patch("httpx.post")
    @pool_store()
    def test_spawn_runway_refresh_hours_before_expiry(self, mock_store, mock_post):
        """A token with 2h left is still refreshed at acquire — sessions freeze
        the env token at spawn, so every acquire must hand out full runway."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        soon_ms = int((time.time() + 7200) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-2h-left",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": soon_ms,
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "sk-ant-oat01-runway",
            "refresh_token": "sk-ant-ort01-runway",
            "expires_in": 28800,
        }
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-runway", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-runway"
        mock_store.update_credential_data.assert_called_once()

    @patch("httpx.post")
    @pool_store()
    def test_refresh_failure_falls_back_to_valid_stored_token(self, mock_store, mock_post):
        """A proactive-refresh failure must not waste a token with hours of
        life left — the stored token is returned and the sub is NOT expired."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        soon_ms = int((time.time() + 7200) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-2h-left",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": soon_ms,
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-fallback", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-2h-left"
        mock_store.update_credential_data.assert_not_called()
        mock_store.update_subscription.assert_not_called()
        assert sp._refresh_backoff["s-fallback"][1] == 1
        sp._refresh_backoff.clear()

    @patch("httpx.post")
    @pool_store()
    def test_refresh_failure_near_expiry_yields_no_token(self, mock_store, mock_post):
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        past_ms = int((time.time() - 60) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-dead",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": past_ms,
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 500
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-dead", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token is None
        sp._refresh_backoff.clear()

    @patch("httpx.post")
    @pool_store()
    def test_invalid_grant_expires_immediately(self, mock_store, mock_post):
        """A provider-confirmed dead grant (400 invalid_grant) expires the row
        on the FIRST failure — no counter, no hours of silent retries — while
        the still-valid stored token keeps serving."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        soon_ms = int((time.time() + 7200) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-2h-left",
                "refreshToken": "sk-ant-ort01-dead",
                "expiresAt": soon_ms,
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.json.return_value = {"error": "invalid_grant"}
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-grantdead", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-2h-left"
        mock_store.update_subscription.assert_called_once_with(
            "s-grantdead", status="expired",
        )
        assert "s-grantdead" not in sp._refresh_backoff

    @patch("httpx.post")
    @pool_store()
    def test_non_grant_400_stays_transient(self, mock_store, mock_post):
        """A 400 that is NOT invalid_grant (e.g. our own invalid_scope request
        bug) must never expire the row — a blanket status-code rule would
        mass-expire every healthy account over one request fault."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        soon_ms = int((time.time() + 7200) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-2h-left",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": soon_ms,
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.json.return_value = {"error": "invalid_scope"}
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-scopebug", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-2h-left"
        mock_store.update_subscription.assert_not_called()
        assert sp._refresh_backoff["s-scopebug"][1] == 1
        sp._refresh_backoff.clear()

    @patch("httpx.post")
    @pool_store()
    def test_non_json_401_stays_transient(self, mock_store, mock_post):
        """A WAF/challenge page (non-JSON body) can never be a terminal
        verdict — the classifier must survive resp.json() raising."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        soon_ms = int((time.time() + 7200) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-2h-left",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": soon_ms,
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.json.side_effect = ValueError("not json")
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-waf", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-2h-left"
        mock_store.update_subscription.assert_not_called()
        assert sp._refresh_backoff["s-waf"][1] == 1
        sp._refresh_backoff.clear()

    @patch("httpx.post")
    @pool_store()
    def test_refresh_429_sets_selection_cooldown(self, mock_store, mock_post):
        """A token-endpoint 429 steers new selections away briefly (transient
        cooldown) — and never expires the row."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        sp._throttled_until.pop("s-ratelimited", None)
        soon_ms = int((time.time() + 7200) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-2h-left",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": soon_ms,
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_resp.json.return_value = {"error": "rate_limited"}
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-ratelimited", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-2h-left"
        mock_store.update_subscription.assert_not_called()
        assert sp._throttled_until.get("s-ratelimited", 0) > time.time()
        assert "s-ratelimited" not in sp._throttled_hard
        sp._refresh_backoff.clear()
        sp._throttled_until.pop("s-ratelimited", None)

    @patch("httpx.post")
    @pool_store()
    def test_failure_discarded_when_credential_replaced_mid_attempt(self, mock_store, mock_post):
        """A reconnect landing while a refresh of the OLD token is in flight
        must not inherit the dead token's verdict — the failure is discarded
        and the fresh credential served."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        soon_ms = int((time.time() + 7200) * 1000)
        fresh_ms = int((time.time() + 8 * 3600) * 1000)
        old_blob = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-old",
                "refreshToken": "sk-ant-ort01-dead",
                "expiresAt": soon_ms,
            }
        }
        fresh_blob = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-reconnected",
                "refreshToken": "sk-ant-ort01-fresh",
                "expiresAt": fresh_ms,
            }
        }
        # build-handle read, under-lock re-read, then the post-failure guard
        # read sees the reconnect's replacement.
        mock_store.get_credential_data.side_effect = [old_blob, old_blob, fresh_blob]
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.json.return_value = {"error": "invalid_grant"}
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-race", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-reconnected"
        mock_store.update_subscription.assert_not_called()
        assert "s-race" not in sp._refresh_backoff

    @patch("httpx.post")
    @pool_store()
    def test_non_active_row_never_hits_token_endpoint(self, mock_store, mock_post):
        """An expired/disabled row must not spend a doomed refresh POST every
        freshness tick — it fails soft on the stored token until reconnect."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        past_ms = int((time.time() - 60) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-dead",
                "refreshToken": "sk-ant-ort01-dead",
                "expiresAt": past_ms,
            }
        }
        mock_store.get_subscription.return_value = {
            "id": "s-expired", "provider": "anthropic", "status": "expired",
        }
        assert sp.ensure_fresh_and_fan_out("s-expired") is False
        mock_post.assert_not_called()

    @patch("httpx.post")
    @pool_store()
    def test_refresh_persists_and_carries_grant_expiry(self, mock_store, mock_post):
        """`refresh_token_expires_in` is stored as refreshTokenExpiresAt; a
        later response WITHOUT the field carries the stored value forward
        (the grant expiry belongs to the grant, not the rotated token) —
        and the healthAlerts dedup stamps ride along."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        soon_ms = int((time.time() + 60) * 1000)
        grant_ms = int((time.time() + 14 * 86400) * 1000)
        mock_store.get_credential_data.return_value = {
            "oauth_token": {
                "accessToken": "sk-ant-oat01-old",
                "refreshToken": "sk-ant-ort01-refresh",
                "expiresAt": soon_ms,
                "refreshTokenExpiresAt": grant_ms,
                "healthAlerts": {"72h": grant_ms},
            }
        }
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "access_token": "sk-ant-oat01-new",
            "refresh_token": "sk-ant-ort01-new",
            "expires_in": 28800,
            "subscriptionType": "max",
        }
        mock_post.return_value = mock_resp

        sub = {
            "id": "s-carry", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "sk-ant-oat01-new"
        written = mock_store.update_credential_data.call_args.args[1]["oauth_token"]
        assert written["refreshTokenExpiresAt"] == grant_ms
        assert written["healthAlerts"] == {"72h": grant_ms}

        # A response that DOES carry the field overrides the stored value.
        mock_resp.json.return_value["refresh_token_expires_in"] = 3600
        mock_store.update_credential_data.reset_mock()
        handle = sp._build_handle(sub)
        written = mock_store.update_credential_data.call_args.args[1]["oauth_token"]
        assert abs(written["refreshTokenExpiresAt"] - (time.time() + 3600) * 1000) < 5000

    def test_credentials_file_passes_grant_expiry_when_present(self):
        from core.layers.cli.oauth import credentials_file

        with_field = credentials_file(
            "at", 1, {"oauth_token": {"refreshTokenExpiresAt": 123456}},
        )["claudeAiOauth"]
        assert with_field["refreshTokenExpiresAt"] == 123456
        without = credentials_file("at", 1, {"oauth_token": {}})["claudeAiOauth"]
        # Absent (not zero) — a 0 would read as an epoch-expired login.
        assert "refreshTokenExpiresAt" not in without

    @patch("httpx.post")
    @pool_store()
    def test_single_flight_reread_skips_second_refresh(self, mock_store, mock_post):
        """If another acquisition refreshed while we waited on the lock, the
        re-read sees the fresh blob and no second refresh (rotation!) happens."""
        from services.engines import subscription_pool as sp

        sp._refresh_backoff.clear()
        soon_ms = int((time.time() + 7200) * 1000)
        fresh_ms = int((time.time() + 28700) * 1000)
        mock_store.get_credential_data.side_effect = [
            {"oauth_token": {"accessToken": "old", "refreshToken": "r1", "expiresAt": soon_ms}},
            {"oauth_token": {"accessToken": "fresh", "refreshToken": "r2", "expiresAt": fresh_ms}},
        ]

        sub = {
            "id": "s-flight", "layer": "claude-code-cli", "provider": "anthropic",
            "auth_type": "oauth", "owner_type": "platform",
        }
        handle = sp._build_handle(sub)
        assert handle.oauth_access_token == "fresh"
        mock_post.assert_not_called()


# ---------------------------------------------------------------------------
# OAuth API State Management
# ---------------------------------------------------------------------------


class TestOAuthState:
    def test_create_and_consume_state(self):
        from api.auth.claude_oauth import _consume_state, _create_state, _oauth_states
        _oauth_states.clear()

        state = _create_state("user-1", "platform")
        assert state in _oauth_states

        meta = _consume_state(state)
        assert meta is not None
        assert meta["user_sub"] == "user-1"
        assert meta["owner_type"] == "platform"
        assert "code_verifier" in meta
        assert "code_challenge" in meta
        # Consumed — gone
        assert state not in _oauth_states

    def test_consume_returns_none_for_unknown(self):
        from api.auth.claude_oauth import _consume_state, _oauth_states
        _oauth_states.clear()

        assert _consume_state("nonexistent") is None

    def test_consume_returns_none_for_expired(self):
        from api.auth.claude_oauth import _consume_state, _create_state, _oauth_states
        _oauth_states.clear()

        state = _create_state("user-1", "user")
        # Force expire
        _oauth_states[state]["expiry"] = time.monotonic() - 10

        assert _consume_state(state) is None

    def test_one_time_use(self):
        from api.auth.claude_oauth import _consume_state, _create_state, _oauth_states
        _oauth_states.clear()

        state = _create_state("user-1", "platform")
        assert _consume_state(state) is not None
        assert _consume_state(state) is None  # Second consume fails

    def test_pkce_challenge_matches_verifier(self):
        from api.auth.claude_oauth import _create_state, _oauth_states
        _oauth_states.clear()

        state = _create_state("user-1", "platform")
        meta = _oauth_states[state]

        # PKCE S256 (RFC 7636): code_challenge = BASE64URL(SHA256(verifier)).
        # SHA256 is the algorithm the spec mandates here — the verifier is a
        # one-time high-entropy nonce, not a stored password.
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(meta["code_verifier"].encode()).digest()
        ).rstrip(b"=").decode()
        assert meta["code_challenge"] == expected


# ---------------------------------------------------------------------------
# AgentConfig env var injection
# ---------------------------------------------------------------------------


class TestAgentConfigEnvVars:
    def test_no_subscription_credential_field(self):
        from dataclasses import fields as dc_fields

        from core.execution_layer import AgentConfig

        field_names = [f.name for f in dc_fields(AgentConfig)]
        assert "subscription_credential" not in field_names

    def test_subscription_id_field_exists(self):
        from core.execution_layer import AgentConfig

        cfg = AgentConfig(agent_name="test", subscription_id="sub-123")
        assert cfg.subscription_id == "sub-123"

    def test_extra_env_carries_api_key(self):
        from core.execution_layer import AgentConfig

        cfg = AgentConfig(
            agent_name="test",
            extra_env={"ANTHROPIC_API_KEY": "sk-test"},
        )
        assert cfg.extra_env["ANTHROPIC_API_KEY"] == "sk-test"

    def test_extra_env_carries_oauth_creds_blob(self):
        from core.execution_layer import AgentConfig

        cfg = AgentConfig(
            agent_name="test",
            extra_env={"_CLAUDE_CREDS_BLOB": '{"accessToken": "sk-ant-oat01-test"}'},
        )
        assert "sk-ant-oat01-test" in cfg.extra_env["_CLAUDE_CREDS_BLOB"]

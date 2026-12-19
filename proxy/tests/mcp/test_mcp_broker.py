"""Per-session MCP credential broker core.

Store + capability token + the ``/v1/hooks/mcp-credentials`` endpoint. The
endpoint accepts ONLY a per-(session, mcp) capability token — never the session
JWT and never the master key — and derives the ``mcp`` from the token so a token
for one MCP can't fetch another's. Pure in-memory + JWT; no spawn-path wiring yet.
"""

import asyncio
import sys
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import HTTPException

from tests._paths import PROXY_DIR

_proxy_root = str(PROXY_DIR)
if _proxy_root not in sys.path:
    sys.path.insert(0, _proxy_root)

import config
from core.credentials import mcp_broker
from core.credentials.mcp_broker import SecretBundle


@pytest.fixture(autouse=True)
def clean_store():
    mcp_broker._store.clear()
    yield
    mcp_broker._store.clear()
    mcp_broker._withdrawn.clear()


# ── store lifecycle ────────────────────────────────────────────────────────

def test_provision_get_purge():
    mcp_broker.provision("s1", {"github": SecretBundle(env={"GH_TOKEN": "x"})})
    assert mcp_broker.get("s1", "github").env == {"GH_TOKEN": "x"}
    assert mcp_broker.get("s1", "slack") is None    # other mcp on same session
    assert mcp_broker.get("s2", "github") is None    # other session
    mcp_broker.purge_session("s1")
    assert mcp_broker.get("s1", "github") is None


def test_the_command_line_half_rides_the_bundle_and_is_found_by_host():
    from core.credentials.mcp_gateway import CliCredential, TokenRef
    cred = CliCredential(host="github.com", token_ref=TokenRef("/tokens", "acct"),
                         env_names=("GH_TOKEN",), manifest="github-mcp")
    mcp_broker.provision("s1", {"github-mcp": SecretBundle(cli=cred),
                                "slack": SecretBundle(env={"SLACK_TOKEN": "sk"})})
    assert mcp_broker.cli_credential("s1", "github.com") is cred
    assert mcp_broker.cli_credential("s1", " GITHUB.COM ") is cred   # a host, case-free
    assert mcp_broker.cli_credential("s1", "gitlab.com") is None
    assert mcp_broker.cli_credential("s2", "github.com") is None
    assert mcp_broker.cli_credential("s1", "") is None
    # the mcp-credentials endpoint never answers it (the env half is empty)
    assert mcp_broker.get("s1", "github-mcp").env == {}
    mcp_broker.purge_session("s1")
    assert mcp_broker.cli_credential("s1", "github.com") is None
    # the descriptor round trip is secret-free and loses nothing
    back = CliCredential.from_descriptor(cred.descriptor())
    assert back == cred and "GH_TOKEN" in cred.descriptor()["env_names"]
    assert CliCredential.from_descriptor({"host": "x"}) is None


def test_provision_replaces_and_empty_clears():
    mcp_broker.provision("s1", {"a": SecretBundle(env={"K": "1"})})
    mcp_broker.provision("s1", {"b": SecretBundle(env={"K": "2"})})  # whole-session replace
    assert mcp_broker.get("s1", "a") is None
    assert mcp_broker.get("s1", "b").env == {"K": "2"}
    mcp_broker.provision("s1", {})                                    # empty clears
    assert mcp_broker.get("s1", "b") is None


def test_provision_empty_session_id_is_noop():
    mcp_broker.provision("", {"a": SecretBundle(env={"K": "1"})})
    assert mcp_broker._store == {}


# ── capability token ───────────────────────────────────────────────────────

def test_mint_verify_roundtrip():
    tok = mcp_broker.mint_token("s1", "github")
    assert mcp_broker.verify_token(tok) == ("s1", "github")


def test_verify_rejects_session_jwt():
    from auth.session_token import create_session_token
    sess = create_session_token("s1", "agent", "user-1")  # type == "session"
    assert mcp_broker.verify_token(sess) is None


def test_verify_rejects_master_key_and_garbage():
    assert mcp_broker.verify_token(config.API_KEY) is None
    assert mcp_broker.verify_token("not-a-token") is None
    assert mcp_broker.verify_token("") is None


def test_verify_rejects_expired():
    expired = jwt.encode(
        {"type": "mcp_cred", "sid": "s1", "mcp": "github",
         "exp": datetime.now(timezone.utc) - timedelta(seconds=10)},
        config.JWT_SECRET, algorithm="HS256",
    )
    assert mcp_broker.verify_token(expired) is None


def test_verify_rejects_wrong_secret():
    forged = jwt.encode(
        {"type": "mcp_cred", "sid": "s1", "mcp": "github",
         "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        "not-the-jwt-secret", algorithm="HS256",
    )
    assert mcp_broker.verify_token(forged) is None


def test_verify_rejects_missing_claims():
    bad = jwt.encode(
        {"type": "mcp_cred", "sid": "s1",  # no mcp
         "exp": datetime.now(timezone.utc) + timedelta(hours=1)},
        config.JWT_SECRET, algorithm="HS256",
    )
    assert mcp_broker.verify_token(bad) is None


# ── endpoint: cap-token-only, mcp-derived-from-token ───────────────────────

def _call(authorization):
    from api.hooks.permission import hook_mcp_credentials
    return asyncio.run(hook_mcp_credentials(authorization=authorization))


def test_endpoint_returns_only_the_tokens_mcp_and_never_a_gateway_credential():
    from core.credentials.mcp_gateway import GatewayCredential
    mcp_broker.provision("s1", {
        "github": SecretBundle(env={"GH_TOKEN": "gh"}, gateway=GatewayCredential(
            upstream="http://localhost:8935", path="/mcp", allowlist_key="github",
            value="ghp_secret", proxy_local=True)),
        "slack": SecretBundle(env={"SLACK_TOKEN": "sk"}),
    })
    gh = _call(f"Bearer {mcp_broker.mint_token('s1', 'github')}")
    assert gh == {"env": {"GH_TOKEN": "gh"}}
    assert "ghp_secret" not in repr(gh)
    sk = _call(f"Bearer {mcp_broker.mint_token('s1', 'slack')}")
    assert sk == {"env": {"SLACK_TOKEN": "sk"}}


def test_endpoint_rejects_session_jwt_and_master_key():
    from auth.session_token import create_session_token
    mcp_broker.provision("s1", {"github": SecretBundle(env={"GH_TOKEN": "gh"})})
    for bad in (create_session_token("s1", "agent"), config.API_KEY):
        with pytest.raises(HTTPException) as ei:
            _call(f"Bearer {bad}")
        assert ei.value.status_code == 401


def test_endpoint_missing_or_malformed_auth():
    for bad in (None, "Basic xyz", "garbage"):
        with pytest.raises(HTTPException) as ei:
            _call(bad)
        assert ei.value.status_code == 401


def test_endpoint_store_miss_is_404():
    tok = mcp_broker.mint_token("ghost", "github")  # valid token, never provisioned
    with pytest.raises(HTTPException) as ei:
        _call(f"Bearer {tok}")
    assert ei.value.status_code == 404


# ── close purges the store ─────────────────────────────────────────────────

def test_cleanup_session_permission_state_purges_broker():
    from core.session import session_state
    mcp_broker.provision("s1", {"github": SecretBundle(env={"GH_TOKEN": "gh"})})
    session_state.cleanup_session_permission_state("s1")
    assert mcp_broker.get("s1", "github") is None


# ── a tool taken out of a session ──────────────────────────────────────────

def test_a_tool_taken_out_of_a_session_stays_out_until_the_session_ends():
    """Its bundle goes from the dict the session holds (the same object a
    start recorded), a later provision (a build that waited) and a put-back
    hold it no more, the session's other tools stay, and only the session's
    end forgets it."""
    mcp_broker.provision("s1", {"mail": SecretBundle(env={"K": "1"}), "drive": SecretBundle(env={"K": "2"})})
    held = mcp_broker.installed("s1")
    before = dict(held)
    mcp_broker.withdraw("s1", {"mail"})
    assert mcp_broker.installed("s1") is held and set(held) == {"drive"}
    assert mcp_broker.get("s1", "mail") is None and mcp_broker.get("s1", "drive").env == {"K": "2"}
    assert mcp_broker.withdrawn("s1", "mail") and not mcp_broker.withdrawn("s1", "drive")
    assert not mcp_broker.withdrawn("s2", "mail")
    mcp_broker.provision("s1", {"mail": SecretBundle(env={"K": "3"}), "drive": SecretBundle(env={"K": "4"})})
    assert mcp_broker.get("s1", "mail") is None and mcp_broker.get("s1", "drive").env == {"K": "4"}
    mcp_broker.reinstall("s1", before)
    assert mcp_broker.get("s1", "mail") is None and mcp_broker.get("s1", "drive").env == {"K": "2"}
    assert mcp_broker.left_refusal("s1", "mail").detail == mcp_broker.ACCOUNT_LEFT
    assert mcp_broker.left_refusal("s1", "drive") is None
    mcp_broker.purge_session("s1")
    assert not mcp_broker.withdrawn("s1", "mail")
    mcp_broker.provision("s1", {"mail": SecretBundle(env={"K": "5"})})
    assert mcp_broker.get("s1", "mail").env == {"K": "5"}


def test_a_fetch_of_a_tool_taken_out_answers_the_account_sentence():
    mcp_broker.provision("s1", {"mail": SecretBundle(env={"K": "1"}), "drive": SecretBundle(env={"K": "2"})})
    mcp_broker.withdraw("s1", {"mail"})
    with pytest.raises(HTTPException) as ei:
        _call(f"Bearer {mcp_broker.mint_token('s1', 'mail')}")
    assert (ei.value.status_code, ei.value.detail) == (
        409, "This account no longer works for the agent. The tool did not use it.")
    assert _call(f"Bearer {mcp_broker.mint_token('s1', 'drive')}") == {"env": {"K": "2"}}
    with pytest.raises(HTTPException) as ei:
        _call(f"Bearer {mcp_broker.mint_token('s1', 'other')}")
    assert ei.value.status_code == 404
    mcp_broker.purge_session("s1")


# ── OAuth token files ride the bundle ────────────────


"""Signing in on a hosted install: every single sign-on needs this install's
membership claim, the owner signs in first and is made then, the install's
own admins decide a role after the first sign-in, an email code alone is no
second factor where two are asked, an account made by single sign-on signs
in that way alone, and there is no setup page."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

import config
from api.auth import hosted_sign_in
from app import app
from auth.providers.base import AuthResult
from services.billing import relay_client
from storage import database as db
from storage.pg import get_conn

INSTALL = "hosted-install-1"
_OWNER_PW = "a-Long-and-Strong-pass-9713"


def _identity():
    from api.auth import identity
    return identity


def _setup():
    from api.auth import setup
    return setup


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    monkeypatch.setattr(config, "COOKIE_SECURE", True)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: INSTALL)
    # The seats are the licence's (tested with the licence); here the plan has room.
    monkeypatch.setattr(_identity(), "check_seat_limit", lambda: (True, 0, 50))
    finished = AsyncMock()
    monkeypatch.setattr(_setup(), "finish_first_owner", finished)
    from services.community import default_agent_assigner
    monkeypatch.setattr(default_agent_assigner, "assign_default_agents", lambda _sub: None)
    return finished


@pytest.fixture
def empty_install():
    with get_conn() as conn:
        conn.execute("SET LOCAL session_replication_role = 'replica'")
        conn.execute("DELETE FROM users")
        conn.commit()


def _member(role: str = "member", owner: bool = False, install: str = INSTALL, **over) -> dict:
    return {"otodock_membership": {"install_id": install, "role": role, "owner": owner}, **over}


def _result(sub: str, claims: dict, email: str | None = None) -> AuthResult:
    return AuthResult(success=True, sub=sub, email=email or f"{sub}@hosted.test", name=sub,
                      display_name=sub.title(), role="", auth_provider="oidc:otodock",
                      id_claims=claims, email_verified=True)


def _sign_in(monkeypatch, result: AuthResult):
    monkeypatch.setattr(_identity(), "validate_oauth_state", lambda _s: {"purpose": "login"})
    monkeypatch.setattr(_identity()._oidc_provider, "authenticate", AsyncMock(return_value=result))
    client = TestClient(app, base_url="https://testserver",
                        cookies={_identity()._oidc_state_cookie_name(): "st"})
    return client.post("/auth/callback", json={"code": "c", "state": "st"})


@pytest.mark.parametrize("claims", [
    {},
    _member(install="another-install"),
    _member(role="owner"),
    _member(owner="yes"),
    {"otodock_membership": "member"},
    _member(role=["admin"]),
    _member(role={"admin": True}),
])
def test_a_sign_in_without_this_installs_membership_is_refused(hosted, monkeypatch, claims):
    r = _sign_in(monkeypatch, _result("acct-stranger", claims))
    assert r.status_code == 403 and r.json()["detail"] == hosted_sign_in.NOT_A_MEMBER
    assert db.get_user("acct-stranger") is None


def test_the_owner_signs_in_first_and_is_made_then(hosted, empty_install, monkeypatch):
    early = _sign_in(monkeypatch, _result("acct-member", _member()))
    assert early.status_code == 403 and early.json()["detail"] == hosted_sign_in.OWNER_FIRST
    assert db.count_users() == 0
    r = _sign_in(monkeypatch, _result("acct-owner", _member("member", owner=True)))
    assert r.status_code == 200, r.text
    row = db.get_user("acct-owner")
    assert row["is_owner"] and row["role"] == "admin" and row["auth_provider"] == "oidc:otodock"
    assert not row.get("password_hash")
    hosted.assert_awaited_once_with("acct-owner")
    assert TestClient(app).get("/auth/config").json()["setup_required"] is False
    second = _sign_in(monkeypatch, _result("acct-second-owner", _member(owner=True)))
    assert second.status_code == 403 and second.json()["detail"] == hosted_sign_in.OWNER_EXISTS
    assert db.get_user("acct-second-owner") is None
    again = _sign_in(monkeypatch, _result("acct-owner", _member(owner=True)))
    assert again.status_code == 200 and hosted.await_count == 1


def test_two_first_sign_ins_of_owners_at_once_make_one_owner(hosted, empty_install):
    async def both():
        return await asyncio.gather(
            hosted_sign_in.admit(_result("acct-a", _member(owner=True)), None),
            hosted_sign_in.admit(_result("acct-b", _member(owner=True)), None),
            return_exceptions=True)

    answers = asyncio.run(both())
    made = [a for a in answers if isinstance(a, hosted_sign_in.Admitted) and a.made_owner]
    refused = [a for a in answers if isinstance(a, HTTPException)]
    assert len(made) == 1 and len(refused) == 1 and refused[0].detail == hosted_sign_in.OWNER_EXISTS
    assert db.count_users() == 1


def test_after_the_first_sign_in_the_installs_admins_decide_the_role(hosted, monkeypatch):
    first = _sign_in(monkeypatch, _result("acct-creator", _member("creator")))
    assert first.status_code == 200, first.text
    assert db.get_user("acct-creator")["role"] == "creator"
    later = _sign_in(monkeypatch, _result("acct-creator", _member("admin")))
    assert later.status_code == 200 and db.get_user("acct-creator")["role"] == "creator"
    with get_conn() as conn:
        conn.execute("UPDATE users SET role='member' WHERE sub='acct-creator'")
        conn.commit()
    assert _sign_in(monkeypatch, _result("acct-creator", _member("admin"))).status_code == 200
    assert db.get_user("acct-creator")["role"] == "member"
    gone = _sign_in(monkeypatch, _result("acct-creator", {}))
    assert gone.status_code == 403 and gone.json()["detail"] == hosted_sign_in.NOT_A_MEMBER


@pytest.mark.parametrize("amr,signs_in", [
    (["pwd", "email"], False), (None, False), (["pwd", "otp"], True), (["swk"], True),
    (["hwk"], True), (["mfa"], True), ("otp", False),
])
def test_where_two_factors_are_asked_an_email_code_alone_is_refused(hosted, monkeypatch, amr, signs_in):
    db.set_platform_setting("require_2fa", "1")
    claims = _member(**({"amr": amr} if amr is not None else {}))
    r = _sign_in(monkeypatch, _result("acct-2fa", claims))
    assert (r.status_code == 200) is signs_in, r.text
    if not signs_in:
        assert r.json()["detail"] == hosted_sign_in.SECOND_FACTOR and db.get_user("acct-2fa") is None


def test_an_account_the_install_holds_meets_the_second_factor_rule_too(hosted, monkeypatch):
    """A plan asks for two factors after people joined: their next sign-in
    meets the rule."""
    db.set_platform_setting("require_2fa", "0")
    claims = _member(amr=["pwd", "email"])
    assert _sign_in(monkeypatch, _result("acct-joined", claims)).status_code == 200
    db.set_platform_setting("require_2fa", "1")
    r = _sign_in(monkeypatch, _result("acct-joined", claims))
    assert r.status_code == 403 and r.json()["detail"] == hosted_sign_in.SECOND_FACTOR
    assert _sign_in(monkeypatch, _result("acct-joined", _member(amr=["pwd", "otp"]))).status_code == 200


def test_mfa_is_taken_as_the_contract_defines_it(hosted, monkeypatch):
    """The contract with the account service: it sends ``mfa`` only when a
    passkey or an authenticator app was one of the factors, never for a
    password with an email code. So the install takes ``mfa`` as a second
    factor whatever rides beside it."""
    db.set_platform_setting("require_2fa", "1")
    assert hosted_sign_in.second_factor({"amr": ["pwd", "email", "mfa"]}) is True
    assert _sign_in(monkeypatch, _result("acct-mfa", _member(amr=["pwd", "email", "mfa"]))).status_code == 200


def _during_the_sign_in(monkeypatch, act):
    """Run ``act(sub)`` between the sign-in's read of the account and its
    write, as an admin's change that lands in that moment."""
    real = db.email_taken_by_other

    def admin_acts(email, sub):
        act(sub)
        return real(email, sub)
    monkeypatch.setattr(db, "email_taken_by_other", admin_acts)


def test_an_admins_role_change_during_a_sign_in_stands(hosted, monkeypatch):
    assert _sign_in(monkeypatch, _result("acct-race", _member("admin"))).status_code == 200
    people = db.count_users()

    def lower(sub):
        with get_conn() as conn:
            conn.execute("UPDATE users SET role='member' WHERE sub=%s", (sub,))
            conn.commit()

    _during_the_sign_in(monkeypatch, lower)
    from api.auth import admin_users
    applied = AsyncMock()
    monkeypatch.setattr(admin_users, "apply_platform_role_change", applied)
    r = _sign_in(monkeypatch, _result("acct-race", _member("admin")))
    assert r.status_code == 200, r.text
    assert db.get_user("acct-race")["role"] == "member" and r.json()["user"]["role"] == "member"
    applied.assert_not_awaited()
    assert db.count_users() == people


def test_a_removal_during_a_sign_in_never_brings_back_the_old_role(hosted, monkeypatch):
    """The account is gone at the write: it is made again as a new member,
    with the claim's role and one seat."""
    assert _sign_in(monkeypatch, _result("acct-gone", _member("admin"))).status_code == 200
    people = db.count_users()
    _during_the_sign_in(monkeypatch, db.delete_user)
    r = _sign_in(monkeypatch, _result("acct-gone", _member("member")))
    assert r.status_code == 200, r.text
    assert db.get_user("acct-gone")["role"] == "member"
    assert db.count_users() == people


def test_without_two_factors_asked_no_amr_is_read(hosted, monkeypatch):
    db.set_platform_setting("require_2fa", "0")
    assert _sign_in(monkeypatch, _result("acct-1fa", _member(amr=["pwd", "email"]))).status_code == 200


@pytest.mark.parametrize("cloud,made_by,used,refused", [
    (True, "oidc:otodock", "local", True),
    (True, "oidc:otodock", "oidc:otodock", False),
    (True, "local", "local", False),
    (False, "oidc:otodock", "local", False),
])
def test_an_account_made_by_single_sign_on_signs_in_that_way_alone(monkeypatch, cloud, made_by, used, refused):
    """A passkey and the app's exchange answer through ``_login_response``
    with the method ``local``."""
    monkeypatch.setattr(config, "OTODOCK_CLOUD", cloud)
    row = db.get_user("user-viewer")
    row["auth_provider"] = made_by
    try:
        answer = asyncio.run(_identity()._login_response(row, used))
    except HTTPException as exc:
        assert refused and exc.status_code == 403 and exc.detail == hosted_sign_in.OTODOCK_ACCOUNT
    else:
        assert not refused and answer.status_code == 200


def test_a_hosted_install_has_no_setup_page(hosted, empty_install, monkeypatch):
    def _count():
        raise AssertionError("the setup read the store")

    monkeypatch.setattr(_setup().task_store, "count_users", _count)
    client = TestClient(app, base_url="https://testserver")
    for body in ({}, {"email": "o@t.com", "password": _OWNER_PW, "display_name": "O"}):
        r = client.post("/auth/setup", json=body)
        assert r.status_code == 403 and r.json()["detail"] == _setup().CLOUD_SETS_UP


def test_an_empty_hosted_install_shows_the_sign_in_page(hosted, empty_install):
    assert TestClient(app).get("/auth/config").json()["setup_required"] is False


def test_a_hosted_sign_in_reads_no_group(hosted, monkeypatch):
    """The provider refuses no sign-in for a missing group there: the role
    comes from the membership claim alone."""
    import httpx

    from auth.providers import oidc_provider
    from tests.auth.test_oidc_provider import _auth, _Idp
    for name, value in (("OIDC_DISCOVERY_URL", ""), ("OIDC_AUTHORIZE_URL", "https://idp.example.com/authorize"),
                        ("OIDC_TOKEN_URL", "https://idp.example.com/token"),
                        ("OIDC_USERINFO_URL", "https://idp.example.com/userinfo"), ("OIDC_JWKS_URL", ""),
                        ("OIDC_ISSUER", ""), ("OIDC_ID_TOKEN_ALGS", []), ("OIDC_CLIENT_SECRET", "s" * 40),
                        ("OIDC_CLIENT_ID", "test-client"), ("OIDC_ENABLED", True),
                        ("OIDC_ROLE_GROUPS", {"admins": "admin"})):
        monkeypatch.setattr(config, name, value)
    monkeypatch.setattr(oidc_provider, "_jwks", {"url": "", "keys": [], "at": 0.0})
    monkeypatch.setattr(oidc_provider, "_derived", {"iss": "", "jwks": ""})
    fake = _Idp(userinfo={"sub": "user-1", "email": "u@x.com", "groups": ["admins"]})
    real = httpx.AsyncClient
    monkeypatch.setattr(oidc_provider.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(fake.handler)))
    r = _auth()
    assert r.success and r.role == ""
    fake.userinfo = {"sub": "user-1", "email": "u@x.com", "groups": []}
    assert _auth().success
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    refused = _auth()
    assert not refused.success and refused.error_code == "no_group"

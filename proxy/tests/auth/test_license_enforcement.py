"""License validation + deployment-aware enforcement.

Covers offline Ed25519 verification (valid / expired / tampered / lifetime),
the grace and expired windows, deployment-aware seat + agent caps
(self-hosted vs cloud), and confirms the license-side gates don't collide with
the cost-based `usage_service` ones.
"""

import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import auth.license as L
import config
from storage.identity import db_seats


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _tamper(token: str) -> str:
    """``token`` with one bit of its signature flipped. Replacing its last
    base64url characters leaves it valid about once in a thousand: they
    carry the signature's top bits, which an Ed25519 signature leaves zero."""
    payload, sig = token.rsplit(".", 1)
    raw = bytearray(base64.urlsafe_b64decode(sig + "=" * (-len(sig) % 4)))
    raw[0] ^= 0x01
    return payload + "." + _b64u(bytes(raw))


@pytest.fixture
def signer(monkeypatch):
    """Install a test public key on the license module + return a signer."""
    sk = Ed25519PrivateKey.generate()
    pub_raw = sk.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    monkeypatch.setattr(L, "_LICENSE_PUBLIC_KEY_B64", _b64u(pub_raw))

    def sign(tier="pro", expiry=None, lifetime=False, user_limit=None, company="Acme"):
        payload = {"company_name": company, "tier": tier, "lifetime": lifetime}
        if user_limit is not None:
            payload["user_limit"] = user_limit
        if expiry is not None:
            payload["expiry_date"] = expiry
        return sign_payload(payload)

    def sign_payload(payload: dict) -> str:
        pb = json.dumps(payload).encode()
        return _b64u(pb) + "." + _b64u(sk.sign(pb))

    sign.payload = sign_payload
    return sign


def _days(n: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=n)).isoformat()


# ---------------------------------------------------------------------------
# Signature verification + tiers
# ---------------------------------------------------------------------------

def test_valid_pro_team_business(signer):
    assert L.validate_license_key(signer("pro", _days(100))).max_users == 15
    assert L.validate_license_key(signer("team", _days(100))).max_users == 50
    assert L.validate_license_key(signer("business", _days(100))).max_users == 100


def test_custom_seat_count(signer):
    li = L.validate_license_key(signer("pro", _days(100), user_limit=3))
    assert li.max_users == 3 and li.tier == "pro"


def test_tampered_key_rejected(signer):
    tok = signer("business", _days(100))
    assert L.validate_license_key(_tamper(tok)) is None


def test_unknown_tier_rejected(signer):
    assert L.validate_license_key(signer("ultra", _days(100))) is None


def test_empty_and_garbage_rejected(signer):
    assert L.validate_license_key("") is None
    assert L.validate_license_key("not-a-token") is None


def test_no_public_key_rejects_real_key(signer, monkeypatch):
    monkeypatch.setattr(L, "_LICENSE_PUBLIC_KEY_B64", "")
    assert L.validate_license_key(signer("pro", _days(100))) is None


# ---------------------------------------------------------------------------
# Status / grace and expired windows
# ---------------------------------------------------------------------------

def test_status_valid(signer):
    assert L.validate_license_key(signer("team", _days(10))).status == "valid"


def test_status_grace_window(signer):
    li = L.validate_license_key(signer("team", _days(-15)))
    assert li.status == "grace" and li.days_since_expiry == 15


def test_status_expired_window(signer):
    li = L.validate_license_key(signer("team", _days(-40)))
    assert li.status == "expired" and li.days_since_expiry == 40


def test_status_grace_boundary_30d(signer):
    li = L.validate_license_key(signer("team", _days(-30)))
    assert li.status == "grace"   # day 30 is still grace; 31+ is expired


def test_lifetime_perpetual_caps_held(signer):
    li = L.validate_license_key(signer("pro", expiry=None, lifetime=True))
    assert li.status == "lifetime"
    assert li.valid_until == ""
    assert li.max_users == 15      # Lifetime Pro still enforces the Pro cap


# ---------------------------------------------------------------------------
# get_current_license fallback
# ---------------------------------------------------------------------------

def test_get_current_license_no_key_is_community(monkeypatch):
    monkeypatch.setattr(L.db, "get_platform_setting", lambda k: "")
    li = L.get_current_license()
    assert li.tier == "community" and li.max_users == 5 and li.status == "valid"


def test_get_current_license_invalid_key_is_community(signer, monkeypatch):
    monkeypatch.setattr(L, "_LICENSE_PUBLIC_KEY_B64", "")  # can't verify
    monkeypatch.setattr(L.db, "get_platform_setting", lambda k: "some-key")
    assert L.get_current_license().tier == "community"


# ---------------------------------------------------------------------------
# Seat enforcement — deployment aware, grace and expired
# ---------------------------------------------------------------------------

def _patch_license(monkeypatch, tier, max_users, status="valid"):
    monkeypatch.setattr(
        L, "get_current_license",
        lambda: L.LicenseInfo(tier=tier, max_users=max_users, status=status),
    )


def test_seat_self_host_community_under_cap(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    _patch_license(monkeypatch, "community", 5)
    monkeypatch.setattr(L.db, "count_users", lambda: 4)
    allowed, cur, cap = L.check_seat_limit()
    assert allowed is True and cur == 4 and cap == 5


def test_seat_self_host_community_at_cap(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    _patch_license(monkeypatch, "community", 5)
    monkeypatch.setattr(L.db, "count_users", lambda: 5)
    assert L.check_seat_limit()[0] is False


def test_seat_self_host_grace_blocks_new_users(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    _patch_license(monkeypatch, "team", 50, status="grace")
    monkeypatch.setattr(L.db, "count_users", lambda: 6)  # well under cap
    # Lapsed (grace) → new users blocked even though count < cap.
    assert L.check_seat_limit()[0] is False


def test_seat_self_host_expired_blocks_new_users(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    _patch_license(monkeypatch, "team", 50, status="expired")
    monkeypatch.setattr(L.db, "count_users", lambda: 6)
    assert L.check_seat_limit()[0] is False


def test_seat_cloud_free_one_user(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    monkeypatch.setattr(L, "get_license_key", lambda: "")  # no licence on the cloud
    monkeypatch.setattr(db_seats, "count_seated_users", lambda: 1)
    allowed, cur, cap = L.check_seat_limit()
    assert allowed is False and cap == 1   # cloud free = 1 user


# ---------------------------------------------------------------------------
# Agent-count enforcement — both gating reasons
# ---------------------------------------------------------------------------

def test_agents_self_host_unlimited_when_valid(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    _patch_license(monkeypatch, "team", 50, status="valid")
    monkeypatch.setattr(L, "_count_user_agents", lambda: 999)
    allowed, cur, cap = L.check_agent_count_limit()
    assert allowed is True and cap == L.UNLIMITED


def test_agents_self_host_grace_still_unlimited(monkeypatch):
    # Stage 1 (grace) blocks new USERS but NOT new agents.
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    _patch_license(monkeypatch, "team", 50, status="grace")
    monkeypatch.setattr(L, "_count_user_agents", lambda: 10)
    assert L.check_agent_count_limit()[0] is True


@pytest.mark.parametrize("status", ["expired", "lapsed", "unactivated", "community"])
def test_agents_self_host_unlimited_at_every_licence_status(monkeypatch, status):
    # A self-hosted install is limited by its people, never by its agents:
    # past the grace days the seats still refuse new people, the agents none.
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    _patch_license(monkeypatch, "team", 50, status=status)
    monkeypatch.setattr(L, "_count_user_agents", lambda: 10)
    monkeypatch.setattr(L.db, "count_users", lambda: 10)
    assert L.check_agent_count_limit() == (True, 10, L.UNLIMITED)
    assert L.refuse_new_agents(1000) == ""
    if status in ("expired", "lapsed"):
        assert L.check_seat_limit()[0] is False


def test_agents_cloud_free_one_agent(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    monkeypatch.setattr(L, "get_license_key", lambda: "")
    monkeypatch.setattr(db_seats, "count_running_agents", lambda: 1)
    allowed, cur, cap = L.check_agent_count_limit()
    assert allowed is False and cap == 1


# ---------------------------------------------------------------------------
# A cloud licence: its fields, its own reader, and the install it names
# ---------------------------------------------------------------------------

_INSTALL = "install-under-test"
_DROP = object()


def _cloud(**over) -> dict:
    payload = {
        "deployment": "cloud", "tier": "cloud", "plan": "starter", "install_id": _INSTALL,
        "sequence": 3, "user_limit": 3, "agent_limit": 2, "company_name": "Orchid Ltd",
        "issue_date": _days(-1), "expiry_date": _days(2),
    }
    payload.update(over)
    return {k: v for k, v in payload.items() if v is not _DROP}


@pytest.fixture
def on_file(monkeypatch):
    """The licence on file is the token given; this install is ``_INSTALL``."""
    from services.billing import relay_client
    monkeypatch.setattr(relay_client, "get_install_id", lambda: _INSTALL)

    def put(token: str) -> None:
        monkeypatch.setattr(L, "get_license_key", lambda: token)
    return put


def test_a_cloud_licence_reads_its_fields(signer):
    lic = L.read_cloud_licence(signer.payload(_cloud()))
    assert (lic.deployment, lic.plan, lic.install_id, lic.sequence) == ("cloud", "starter", _INSTALL, 3)
    assert (lic.max_users, lic.agent_limit, lic.company_name) == (3, 2, "Orchid Ltd")
    assert lic.tier == "starter" and lic.license_mode == "" and lic.valid_until == ""
    assert L.read_cloud_licence(signer.payload(_cloud(agent_limit=-1))).agent_limit == L.UNLIMITED


@pytest.mark.parametrize("over", [
    {"deployment": _DROP}, {"deployment": "self-hosted"}, {"tier": "pro"}, {"plan": ""},
    {"plan": _DROP}, {"install_id": ""}, {"install_id": 7}, {"sequence": 0}, {"sequence": True},
    {"sequence": "3"}, {"user_limit": 0}, {"user_limit": 2.5}, {"agent_limit": 0},
    {"agent_limit": -2}, {"agent_limit": True}, {"expiry_date": _DROP}, {"expiry_date": "soon"},
])
def test_a_cloud_licence_with_a_wrong_field_is_unreadable(signer, over):
    assert L.read_cloud_licence(signer.payload(_cloud(**over))) is None


def test_a_cloud_licence_reads_without_its_optional_fields_and_past_new_ones(signer):
    lic = L.read_cloud_licence(signer.payload(_cloud(issue_date=_DROP, company_name=_DROP, seats_note="later")))
    assert lic is not None and (lic.plan, lic.company_name) == ("starter", "")


def test_a_cloud_licence_needs_the_signature(signer):
    assert L.read_cloud_licence(_tamper(signer.payload(_cloud()))) is None


def test_no_self_hosted_reader_takes_a_cloud_licence(signer):
    """2.0.0's reader refuses every tier outside these five: a cloud
    licence pasted on a released self-hosted install grants nothing."""
    released_tiers = {"community", "pro", "team", "business", "enterprise"}
    assert L.CLOUD_TIER not in released_tiers
    assert L.validate_license_key(signer.payload(_cloud())) is None


def test_on_the_cloud_a_licence_of_this_install_sets_the_caps(monkeypatch, signer, on_file):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    on_file(signer.payload(_cloud(user_limit=3, agent_limit=2)))
    lic = L.get_current_license()
    assert (lic.plan, lic.max_users, lic.agent_limit, lic.status) == ("starter", 3, 2, "valid")
    monkeypatch.setattr(db_seats, "count_seated_users", lambda: 2)
    monkeypatch.setattr(db_seats, "count_running_agents", lambda: 2)
    assert L.check_seat_limit() == (True, 2, 3)
    assert L.check_agent_count_limit() == (False, 2, 2)


def test_on_the_cloud_no_cap_on_agents_lets_every_one_in(monkeypatch, signer, on_file):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    on_file(signer.payload(_cloud(agent_limit=-1)))
    monkeypatch.setattr(db_seats, "count_running_agents", lambda: 400)
    assert L.check_agent_count_limit() == (True, 400, L.UNLIMITED)


@pytest.mark.parametrize("which", ["another install", "self-hosted key", "none", "unreadable"])
def test_on_the_cloud_anything_else_on_file_reads_as_free(monkeypatch, signer, on_file, which):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    on_file({
        "another install": signer.payload(_cloud(install_id="some-other-install", user_limit=50)),
        "self-hosted key": signer("pro", _days(100)),
        "none": "",
        "unreadable": _tamper(signer.payload(_cloud(user_limit=50))),
    }[which])
    lic = L.get_current_license()
    assert (lic.plan, lic.max_users, lic.agent_limit) == ("free", 1, 1)
    monkeypatch.setattr(db_seats, "count_seated_users", lambda: 1)
    assert L.check_seat_limit() == (False, 1, 1)


def test_on_the_cloud_an_expired_licence_keeps_its_caps(monkeypatch, signer, on_file):
    """Seats and agents move only by a new licence: an expiry on the
    install changes nothing there (the expiry refuses an old licence sent
    again)."""
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    on_file(signer.payload(_cloud(user_limit=3, expiry_date=_days(-40))))
    lic = L.get_current_license()
    assert (lic.plan, lic.max_users, lic.status, lic.valid_until) == ("starter", 3, "valid", "")


def test_self_hosted_reads_a_cloud_licence_as_none(monkeypatch, signer, on_file):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    on_file(signer.payload(_cloud(user_limit=50)))
    lic = L.get_current_license()
    assert (lic.tier, lic.max_users) == ("community", 5)


@pytest.mark.parametrize("cloud", [True, False])
def test_a_cloud_licence_on_file_keeps_the_relay(monkeypatch, signer, on_file, cloud):
    """The relay's switch reads the self-hosted reader alone: a cloud
    licence there is no offline key, so the relay stays on."""
    from services.billing import relay_client
    monkeypatch.setattr(config, "OTODOCK_CLOUD", cloud)
    on_file(signer.payload(_cloud()))
    assert relay_client.license_allows_relay() is True


# ---------------------------------------------------------------------------
# Non-collision with the cost-based usage_service caps
# ---------------------------------------------------------------------------

def test_license_gates_distinct_from_usage_service():
    from services.billing import usage_service
    # Both pairs exist and are different callables.
    assert callable(L.check_seat_limit) and callable(L.check_agent_count_limit)
    assert callable(usage_service.check_user_limit) and callable(usage_service.check_agent_limit)
    assert L.check_seat_limit is not usage_service.check_user_limit
    assert L.check_agent_count_limit is not usage_service.check_agent_limit

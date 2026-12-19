"""License API endpoints (set / deactivate / recheck) + the
platform-settings payload. Real test DB; relay seams mocked; admin overridden.
"""

import asyncio
import base64
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import auth.license as L
import config
from app import app
from auth.providers import UserContext, get_current_user
from services.billing import relay_client
from storage import database as task_store

client = TestClient(app)

_LICENSE_KEYS = (
    "license_key", "license_activation_receipt", "license_check_status",
    "license_last_ok_at", "license_last_check_at", "license_last_seen_clock",
)


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _future(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def _past(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


@pytest.fixture
def admin():
    async def _admin():
        return UserContext(sub="admin-x", email="a@t.com", name="A", role="admin")

    app.dependency_overrides[get_current_user] = _admin
    yield
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def clean_license():
    for k in _LICENSE_KEYS:
        task_store.set_platform_setting(k, "")
    L.set_license_key("")          # also clear the encrypted credential-store copy
    yield
    for k in _LICENSE_KEYS:
        task_store.set_platform_setting(k, "")
    L.set_license_key("")


@pytest.fixture
def sign(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    sk = Ed25519PrivateKey.generate()
    pub = sk.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw,
    )
    monkeypatch.setattr(L, "_LICENSE_PUBLIC_KEY_B64", _b64u(pub))

    def _sign(payload: dict) -> str:
        pb = json.dumps(payload).encode()
        return _b64u(pb) + "." + _b64u(sk.sign(pb))

    return _sign


def _sub_key(sign):
    return sign({"tier": "pro", "license_mode": "subscription", "expiry_date": _future(100)})


def _receipt(sign, key, install_id="test-install"):
    return sign({"license_key": key, "install_id": install_id})


def test_set_license_activates_subscription(admin, clean_license, sign, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(relay_client, "is_available", lambda: True)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: "test-install")
    key = _sub_key(sign)
    rec = _receipt(sign, key)

    async def _activate(k):
        assert k == key
        return rec

    monkeypatch.setattr(relay_client, "activate_license", _activate)
    r = client.post("/v1/admin/license", json={"license_key": key}).json()
    assert r["status"] == "valid" and r["activation_state"] == "activated"
    assert L.get_license_key() == key
    assert task_store.get_platform_setting("license_key") == ""  # stored encrypted, not plain
    assert task_store.get_platform_setting("license_activation_receipt") == rec


def test_set_license_activation_limit_reached(admin, clean_license, sign, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(relay_client, "is_available", lambda: True)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: "test-install")
    key = _sub_key(sign)

    async def _activate(k):
        raise relay_client.RelayError("activation_limit_reached")

    monkeypatch.setattr(relay_client, "activate_license", _activate)
    r = client.post("/v1/admin/license", json={"license_key": key}).json()
    assert "already active" in r["message"].lower()
    assert r["status"] == "unactivated"  # community cap until bound


def test_set_license_invalid_key(admin, clean_license, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    r = client.post("/v1/admin/license", json={"license_key": "garbage.notarealkey"}).json()
    assert "invalid" in r["message"].lower()


def test_set_license_change_deactivates_old(admin, clean_license, sign, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(relay_client, "is_available", lambda: True)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: "test-install")
    old = _sub_key(sign)
    task_store.set_platform_setting("license_key", old)
    task_store.set_platform_setting("license_activation_receipt", _receipt(sign, old))
    deactivated = {"k": None}

    async def _deact(k):
        deactivated["k"] = k

    new = sign({"tier": "team", "license_mode": "subscription", "expiry_date": _future(100)})
    new_rec = _receipt(sign, new)

    async def _activate(k):
        return new_rec

    monkeypatch.setattr(relay_client, "deactivate_license", _deact)
    monkeypatch.setattr(relay_client, "activate_license", _activate)
    client.post("/v1/admin/license", json={"license_key": new})
    assert deactivated["k"] == old  # old binding released first
    assert task_store.get_platform_setting("license_activation_receipt") == new_rec


def test_deactivate_clears_binding(admin, clean_license, sign, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(relay_client, "is_available", lambda: True)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: "test-install")
    key = _sub_key(sign)
    task_store.set_platform_setting("license_key", key)
    task_store.set_platform_setting("license_activation_receipt", _receipt(sign, key))
    task_store.set_platform_setting("license_check_status", "active")

    async def _deact(k):
        return None

    monkeypatch.setattr(relay_client, "deactivate_license", _deact)
    r = client.post("/v1/admin/license/deactivate").json()
    assert task_store.get_platform_setting("license_activation_receipt") == ""
    assert r["activation_state"] == "none"


def test_recheck_forces_a_check(admin, clean_license, sign, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(relay_client, "is_available", lambda: True)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: "test-install")
    key = _sub_key(sign)
    task_store.set_platform_setting("license_key", key)
    task_store.set_platform_setting("license_activation_receipt", _receipt(sign, key))
    task_store.set_platform_setting("license_last_check_at", _past(10))
    called = {"n": 0}

    async def _check(k):
        called["n"] += 1
        return {"status": "active"}

    monkeypatch.setattr(relay_client, "license_check", _check)
    r = client.post("/v1/admin/license/recheck").json()
    assert called["n"] == 1 and r["status"] == "valid"


def test_platform_settings_payload_has_2m_fields(admin, clean_license, sign, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(config, "OTODOCK_AIR_GAPPED", False)
    monkeypatch.setattr(relay_client, "is_available", lambda: False)
    key = sign({"tier": "pro", "license_mode": "offline_term", "expiry_date": _future(100)})
    task_store.set_platform_setting("license_key", key)
    data = client.get("/v1/admin/platform-settings").json()
    assert data["license_mode"] == "offline_term"
    assert data["license_status"] == "valid"
    # offline_term is relay-excluded (offline ⇒ no-relay policy) → relay_offered()
    # is False → air_gapped True, even though OTODOCK_AIR_GAPPED is unset.
    assert data["air_gapped"] is True
    assert "license_activation_state" in data and "license_last_check_at" in data


def _off_loop(fn):
    """``fn``, refusing to run on a thread with a running event loop (a
    worker thread has none)."""
    def guarded(*a, **kw):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return fn(*a, **kw)
        raise AssertionError(f"{fn.__name__} ran on the event loop")
    return guarded


def test_settings_and_license_read_the_relay_off_the_loop(admin, clean_license, sign, monkeypatch):
    from api.auth import platform as platform_api
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(config, "OTODOCK_AIR_GAPPED", False)
    monkeypatch.setattr(platform_api, "get_license_key", _off_loop(platform_api.get_license_key))
    for name in ("relay_offered", "is_connected", "api_relay_enabled",
                 "system_relay_active", "is_available"):
        monkeypatch.setattr(relay_client, name, _off_loop(getattr(relay_client, name)))
    data = client.get("/v1/admin/platform-settings").json()
    assert data["has_license_key"] is False
    assert data["air_gapped"] is False and data["otodock_connection"]["air_gapped"] is False
    assert data["otodock_connection"]["connected"] is False
    assert data["otodock_connection"]["active"] is False

    monkeypatch.setattr(relay_client, "is_available", _off_loop(lambda: True))
    monkeypatch.setattr(relay_client, "get_install_id", lambda: "test-install")
    key = _sub_key(sign)
    rec = _receipt(sign, key)

    async def _activate(k):
        return rec

    monkeypatch.setattr(relay_client, "activate_license", _activate)
    r = client.post("/v1/admin/license", json={"license_key": key}).json()
    assert r["activation_state"] == "activated"


def test_mcp_list_surfaces_hosted_for_type_none(admin, monkeypatch):
    # Regression: GET /v1/admin/mcps read `hosted` INSIDE the per_user credential
    # branch, so a type='none' api_key_relay MCP (image-gen) returned hosted=null
    # → the dashboard never got apiKeyRelay → no availability banner /
    # Credentials-source note.
    from services.mcp import mcp_manifest_store, mcp_registry
    m = mcp_registry._parse_manifest(
        config.MCPS_DIR / "custom" / "image-gen-mcp" / "manifest.json"
    )
    if not (m.hosted and m.hosted.api_key_relay):
        pytest.skip("image-gen manifest carries no hosted block in this cut")
    monkeypatch.setitem(mcp_manifest_store._manifests, m.name, m)
    data = client.get("/v1/admin/mcps").json()
    entry = next((x for x in data.get("mcps", []) if x["name"] == m.name), None)
    assert entry is not None
    assert entry["hosted"]["api_key_relay"]["available"] is True


# ---------------------------------------------------------------------------
# A hosted install: OtoDock's service sets the licence, never an admin
# ---------------------------------------------------------------------------

_HOSTED_SENTENCE = "On OtoDock cloud the plan changes on the OtoDock website."


@pytest.mark.parametrize("path", ["/v1/admin/license", "/v1/admin/license/deactivate",
                                  "/v1/admin/license/recheck"])
def test_on_the_cloud_an_admin_cannot_paste_release_or_recheck(admin, clean_license, sign,
                                                               monkeypatch, path):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    called = []

    async def _relay(*_a, **_k):
        called.append(1)

    for name in ("activate_license", "deactivate_license", "license_check"):
        monkeypatch.setattr(relay_client, name, _relay)
    key = sign({"tier": "pro", "license_mode": "offline_term", "expiry_date": _future(100)})
    r = client.post(path, json={"license_key": key})
    assert r.status_code == 403 and r.json()["detail"] == _HOSTED_SENTENCE
    assert L.get_license_key() == "" and called == []


def test_on_the_cloud_the_settings_show_the_plan_without_expiry_or_mode(admin, clean_license,
                                                                       monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    data = client.get("/v1/admin/platform-settings").json()
    assert (data["license_tier"], data["license_max_users"]) == ("free", 1)
    assert data["license_mode"] == "" and data["license_valid_until"] == ""
    assert data["license_status"] == "valid"


@pytest.mark.parametrize("cloud,on_file,expected", [
    (False, "", "seeded"), (False, "kept-key", "kept"), (True, "", "hosted"),
])
def test_the_boot_seed_is_read_on_a_self_hosted_install_alone(clean_license, monkeypatch,
                                                              cloud, on_file, expected):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", cloud)
    monkeypatch.setattr(config, "OTODOCK_LICENSE_KEY", "seed-key")
    if on_file:
        L.set_license_key(on_file)
    assert L.seed_license_key() == expected
    assert L.get_license_key() == {"seeded": "seed-key", "kept": "kept-key", "hosted": ""}[expected]


# ---------------------------------------------------------------------------
# The cloud's licence push: OtoDock's controller, with a key of its own
# ---------------------------------------------------------------------------

_PUSH_KEY = "p" * 40
_INSTALL = "install-under-test"


@pytest.fixture
def hosted(monkeypatch, clean_license):
    """A hosted install whose controller holds the push key; no person is
    signed in. Its peer is one outside client, no hop."""
    from auth import lan_check, rate_limiter
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    monkeypatch.setattr(config, "LICENSE_PUSH_TOKEN", _PUSH_KEY)
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", False)
    monkeypatch.setattr(config, "TRUSTED_PROXIES", [])
    monkeypatch.setattr(relay_client, "get_install_id", lambda: _INSTALL)
    lan_check.reset_state()
    rate_limiter._attempts.clear()
    yield
    rate_limiter._attempts.clear()


def _controller(peer: str = "198.51.100.30", **kw) -> TestClient:
    return TestClient(app, base_url="https://testserver", client=(peer, 40000), **kw)


def _push(token: str, key: str = _PUSH_KEY, peer: str = "198.51.100.30"):
    return _controller(peer).post("/v1/admin/license", json={"license_key": token},
                                  headers={"Authorization": f"Bearer {key}"})


def _cloud(sign, **over) -> str:
    payload = {"deployment": "cloud", "tier": "cloud", "plan": "starter", "install_id": _INSTALL,
               "sequence": 2, "user_limit": 3, "agent_limit": 2, "expiry_date": _future(2)}
    payload.update(over)
    return sign(payload)


def test_a_push_stores_the_licence_and_the_controller_reads_it_back(hosted, sign):
    token = _cloud(sign)
    r = _push(token)
    assert r.status_code == 200, r.text
    answer = {k: v for k, v in r.json().items() if k not in ("people_without_seat", "agents_paused")}
    assert answer == {"status": "stored", "install_id": _INSTALL, "sequence": 2, "plan": "starter",
                      "user_limit": 3, "agent_limit": 2, "expiry_date": r.json()["expiry_date"]}
    assert isinstance(r.json()["people_without_seat"], int) and r.json()["agents_paused"] == 0
    assert L.get_license_key() == token
    lic = L.get_current_license()
    assert (lic.plan, lic.max_users, lic.agent_limit) == ("starter", 3, 2)
    shown = _controller().get("/v1/admin/license", headers={"Authorization": f"Bearer {_PUSH_KEY}"})
    assert shown.status_code == 200 and shown.json()["sequence"] == 2 and shown.json()["plan"] == "starter"


def test_before_the_first_push_the_controller_reads_the_install_id(hosted):
    r = _controller().get("/v1/admin/license", headers={"Authorization": f"Bearer {_PUSH_KEY}"})
    assert r.status_code == 200
    assert r.json() == {"install_id": _INSTALL, "sequence": 0, "plan": "free", "user_limit": 1,
                        "agent_limit": 1, "expiry_date": "", "people_without_seat": 0, "agents_paused": 0}


@pytest.mark.parametrize("make,detail", [
    (lambda sign: "not-a-licence", "This licence is not signed by OtoDock."),
    (lambda sign: sign({"tier": "pro", "license_mode": "offline_term", "expiry_date": _future(9)}),
     "This licence is not a cloud licence."),
    (lambda sign: _cloud(sign, install_id="another-install"), "This licence is for another install."),
    (lambda sign: _cloud(sign, expiry_date=_past(1)), "This licence has expired."),
])
def test_a_push_checks_signature_kind_install_and_expiry(hosted, sign, make, detail):
    r = _push(make(sign))
    assert r.status_code == 409 and r.json()["detail"] == detail
    assert L.get_license_key() == ""


def test_a_push_must_be_newer_than_the_licence_in_force(hosted, sign):
    in_force = _cloud(sign, sequence=5)
    assert _push(in_force).status_code == 200
    older = _push(_cloud(sign, sequence=4))
    assert older.status_code == 409 and older.json()["detail"] == "A newer licence is in force."
    same = _push(_cloud(sign, sequence=5, plan="team"))
    assert same.status_code == 409 and same.json()["detail"] == (
        "This licence has the same number as the one in force.")
    again = _push(in_force)
    assert again.status_code == 200 and again.json()["status"] == "in force"
    assert L.get_license_key() == in_force
    newer = _cloud(sign, sequence=6, plan="team", user_limit=10)
    assert _push(newer).json()["status"] == "stored" and L.get_current_license().max_users == 10


def test_a_licence_on_file_that_cannot_be_read_counts_as_number_zero(hosted, sign):
    L.set_license_key("unreadable")
    assert _push(_cloud(sign, sequence=1)).status_code == 200


@pytest.mark.parametrize("key", ["", "q" * 40])
def test_a_push_without_the_key_is_refused_and_counted(hosted, sign, key):
    from auth import rate_limiter
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    r = _controller().post("/v1/admin/license", json={"license_key": _cloud(sign)}, headers=headers)
    assert r.status_code in (401, 403) and L.get_license_key() == ""
    if key:
        assert r.status_code == 401 and r.json()["detail"] == "The licence push key is missing or wrong."
        assert rate_limiter._attempts[("license_push", "198.51.100.30")]["count"] == 1


def test_wrong_keys_from_one_address_wait(hosted, sign):
    token = _cloud(sign)
    for _ in range(10):
        assert _push(token, key="w" * 40).status_code == 401
    waited = _push(token)
    assert waited.status_code == 429 and waited.headers.get("Retry-After")
    assert L.get_license_key() == ""
    assert _push(token, peer="198.51.100.31").status_code == 200


def test_a_push_with_no_key_set_on_the_install_is_refused(hosted, sign, monkeypatch):
    monkeypatch.setattr(config, "LICENSE_PUSH_TOKEN", "")
    r = _push(_cloud(sign), key="")
    assert r.status_code in (401, 403) and L.get_license_key() == ""
    r = _push(_cloud(sign), key="x" * 40)
    assert r.status_code == 401 and L.get_license_key() == ""


def test_a_push_through_a_hop_or_on_the_internal_listener_is_refused(hosted, sign, monkeypatch):
    monkeypatch.setattr(config, "TRUSTED_PROXIES", ["198.51.100.30"])
    r = _push(_cloud(sign))
    assert r.status_code == 403 and r.json()["detail"] == (
        "A licence is not taken through a proxy or from a session.")
    monkeypatch.setattr(config, "TRUSTED_PROXIES", [])
    monkeypatch.setattr(config, "INTERNAL_LISTENER_PORT", 443)
    r = _push(_cloud(sign))
    assert r.status_code == 403 and L.get_license_key() == ""
    r = _controller().get("/v1/admin/license", headers={"Authorization": f"Bearer {_PUSH_KEY}"})
    assert r.status_code == 403


_HOP = "A licence is not taken through a proxy or from a session."


@pytest.mark.parametrize("forwarded", ["203.0.113.9", "203.0.113.9, 198.51.100.30"])
@pytest.mark.parametrize("method", ["POST", "GET"])
def test_a_call_from_a_trusted_proxy_is_refused_whatever_address_it_forwards(hosted, sign, monkeypatch,
                                                                            forwarded, method):
    """The socket's peer decides: an edge that passes on its caller's
    address is still the edge."""
    from auth import rate_limiter
    monkeypatch.setattr(config, "TRUSTED_PROXIES", ["198.51.100.30"])
    for key in (_PUSH_KEY, "w" * 40):
        r = _controller().request(method, "/v1/admin/license",
                                  json={"license_key": _cloud(sign)} if method == "POST" else None,
                                  headers={"Authorization": f"Bearer {key}", "X-Forwarded-For": forwarded})
        assert r.status_code == 403 and r.json()["detail"] == _HOP, r.text
    assert L.get_license_key() == ""
    assert not [k for k in rate_limiter._attempts if k[0] == "license_push"]


def test_a_call_from_the_docker_gateway_is_refused(hosted, sign, monkeypatch):
    from auth import lan_check
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", True)
    monkeypatch.setattr(lan_check, "_docker_gateway", lambda: "198.51.100.30")
    r = _push(_cloud(sign))
    assert r.status_code == 403 and r.json()["detail"] == _HOP and L.get_license_key() == ""
    assert _push(_cloud(sign), peer="198.51.100.31").status_code == 200


@pytest.mark.parametrize("key", ["", "w" * 40])
def test_the_licence_read_needs_the_key(hosted, sign, key):
    from auth import rate_limiter
    assert _push(_cloud(sign)).status_code == 200
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    r = _controller().get("/v1/admin/license", headers=headers)
    assert r.status_code == 401 and r.json() == {"detail": "The licence push key is missing or wrong."}
    assert rate_limiter._attempts[("license_push", "198.51.100.30")]["count"] == 1


def test_a_licence_expired_by_the_installs_clock_floor_is_refused(hosted, sign):
    """The install's clock never runs back: a licence that expires before
    the latest time the install has seen is expired."""
    from storage import database as task_store
    floor = datetime.now(timezone.utc) + timedelta(days=3)
    task_store.set_platform_setting("license_last_seen_clock", floor.isoformat())
    r = _push(_cloud(sign, expiry_date=_future(2)))
    assert r.status_code == 409 and r.json()["detail"] == "This licence has expired."
    assert _push(_cloud(sign, expiry_date=_future(4))).status_code == 200


def test_a_push_needs_the_key_whatever_cookie_rides_beside_it(hosted, sign, admin):
    r = _push(_cloud(sign), key="w" * 40)
    assert r.status_code == 401 and L.get_license_key() == ""
    r = _controller().post("/v1/admin/license", json={"license_key": _cloud(sign)})
    assert r.status_code == 403 and r.json()["detail"] == _HOSTED_SENTENCE


@pytest.mark.parametrize("cloud", [True, False])
def test_the_master_key_session_tokens_and_person_keys_never_reach_the_push(hosted, sign, monkeypatch, cloud):
    from auth.session_token import create_session_token
    monkeypatch.setattr(config, "OTODOCK_CLOUD", cloud)
    token = _cloud(sign)
    master = _push(token, key=config.API_KEY)
    assert master.status_code == 403 and master.json()["detail"] == (
        "This endpoint is not available to the service key")
    session = _push(token, key=create_session_token("sess-push-1", "agent-x", "admin-x"))
    assert session.status_code == 401
    person = _push(token, key="otok_" + "k" * 40)
    assert person.status_code in (401, 403)
    assert L.get_license_key() == ""


@pytest.mark.asyncio
async def test_of_two_pushes_at_once_one_wins(hosted, sign, monkeypatch):
    """The second push reads the first's number: two licences with the same
    number never both land."""
    import httpx

    real = L.set_license_key

    def _slow(key: str) -> None:
        import time
        time.sleep(0.3)
        real(key)

    monkeypatch.setattr(L, "set_license_key", _slow)
    transport = httpx.ASGITransport(app=app, client=("198.51.100.30", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="https://testserver") as c:
        sends = [c.post("/v1/admin/license", json={"license_key": _cloud(sign, plan=plan)},
                        headers={"Authorization": f"Bearer {_PUSH_KEY}"}) for plan in ("team", "pro")]
        answers = await asyncio.gather(*sends)
    assert sorted(r.status_code for r in answers) == [200, 409]


@pytest.mark.parametrize("token,flaw", [
    ("s" * 31, "is shorter than 32 characters"),
    ("otok_" + "k" * 40, "starts as a person's key does (otok_)"),
    ("good-" + "g" * 40, ""),
])
def test_a_push_key_another_key_could_pass_for_is_ignored(token, flaw):
    assert config.license_push_token_flaw(token) == flaw


def test_the_push_key_is_never_the_master_or_the_metrics_key(monkeypatch):
    monkeypatch.setattr(config, "METRICS_TOKEN", "m" * 40)
    assert config.license_push_token_flaw(config.API_KEY + "x" * 40) == ""
    assert config.license_push_token_flaw("m" * 40) == "is the metrics key"
    monkeypatch.setattr(config, "API_KEY", "a" * 40)
    assert config.license_push_token_flaw("a" * 40) == "is the master key"


@pytest.mark.parametrize("value,kept", [("k" * 40, True), ("short", False), ("otok_" + "k" * 40, False)])
def test_the_settings_file_s_push_key_is_kept_only_when_no_other_key_passes_for_it(tmp_path, value, kept):
    from tests.config.test_config_import_characterization import _import
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.env").write_text(f"OTODOCK_CLOUD=true\nOTODOCK_LICENSE_PUSH_TOKEN={value}\n")
    run = _import(tmp_path, "import json, config\nprint(json.dumps(config.LICENSE_PUSH_TOKEN))")
    assert run.returncode == 0, run.stderr[-4000:]
    assert json.loads(run.stdout.splitlines()[-1]) == (value if kept else "")


@pytest.mark.parametrize("cloud,key,line", [
    (True, "", L.NO_PUSH_KEY_LINE),
    (True, _PUSH_KEY, ""),
    (False, "", ""),
    (False, _PUSH_KEY, "OTODOCK_LICENSE_PUSH_TOKEN is not read on a self-hosted install"),
])
def test_the_start_says_when_the_hosted_switch_has_no_push_key(monkeypatch, cloud, key, line):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", cloud)
    monkeypatch.setattr(config, "LICENSE_PUSH_TOKEN", key)
    assert L.push_key_line() == line


def test_the_start_logs_the_push_key_line():
    import ast
    from pathlib import Path
    tree = ast.parse((Path(__file__).resolve().parents[2] / "startup.py").read_text())
    boot = next(n for n in tree.body
                if isinstance(n, ast.AsyncFunctionDef) and n.name == "_boot_registrations")
    calls = {n.func.attr for n in ast.walk(boot) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
    assert {"seed_license_key", "push_key_line"} <= calls


# ---------------------------------------------------------------------------
# The seats follow the pushed licence (``api/auth/seat_lock.py``)
# ---------------------------------------------------------------------------


def _seat_people(n: int) -> None:
    for i in range(n):
        task_store.upsert_user(f"seat-p{i}", f"seat-p{i}@t.com", f"P{i}", "member")


def test_a_push_runs_the_seat_pass_and_says_what_it_left(hosted, sign):
    _seat_people(4)
    r = _push(_cloud(sign, user_limit=2))
    assert r.status_code == 200, r.text
    held = r.json()["people_without_seat"]
    assert held == task_store.count_users() - 2 and held > 0
    shown = _controller().get("/v1/admin/license", headers={"Authorization": f"Bearer {_PUSH_KEY}"})
    assert shown.json()["people_without_seat"] == held and shown.json()["agents_paused"] == 0


def test_a_failed_pass_answers_503_and_the_same_licence_again_finishes_it(hosted, sign, monkeypatch):
    from api.auth import seat_lock
    _seat_people(4)
    real = seat_lock.reconcile
    calls = []

    async def failing():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("the pass failed")
        return await real()

    monkeypatch.setattr(seat_lock, "reconcile", failing)
    token = _cloud(sign, user_limit=2)
    first = _push(token)
    assert first.status_code == 503 and first.json()["detail"] == (
        "The licence is stored. Applying it failed. Send it again.")
    assert L.get_license_key() == token
    again = _push(token)
    assert again.status_code == 200 and again.json()["status"] == "in force"
    assert again.json()["people_without_seat"] == task_store.count_users() - 2

"""Every control the dashboard hides on a hosted install is refused by the
server there too. The list is the dashboard's own
(``dashboard/src/lib/cloudHidden.json``, which its vitest holds to the
code): each listed setting is refused by the settings PUT and each listed
route by its handler with the flag on, and both answer as before with it
off."""

import ast
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config
from api.auth import _common
from app import app
from auth.providers import UserContext, get_current_user

REPO = Path(__file__).resolve().parents[3]
LIST = REPO / "dashboard" / "src" / "lib" / "cloudHidden.json"
RULE = ("A control the dashboard hides on the cloud lists its settings and routes in "
        "dashboard/src/lib/cloudHidden.json, and the server refuses each.")

pytestmark = pytest.mark.skipif(not LIST.is_file(), reason="the dashboard is not in this tree")

client = TestClient(app)

# A value each setting takes on a self-hosted install, the default's other
# side where one is safe (require_2fa on would hold the admin).
_VALUES = {
    "require_2fa": False, "passkey_login_mode": "second_factor", "password_min_score": "4",
    "password_min_length": "12", "smtp_host": "mail.example", "smtp_port": "2525", "smtp_user": "u",
    "smtp_password": "p", "smtp_from": "a@example.com", "smtp_tls": "false",
    "turnstile_site_key": "0x4AAAAAAAsite", "turnstile_secret_key": "0x4AAAAAAAsecret",
    "session_retention_enabled": False, "session_retention_days": "90",
    "working_files_retention_enabled": False, "working_files_retention_days": "60",
    "offboarded_retention_enabled": False, "offboarded_retention_days": "30",
    "quota_shared_folder_mb": "100", "quota_user_folder_mb": "200",
    "quota_shared_folder_inodes": "1000", "quota_user_folder_inodes": "2000",
}
# Stored encrypted: the settings read says only whether one is set.
_SECRETS = {"smtp_password", "turnstile_secret_key"}


def _hides() -> list[dict]:
    data = json.loads(LIST.read_text()) if LIST.is_file() else {"files": {}}
    return [hide for entry in data["files"].values() for hide in entry["hides"]]


def _settings() -> list[str]:
    return sorted({key for hide in _hides() for key in hide["settings"]})


def _routes() -> list[dict]:
    return [route for hide in _hides() for route in hide["routes"]]


@pytest.fixture(autouse=True)
def _admin():
    async def admin():
        return UserContext(sub="local:admin", email="a@t.com", name="A", role="admin")

    app.dependency_overrides[get_current_user] = admin
    yield
    app.dependency_overrides.pop(get_current_user, None)


def test_every_listed_setting_is_one_the_cloud_manages():
    assert set(_settings()) <= config.CLOUD_MANAGED_KEYS, RULE
    assert set(_VALUES) == config.CLOUD_MANAGED_KEYS


@pytest.mark.parametrize("key", sorted(config.CLOUD_MANAGED_KEYS))
def test_a_managed_setting_is_refused_on_the_cloud_and_written_elsewhere(monkeypatch, key):
    from storage import database as task_store
    before = task_store.get_all_platform_settings()
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    r = client.put("/v1/admin/platform-settings", json={key: _VALUES[key], "company_name": "Refused Co"})
    assert r.status_code == 403 and r.json()["detail"] == _common.CLOUD_MANAGED_SENTENCE, RULE
    assert task_store.get_all_platform_settings() == before, "nothing is written"
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    r = client.put("/v1/admin/platform-settings", json={key: _VALUES[key]})
    assert r.status_code == 200, r.text
    assert task_store.get_all_platform_settings() != before, "something is written"
    shown = client.get("/v1/admin/platform-settings").json()
    if key in _SECRETS:
        assert shown[f"{key}_set"] is True
    else:
        assert str(shown[key]).lower() == str(_VALUES[key]).lower()


def test_the_settings_read_lists_the_managed_keys_on_the_cloud_alone(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    assert set(client.get("/v1/admin/platform-settings").json()["forced_keys"]) >= config.CLOUD_MANAGED_KEYS
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    assert client.get("/v1/admin/platform-settings").json()["forced_keys"] == []


@pytest.mark.parametrize("route", [r for r in _routes() if "proof" not in r], ids=lambda r: r["route"])
def test_a_listed_route_is_refused_on_the_cloud(monkeypatch, route):
    method, path = route["route"].split(" ", 1)
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    r = client.request(method, path, json=route["body"])
    assert r.status_code in (400, 403) and r.json()["detail"] == route["refusal"], RULE


@pytest.mark.parametrize("route", [r for r in _routes() if "proof" in r], ids=lambda r: r["route"])
def test_a_listed_route_proved_elsewhere_names_its_test(route):
    file, name = route["proof"].split("::")
    tree = ast.parse((REPO / "proxy" / file).read_text())
    names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert name in names, f"{route['route']}: {route['proof']} is gone. {RULE}"


@pytest.mark.parametrize("path,body", [
    ("/v1/admin/smtp/test", {"host": "localhost", "port": 1, "user": "", "password": "", "from_addr": "", "tls": False}),
    ("/v1/admin/retention/run-now", {"dry_run": True}),
])
def test_the_two_routes_answer_as_before_on_a_self_hosted_install(monkeypatch, path, body):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    r = client.post(path, json=body)
    assert r.status_code == 200 and r.json().get("detail") != _common.CLOUD_MANAGED_SENTENCE

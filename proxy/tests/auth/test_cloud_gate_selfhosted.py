"""A self-hosted install behaves as before at every door the hosted rules
touch: the hosted flag (``config.OTODOCK_CLOUD``) is off there, and it is
read one way only.

The doors of what is built: the licence routes (a push sent with the
cloud's key, and the licence route's GET), the boot seed and the start's
line, which licence counts, the settings OtoDock cloud manages and the two
routes of their cards, the setup page and the sign-in page's answer, single
sign-on (the provider's groups, no membership read, no email code judged),
a passkey of an account made by single sign-on, the sign-in cookie with its
clear, the share links' cookies and the cookies the Collabora relay strips. A link's app session cookie is
set and cleared through its routes in ``tests/apps/test_app_link_sessions.py``,
on both kinds of install.

One answer changed on purpose: a licence past its grace days no longer
refuses a new agent (``test_a_licence_past_its_grace_days_still_makes_agents``).
"""

import ast
import base64
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import auth.license as L
import config
from api.auth import _common
from app import app
from auth.providers import (
    UserContext,
    create_session_jwt,
    get_current_user,
    session_cookie_name,
)
from services.billing import relay_client
from storage import database as task_store

PROXY = Path(__file__).resolve().parents[2]
_OWNER_PW = "a-Long-and-Strong-pass-9713"
client = TestClient(app)


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


@pytest.fixture(autouse=True)
def _self_hosted(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)

    async def admin():
        return UserContext(sub="local:admin", email="a@t.com", name="A", role="admin")

    app.dependency_overrides[get_current_user] = admin
    L.set_license_key("")
    yield
    app.dependency_overrides.pop(get_current_user, None)
    L.set_license_key("")


@pytest.fixture
def sign(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    sk = Ed25519PrivateKey.generate()
    pub = sk.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    monkeypatch.setattr(L, "_LICENSE_PUBLIC_KEY_B64", _b64u(pub))

    def _sign(payload: dict) -> str:
        pb = json.dumps(payload).encode()
        return _b64u(pb) + "." + _b64u(sk.sign(pb))
    return _sign


def _future(days: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()


def test_an_admins_paste_is_stored_as_before(sign, monkeypatch):
    monkeypatch.setattr(relay_client, "is_available", lambda: False)
    key = sign({"tier": "pro", "license_mode": "offline_term", "expiry_date": _future(100)})
    r = client.post("/v1/admin/license", json={"license_key": key})
    assert r.status_code == 200 and r.json()["status"] == "valid"
    assert L.get_license_key() == key and L.get_current_license().max_users == 15


def test_a_pasted_cloud_licence_gives_nothing(sign, monkeypatch):
    monkeypatch.setattr(relay_client, "is_available", lambda: False)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: "this-install")
    cloud = sign({"deployment": "cloud", "tier": "cloud", "plan": "team", "install_id": "this-install",
                  "sequence": 1, "user_limit": 50, "agent_limit": -1, "expiry_date": _future(2)})
    r = client.post("/v1/admin/license", json={"license_key": cloud})
    assert r.status_code == 200 and "invalid" in r.json()["message"].lower()
    assert (L.get_current_license().tier, L.get_current_license().max_users) == ("community", 5)
    assert relay_client.license_allows_relay() is True


@pytest.mark.parametrize("path", ["/v1/admin/license/deactivate", "/v1/admin/license/recheck"])
def test_release_and_recheck_answer_as_before(monkeypatch, path):
    async def _relay(*_a, **_k):
        return None
    for name in ("deactivate_license", "license_check"):
        monkeypatch.setattr(relay_client, name, _relay)
    r = client.post(path)
    assert r.status_code == 200 and r.json()["status"] == "valid"


def test_the_boot_seed_is_read(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_LICENSE_KEY", "seed-key")
    assert L.seed_license_key() == "seeded" and L.get_license_key() == "seed-key"


def test_every_cloud_managed_setting_is_written_and_none_is_listed_as_managed():
    data = client.get("/v1/admin/platform-settings").json()
    assert data["forced_keys"] == [] and data["cloud"] is False
    r = client.put("/v1/admin/platform-settings",
                   json={"password_min_length": "9", "session_retention_days": "120", "require_2fa": False})
    assert r.status_code == 200
    assert task_store.get_platform_setting("password_min_length") == "9"
    assert task_store.get_platform_setting("session_retention_days") == "120"


def test_the_mail_test_and_the_retention_run_answer_as_before():
    smtp = client.post("/v1/admin/smtp/test", json={"host": "localhost", "port": 1, "user": "",
                                                    "password": "", "from_addr": "", "tls": False})
    run = client.post("/v1/admin/retention/run-now", json={"dry_run": True})
    for r in (smtp, run):
        assert r.status_code == 200 and r.json().get("detail") != _common.CLOUD_MANAGED_SENTENCE


def test_the_cookies_keep_their_names_and_paths():
    from api.sharing import external
    assert session_cookie_name() == "session"
    assert external._cookie_name({"id": "s1"}) == "share_s1"
    assert external._session_cookie_name({"id": "s1"}) == "share_session_s1"
    assert external._cookie_path("tok") == "/s/tok"


_WHEN = re.compile(r"expires=[^;]*")


def _cleared_as_before(key: str, path: str) -> str:
    """The clearing line a self-hosted install has always sent: Starlette's
    clear with no Secure, its date masked (it is the moment's)."""
    from starlette.responses import Response
    response = Response()
    response.delete_cookie(key=key, path=path)
    return _WHEN.sub("expires=*", response.headers["set-cookie"])


def test_the_sign_out_clears_the_cookie_as_before(monkeypatch):
    monkeypatch.setattr(config, "COOKIE_SECURE", True)
    r = client.post("/auth/logout")
    assert r.status_code == 200
    cleared = [_WHEN.sub("expires=*", c) for c in r.headers.get_list("set-cookie") if c.startswith("session=")]
    assert cleared == [_cleared_as_before("session", "/")]


def test_a_sign_in_cookie_under_the_hosted_name_is_not_read():
    app.dependency_overrides.pop(get_current_user, None)
    token = create_session_jwt("user-admin", "admin@test.com", "Admin User", "admin")
    assert TestClient(app, cookies={"__Host-session": token}).get("/auth/me").status_code == 401
    assert TestClient(app, cookies={"session": token}).get("/auth/me").status_code == 200


def test_the_collabora_relay_strips_the_cookies_it_stripped_before():
    from api.media.collabora_proxy import _upstream_cookie
    theirs = "__Host-session=a; __Host-share_x=b; theirs=c"
    assert _upstream_cookie(theirs) == theirs
    ours = "session=a; share_session_x=b; otodock_render=r; pk_handoff=p; __Host-pk_handoff=q"
    assert _upstream_cookie(f"{ours}; share_x=k; theirs=c") == "share_x=k; theirs=c"


_FLAG = "OTODOCK_CLOUD"


def _config_names(tree: ast.Module) -> set[str]:
    """The names the module gives ``config``: its own and each ``as`` name."""
    names = {"config"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.asname for a in node.names if a.name == "config" and a.asname}
    return names


def _is_the_flag(node: ast.AST, config_names: set[str]) -> bool:
    return (isinstance(node, ast.Attribute) and node.attr == _FLAG
            and isinstance(node.value, ast.Name) and node.value.id in config_names)


def _read_at_import(tree: ast.Module, config_names: set[str]) -> list[int]:
    """Lines that read ``config.OTODOCK_CLOUD`` when the module is imported:
    module and class bodies, decorators and default arguments, never a
    function's body."""
    found: list[int] = []

    def visit(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            args = node.args
            for part in [*getattr(node, "decorator_list", []), *args.defaults,
                         *[d for d in args.kw_defaults if d is not None]]:
                visit(part)
            return
        if _is_the_flag(node, config_names):
            found.append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child)
    visit(tree)
    return found


def _second_readers(tree: ast.Module) -> list[tuple[int, str]]:
    """Every way to hold the flag other than ``config.OTODOCK_CLOUD`` read
    when the code runs, by line."""
    config_names = _config_names(tree)
    found = [(n, "read at import") for n in _read_at_import(tree, config_names)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == _FLAG and not _is_the_flag(node, config_names):
            found.append((node.lineno, "read from another module"))
        elif isinstance(node, ast.ImportFrom) and any(a.name == _FLAG for a in node.names):
            found.append((node.lineno, "bound at import"))
    return found


# Two lists fixed at import: the local engines' rows, which a hosted install
# never offers. A test that turns the flag on sees them unchanged.
_KNOWN_AT_IMPORT = {
    ("core/layers/codex/capabilities.py", "*([] if app_config.OTODOCK_CLOUD else ["),
    ("core/layers/direct/layer.py", "*([] if app_config.OTODOCK_CLOUD else ["),
}


def test_the_flag_is_read_one_way():
    """``config.OTODOCK_CLOUD``, read when the code runs, is the flag's only
    reader: no module reads the setting itself, binds the flag at import or
    reads it from elsewhere, so a test that sets it reaches every gate."""
    reads_setting = re.compile(r"""(_cfg\w*|getenv|environ\.get|environ\[)\(?\s*["']OTODOCK_CLOUD["']""")
    found, known = [], set()
    for path in sorted(PROXY.rglob("*.py")):
        rel = path.relative_to(PROXY).as_posix()
        if rel.startswith(("tests/", "venv/")) or "/site-packages/" in rel:
            continue
        text = path.read_text()
        if reads_setting.search(text) and rel != "config_deployment.py":
            found.append(f"{rel}: reads the setting")
        if rel not in ("config.py", "config_deployment.py"):
            lines = text.splitlines()
            for n, why in _second_readers(ast.parse(text)):
                if (rel, lines[n - 1].strip()) in _KNOWN_AT_IMPORT:
                    known.add((rel, lines[n - 1].strip()))
                else:
                    found.append(f"{rel} line {n}: {why}")
    assert found == []
    assert known == _KNOWN_AT_IMPORT, "a known read moved: take it off the list"
    assert re.search(r'_cfg_bool\("OTODOCK_CLOUD"', (PROXY / "config_deployment.py").read_text())


@pytest.mark.parametrize("code,caught", [
    ("HOSTED = config.OTODOCK_CLOUD", True),
    ("class C:\n    hosted = config.OTODOCK_CLOUD", True),
    ("def f(hosted=config.OTODOCK_CLOUD):\n    return hosted", True),
    ("def f(*, hosted=config.OTODOCK_CLOUD):\n    return hosted", True),
    ("import config_deployment\ndef f():\n    return config_deployment.OTODOCK_CLOUD", True),
    ("from config import (\n    COOKIE_SECURE,\n    OTODOCK_CLOUD,\n)", True),
    ("def f():\n    return config.OTODOCK_CLOUD", False),
    ("def f():\n    return lambda: config.OTODOCK_CLOUD", False),
    ("import config as app_config\ndef f():\n    return app_config.OTODOCK_CLOUD", False),
    ("import config as app_config\nHOSTED = app_config.OTODOCK_CLOUD", True),
])
def test_the_one_way_rule_sees_each_second_reader(code, caught):
    assert bool(_second_readers(ast.parse(code))) is caught


# What a route the install does not have answers (a GET of the licence route
# before the cloud's push).
_NOT_FOUND_HEADERS = {
    "content-length": "22", "content-type": "application/json", "cache-control": "private, no-store",
    "x-content-type-options": "nosniff", "referrer-policy": "same-origin", "x-frame-options": "DENY",
    "content-security-policy": "frame-ancestors 'none'",
}


def test_a_licence_push_is_refused_and_the_licence_get_answers_as_before(sign, monkeypatch):
    """The push key is an unknown bearer here: nothing is stored, and the
    licence route has no GET."""
    app.dependency_overrides.pop(get_current_user, None)
    monkeypatch.setattr(config, "LICENSE_PUSH_TOKEN", "p" * 40)
    monkeypatch.setattr(relay_client, "get_install_id", lambda: "this-install")
    cloud = sign({"deployment": "cloud", "tier": "cloud", "plan": "team", "install_id": "this-install",
                  "sequence": 1, "user_limit": 50, "agent_limit": -1, "expiry_date": _future(2)})
    pushed = client.post("/v1/admin/license", json={"license_key": cloud},
                         headers={"Authorization": "Bearer " + "p" * 40})
    assert pushed.status_code == 401 and L.get_license_key() == ""
    for read in (client.get("/v1/admin/license", headers={"Authorization": "Bearer " + "p" * 40}),
                 client.get("/v1/admin/license"), client.head("/v1/admin/license")):
        assert (read.status_code, dict(read.headers)) == (404, _NOT_FOUND_HEADERS)
        assert read.content in (b'{"detail":"Not found"}', b"")
    assert L.push_key_line() == "OTODOCK_LICENSE_PUSH_TOKEN is not read on a self-hosted install"


@pytest.fixture
def no_catalog(monkeypatch):
    from services.community import community_agent_installer, default_agent_assigner

    async def no_install(**_kw):
        return {}

    monkeypatch.setattr(community_agent_installer, "install_from_catalog", no_install)
    monkeypatch.setattr(default_agent_assigner, "assign_default_agents", lambda _sub: None)


def test_the_setup_page_makes_the_owner_of_an_empty_install(no_catalog):
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("SET LOCAL session_replication_role = 'replica'")
        conn.execute("DELETE FROM users")
        conn.commit()
    fresh = TestClient(app)
    assert fresh.get("/auth/config").json()["setup_required"] is True
    r = fresh.post("/auth/setup", json={"email": "Owner@T.com", "password": _OWNER_PW,
                                        "display_name": "Owner"})
    assert r.status_code == 200, r.text
    user = r.json()["user"]
    assert {k: v for k, v in user.items() if k != "sub"} == {
        "email": "owner@t.com", "name": "Owner", "role": "admin", "agents": [], "default_agent": "",
        "display_name": "Owner", "agent_roles": {}, "auth_provider": "local", "totp_enabled": False,
        "is_owner": True, "must_change_password": False}
    assert [c for c in r.headers.get_list("set-cookie") if c.startswith("session=")]
    assert fresh.get("/auth/config").json()["setup_required"] is False
    again = fresh.post("/auth/setup", json={})
    assert again.status_code == 422


def _sso(monkeypatch, sub: str, role: str, claims: dict):
    from unittest.mock import AsyncMock

    from api.auth import identity
    from auth.providers.base import AuthResult
    result = AuthResult(success=True, sub=sub, email=f"{sub}@sso.test", name=sub, display_name=sub,
                        role=role, auth_provider="oidc:company", id_claims=claims, email_verified=True)
    monkeypatch.setattr(identity, "validate_oauth_state", lambda _s: {"purpose": "login"})
    monkeypatch.setattr(identity._oidc_provider, "authenticate", AsyncMock(return_value=result))
    sso = TestClient(app, cookies={identity._oidc_state_cookie_name(): "st"})
    return sso.post("/auth/callback", json={"code": "c", "state": "st"})


def test_single_sign_on_follows_the_providers_group_and_reads_no_membership(monkeypatch, no_catalog):
    from api.auth import admin_users
    task_store.set_platform_setting("require_2fa", "1")
    first = _sso(monkeypatch, "acct-company", "creator", {"amr": ["pwd", "email"]})
    assert first.status_code == 200, first.text
    assert task_store.get_user("acct-company")["role"] == "creator"
    real, applied = admin_users.apply_platform_role_change, []

    async def apply(sub, existing, role, rows_before, actor):
        applied.append((sub, existing["role"], role))
        return await real(sub, existing, role, rows_before, actor)

    monkeypatch.setattr(admin_users, "apply_platform_role_change", apply)
    later = _sso(monkeypatch, "acct-company", "member", {"otodock_membership": {"role": "admin"}})
    assert later.status_code == 200 and task_store.get_user("acct-company")["role"] == "member"
    assert applied == [("acct-company", "creator", "member")]
    assert [c for c in later.headers.get_list("set-cookie") if c.startswith("session=")]


def test_the_setup_makes_the_owners_agents(monkeypatch, caplog):
    from services.community import community_agent_installer, default_agent_assigner
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("SET LOCAL session_replication_role = 'replica'")
        conn.execute("DELETE FROM users")
        conn.commit()
    installs, assigned = [], []

    async def install(**kw):
        installs.append(kw)
        return {}

    monkeypatch.setattr(community_agent_installer, "install_from_catalog", install)
    monkeypatch.setattr(default_agent_assigner, "assign_default_agents", assigned.append)
    caplog.set_level("INFO", logger="otodock")
    r = TestClient(app).post("/auth/setup", json={"email": "o@t.com", "password": _OWNER_PW,
                                                  "display_name": "O"})
    assert r.status_code == 200, r.text
    sub = r.json()["user"]["sub"]
    assert installs == [{"template_slug": "personal-assistant", "target_slug": "personal-assistant",
                         "installer_user_sub": sub, "installer_role": "admin", "consent_all": True}]
    assert assigned == [sub]
    assert "Setup wizard: Personal Assistant installed for new owner: {}" in caplog.messages


def test_the_settings_list_the_forced_keys_alone(monkeypatch):
    monkeypatch.setattr(config, "_FORCED_SETTINGS", {"require_2fa": "1", "company_name": "Forced Co"})
    assert client.get("/v1/admin/platform-settings").json()["forced_keys"] == ["company_name", "require_2fa"]


def test_an_account_made_by_single_sign_on_still_signs_in_by_passkey():
    import asyncio

    from api.auth import identity
    row = task_store.get_user("user-viewer")
    row["auth_provider"] = "oidc:company"
    assert asyncio.run(identity._login_response(row, "local")).status_code == 200


def _carried(sub: str = "", slug: str = "") -> None:
    """A lock or a pause carried by a row (an install moved from the cloud,
    before its first boot clears them)."""
    from storage.agents import agent_store
    from storage.pg import get_conn
    with get_conn() as conn:
        if sub:
            conn.execute("UPDATE users SET seat_locked_at = '2026-12-01T00:00:00+00:00' WHERE sub = %s", (sub,))
        if slug:
            conn.execute("UPDATE agents SET paused_at = '2026-12-01T00:00:00+00:00' WHERE slug = %s", (slug,))
        conn.commit()
    agent_store._invalidate_cache()
    from storage.identity import db_seats
    db_seats.load_paused()


def test_a_seat_lock_a_row_carries_refuses_nobody_here(monkeypatch):
    import asyncio

    from api.agents.chats import sub_can_share_chat
    from api.auth import identity, sign_ins
    from auth.providers import create_session_jwt, user_context_for_sub
    from services.infra import api_key_manager
    from services.phone.phone_identity import tied_user_problem
    from storage.apps import db_apps
    from storage.automation import notification_store
    from storage.identity import credential_store
    app.dependency_overrides.pop(get_current_user, None)
    _carried(sub="user-admin")
    row = task_store.get_user("user-admin")
    cookie = create_session_jwt("user-admin", "admin@test.com", "Admin User", "admin")
    assert TestClient(app, cookies={"session": cookie}).get("/auth/me").status_code == 200
    assert user_context_for_sub("user-admin") is not None
    assert asyncio.run(identity._login_response(row, "local")).status_code == 200
    assert api_key_manager.key_row_refusal({"created_at": _future(-1)}, user=row) == ""
    import time as _time

    from storage.identity import db_sign_ins
    now = int(_time.time())
    db_sign_ins.touch("user-admin", "carried-sign-in", now, now + 3600, "a browser")
    assert "carried-sign-in" in {r["id"] for r in sign_ins.live_rows("user-admin")}
    notification_store.save_push_subscription("user-admin", "android", "carried-token")
    assert [r["subscription_data"] for r in notification_store.get_push_subscriptions("user-admin")] == [
        "carried-token"]
    assert tied_user_problem("user-admin", "any-agent") != "the tied user has no seat on the current plan"
    assert sub_can_share_chat("user-admin", {"user_sub": "user-admin", "agent": "a", "id": "c"}) is True
    assert credential_store._owner_manages("user-admin", "any-agent") is True
    assert db_apps.owner_holds_agent("any-agent", "user-admin") is True


def test_a_pause_a_row_carries_stops_no_agent_here():
    import asyncio

    from core import work_gate
    from services.scheduler import runner, shared
    from storage.agents import agent_store
    from storage.apps import db_apps
    agent_store.create_agent("carried-pause", "Carried")
    _carried(slug="carried-pause")
    assert not L.agent_paused("carried-pause")
    row = {"agent": "carried-pause", "username": "", "owner_sub": "local:admin", "id": "x"}
    assert not db_apps.app_row_dormant(row) and db_apps.dormant_reason(row) == ""
    task = shared.TaskDefinition(id="t", name="T", agent="carried-pause", prompt="p", scope="agent")
    assert asyncio.run(runner._limit_refusal(task)) == ""
    for wake in (False, True):
        for last_step in (False, True):
            assert work_gate.refusal("carried-pause", wake=wake, last_step=last_step) is None


def test_every_door_of_the_seats_answers_as_before_whatever_a_row_carries(monkeypatch, tmp_path):
    """Each door the plan's seats and pauses reach, on a self-hosted install
    whose rows carry a lock and a pause (an install moved from the cloud,
    before its first boot clears them): each gives what it gave before."""
    import asyncio
    from types import SimpleNamespace

    from api.auth import seat_lock
    from api.sharing import external
    from auth.providers import UserContext
    from core.config import task_config_builder
    from core.remote.remote_execution import RemoteExecutionLayer
    from services.agents import offboarding_sessions as offboard
    from services.apps import audience, headless_exec as hx, manifest
    from services.oauth import github_apps
    from services.scheduler import delivery, run_readopt, shared
    from storage.agents import agent_store
    agent_store.create_agent("carried-doors", "Doors")
    task_store.upsert_user("carried-person", "carried@t.com", "carried-person", "member")
    task_store.add_user_agent("carried-person", "carried-doors", "editor", "test")
    _carried(sub="carried-person", slug="carried-doors")
    person = task_store.get_user("carried-person")

    # A restart takes back every session, idle or not (the terminal claim asks the same).
    contexts = {"s-1": SimpleNamespace(username="carried-person", agent="carried-doors", role="editor",
                                       is_external=False)}
    with monkeypatch.context() as m:
        m.setattr("core.session.session_state.get_session_security", contexts.get)
        m.setattr(run_readopt, "_placed_here", lambda ctx, mid: True)
        m.setattr(run_readopt, "_kept_state", lambda sid: (None, 0))
        m.setattr(offboard, "account_left", lambda ctx: False)
        m.setattr(github_apps, "reach_moved", lambda sid: False)
        m.setattr(offboard, "_people", lambda subs, names: (
            {"carried-person": (person, {"carried-doors": "editor"})}, {"carried-person": "carried-person"}))
        assert run_readopt._lost_standing("m1", {"s-1": {}}, stops=False, starts=False) == {}

    # The apps: their page, the approver, a press and a warm-up, a link's page.
    shared_row = {"id": "a-carried", "agent": "carried-doors", "username": "", "owner_sub": "carried-person"}
    admin = UserContext(sub="local:admin", email="a@t.com", name="A", role="admin")
    assert audience.app_access(shared_row, admin) is True
    assert manifest.sub_can_approve_surface("carried-person", shared_row) is True
    assert task_store.dormant_reason(shared_row, visitor=True) == ""
    reached = []

    async def entry(*a, **k):
        reached.append("built")
        raise RuntimeError("stop here")
    monkeypatch.setattr(hx, "manifest_mcps", lambda row: frozenset({"m"}))
    monkeypatch.setattr(hx, "_get_entry", entry)
    action = {"id": "go", "type": "mcp_tool", "mcp": "m", "tool": "t"}
    answer = asyncio.run(hx.execute_app_tool(shared_row, action, {}, reach=hx.FULL))
    assert reached == ["built"] and answer.get("reason") != task_store.APP_PAUSED
    with pytest.raises(RuntimeError):
        asyncio.run(hx.warm(shared_row))
    assert external.link_paused("no-such-link") is False

    # A person's own computer, their own task, a queued message, a stored wake.
    from unittest.mock import MagicMock
    layer = RemoteExecutionLayer(MagicMock())
    machine = {"registered_by": "carried-person", "pairing_scope": "user"}
    monkeypatch.setattr("storage.remote_store.get_remote_machine", lambda mid: machine)
    assert asyncio.run(layer.resolve_machine_sync_identity("m1", "carried-doors")) == (
        "carried-person", "editor")
    own = shared.TaskDefinition(id="t-own", name="Own", agent="carried-doors", prompt="p", scope="user",
                                created_by="carried-person")
    task_config_builder._task_session_reads("carried-doors", own)    # no CreatorNoSeat
    assert L.pause_refusal("carried-doors") is None
    offered: list[str] = []
    monkeypatch.setattr("services.remote.away_day.chat_away", lambda chat: offered.append(chat["id"]))
    asyncio.run(delivery._redeliver_chat({"id": "c-wake", "agent": "carried-doors", "user_sub": ""}))
    assert offered == ["c-wake"]                                     # the sweep goes on past the pause

    # The removals run no pass; the installing doors count nothing.
    async def no_pass(reason):
        raise AssertionError("a self-hosted removal ran the seat pass")
    monkeypatch.setattr(seat_lock, "run", no_pass)
    asyncio.run(seat_lock.after_removal())

    def counted(*a, **k):
        raise AssertionError("a self-hosted installing door counted the agents")
    monkeypatch.setattr(L, "check_agent_count_limit", counted)
    assert L.refuse_new_agents(12) == ""


def test_the_answers_keep_their_fields_and_the_limits_their_words():
    from storage.agents import agent_store
    agent_store.create_agent("kept-fields", "Kept")
    _carried(sub="user-admin", slug="kept-fields")
    users = client.get("/v1/admin/users").json()["users"]
    assert not [u for u in users if {"seat_locked", "seat_locked_at"} & set(u)]
    agents = client.get("/v1/agents?all=true").json()["agents"]
    assert not [a for a in agents if "paused" in a]
    assert "paused_at" not in agent_store.get_agent("kept-fields")
    assert L.seat_limit_refusal(5, 5) == (
        "This install already has 5 users, and its license allows 5. The license in Setup, OtoDock sets the limit.")
    assert L.refuse_new_agents(1000) == ""


def test_a_licence_past_its_grace_days_still_makes_agents(monkeypatch, tmp_path):
    """Changed on purpose: a self-hosted install is limited by its people,
    never by its agents, so a licence past its grace days no longer refuses
    a new agent at the create button (it did, with "Agent limit reached").
    New people are still refused, as before."""
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path)
    expired = L.LicenseInfo(tier="team", max_users=50, status="expired", days_since_expiry=45)
    monkeypatch.setattr(L, "get_current_license", lambda: expired)
    r = client.post("/v1/agents", json={"display_name": "Past The Grace",
                                        "execution_path": "claude-code-cli"})
    assert r.status_code == 200, r.text
    from storage.agents import agent_store
    assert agent_store.agent_exists("past-the-grace")
    assert L.check_seat_limit()[0] is False

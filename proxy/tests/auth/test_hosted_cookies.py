"""A hosted install's sign-in cookie has a name another site cannot set
(``__Host-session``, Secure, Path=/), every reader asks one function for
it, and no old name is read there. A self-hosted install keeps ``session``.
"""

import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.datastructures import MutableHeaders
from starlette.requests import Request

import config
from app import app
from auth import lan_check, rate_limiter
from auth.password import hash_password
from auth.providers import create_session_jwt, local_provider, session_cookie_name
from storage import database as db

PROXY = Path(__file__).resolve().parents[2]
_PW = "correct-horse-battery-staple-77"
_EMAIL = "hosted@t.com"


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", False)
    monkeypatch.setattr(config, "TRUSTED_PROXIES", [])
    lan_check.reset_state()
    rate_limiter._attempts.clear()
    local_provider._tarpitted_until.clear()
    yield
    rate_limiter._attempts.clear()
    local_provider._tarpitted_until.clear()


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    monkeypatch.setattr(config, "COOKIE_SECURE", True)


@pytest.fixture
def self_hosted(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    monkeypatch.setattr(config, "COOKIE_SECURE", False)


def _user() -> str:
    return db.create_local_user(_EMAIL, "H", "H", "member", hash_password(_PW))


def _set_cookies(response) -> list[str]:
    return response.headers.get_list("set-cookie")


def test_the_name_follows_the_flag(monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    assert session_cookie_name() == "__Host-session"
    monkeypatch.setattr(config, "OTODOCK_CLOUD", False)
    assert session_cookie_name() == "session"


@pytest.mark.parametrize("cloud,secure,expected", [
    (True, False, True), (True, True, True), (False, False, False), (False, True, True)])
def test_a_hosted_install_sets_its_cookies_secure_whatever_the_settings_say(cloud, secure, expected):
    assert config.hosted_cookie_secure(cloud, secure) is expected


@pytest.mark.parametrize("cloud", [True, False])
def test_the_settings_file_cannot_turn_a_hosted_installs_secure_cookies_off(tmp_path, cloud):
    import json

    from tests.config.test_config_import_characterization import _import
    (tmp_path / "cfg").mkdir()
    (tmp_path / "cfg" / "config.env").write_text(f"OTODOCK_CLOUD={str(cloud).lower()}\nCOOKIE_SECURE=false\n")
    run = _import(tmp_path, "import json, config\nprint(json.dumps([config.OTODOCK_CLOUD, config.COOKIE_SECURE]))")
    assert run.returncode == 0, run.stderr[-4000:]
    assert json.loads(run.stdout.splitlines()[-1]) == [cloud, cloud]


def test_a_hosted_sign_in_sets_the_hosted_cookie_secure_on_the_root(hosted):
    _user()
    client = TestClient(app, base_url="https://testserver", client=("198.51.100.20", 40000))
    r = client.post("/auth/login/local", json={"email": _EMAIL, "password": _PW})
    assert r.status_code == 200
    sign_in = [c for c in _set_cookies(r) if c.startswith("__Host-session=")]
    assert len(sign_in) == 1 and "Secure" in sign_in[0] and "Path=/" in sign_in[0]
    assert not [c for c in _set_cookies(r) if c.startswith("session=")]
    assert client.get("/auth/me").status_code == 200


def test_a_self_hosted_sign_in_keeps_the_old_cookie(self_hosted):
    _user()
    client = TestClient(app, client=("198.51.100.21", 40000))
    r = client.post("/auth/login/local", json={"email": _EMAIL, "password": _PW})
    assert r.status_code == 200
    assert [c for c in _set_cookies(r) if c.startswith("session=")]
    assert not [c for c in _set_cookies(r) if c.startswith("__Host-")]


def test_a_hosted_install_reads_the_hosted_name_alone(hosted):
    sub = _user()
    token = create_session_jwt(sub, _EMAIL, "H", "member")
    hosted_name = TestClient(app, base_url="https://testserver", cookies={"__Host-session": token})
    assert hosted_name.get("/auth/me").status_code == 200
    old_name = TestClient(app, base_url="https://testserver", cookies={"session": token})
    assert old_name.get("/auth/me").status_code == 401


def test_a_cross_site_write_with_the_hosted_cookie_is_refused(hosted):
    sub = _user()
    token = create_session_jwt(sub, _EMAIL, "H", "member")
    client = TestClient(app, base_url="https://testserver", cookies={"__Host-session": token})
    r = client.put("/v1/users/me/profile", json={"display_name": "X"},
                   headers={"origin": "https://elsewhere.example"})
    assert r.status_code == 403 and r.json()["detail"] == "Cross-site request refused"


def _cleared(response) -> list[str]:
    """The hosted sign-in cookie's clearing lines: each must be Secure on
    the root, or a browser keeps the cookie."""
    lines = [c for c in _set_cookies(response) if c.startswith("__Host-session=")]
    for line in lines:
        assert "Secure" in line and re.search(r"Path=/(;|$)", line), line
        assert re.search(r"[Mm]ax-[Aa]ge=0", line), line
    return lines


def test_the_sign_out_ends_and_clears_the_hosted_cookie(hosted):
    sub = _user()
    token = create_session_jwt(sub, _EMAIL, "H", "member")
    client = TestClient(app, base_url="https://testserver", cookies={"__Host-session": token})
    assert len(_cleared(client.post("/auth/logout"))) == 1
    again = TestClient(app, base_url="https://testserver", cookies={"__Host-session": token})
    assert again.get("/auth/me").status_code == 401


def test_signing_this_browser_out_from_the_list_clears_the_hosted_cookie(hosted):
    _user()
    client = TestClient(app, base_url="https://testserver", client=("198.51.100.22", 40000))
    assert client.post("/auth/login/local", json={"email": _EMAIL, "password": _PW}).status_code == 200
    listed = client.get("/v1/users/me/sign-ins")
    assert listed.status_code == 200, listed.text
    (here,) = [row["id"] for row in listed.json()["sign_ins"] if row["current"]]
    r = client.post(f"/v1/users/me/sign-ins/{here}/sign-out")
    assert r.status_code == 200 and len(_cleared(r)) == 1


def _socket(name: str, token: str):
    from tests.fixtures.ws_dashboard_harness import FakeDashboardWebSocket
    ws = FakeDashboardWebSocket(cookie=None)
    ws.cookies[name] = token
    return ws


def test_the_dashboard_socket_reads_the_hosted_name_alone(hosted):
    from tests.fixtures.ws_dashboard_harness import run_ws_scenario
    from ws.dashboard import DashboardConnection, ws_dashboard_handler
    nobody = create_session_jwt("user-ghost", "g@t.com", "G", "member")

    async def scenario():
        hosted_name, old_name = _socket("__Host-session", nobody), _socket("session", nobody)
        await ws_dashboard_handler(hosted_name)
        await ws_dashboard_handler(old_name)
        assert hosted_name.closed == (4001, "User not found")
        assert old_name.closed == (4001, "No session cookie")
    run_ws_scenario(scenario)
    admin = create_session_jwt("user-admin", "admin@test.com", "Admin User", "admin")
    for name, kept in (("__Host-session", True), ("session", False)):
        conn = DashboardConnection(_socket(name, admin), user_sub="user-admin", user=db.get_user("user-admin"))
        assert conn._revalidate_session() is kept, name


def test_the_api_description_opens_to_the_hosted_cookie_alone(hosted):
    from auth.api_keys import NO_KEY
    token = create_session_jwt("user-admin", "admin@test.com", "Admin User", "admin")
    for name, opens in (("__Host-session", True), ("session", False)):
        r = TestClient(app, base_url="https://testserver", cookies={name: token}).get("/v1/api/openapi.json")
        assert (r.status_code == 401 and r.json()["detail"] == NO_KEY) is not opens, (name, r.status_code)


def _request(path: str, cookie: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
                    "query_string": b"", "headers": [(b"cookie", cookie.encode())],
                    "client": ("127.0.0.1", 40000)})


def test_the_body_cap_counts_the_hosted_cookie_alone(hosted):
    from middleware import credential_state
    token = create_session_jwt("user-admin", "admin@test.com", "Admin User", "admin")
    request = _request("/v1/agents", "")
    assert credential_state(request, {"__Host-session": token}, "/v1/agents") == "valid"
    assert credential_state(request, {"session": token}, "/v1/agents") == "none"


@pytest.mark.asyncio
async def test_a_render_cookie_beside_the_hosted_sign_in_cookie_is_not_the_principal(hosted):
    """A render cookie is judged alone only when no sign-in cookie rides with
    it: on a hosted install that is ``__Host-session``."""
    from auth import render_principal as rp
    from middleware import _render_refusal
    token, jti = rp.mint("app-1", rp.SUB_PREFIX + "app-1", "agent-1")
    try:
        beside = _request("/v1/agents", f"{rp.COOKIE_NAME}={token}; __Host-session=x")
        alone = _request("/v1/agents", f"{rp.COOKIE_NAME}={token}; session=x")
        assert _render_refusal(beside) is None
        assert _render_refusal(alone).status_code == 403
        assert await rp.principal_from_cookie(beside, token) is None
        assert (await rp.principal_from_cookie(alone, token)).render_app == "app-1"
    finally:
        rp.release(jti)


def test_a_stale_hosted_cookie_is_reminted_on_the_way_out(hosted):
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE users SET created_at=%s WHERE sub='user-admin'", ("2020-01-01T00:00:00+00:00",))
        conn.commit()
    stale = create_session_jwt("user-admin", "admin@test.com", "Admin User", "admin", expiry_hours=11,
                               issued_at=int(time.time()) - 10 * 3600)
    for name, reminted in (("__Host-session", True), ("session", False)):
        r = TestClient(app, base_url="https://testserver").get("/auth/config", headers={"Cookie": f"{name}={stale}"})
        assert r.status_code == 200
        assert bool([c for c in _set_cookies(r) if c.startswith("__Host-session=")]) is reminted, name


@pytest.mark.asyncio
async def test_the_editor_relay_reads_the_hosted_cookie_alone(hosted):
    from api.media import collabora_proxy
    token = create_session_jwt("user-admin", "admin@test.com", "Admin User", "admin")
    assert await collabora_proxy._collabora_authorized({}, {"__Host-session": token}) == "user-admin"
    assert await collabora_proxy._collabora_authorized({}, {"session": token}) is None
    assert await collabora_proxy._socket_still_authorized({}, {"__Host-session": token}) is True
    assert await collabora_proxy._socket_still_authorized({}, {"session": token}) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("own", [True, False])
async def test_the_refresh_leaves_a_sign_in_s_own_hosted_cookie(hosted, own):
    """A cookie past half its life is re-minted, unless the response sets the
    sign-in cookie itself (a sign-in's own answer)."""
    import time

    from middleware import _refresh_session_cookie
    old = create_session_jwt("local:someone", _EMAIL, "H", "member", expiry_hours=168,
                             issued_at=int(time.time()) - 100 * 3600)
    state = {"otodock_session_cookie": old, "otodock_session_cookie_checked_at": int(time.time())}
    raw = [(b"set-cookie", b"__Host-session=fresh; Secure; Path=/")] if own else []
    headers = MutableHeaders(raw=raw)
    await _refresh_session_cookie({"path": "/v1/agents", "state": state}, headers, old)
    cookies = headers.getlist("set-cookie")
    if own:
        assert cookies == ["__Host-session=fresh; Secure; Path=/"]
    else:
        assert len(cookies) == 1 and cookies[0].startswith("__Host-session=") and "Secure" in cookies[0]


def test_collabora_never_sees_the_hosted_cookies(hosted):
    from api.media.collabora_proxy import _upstream_cookie
    assert _upstream_cookie("__Host-session=a; otodock_render=r; theirs=c") == "theirs=c"
    assert _upstream_cookie("__Host-share_s1=a; __Host-share_session_s1=b; theirs=c") == "theirs=c"


def test_no_reader_names_the_sign_in_cookie_itself():
    """Every reader asks ``session_cookie_name``: a literal name would read
    the wrong cookie on one kind of install."""
    literal = re.compile(r"""cookies(\.get\(|\[)\s*['"]session['"]|key\s*=\s*['"]session['"]|['"]session=['"]""")
    found = []
    for path in sorted(PROXY.rglob("*.py")):
        rel = path.relative_to(PROXY).as_posix()
        if rel.startswith(("tests/", "venv/")) or "/site-packages/" in rel:
            continue
        found += [f"{rel}:{n}" for n, line in enumerate(path.read_text().splitlines(), 1)
                  if literal.search(line)]
    assert found == []
    for line in ("c = ws.cookies.get('session')", 'c = request.cookies["session"]', "delete_cookie(key = 'session')",
                 "v.startswith('session=')"):
        assert literal.search(line), line

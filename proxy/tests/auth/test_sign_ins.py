"""Where a person is signed in, and what each sign-out ends.

Every event that ends a sign-in ends sign-ins and the access that follows
them (a session's pass, an API key, a running chat, as each event says), and
nothing that a person set up to keep: no event removes a paired computer, a
connected account or a task.

Run: cd proxy && venv/bin/pytest tests/auth/test_sign_ins.py -v
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import app
from auth import session_revocation, token_holder
from auth.password import hash_password
from auth.providers import create_session_jwt
from storage import database as task_store, remote_store
from storage.pg import get_conn

client = TestClient(app)

PERSON = "user-viewer"


def _cookie(sub: str = "user-admin") -> str:
    u = task_store.get_user(sub)
    return create_session_jwt(u["sub"], u["email"], u["name"], u["role"])


@pytest.fixture(autouse=True)
def _fresh():
    session_revocation.reset_for_tests()
    token_holder.reset_for_tests()
    yield
    session_revocation.reset_for_tests()
    token_holder.reset_for_tests()


def _set_up_what_a_person_keeps(sub: str) -> dict:
    """A paired computer, a connected account and a task of ``sub``."""
    machine = remote_store.create_remote_machine(
        machine_id=str(uuid.uuid4()), name=f"laptop-{uuid.uuid4().hex[:6]}",
        registered_by=sub, pairing_scope="user")
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO user_credential_accounts (user_sub, mcp_name, account_label, created_at) "
            "VALUES (%s, %s, %s, %s)",
            (sub, "github-mcp", "work", datetime.now(timezone.utc).isoformat()))
        conn.commit()
    task_id = f"task-{uuid.uuid4().hex[:8]}"
    task_store.create_dynamic_task(task_id, "pa", "daily", "go on", "auto", "scheduled",
                                   "0 9 * * *", None, None, 600, sub)
    return {"machine": machine["id"], "task": task_id}


def _what_a_person_keeps(sub: str, made: dict) -> tuple[bool, bool, bool]:
    with get_conn() as conn:
        account = conn.execute(
            "SELECT 1 FROM user_credential_accounts WHERE user_sub=%s AND mcp_name=%s",
            (sub, "github-mcp")).fetchone()
    return (remote_store.get_remote_machine(made["machine"]) is not None,
            account is not None,
            task_store.get_dynamic_task(made["task"]) is not None)


def _sign_out_here(sub: str) -> None:
    r = client.post("/auth/logout", headers={"Cookie": f"session={_cookie(sub)}"})
    assert r.status_code == 200, r.text


def _admin_signs_out_everywhere(sub: str) -> None:
    r = client.post(f"/v1/admin/users/{sub}/sign-out-everywhere",
                    headers={"Cookie": f"session={_cookie()}"})
    assert r.status_code == 200, r.text


def _role_lowered(sub: str) -> None:
    task_store.update_user_role(sub, "creator")
    r = client.put(f"/v1/admin/users/{sub}/role", json={"role": "member"},
                   headers={"Cookie": f"session={_cookie()}"})
    assert r.status_code == 200, r.text


def _password_changed(sub: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash=%s, auth_provider='local' WHERE sub=%s",
                     (hash_password("an old password of mine 7Q"), sub))
        conn.commit()
    r = client.put("/v1/users/me/password",
                   json={"current_password": "an old password of mine 7Q",
                         "new_password": "a new password of mine 9Z!"},
                   headers={"Cookie": f"session={_cookie(sub)}"})
    assert r.status_code == 200, r.text


def _a_rows_sign_out(sub: str) -> None:
    from api.auth import sign_ins
    asyncio.run(sign_ins.end_sign_in(sub, "a phone of theirs"))


def _everywhere_else(sub: str) -> None:
    r = client.post("/v1/users/me/sign-out-others", headers={"Cookie": f"session={_cookie(sub)}"})
    assert r.status_code == 200, r.text


def _password_changed_answered_yes(sub: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash=%s, auth_provider='local' WHERE sub=%s",
                     (hash_password("an old password of mine 7Q"), sub))
        conn.commit()
    r = client.put("/v1/users/me/password",
                   json={"current_password": "an old password of mine 7Q",
                         "new_password": "a new password of mine 9Z!", "sign_out_others": True},
                   headers={"Cookie": f"session={_cookie(sub)}"})
    assert r.status_code == 200, r.text


EVENTS = {
    "a sign-out on this device": _sign_out_here,
    "an admin's sign out everywhere": _admin_signs_out_everywhere,
    "a lowered platform role": _role_lowered,
    "a password change": _password_changed,
    "a row's sign-out": _a_rows_sign_out,
    "everywhere else": _everywhere_else,
    "a password change answered yes": _password_changed_answered_yes,
}


@pytest.mark.parametrize("event", sorted(EVENTS))
def test_no_sign_out_removes_a_computer_an_account_or_a_task(event):
    made = _set_up_what_a_person_keeps(PERSON)
    assert _what_a_person_keeps(PERSON, made) == (True, True, True)
    EVENTS[event](PERSON)
    assert _what_a_person_keeps(PERSON, made) == (True, True, True)


def test_the_admins_sign_out_everywhere_ends_a_key_made_since_2_0():
    from services.infra import api_key_manager as akm
    from storage.identity import api_key_store
    row, _raw = akm.create_user_key(user_sub=PERSON, name="build server", permissions=["chat"],
                                    agents=[], expires_in_days=7, run_without_asking=False)
    made = datetime.fromtimestamp(time.time() - 60, timezone.utc).isoformat()
    with get_conn() as conn:
        conn.execute("UPDATE user_api_keys SET created_at=%s WHERE id=%s", (made, row["id"]))
        conn.execute("UPDATE users SET created_at=%s WHERE sub=%s",
                     ("2020-01-01T00:00:00+00:00", PERSON))
        conn.commit()
    row = api_key_store.get_user_keys_by_prefix(row["prefix"])[0]
    assert akm.key_row_refusal(row, "user", task_store.get_user(PERSON)) == ""
    _admin_signs_out_everywhere(PERSON)
    assert akm.key_row_refusal(row, "user", task_store.get_user(PERSON)) != ""


# --- What an install from 2.0 sees at its first start of 2.1 -----------------


def _shape_as_2_0() -> None:
    """The database as 2.0 left it: no sign-in table, no floor, no sign-in on
    a push registration, the email's plain index on the raw column."""
    with get_conn() as conn:
        conn.execute("DROP INDEX IF EXISTS uq_users_email")
        conn.execute("DROP INDEX IF EXISTS idx_users_email_lower")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email)")
        conn.execute("DROP TABLE IF EXISTS sign_ins")
        conn.execute("ALTER TABLE users DROP COLUMN IF EXISTS sign_in_floor_at, "
                     "DROP COLUMN IF EXISTS sign_in_floor_keep")
        conn.execute("ALTER TABLE push_subscriptions DROP COLUMN IF EXISTS sign_in_id")
        conn.execute("DELETE FROM platform_settings WHERE key = 'sign_ins_since'")
        conn.commit()
    _close_pools()


def _start_2_1() -> None:
    from storage import schema
    with get_conn() as conn:
        schema.init_schema(conn)
        schema.run_migrations(conn)
        conn.commit()
    _close_pools()


def _close_pools() -> None:
    # A column dropped or added moves the users row's shape: every pooled
    # session's cached plan of a SELECT * is stale, as at a real start before
    # the pool serves anyone.
    from storage import pg
    pg.close_pool(timeout=2.0)


def _iso_ago(seconds: float) -> str:
    return datetime.fromtimestamp(time.time() - seconds, timezone.utc).isoformat()


def test_a_2_0_database_takes_the_sign_in_tables():
    _shape_as_2_0()
    try:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO push_subscriptions (id, user_sub, platform, subscription_data, "
                "created_at, updated_at) VALUES (%s, %s, 'android', 'device-from-2-0', %s, %s)",
                (str(uuid.uuid4()), PERSON, _iso_ago(60), _iso_ago(60)))
            conn.commit()
        _start_2_1()
        _start_2_1()
        with get_conn() as conn:
            assert conn.execute("SELECT count(*) AS n FROM sign_ins").fetchone()["n"] == 0
            row = conn.execute("SELECT sign_in_floor_at, sign_in_floor_keep FROM users "
                               "WHERE sub=%s", (PERSON,)).fetchone()
            push = conn.execute("SELECT sign_in_id FROM push_subscriptions "
                                "WHERE subscription_data='device-from-2-0'").fetchone()
        assert (row["sign_in_floor_at"], row["sign_in_floor_keep"]) == (None, None)
        assert push["sign_in_id"] == ""
    finally:
        _start_2_1()


def test_a_2_0_database_keeps_two_accounts_with_one_email_and_both_sign_in(email_pairs):
    from storage.identity import db_users
    first, second = "the first password 4R!", "the second password 8T!"
    _shape_as_2_0()
    try:
        with get_conn() as conn:
            for sub, email, password in ((PERSON, "Pair@test.com", first),
                                         ("user-admin", "pair@TEST.com", second)):
                conn.execute("UPDATE users SET email=%s, password_hash=%s, auth_provider='local' "
                             "WHERE sub=%s", (email, hash_password(password), sub))
            conn.commit()
        _start_2_1()
        assert sorted(u["sub"] for u in db_users.users_with_email("pair@test.com")) == \
            sorted([PERSON, "user-admin"])
        for password, sub in ((first, PERSON), (second, "user-admin")):
            c = TestClient(app)
            r = c.post("/auth/login/local", json={"email": "PAIR@test.com", "password": password})
            assert r.status_code == 200, r.text
            assert c.get("/auth/me").json()["user"]["sub"] == sub
    finally:
        _start_2_1()


def _a_key_from_before_2_0(sub: str) -> str:
    """A `triggers` key as 1.9 made it: no expiry, made a year ago."""
    from services.infra import api_key_manager as akm
    row, _raw = akm.create_user_key(user_sub=sub, name="webhook", permissions=["triggers"],
                                    agents=[], expires_in_days=7, run_without_asking=False)
    with get_conn() as conn:
        conn.execute("UPDATE user_api_keys SET created_at=%s, expires_at=NULL WHERE id=%s",
                     (_iso_ago(365 * 86400), row["id"]))
        conn.commit()
    return row["prefix"]


def _key_refusal(sub: str, prefix: str) -> str:
    from services.infra import api_key_manager as akm
    from storage.identity import api_key_store
    row = api_key_store.get_user_keys_by_prefix(prefix)[0]
    return akm.key_row_refusal(row, "user", task_store.get_user(sub))


def _what_a_2_0_person_holds(sub: str) -> dict:
    """A cookie, an API key made since 2.0 and a session's pass, each made
    after the person's last password change under 2.0, and a key from before
    2.0."""
    from services.infra import api_key_manager as akm
    from tests.conftest import live_session_token
    row, _raw = akm.create_user_key(user_sub=sub, name="build server", permissions=["chat"],
                                    agents=[], expires_in_days=7, run_without_asking=False)
    with get_conn() as conn:
        conn.execute("UPDATE user_api_keys SET created_at=%s WHERE id=%s",
                     (_iso_ago(3600), row["id"]))
        conn.commit()
    token = live_session_token(str(uuid.uuid4()), "pa", sub, issued_at=int(time.time()) - 60)
    return {"cookie": _cookie(sub), "key": row["prefix"], "pass": token,
            "old key": _a_key_from_before_2_0(sub)}


def _still_holds(sub: str, held: dict) -> tuple[int, str, int, str]:
    return (client.get("/auth/me", headers={"Cookie": f"session={held['cookie']}"}).status_code,
            _key_refusal(sub, held["key"]),
            client.get("/v1/tasks", headers={"Authorization": f"Bearer {held['pass']}"}).status_code,
            _key_refusal(sub, held["old key"]))


def test_no_update_ends_a_sign_in_a_key_or_a_session_pass():
    created, changed = _iso_ago(2 * 86400), _iso_ago(86400)
    with get_conn() as conn:
        # Never changed a password: the password time is the account's creation, no epoch.
        conn.execute("UPDATE users SET created_at=%s, password_hash=%s, auth_provider='local', "
                     "password_changed_at=%s, token_epoch_at=NULL WHERE sub=%s",
                     (created, hash_password("a password of mine 7Q"), created, PERSON))
        # Changed it under 2.0: both timelines at the change.
        conn.execute("UPDATE users SET created_at=%s, password_hash=%s, auth_provider='local', "
                     "password_changed_at=%s, token_epoch_at=%s WHERE sub=%s",
                     (created, hash_password("a password of mine 8R"), changed, changed,
                      "user-viewer2"))
        conn.commit()
    _shape_as_2_0()
    try:
        held = {sub: _what_a_2_0_person_holds(sub) for sub in (PERSON, "user-viewer2")}
        for sub in held:
            assert _still_holds(sub, held[sub]) == (200, "", 200, "")
        _start_2_1()
        _start_2_1()
        token_holder.reset_for_tests()
        for sub in held:
            assert _still_holds(sub, held[sub]) == (200, "", 200, ""), sub
    finally:
        _start_2_1()


def test_a_key_from_before_2_0_ends_at_a_sign_out_everywhere_after_the_update():
    from services.infra import api_key_manager as akm
    with get_conn() as conn:
        # Each changed a password under 2.0, so each has an epoch before the update.
        conn.execute("UPDATE users SET token_epoch_at=%s, password_changed_at=%s "
                     "WHERE sub IN (%s, %s)", (_iso_ago(86400), _iso_ago(86400), PERSON, "user-viewer2"))
        conn.commit()
    _shape_as_2_0()
    try:
        keys = {sub: _a_key_from_before_2_0(sub) for sub in (PERSON, "user-viewer2")}
        _start_2_1()
        assert {sub: _key_refusal(sub, k) for sub, k in keys.items()} == {PERSON: "", "user-viewer2": ""}
        _admin_signs_out_everywhere(PERSON)
        assert _key_refusal(PERSON, keys[PERSON]) == akm.SIGNED_OUT_EVERYWHERE
        assert _key_refusal("user-viewer2", keys["user-viewer2"]) == ""
        _role_lowered("user-viewer2")
        assert _key_refusal("user-viewer2", keys["user-viewer2"]) == akm.SIGNED_OUT_EVERYWHERE
        assert akm.SIGNED_OUT_EVERYWHERE == "This key ended when its account was signed out everywhere."
    finally:
        _start_2_1()


# --- A sign-in's row --------------------------------------------------------

CHROME_WINDOWS = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


@pytest.fixture
def uses(monkeypatch):
    """The sign-in uses the cookie branch starts, run by the test: the test
    client ends its loop with each answer, before a spawned job would."""
    import core.background
    pending: list = []
    monkeypatch.setattr(core.background, "spawn", lambda coro, **kw: pending.append(coro))

    def run_all() -> int:
        n = len(pending)
        while pending:
            asyncio.run(pending.pop(0))
        return n
    return run_all


def _rows(sub: str = PERSON) -> list[dict]:
    from storage.identity import db_sign_ins
    return db_sign_ins.rows_of(sub)


def _use(cookie: str, user_agent: str = CHROME_WINDOWS) -> int:
    return client.get("/auth/me", headers={"Cookie": f"session={cookie}",
                                           "User-Agent": user_agent}).status_code


def _cookie_from_2_0(sub: str) -> str:
    """A cookie a 2.0 server minted: a sign-in id, and no row here."""
    return _cookie(sub)


def _mint_as_the_login_does(sub: str, provider: str) -> str:
    from api.auth import identity
    response = asyncio.run(identity._login_response(task_store.get_user(sub), provider))
    for header in response.raw_headers:
        if header[0] == b"set-cookie" and header[1].startswith(b"session="):
            return header[1].split(b";")[0].split(b"=", 1)[1].decode()
    raise AssertionError("no session cookie")


def test_every_kind_of_sign_in_joins_the_list_at_its_first_use(uses):
    cookies = {
        "a password or a passkey": _mint_as_the_login_does(PERSON, "local"),
        "single sign-on": _mint_as_the_login_does(PERSON, "oidc:company"),
        "the setup's first admin": _cookie(PERSON),
        "a sign-in made under 2.0": _cookie_from_2_0(PERSON),
    }
    assert _rows() == []
    for cookie in cookies.values():
        assert _use(cookie) == 200
    assert uses() == len(cookies)
    rows = _rows()
    assert len(rows) == len(cookies)
    assert {r["device"] for r in rows} == {"Chrome on Windows"}
    # A second use within the minutes writes nothing.
    assert _use(cookies["single sign-on"]) == 200
    assert uses() == 0


def test_a_deleted_person_writes_no_row(uses):
    from storage.identity import db_sign_ins
    cookie = _cookie("user-viewer2")
    assert _use(cookie) == 200
    with get_conn() as conn:
        conn.execute("DELETE FROM users WHERE sub=%s", ("user-viewer2",))
        conn.commit()
    uses()
    assert _rows("user-viewer2") == []
    # Nothing to hang a row on, and nothing fails: a sign-in used while its
    # person is deleted writes no row and raises no error.
    assert db_sign_ins.touch("user-viewer2", "a-late-use", 1, 2, "") is False


def _row(sign_in_id: str, *, iat: int, exp: int, last_used: str, sub: str = PERSON) -> None:
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO sign_ins (id, user_sub, device, created_at, last_used_at, iat, exp) "
            "VALUES (%s, %s, 'Chrome on Windows', %s, %s, %s, %s)",
            (sign_in_id, sub, last_used, last_used, iat, exp))
        conn.commit()


def _backdate_person(sub: str = PERSON) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET created_at=%s WHERE sub=%s", (_iso_ago(30 * 86400), sub))
        conn.commit()


def test_the_list_shows_only_what_a_cookie_would_pass():
    from api.auth import sign_ins
    _backdate_person()
    now = int(time.time())
    for name in ("live", "denied", "before the epoch"):
        _row(name, iat=now - 600, exp=now + 86400, last_used=_iso_ago(60))
    session_revocation.revoke({"jti": "denied", "exp": now + 86400}, lifetime_s=86400)
    with get_conn() as conn:
        conn.execute("UPDATE sign_ins SET iat=%s WHERE id='before the epoch'", (now - 7200,))
        conn.execute("UPDATE users SET token_epoch_at=%s WHERE sub=%s", (_iso_ago(3600), PERSON))
        conn.commit()
    assert [r["id"] for r in sign_ins.live_rows(PERSON)] == ["live"]
    # The dead rows went as they were read.
    assert [r["id"] for r in _rows()] == ["live"]


def test_the_list_keeps_a_live_sign_in_after_the_lifetime_is_shortened():
    from api.auth import sign_ins
    _backdate_person()
    now = int(time.time())
    # Minted under seven days, last used two days ago: its cookie lives five more.
    _row("phone", iat=now - 2 * 86400, exp=now + 5 * 86400, last_used=_iso_ago(2 * 86400))
    task_store.set_platform_setting("jwt_expiry_hours", "24")
    assert [r["id"] for r in sign_ins.live_rows(PERSON)] == ["phone"]
    # One whose cookie lapsed goes.
    _row("old tablet", iat=now - 9 * 86400, exp=now - 2 * 86400, last_used=_iso_ago(3 * 86400))
    assert [r["id"] for r in sign_ins.live_rows(PERSON)] == ["phone"]


def test_a_new_sign_in_removes_the_persons_lapsed_rows(uses):
    _backdate_person()
    now = int(time.time())
    _row("lapsed", iat=now - 20 * 86400, exp=now - 13 * 86400, last_used=_iso_ago(13 * 86400))
    assert _use(_cookie(PERSON)) == 200
    uses()
    assert "lapsed" not in [r["id"] for r in _rows()]
    assert len(_rows()) == 1


@pytest.mark.parametrize(("user_agent", "label"), [
    (CHROME_WINDOWS, "Chrome on Windows"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
     "Version/18.1 Safari/605.1.15", "Safari on Mac"),
    ("Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0", "Firefox on Linux"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
     "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0", "Edge on Windows"),
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
     "Chrome/131.0.6778.39 Mobile Safari/537.36", "Chrome on Android"),
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8 Build/AP2A; wv) AppleWebKit/537.36 (KHTML, like Gecko) "
     "Version/4.0 Chrome/131.0.6778.39 Mobile Safari/537.36", "OtoDock app on Android"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
     "Mobile/15E148", "OtoDock app on iPhone"),
    ("Mozilla/5.0 (iPad; CPU OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
     "Mobile/15E148", "OtoDock app on iPad"),
    # The iOS app on a Mac: an Apple web view with no Safari token.
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko)",
     "OtoDock app on Mac"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
     "Version/18.1 Mobile/15E148 Safari/604.1", "Safari on iPhone"),
    # An iPad that asks for the desktop site reads as a Mac: a hint, it decides nothing.
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
     "Version/18.1 Safari/605.1.15", "Safari on Mac"),
    ("Mozilla/5.0 (X11; CrOS x86_64 14541.0.0) AppleWebKit/537.36 (KHTML, like Gecko) "
     "Chrome/131.0.0.0 Safari/537.36", "Chrome on ChromeOS"),
    ("curl/8.5.0", "A program"),
    ("", "A program"),
    ("Mozilla/5.0 " + "x" * 5000, "A browser"),
])
def test_a_sign_ins_device_is_a_label_from_a_closed_set(user_agent, label):
    from storage.identity.db_sign_ins import device_label
    assert device_label(user_agent) == label


def test_no_payload_carries_the_sign_in_floor():
    with get_conn() as conn:
        conn.execute("UPDATE users SET sign_in_floor_at=%s, sign_in_floor_keep=%s WHERE sub=%s",
                     (int(time.time()), "kept-sign-in", PERSON))
        conn.commit()
    listed = client.get("/v1/admin/users", headers={"Cookie": f"session={_cookie()}"}).json()["users"]
    me = client.get("/auth/me", headers={"Cookie": f"session={_cookie(PERSON)}"}).json()
    for payload in (next(u for u in listed if u["sub"] == PERSON), me):
        assert "kept-sign-in" not in str(payload)
        assert not {"sign_in_floor_at", "sign_in_floor_keep"} & set(payload)


# --- What each sign-out ends ---------------------------------------------------


def _older(sub: str, *, jti: str | None = None, age_s: int = 60) -> str:
    """A cookie of ``sub`` issued ``age_s`` ago."""
    from auth import tokens
    payload = tokens.decode(_cookie(sub), tokens.SIGN_IN)
    now = int(time.time())
    return tokens.mint(tokens.SIGN_IN, {**payload, "iat": now - age_s, "exp": now + 7200,
                                        "jti": jti or payload["jti"]})


def _id(cookie: str) -> str:
    from auth import tokens
    return tokens.decode(cookie, tokens.SIGN_IN)["jti"]


def _me_status(cookie: str) -> int:
    return client.get("/auth/me", headers={"Cookie": f"session={cookie}"}).status_code


def _end_others(sub: str, keep: str) -> int:
    from api.auth import sign_ins
    return asyncio.run(sign_ins.end_other_sign_ins(sub, keep))


def _end_one(sub: str, sign_in_id: str) -> None:
    from api.auth import sign_ins
    asyncio.run(sign_ins.end_sign_in(sub, sign_in_id))


def _a_key_and_a_pass(sub: str) -> dict:
    return _what_a_2_0_person_holds(sub)


def test_a_sign_in_renewed_while_the_press_reads_the_rows_is_ended(monkeypatch):
    import types

    from api.auth import sign_ins
    from storage.identity import db_sign_ins
    _backdate_person()
    base = int(time.time()) - 20
    clock = [float(base)]
    monkeypatch.setattr(sign_ins, "time", types.SimpleNamespace(time=lambda: clock[0],
                                                                monotonic=time.monotonic))
    pressed, unlisted = _older(PERSON), _older(PERSON)
    renewed: dict[str, str] = {}
    read = db_sign_ins.rows_of

    def _slow_read(sub):
        # The read takes three seconds, and the unlisted browser renews its
        # cookie two seconds into it.
        clock[0] = base + 3
        u = task_store.get_user(PERSON)
        renewed["cookie"] = create_session_jwt(PERSON, u["email"], u["name"], u["role"], jti=_id(unlisted),
                                               issued_at=base + 2)
        return read(sub)
    monkeypatch.setattr(db_sign_ins, "rows_of", _slow_read)
    _end_others(PERSON, _id(pressed))
    assert _me_status(renewed["cookie"]) == 401
    assert _me_status(pressed) == 200


def test_a_cookie_issued_two_seconds_before_the_press_is_ended():
    _backdate_person()
    pressed, unlisted = _older(PERSON), _older(PERSON, age_s=2)
    _end_others(PERSON, _id(pressed))
    assert _me_status(unlisted) == 401
    assert _me_status(pressed) == 200


def test_everywhere_else_holds_in_memory_when_its_write_fails(monkeypatch):
    from storage.identity import db_sign_ins
    _backdate_person()
    pressed, unlisted = _older(PERSON), _older(PERSON)

    def _fails(*_a, **_kw):
        raise RuntimeError("the database is gone")
    monkeypatch.setattr(db_sign_ins, "end_others", _fails)
    with pytest.raises(RuntimeError):
        _end_others(PERSON, _id(pressed))
    assert _me_status(unlisted) == 401
    assert _me_status(pressed) == 200


def test_everywhere_else_ends_a_sign_in_that_has_no_row():
    _backdate_person()
    pressed, unlisted = _older(PERSON), _older(PERSON)
    assert _rows() == []
    _end_others(PERSON, _id(pressed))
    assert _me_status(unlisted) == 401
    assert _me_status(pressed) == 200


def test_everywhere_else_keeps_the_sign_in_that_pressed_it():
    from auth.providers import create_session_jwt as mint
    _backdate_person()
    pressed = _older(PERSON, age_s=3 * 86400)
    _end_others(PERSON, _id(pressed))
    assert _me_status(pressed) == 200
    # Its re-mint (the sliding refresh keeps the id) passes too.
    u = task_store.get_user(PERSON)
    again = mint(PERSON, u["email"], u["name"], u["role"], jti=_id(pressed),
                 issued_at=int(time.time()) - 1)
    assert _me_status(again) == 200


def test_everywhere_else_ends_no_key_no_pass_and_no_chat(monkeypatch):
    from services.agents import offboarding_sessions
    closed: list[str] = []

    async def _close(sub, *a, **kw):
        closed.append(sub)
        return 0
    monkeypatch.setattr(offboarding_sessions, "close_person_sessions", _close)
    _backdate_person()
    held = _a_key_and_a_pass(PERSON)
    epoch = task_store.get_user(PERSON)["token_epoch_at"]
    _end_others(PERSON, _id(_older(PERSON)))
    token_holder.reset_for_tests()
    assert _still_holds(PERSON, {**held, "cookie": _cookie(PERSON)})[1:] == ("", 200, "")
    assert task_store.get_user(PERSON)["token_epoch_at"] == epoch
    assert closed == []


def test_a_rows_sign_out_ends_no_key_and_no_pass():
    _backdate_person()
    held = _a_key_and_a_pass(PERSON)
    gone, other = _older(PERSON), _older(PERSON)
    _end_one(PERSON, _id(gone))
    token_holder.reset_for_tests()
    assert _me_status(gone) == 401
    assert _me_status(other) == 200
    assert _still_holds(PERSON, {**held, "cookie": other})[1:] == ("", 200, "")


def test_a_sign_in_made_in_the_seconds_after_the_floor_passes():
    _backdate_person()
    _end_others(PERSON, "")
    # A sign-in right after a reset answered yes: the same second or later.
    assert _me_status(_cookie(PERSON)) == 200


def test_a_listed_sign_in_re_minted_during_the_press_stays_ended():
    from auth.providers import create_session_jwt as mint
    _backdate_person()
    other = _older(PERSON)
    now = int(time.time())
    _row(_id(other), iat=now - 60, exp=now + 7200, last_used=_iso_ago(30))
    _end_others(PERSON, _id(_older(PERSON)))
    # A request of the other browser checked just before the press answers
    # with a re-mint dated to the press's own second: the floor lets that
    # second pass, the denylist does not.
    u = task_store.get_user(PERSON)
    again = mint(PERSON, u["email"], u["name"], u["role"], jti=_id(other), issued_at=now)
    assert _me_status(again) == 401


def test_the_floor_survives_a_restart():
    _backdate_person()
    pressed, other = _older(PERSON), _older(PERSON)
    _end_others(PERSON, _id(pressed))
    session_revocation.reset_for_tests()
    session_revocation.load()
    assert _me_status(other) == 401
    assert _me_status(pressed) == 200


def test_a_sign_out_not_saved_says_so_and_holds_in_memory(monkeypatch):
    from storage.identity import db_sign_ins

    def _down(*a, **kw):
        raise RuntimeError("the database is away")
    monkeypatch.setattr(db_sign_ins, "end_one", _down)
    _backdate_person()
    gone = _older(PERSON)
    with pytest.raises(RuntimeError):
        _end_one(PERSON, _id(gone))
    assert _me_status(gone) == 401


def test_a_sign_out_removes_that_devices_push_registration_alone():
    from storage.automation import notification_store as ns
    _backdate_person()
    phone, laptop = _older(PERSON), _older(PERSON)
    ns.save_push_subscription(PERSON, "android", "the phone", sign_in_id=_id(phone))
    ns.save_push_subscription(PERSON, "web", "the laptop", sign_in_id=_id(laptop))
    ns.save_push_subscription(PERSON, "android", "a 2.0 registration")
    _end_one(PERSON, _id(phone))

    def _left() -> set[str]:
        return {s["subscription_data"] for s in ns.get_push_subscriptions(PERSON)}
    assert _left() == {"the laptop", "a 2.0 registration"}
    # "Everywhere else" keeps the kept sign-in's registration alone.
    _end_others(PERSON, _id(laptop))
    assert _left() == {"the laptop"}


def test_a_push_registration_names_the_sign_in_that_made_it():
    from storage.automation import notification_store as ns
    phone = _cookie(PERSON)
    r = client.post("/v1/push/subscribe", json={"platform": "android", "subscription_data": "fcm-1"},
                    headers={"Cookie": f"session={phone}"})
    assert r.status_code == 200, r.text
    assert "sign_in_id" not in r.json()["subscription"]
    assert [s["sign_in_id"] for s in ns.get_push_subscriptions(PERSON)] == [_id(phone)]
    # The same device under a new sign-in takes the new one.
    again = _cookie(PERSON)
    client.post("/v1/push/subscribe", json={"platform": "android", "subscription_data": "fcm-1"},
                headers={"Cookie": f"session={again}"})
    assert [s["sign_in_id"] for s in ns.get_push_subscriptions(PERSON)] == [_id(again)]


# --- Who may end whose sign-in ---------------------------------------------------


def _listed(cookie: str, path: str = "/v1/users/me/sign-ins"):
    return client.get(path, headers={"Cookie": f"session={cookie}"})


def _with_rows(*cookies: str, sub: str = PERSON) -> None:
    now = int(time.time())
    for cookie in cookies:
        _row(_id(cookie), iat=now - 60, exp=now + 7200, last_used=_iso_ago(30), sub=sub)


def test_the_list_names_each_sign_in_by_a_hash_and_marks_this_device():
    _backdate_person()
    here, there = _older(PERSON), _older(PERSON)
    _with_rows(here, there)
    body = _listed(here).json()
    assert set(body) == {"sign_ins"}
    assert sorted(r["current"] for r in body["sign_ins"]) == [False, True]
    assert {_id(here), _id(there)}.isdisjoint(r["id"] for r in body["sign_ins"])
    assert all(r["device"] == "Chrome on Windows" for r in body["sign_ins"])


def test_a_persons_sign_in_is_ended_by_that_person_alone():
    from api.auth.sign_ins import row_ref
    _backdate_person()
    _backdate_person("user-viewer2")
    mine = _older(PERSON)
    _with_rows(mine)
    other = _cookie("user-viewer2")
    r = client.post(f"/v1/users/me/sign-ins/{row_ref(_id(mine))}/sign-out",
                    headers={"Cookie": f"session={other}"})
    assert r.status_code == 404 and r.json()["detail"] == "This browser or app was already signed out."
    assert _me_status(mine) == 200
    assert [x["id"] for x in _rows()] == [_id(mine)]
    # Its own person ends it.
    here = _cookie(PERSON)
    r = client.post(f"/v1/users/me/sign-ins/{row_ref(_id(mine))}/sign-out",
                    headers={"Cookie": f"session={here}"})
    assert r.status_code == 200, r.text
    assert _me_status(mine) == 401
    assert _me_status(here) == 200


def test_signing_this_device_out_from_its_row_clears_its_cookie():
    from api.auth.sign_ins import row_ref
    _backdate_person()
    here = _older(PERSON)
    _with_rows(here)
    r = client.post(f"/v1/users/me/sign-ins/{row_ref(_id(here))}/sign-out",
                    headers={"Cookie": f"session={here}"})
    assert r.status_code == 200
    assert 'session=""' in r.headers.get("set-cookie", "") or "Max-Age=0" in r.headers.get("set-cookie", "")
    assert _me_status(here) == 401


def _every_sign_in_route(ref: str) -> list[tuple[str, str]]:
    return [("get", "/v1/users/me/sign-ins"),
            ("post", f"/v1/users/me/sign-ins/{ref}/sign-out"),
            ("post", "/v1/users/me/sign-out-others"),
            ("get", f"/v1/admin/users/{PERSON}/sign-ins"),
            ("post", f"/v1/admin/users/{PERSON}/sign-ins/{ref}/sign-out"),
            ("post", f"/v1/admin/users/{PERSON}/sign-out-everywhere")]


def test_no_bearer_lists_or_ends_a_sign_in():
    import config
    from api.auth.sign_ins import row_ref
    from services.infra import api_key_manager as akm
    from tests.conftest import live_session_token
    _backdate_person()
    kept = _older(PERSON)
    _with_rows(kept)
    _row_, key = akm.create_user_key(user_sub="user-admin", name="k", permissions=["chat"],
                                     agents=[], expires_in_days=7, run_without_asking=False)
    bearers = {
        "a session's pass": live_session_token(str(uuid.uuid4()), "pa", "user-admin"),
        "an API key": key,
        "the master key": config.API_KEY,
    }
    for name, bearer in bearers.items():
        for method, path in _every_sign_in_route(row_ref(_id(kept))):
            r = getattr(client, method)(path, headers={"Authorization": f"Bearer {bearer}"})
            assert r.status_code in (401, 403), (name, path, r.status_code)
    assert _me_status(kept) == 200
    assert [x["id"] for x in _rows()] == [_id(kept)]


def test_the_sign_in_routes_take_a_dashboard_sign_in():
    from fastapi import HTTPException

    from api.auth import sign_ins
    from auth.providers import UserContext
    # A principal that is no bearer and carries no sign-in (the render
    # drawing a page as a person): refused.
    drawn = UserContext(sub=PERSON, email="viewer@test.com", name="Viewer", role="member",
                        render_app="an-app", render_person=True)
    with pytest.raises(HTTPException) as refused:
        sign_ins._signed_in(drawn)
    assert refused.value.status_code == 403


def _make_owner(sub: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET is_owner=FALSE")
        conn.execute("UPDATE users SET is_owner=TRUE WHERE sub=%s", (sub,))
        conn.commit()


def test_an_admin_ends_one_sign_in_but_not_the_owners():
    from api.auth.sign_ins import row_ref
    _backdate_person()
    phone, laptop = _older(PERSON), _older(PERSON)
    _with_rows(phone, laptop)
    admin = _cookie()
    r = client.post(f"/v1/admin/users/{PERSON}/sign-ins/{row_ref(_id(phone))}/sign-out",
                    headers={"Cookie": f"session={admin}"})
    assert r.status_code == 200, r.text
    assert _me_status(phone) == 401
    assert _me_status(laptop) == 200
    # A member is no admin.
    r = client.post(f"/v1/admin/users/{PERSON}/sign-ins/{row_ref(_id(laptop))}/sign-out",
                    headers={"Cookie": f"session={_cookie('user-viewer2')}"})
    assert r.status_code == 403
    # The owner's sign-ins are out of reach of an admin who is not the owner.
    _make_owner(PERSON)
    r = client.post(f"/v1/admin/users/{PERSON}/sign-ins/{row_ref(_id(laptop))}/sign-out",
                    headers={"Cookie": f"session={admin}"})
    assert r.status_code == 403
    assert _me_status(laptop) == 200


def test_an_admin_who_is_not_the_owner_reads_no_list_of_the_owners():
    _backdate_person()
    _with_rows(_older(PERSON))
    admin = _cookie()
    assert len(_listed(admin, f"/v1/admin/users/{PERSON}/sign-ins").json()["sign_ins"]) == 1
    _make_owner(PERSON)
    assert _listed(admin, f"/v1/admin/users/{PERSON}/sign-ins").status_code == 403
    # The owner reads their own.
    _make_owner("user-admin")
    assert _listed(admin, "/v1/admin/users/user-admin/sign-ins").status_code == 200


def test_everywhere_else_by_its_route_keeps_this_browser():
    _backdate_person()
    here, there = _older(PERSON), _older(PERSON)
    r = client.post("/v1/users/me/sign-out-others", headers={"Cookie": f"session={here}"})
    assert r.status_code == 200, r.text
    assert _me_status(there) == 401
    assert _me_status(here) == 200


def test_a_sign_out_that_was_not_saved_answers_503(monkeypatch):
    from api.auth.sign_ins import row_ref
    from storage.identity import db_sign_ins

    def _down(*a, **kw):
        raise RuntimeError("the database is away")
    monkeypatch.setattr(db_sign_ins, "end_one", _down)
    monkeypatch.setattr(db_sign_ins, "end_others", _down)
    _backdate_person()
    here, there = _older(PERSON), _older(PERSON)
    _with_rows(there)
    r = client.post(f"/v1/users/me/sign-ins/{row_ref(_id(there))}/sign-out",
                    headers={"Cookie": f"session={here}"})
    # The end holds in memory until a restart: the person finishes it with the
    # act whose write is the floor (the admin, with the epoch).
    assert r.status_code == 503 and r.json()["detail"] == \
        "The sign-out was not saved. Press Sign out everywhere else."
    r = client.post(f"/v1/admin/users/{PERSON}/sign-ins/{row_ref(_id(there))}/sign-out",
                    headers={"Cookie": f"session={_cookie()}"})
    assert r.status_code in (404, 503)
    _with_rows(there)
    session_revocation.reset_for_tests()
    r = client.post(f"/v1/admin/users/{PERSON}/sign-ins/{row_ref(_id(there))}/sign-out",
                    headers={"Cookie": f"session={_cookie()}"})
    assert r.status_code == 503 and r.json()["detail"] == \
        "The sign-out was not saved. Press Sign Out Everywhere."
    r = client.post("/v1/users/me/sign-out-others", headers={"Cookie": f"session={here}"})
    assert r.status_code == 503 and r.json()["detail"] == "The sign-out was not saved. Try again."


# --- A password set and its question -------------------------------------------

PASSWORD = "an old password of mine 7Q"
NEW_PASSWORD = "a new password of mine 9Z!"


def _password_person(sub: str = PERSON) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash=%s, auth_provider='local', created_at=%s, "
                     "password_changed_at=%s WHERE sub=%s",
                     (hash_password(PASSWORD), _iso_ago(30 * 86400), _iso_ago(30 * 86400), sub))
        conn.commit()


def _reset_link(sub: str) -> str:
    from auth import tokens
    return tokens.mint(tokens.PASSWORD_RESET, {"sub": sub, "purpose": "password_reset"}, ttl_s=3600)


def _change(cookie: str, **body) -> int:
    return client.put("/v1/users/me/password",
                      json={"current_password": PASSWORD, "new_password": NEW_PASSWORD, **body},
                      headers={"Cookie": f"session={cookie}"}).status_code


def _reset_by_link(**body) -> int:
    return client.post("/auth/reset-password",
                       json={"token": _reset_link(PERSON), "new_password": NEW_PASSWORD, **body}
                       ).status_code


def _reset_by_admin(**body) -> int:
    return client.post(f"/v1/admin/users/{PERSON}/reset-password", json=body or None,
                       headers={"Cookie": f"session={_cookie()}"}).status_code


def _reset_by_command_line() -> None:
    import io

    import admin_cli
    assert admin_cli.reset_password("viewer@test.com", from_stdin=False, out=io.StringIO()) == \
        admin_cli.DONE


def _accept_invite() -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_hash='' WHERE sub=%s", (PERSON,))
        conn.commit()
    from auth import tokens
    invite = tokens.mint(tokens.INVITE, {"sub": PERSON, "purpose": "invite"}, ttl_s=3600)
    r = client.post("/auth/accept-invite", json={"token": invite, "new_password": NEW_PASSWORD})
    assert r.status_code == 200, r.text


WRITERS = {
    "the person's change": lambda here: _change(here) == 200,
    "the emailed reset": lambda here: _reset_by_link() == 200,
    "the admin's reset": lambda here: _reset_by_admin() == 200,
    "the admin's reset, its box unticked": lambda here: _reset_by_admin(sign_out=False) == 200,
    "the person's change, its box unticked": lambda here: _change(here, sign_out_others=False) == 200,
    "the emailed reset, its box unticked": lambda here: _reset_by_link(sign_out_others=False) == 200,
    "the command line's reset": lambda here: _reset_by_command_line() is None,
    "an invite's first password": lambda here: _accept_invite() is None,
}


@pytest.mark.parametrize("writer", sorted(WRITERS))
def test_a_password_change_ends_no_sign_in_no_key_and_no_running_chat(writer, monkeypatch):
    from services.agents import offboarding_sessions
    closed: list[str] = []

    async def _close(sub, *a, **kw):
        closed.append(sub)
        return 0
    monkeypatch.setattr(offboarding_sessions, "close_person_sessions", _close)
    _password_person()
    held = _a_key_and_a_pass(PERSON)
    here, there = _older(PERSON), _older(PERSON)
    assert WRITERS[writer](here)
    token_holder.reset_for_tests()
    # The other browser stays signed in (an admin's temporary password holds
    # it at the forced change, which /auth/me still answers).
    assert _still_holds(PERSON, {**held, "cookie": there}) == (200, "", 200, "")
    assert not task_store.get_user(PERSON)["token_epoch_at"]
    assert closed == []


def test_a_yes_ends_the_other_browsers_and_keeps_this_one():
    _password_person()
    held = _a_key_and_a_pass(PERSON)
    here, there = _older(PERSON), _older(PERSON)
    assert _change(here, sign_out_others=True) == 200
    token_holder.reset_for_tests()
    assert _me_status(there) == 401
    assert _me_status(here) == 200
    assert _still_holds(PERSON, {**held, "cookie": here}) == (200, "", 200, "")


def test_a_reset_answered_yes_ends_every_sign_in():
    from storage.automation import notification_store as ns
    _password_person()
    one, two = _older(PERSON), _older(PERSON)
    # A registration no sign-in is known for (a device of 2.0) goes too.
    ns.save_push_subscription(user_sub=PERSON, platform="android", subscription_data="fcm-of-2-0")
    assert _reset_by_link(sign_out_others=True) == 200
    assert (_me_status(one), _me_status(two)) == (401, 401)
    assert ns.get_push_subscriptions(PERSON) == []
    # A sign-in right after it passes.
    assert _me_status(_cookie(PERSON)) == 200
    _password_person()
    three = _older(PERSON)
    assert _reset_by_admin(sign_out=True) == 200
    assert _me_status(three) == 401


def test_a_reset_link_works_once_with_or_without_the_sign_out():
    _password_person()
    link = _reset_link(PERSON)
    time.sleep(1.1)
    first = client.post("/auth/reset-password", json={"token": link, "new_password": NEW_PASSWORD,
                                                       "sign_out_others": True})
    assert first.status_code == 200, first.text
    again = client.post("/auth/reset-password", json={"token": link, "new_password": PASSWORD})
    assert again.status_code == 400 and "already been used" in again.json()["detail"]


# --- The epoch step of 2.1's first start -----------------------------------------


def _run_migrations() -> None:
    from storage import schema
    with get_conn() as conn:
        schema.run_migrations(conn)
        conn.commit()
    _close_pools()


def _no_mark() -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM platform_settings WHERE key='sign_ins_since'")
        conn.commit()


def test_an_older_password_change_keeps_its_cookies_ended_after_the_upgrade():
    from auth import tokens
    changed = time.time() - 3600 + 0.4
    with get_conn() as conn:
        conn.execute("UPDATE users SET created_at=%s, password_changed_at=%s, token_epoch_at=NULL "
                     "WHERE sub=%s", (_iso_ago(30 * 86400),
                                      datetime.fromtimestamp(changed, timezone.utc).isoformat(), PERSON))
        conn.commit()
    _no_mark()
    _run_migrations()
    payload = tokens.decode(_cookie(PERSON), tokens.SIGN_IN)
    first_passing = int(-(-(changed - 5) // 1))   # the password rule passed iat >= changed - 5
    before = tokens.mint(tokens.SIGN_IN, {**payload, "iat": first_passing - 1})
    at = tokens.mint(tokens.SIGN_IN, {**payload, "iat": first_passing})
    assert _me_status(before) == 401
    assert _me_status(at) == 200


def test_the_update_leaves_an_epoch_later_than_the_password_alone():
    # An admin signed the person out everywhere after their last password
    # change: the update keeps that epoch, and what it ended stays ended.
    epoch_at = time.time() - 2 * 86400
    with get_conn() as conn:
        conn.execute("UPDATE users SET created_at=%s, password_changed_at=%s, token_epoch_at=%s "
                     "WHERE sub=%s", (_iso_ago(30 * 86400), _iso_ago(10 * 86400),
                                      datetime.fromtimestamp(epoch_at, timezone.utc).isoformat(), PERSON))
        conn.commit()
    before = task_store.get_user(PERSON)["token_epoch_at"]
    ended = _older(PERSON, age_s=3 * 86400)
    assert _me_status(ended) == 401
    _no_mark()
    _run_migrations()
    assert task_store.get_user(PERSON)["token_epoch_at"] == before
    token_holder.reset_for_tests()
    assert _me_status(ended) == 401


def test_the_update_ends_no_key_whatever_the_clock_read():
    # A password time ahead of the server's clock at the first start.
    with get_conn() as conn:
        conn.execute("UPDATE users SET created_at=%s, password_changed_at=%s, token_epoch_at=NULL "
                     "WHERE sub=%s", (_iso_ago(30 * 86400), _iso_ago(-3600), PERSON))
        conn.commit()
    _shape_as_2_0()
    try:
        key = _a_key_from_before_2_0(PERSON)
        _start_2_1()
        assert _key_refusal(PERSON, key) == ""
        with get_conn() as conn:
            stamp = conn.execute("SELECT value FROM platform_settings WHERE key='sign_ins_since'"
                                 ).fetchone()["value"]
        epoch = task_store.get_user(PERSON)["token_epoch_at"]
        assert datetime.fromisoformat(epoch) < datetime.fromisoformat(stamp)
    finally:
        _start_2_1()


def test_the_epoch_step_runs_once(monkeypatch):
    from storage.identity import schema as identity_schema
    with get_conn() as conn:
        conn.execute("UPDATE users SET created_at=%s, password_changed_at=%s, token_epoch_at=NULL "
                     "WHERE sub=%s", (_iso_ago(30 * 86400), _iso_ago(10 * 86400), PERSON))
        conn.commit()
    _no_mark()

    class _Broken:
        now = staticmethod(datetime.now)

        @staticmethod
        def fromisoformat(_value):
            raise RuntimeError("the step broke")
    monkeypatch.setattr(identity_schema, "datetime", _Broken)
    from storage import schema
    with get_conn() as conn:
        with pytest.raises(RuntimeError):
            schema.run_migrations(conn)
        conn.rollback()
    _close_pools()
    # A failed step stops the start and leaves nothing: no mark, no epoch.
    with get_conn() as conn:
        assert conn.execute("SELECT 1 FROM platform_settings WHERE key='sign_ins_since'").fetchone() is None
    assert not task_store.get_user(PERSON)["token_epoch_at"]
    monkeypatch.undo()
    _run_migrations()
    assert task_store.get_user(PERSON)["token_epoch_at"]
    # Once marked, a password set under 2.1 and a later start move no epoch.
    with get_conn() as conn:
        conn.execute("UPDATE users SET token_epoch_at=NULL WHERE sub=%s", ("user-viewer2",))
        conn.commit()
    task_store.set_user_password("user-viewer2", hash_password(NEW_PASSWORD))
    _run_migrations()
    assert not task_store.get_user("user-viewer2")["token_epoch_at"]


def test_the_answer_does_not_wait_for_the_closes_and_they_still_run(monkeypatch):
    from api.auth import sign_ins
    from services.agents import offboarding_sessions
    released, closed = asyncio.Event, []

    async def scenario() -> None:
        gate = released()

        async def _slow_close(sub, *a, **kw):
            await gate.wait()
            closed.append(sub)
            return 0
        monkeypatch.setattr(offboarding_sessions, "close_person_sessions", _slow_close)
        assert await asyncio.wait_for(sign_ins.end_every_sign_in(PERSON, "viewer", "signed_out"), 5)
        assert closed == []
        gate.set()
        for _ in range(50):
            if closed:
                break
            await asyncio.sleep(0.01)
    asyncio.run(scenario())
    assert closed == [PERSON]


def test_the_voice_token_carries_the_sign_in_it_was_minted_from(monkeypatch):
    from auth import tokens
    from services.media import audio_service, duplex_service
    monkeypatch.setattr(audio_service, "duplex_capability", lambda: {"available": True})
    monkeypatch.setattr(duplex_service, "chat_access_denied_reason", lambda chat_id, user: None)
    cookie = _cookie(PERSON)
    r = client.post("/v1/duplex/session", json={"chat_id": "chat-1"},
                    headers={"Cookie": f"session={cookie}"})
    assert r.status_code == 200, r.text
    claims = tokens.decode(r.json()["ws_token"], tokens.DUPLEX)
    assert claims["sign_in"] == _id(cookie)
    assert claims["sign_in_iat"] == tokens.decode(cookie, tokens.SIGN_IN)["iat"]


def test_the_list_shows_this_device_from_its_first_look(uses):
    # ``uses`` holds the cookie branch's own write back: the route alone must
    # put this device in the list.
    _backdate_person()
    here = _older(PERSON)
    assert _rows() == []
    body = client.get("/v1/users/me/sign-ins", headers={"Cookie": f"session={here}",
                                                        "User-Agent": CHROME_WINDOWS}).json()
    assert [(r["current"], r["device"]) for r in body["sign_ins"]] == [(True, "Chrome on Windows")]


@pytest.mark.parametrize("form", ["the person's change", "the emailed reset", "the admin's reset"])
def test_a_password_form_whose_sign_out_was_not_saved_changes_nothing_and_its_retry_works(monkeypatch, form):
    from storage.identity import db_sign_ins
    _password_person()
    here, there = _older(PERSON), _older(PERSON)
    link = _reset_link(PERSON)
    send = {
        "the person's change": lambda: client.put(
            "/v1/users/me/password", headers={"Cookie": f"session={here}"},
            json={"current_password": PASSWORD, "new_password": NEW_PASSWORD, "sign_out_others": True}),
        "the emailed reset": lambda: client.post(
            "/auth/reset-password", json={"token": link, "new_password": NEW_PASSWORD, "sign_out_others": True}),
        "the admin's reset": lambda: client.post(
            f"/v1/admin/users/{PERSON}/reset-password", json={"sign_out": True},
            headers={"Cookie": f"session={_cookie()}"}),
    }[form]
    written = db_sign_ins.end_others

    def _down(*a, **kw):
        raise RuntimeError("the database is away")
    monkeypatch.setattr(db_sign_ins, "end_others", _down)
    fields = ("password_hash", "password_changed_at", "must_change_password")
    before = {f: task_store.get_user(PERSON)[f] for f in fields}
    r = send()
    whose = "The user's" if form == "the admin's reset" else "Your"
    assert r.status_code == 503 and r.json()["detail"] == \
        f"The sign-out was not saved. {whose} password is unchanged. Try again."
    assert {f: task_store.get_user(PERSON)[f] for f in fields} == before
    # The same form, sent again, finishes both: the emailed link too, since
    # only the password's set uses it up.
    monkeypatch.setattr(db_sign_ins, "end_others", written)
    r = send()
    assert r.status_code == 200, r.text
    assert task_store.get_user(PERSON)["password_hash"] != before["password_hash"]
    session_revocation.reset_for_tests()
    session_revocation.load()
    assert _me_status(there) == 401


def _a_used_link(sub: str) -> str:
    """A reset link whose person set a password after it was sent."""
    from auth import tokens
    link = _reset_link(sub)
    used = tokens.decode(link, tokens.PASSWORD_RESET)["iat"] + 0.5
    with get_conn() as conn:
        conn.execute("UPDATE users SET password_changed_at=%s WHERE sub=%s",
                     (datetime.fromtimestamp(used, timezone.utc).isoformat(), sub))
        conn.commit()
    return link


def _single_sign_on(sub: str) -> None:
    with get_conn() as conn:
        conn.execute("UPDATE users SET auth_provider='oidc:test' WHERE sub=%s", (sub,))
        conn.commit()


# Each form with its box ticked, and the platform's refusal of it.
REFUSED_FORMS = {
    "a wrong current password": lambda here: client.put(
        "/v1/users/me/password", headers={"Cookie": f"session={here}"},
        json={"current_password": "not my password 3X", "new_password": NEW_PASSWORD,
              "sign_out_others": True}).status_code == 401,
    "a link already used": lambda here: client.post(
        "/auth/reset-password", json={"token": _a_used_link(PERSON), "new_password": NEW_PASSWORD,
                                      "sign_out_others": True}).status_code == 400,
    "a password that is too weak": lambda here: client.post(
        "/auth/reset-password", json={"token": _reset_link(PERSON), "new_password": "abc",
                                      "sign_out_others": True}).status_code == 400,
    "an admin who is not the owner resetting the owner": lambda here: (
        _make_owner(PERSON), _reset_by_admin(sign_out=True) == 403)[1],
    "an admin resetting a single sign-on account": lambda here: (
        _single_sign_on(PERSON), _reset_by_admin(sign_out=True) == 400)[1],
}


@pytest.mark.parametrize("form", sorted(REFUSED_FORMS))
def test_a_password_form_the_platform_refuses_signs_nobody_out(form):
    _password_person()
    here, there = _older(PERSON), _older(PERSON)
    before = {f: task_store.get_user(PERSON)[f] for f in ("password_hash", "token_epoch_at")}
    assert REFUSED_FORMS[form](here)
    for _ in ("in memory", "after a restart"):
        token_holder.reset_for_tests()
        assert (_me_status(here), _me_status(there)) == (200, 200)
        session_revocation.reset_for_tests()
        session_revocation.load()
    person = task_store.get_user(PERSON)
    assert (person["sign_in_floor_at"], person["sign_in_floor_keep"]) == (None, None)
    assert {f: person[f] for f in before} == before


def _no_sign_in(sub: str, role: str):
    from auth.providers import UserContext
    u = task_store.get_user(sub)
    return UserContext(sub=sub, email=u["email"], name=u["name"], role=role)


def test_an_admins_reset_that_signs_out_takes_a_dashboard_sign_in():
    from fastapi import HTTPException

    from api.auth import admin_users
    _password_person()
    before = task_store.get_user(PERSON)["password_hash"]
    with pytest.raises(HTTPException) as refused:
        asyncio.run(admin_users.admin_reset_password(
            PERSON, admin_users.ResetPasswordAdminRequest(sign_out=True),
            user=_no_sign_in("user-admin", "admin")))
    assert refused.value.status_code == 403
    assert task_store.get_user(PERSON)["password_hash"] == before


def test_a_password_change_that_signs_out_takes_a_dashboard_sign_in():
    from fastapi import HTTPException

    from api.auth import identity
    _password_person()
    before = task_store.get_user(PERSON)["password_hash"]
    with pytest.raises(HTTPException) as refused:
        asyncio.run(identity.change_my_password(
            identity.ChangePasswordRequest(current_password=PASSWORD, new_password=NEW_PASSWORD,
                                           sign_out_others=True),
            user=_no_sign_in(PERSON, "member")))
    assert refused.value.status_code == 403
    assert task_store.get_user(PERSON)["password_hash"] == before


def test_every_sign_out_wakes_the_persons_pages_and_editors_at_once(monkeypatch):
    from api.auth import sign_ins
    from api.media import collabora_proxy, wopi
    from services.agents import offboarding_sessions
    from ws import dashboard as dashboard_ws

    async def _closed(*_a, **_kw):
        return 0
    monkeypatch.setattr(offboarding_sessions, "close_person_sessions", _closed)
    woken: list[tuple[str, str]] = []
    monkeypatch.setattr(dashboard_ws, "revalidate_user", lambda sub: woken.append(("pages", sub)))
    monkeypatch.setattr(collabora_proxy, "wake_sockets", lambda sub: woken.append(("editors", sub)))
    _backdate_person()
    here = _older(PERSON)
    for end in (lambda: _end_one(PERSON, _id(_older(PERSON))),
                lambda: _end_others(PERSON, _id(here)),
                lambda: asyncio.run(sign_ins.end_every_sign_in(PERSON, PERSON, "signed_out"))):
        woken.clear()
        # A document pass's kept answer for the person goes with the sign-out.
        wopi._holders.answers[(PERSON, 1, "a-sign-in")] = (True, time.monotonic() + 60)
        end()
        assert set(woken) == {("pages", PERSON), ("editors", PERSON)}
        assert (PERSON, 1, "a-sign-in") not in wopi._holders.answers

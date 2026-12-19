"""A database 2.0.0 wrote, started on this release: every stored secret opens
after its first start, now under the install's own key.

The fixtures were made once by 2.0.0's own code (the commit 2.0.0 was
published from, ``5a8ab405c``) under ``FIXTURE_JWT``, never by today's
``_encrypt``: ``fixtures/2.0.0/README.md`` says how. The database is one of
this test's own on the test server, made from the fixtures and dropped after.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from cryptography.fernet import Fernet, InvalidToken
from psycopg.types.json import Jsonb

PROXY = Path(__file__).resolve().parents[2]
ROOT = PROXY.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "2.0.0"
# The sign-in secret of the fixture's install, made for this test and nothing else.
FIXTURE_JWT = "fixture-only-jwt-of-the-2-0-0-database-for-this-test-alone-0001"

# What 2.0.0's code locked, as it stored it in the fixture: each place, the row's key and the value. One or
# more for each place of the list.
EXPECTED = {
    ("users", "totp_secret_enc", "fixture-admin"): "FIXTURETOTPSEED2",
    ("users", "totp_recovery_enc", "fixture-admin"): '["fixture-recovery-1", "fixture-recovery-2"]',
    ("mcp_instances", "field_values_enc", "1"):
        '{"endpoint": "https://tool.fixture.invalid", "login": "fixture-login"}',
    ("execution_layer_subscriptions", "credential_data_enc", "fixture-sub"): '{"login": "fixture-engine-sign-in"}',
    ("user_credentials", "credential_value_enc", "1"): "fixture-person-login",
    ("infra_credentials", "credential_value_enc", "1"): "fixture-infra-login",
    ("infra_credentials", "credential_value_enc", "2"): "fixture-endpoint",
    ("app_secrets", "value_enc", "fixture-app|API_TOKEN"): "fixture-app-token",
    ("oauth_client_registrations", "client_secret_enc", "1"): "fixture-client-secret",
    ("oauth_client_registrations", "registration_access_token_enc", "1"): "fixture-registration-token",
    ("webhook_subscriptions", "signing_secret_enc", "fixture-hook"): "fixture-signing-secret",
    ("remote_machines", "browser_extension_token_enc", "fixture-machine"): "fixture-browser-token",
    ("platform_settings", "value", "smtp_password_enc"): "fixture-mail-login",
    ("platform_settings", "value", "turnstile_secret_key_enc"): "fixture-turnstile-secret",
}
# What 2.0.0 stored where a row holds no secret: they stay as they are, and no key is asked for them.
EMPTY = {
    ("mcp_instances", "field_values_enc", "2"): "{}",
    ("execution_layer_subscriptions", "credential_data_enc", "fixture-sub-empty"): "",
    ("oauth_client_registrations", "client_secret_enc", "2"): "",
    ("oauth_client_registrations", "registration_access_token_enc", "2"): "",
}

_START = r'''
import json, sys
from storage.pg import get_conn
from storage import schema
with get_conn() as conn:
    schema.init_schema(conn)
    schema.run_migrations(conn)
    conn.commit()
from storage.identity import credential_keys
settled = credential_keys.settle_at_start()
rows = {}
with get_conn() as conn:
    for place in credential_keys.ENCRYPTED_PLACES:
        keys = " || '|' || ".join(f"{k}::text" for k in place.key)
        where = f" WHERE {place.only}" if place.only else ""
        for r in conn.execute(f"SELECT {keys} AS k, {place.column} AS v FROM {place.table}{where}").fetchall():
            rows[f"{place.table} {place.column} {r['k']}"] = r["v"]
print(json.dumps({"reasons": list(settled.reasons), "moved": settled.moved, "unopened": settled.unopened,
                  "rows": rows}))
'''


def _fernet(raw: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()))


@pytest.fixture
def database_2_0_0():
    """A database of this test's own, holding 2.0.0's schema and its rows."""
    base = os.environ["TEST_DATABASE_URL"]
    name = base.rsplit("/", 1)[1].split("?")[0] + f"_v200_{os.getpid()}"
    admin = base.rsplit("/", 1)[0] + "/postgres"
    with psycopg.connect(admin, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}"')
        conn.execute(f'CREATE DATABASE "{name}"')
    url = base.rsplit("/", 1)[0] + "/" + name
    try:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute((FIXTURES / "schema-2.0.0.sql").read_text())
            conn.execute("SELECT pg_catalog.set_config('search_path', 'public', false)")
            for item in json.loads((FIXTURES / "rows-2.0.0.json").read_text()):
                cols = list(item["row"])
                conn.execute(
                    f"INSERT INTO {item['table']} ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
                    [Jsonb(v) if isinstance(v, (dict, list)) else v for v in (item["row"][c] for c in cols)])
        yield url
    finally:
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def test_the_fixtures_hold_what_2_0_0_wrote():
    """Each value opens with the fixture's sign-in secret alone, as 2.0.0
    locked it, and the record names that secret alone."""
    rows = json.loads((FIXTURES / "rows-2.0.0.json").read_text())
    settings = {r["row"]["key"]: r["row"]["value"] for r in rows if r["table"] == "platform_settings"}
    record = json.loads(settings["credential_key_fingerprints"])
    assert list(record.values()) == ["JWT_SECRET"]
    assert next(r for r in rows if r["table"] == "schema_meta")["row"]["last_migrated_by"] == "2.0.0"
    assert _fernet(FIXTURE_JWT).decrypt(settings["smtp_password_enc"].encode()).decode() == "fixture-mail-login"


def test_a_2_0_0_database_opens_every_secret_after_its_first_start(tmp_path, database_2_0_0):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (tmp_path / "data").mkdir()
    (cfg / "config.env").write_text(
        f"JWT_SECRET={FIXTURE_JWT}\nPROXY_API_KEY={'p' * 43}\nPHONE_API_SECRET={'q' * 43}\n"
        "OTODOCK_INSTALL_ID=f1x7ure0\nVAPID_PUBLIC_KEY=pub\nVAPID_PRIVATE_KEY=priv\n")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8", "TZ": "UTC",
           "PYTHONPATH": f"{PROXY}{os.pathsep}{ROOT}", "RUNNING_IN_DOCKER": "false",
           "PLATFORM_CONFIG_DIR": str(cfg), "PLATFORM_DATA_DIR": str(tmp_path / "data"),
           "OTO_AUDIOSOCKET_PUBLIC_HOST": "203.0.113.7", "DATABASE_URL": database_2_0_0}
    run = subprocess.run([sys.executable, "-c", _START], cwd=str(PROXY), env=env, capture_output=True, text=True,
                         timeout=300, check=False)
    assert run.returncode == 0, run.stderr[-4000:]
    out = json.loads(run.stdout.strip().splitlines()[-1])
    assert out["reasons"] == [] and out["unopened"] == 0 and out["moved"] == len(EXPECTED)
    from config import _settings_of
    key = (_settings_of((cfg / "config.env").read_text()).get("CREDENTIAL_ENCRYPTION_KEY") or "")
    assert len(key) == 64 and "," not in key
    for (table, column, row), plain in EXPECTED.items():
        stored = out["rows"][f"{table} {column} {row}"]
        assert _fernet(key).decrypt(stored.encode()).decode() == plain, (table, column, row)
        with pytest.raises(InvalidToken):
            _fernet(FIXTURE_JWT).decrypt(stored.encode())
    for (table, column, row), value in EMPTY.items():
        assert out["rows"][f"{table} {column} {row}"] == value, (table, column, row)


_FIRST_START = r'''
import json
from storage.pg import get_conn
from storage import schema
with get_conn() as conn:
    schema.init_schema(conn)
    schema.run_migrations(conn)
    conn.commit()
with get_conn() as conn:
    print(json.dumps({
        "deliveries": sorted(r["id"] for r in conn.execute("SELECT id FROM notification_deliveries")),
        "bases": sorted(f"{r['consumer_agent']}<{r['source_agent']}"
                        for r in conn.execute("SELECT consumer_agent, source_agent FROM library_mirror_state")),
    }))
'''


def _start(tmp_path: Path, url: str) -> dict:
    cfg = tmp_path / "cfg"
    cfg.mkdir(exist_ok=True)
    (tmp_path / "data").mkdir(exist_ok=True)
    (cfg / "config.env").write_text(
        f"JWT_SECRET={FIXTURE_JWT}\nPROXY_API_KEY={'p' * 43}\nPHONE_API_SECRET={'q' * 43}\n"
        "OTODOCK_INSTALL_ID=f1x7ure0\nVAPID_PUBLIC_KEY=pub\nVAPID_PRIVATE_KEY=priv\n")
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8", "TZ": "UTC",
           "PYTHONPATH": f"{PROXY}{os.pathsep}{ROOT}", "RUNNING_IN_DOCKER": "false",
           "PLATFORM_CONFIG_DIR": str(cfg), "PLATFORM_DATA_DIR": str(tmp_path / "data"),
           "OTO_AUDIOSOCKET_PUBLIC_HOST": "203.0.113.7", "DATABASE_URL": url}
    run = subprocess.run([sys.executable, "-c", _FIRST_START], cwd=str(PROXY), env=env, capture_output=True,
                         text=True, timeout=300, check=False)
    assert run.returncode == 0, run.stderr[-4000:]
    return json.loads(run.stdout.strip().splitlines()[-1])


def _delivery(conn, row_id: str, agent: str | None) -> None:
    conn.execute(
        "INSERT INTO notification_deliveries (id, user_sub, title, body, severity, scope, source, delivered_at, "
        "agent_slug) VALUES (%s, 'fixture-admin', 't', 'b', 'info', 'user', 'file_conflict', '2026-11-01', %s)",
        (row_id, agent))


def test_a_2_0_0_database_drops_the_merge_bases_of_deleted_agents_once(tmp_path, database_2_0_0):
    """The library merge bases a deletion on 2.0.0 left (an agent that read or
    served the library) go at the first start; the rows of agents that are
    there stay, and every delivery stays (a person's notices are theirs).
    Once: a row the second start meets stays."""
    with psycopg.connect(database_2_0_0, autocommit=True) as conn:
        conn.execute("INSERT INTO agents (slug, display_name, created_at, updated_at) "
                     "VALUES ('kept', 'Kept', '2026-11-01', '2026-11-01')")
        for row_id, agent in (("of-kept", "kept"), ("of-gone", "gone"), ("of-none", None), ("of-empty", "")):
            _delivery(conn, row_id, agent)
        for consumer, source in (("kept", "kept"), ("gone", "kept"), ("kept", "gone")):
            conn.execute(
                "INSERT INTO library_mirror_state (consumer_agent, source_agent, sub_rel, base_hash, updated_at) "
                "VALUES (%s, %s, 'a.md', 'h', '2026-11-01')", (consumer, source))
    first = _start(tmp_path, database_2_0_0)
    assert first == {"deliveries": ["of-empty", "of-gone", "of-kept", "of-none"], "bases": ["kept<kept"]}
    with psycopg.connect(database_2_0_0, autocommit=True) as conn:
        conn.execute(
            "INSERT INTO library_mirror_state (consumer_agent, source_agent, sub_rel, base_hash, updated_at) "
            "VALUES ('gone', 'kept', 'b.md', 'h', '2026-11-01')")
    second = _start(tmp_path, database_2_0_0)
    assert second["bases"] == ["gone<kept", "kept<kept"]


def test_the_fixtures_hold_a_secret_in_every_place_and_rows_without_one():
    """Every place of the list holds a value 2.0.0 locked, and the rows
    2.0.0 leaves without a secret are there too."""
    from storage.identity.credential_keys import ENCRYPTED_PLACES
    assert {(t, c) for t, c, _ in EXPECTED} == {(p.table, p.column) for p in ENCRYPTED_PLACES}
    assert {(t, c) for t, c, _ in EMPTY} <= {(p.table, p.column) for p in ENCRYPTED_PLACES}

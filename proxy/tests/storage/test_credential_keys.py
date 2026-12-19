"""The install's own key (``storage.identity.credential_keys.settle_at_start``).

The order holds every stored secret open at every moment: the key is written
into the settings file and read back, then recorded, and only then is any
secret written again under it. A key once recorded is never replaced while
it is missing. Each test runs on a settings file of its own and on the test
database, which is emptied for each test."""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock

import psycopg
import pytest
from cryptography.fernet import Fernet, InvalidToken

import config
import config_env
from storage import database as task_store
from storage.database import get_conn
from storage.identity import credential_keys as ck, credential_store

PROXY = Path(__file__).resolve().parents[2]
ROOT = PROXY.parent
JWT = "j" * 64
KEY = "CREDENTIAL_ENCRYPTION_KEY"


def _fernet(raw: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest()))


def _opens(value: str, raw: str) -> bool:
    try:
        _fernet(raw).decrypt(value.encode())
        return True
    except InvalidToken:
        return False


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A settings file holding JWT_SECRET alone, this process's settings
    read from it, no key in the environment."""
    env = tmp_path / "config.env"
    env.write_text(f"JWT_SECRET={JWT}\n")
    monkeypatch.setattr(config, "_config_env", env)
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", False)
    file_cfg = {"JWT_SECRET": JWT}
    monkeypatch.setattr(config, "_file_cfg", file_cfg)
    monkeypatch.setattr(config_env, "_file_cfg", file_cfg)
    monkeypatch.setattr(config, "JWT_SECRET", JWT)
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.setattr(ck, "last_settled", None)
    ck.reload_keys()
    yield env
    ck.reload_keys()


def _secrets(n: int = 3, raw: str = JWT) -> dict[str, str]:
    """``n`` infrastructure credentials and the mail password, locked with
    ``raw``'s key, as a 2.0 install stored them."""
    stored = {}
    with get_conn() as conn:
        for i in range(n):
            value = _fernet(raw).encrypt(f"value-{i}".encode()).decode()
            conn.execute("INSERT INTO infra_credentials (mcp_name, credential_key, credential_value_enc, "
                         "created_at, updated_at) VALUES ('keys-test', %s, %s, 'x', 'x')", (f"k{i}", value))
            stored[f"k{i}"] = value
        conn.commit()
    task_store.set_platform_setting("smtp_password_enc", _fernet(raw).encrypt(b"mail").decode())
    return stored


def _stored() -> list[str]:
    with get_conn() as conn:
        rows = conn.execute("SELECT credential_value_enc AS v FROM infra_credentials "
                            "WHERE mcp_name='keys-test' ORDER BY credential_key").fetchall()
    return [r["v"] for r in rows] + [task_store.get_platform_setting("smtp_password_enc")]


def _record() -> dict:
    return json.loads(task_store.get_platform_setting(ck.KEY_FINGERPRINTS_SETTING) or "{}")


def _key_in(env: Path) -> str:
    entries = [k for k in (config._settings_of(env.read_text()).get(KEY) or "").split(",") if k]
    return entries[0] if entries else ""


def _forget_key(env: Path) -> None:
    """The key line taken out of the file and out of this process, as a
    start without it sees the install."""
    env.write_text("".join(ln for ln in env.read_text().splitlines(keepends=True) if not ln.startswith(KEY)))
    config._file_cfg.pop(KEY, None)
    ck.reload_keys()


# ── the first start makes the key ────────────────────────────────────────────

def test_a_start_with_no_key_makes_one_writes_it_and_reads_it_back(world):
    _secrets()
    settled = ck.settle_at_start()
    key = _key_in(world)
    assert len(key) == 64 and config._file_cfg[KEY] == key
    assert world.read_text().startswith(f"JWT_SECRET={JWT}\n")
    assert settled.reasons == () and settled.moved == 4
    assert all(_opens(v, key) and not _opens(v, JWT) for v in _stored())
    assert _record()[ck._fingerprint(key)] == ck.FIRST_KEY_LABEL
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ck._fingerprint(key)
    assert ck.settle_at_start().moved == 0 and _key_in(world) == key


def test_no_secret_moves_before_the_key_is_in_the_file_and_recorded(world, monkeypatch):
    _secrets()
    seen = []
    real = ck._move_all

    def watched(first):
        seen.append((_key_in(world), ck.FIRST_KEY_LABEL in _record().values()))
        return real(first)

    monkeypatch.setattr(ck, "_move_all", watched)
    ck.settle_at_start()
    assert seen == [(_key_in(world), True)] and seen[0][0]


def test_a_file_that_cannot_be_written_makes_no_key_and_moves_nothing(world):
    before = _secrets()
    world.chmod(0o444)
    settled = ck.settle_at_start()
    assert settled.reasons == (ck.UNWRITABLE,) and settled.moved == 0
    assert world.read_text() == f"JWT_SECRET={JWT}\n" and KEY not in config._file_cfg
    assert _stored()[:3] == list(before.values()) and all(_opens(v, JWT) for v in _stored())
    assert set(_record().values()) == {"JWT_SECRET"}
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ""


def test_a_file_system_that_refuses_the_lock_makes_no_key(world, monkeypatch):
    import fcntl

    def refused(fd, op):
        raise OSError(37, "No locks available")

    monkeypatch.setattr(fcntl, "flock", refused)
    _secrets()
    assert ck.settle_at_start().reasons == (ck.UNWRITABLE,)
    assert KEY not in world.read_text() and all(_opens(v, JWT) for v in _stored())


_REPLACED = r'''
import os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import config
mounted = sys.argv[3]
config._config_env = config.Path(mounted)
config.RUNNING_IN_DOCKER = True
try:
    config.add_config_line("CREDENTIAL_ENCRYPTION_KEY", "k" * 64, need_lock=True)
    print("written")
except config.ConfigNotWritten:
    print("not written", "CREDENTIAL_ENCRYPTION_KEY" in config._file_cfg)
'''


def test_a_replaced_host_file_counts_as_not_written(tmp_path):
    """A Docker bind mount holds the file the container started with: when
    the host replaced that file since, a write lands in a file nobody reads.
    The read-back names it, and the key is not used."""
    if not shutil.which("unshare") or subprocess.run(["unshare", "-Urm", "true"], capture_output=True).returncode:
        pytest.skip("no user and mount namespaces on this host")
    host, mounted, newer = tmp_path / "host.env", tmp_path / "mounted.env", tmp_path / "newer.env"
    host.write_text("JWT_SECRET=" + JWT + "\n")
    newer.write_text("JWT_SECRET=" + JWT + "\n")
    mounted.write_text("")
    prog = tmp_path / "prog.py"
    prog.write_text(_REPLACED)
    script = (f'mount --bind "{host}" "{mounted}" && mv "{newer}" "{host}" && '
              f'"{sys.executable}" "{prog}" "{PROXY}" "{ROOT}" "{mounted}"')
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "LANG": "C.UTF-8", "RUNNING_IN_DOCKER": "false",
           "PLATFORM_CONFIG_DIR": str(tmp_path / "cfg"), "PLATFORM_DATA_DIR": str(tmp_path / "data"),
           "OTO_AUDIOSOCKET_PUBLIC_HOST": "203.0.113.7"}
    (tmp_path / "cfg").mkdir()
    (tmp_path / "data").mkdir()
    (tmp_path / "cfg" / "config.env").write_text(
        f"JWT_SECRET={JWT}\nPROXY_API_KEY={'p' * 43}\nPHONE_API_SECRET={'q' * 43}\nOTODOCK_INSTALL_ID=a1b2c3d4\n"
        "VAPID_PUBLIC_KEY=pub\nVAPID_PRIVATE_KEY=priv\n")
    run = subprocess.run(["unshare", "-Urm", "sh", "-c", script], env=env, capture_output=True, text=True,
                         timeout=120)
    assert run.returncode == 0, run.stderr[-3000:]
    assert run.stdout.split() == ["not", "written", "False"]
    assert KEY not in host.read_text()


def test_a_start_that_finds_a_key_written_meanwhile_takes_it(world):
    world.write_text(world.read_text() + f"{KEY}={'w' * 64}\n")
    _secrets()
    settled = ck.settle_at_start()
    assert config._file_cfg[KEY] == "w" * 64 and world.read_text().count(KEY) == 1
    assert settled.reasons == () and all(_opens(v, "w" * 64) for v in _stored())


def test_a_start_that_read_the_file_before_another_wrote_the_key_takes_it_and_reports_none_lost(world):
    """Another start wrote the key and recorded it after this process loaded
    the file at import: the record names a key this process does not hold,
    and the file holds it."""
    world.write_text(world.read_text() + f"{KEY}={'w' * 64}\n")
    task_store.set_platform_setting(ck.KEY_FINGERPRINTS_SETTING, json.dumps(
        {ck._fingerprint("w" * 64): ck.FIRST_KEY_LABEL, ck._fingerprint(JWT): "JWT_SECRET"}))
    settled = ck.settle_at_start()
    assert ck.LOST not in settled.reasons and config._file_cfg[KEY] == "w" * 64
    assert world.read_text().count(KEY) == 1


# ── two starts, a stop, a line removed ──────────────────────────────────────

def test_two_passes_at_once_leave_every_secret_open(world):
    _secrets(40)
    config._file_cfg[KEY] = "w" * 64
    world.write_text(world.read_text() + f"{KEY}={'w' * 64}\n")
    ck.reload_keys()
    out: list = []
    threads = [threading.Thread(target=lambda: out.append(ck._move_all("w" * 64))) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sum(moved for moved, _ in out) == 41 and all(u == 0 for _, u in out)
    assert all(_opens(v, "w" * 64) for v in _stored())


def test_a_stop_in_the_middle_of_the_pass_leaves_every_secret_open_and_the_next_start_finishes(world, monkeypatch):
    _secrets()
    real = ck._move_place

    def stops(place, first, every):
        if place.table == "platform_settings":
            raise SystemExit("the server stopped")
        return real(place, first, every)

    monkeypatch.setattr(ck, "_move_place", stops)
    with pytest.raises(SystemExit):
        ck.settle_at_start()
    key = _key_in(world)
    values = _stored()
    assert all(_opens(v, key) for v in values[:3]) and _opens(values[3], JWT)
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ""
    monkeypatch.setattr(ck, "_move_place", real)
    ck.reload_keys()
    assert ck.settle_at_start().moved == 1
    assert all(_opens(v, key) for v in _stored())
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ck._fingerprint(key)


def test_a_start_without_the_key_makes_none_while_the_pass_is_unfinished(world, monkeypatch):
    _secrets()
    monkeypatch.setattr(ck, "_move_place", lambda *a: (_ for _ in ()).throw(SystemExit("stopped")))
    with pytest.raises(SystemExit):
        ck.settle_at_start()
    monkeypatch.undo()
    _keep_world(world, monkeypatch)
    recorded = _record()
    _forget_key(world)
    settled = ck.settle_at_start()
    assert settled.reasons == (ck.LOST,) and KEY not in world.read_text()
    assert _record() == recorded


def _keep_world(env: Path, monkeypatch) -> None:
    """The world fixture's settings set again after ``monkeypatch.undo``."""
    file_cfg = dict(config._file_cfg)
    monkeypatch.setattr(config, "_config_env", env)
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", False)
    monkeypatch.setattr(config, "_file_cfg", file_cfg)
    monkeypatch.setattr(config_env, "_file_cfg", file_cfg)
    monkeypatch.setattr(config, "JWT_SECRET", JWT)
    monkeypatch.delenv(KEY, raising=False)
    ck.reload_keys()


def test_a_start_without_the_key_makes_none_on_an_install_with_a_value_no_key_opens(world):
    ck.settle_at_start()
    with get_conn() as conn:
        conn.execute("INSERT INTO infra_credentials (mcp_name, credential_key, credential_value_enc, created_at, "
                     "updated_at) VALUES ('keys-test', 'odd', %s, 'x', 'x')",
                     (_fernet("some other key").encrypt(b"x").decode(),))
        conn.commit()
    _forget_key(world)
    assert ck.settle_at_start().reasons == (ck.LOST,) and KEY not in world.read_text()


def _under_another_key(name: str = "restored", raw: str = "the key of the install the database came from") -> str:
    value = _fernet(raw).encrypt(b"x").decode()
    with get_conn() as conn:
        conn.execute("INSERT INTO infra_credentials (mcp_name, credential_key, credential_value_enc, created_at, "
                     "updated_at) VALUES ('keys-test', %s, %s, 'x', 'x')", (name, value))
        conn.commit()
    return value


def _as_the_restore_leaves_it() -> None:
    """The restore's statement of its marks, run as scripts/restore.sh runs
    it after the dump: the source's record of the keys and its pass's mark
    deleted, the restore marked, the key's own mark set."""
    sql = re.search(r'^MARKS_SQL="(.*)"$', (ROOT / "scripts" / "restore.sh").read_text(), re.M).group(1)
    with get_conn() as conn:
        conn.execute(sql)
        conn.commit()


def _the_boots_stamp() -> None:
    from services.infra import platform_marks
    platform_marks.stamp_at_boot()


def _the_backups_key_added(world: Path) -> None:
    world.write_text(world.read_text() + f"{KEY}=the key of the install the database came from\n")
    config._file_cfg[KEY] = "the key of the install the database came from"
    ck.reload_keys()


def test_no_key_is_made_after_a_restore_that_brought_secrets_no_key_opens(world):
    """A database restored without its key's check: its secrets are under a
    key the settings file lacks, so no key is made, nothing moves, and the
    admins are told. The starts after it make none either, the boot's stamp
    having cleared the restore's mark; the backup's key added opens them,
    the key's start goes on, and the key's own mark goes."""
    _secrets(1)
    _under_another_key()
    _as_the_restore_leaves_it()
    before = _stored()
    assert ck.settle_at_start().reasons == (ck.RESTORED,) and KEY not in world.read_text()
    assert _stored() == before
    _the_boots_stamp()
    assert ck.settle_at_start().reasons == (ck.RESTORED,) and KEY not in world.read_text()
    _the_backups_key_added(world)
    settled = ck.settle_at_start()
    assert settled.reasons == () and settled.unopened == 0
    assert not task_store.get_platform_setting(ck.AWAITED_SETTING)


def test_a_restore_holds_back_the_key_whatever_the_starts_order(world):
    """The key's step reads the restore's own mark for the key: a start
    whose boot stamp ran first, clearing the restore's other mark, makes no
    key either."""
    _secrets(1)
    _under_another_key()
    _as_the_restore_leaves_it()
    _the_boots_stamp()
    assert ck.settle_at_start().reasons == (ck.RESTORED,) and KEY not in world.read_text()


def test_a_write_that_fails_at_the_first_start_after_a_restore_makes_no_key(world, monkeypatch):
    """The first start after such a restore writes nothing for the key's
    mark: a write that would fail changes nothing. No key is made then, nor at
    the next start, until the backup's key line is back."""
    _secrets(1)
    _under_another_key()
    _as_the_restore_leaves_it()
    real = ck._set_setting

    def refuse_the_mark(key, value):
        if key == ck.AWAITED_SETTING:
            raise psycopg.OperationalError("the write was cut")
        return real(key, value)

    with monkeypatch.context() as m:
        m.setattr(ck, "_set_setting", refuse_the_mark)
        ck.settle_at_start()
    assert KEY not in world.read_text()
    _the_boots_stamp()
    assert ck.settle_at_start().reasons == (ck.RESTORED,) and KEY not in world.read_text()
    _the_backups_key_added(world)
    assert ck.settle_at_start().reasons == () and _key_in(world)


def test_a_mark_with_no_closed_value_left_is_deleted_and_the_key_made(world):
    """The restored values were entered again with no key line added: no
    value is closed, so the mark goes at that start, even one that may not
    write the settings file, and the key is made once it may."""
    _secrets(1)
    _as_the_restore_leaves_it()
    world.chmod(0o444)
    assert ck.settle_at_start().reasons == (ck.UNWRITABLE,)
    assert not task_store.get_platform_setting(ck.AWAITED_SETTING)
    world.chmod(0o600)
    settled = ck.settle_at_start()
    assert settled.reasons == () and len(_key_in(world)) == 64


def test_an_install_with_a_secret_no_key_opens_gets_its_key_all_the_same(world):
    """An install that was not restored holds one value no key of it opens
    (a JWT_SECRET replaced long ago without the comma): its first start
    makes the key all the same, every other secret moves under it, that
    value stays as it is, and the admins are told how many do not open."""
    _secrets(2)
    stale = _under_another_key("stale", "a sign-in secret replaced long ago")
    settled = ck.settle_at_start()
    key = _key_in(world)
    assert settled.reasons == (ck.UNOPENED,) and settled.unopened == 1 and len(key) == 64
    stored = _stored()
    assert stale in stored and all(_opens(v, key) for v in stored if v != stale)
    assert not task_store.get_platform_setting(ck.ROWS_KEY_SETTING)


def test_the_restore_writes_the_keys_mark_with_its_other_marks():
    from services.infra import platform_marks
    sql = re.search(r'^MARKS_SQL="(.*)"$', (ROOT / "scripts" / "restore.sh").read_text(), re.M).group(1)
    for name in (ck.AWAITED_SETTING, ck.KEY_FINGERPRINTS_SETTING, ck.ROWS_KEY_SETTING, platform_marks.RESTORED):
        assert f"'{name}'" in sql, name


@pytest.mark.timeout(120)
def test_a_place_of_more_than_one_batch_moves_whole(world):
    """The pass reads each place in batches by its key: a place of more
    values than one batch, and a place keyed by two columns, end with every
    value under the key, each moved once."""
    n = ck._BATCH + 5
    with get_conn() as conn:
        conn.execute("INSERT INTO pinned_apps (id, agent, slug, rel_path, created_at, updated_at) "
                     "VALUES ('keys-app', 'helper', 'a', 'a', 'x', 'x')")
        for i in range(n):
            locked = _fernet(JWT).encrypt(f"v{i}".encode()).decode()
            conn.execute("INSERT INTO infra_credentials (mcp_name, credential_key, credential_value_enc, "
                         "created_at, updated_at) VALUES ('keys-test', %s, %s, 'x', 'x')", (f"k{i:04d}", locked))
            conn.execute("INSERT INTO app_secrets (app_id, name, value_enc, updated_at) "
                         "VALUES ('keys-app', %s, %s, 'x')", (f"s{i:04d}", locked))
        conn.commit()
    settled = ck.settle_at_start()
    key = _key_in(world)
    assert settled == ck.Settled((), 2 * n, 0)
    with get_conn() as conn:
        values = [r["v"] for r in conn.execute(
            "SELECT credential_value_enc AS v FROM infra_credentials UNION ALL SELECT value_enc FROM app_secrets")]
    assert len(values) == 2 * n and all(_opens(v, key) for v in values)
    assert ck.settle_at_start() == ck.Settled((), 0, 0)


def test_empty_and_default_values_are_no_secrets(world):
    """A 2.0 install holds '' where an OAuth client has no secret and in an
    engine subscription's default, and '{}' in a tool instance with no
    field: none of them is a value no key opens, so the first start makes
    its key, tells nobody, and marks the pass done."""
    with get_conn() as conn:
        conn.execute("INSERT INTO oauth_client_registrations (issuer, redirect_uri, registration_endpoint, "
                     "client_id, created_at) VALUES ('https://id.invalid', 'https://r.invalid', "
                     "'https://reg.invalid', 'public-client', 'x')")
        conn.execute("INSERT INTO mcp_instances (mcp_name, instance_name, created_at, updated_at) "
                     "VALUES ('keys-tool', 'default', 'x', 'x')")
        conn.execute("INSERT INTO execution_layer_subscriptions (id, layer, provider, auth_type, created_at, "
                     "updated_at) VALUES ('keys-sub', 'claude-code-cli', 'anthropic', 'oauth', 'x', 'x')")
        conn.commit()
    _secrets(1)
    settled = ck.settle_at_start()
    assert settled == ck.Settled((), 2, 0)
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ck._fingerprint(_key_in(world))


def test_a_start_that_could_not_record_its_keys_moves_nothing(world, monkeypatch):
    """The record is what a backup asks its keys by: a start that could not
    write it moves no secret and sets no mark, and the next start does both."""
    _secrets()
    before = _stored()
    with monkeypatch.context() as m:
        m.setattr(ck, "record_key_fingerprints", lambda: False)
        settled = ck.settle_at_start()
    assert settled.moved == 0 and _stored() == before and _key_in(world)
    assert not task_store.get_platform_setting(ck.ROWS_KEY_SETTING)
    assert ck.settle_at_start().moved == len(before)
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ck._fingerprint(_key_in(world))


def _down(*a, **k):
    raise psycopg.OperationalError("the database went away")


class _RefusingRecord:
    """A connection of the pool whose read of the record of the keys fails."""

    def __init__(self):
        self.cm = get_conn()

    def __enter__(self):
        self.conn = self.cm.__enter__()
        return self

    def __exit__(self, *exc):
        return self.cm.__exit__(*exc)

    def execute(self, sql, params=()):
        if "platform_settings WHERE key=%s" in sql and ck.KEY_FINGERPRINTS_SETTING in (params or ()):
            raise psycopg.OperationalError("the read was cut")
        return self.conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self.conn, name)


@pytest.mark.parametrize("unread", ["the database", "the record", "the stored values"])
def test_a_read_that_fails_makes_no_key_and_the_next_start_asks_again(world, monkeypatch, caplog, unread):
    """The key line is missing and the database does not answer the start's
    two questions (does the record name a key, does a stored value open with
    none): a failed read is no answer, so no key is made, nothing moves, and
    the next start asks again."""
    if unread != "the record":
        _secrets()
    ck.settle_at_start()
    if unread == "the stored values":
        task_store.set_platform_setting(ck.KEY_FINGERPRINTS_SETTING, "")
        task_store.set_platform_setting(ck.AWAITED_SETTING, "1")
    recorded = _record()
    _forget_key(world)
    before = _stored()
    with monkeypatch.context() as m:
        if unread == "the database":
            m.setattr(ck, "get_conn", _down)
        elif unread == "the record":
            m.setattr(ck, "get_conn", lambda *a, **k: _RefusingRecord())
        else:
            m.setattr(ck, "_values", lambda place, after: ("SELECT 1/0 AS v", []))
        with caplog.at_level("ERROR", logger=ck.__name__):
            settled = ck.settle_at_start()
    assert settled.reasons == () and ck.last_settled is None
    assert KEY not in world.read_text() and _stored() == before and _record() == recorded
    assert "The database could not be read at this start" in caplog.text
    lost = ck.RESTORED if unread == "the stored values" else ck.LOST
    assert ck.settle_at_start().reasons == (lost,) and KEY not in world.read_text()


def test_a_key_line_removed_during_the_pass_is_put_back(world, monkeypatch):
    _secrets()
    real = ck._move_all

    def removes(first):
        out = real(first)
        world.write_text("".join(ln for ln in world.read_text().splitlines(keepends=True) if not ln.startswith(KEY)))
        return out

    monkeypatch.setattr(ck, "_move_all", removes)
    settled = ck.settle_at_start()
    key = config._file_cfg[KEY]
    assert _key_in(world) == key and settled.reasons == ()
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ck._fingerprint(key)


def test_a_key_line_another_value_took_during_the_pass_leaves_the_pass_unmarked(world, monkeypatch):
    _secrets()
    real = ck._move_all

    def replaced(first):
        out = real(first)
        world.write_text(world.read_text().replace(f"{KEY}={first}", f"{KEY}={'o' * 64}"))
        return out

    monkeypatch.setattr(ck, "_move_all", replaced)
    settled = ck.settle_at_start()
    assert settled.reasons == (ck.UNWRITABLE,)
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ""


def test_a_start_without_a_key_moves_nothing_and_sets_no_mark(world):
    ck.settle_at_start()
    key = _key_in(world)
    _forget_key(world)
    with get_conn() as conn:
        conn.execute("INSERT INTO infra_credentials (mcp_name, credential_key, credential_value_enc, created_at, "
                     "updated_at) VALUES ('keys-test', 'under-key', %s, 'x', 'x')",
                     (_fernet(key).encrypt(b"x").decode(),))
        conn.commit()
    before = _stored()[:1]
    settled = ck.settle_at_start()
    assert settled == ck.Settled((ck.LOST,), 0, 0)
    assert _stored()[:1] == before
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ""


def test_a_start_without_its_key_clears_the_pass_mark(world):
    ck.settle_at_start()
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING)
    _forget_key(world)
    ck.settle_at_start()
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ""


def test_a_secret_stored_while_the_key_was_missing_moves_under_it_when_the_line_is_back(world):
    ck.settle_at_start()
    key = _key_in(world)
    _forget_key(world)
    ck.settle_at_start()
    credential_store.set_infra_credentials("keys-test", {"meanwhile": "stored without the key"})
    with get_conn() as conn:
        meanwhile = conn.execute("SELECT credential_value_enc AS v FROM infra_credentials "
                                 "WHERE credential_key='meanwhile'").fetchone()["v"]
    assert _opens(meanwhile, JWT)
    world.write_text(world.read_text() + f"{KEY}={key}\n")
    ck.reload_keys()
    settled = ck.settle_at_start()
    assert settled.reasons == () and settled.moved == 1
    assert all(_opens(v, key) for v in _stored()[:1])
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ck._fingerprint(key)


def test_a_secret_no_key_opens_stays_and_the_admins_are_told_its_count(world):
    world.write_text(world.read_text() + f"{KEY}={'w' * 64}\n")
    _secrets(1)
    odd = _fernet("a key nobody has").encrypt(b"x").decode()
    with get_conn() as conn:
        conn.execute("INSERT INTO infra_credentials (mcp_name, credential_key, credential_value_enc, created_at, "
                     "updated_at) VALUES ('keys-test', 'odd', %s, 'x', 'x')", (odd,))
        conn.commit()
    settled = ck.settle_at_start()
    assert settled.reasons == (ck.UNOPENED,) and settled.unopened == 1
    assert odd in _stored()
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ""


def test_a_value_changed_during_the_pass_is_left_as_written(world, monkeypatch):
    _secrets(1)
    key = "w" * 64
    world.write_text(world.read_text() + f"{KEY}={key}\n")
    config._file_cfg[KEY] = key
    ck.reload_keys()
    written = _fernet(key).encrypt(b"written meanwhile").decode()
    real_rotate = ck._get_fernet().rotate

    def rotate(token):
        with get_conn() as conn:
            conn.execute("UPDATE infra_credentials SET credential_value_enc=%s WHERE credential_key='k0'",
                         (written,))
            conn.commit()
        return real_rotate(token)

    monkeypatch.setattr(ck._get_fernet(), "rotate", rotate)
    ck._move_place(ck.ENCRYPTED_PLACES[1], _fernet(key), ck._get_fernet())
    assert _stored()[0] == written


def test_a_new_first_key_moves_every_secret_again(world):
    _secrets()
    ck.settle_at_start()
    old = _key_in(world)
    world.write_text(world.read_text().replace(f"{KEY}={old}", f"{KEY}={'n' * 64},{old}"))
    config._file_cfg[KEY] = f"{'n' * 64},{old}"
    ck.reload_keys()
    assert ck.settle_at_start().moved == 4
    assert all(_opens(v, "n" * 64) for v in _stored())
    assert task_store.get_platform_setting(ck.ROWS_KEY_SETTING) == ck._fingerprint("n" * 64)


def test_a_key_from_the_environment_alone_is_named_to_the_admins(world, monkeypatch):
    monkeypatch.setenv(KEY, "e" * 64)
    ck.reload_keys()
    _secrets()
    settled = ck.settle_at_start()
    assert settled.reasons == (ck.ENVIRONMENT,) and KEY not in world.read_text()
    assert all(_opens(v, "e" * 64) for v in _stored())


def test_a_hosted_install_makes_and_keeps_its_key_the_same_way(world, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True, raising=False)
    _secrets()
    settled = ck.settle_at_start()
    key = _key_in(world)
    assert settled.reasons == () and len(key) == 64 and all(_opens(v, key) for v in _stored())


# ── the list and the check ───────────────────────────────────────────────────

def _enc_columns() -> set[tuple[str, str]]:
    """Every column whose name ends in ``_enc``, by table, read from the
    schema modules' statements."""
    found = set()
    for path in (PROXY / "storage").rglob("*.py"):
        text = path.read_text()
        for table, body in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\n\s*\)", text, re.S):
            found |= {(table, col) for col in re.findall(r"\b(\w+_enc)\s+TEXT", body)}
        for table, col in re.findall(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+_enc)\b", text):
            found.add((table, col))
        for table, col in re.findall(r'"(\w+)",\s*\n?\s*"(\w+_enc) TEXT', text):
            found.add((table, col))
    return found


def _enc_settings() -> set[str]:
    names = set()
    for path in PROXY.rglob("*.py"):
        if "tests" in path.parts or "venv" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            if (isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", ""))
                    == "set_platform_setting" and node.args and isinstance(node.args[0], ast.Constant)
                    and str(node.args[0].value).endswith("_enc")):
                names.add(node.args[0].value)
    return names


def test_every_encrypted_column_is_in_the_list():
    listed = {(p.table, p.column) for p in ck.ENCRYPTED_PLACES if not p.only}
    columns = _enc_columns()
    assert columns, "the schema scan found no column"
    assert columns <= listed, f"a column that holds a secret is not in ENCRYPTED_PLACES: {columns - listed}"
    assert _enc_settings() >= {"smtp_password_enc", "turnstile_secret_key_enc"}
    assert any(p.table == "platform_settings" and p.only == "right(key, 4) = '_enc'" for p in ck.ENCRYPTED_PLACES)


def test_the_check_reads_every_place(world, monkeypatch, caplog):
    """A value no key opens, in a place the old check never sampled, is named."""
    task_store.set_platform_setting("smtp_password_enc", _fernet("not this install's").encrypt(b"x").decode())
    with caplog.at_level("ERROR"):
        ck.startup_key_canary()
    assert "CREDENTIAL KEY MISMATCH" in caplog.text and "platform settings" in caplog.text
    queried = []
    real = ck.get_conn

    class Spy:
        def __init__(self):
            self.inner = real()

        def __enter__(self):
            conn = self.inner.__enter__()
            orig = conn.execute

            def execute(sql, *a, **k):
                queried.append(sql)
                return orig(sql, *a, **k)
            conn.execute = execute
            return conn

        def __exit__(self, *a):
            return self.inner.__exit__(*a)

    monkeypatch.setattr(ck, "get_conn", Spy)
    ck.startup_key_canary()
    for place in ck.ENCRYPTED_PLACES:
        assert any(f"FROM {place.table} " in q and place.column in q for q in queried), place


# ── the admins are told ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_each_reason_is_told_once_and_again_only_when_it_changes(world, monkeypatch):
    from services.infra import credential_key_notice as notice
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    monkeypatch.setattr(ck, "last_settled", ck.Settled((ck.UNWRITABLE,), 0, 0))
    assert await notice.tell_admins()
    assert await notice.tell_admins() is None
    assert len(fired.call_args_list) == 1
    body = fired.call_args.kwargs["body"]
    assert body.startswith(f"OtoDock could not save the new key to the stored passwords and sign-ins in {world}.")
    monkeypatch.setattr(ck, "last_settled", ck.Settled((ck.UNOPENED,), 0, 3))
    assert await notice.tell_admins()
    assert fired.call_args.kwargs["body"].startswith("3 stored passwords or sign-ins cannot be opened with any key")
    monkeypatch.setattr(ck, "last_settled", ck.Settled((), 0, 0))
    assert await notice.tell_admins() is None and len(fired.call_args_list) == 2
    assert task_store.get_platform_setting(notice.FLAG) == ""


@pytest.mark.asyncio
async def test_a_lost_key_tells_the_admins_where_to_find_it(world, monkeypatch):
    from services.infra import credential_key_notice as notice
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    ck.settle_at_start()
    _forget_key(world)
    ck.settle_at_start()
    assert await notice.tell_admins()
    body = fired.call_args.kwargs["body"]
    assert body.startswith(f"The line CREDENTIAL_ENCRYPTION_KEY is missing from {world}.")
    assert ("Copy the line from a backup's env file, or from .env.after-update in the newest backups/upgrade "
            "folder.") in body
    assert fired.call_args.kwargs["severity"] == "warning"


_IN_DOCKER = ".env in the install's folder (config.env in an install from source)"


@pytest.mark.parametrize("docker", [False, True])
def test_the_notices_name_the_settings_file_as_the_admin_finds_it(world, monkeypatch, docker):
    """In a container the server cannot see the file's name on the host:
    the notices name .env in an install's folder and config.env in an
    install from source. Without Docker they name the file's path."""
    from services.infra import credential_key_notice as notice
    monkeypatch.setattr(config, "RUNNING_IN_DOCKER", docker)
    where = _IN_DOCKER if docker else str(world)
    fix = ("On the Docker host, run chmod 600 on that file, and do not mount it read-only." if docker
           else "The account OtoDock runs as must own that file.")
    assert notice._notice(ck.UNWRITABLE, 0) == ("OtoDock could not save its new key", (
        f"OtoDock could not save the new key to the stored passwords and sign-ins in {where}. Nothing has "
        f"changed, and everything works as before. {fix} Then restart OtoDock."))
    assert notice._notice(ck.LOST, 0) == ("The key to the stored passwords is missing", (
        f"The line CREDENTIAL_ENCRYPTION_KEY is missing from {where}. Stored passwords and sign-ins do not open "
        "until it is back. OtoDock makes no new key meanwhile. Copy the line from a backup's env file, or from "
        ".env.after-update in the newest backups/upgrade folder. Then restart OtoDock. If no copy is left, add "
        "the line with a new random value of 32 characters or more. Then restart, and enter the passwords and "
        "sign-ins again."))
    assert notice._notice(ck.ENVIRONMENT, 0) == ("No backup holds the key", (
        f"The key to the stored passwords and sign-ins is set in OtoDock's environment, and not in {where}. A "
        "backup copies that file, so no backup holds the key. Add the line CREDENTIAL_ENCRYPTION_KEY with the "
        "same value to that file. Then restart OtoDock."))
    assert notice._notice(ck.UNOPENED, 2) == ("Some stored passwords do not open", (
        "2 stored passwords or sign-ins cannot be opened with any key of this install. They stay as they are, and "
        "everything else works. Their key is an older value of the CREDENTIAL_ENCRYPTION_KEY line, an earlier "
        f"JWT_SECRET, or a restored backup's key. If you have it, add it at the end of that line in {where}, "
        "after a comma. Then restart OtoDock. If you do not, enter those passwords and sign-ins again."))
    assert "chown" not in "".join(b for r in (ck.UNWRITABLE, ck.LOST) for _t, b in [notice._notice(r, 0)])
    # After a restore the key is the backup's: a backup taken before its key holds no key line, only its JWT_SECRET.
    assert notice._notice(ck.RESTORED, 0) == ("The key to the stored passwords is missing", (
        f"No key in {where} can open some of the passwords and sign-ins restored from a backup. OtoDock makes no new "
        "key meanwhile. Copy the line CREDENTIAL_ENCRYPTION_KEY from the backup's env file into "
        f"{where}. If the backup's env file has no such line, add the line CREDENTIAL_ENCRYPTION_KEY with the "
        "value of its JWT_SECRET. Then restart OtoDock. Without the backup's env file, add the line "
        "with a new random value of 32 characters or more. Then restart, and enter those passwords and sign-ins "
        "again."))

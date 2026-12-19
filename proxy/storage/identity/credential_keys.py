"""The key that locks every stored secret, and the start's checks of it.

Every secret the platform stores is Fernet under a MultiFernet: the keys of
``CREDENTIAL_ENCRYPTION_KEY`` (the settings file or the environment; the
first one encrypts), the whole value when it differs, then the key derived
from JWT_SECRET, which only decrypts once a key exists. The install's key is
made by its first start (``settle_at_start``): written into the settings file
and read back, recorded by fingerprint, and only then is every stored secret
written again under it. A key once recorded is never replaced while it is
missing. The start also judges the secrets' length floor and samples every
place that holds a secret (``startup_key_canary``).

All functions are synchronous (called via asyncio.to_thread from async code).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
from typing import NamedTuple

import psycopg
from cryptography.fernet import InvalidToken

import config
from storage.pg import get_conn

logger = logging.getLogger(__name__)

_fernet = None


def _configured_keys() -> list[str]:
    return [k.strip() for k in config.credential_key_setting().split(",") if k.strip()]


def _derived_key(raw: str) -> bytes:
    """A value's Fernet key: ``sha256(value)``, the derivation 1.7.0 used for
    ``CREDENTIAL_ENCRYPTION_KEY`` and ``JWT_SECRET`` alike, so any string
    works and a key set in the environment before keeps its rows."""
    return base64.urlsafe_b64encode(hashlib.sha256(raw.encode()).digest())


def reload_keys() -> None:
    """The key list is read again at its next use: a key the start wrote is
    used from then on."""
    global _fernet
    _fernet = None


def _get_fernet():
    global _fernet
    if _fernet is not None:
        return _fernet
    try:
        from cryptography.fernet import Fernet, MultiFernet
    except ImportError as exc:
        raise RuntimeError("cryptography package required – pip install cryptography") from exc
    keys = _configured_keys()
    # 1.7.0 took the whole value as one key: one with a comma or surrounding
    # whitespace in it still opens the rows it wrote (decrypt only).
    whole = config.credential_key_setting()
    raws = keys + ([whole] if whole and whole not in keys else []) + [config.JWT_SECRET]
    _fernet = MultiFernet([Fernet(_derived_key(raw)) for raw in raws])
    return _fernet


def _encrypt(value: str) -> str:
    return _get_fernet().encrypt(value.encode()).decode()


def _decrypt(enc: str) -> str:
    return _get_fernet().decrypt(enc.encode()).decode()


def encrypt_secret(value: str) -> str:
    """Encrypt a secret another table stores (e.g. a machine's browser
    extension token) with the credential-store key, so it shares the same
    at-rest guarantees. Its column belongs in ``ENCRYPTED_PLACES``, which the
    start's pass and check read (a test holds the list whole)."""
    return _encrypt(value)


def decrypt_secret(enc: str) -> str:
    return _decrypt(enc)


#: The platform setting that remembers the fingerprint of every value the
#: secret floor accepted, per secret (never listed by any route).
FLOOR_SETTING = "secret_floor_fingerprints"
#: The platform setting that names every key this install can decrypt with,
#: by fingerprint, written at every boot: a backup's manifest copies the
#: source's, and restore.sh compares it with the target's before it restores.
KEY_FINGERPRINTS_SETTING = "credential_key_fingerprints"
_FLOOR_LABEL = b"otodock secret floor"
_FLOOR_KEEP = 16


def _fingerprint(value: str) -> str:
    return hmac.new(value.encode(), _FLOOR_LABEL, hashlib.sha256).hexdigest()[:32]


def key_fingerprints() -> dict[str, str]:
    """``{fingerprint: label}`` of the decrypting set ``_get_fernet`` builds:
    the comma entries of CREDENTIAL_ENCRYPTION_KEY in order, the whole value
    when it differs, then JWT_SECRET. Labels name a line of config.env, never
    a value."""
    keys = _configured_keys()
    out: dict[str, str] = {}
    for n, raw in enumerate(keys, 1):
        out.setdefault(_fingerprint(raw), f"CREDENTIAL_ENCRYPTION_KEY entry {n}")
    whole = config.credential_key_setting()
    if whole and whole not in keys:
        out.setdefault(_fingerprint(whole), "CREDENTIAL_ENCRYPTION_KEY as one value")
    out.setdefault(_fingerprint(config.JWT_SECRET), "JWT_SECRET")
    return out


def record_key_fingerprints() -> bool:
    """Write ``KEY_FINGERPRINTS_SETTING`` for this boot's decrypting set;
    whether it was written. A database error skips it: the boot must not
    fail on it, and no secret moves at a start that could not record."""
    try:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO platform_settings (key, value) VALUES (%s, %s) "
                "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
                (KEY_FINGERPRINTS_SETTING, json.dumps(key_fingerprints(), sort_keys=True)))
            conn.commit()
    except psycopg.Error as e:
        logger.debug("credential key fingerprints not written: %s", e)
        return False
    return True


def _install_has_users() -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT EXISTS (SELECT 1 FROM users) AS e").fetchone()["e"]


def judge_secret_floor() -> None:
    """The length floor on ``JWT_SECRET`` and on the first configured
    credential key (``config.SECRET_MIN_LENGTH``), judged at boot after the
    schema. A short value an install already ran on only warns: one seen at
    an earlier boot, or, at the first boot that judges (the upgrade), the
    value an install with users is running on. A short value never seen
    before (a fresh install, or a value newly set) refuses the boot. Every
    accepted fingerprint is remembered, so restoring an earlier value (the
    key canary's own advice) is never refused. A database error skips the
    judge: the boot must not fail on it."""
    checks = [("JWT_SECRET", config.JWT_SECRET)]
    keys = _configured_keys()
    if keys:
        checks.append(("CREDENTIAL_ENCRYPTION_KEY", keys[0]))
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT value FROM platform_settings WHERE key=%s",
                               (FLOOR_SETTING,)).fetchone()
        record = json.loads(row["value"]) if row and row["value"] else None
        has_users = _install_has_users() if record is None else True
    except (psycopg.Error, ValueError) as e:
        logger.debug("secret floor skipped: %s", e)
        return
    seen: dict[str, list[str]] = record if isinstance(record, dict) else {}
    floor = config.SECRET_MIN_LENGTH
    refused: list[str] = []
    for name, value in checks:
        fp = _fingerprint(value)
        known = list(seen.get(name) or [])
        if len(value) >= floor or fp in known or (record is None and has_users):
            if fp not in known:
                seen[name] = (known + [fp])[-_FLOOR_KEEP:]
            if len(value) < floor:
                logger.warning(_floor_advice(name, len(value)))
        else:
            refused.append(name)
    if refused:
        msg = (f"{' and '.join(refused)} must be at least {floor} characters: a new value "
               f"shorter than that is refused. Set a random value (openssl rand -base64 48) "
               f"in config.env and restart.")
        logger.critical(msg)
        raise RuntimeError(msg)
    try:
        with get_conn() as conn:
            conn.execute(
                "INSERT INTO platform_settings (key, value) VALUES (%s, %s) "
                "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value",
                (FLOOR_SETTING, json.dumps(seen, sort_keys=True)))
            conn.commit()
    except psycopg.Error as e:
        logger.debug("secret floor record not written: %s", e)


def _floor_advice(name: str, length: int) -> str:
    if name == "JWT_SECRET":
        return (f"JWT_SECRET is {length} characters, shorter than the "
                f"{config.SECRET_MIN_LENGTH} the platform asks for. Replace it this way: in config.env "
                "put its current value at the end of the CREDENTIAL_ENCRYPTION_KEY line, after a comma "
                "(it opens the secrets stored before the install's key), then set JWT_SECRET to a new "
                "random value (openssl rand -base64 48) and restart. Everyone signs in again.")
    return (f"CREDENTIAL_ENCRYPTION_KEY's first key is {length} characters, shorter than "
            f"the {config.SECRET_MIN_LENGTH} the platform asks for: put a new random value "
            "first and keep this one after it (it then only decrypts), and restart.")


#: The name of the key's line in the settings file.
KEY_NAME = "CREDENTIAL_ENCRYPTION_KEY"
#: The label the record gives the key that locks: a record that names it was
#: written by a start that held the key.
FIRST_KEY_LABEL = "CREDENTIAL_ENCRYPTION_KEY entry 1"
#: The platform setting that names, by fingerprint, the first key every
#: stored secret was written again under (the pass is done for that key).
ROWS_KEY_SETTING = "credential_rows_key"
#: The key's own mark, which scripts/restore.sh writes in the statement of its
#: other marks: while it is set, a start with no key line makes none as long
#: as a stored value opens with no key. A start that finds none closed, or that
#: records a key, deletes it.
AWAITED_SETTING = "credential_key_awaited"
_BATCH = 200


class Place(NamedTuple):
    """A column that holds secrets locked with the key: its table, the
    columns of its primary key, the words the check's line uses, and a
    condition when only some rows of the table hold a secret."""
    table: str
    column: str
    key: tuple[str, ...]
    label: str
    only: str = ""


#: Every place that holds a secret locked with the key. The start's pass and
#: its check read it; ``test_every_encrypted_column_is_in_the_list`` fails on
#: a column ending in ``_enc``, or a platform setting ending in ``_enc``, that
#: it lacks.
ENCRYPTED_PLACES: tuple[Place, ...] = (
    Place("user_credentials", "credential_value_enc", ("id",), "user MCP credentials"),
    Place("infra_credentials", "credential_value_enc", ("id",), "infrastructure credentials"),
    Place("execution_layer_subscriptions", "credential_data_enc", ("id",), "provider subscriptions"),
    Place("users", "totp_secret_enc", ("sub",), "2FA/TOTP enrollments"),
    Place("users", "totp_recovery_enc", ("sub",), "2FA recovery codes"),
    Place("app_secrets", "value_enc", ("app_id", "name"), "app secrets"),
    Place("mcp_instances", "field_values_enc", ("id",), "tool instances' fields"),
    Place("oauth_client_registrations", "client_secret_enc", ("id",), "OAuth client registrations"),
    Place("oauth_client_registrations", "registration_access_token_enc", ("id",), "OAuth client registrations"),
    Place("webhook_subscriptions", "signing_secret_enc", ("id",), "webhook subscriptions"),
    Place("remote_machines", "browser_extension_token_enc", ("id",), "machines' browser extension tokens"),
    Place("platform_settings", "value", ("key",), "platform settings", only="right(key, 4) = '_enc'"),
)

#: Why the admins are told at this start: the key could not be saved, the
#: key the record names is missing, the key is set in the environment
#: alone, values that no key opens.
UNWRITABLE, LOST, ENVIRONMENT, UNOPENED = "unwritable", "lost", "environment", "unopened"
#: No key line, and a restore brought values none of the keys opens: their key is the backup's.
RESTORED = "restored"


class Settled(NamedTuple):
    """What the start's ``settle_at_start`` found: the reasons the admins
    are told, the secrets it wrote again and those no key opens."""
    reasons: tuple[str, ...]
    moved: int
    unopened: int


#: The last start's outcome, for the admins' notice once the start is over.
last_settled: Settled | None = None


def _values(place: Place, after: list | None) -> tuple[str, list]:
    cols = ", ".join(place.key)
    cond = [f"{place.column} IS NOT NULL", f"{place.column} <> ''", f"{place.column} <> '{{}}'"]
    if place.only:
        cond.append(place.only)
    params: list = []
    if after is not None:
        cond.append(f"({cols}) > ({', '.join(['%s'] * len(place.key))})")
        params = list(after)
    return (f"SELECT {cols}, {place.column} AS v FROM {place.table} WHERE {' AND '.join(cond)} "
            f"ORDER BY {cols} LIMIT {_BATCH}"), params


def _move_place(place: Place, first, every) -> tuple[int, int]:
    """Every value of one place written again under the first key, in
    batches by primary key, each its own transaction. A value the first key
    opens stays; one another key opens is rotated and written only where the
    column still holds what was read (a value changed meanwhile was written
    under the first key); one no key opens stays as it is and is counted."""
    moved = unopened = 0
    after: list | None = None
    where = " AND ".join(f"{k} = %s" for k in place.key)
    while True:
        sql, params = _values(place, after)
        try:
            with get_conn() as conn:
                rows = conn.execute(sql, params).fetchall()
                for row in rows:
                    value = row["v"].encode()
                    try:
                        first.decrypt(value)
                        continue
                    except InvalidToken:
                        pass
                    try:
                        again = every.rotate(value).decode()
                    except InvalidToken:
                        unopened += 1
                        continue
                    cur = conn.execute(
                        f"UPDATE {place.table} SET {place.column} = %s WHERE {where} AND {place.column} = %s",
                        (again, *[row[k] for k in place.key], row["v"]))
                    moved += cur.rowcount
                conn.commit()
        except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
            return moved, unopened
        if len(rows) < _BATCH:
            return moved, unopened
        after = [rows[-1][k] for k in place.key]


def _move_all(first_raw: str) -> tuple[int, int]:
    from cryptography.fernet import Fernet
    first, every = Fernet(_derived_key(first_raw)), _get_fernet()
    moved = unopened = 0
    for place in ENCRYPTED_PLACES:
        m, u = _move_place(place, first, every)
        moved, unopened = moved + m, unopened + u
    return moved, unopened


def _setting(key: str, *, fail_closed: bool = False) -> str:
    """A platform setting, "" when it is not set. A read that fails is ""
    too, unless ``fail_closed``: then it raises, and only an absent table
    reads as no setting."""
    try:
        with get_conn() as conn:
            row = conn.execute("SELECT value FROM platform_settings WHERE key=%s", (key,)).fetchone()
    except psycopg.errors.UndefinedTable:
        return ""
    except psycopg.Error:
        if fail_closed:
            raise
        return ""
    return (row["value"] or "") if row else ""


def _set_setting(key: str, value: str | None) -> None:
    """Write a platform setting, or delete it when ``value`` is None."""
    with get_conn() as conn:
        if value is None:
            conn.execute("DELETE FROM platform_settings WHERE key=%s", (key,))
        else:
            conn.execute("INSERT INTO platform_settings (key, value) VALUES (%s, %s) "
                         "ON CONFLICT(key) DO UPDATE SET value=EXCLUDED.value", (key, value))
        conn.commit()


def _record_holds_a_key() -> bool:
    """Whether the record of the last start names the key that locks: the
    stored secrets may be under it."""
    try:
        labels = json.loads(_setting(KEY_FINGERPRINTS_SETTING, fail_closed=True) or "{}").values()
    except (ValueError, AttributeError):
        return False
    return FIRST_KEY_LABEL in labels


def _a_restore_brought_values_no_key_opens() -> bool:
    """Whether a restore brought stored values that open with none of the
    keys: the restore's mark is set and such a value is there. A mark with no
    such value left is deleted; a delete that fails raises, and no key is
    made at this start."""
    if not _setting(AWAITED_SETTING, fail_closed=True):
        return False
    if _a_value_no_key_opens():
        return True
    _set_setting(AWAITED_SETTING, None)
    return False


def _forget_the_wait() -> None:
    """A start that recorded its key: the record names it from now on, so a
    restore's values no longer wait on the key's own mark."""
    try:
        _set_setting(AWAITED_SETTING, None)
    except psycopg.Error as e:
        logger.debug("the key's wait not cleared: %s", e)


def _a_value_no_key_opens() -> bool:
    """Whether a stored value opens with none of this process's keys: then
    secrets are locked with a key that is missing (a database restored without
    its key's check, a key line lost with its record). A read that fails
    raises: only an absent table or column reads as a place with no value."""
    every = _get_fernet()
    for place in ENCRYPTED_PLACES:
        after: list | None = None
        while True:
            sql, params = _values(place, after)
            try:
                with get_conn() as conn:
                    rows = conn.execute(sql, params).fetchall()
            except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
                break
            for row in rows:
                try:
                    every.decrypt(row["v"].encode())
                except InvalidToken:
                    return True
            if len(rows) < _BATCH:
                break
            after = [rows[-1][k] for k in place.key]
    return False


def _file_entries() -> list[str]:
    """The key's entries in the settings file as it is now."""
    return [k.strip() for k in config.config_file_value(KEY_NAME).split(",") if k.strip()]


def _save_key(value: str) -> str:
    """The key appended to the settings file under its lock, synced and read
    back; the first entry the file holds now (another start's, when it was
    first), taken into this process. "" when it was not written."""
    try:
        config.add_config_line(KEY_NAME, value, need_lock=True)
    except OSError as e:
        logger.warning("The key to the stored passwords and sign-ins could not be saved in %s (%s): "
                       "no secret moves, and the admins are told.", config._config_env, type(e).__name__)
        return ""
    reload_keys()
    entries = _configured_keys()
    return entries[0] if entries else ""


def settle_at_start() -> Settled:
    """The start's one step for the key, run once before any secret is used.

    1. The key list: the environment, then the settings file, which is read
       again before a start decides it has no key (another start may have
       written it since this process loaded the file).
    2. No key, and the record of the last start names one, or a restore
       brought stored values that open with none of the keys there are: the
       key is lost. None is made, nothing moves, the record is left as it
       is, the pass's mark is cleared, and the admins are told. A read of the
       database that fails here makes no key either, and the next start asks
       again. A value no key opens on an install that was not restored is no
       reason: the key is made, the value stays as it is, and the pass
       counts it.
    3, 4. No key: one is made, written into the settings file and read back.
       Not written: none is used and nothing moves; the admins are told.
    5. The length floor judged, the decrypting set recorded. Not recorded:
       nothing moves.
    6. Unless the mark says the pass is done for the first key, every stored
       secret is written again under it. Then the settings file is read once
       more: a key line gone since is written again, and the mark is set only
       when the file holds the key and every value opened.
    7. The check samples every place."""
    global last_settled
    reasons: list[str] = []
    keys = _configured_keys()
    from_env = bool(os.environ.get(KEY_NAME, "").strip())
    if not keys and config.reread_config_line(KEY_NAME):
        reload_keys()
        keys = _configured_keys()
    if keys and from_env and keys[0] not in _file_entries():
        reasons.append(ENVIRONMENT)
    if not keys:
        try:
            own = _record_holds_a_key()
            restored = not own and _a_restore_brought_values_no_key_opens()
        except psycopg.Error as e:
            # A failed read cannot tell a lost key from none: no key is made.
            logger.error("The database could not be read at this start (%s): no key to the stored passwords "
                         "and sign-ins is made, and nothing moves. The next start tries again.", type(e).__name__)
            last_settled = None
            return Settled((), 0, 0)
        if own or restored:
            judge_secret_floor()
            clear_pass_mark()
            if own:
                logger.error("The key that opens the stored passwords and sign-ins is missing from %s: "
                             "no key is made and no secret moves. Put the %s line back from a backup.",
                             config._config_env, KEY_NAME)
            else:
                logger.error("No key in %s can open some of the passwords and sign-ins restored from a backup: "
                             "no key is made and no secret moves. Add their key from the backup's env file.",
                             config._config_env)
            startup_key_canary()
            last_settled = Settled((LOST if own else RESTORED,), 0, 0)
            return last_settled
        made = _save_key(secrets.token_urlsafe(48))
        if made:
            keys = _configured_keys()
        else:
            reasons.append(UNWRITABLE)
    judge_secret_floor()
    recorded = record_key_fingerprints()
    if keys and recorded:
        _forget_the_wait()
    moved = unopened = 0
    if keys and recorded and _setting(ROWS_KEY_SETTING) != _fingerprint(keys[0]):
        moved, unopened = _move_all(keys[0])
        held = _key_still_held(keys[0], from_env)
        if not held:
            reasons.append(UNWRITABLE)
        if unopened:
            reasons.append(UNOPENED)
            logger.warning("%d stored passwords or sign-ins could not be opened with any key of this install: "
                           "they stay as they were.", unopened)
        if unopened or not held:
            clear_pass_mark()
        else:
            _mark_pass_done(keys[0])
        if moved:
            logger.info("Credential key: %d stored secrets written again under the install's key.", moved)
    startup_key_canary()
    last_settled = Settled(tuple(dict.fromkeys(reasons)), moved, unopened)
    return last_settled


def _key_still_held(first: str, from_env: bool) -> bool:
    """After the pass, the settings file is read once more: it must still
    hold the key every secret now opens with. A line gone since is written
    again; another value first on the line leaves this start's key in this
    process alone, so the pass is not marked done."""
    if from_env:
        return True
    entries = _file_entries()
    if entries[:1] == [first]:
        return True
    if entries:
        return False
    return _save_key(first) == first


def _mark_pass_done(first: str) -> None:
    try:
        _set_setting(ROWS_KEY_SETTING, _fingerprint(first))
    except psycopg.Error as e:
        logger.debug("the credential pass's mark not written: %s", e)


def clear_pass_mark() -> None:
    """The pass's mark deleted: a later backup asks every key its record
    names, and the next start reads every place again."""
    try:
        _set_setting(ROWS_KEY_SETTING, None)
    except psycopg.Error as e:
        logger.debug("the credential pass's mark not cleared: %s", e)


def startup_key_canary() -> None:
    """The start's check: a few values of every place that holds a secret
    are opened with this install's keys, and a value none opens is one loud
    line. Diagnosis only, it never raises."""
    bad: list[str] = []
    try:
        for place in ENCRYPTED_PLACES:
            sql, params = _values(place, None)
            sql = sql.replace(f"LIMIT {_BATCH}", "LIMIT 5")
            try:
                with get_conn() as conn:
                    rows = conn.execute(sql, params).fetchall()
            except psycopg.Error:
                continue  # table absent (partial install): not this probe's job
            for r in rows:
                try:
                    _decrypt(r["v"])
                except (InvalidToken, UnicodeDecodeError):
                    if place.label not in bad:
                        bad.append(place.label)
                    break
    except Exception as e:  # noqa: BLE001  # the boot's key canary must never take the boot down with it
        logger.debug("credential key canary skipped: %s", e)
        return
    if bad:
        logger.error(
            "CREDENTIAL KEY MISMATCH: stored %s cannot be decrypted with the keys of this install. "
            "They open with the CREDENTIAL_ENCRYPTION_KEY line of the settings file (%s), and those "
            "stored before the key was made also with JWT_SECRET. If the settings file was recreated "
            "(the install moved to a new folder, an older copy put back), put both lines back from a "
            "backup's env file and restart; or enter the affected passwords and sign-ins again: 2FA "
            "sign-in fails, provider subscriptions report 'no subscription', tool credentials read "
            "back empty until then.",
            " + ".join(bad), config._config_env,
        )

"""Chat search ignores accents, capitals and the final sigma: the database's
side of it on a released install.

A fresh database is born with the column that folds; a 2.0 database gets it
at its first start, with every chat it holds found at once; a second start
changes nothing. A database user that may not add the ``unaccent`` extension
starts all the same and searches as before, the admins are told once, and
the first start after an admin added the extension finishes the job."""

from __future__ import annotations

import contextlib
import logging
import os
import re
import uuid
from unittest.mock import AsyncMock
from urllib.parse import urlparse, urlunparse

import psycopg
import pytest
from psycopg.rows import dict_row

from storage import database as task_store, schema
from storage.chat import db_chat_lists, schema as chat_schema
from storage.pg import get_conn

AGENT = "agent-fold"
OWNER = "user-fold"

# The column and index as 2.0 made them.
_COLUMN_2_0 = """setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
                 setweight(to_tsvector('english', coalesce(content, '')), 'B')"""


def _expression(conn) -> str:
    return conn.execute(
        "SELECT pg_get_expr(d.adbin, d.adrelid) AS e FROM pg_attrdef d "
        "JOIN pg_attribute a ON a.attrelid = d.adrelid AND a.attnum = d.adnum "
        "WHERE d.adrelid = 'chat_search'::regclass AND a.attname = 'search_vector'").fetchone()["e"]


def _attnum(conn) -> int:
    return conn.execute(
        "SELECT attnum FROM pg_attribute WHERE attrelid = 'chat_search'::regclass "
        "AND attname = 'search_vector' AND NOT attisdropped").fetchone()["attnum"]


def _as_2_0(conn) -> None:
    """The database as 2.0 left it: the column in English, no configuration,
    no extension."""
    conn.execute("ALTER TABLE chat_search DROP COLUMN search_vector")
    conn.execute(f"ALTER TABLE chat_search ADD COLUMN search_vector TSVECTOR "
                 f"GENERATED ALWAYS AS ({_COLUMN_2_0}) STORED")
    conn.execute("CREATE INDEX idx_chat_search_vector ON chat_search USING GIN(search_vector)")
    conn.execute(f"DROP TEXT SEARCH CONFIGURATION {chat_schema.SEARCH_CONFIG}")
    conn.execute("DROP EXTENSION unaccent")


def _start(conn) -> None:
    """What a start does to the database: the schema, then the migrations."""
    schema.init_schema(conn)
    schema.run_migrations(conn)
    conn.commit()


def _found(conn, query: str) -> list[str]:
    tsquery = db_chat_lists._format_tsquery(db_chat_lists._query_words(conn, query))
    return [r["chat_id"] for r in conn.execute(
        "SELECT chat_id FROM chat_search WHERE search_vector @@ %s::tsquery ORDER BY chat_id",
        (tsquery,)).fetchall()]


def _chat(text: str) -> str:
    cid = str(uuid.uuid4())
    task_store.create_chat(cid, OWNER, AGENT)
    task_store.add_chat_message(cid, "user", text)
    return cid


def test_a_fresh_database_is_born_with_the_folding_column(temp_db):
    with get_conn() as conn:
        conn.execute("CREATE SCHEMA fold_fresh")
        conn.execute("SET LOCAL search_path TO fold_fresh")
        try:
            schema.init_schema(conn)
            expression = _expression(conn)
        finally:
            conn.rollback()
    assert f"{chat_schema.SEARCH_CONFIG}'::regconfig" in expression
    assert "translate(" in expression


def test_a_search_column_of_2_0_is_rebuilt_and_finds_accents(temp_db, caplog):
    caplog.set_level(logging.INFO, logger="otodock")
    with get_conn() as conn:
        _as_2_0(conn)
        conn.commit()
    greek = _chat("Καλημέρα, η αναφορά του ΣΟΦΟΥ είναι έτοιμη")
    french = _chat("Un café crème")
    with get_conn() as conn:
        # 2.0's column keeps the accent apart.
        assert not conn.execute("SELECT 1 FROM chat_search WHERE search_vector @@ "
                                "to_tsquery('english', 'cafe:*')").fetchone()
        _start(conn)
        assert f"{chat_schema.SEARCH_CONFIG}'::regconfig" in _expression(conn)
        assert chat_schema.search_ignores_accents(conn)
        assert _found(conn, "καλημερα αναφορα") == [greek]
        assert _found(conn, "cafe") == [french]
        assert _found(conn, "café") == [french]
        assert conn.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'idx_chat_search_vector'").fetchone()
    # One line before the rebuild says the table's size and the time to expect.
    before = [r.getMessage() for r in caplog.records if "rebuilding its index" in r.getMessage()]
    assert len(before) == 1
    assert re.search(r"over a \d+ MB table, which takes (a few seconds|about \d+ (seconds|minutes))",
                     before[0]), before[0]
    assert chat_schema._duration(4) == "a few seconds"
    assert chat_schema._duration(40) == "about 40 seconds"
    assert chat_schema._duration(400) == "about 7 minutes"


def test_the_column_is_rebuilt_by_its_expression_alone(temp_db):
    """The extension and the mapping in place, the column still 2.0's (a
    database user that may not add the extension, upgraded from 2.0)."""
    cid = _chat("Un café crème")
    with get_conn() as conn:
        conn.execute("ALTER TABLE chat_search DROP COLUMN search_vector")
        conn.execute(f"ALTER TABLE chat_search ADD COLUMN search_vector TSVECTOR "
                     f"GENERATED ALWAYS AS ({_COLUMN_2_0}) STORED")
        conn.commit()
        _start(conn)
        assert f"{chat_schema.SEARCH_CONFIG}'::regconfig" in _expression(conn)
        assert _found(conn, "cafe") == [cid]


def test_a_start_after_the_extension_was_dropped_with_its_column_makes_both_again(temp_db):
    cid = _chat("Un café crème")
    with get_conn() as conn:
        conn.execute("DROP EXTENSION unaccent CASCADE")
        conn.commit()
        assert not chat_schema._has_search_column(conn)
        _start(conn)
        assert chat_schema.search_ignores_accents(conn)
        assert _found(conn, "cafe") == [cid]
        assert conn.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'idx_chat_search_vector'").fetchone()


# An expression Postgres refuses at the rebuild, as a full disk or a refused
# vector would fail it.
_BROKEN_VECTOR = "to_tsvector('english', no_such_column)"


def test_a_failed_rebuild_lets_the_start_go_on_and_the_next_start_rebuilds(temp_db, monkeypatch, caplog):
    caplog.set_level(logging.ERROR, logger="otodock")
    cid = _chat("Un café crème")
    with get_conn() as conn:
        _as_2_0(conn)
        conn.commit()
        monkeypatch.setattr(chat_schema, "_SEARCH_VECTOR", _BROKEN_VECTOR)
        _start(conn)
        assert "'english'::regconfig" in _expression(conn)
        assert "the index was not rebuilt" in caplog.text
        assert conn.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'idx_chat_search_vector'").fetchone()
        monkeypatch.undo()
        _start(conn)
        assert f"{chat_schema.SEARCH_CONFIG}'::regconfig" in _expression(conn)
        assert _found(conn, "cafe") == [cid]


def test_a_failed_rebuild_leaves_the_mapping_without_unaccent(temp_db, monkeypatch):
    """The mapping changes with the rebuild or not at all: a mapping kept
    beside 2.0's column would leave the next start nothing to rebuild."""
    with get_conn() as conn:
        _as_2_0(conn)
        conn.commit()
        monkeypatch.setattr(chat_schema, "_SEARCH_VECTOR", _BROKEN_VECTOR)
        _start(conn)
        assert chat_schema._unaccent_dictionary(conn)
        assert not chat_schema.search_ignores_accents(conn)


def test_a_second_start_rebuilds_nothing(temp_db):
    cid = _chat("Café crème")
    with get_conn() as conn:
        before = _attnum(conn)
        _start(conn)
        _start(conn)
        assert _attnum(conn) == before
        assert _found(conn, "cafe") == [cid]


@pytest.mark.asyncio
async def test_the_admins_are_told_once_when_search_cannot_ignore_accents(temp_db, monkeypatch):
    from services.infra import search_accents
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    monkeypatch.setattr(chat_schema, "unaccent_installed", lambda conn: False)
    assert await search_accents.tell_admins()
    assert await search_accents.tell_admins() is None
    assert len(fired.call_args_list) == 1
    call = fired.call_args_list[0].kwargs
    assert call["scope"] == "admin" and call["severity"] == "warning"
    assert call["title"] == search_accents.NOTICE_TITLE
    assert "CREATE EXTENSION unaccent" in call["body"]


@pytest.mark.asyncio
async def test_the_admins_are_told_nothing_when_the_extension_is_there(temp_db, monkeypatch):
    from services.infra import search_accents
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    task_store.set_platform_setting(search_accents.FLAG, "1")
    assert await search_accents.tell_admins() is None
    assert fired.call_args_list == []
    # The mark goes: an install that loses the extension later is told again.
    assert task_store.get_platform_setting(search_accents.FLAG) == ""
    monkeypatch.setattr(chat_schema, "unaccent_installed", lambda conn: False)
    assert await search_accents.tell_admins()
    assert len(fired.call_args_list) == 1


@pytest.mark.asyncio
async def test_the_admins_are_told_nothing_after_a_rebuild_that_failed_for_another_reason(temp_db, monkeypatch):
    """The extension is there and the mapping lacks it: the admins are not
    asked to add what exists. The ERROR at each start says why."""
    from services.infra import search_accents
    fired = AsyncMock(return_value=[])
    monkeypatch.setattr("services.notifications.notification_manager.fire_notification", fired)
    with get_conn() as conn:
        _as_2_0(conn)
        conn.commit()
        monkeypatch.setattr(chat_schema, "_SEARCH_VECTOR", _BROKEN_VECTOR)
        _start(conn)
        assert not chat_schema.search_ignores_accents(conn)
    assert await search_accents.tell_admins() is None
    assert fired.call_args_list == []


@contextlib.contextmanager
def _database_without_the_extension():
    """A database of this worker's own, and a role of its own that may create
    tables in it but not the extension (no CREATE on the database, as on a
    managed Postgres). Both dropped after."""
    worker = urlparse(os.environ["DATABASE_URL"])
    # Inside the run's own name pattern, so a killed run's copy is swept as
    # its databases are (conftest ``_drop_run_databases``).
    base, run, gw = re.fullmatch(r"(.*)_([0-9a-f]+)(_gw\d+)?", worker.path.lstrip("/")).groups()
    name = f"{base}_{run}0f{gw or ''}"
    assert "test" in name and len(name) < 64
    role = name
    server = urlunparse(worker._replace(path="/postgres"))
    scratch = urlunparse(worker._replace(path=f"/{name}"))
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        admin.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE')
        admin.execute(f'CREATE DATABASE "{name}"')
    try:
        with psycopg.connect(scratch, autocommit=True) as owner:
            owner.execute(f'GRANT USAGE, CREATE ON SCHEMA public TO "{role}"')
        yield scratch, role
    finally:
        with psycopg.connect(server, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            admin.execute(f'DROP ROLE IF EXISTS "{role}"')


def test_a_user_who_may_not_add_the_extension_starts_and_searches_as_before(temp_db, caplog):
    caplog.set_level(logging.WARNING, logger="otodock")
    with _database_without_the_extension() as (url, role):
        with psycopg.connect(url, row_factory=dict_row) as conn:
            conn.execute(f'SET ROLE "{role}"')
            conn.commit()
            _start(conn)
            assert not chat_schema.search_ignores_accents(conn)
            assert not conn.execute("SELECT 1 FROM pg_extension WHERE extname = 'unaccent'").fetchone()
            conn.execute("INSERT INTO chat_search (chat_id, user_sub, agent, title, content) "
                         "VALUES ('c1', 'u', 'a', '', 'Un café crème, ΣΟΦΟΣ'), "
                         "('c2', 'u', 'a', '', 'the quick brown fox')")
            conn.commit()
            # As today: capitals ignored, accents kept apart; the final sigma folds.
            assert _found(conn, "CAFÉ") == ["c1"]
            assert _found(conn, "cafe") == []
            assert _found(conn, "σοφός") == []
            assert _found(conn, "σοφος") == ["c1"]
            assert _found(conn, "quick fox") == ["c2"]
            assert "CREATE EXTENSION unaccent" in caplog.text
            _start(conn)   # a second start goes on too
        # An admin adds the extension; the next start finishes the job.
        with psycopg.connect(url, autocommit=True) as admin:
            admin.execute("CREATE EXTENSION unaccent")
        with psycopg.connect(url, row_factory=dict_row) as conn:
            conn.execute(f'SET ROLE "{role}"')
            conn.commit()
            _start(conn)
            assert chat_schema.search_ignores_accents(conn)
            assert _found(conn, "cafe") == ["c1"]
            assert _found(conn, "σοφός") == ["c1"]


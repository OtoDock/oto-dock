"""A chat's waiting rows (``storage/chat/pending_rebuilds``): one a slot. A
reload, a move and a continuation share slot ``turn`` with today's rules; a
team switch's close waits in slot ``setup``, which none of them replaces
and which no take of ``turn`` removes. The forward step keys a table of
the earlier shape by chat and slot and keeps its rows as ``turn`` rows."""

import contextlib
import re
from urllib.parse import urlparse, urlunparse

from storage.chat import pending_rebuilds
from storage.pg import get_conn


def _chat(cid: str) -> str:
    from storage import database as db
    db.create_chat(cid, "user-1", "agent-x", "default", execution_path="claude-code-cli")
    return cid


def test_a_take_of_the_turn_row_leaves_the_setup_row(temp_db):
    cid = _chat("pr-two")
    pending_rebuilds.save(cid, pending_rebuilds.SETUP, person="", wait_s=60, target="{}")
    pending_rebuilds.save(cid, pending_rebuilds.RELOAD, person="u", wait_s=60, reason="r")
    assert pending_rebuilds.take(cid)["what"] == pending_rebuilds.RELOAD
    [left] = pending_rebuilds.listed()
    assert (left["what"], left["slot"]) == (pending_rebuilds.SETUP, pending_rebuilds.SETUP_SLOT)
    assert pending_rebuilds.take(cid) is None
    assert pending_rebuilds.take(cid, pending_rebuilds.SETUP_SLOT)["what"] == pending_rebuilds.SETUP
    assert pending_rebuilds.listed() == []


def test_no_request_of_the_turn_slot_replaces_the_setup_row_nor_clears_it(temp_db):
    cid = _chat("pr-keep")
    pending_rebuilds.save(cid, pending_rebuilds.SETUP, person="", wait_s=60, target='{"session_id": "s"}')
    pending_rebuilds.save(cid, pending_rebuilds.RELOAD, person="u", wait_s=60)
    pending_rebuilds.save(cid, pending_rebuilds.MOVE, person="u", wait_s=60, target="m-two")
    pending_rebuilds.save(cid, pending_rebuilds.LIMIT, person="u", wait_s=60, target="{}", replace=False)
    pending_rebuilds.clear(cid, pending_rebuilds.MOVE)
    assert pending_rebuilds.listed(pending_rebuilds.TURN) == []
    [setup] = pending_rebuilds.listed(pending_rebuilds.SETUP_SLOT)
    assert setup["target"] == '{"session_id": "s"}'
    # A continuation keeps a reload's row in its slot, as it always did.
    pending_rebuilds.save(cid, pending_rebuilds.RELOAD, person="u", wait_s=60)
    pending_rebuilds.save(cid, pending_rebuilds.LIMIT, person="u", wait_s=60, target="{}", replace=False)
    assert [r["what"] for r in pending_rebuilds.listed(pending_rebuilds.TURN)] == [pending_rebuilds.RELOAD]
    pending_rebuilds.clear(cid, pending_rebuilds.SETUP)
    assert [r["what"] for r in pending_rebuilds.listed()] == [pending_rebuilds.RELOAD]


def _read_on_every_pool() -> list[dict]:
    """The rows, read often enough on the shared and the lanes' pools for
    the read to be a prepared statement there; the same on both."""
    import asyncio

    from storage import pg

    async def on_lanes() -> list[dict]:
        rows: list[dict] = []
        for _ in range(3 * pg.pool_max_size()):
            rows = await pg.run_db(pending_rebuilds.listed)
        return rows
    rows = asyncio.run(on_lanes())
    for _ in range(3 * pg.pool_max_size()):
        assert pending_rebuilds.listed() == rows
    return rows


def _boot() -> None:
    """The boot's schema steps, each start on fresh connections."""
    from storage import pg, schema as pg_schema
    with get_conn() as conn:
        pg_schema.init_schema(conn)
        pg_schema.run_migrations(conn)
        conn.commit()
    pg.close_pool()


@contextlib.contextmanager
def _database_of_its_own(monkeypatch):
    """A database of this worker's own, which the platform's pool reaches
    for the block, its schema applied: a table built there in an earlier
    shape is never met by another process on the worker's database.
    Dropped after."""
    import psycopg

    import config
    from storage import pg
    worker = urlparse(config.DATABASE_URL)
    # Inside the run's own name pattern, so a killed run's copy is swept as
    # its databases are (conftest ``_drop_run_databases``).
    base, run, gw = re.fullmatch(r"(.*)_([0-9a-f]+)(_gw\d+)?", worker.path.lstrip("/")).groups()
    name = f"{base}_{run}0e{gw or ''}"
    assert "test" in name and len(name) < 64
    server = urlunparse(worker._replace(path="/postgres"))
    with psycopg.connect(server, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        admin.execute(f'CREATE DATABASE "{name}"')
    pg.close_pool()
    try:
        with monkeypatch.context() as m:
            m.setattr(config, "DATABASE_URL", urlunparse(worker._replace(path=f"/{name}")))
            try:
                _boot()
                yield
            finally:
                pg.close_pool()
    finally:
        with psycopg.connect(server, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def _key_of_the_worker_table() -> list[str]:
    with get_conn() as conn:
        key = conn.execute(
            "SELECT array_agg(a.attname::text ORDER BY a.attname) AS columns FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid JOIN pg_attribute a ON a.attrelid = t.oid "
            "AND a.attnum = ANY (c.conkey) WHERE t.relname = 'chat_pending_rebuilds' AND c.contype = 'p'"
        ).fetchone()
    return list(key["columns"])


def test_the_boot_keys_a_table_of_the_earlier_shape_by_chat_and_slot(temp_db, monkeypatch):
    """A 2.0 table with a row, after the rows were read on pooled
    connections: two boots make the row a ``turn`` row and the key the
    pair, and the reads after them see the new shape. The table is built in
    a database of the test's own, and the worker's keeps today's."""
    with _database_of_its_own(monkeypatch):
        _the_boot_keys_the_earlier_table()
    assert _key_of_the_worker_table() == ["chat_id", "slot"]


def _the_boot_keys_the_earlier_table() -> None:
    from storage import pg
    cid = _chat("pr-old-shape")
    _read_on_every_pool()
    pg.close_pool()
    with get_conn() as conn:
        conn.execute("DROP TABLE chat_pending_rebuilds")
        conn.execute("""
            CREATE TABLE chat_pending_rebuilds (
                chat_id TEXT PRIMARY KEY REFERENCES chats(id) ON DELETE CASCADE,
                what TEXT NOT NULL,
                person TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                target TEXT NOT NULL DEFAULT '',
                choices TEXT NOT NULL DEFAULT '{}',
                deadline TEXT NOT NULL,
                created_at TEXT NOT NULL,
                cap TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("INSERT INTO chat_pending_rebuilds (chat_id, what, person, deadline, created_at) "
                     "VALUES (%s, 'reload', 'u', '2999-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
                     (cid,))
        conn.commit()
    pg.close_pool()
    _boot()
    _boot()
    [row] = _read_on_every_pool()
    assert (row["chat_id"], row["slot"], row["what"], row["person"]) == (cid, "turn", "reload", "u")
    pending_rebuilds.save(cid, pending_rebuilds.SETUP, person="", wait_s=60)
    assert sorted(r["slot"] for r in pending_rebuilds.listed()) == ["setup", "turn"]
    assert _key_of_the_worker_table() == ["chat_id", "slot"]

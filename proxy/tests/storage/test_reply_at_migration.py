"""A report keeps its reply's time on a released install's database: the
boot's one step gives every report filed before the column its reply's time
from the reply's row while the chat holds it, leaves one whose chat is gone
without a time, never writes over a time a report already holds, and does
nothing at a later boot (its done flag).
"""

from __future__ import annotations

from storage import database as task_store, pg, schema as pg_schema
from storage.pg import get_conn

FLAG = "reply_reports_reply_at_filled"


def _migrate() -> None:
    pg.close_pool()
    with get_conn() as conn:
        pg_schema.init_schema(conn)
        pg_schema.run_migrations(conn)
        conn.commit()
    pg.close_pool()


def _reply(chat_id: str) -> tuple[int, str]:
    task_store.create_chat(chat_id, "user-admin", "demo")
    task_store.add_chat_message(chat_id, "user", "Tell me a story")
    reply = task_store.add_chat_message(chat_id, "assistant", "Once upon a time.")
    with get_conn() as conn:
        at = conn.execute("SELECT created_at FROM chat_messages WHERE id = %s", (reply,)).fetchone()["created_at"]
    return reply, at


def _file(reporter: str, chat_id: str | None, message_id: int, reply_at: str = "") -> int:
    """A report as a database made before the column holds it."""
    with get_conn() as conn:
        row = conn.execute(
            "INSERT INTO reply_reports (reporter_sub, chat_id, message_id, reason, reply_at) "
            "VALUES (%s, %s, %s, 'harmful', %s) RETURNING id",
            (reporter, chat_id, message_id, reply_at)).fetchone()
        conn.commit()
    return int(row["id"])


def _times() -> dict[int, str]:
    with get_conn() as conn:
        return {r["id"]: r["reply_at"] for r in conn.execute("SELECT id, reply_at FROM reply_reports")}


def _unflag() -> None:
    with get_conn() as conn:
        conn.execute("DELETE FROM platform_settings WHERE key = %s", (FLAG,))
        conn.commit()


def _flagged() -> bool:
    with get_conn() as conn:
        return conn.execute("SELECT 1 FROM platform_settings WHERE key = %s", (FLAG,)).fetchone() is not None


def test_the_boot_fills_what_it_can_and_keeps_what_is_written(temp_db):
    kept_reply, kept_at = _reply("c-kept")
    gone_reply, _ = _reply("c-gone")
    held_reply, _ = _reply("c-held")
    kept = _file("u1", "c-kept", kept_reply)
    gone = _file("u1", "c-gone", gone_reply)
    held = _file("u1", "c-held", held_reply, reply_at="2026-01-01T09:00:00+00:00")
    assert task_store.delete_chat("c-gone")
    _unflag()
    _migrate()
    assert _times() == {kept: kept_at, gone: "", held: "2026-01-01T09:00:00+00:00"}
    assert _flagged()


def test_a_released_table_gets_the_column_and_the_reply_time_at_one_boot(temp_db):
    reply, at = _reply("c-released")
    # The table as a released database holds it: no column, a report filed.
    with get_conn() as conn:
        conn.execute("ALTER TABLE reply_reports DROP COLUMN reply_at")
        row = conn.execute(
            "INSERT INTO reply_reports (reporter_sub, chat_id, message_id, reason) "
            "VALUES ('u1', 'c-released', %s, 'harmful') RETURNING id", (reply,)).fetchone()
        conn.commit()
    _unflag()
    _migrate()
    assert _times() == {int(row["id"]): at}
    assert _flagged()


def test_a_later_boot_writes_nothing(temp_db):
    _migrate()
    assert _flagged()
    reply, _ = _reply("c-late")
    late = _file("u2", "c-late", reply)
    _migrate()
    assert _times()[late] == ""

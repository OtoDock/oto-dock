"""Whether a person's own turn delegated a chat lane
(``dynamic_tasks.attended_by_turn``): a database from before the column
keeps every task as it was, each read as a lane nobody's typed turn
delegated, and a second boot changes nothing."""

from __future__ import annotations

from storage import pg, schema as pg_schema
from storage.pg import get_conn


def _boot() -> None:
    pg.close_pool()
    with get_conn() as conn:
        pg_schema.init_schema(conn)
        pg_schema.run_migrations(conn)
        conn.commit()
    pg.close_pool()


def test_a_task_from_before_the_column_reads_unattended_after_the_upgrade():
    try:
        pg.close_pool()
        with get_conn() as conn:
            conn.execute("ALTER TABLE dynamic_tasks DROP COLUMN IF EXISTS attended_by_turn")
            conn.execute("DELETE FROM dynamic_tasks WHERE id = 'dyn-200'")
            conn.execute(
                "INSERT INTO dynamic_tasks (id, agent, name, prompt, llm_mode, task_type, "
                "timeout_seconds, created_at) VALUES ('dyn-200', 'pa', 'lane', 'work', 'cli', "
                "'delegate', 600, '2026-11-01T10:00:00+00:00')")
            conn.commit()
        _boot()
        _boot()
        with get_conn() as conn:
            row = conn.execute("SELECT attended_by_turn FROM dynamic_tasks WHERE id = 'dyn-200'"
                               ).fetchone()
            conn.execute("DELETE FROM dynamic_tasks WHERE id = 'dyn-200'")
            conn.commit()
        assert row["attended_by_turn"] is False
    finally:
        pg.close_pool()

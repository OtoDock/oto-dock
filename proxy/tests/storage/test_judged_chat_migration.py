"""The chat a check's run judged (``task_runs.judged_chat_id``): a database
from before the column keeps every run as it was, each read as judging no
chat; a second boot changes nothing; and a check's run writes the chat."""

from __future__ import annotations

from storage import database as task_store, pg, schema as pg_schema
from storage.pg import get_conn


def _boot() -> None:
    pg.close_pool()
    with get_conn() as conn:
        pg_schema.init_schema(conn)
        pg_schema.run_migrations(conn)
        conn.commit()
    pg.close_pool()


def test_a_run_from_before_the_column_judges_no_chat_after_the_upgrade():
    try:
        pg.close_pool()
        with get_conn() as conn:
            conn.execute("ALTER TABLE task_runs DROP COLUMN IF EXISTS judged_chat_id")
            conn.execute(
                "INSERT INTO task_runs (id, task_id, agent, trigger_type, status, task_type) "
                "VALUES ('run-210', 'check-210', 'pa', 'check', 'completed', 'check')")
            conn.commit()
        _boot()
        _boot()
        assert task_store.get_run("run-210")["judged_chat_id"] == ""
        task_store.update_run("run-210", judged_chat_id="chat-judged")
        assert task_store.get_run("run-210")["judged_chat_id"] == "chat-judged"
    finally:
        pg.close_pool()

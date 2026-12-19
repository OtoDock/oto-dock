"""A run's report state (``task_runs.report_state``, ``report_ending``): a
database from before the columns keeps every run as it was, each read as a
run that owes nothing, so no boot sends a 2.0.0 report again; and a second
boot changes nothing."""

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


def test_a_run_from_before_the_columns_owes_nothing_after_the_upgrade():
    try:
        pg.close_pool()
        with get_conn() as conn:
            conn.execute("DROP INDEX IF EXISTS idx_runs_report_owed")
            for column in ("report_state", "report_ending"):
                conn.execute(f"ALTER TABLE task_runs DROP COLUMN IF EXISTS {column}")
            conn.execute(
                "INSERT INTO task_runs (id, task_id, agent, trigger_type, status, completed_at) "
                "VALUES ('run-200', 'dyn-200', 'pa', 'delegate', 'completed', "
                "'2026-11-01T10:00:00+00:00')")
            conn.commit()
        _boot()
        _boot()
        with get_conn() as conn:
            row = conn.execute("SELECT report_state, report_ending FROM task_runs WHERE id = 'run-200'"
                               ).fetchone()
            owed = conn.execute("SELECT 1 FROM pg_indexes WHERE indexname = 'idx_runs_report_owed'"
                                ).fetchone()
        assert (row["report_state"], row["report_ending"]) == ("", "")
        assert owed is not None
    finally:
        pg.close_pool()

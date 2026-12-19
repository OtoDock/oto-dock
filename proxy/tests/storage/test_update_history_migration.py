"""The update history's schema step runs forward on a released install's
database: a tool's line written before the log knew kinds comes through
the boot, the tools' read answers what it answered (no app or agent line
in it), and the card's history names that old line a tool or a skill."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import patch

from storage import pg, schema as pg_schema
from storage.pg import get_conn


def _old_shape_with_a_row() -> None:
    pg.close_pool()
    with get_conn() as conn:
        conn.execute("ALTER TABLE mcp_auto_update_log DROP COLUMN IF EXISTS kind")
        conn.execute("ALTER TABLE mcp_auto_update_log DROP COLUMN IF EXISTS label")
        conn.execute(
            "INSERT INTO mcp_auto_update_log (id, run_id, mcp_name, runtime, old_version, new_version, status, "
            "error, trigger, ts) VALUES ('old-1', 'run-old', 'weather-mcp', 'node', '1.0.0', '1.1.0', 'updated', "
            "'', 'auto', '2026-11-30T03:00:00+00:00')")
        conn.commit()
    pg.close_pool()


def _boot() -> None:
    pg.close_pool()
    with get_conn() as conn:
        pg_schema.init_schema(conn)
        pg_schema.run_migrations(conn)
        conn.commit()
    pg.close_pool()


def test_the_history_step_keeps_the_old_lines_and_the_tools_read(temp_db):
    from api.mcp import mcps
    from auth.providers import UserContext
    from storage.mcp import mcp_autoupdate_store as log_store
    _old_shape_with_a_row()
    _boot()
    _boot()
    log_store.record_result("run-new", "up-agent", old_version="2.0.0", new_version="3.0.0",
                            status=log_store.STATUS_UPDATED, kind=log_store.KIND_AGENT, label="Up Agent")
    tools = log_store.recent_runs(50)
    assert [(r["mcp_name"], r["kind"], r["status"]) for r in tools] == [("weather-mcp", "", "updated")]
    admin = UserContext(sub="admin-1", email="a@test.com", name="a", role="admin")
    weather = SimpleNamespace(name="weather-mcp", label="Weather", category="mcp")
    with patch("services.mcp.mcp_registry.get_manifest", side_effect=lambda n: weather if n == "weather-mcp" else None):
        answer = asyncio.run(mcps.get_mcp_auto_update_log(user=admin))
    assert [r["mcp_name"] for r in answer["runs"]] == ["weather-mcp"]
    assert {"run_id", "mcp_name", "runtime", "old_version", "new_version", "status", "error", "trigger",
            "ts"} <= set(answer["runs"][0])
    assert [(h["kind"], h["name"], h["from_version"], h["to_version"], h["status"]) for h in answer["history"]] == [
        ("agent", "Up Agent", "2.0.0", "3.0.0", "updated"),
        ("tool", "Weather", "1.0.0", "1.1.0", "updated"),
    ]


def test_the_history_leaves_out_what_did_not_change_and_is_pruned_as_before(temp_db):
    from services.mcp import mcp_autoupdate
    from storage.mcp import mcp_autoupdate_store as log_store
    log_store.record_result("r", "hiring", old_version="1.0.0", new_version="1.0.0",
                            status=log_store.STATUS_NO_CHANGE, kind=log_store.KIND_SKILL, label="Hiring")
    log_store.record_result("r", "up-agent", old_version="2.0.0", new_version="3.0.0",
                            status=log_store.STATUS_WAITS, error="It needs a newer OtoDock.",
                            kind=log_store.KIND_AGENT, label="Up Agent")
    assert [(h["name"], h["why"]) for h in mcp_autoupdate.history_lines()] == [("Up Agent", "It needs a newer OtoDock.")]
    with get_conn() as conn:
        conn.execute("UPDATE mcp_auto_update_log SET ts = '2020-01-01T00:00:00+00:00'")
        conn.commit()
    assert log_store.prune(keep_days=90, keep_rows=1) == 1
    assert len(log_store.recent_runs(10, kinds=None)) == 1


def test_a_line_written_before_the_kinds_reads_as_a_skill_by_its_manifest(temp_db):
    from services.mcp import mcp_autoupdate
    from storage.mcp import mcp_autoupdate_store as log_store
    log_store.record_result("r", "hiring", old_version="1.0.0", new_version="1.1.0", status=log_store.STATUS_UPDATED)
    skill = SimpleNamespace(name="hiring", label="Hiring", category="skill")
    with patch("services.mcp.mcp_registry.get_manifest", return_value=skill):
        lines = mcp_autoupdate.history_lines()
    assert [(h["kind"], h["name"]) for h in lines] == [("skill", "Hiring")]

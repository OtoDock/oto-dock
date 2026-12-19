"""The Notebook's table: it arrives on a
released install's database at boot, its text rule, the hourly limit under
a lock, the soft delete that blanks the text, an agent's removal held to
its agent and bounded under the same lock, paging, and the retention cap
of 500 entries per agent.

Run: cd proxy && venv/bin/pytest tests/storage/test_notebook_store.py -v
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import psycopg
import pytest

from storage import pg, schema as pg_schema
from storage.notebook import db_notebook
from storage.pg import get_conn


@pytest.fixture
def agents(temp_db):
    from storage.agents import agent_store
    for slug in ("nb-a", "nb-b"):
        agent_store.create_agent(slug, slug, created_by="user-admin")
    return ("nb-a", "nb-b")


def _seed(agent: str, n: int, *, start: datetime | None = None) -> None:
    """``n`` entries one minute apart, the newest at ``start``."""
    start = start or datetime.now(timezone.utc)
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO notebook_entries (id, agent, surface, text, created_at) "
            "SELECT %s || '-' || g, %s, 'task', 'entry ' || g, "
            "%s - make_interval(mins => g) FROM generate_series(0, %s - 1) g",
            (agent, agent, start, n),
        )
        conn.commit()


def _count(agent: str) -> int:
    with get_conn() as conn:
        row = conn.execute(
            "SELECT count(*) AS n FROM notebook_entries WHERE agent = %s", (agent,),
        ).fetchone()
    return int(row["n"]) if row else 0


def test_the_table_comes_with_the_boot_on_a_database_without_it(temp_db):
    pg.close_pool()
    with get_conn() as conn:
        conn.execute("DROP TABLE IF EXISTS notebook_entries")
        conn.commit()
    pg.close_pool()
    for _ in range(2):
        with get_conn() as conn:
            pg_schema.init_schema(conn)
            pg_schema.run_migrations(conn)
            conn.commit()
        pg.close_pool()
    with get_conn() as conn:
        cols = {r["column_name"] for r in conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'notebook_entries'").fetchall()}
    assert cols == {"id", "agent", "author_sub", "surface", "text", "created_at",
                    "deleted_at", "deleted_by"}


def test_the_text_rule_holds_in_the_table(agents):
    with pytest.raises(psycopg.errors.CheckViolation), get_conn() as conn:
        conn.execute(
            "INSERT INTO notebook_entries (id, agent, text) VALUES ('x', 'nb-a', '')")
    with pytest.raises(psycopg.errors.CheckViolation), get_conn() as conn:
        conn.execute(
            "INSERT INTO notebook_entries (id, agent, text) VALUES ('y', 'nb-a', %s)",
            ("x" * 1201,))


def test_the_hourly_limit_refuses_the_next_post(agents):
    for i in range(3):
        assert db_notebook.insert_entry(f"e{i}", "nb-a", None, "task", "t", max_per_hour=3)
    assert db_notebook.insert_entry("e3", "nb-a", None, "task", "t", max_per_hour=3) is None
    assert db_notebook.insert_entry("f0", "nb-b", None, "task", "t", max_per_hour=3), \
        "another agent's limit is its own"


def test_an_hour_old_post_no_longer_counts(agents):
    _seed("nb-a", 3, start=datetime.now(timezone.utc) - timedelta(minutes=61))
    assert db_notebook.insert_entry("new", "nb-a", None, "task", "t", max_per_hour=3)


def test_a_deletion_keeps_the_row_and_blanks_the_text(agents):
    db_notebook.insert_entry("gone", "nb-a", "user-admin", "chat", "a secret", max_per_hour=20)
    assert db_notebook.soft_delete("gone", "user-manager") == db_notebook.REMOVED
    row = db_notebook.get_entry("gone")
    assert row is not None
    assert row["text"] == "" and row["deleted_by"] == "user-manager"
    assert row["deleted_at"] is not None
    assert db_notebook.soft_delete("gone", "user-manager") == db_notebook.GONE, \
        "a second delete finds nothing"
    assert db_notebook.latest(["nb-a"], limit=10) == []


def _removal(entry_id: str, agent: str = "nb-a", *, bound: int | None = 2) -> str:
    return db_notebook.soft_delete(entry_id, f"{db_notebook.AGENT_REMOVAL}s1:", agent=agent,
                                   max_per_hour=bound)


def test_an_agent_s_removal_touches_only_its_own_agent_s_entry(agents):
    db_notebook.insert_entry("mine", "nb-a", None, "task", "t", max_per_hour=9)
    assert _removal("mine", "nb-b") == db_notebook.GONE
    assert db_notebook.get_entry("mine")["deleted_at"] is None
    assert _removal("mine") == db_notebook.REMOVED


def test_an_agent_s_removals_are_bounded_by_the_hour(agents):
    for i in range(6):
        db_notebook.insert_entry(f"r{i}", "nb-a", None, "task", "t", max_per_hour=9)
    db_notebook.insert_entry("b0", "nb-b", None, "task", "t", max_per_hour=9)
    assert db_notebook.soft_delete("r0", "user-manager") == db_notebook.REMOVED
    assert _removal("b0", "nb-b") == db_notebook.REMOVED
    assert _removal("r1") == db_notebook.REMOVED
    assert _removal("r2") == db_notebook.REMOVED, "a manager's deletion and another agent's do not count"
    assert _removal("r3") == db_notebook.OVER
    assert db_notebook.get_entry("r3")["deleted_at"] is None
    with get_conn() as conn:
        conn.execute("UPDATE notebook_entries SET deleted_at = now() - interval '61 minutes' "
                     "WHERE id IN ('r1', 'r2')")
        conn.commit()
    assert _removal("r3") == db_notebook.REMOVED, "an hour-old removal no longer counts"
    assert _removal("r4", bound=None) == db_notebook.REMOVED


def test_a_removal_waits_for_the_agent_s_posting_lock(agents):
    db_notebook.insert_entry("held", "nb-a", None, "task", "t", max_per_hour=9)
    with get_conn() as conn, ThreadPoolExecutor(1) as pool:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('notebook:' || %s))", ("nb-a",))
        waiting = pool.submit(_removal, "held")
        time.sleep(0.5)
        assert not waiting.done(), "the removal waits while a post holds the lock"
        conn.commit()
        assert waiting.result(timeout=10) == db_notebook.REMOVED


def test_the_bound_counts_the_removals_made_while_it_waited_for_the_lock(agents):
    """The last hour's count is read with the lock held: a removal that
    commits while another waits is in the waiting one's count."""
    for i in range(3):
        db_notebook.insert_entry(f"w{i}", "nb-a", None, "task", "t", max_per_hour=9)
    assert _removal("w0") == db_notebook.REMOVED
    with get_conn() as conn, ThreadPoolExecutor(1) as pool:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext('notebook:' || %s))", ("nb-a",))
        conn.execute("UPDATE notebook_entries SET deleted_at = now(), deleted_by = %s, text = '' WHERE id = 'w1'",
                     (f"{db_notebook.AGENT_REMOVAL}s2:",))
        waiting = pool.submit(_removal, "w2")
        time.sleep(0.5)
        conn.commit()
        assert waiting.result(timeout=10) == db_notebook.OVER
    assert db_notebook.get_entry("w2")["deleted_at"] is None


def test_a_removal_59_minutes_old_still_counts(agents):
    for i in range(3):
        db_notebook.insert_entry(f"h{i}", "nb-a", None, "task", "t", max_per_hour=9)
    assert _removal("h0") == db_notebook.REMOVED
    assert _removal("h1") == db_notebook.REMOVED
    with get_conn() as conn:
        conn.execute("UPDATE notebook_entries SET deleted_at = now() - interval '59 minutes' "
                     "WHERE id IN ('h0', 'h1')")
        conn.commit()
    assert _removal("h2") == db_notebook.OVER


def test_latest_pages_by_time_and_id(agents):
    now = datetime.now(timezone.utc)
    with get_conn() as conn:
        for i in ("a", "b", "c"):
            conn.execute(
                "INSERT INTO notebook_entries (id, agent, text, created_at) "
                "VALUES (%s, 'nb-a', %s, %s)", (i, i, now))
        conn.commit()
    first = db_notebook.latest(["nb-a"], limit=2)
    assert [r["id"] for r in first] == ["c", "b"]
    rest = db_notebook.latest(
        ["nb-a"], limit=2, before=(first[-1]["created_at"], first[-1]["id"]))
    assert [r["id"] for r in rest] == ["a"], "rows sharing a time page by id"


def test_latest_since_and_agents(agents):
    now = datetime.now(timezone.utc)
    _seed("nb-a", 5, start=now)
    _seed("nb-b", 2, start=now)
    rows = db_notebook.latest(["nb-a", "nb-b"], limit=50, since=now - timedelta(minutes=1, seconds=30))
    assert sorted(r["id"] for r in rows) == ["nb-a-0", "nb-a-1", "nb-b-0", "nb-b-1"]
    assert db_notebook.latest([], limit=5) == []


def test_the_retention_cap_keeps_the_newest_500_per_agent(agents):
    _seed("nb-a", 520)
    _seed("nb-b", 10)
    with get_conn() as conn:
        conn.execute("UPDATE notebook_entries SET deleted_at = now(), text = '' "
                     "WHERE id = 'nb-a-3'")
        conn.commit()
    assert db_notebook.prune_per_agent(500, dry_run=True) == 20
    assert _count("nb-a") == 520, "a dry run deletes nothing"
    assert db_notebook.prune_per_agent(500) == 20
    assert _count("nb-a") == 500 and _count("nb-b") == 10
    with get_conn() as conn:
        oldest = conn.execute(
            "SELECT id FROM notebook_entries WHERE agent = 'nb-a' "
            "ORDER BY created_at LIMIT 1").fetchone()
    assert oldest is not None and oldest["id"] == "nb-a-499"


def test_the_sweep_runs_the_cap_whatever_the_chat_toggle(agents, monkeypatch):
    from services.infra import retention
    from services.infra.retention import LiveSnapshot
    monkeypatch.setattr(retention, "_pass_tarball_gc", lambda stats, dry_run: None)
    _seed("nb-a", 503)
    stats = retention._run_sweep_sync(30, False, LiveSnapshot(), False)
    assert stats["notebook_entries_pruned"] == 3
    assert _count("nb-a") == 500


def test_an_agent_deleted_takes_its_entries(agents):
    from storage.agents import agent_store
    _seed("nb-a", 2)
    agent_store.delete_agent("nb-a")
    assert _count("nb-a") == 0

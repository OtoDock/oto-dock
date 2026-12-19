"""PostgreSQL-backed log of the weekly automatic updates: the update history.

One row per tool or skill touched in a run (``services/mcp/mcp_autoupdate.py``)
and per app or agent whose newer version the community catalogs' run looked at
(``services/community/catalog_auto_update.py``). All functions are synchronous —
call via ``asyncio.to_thread`` from async code. The table is created in
``storage/mcp/schema.py::init_mcp_autoupdate`` and pruned by the daily retention
sweep (``services/infra/retention.py``).
"""

import uuid
from datetime import datetime, timezone

from storage.pg import get_conn

# Statuses written to mcp_auto_update_log.status
STATUS_UPDATED = "updated"
STATUS_NO_CHANGE = "no_change"
STATUS_SKIPPED_IN_USE = "skipped_in_use"
STATUS_FAILED = "failed"
STATUS_HELD = "held"
# The catalog source of the MCP changed: never applied by the job, shown to
# admins for their switch (services/community/mcp_source_swap.py).
STATUS_NEEDS_APPROVAL = "needs_approval"
# A skill version that changes more than its skills' text, or makes a skill
# load in every chat: never applied by the job, left for an admin's Update.
STATUS_WAITS_FOR_ADMIN = "waits_for_admin"
# An app's or an agent's version left for a manager: ``error`` says why.
STATUS_WAITS = "waits"

# Kinds written to mcp_auto_update_log.kind. A row written before the column
# has none: a tool or a skill, which its manifest tells apart.
KIND_TOOL = "tool"
KIND_SKILL = "skill"
KIND_APP = "app"
KIND_AGENT = "agent"
#: The kinds the tools' log held before apps and agents joined it: what the
#: MCP history's read answers.
TOOL_KINDS = ("", KIND_TOOL, KIND_SKILL)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def record_result(
    run_id: str,
    mcp_name: str,
    *,
    runtime: str = "",
    old_version: str = "",
    new_version: str = "",
    status: str,
    error: str = "",
    trigger: str = "auto",
    kind: str = "",
    label: str = "",
) -> None:
    """Insert one result row for a run: ``mcp_name`` is the tool's, the
    skill's, ``<agent>/<app>`` or the agent's name, ``label`` what a person
    reads for it."""
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO mcp_auto_update_log
               (id, run_id, mcp_name, runtime, old_version, new_version,
                status, error, trigger, ts, kind, label)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                str(uuid.uuid4()), run_id, mcp_name, runtime or "",
                old_version or "", new_version or "", status,
                (error or "")[:2000], trigger, _now(), kind or "", (label or "")[:300],
            ),
        )
        conn.commit()


def recent_runs(limit: int = 50, *, kinds: tuple[str, ...] | None = TOOL_KINDS) -> list[dict]:
    """Most recent result rows (newest first), capped at ``limit``: those of
    ``kinds``, or every kind for None.

    The dashboard groups the tools' rows by ``run_id`` for the last run's
    line, and lists every kind's rows as the update history.
    """
    limit = max(1, min(int(limit), 500))
    where, args = ("WHERE kind = ANY(%s)", [list(kinds)]) if kinds is not None else ("", [])
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT run_id, mcp_name, runtime, old_version, new_version,
                      status, error, trigger, ts, kind, label
               FROM mcp_auto_update_log
               {where}
               ORDER BY ts DESC
               LIMIT %s""",
            (*args, limit),
        ).fetchall()
        return [dict(r) for r in rows]


def prune(*, keep_days: int = 90, keep_rows: int = 500) -> int:
    """Delete rows older than ``keep_days`` while always retaining the newest
    ``keep_rows``. Returns the number deleted. Called from the daily sweep."""
    cutoff = (
        datetime.now(timezone.utc) - _timedelta_days(keep_days)
    ).isoformat()
    with get_conn() as conn:
        cur = conn.execute(
            """DELETE FROM mcp_auto_update_log
               WHERE ts < %s
                 AND id NOT IN (
                     SELECT id FROM mcp_auto_update_log
                     ORDER BY ts DESC LIMIT %s
                 )""",
            (cutoff, max(0, int(keep_rows))),
        )
        deleted = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
        return deleted


def _timedelta_days(days: int):
    from datetime import timedelta
    return timedelta(days=max(0, int(days)))

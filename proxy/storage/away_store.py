"""A machine's away mark (``remote_machines.away_since``): when the platform
last saw it before it went away, kept on its row so a restart of the
platform keeps it. ``services/remote/away_day.py`` is its one reader and
writer.

The mark is written with the contact it was read beside (``mark``): a
sign-in writes a newer contact first, so a mark read before it is never
written after it. The return takes the mark and clears it in one statement
(``take``), but a mark older than the return's day, which stays until a
complete report has judged that return. All functions are synchronous
(``run_db``).
"""

from __future__ import annotations

from core import placement
from storage.pg import get_conn

#: What the owner reads of a row: its scope (a compute machine is the
#: platform's own) and its three times.
_COLUMNS = "id, pairing_scope, last_seen, created_at, away_since"


def row_of(machine_id: str) -> dict | None:
    """The machine's facts, None for a machine with no row."""
    with get_conn() as conn:
        row = conn.execute(f"SELECT {_COLUMNS} FROM remote_machines WHERE id = %s",
                           (machine_id,)).fetchone()
    return dict(row) if row else None


def rows() -> list[dict]:
    """Every machine's facts, but a compute machine's (the platform's own)."""
    with get_conn() as conn:
        found = conn.execute(f"SELECT {_COLUMNS} FROM remote_machines "
                             "WHERE pairing_scope <> %s ORDER BY id",
                             (placement.PAIRING_COMPUTE,)).fetchall()
    return [dict(r) for r in found]


def mark(machine_id: str, when: str, *, last_seen: str | None) -> bool:
    """Write ``when`` as the machine's mark, unless its contact is no longer
    ``last_seen`` (it signed in meanwhile). True when written."""
    with get_conn() as conn:
        cur = conn.execute(
            "UPDATE remote_machines SET away_since = %s "
            "WHERE id = %s AND last_seen IS NOT DISTINCT FROM %s "
            "AND away_since IS DISTINCT FROM %s",
            (when, machine_id, last_seen, when))
        conn.commit()
    return bool(cur.rowcount)


def take(machine_id: str, *, keep_before: str | None = None) -> str | None:
    """The machine's mark, cleared in the same statement: None when none was
    set. ``keep_before`` (an ISO time): a mark older than it is answered and
    stays."""
    with get_conn() as conn:
        row = conn.execute(
            "UPDATE remote_machines r SET away_since = CASE WHEN %s::timestamptz IS NOT NULL "
            "AND was.away_since::timestamptz < %s::timestamptz THEN was.away_since END "
            "FROM (SELECT id, away_since FROM remote_machines WHERE id = %s FOR UPDATE) was "
            "WHERE r.id = was.id AND was.away_since IS NOT NULL "
            "RETURNING was.away_since",
            (keep_before, keep_before, machine_id)).fetchone()
        conn.commit()
    return str(row["away_since"]) if row else None

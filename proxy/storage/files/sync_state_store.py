"""Versioned file-sync base state — the ``base`` of the 3-way merge.

One row per ``(machine_id, agent_slug, rel_path)``: the hash the platform last
**converged** with that satellite for that file. ``core/remote/sync/merge.py::diff_manifests``
reads it to tell who changed since the last sync (platform / satellite / neither),
which is what turns "proxy-always-wins" into "newest-version-wins".

A **cache + change-attribution hint, never a delete-authority**:
it is reconciled from every manifest, so a stale or missing row degrades to
"first sync", never to data loss. (The end-of-turn scan in
``services/infra/file_bookkeeping.py`` reads the rows to know WHICH paths a
machine holds; what authorizes a delete is still the tombstone it writes.) ``base_mtime`` is the PLATFORM file's mtime
(platform clock) — a re-hash-cache hint, NOT a merge input (the merge attributes
by hash, not time). The scan reads it to tell a copy that came back after a
delete from one a push carried from before it (``came_back_after``).

All functions are synchronous (called via ``asyncio.to_thread`` from async code).
The pooled connection commits on clean context exit (see ``storage/pg.py``).
"""

import logging
from datetime import datetime, timezone

from storage.pg import get_conn

logger = logging.getLogger("otodock.sync-state")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def load_for_machine_agent(
    machine_id: str, agent_slug: str,
) -> dict[str, tuple[str, float]]:
    """Return ``{rel_path: (base_hash, base_mtime)}`` for one (machine, agent)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT rel_path, base_hash, base_mtime FROM sync_state "
            "WHERE machine_id=%s AND agent_slug=%s",
            (machine_id, agent_slug),
        ).fetchall()
    return {r["rel_path"]: (r["base_hash"], r["base_mtime"]) for r in rows}


_UPSERT = """
    INSERT INTO sync_state
        (machine_id, agent_slug, rel_path, base_hash, base_mtime, updated_at)
    VALUES (%s,%s,%s,%s,%s,%s)
    ON CONFLICT (machine_id, agent_slug, rel_path)
    DO UPDATE SET base_hash=EXCLUDED.base_hash,
                  base_mtime=EXCLUDED.base_mtime,
                  updated_at=EXCLUDED.updated_at
"""


def get_one(
    machine_id: str, agent_slug: str, rel_path: str,
) -> tuple[str, float] | None:
    """Return ``(base_hash, base_mtime)`` for one file, or ``None`` — used by the
    live write-back path to detect a clobber (platform changed since this base)."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT base_hash, base_mtime FROM sync_state "
            "WHERE machine_id=%s AND agent_slug=%s AND rel_path=%s",
            (machine_id, agent_slug, rel_path),
        ).fetchone()
    return (row["base_hash"], row["base_mtime"]) if row is not None else None


def bases_of_other_cases(machine_id: str, agent_slug: str, rel_path: str) -> dict[str, str]:
    """``{rel_path: base_hash}`` of the other names of one (machine, agent) that
    differ from ``rel_path`` by case alone (the caller folds them exactly)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT rel_path, base_hash FROM sync_state "
            "WHERE machine_id=%s AND agent_slug=%s AND lower(rel_path)=lower(%s) AND rel_path<>%s",
            (machine_id, agent_slug, rel_path, rel_path),
        ).fetchall()
    return {r["rel_path"]: r["base_hash"] for r in rows}


def record_one(
    machine_id: str, agent_slug: str, rel_path: str,
    base_hash: str, base_mtime: float,
) -> None:
    """Upsert a single converged base — used by the live write-back path so the
    next session-start merge sees the file as in-sync (no phantom conflict)."""
    with get_conn() as conn:
        conn.execute(
            _UPSERT,
            (machine_id, agent_slug, rel_path, base_hash, base_mtime, _now_iso()),
        )


def record_synced_many(
    machine_id: str, agent_slug: str,
    rows: list[tuple[str, str, float]],
) -> None:
    """Atomically upsert many converged bases.

    ``rows`` = ``[(rel_path, base_hash, base_mtime), ...]``. Called from the
    session-start merge **after** the per-file durable ack, so base only ever
    advances to a hash we know both sides hold.
    """
    if not rows:
        return
    now = _now_iso()
    params = [
        (machine_id, agent_slug, rp, bh, bm, now) for (rp, bh, bm) in rows
    ]
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(_UPSERT, params)


def paths_for_agent(agent_slug: str) -> dict[str, str]:
    """The paths some machine still paired has converged on for this agent:
    what could come back to the platform from a machine, each with the time
    of its newest such row. A removed machine's rows stay in the table and
    count for nothing."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT s.rel_path, MAX(s.updated_at) AS updated_at FROM sync_state s "
            "JOIN remote_machines m ON m.id = s.machine_id WHERE s.agent_slug=%s "
            "GROUP BY s.rel_path",
            (agent_slug,),
        ).fetchall()
    return {r["rel_path"]: r["updated_at"] for r in rows}


def came_back_after(agent_slug: str, rel_path: str, deleted_at: str, deleted_at_mtime: float) -> bool:
    """Whether a paired machine converged on ``rel_path`` after a delete
    recorded at ``deleted_at``, on a copy no older than the delete
    (``deleted_at_mtime``). A row written later on a copy from before the
    delete (a push that landed after it) says nothing came back. A row with
    no copy time (``base_mtime`` 0) is dated by when it was written."""
    with get_conn() as conn:
        row = conn.execute(
            "SELECT 1 FROM sync_state s JOIN remote_machines m ON m.id = s.machine_id "
            "WHERE s.agent_slug=%s AND s.rel_path=%s AND s.updated_at > %s "
            "AND (s.base_mtime <= 0 OR s.base_mtime >= %s) LIMIT 1",
            (agent_slug, rel_path, deleted_at, deleted_at_mtime),
        ).fetchone()
    return row is not None


def agents_with_paths() -> set[str]:
    """Every agent some paired machine holds files of."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT s.agent_slug FROM sync_state s "
            "JOIN remote_machines m ON m.id = s.machine_id",
        ).fetchall()
    return {r["agent_slug"] for r in rows}


def agents_for_machine(machine_id: str) -> set[str]:
    """Distinct ``agent_slug``s this machine has converged at least one file for —
    the set to re-sync on reconnect (catch up deletes/drift without a session)."""
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT DISTINCT agent_slug FROM sync_state WHERE machine_id=%s",
            (machine_id,),
        ).fetchall()
    return {r["agent_slug"] for r in rows}


def clear_one(machine_id: str, agent_slug: str, rel_path: str) -> None:
    """Drop the base for a single file — it went absent on both sides (converged
    to deleted), so there is nothing left to attribute changes against."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM sync_state "
            "WHERE machine_id=%s AND agent_slug=%s AND rel_path=%s",
            (machine_id, agent_slug, rel_path),
        )

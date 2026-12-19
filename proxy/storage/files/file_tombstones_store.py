"""Delete tombstones — the EXPLICIT, timestamped record that the platform
deleted a file.

Deletes are **never inferred from absence**. A file the platform
lacks but a satellite still has is PULLED (healed), *unless* a tombstone
authorizes deleting the satellite's copy. This is what stops a wiped/re-imaged/
divergent satellite from mass-deleting platform data, and what lets an offline
satellite apply a missed delete when it reconnects.

A tombstone is written whenever the platform deletes a file — a dashboard delete
(including each file under a deleted directory), an applied live satellite
delete, the retention sweep aging a file out (origin ``retention``), or the
end-of-turn scan noticing a file a session removed in its own sandbox (origin
``session-delete``, ``services/infra/file_bookkeeping.py``). That scan is the one
place a tombstone follows from a file having gone: it records only a path a
paired machine holds, that was there at the last look, and that the session
ended could write. ``deleted_at_mtime`` (epoch seconds) orders the tombstone against a
satellite re-create of the same path (clock-offset-adjusted at merge time).

One row per ``(agent_slug, rel_path)``. A new delete of the path refreshes it.
A machine reporting again a delete already recorded, for a file the platform
no longer holds, leaves it as it is (``satellite_file_transfer._delete_recorded``),
so the row keeps the first delete's time and age. Reaped after
``FILE_TOMBSTONE_TTL_DAYS`` (30d): past that, a re-created file at the path is
simply re-adopted (the delete is assumed long-since propagated to every machine).
One that a merge leaves in force on a machine starts its 30 days again (``keep``).

Synchronous (called via ``asyncio.to_thread``); commits on clean context exit.
"""

import logging
from datetime import datetime, timedelta, timezone

import config
from storage.pg import get_conn

logger = logging.getLogger("otodock.tombstones")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def record(
    agent_slug: str, rel_path: str, deleted_at_mtime: float,
    *, origin: str = "", ttl_days: int = config.FILE_TOMBSTONE_TTL_DAYS,
) -> None:
    """Write (or refresh) a tombstone for a platform-side delete.

    ``deleted_at_mtime`` should be the wall-clock epoch seconds of the delete
    (``time.time()``) so it can be ordered against a satellite re-create.
    ``origin`` is a free-text breadcrumb (``"dashboard"`` / ``"live-delete"``).
    """
    now = _now()
    expires_at = (now + timedelta(days=ttl_days)).isoformat()
    with get_conn() as conn:
        conn.execute(
            """INSERT INTO file_tombstones
                   (agent_slug, rel_path, deleted_at_mtime, deleted_at, origin, expires_at)
               VALUES (%s,%s,%s,%s,%s,%s)
               ON CONFLICT (agent_slug, rel_path)
               DO UPDATE SET deleted_at_mtime=EXCLUDED.deleted_at_mtime,
                             deleted_at=EXCLUDED.deleted_at,
                             origin=EXCLUDED.origin,
                             expires_at=EXCLUDED.expires_at""",
            (agent_slug, rel_path, deleted_at_mtime, now.isoformat(), origin, expires_at),
        )


def keep(agent_slug: str, rel_path: str) -> bool:
    """Give a live tombstone its full time again, its delete as old as it was: a
    merge left the machine's copy where it is, and a delete that ends there would
    bring the file back. True the first time (the row's end is not yet past its
    delete's own), which is when somebody is told."""
    now = _now()
    with get_conn() as conn:
        row = conn.execute(
            """UPDATE file_tombstones t SET expires_at=%s
                 FROM (SELECT agent_slug, rel_path, deleted_at, expires_at FROM file_tombstones
                        WHERE agent_slug=%s AND rel_path=%s AND expires_at > %s FOR UPDATE) was
                WHERE t.agent_slug=was.agent_slug AND t.rel_path=was.rel_path
            RETURNING was.deleted_at, was.expires_at""",
            ((now + timedelta(days=config.FILE_TOMBSTONE_TTL_DAYS)).isoformat(),
             agent_slug, rel_path, now.isoformat()),
        ).fetchone()
    if row is None:
        return False
    first_end = datetime.fromisoformat(row["deleted_at"]) + timedelta(days=config.FILE_TOMBSTONE_TTL_DAYS)
    return datetime.fromisoformat(row["expires_at"]) <= first_end


def untold(agent_slug: str, rel_path: str) -> bool:
    """Whether a live tombstone was never renewed (``keep``): nobody was told that a
    machine keeps its file past it."""
    row = get(agent_slug, rel_path)
    if row is None:
        return False
    first_end = datetime.fromisoformat(row["deleted_at"]) + timedelta(days=config.FILE_TOMBSTONE_TTL_DAYS)
    return datetime.fromisoformat(row["expires_at"]) <= first_end


def put_back(agent_slug: str, rel_path: str, row: dict | None) -> None:
    """The delete recorded over ``row`` (what ``get`` said before it) did not
    happen: the path's record is ``row`` again, or none."""
    with get_conn() as conn:
        if row is None:
            conn.execute("DELETE FROM file_tombstones WHERE agent_slug=%s AND rel_path=%s",
                         (agent_slug, rel_path))
            return
        conn.execute(
            """UPDATE file_tombstones SET deleted_at_mtime=%s, deleted_at=%s, origin=%s, expires_at=%s
                WHERE agent_slug=%s AND rel_path=%s""",
            (row["deleted_at_mtime"], row["deleted_at"], row["origin"], row["expires_at"],
             agent_slug, rel_path))


def get(agent_slug: str, rel_path: str) -> dict | None:
    """Return a single live (unexpired) tombstone row, or ``None``."""
    now_iso = _now().isoformat()
    with get_conn() as conn:
        row = conn.execute(
            "SELECT * FROM file_tombstones "
            "WHERE agent_slug=%s AND rel_path=%s AND expires_at > %s",
            (agent_slug, rel_path, now_iso),
        ).fetchone()
    return dict(row) if row is not None else None


# The origin of a delete the Windows hash bug made (satellite 0.5.130–0.5.143
# listed only the files it had been sent, so the merge read the rest as
# deleted there). The 1.8.0 migration turns those tombstones into holds: a
# hold never authorizes a delete, and a fixed Windows satellite brings the
# machine's copy back (``core/remote/file_sync.diff_manifests``).
HOLD_ORIGIN = "windows-hash-hold"

# The origin of a delete the end-of-turn scan inferred from a session's file
# having gone (``services/infra/file_bookkeeping.py``).
SESSION_DELETE_ORIGIN = "session-delete"
# The origin of an upload the retention sweep aged out.
RETENTION_ORIGIN = "retention"
# Nobody asked for these deletes: a machine's copy the Recover bin cannot take
# stays where it is, and taking it never pushes out what is already in the bin.
UNASKED_ORIGINS = (SESSION_DELETE_ORIGIN, RETENTION_ORIGIN)


def load_for_agent(agent_slug: str) -> dict[str, float]:
    """Return ``{rel_path: deleted_at_mtime}`` for all LIVE tombstones of an agent.

    Expired tombstones are excluded — they no longer authorize a delete, so a
    satellite file at that path is re-adopted (pulled) instead. Holds are
    excluded too (``load_holds_for_agent``).
    """
    now_iso = _now().isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT rel_path, deleted_at_mtime FROM file_tombstones "
            "WHERE agent_slug=%s AND expires_at > %s AND origin <> %s",
            (agent_slug, now_iso, HOLD_ORIGIN),
        ).fetchall()
    return {r["rel_path"]: r["deleted_at_mtime"] for r in rows}


def load_holds_for_agent(agent_slug: str) -> dict[str, float]:
    """``{rel_path: deleted_at_mtime}`` of an agent's live holds."""
    now_iso = _now().isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT rel_path, deleted_at_mtime FROM file_tombstones "
            "WHERE agent_slug=%s AND expires_at > %s AND origin = %s",
            (agent_slug, now_iso, HOLD_ORIGIN),
        ).fetchall()
    return {r["rel_path"]: r["deleted_at_mtime"] for r in rows}


def drop(agent_slug: str, rel_path: str) -> None:
    """Remove a tombstone — the path was re-created/re-adopted and is live again."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM file_tombstones WHERE agent_slug=%s AND rel_path=%s",
            (agent_slug, rel_path),
        )


def drop_row(agent_slug: str, rel_path: str, deleted_at_mtime: float) -> None:
    """Remove the tombstone of the delete made at ``deleted_at_mtime``, the one its
    caller read. A delete recorded since has another time, and stands."""
    with get_conn() as conn:
        conn.execute(
            "DELETE FROM file_tombstones WHERE agent_slug=%s AND rel_path=%s AND deleted_at_mtime=%s",
            (agent_slug, rel_path, deleted_at_mtime),
        )


def purge_prefix(agent_slug: str, rel_prefix: str) -> int:
    """Drop every tombstone under a directory prefix (``"externals/phone/x/"``)
    — the caller-data retention removes whole trees that never sync, so
    their bookkeeping goes with them. Returns rows removed."""
    with get_conn() as conn:
        cur = conn.execute(
            "DELETE FROM file_tombstones WHERE agent_slug=%s "
            "AND rel_path LIKE %s ESCAPE '\\'",
            (agent_slug, _like_prefix(rel_prefix)),
        )
        conn.commit()
        return cur.rowcount


def _like_prefix(prefix: str) -> str:
    """A LIKE pattern matching ``prefix*`` literally (``_`` / ``%`` escaped)."""
    return (prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")) + "%"


def delete_expired() -> int:
    """Drop tombstones past their TTL. Returns rows removed (for the reaper log)."""
    now_iso = _now().isoformat()
    with get_conn() as conn:
        rows = conn.execute(
            "DELETE FROM file_tombstones WHERE expires_at <= %s RETURNING rel_path",
            (now_iso,),
        ).fetchall()
    return len(rows)

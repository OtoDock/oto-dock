"""A computer that went away, as the tests of its day build it
(``services/remote/away_day.py``): a machine row last seen some hours ago,
and the machines that are there."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from storage.pg import get_conn


def ago(hours: float) -> str:
    """An ISO time ``hours`` before now."""
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def machine(*, seen_hours: float | None = None, created_hours: float | None = None,
            scope: str = "user") -> str:
    """A machine row last seen ``seen_hours`` ago (never, for None), paired
    ``created_hours`` ago (now, for None)."""
    from storage import remote_store
    mid = str(uuid.uuid4())
    remote_store.create_remote_machine(
        machine_id=mid, name=f"laptop-{mid[:6]}",
        registered_by=None if scope == "compute" else "user-admin", pairing_scope=scope)
    with get_conn() as conn:
        conn.execute("UPDATE remote_machines SET last_seen = %s, "
                     "created_at = COALESCE(%s, created_at) WHERE id = %s",
                     (None if seen_hours is None else ago(seen_hours),
                      None if created_hours is None else ago(created_hours), mid))
        conn.commit()
    return mid


def set_machine(mid: str, **columns) -> None:
    """Write the machine row's ``columns`` as given."""
    with get_conn() as conn:
        for name, value in columns.items():
            conn.execute(f"UPDATE remote_machines SET {name} = %s WHERE id = %s", (value, mid))
        conn.commit()


def machines_there(monkeypatch) -> set[str]:
    """The machines that are there, a set the test fills; every other one is
    away. A test file's ``there`` fixture returns it."""
    from services.remote import remote_status
    present: set[str] = set()
    monkeypatch.setattr(remote_status, "is_reachable", lambda mid: mid in present)
    return present

"""One day for a computer that went away (``services/remote/away_day.py``):
the one owner of T, its mark on the machine's row, its migration and the
boot's mark. Each asker has its own file: the stored wakes'
(``tests/tasks/test_away_day_doors.py``), the cut turns'
(``tests/tasks/test_away_day_cut_turns.py``), the parked run's
(``tests/remote/test_away_day_parked.py``) and the terminal run's
(``tests/tasks/test_away_day_terminal.py``)."""

from __future__ import annotations

from datetime import datetime

import pytest

from services.remote import away_day
from storage import away_store
from storage.pg import get_conn
from tests._away_rig import ago, machine, machines_there, set_machine


@pytest.fixture
def there(temp_db, monkeypatch):
    """The machines that are there; every other one is away."""
    return machines_there(monkeypatch)


def _mark(mid: str) -> str | None:
    return (away_store.row_of(mid) or {}).get("away_since")


def _since(mid: str) -> datetime | None:
    gone = away_day.away(mid)
    return gone.since if gone is not None else None


def _near(a: datetime | str | None, b: str) -> bool:
    if a is None:
        return False
    when = a if isinstance(a, datetime) else datetime.fromisoformat(a)
    return abs((when - datetime.fromisoformat(b)).total_seconds()) < 2


def test_a_machine_away_counts_its_day_from_its_last_contact(there):
    seen = ago(3)
    mid = machine()
    set_machine(mid, last_seen=seen)
    assert _near(_since(mid), seen)
    assert _near(_mark(mid), seen)          # a reader asking writes the same mark
    assert away_day.past_its_day(mid) is False
    set_machine(mid, last_seen=ago(25), away_since=None)
    assert away_day.past_its_day(mid) is True


def test_a_machine_that_is_there_or_the_platforms_own_is_not_away(there):
    present, compute = machine(seen_hours=30), machine(seen_hours=30, scope="compute")
    there.add(present)
    assert _since(present) is None and _mark(present) is None
    assert _since(compute) is None and _mark(compute) is None
    assert _since("") is None and _since("no-such-machine") is None
    assert away_day.chat_away({"execution_target": "local", "session_id": "s"}) is None


def test_a_platform_restart_inside_the_day_keeps_t(there):
    """The mark the boot writes is the last contact, so the machine's return
    right after the boot is judged by when it left, never by the boot nor by
    the sign-in that wrote a newer contact first."""
    left = ago(25)
    mid = machine()
    set_machine(mid, last_seen=left)
    assert away_day.mark_away() == 1               # the tick before the restart
    assert away_day.mark_away() == 1               # the boot after it
    assert _near(_mark(mid), left)
    set_machine(mid, last_seen=ago(0))             # the sign-in's contact
    there.add(mid)
    assert away_day.came_back(mid) is False and away_day.past_its_day(mid)
    # The mark stays until a complete report judged the return.
    assert _near(_mark(mid), left)
    away_day.judged(mid)
    assert _mark(mid) is None and not away_day.past_its_day(mid)


def test_back_after_23_hours_and_away_again_starts_a_new_day(there):
    mid = machine(seen_hours=23)
    away_day.mark_away()
    set_machine(mid, last_seen=ago(0))
    there.add(mid)
    assert away_day.came_back(mid) is True and not away_day.past_its_day(mid)
    assert _mark(mid) is None
    left_again = ago(0.5)
    set_machine(mid, last_seen=left_again)
    there.discard(mid)
    assert _near(_since(mid), left_again) and not away_day.past_its_day(mid)


def test_a_mark_older_than_a_newer_contact_starts_a_new_day(there):
    """A mark no return cleared, then a newer contact within its day: it came
    back in between and left again."""
    mid = machine()
    set_machine(mid, away_since=ago(20), last_seen=ago(1))
    assert _near(_since(mid), _mark(mid)) and _near(_mark(mid), ago(1))
    assert not away_day.past_its_day(mid)


def test_a_return_after_its_day_is_judged_late_again_after_a_restart(there):
    """The sign-in after the day writes its contact and the platform restarts
    before a complete report judged that return: the boot's mark keeps T, and
    the next return reads after its day too. A later report judges it."""
    left = ago(30)
    mid = machine()
    set_machine(mid, last_seen=left)
    away_day.mark_away()
    set_machine(mid, last_seen=ago(0))
    there.add(mid)
    assert away_day.came_back(mid) is False
    there.discard(mid)                              # the restart
    assert away_day.mark_away() == 1 and _near(_mark(mid), left)
    there.add(mid)
    assert away_day.came_back(mid) is False and away_day.past_its_day(mid)
    away_day.judged(mid)
    assert away_day.came_back(mid) is None and not away_day.past_its_day(mid)


def test_a_machine_never_seen_counts_from_its_pairing(there):
    mid = machine(created_hours=30)
    created = away_store.row_of(mid)["created_at"]
    assert _near(_since(mid), created) and away_day.past_its_day(mid)


def test_a_return_with_no_mark_counts_as_within_the_day(there):
    mid = machine(seen_hours=0)
    there.add(mid)
    assert away_day.came_back(mid) is None and not away_day.past_its_day(mid)


def test_a_mark_read_before_a_sign_in_is_not_written_after_it(there):
    mid = machine(seen_hours=5)
    old = away_store.row_of(mid)["last_seen"]
    set_machine(mid, last_seen=ago(0))
    assert away_store.mark(mid, old, last_seen=old) is False and _mark(mid) is None


def test_the_tick_marks_only_the_machines_away(there):
    gone, present = machine(seen_hours=2), machine(seen_hours=2)
    compute = machine(seen_hours=2, scope="compute")
    there.add(present)
    assert away_day.mark_away() == 1
    assert _mark(gone) and _mark(present) is None and _mark(compute) is None


def test_the_column_is_added_forward_and_an_existing_machine_has_no_mark(temp_db):
    """An install upgraded from 2.0 has no ``away_since``: the start's
    migration adds it, empty on every existing machine."""
    from storage import pg
    from storage.remote_schema import migrate_remote
    mid = machine(seen_hours=200)
    with get_conn() as conn:
        conn.execute("ALTER TABLE remote_machines DROP COLUMN IF EXISTS away_since")
        migrate_remote(conn)
        conn.commit()
    pg.close_pool(timeout=2.0)
    assert _mark(mid) is None
    with get_conn() as conn:
        migrate_remote(conn)
        conn.commit()
    assert away_store.row_of(mid)["away_since"] is None


def test_the_boot_marks_the_machines_away_before_any_can_sign_in():
    """A sign-in writes its contact first: the boot marks every machine that
    is away in its registrations, before the services' step lets a machine
    sign in."""
    import inspect

    import startup
    registrations = inspect.getsource(startup._boot_registrations)
    assert "away_day.mark_away()" in registrations
    assert registrations.find("run_recovery.defer_orphaned_runs(") < registrations.find(
        "away_day.mark_away()")
    assert "satellite_ws.register()" in inspect.getsource(startup._boot_services)


def test_a_chat_with_no_pin_waits_for_the_machine_its_session_runs_on(there):
    """A chat with no pin is on the machine its session's own record names
    (``session_state.placed_on``); one whose session names none is the
    platform's."""
    from auth.path_policy import SecurityContext
    from core import placement
    from core.session import session_state
    mid = machine(seen_hours=3)
    session_state.set_session_security("s-no-pin", SecurityContext(
        role="editor", username="", agent="pa", is_admin_agent=False,
        placement=placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE, machine_id=mid)))
    try:
        chat = {"id": "c-no-pin", "session_id": "s-no-pin", "execution_target": ""}
        assert away_day.machine_of_chat(chat) == mid
        gone = away_day.chat_away(chat)
        assert gone is not None and gone.machine_id == mid
        assert away_day.machine_of_chat({"id": "c-none", "session_id": "", "execution_target": ""}) == ""
    finally:
        session_state.cleanup_session_permission_state("s-no-pin")

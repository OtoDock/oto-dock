"""The weekly window every automatic update shares (MCPs, skills, apps,
agents): a kind's first run waits for the window."""

from __future__ import annotations

import datetime as dt

import pytest

from services.infra import weekly_window

KEYS = ["mcp_auto_update_last_run", "community_skills_auto_update_last_run",
        "community_apps_auto_update_last_run"]


def _store(monkeypatch, values=None):
    values = dict(values or {})
    monkeypatch.setattr(weekly_window.task_store, "get_platform_setting", lambda k: values.get(k, ""))
    monkeypatch.setattr(weekly_window.task_store, "set_platform_setting", values.__setitem__)
    return values


@pytest.mark.parametrize("key", KEYS)
def test_a_kinds_first_run_waits_for_its_window(monkeypatch, key):
    """A job that never ran is due but not late: it waits for Sunday's
    window, so no skill and no agent moves in the first minute after an
    upgrade, and an admin can read the upgrade's lines first."""
    _store(monkeypatch)
    assert weekly_window.is_due(key, weekly_window.now_utc()) == (True, False)
    # A missed window after a run still catches up at once.
    old = (weekly_window.now_utc() - dt.timedelta(days=9)).isoformat()
    monkeypatch.setattr(weekly_window.task_store, "get_platform_setting", lambda k: old)
    assert weekly_window.is_due(key, weekly_window.now_utc()) == (True, True)


@pytest.mark.parametrize("key", KEYS)
def test_a_kind_that_never_ran_catches_up_after_a_missed_window(monkeypatch, key):
    """The platform keeps when it first asked about a job that never ran,
    beside its last run: eight days later, outside the window, the job is
    late and runs. Its last run, which the card reads, stays empty."""
    values = _store(monkeypatch)
    first = dt.datetime(2031, 3, 4, 10, 0, tzinfo=dt.timezone.utc)      # a Tuesday
    assert weekly_window.is_due(key, first) == (True, False)
    assert weekly_window.is_due(key, first + dt.timedelta(hours=1)) == (True, False)
    assert weekly_window.is_due(key, first + dt.timedelta(days=8)) == (True, True)
    assert values.get(key, "") == "" and weekly_window.last_run_at(key) is None

"""Automatic MCP updates — orchestrator + updater helpers.

DB-free: every collaborator (detection, single-MCP update, in-use probe, the log
store, the notifier) is monkeypatched, so these exercise the decision logic only.
"""

import datetime as dt

import pytest

from services.infra import weekly_window
from services.mcp import mcp_autoupdate as au
from storage.mcp import mcp_autoupdate_store as log_store

# --- stand-in manifests --------------------------------------------------

class _Srv:
    def __init__(self, runtime):
        self.runtime = runtime
        self.image = ""
        self.source = ""


class _Manifest:
    def __init__(self, name, runtime="docker", category="community", source="", label=""):
        self.name = name
        self.label = label
        self.category = category
        self.server = _Srv(runtime)
        self.server.source = source


# --- fixtures ------------------------------------------------------------

@pytest.fixture
def log_rows(monkeypatch):
    rows = []

    def _rec(run_id, mcp_name, *, runtime="", old_version="", new_version="",
             status, error="", trigger="auto", kind="", label=""):
        rows.append({"mcp": mcp_name, "runtime": runtime, "status": status,
                     "old": old_version, "new": new_version, "error": error, "kind": kind})

    monkeypatch.setattr(au.log_store, "record_result", _rec)
    return rows


@pytest.fixture
def notify_calls(monkeypatch):
    calls = []

    async def _fire(**kw):
        calls.append(kw)
        return []

    import services.notifications.notification_manager as nm
    monkeypatch.setattr(nm, "fire_notification", _fire)
    return calls


def _patch_updater(monkeypatch, *, targets, updates, update_result=None,
                   update_exc=None, in_use=False):
    monkeypatch.setattr(au.mcp_updater, "community_targets", lambda **_kw: targets)

    async def _detect():
        return {"updates": updates}
    monkeypatch.setattr(au.mcp_updater, "detect_available_updates", _detect)

    called = {"update": [], "kwargs": []}

    async def _update_one(name, **kw):
        called["update"].append(name)
        called["kwargs"].append(kw)
        if update_exc:
            raise update_exc
        return update_result or {"status": "updated", "old_version": "1.0",
                                 "version": "2.0"}
    monkeypatch.setattr(au.mcp_updater, "update_one", _update_one)

    async def _in_use(name):
        return in_use(name) if callable(in_use) else in_use
    monkeypatch.setattr(au.mcp_updater, "mcp_in_use", _in_use)
    return called


# --- orchestrator --------------------------------------------------------

@pytest.mark.asyncio
async def test_stdio_updates_immediately_no_defer(monkeypatch, log_rows, notify_calls):
    """npm/pypi MCPs update without any in-use check."""
    m = _Manifest("foo", runtime="python")
    called = _patch_updater(
        monkeypatch, targets=[m],
        updates={"foo": {"current": "1.0", "latest": "2.0"}},
        in_use=lambda n: pytest.fail("stdio MCP must not be in-use-checked"),
    )
    summary = await au.run_auto_update(trigger="auto")
    assert called["update"] == ["foo"]
    assert summary["counts"][log_store.STATUS_UPDATED] == 1
    assert [(r["status"], r["kind"]) for r in log_rows] == [("updated", "tool")]
    assert notify_calls == []


@pytest.mark.asyncio
async def test_each_update_runs_as_a_job_the_page_reads(monkeypatch, log_rows, notify_calls):
    m = _Manifest("foo", runtime="python")
    _patch_updater(monkeypatch, targets=[m], updates={"foo": {"current": "1.0", "latest": "2.0"}})
    await au.run_auto_update()
    assert au.mcp_updater.job_state()["finished"]["foo"]["status"] == "done"


@pytest.mark.asyncio
async def test_an_mcp_an_admin_is_updating_is_skipped_not_failed(monkeypatch, log_rows, notify_calls):
    m = _Manifest("foo", runtime="python")
    called = _patch_updater(monkeypatch, targets=[m],
                            updates={"foo": {"current": "1.0", "latest": "2.0"}})
    au.mcp_updater._register("foo")
    summary = await au.run_auto_update()
    assert called["update"] == []
    assert summary["counts"][log_store.STATUS_SKIPPED_IN_USE] == 1
    assert [r["status"] for r in log_rows] == [log_store.STATUS_SKIPPED_IN_USE]
    assert notify_calls == []


@pytest.mark.asyncio
async def test_docker_free_updates_now(monkeypatch, log_rows, notify_calls):
    m = _Manifest("bar", runtime="docker")
    called = _patch_updater(
        monkeypatch, targets=[m],
        updates={"bar": {"current": "1.0", "latest": "2.0"}},
        in_use=False,
    )
    summary = await au.run_auto_update()
    assert called["update"] == ["bar"]
    assert summary["counts"][log_store.STATUS_UPDATED] == 1
    assert notify_calls == []


@pytest.mark.asyncio
async def test_docker_in_use_deferred_then_skipped(monkeypatch, log_rows, notify_calls):
    """An always-in-use docker MCP is never updated; after the timeout it is
    logged skipped_in_use (NOT a failure → no notification)."""
    monkeypatch.setattr(au, "DEFER_TIMEOUT_S", 0)
    monkeypatch.setattr(au, "DEFER_RECHECK_S", 0)
    m = _Manifest("busy", runtime="docker")
    called = _patch_updater(
        monkeypatch, targets=[m],
        updates={"busy": {"current": "1.0", "latest": "2.0"}},
        in_use=True,
    )
    summary = await au.run_auto_update()
    assert called["update"] == []  # never updated while in use
    assert summary["counts"][log_store.STATUS_SKIPPED_IN_USE] == 1
    assert summary["counts"][log_store.STATUS_FAILED] == 0
    assert [r["status"] for r in log_rows] == ["skipped_in_use"]
    assert notify_calls == []


@pytest.mark.asyncio
async def test_failure_logs_and_notifies_once(monkeypatch, log_rows, notify_calls):
    m = _Manifest("baz", runtime="docker")
    _patch_updater(
        monkeypatch, targets=[m],
        updates={"baz": {"current": "1.0", "latest": "2.0"}},
        in_use=False, update_exc=RuntimeError("boom"),
    )
    summary = await au.run_auto_update()
    assert summary["counts"][log_store.STATUS_FAILED] == 1
    assert [r["status"] for r in log_rows] == ["failed"]
    assert len(notify_calls) == 1
    assert notify_calls[0]["scope"] == "admin"
    assert notify_calls[0]["severity"] == "warning"


@pytest.mark.asyncio
async def test_update_outside_community_targets_ignored(monkeypatch, log_rows, notify_calls):
    """A detected update for an MCP not in community_targets is skipped."""
    m = _Manifest("bar", runtime="docker")
    called = _patch_updater(
        monkeypatch, targets=[m],
        updates={"some-core-mcp": {"current": "1.0", "latest": "2.0"}},
        in_use=False,
    )
    summary = await au.run_auto_update()
    assert called["update"] == []
    assert all(c == 0 for c in summary["counts"].values())
    assert log_rows == []
    assert notify_calls == []


@pytest.mark.asyncio
async def test_mixed_run_one_failure_one_success(monkeypatch, log_rows, notify_calls):
    stdio = _Manifest("foo", runtime="python")
    docker = _Manifest("bar", runtime="docker")

    async def _update_one(name, **kw):
        if name == "bar":
            raise RuntimeError("kaboom")
        return {"status": "updated", "old_version": "1.0", "version": "2.0"}

    monkeypatch.setattr(au.mcp_updater, "community_targets", lambda **_kw: [stdio, docker])

    async def _detect():
        return {"updates": {"foo": {"current": "1.0", "latest": "2.0"},
                            "bar": {"current": "1.0", "latest": "2.0"}}}
    monkeypatch.setattr(au.mcp_updater, "detect_available_updates", _detect)
    monkeypatch.setattr(au.mcp_updater, "update_one", _update_one)

    async def _in_use(name):
        return False
    monkeypatch.setattr(au.mcp_updater, "mcp_in_use", _in_use)

    summary = await au.run_auto_update()
    assert summary["counts"][log_store.STATUS_UPDATED] == 1
    assert summary["counts"][log_store.STATUS_FAILED] == 1
    # exactly one failure notification, listing the failed MCP
    assert len(notify_calls) == 1


@pytest.mark.asyncio
async def test_held_mcp_skipped(monkeypatch, log_rows, notify_calls, tmp_path):
    """A .hold marker in the MCP dir excludes it from the weekly converge —
    recorded ``held`` (not a failure → no notification)."""
    from services.mcp import mcp_updater

    m = _Manifest("held", runtime="docker")
    m.mcp_dir = tmp_path
    (tmp_path / mcp_updater.HOLD_MARKER).touch()
    called = _patch_updater(
        monkeypatch, targets=[m],
        updates={"held": {"current": "0.0.69", "latest": "0.0.70",
                          "reason": "manifest"}},
        in_use=lambda n: pytest.fail("held MCP must not be in-use-checked"),
    )
    summary = await au.run_auto_update()
    assert called["update"] == []
    assert summary["counts"][log_store.STATUS_HELD] == 1
    assert [r["status"] for r in log_rows] == ["held"]
    assert notify_calls == []


@pytest.mark.asyncio
async def test_an_install_ahead_of_the_catalog_is_left_alone(
    monkeypatch, log_rows, notify_calls, caplog,
):
    """The job never moves an install backwards: an ``ahead`` entry is not
    updated, not recorded and not notified; one INFO line names it."""
    import logging

    m = _Manifest("ahead", runtime="docker")
    called = _patch_updater(
        monkeypatch, targets=[m],
        updates={"ahead": {"current": "0.0.70", "latest": "0.0.69",
                           "reason": "ahead"}},
        in_use=lambda n: pytest.fail("an ahead install is never in-use-checked"),
    )
    with caplog.at_level(logging.INFO, logger="otodock.mcp-autoupdate"):
        summary = await au.run_auto_update()
    assert called["update"] == []
    assert all(c == 0 for c in summary["counts"].values())
    assert log_rows == []
    assert notify_calls == []
    assert any("ahead of the catalog" in r.message for r in caplog.records)
    assert not any("DOWNGRAD" in r.message for r in caplog.records)


def _source_update(declared: bool = False, to: str = "https://www.npmjs.com/package/other") -> dict:
    return {"current": "1.0.0", "latest": "", "registry": "npm", "package": "pkg-mcp",
            "reason": "source", "source_change": {
                "status": "pending", "declared": declared,
                "from": {"kind": "npm", "identity": "pkg", "url": "https://www.npmjs.com/package/pkg",
                         "runtime": "node"},
                "to": {"kind": "npm", "identity": to.rsplit("/", 1)[-1], "url": to,
                       "runtime": "node", "version": ""},
                "plan": {}, "to_manifest_hash": "h-catalog",
            }}


@pytest.mark.asyncio
async def test_a_source_change_needs_approval_and_notifies_once_per_pair(
    temp_db, monkeypatch, log_rows, notify_calls,
):
    """The job never applies a source change: it records ``needs_approval``
    and tells the admins once; a second run is silent; a new pair tells
    them again."""
    from storage.mcp import mcp_update_state_store as store

    m = _Manifest("pkg-mcp", runtime="python")
    called = _patch_updater(
        monkeypatch, targets=[m], updates={"pkg-mcp": _source_update()},
        in_use=lambda n: pytest.fail("a source change is never in-use-checked"),
    )
    summary = await au.run_auto_update()
    assert called["update"] == []
    assert summary["counts"][log_store.STATUS_NEEDS_APPROVAL] == 1
    assert [(r["status"], r["new"]) for r in log_rows] == [
        ("needs_approval", "https://www.npmjs.com/package/other"),
    ]
    assert len(notify_calls) == 1
    assert notify_calls[0]["scope"] == "admin"
    assert notify_calls[0]["severity"] == "warning"
    assert "possible attack" in notify_calls[0]["body"]
    assert notify_calls[0]["source_id"] == "source-change:pkg-mcp"
    row = store.get_source_change("pkg-mcp")
    assert row["notified_at"] is not None
    # The row the job wrote from the detection carries the hash pin too.
    assert row["to_manifest_hash"] == "h-catalog"

    await au.run_auto_update()
    assert len(notify_calls) == 1

    _patch_updater(monkeypatch, targets=[m],
                   updates={"pkg-mcp": _source_update(declared=True,
                                                      to="https://www.npmjs.com/package/third")})
    store.upsert_pending_source_change("pkg-mcp", {
        "from_kind": "npm", "from_identity": "pkg", "from_url": "https://www.npmjs.com/package/pkg",
        "to_kind": "npm", "to_identity": "third", "to_url": "https://www.npmjs.com/package/third",
        "declared": True,
    })
    await au.run_auto_update()
    assert len(notify_calls) == 2
    assert notify_calls[1]["severity"] == "info"
    assert "declares that it replaces" in notify_calls[1]["body"]


@pytest.mark.asyncio
async def test_a_switched_row_is_not_an_update(monkeypatch, log_rows, notify_calls):
    m = _Manifest("pkg-mcp", runtime="python")
    called = _patch_updater(
        monkeypatch, targets=[m],
        updates={"pkg-mcp": {"current": "1.0.0", "latest": "1.0.0", "registry": "npm",
                             "package": "pkg-mcp", "reason": "switched",
                             "source_change": {"status": "switched"}}},
    )
    summary = await au.run_auto_update()
    assert called["update"] == []
    assert all(c == 0 for c in summary["counts"].values())
    assert log_rows == [] and notify_calls == []


# --- community_targets (tier filtering) ----------------------------------

def _patch_targets(monkeypatch, manifests, mode):
    monkeypatch.setattr(
        au.mcp_updater.mcp_registry, "get_all_manifests",
        lambda: {m.name: m for m in manifests},
    )
    from core.config import deployment
    monkeypatch.setattr(deployment, "current_mode", lambda: mode)


def test_community_targets_keep_docker_on_a_hosted_install(monkeypatch):
    import config
    from core.config import deployment
    monkeypatch.setattr(config, "OTODOCK_CLOUD", True)
    _patch_targets(monkeypatch, [
        _Manifest("d", runtime="docker"),
        _Manifest("p", runtime="python"),
        _Manifest("core-x", runtime="docker", category="core"),
    ], deployment.MANAGED_SOCKPROX)
    names = {m.name for m in au.mcp_updater.community_targets()}
    assert names == {"d", "p"}  # the hosted install updates its own containers, core never


def test_community_targets_includes_docker_self_host(monkeypatch):
    from core.config import deployment
    _patch_targets(monkeypatch, [
        _Manifest("d", runtime="docker"),
        _Manifest("p", runtime="python"),
        _Manifest("custom-x", runtime="python", category="custom"),
    ], deployment.MANAGED_LOCAL)
    names = {m.name for m in au.mcp_updater.community_targets()}
    assert names == {"d", "p"}  # both community runtimes; custom excluded


# --- scheduling gate -----------------------------------------------------

def test_is_due_no_prior_run(monkeypatch):
    monkeypatch.setattr(weekly_window.task_store, "get_platform_setting", lambda k: "")
    due, overdue = weekly_window.is_due(au.LAST_RUN_KEY, weekly_window.now_utc())
    assert due and not overdue


def test_is_due_recent_run_not_due(monkeypatch):
    recent = (weekly_window.now_utc() - dt.timedelta(days=1)).isoformat()
    monkeypatch.setattr(weekly_window.task_store, "get_platform_setting", lambda k: recent)
    due, overdue = weekly_window.is_due(au.LAST_RUN_KEY, weekly_window.now_utc())
    assert not due and not overdue


def test_is_due_overdue_catch_up(monkeypatch):
    old = (weekly_window.now_utc() - dt.timedelta(days=9)).isoformat()
    monkeypatch.setattr(weekly_window.task_store, "get_platform_setting", lambda k: old)
    due, overdue = weekly_window.is_due(au.LAST_RUN_KEY, weekly_window.now_utc())
    assert due and overdue


def test_in_window_sunday_vs_monday(monkeypatch):
    import config
    monkeypatch.setattr(config, "get_platform_timezone", lambda: "UTC")
    sunday_3am = dt.datetime(2024, 6, 30, 3, 30, tzinfo=dt.timezone.utc)   # Sun
    sunday_6am = dt.datetime(2024, 6, 30, 6, 0, tzinfo=dt.timezone.utc)    # Sun, late
    monday_3am = dt.datetime(2024, 7, 1, 3, 30, tzinfo=dt.timezone.utc)    # Mon
    assert weekly_window.in_window(sunday_3am) is True
    assert weekly_window.in_window(sunday_6am) is False
    assert weekly_window.in_window(monday_3am) is False


@pytest.mark.asyncio
async def test_the_weekly_run_waits_for_a_compute_machine_and_says_so_once(monkeypatch, caplog):
    """An update's build runs on a compute machine. With none connected the
    run is skipped and stays due, so it starts when one is back."""
    import asyncio
    import logging
    from types import SimpleNamespace

    from services.mcp import mcp_autoupdate as au
    state = SimpleNamespace(machine="")
    monkeypatch.setattr("core.remote.satellite_connection.get_connection_manager",
                        lambda: SimpleNamespace(building_machine=lambda: state.machine))
    monkeypatch.setattr(au, "_reconciled", True)
    monkeypatch.setattr(au, "_skipped_for_machine", False)
    monkeypatch.setattr(au.mcp_updater, "auto_update_enabled", lambda: True)
    monkeypatch.setattr(au.mcp_updater, "skills_auto_update_enabled", lambda: False)
    monkeypatch.setattr(au, "_is_due", lambda now, key=au.LAST_RUN_KEY: (True, True))
    claimed: list = []
    monkeypatch.setattr(au, "_set_last_run", lambda now, key=au.LAST_RUN_KEY: claimed.append(now))
    started: list = []

    async def _run(trigger, **_kinds):
        started.append(trigger)
    monkeypatch.setattr(au, "_run_guarded", _run)
    with caplog.at_level(logging.INFO, logger=au.logger.name):
        await au.maybe_run_weekly()
        await au.maybe_run_weekly()
    assert claimed == [] and started == []
    assert [r.getMessage() for r in caplog.records].count(
        "mcp autoupdate: no compute machine is connected, the weekly run waits for one") == 1
    state.machine = "compute-own"
    await au.maybe_run_weekly()
    await asyncio.sleep(0.05)
    assert len(claimed) == 1 and started == ["auto"]


# --- skill packages: their own switch, their text alone ------------------------------------------

def _skill():
    return _Manifest("hiring", runtime="none", category="skill", label="Hiring")


@pytest.mark.asyncio
async def test_the_weekly_job_takes_a_skill_version_that_changes_its_text_alone(monkeypatch, log_rows,
                                                                                 notify_calls):
    called = _patch_updater(monkeypatch, targets=[_skill()],
                            updates={"hiring": {"current": "1.0.0", "latest": "1.1.0"}})
    summary = await au.run_auto_update()
    assert called["kwargs"] == [{"settled_only": True, "unattended": True}]
    assert summary["counts"][log_store.STATUS_UPDATED] == 1 and notify_calls == []


@pytest.mark.parametrize("reason", ["more", "always"])
@pytest.mark.asyncio
async def test_a_skill_version_that_changes_more_waits_for_an_admin(monkeypatch, log_rows, notify_calls,
                                                                    reason):
    from services.community import skills_installer
    words = skills_installer.MORE_THAN_TEXT if reason == "more" else skills_installer.LOADS_EVERYWHERE
    _patch_updater(monkeypatch, targets=[_skill()],
                   updates={"hiring": {"current": "1.0.0", "latest": "1.1.0"}},
                   update_exc=skills_installer.WaitsForAdmin("hiring", "1.1.0", words))
    told: list = []

    async def _tell(items):
        told.extend(items)
        return len(items)
    monkeypatch.setattr(skills_installer, "tell_admins_waiting", _tell)
    summary = await au.run_auto_update()
    assert [(r["status"], r["kind"]) for r in log_rows] == [("waits_for_admin", "skill")]
    assert summary["counts"][log_store.STATUS_WAITS_FOR_ADMIN] == 1
    assert told == [("hiring", "1.1.0", f"Hiring 1.1.0 waits for an admin: {words}.")]
    assert notify_calls == []  # no failure notice: nothing failed


def test_the_cards_last_run_is_the_newest_of_either_kind(temp_db):
    from storage import database as task_store
    assert au.last_run_at() == ""
    task_store.set_platform_setting(au.LAST_RUN_KEY, "2031-02-27T16:07:50+00:00")
    assert au.last_run_at() == "2031-02-27T16:07:50+00:00"
    task_store.set_platform_setting(au.SKILLS_LAST_RUN_KEY, "2031-03-02T13:27:58+00:00")
    assert au.last_run_at() == "2031-03-02T13:27:58+00:00"


def test_each_kind_has_its_own_targets(monkeypatch):
    manifests = {"hiring": _skill(), "blender": _Manifest("blender", runtime="python")}
    monkeypatch.setattr(au.mcp_updater.mcp_registry, "get_all_manifests", lambda: manifests)
    assert {m.name for m in au.mcp_updater.community_targets(mcps=False, skills=True)} == {"hiring"}
    assert {m.name for m in au.mcp_updater.community_targets(mcps=True, skills=False)} == {"blender"}


@pytest.mark.parametrize("mcps_on,skills_on,machine,expected", [
    (False, True, "", {"mcps": False, "skills": True}),           # MCPs off: skills still run
    (True, True, "", {"mcps": False, "skills": True}),            # no machine: skills do not wait
    (True, False, "compute-own", {"mcps": True, "skills": False}),
    (False, False, "compute-own", None),
])
@pytest.mark.asyncio
async def test_the_skills_switch_governs_skill_rows_alone(monkeypatch, mcps_on, skills_on, machine, expected):
    import asyncio
    from types import SimpleNamespace
    monkeypatch.setattr("core.remote.satellite_connection.get_connection_manager",
                        lambda: SimpleNamespace(building_machine=lambda: machine))
    monkeypatch.setattr(au, "_reconciled", True)
    monkeypatch.setattr(au, "_skipped_for_machine", False)
    monkeypatch.setattr(au.mcp_updater, "auto_update_enabled", lambda: mcps_on)
    monkeypatch.setattr(au.mcp_updater, "skills_auto_update_enabled", lambda: skills_on)
    monkeypatch.setattr(au, "_is_due", lambda now, key=au.LAST_RUN_KEY: (True, True))
    claimed: list = []
    monkeypatch.setattr(au, "_set_last_run", lambda now, key=au.LAST_RUN_KEY: claimed.append(key))
    started: list = []

    async def _run(trigger, **kinds):
        started.append(kinds)
    monkeypatch.setattr(au, "_run_guarded", _run)
    await au.maybe_run_weekly()
    await asyncio.sleep(0.05)
    if expected is None:
        assert started == [] and claimed == []
        return
    assert started == [expected]
    assert set(claimed) == {k for k, on in ((au.LAST_RUN_KEY, expected["mcps"]),
                                            (au.SKILLS_LAST_RUN_KEY, expected["skills"])) if on}

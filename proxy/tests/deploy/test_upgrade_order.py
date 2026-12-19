"""scripts/upgrade.sh's order, run against the stand-ins of conftest.py.

The update takes an install of the oldest release or later, and names the
first run's folder as the way back on a second run. Before the pull, Docker's
data folder has the free space the update needs. The database copy is taken
after the wait for open work, with new work held while it runs. "Done" comes
only when no service of the stack has failed. The script sets its own lines of
.env alone, on the file as it is under the file's lock, forward and back; its
folder keeps the settings file as the new release left it; and the way back it
prints keeps .env. 2.0.0's own script takes an install to this release.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import re
import stat
import subprocess
import time
from pathlib import Path

import pytest

from tests.deploy.conftest import (
    ADMIN_CLI,
    COLLABORA,
    COMPUTE,
    NEVER_PROXY,
    NEW_PROXY,
    PG,
    PHONE,
    PHONE_LINE,
    PROXY,
    SCRIPTS,
    SECRET_ENV,
    _admin,
    _calls,
    _changes,
    _did,
    _env,
    _install,
    _order,
    _run,
    _said,
    _snapshots,
    _tree,
    _words,
)

ON_2_0 = SECRET_ENV + PHONE_LINE + "OTODOCK_VERSION=2.0.0\n"
KEY_LINE = "CREDENTIAL_ENCRYPTION_KEY=made-by-the-server\n"
UP_FAILS = {"FAKE_HEALTH": "starting", "OTODOCK_UPGRADE_WAIT_S": "0"}
# upgrade.sh as 2.0.0 shipped it: taken from 5a8ab405c, the commit 2.0.0 was published from, whose file is
# byte for byte the public tag v2.0.0's. The hash holds those bytes.
FIXTURE_2_0_0 = Path(__file__).resolve().parent / "fixtures" / "upgrade-2.0.0.sh"
FIXTURE_2_0_0_SHA256 = "1ed10f9ee462e769253ea0600ba6c178c2edbcba6e1560e88d127e1cd9fe96e8"


def _on(version: str) -> str:
    return SECRET_ENV + PHONE_LINE + f"OTODOCK_VERSION={version}\n"


def _edit(at: str, append: str = "", replace: dict[str, str] | None = None) -> dict[str, str]:
    """The stand-in edits .env in place at the first ``compose <at>``, as the
    server writes it while the update runs."""
    return {"FAKE_ENV_EDIT": json.dumps({"at": at, "append": append, "replace": replace or {}})}


def _untouched(r, inst, before, tmp_path) -> None:
    assert r.returncode == 1, r.stdout + r.stderr
    assert r.stderr.rstrip().endswith("upgrade.sh: Nothing was changed: the running stack was not touched.")
    assert r.stderr.count("Nothing was changed") == 1, "one closing line"
    assert _tree(inst) == before and _snapshots(inst) == []
    assert not any(_did(tmp_path, sub) for sub in ("pull", "stop", "up", "run"))
    assert not [a for a in _changes(tmp_path) if a[:1] == ["exec"]]


# ── row 27: the oldest release ───────────────────────────────────────────────

def _floor(runs: str) -> str:
    return (f"This install runs OtoDock {runs}. This script updates OtoDock 2.0.0 and later. Update to 2.0.0 first. "
            "Run these two lines: curl -fsSLO https://raw.githubusercontent.com/OtoDock/oto-dock/v2.0.0/scripts/"
            "upgrade.sh bash upgrade.sh --to 2.0.0 They replace this script with the one for 2.0.0. When 2.0.0 "
            "runs, download this script again and run it.")


def _compose_on(version: str) -> str:
    return f"services:\n  otodock-proxy:\n    image: ghcr.io/otodock/otodock-proxy:${{OTODOCK_VERSION:-{version}}}\n"


@pytest.mark.parametrize("env_text, compose, db, runs", [
    (_on("1.9.1"), "2.0.0", "", "1.9.1"),
    (SECRET_ENV + PHONE_LINE, "1.9.1", "", "1.9.1"),     # the version the compose file names
    (_on("1.9.1"), "2.0.0", "1.8.0", "1.9.1"),           # an older database never lowers it
    (_on("1.8.0"), "2.0.0", "1.9.1", "1.9.1"),           # a newer database raises it
], ids=["env", "compose-file", "older-db", "newer-db"])
def test_an_install_older_than_the_oldest_release_is_refused_before_anything_changes(
        tmp_path, fakebin, raw, env_text, compose, db, runs):
    inst = _install(tmp_path, env_text)
    (inst / "docker-compose.yml").write_text(_compose_on(compose))
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_DB_VERSION=db)
    _untouched(r, inst, before, tmp_path)
    assert _floor(runs) in _said(r)
    assert not _admin(tmp_path)


def test_a_candidate_counts_as_its_release(tmp_path, fakebin, raw):
    inst = _install(tmp_path, _on("2.0.0-rc3"))
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "upgrading from 2.0.0-rc3 to 2.1.0" in r.stdout and "2.0.0 and later" not in _said(r)
    (tmp_path / "older").mkdir()
    inst = _install(tmp_path / "older", _on("1.9.1-rc2"))
    before = _tree(inst)
    (tmp_path / "docker.log").unlink()
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    _untouched(r, inst, before, tmp_path)
    assert _floor("1.9.1-rc2") in _said(r)


NO_RELEASE = ("The script could not read which release this install runs. Start OtoDock (docker compose up -d). "
              "Then run this again.")


def test_an_install_whose_release_cannot_be_read_is_refused(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    (inst / "docker-compose.yml").write_text(_compose_on("latest").replace("${OTODOCK_VERSION:-latest}", "latest"))
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    _untouched(r, inst, before, tmp_path)
    assert NO_RELEASE in _said(r)
    # The database's own record is a release read.
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", FAKE_DB_VERSION="2.0.0")
    assert r.returncode == 0, r.stderr
    assert NO_RELEASE not in _said(r)


def test_a_second_run_names_the_first_runs_folder_as_the_way_back(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **UP_FAILS)
    assert r.returncode != 0 and "of the first run" not in _words(r.stdout + r.stderr)
    (first,) = _snapshots(inst)
    assert "otodock_version=2.0.0" in (first / "manifest").read_text().splitlines()
    way_back = f"The way back to 2.0.0 is the folder backups/{first.name} of the first run."
    # The second run's own folder will hold a copy of the newer database.
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert way_back in _words(r.stdout)
    # .env set back by hand, the database newer: the newest folder of an older release is named.
    assert len(_snapshots(inst)) == 2
    text = (inst / ".env").read_text().replace("OTODOCK_VERSION=2.1.0", "OTODOCK_VERSION=2.0.0")
    (inst / ".env").write_text(text)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", FAKE_DB_VERSION="2.1.0")
    assert r.returncode == 0, r.stderr
    assert way_back in _words(r.stdout)


def test_a_second_run_that_fails_after_the_start_gives_the_first_runs_way_back(tmp_path, fakebin, raw):
    """The second run's folder holds a copy of the newer database: the steps
    name the first run's folder and its release."""
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **UP_FAILS)
    (first,) = _snapshots(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **UP_FAILS)
    assert r.returncode != 0 and len(_snapshots(inst)) == 2
    said = _said(r)
    assert f"To go back to 2.0.0: 1. Copy docker-compose.yml and docker-compose.phone.yml from ./backups/{first.name} " \
           "into this folder. 2. In .env, set OTODOCK_VERSION=2.0.0." in said
    assert f"bash restore.sh ./backups/{first.name} 5." in said and "To go back to 2.1.0" not in said


def test_an_update_without_a_copy_of_the_database_gives_its_way_back_too(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--no-db-backup", **UP_FAILS)
    assert r.returncode != 0
    said = _said(r)
    assert "No copy of the database was taken (--no-db-backup)." in said
    assert ("2. In .env, set OTODOCK_VERSION=2.0.0. Leave the rest of .env as it is. Do not copy the old .env back."
            in said)
    assert ("4. Restore your own backup of the database, taken before the update, with restore.sh. 5. Run: docker "
            "compose up -d Going back puts the database back as it was when your backup was taken.") in said


# ── row 25: the free disk before the pull ────────────────────────────────────

NEED = 10 ** 6  # more GB than any disk here holds


def _disk(tmp_path, gb: int, **extra) -> dict[str, str]:
    return {"FAKE_DOCKER_HOST": "unix:///var/run/docker.sock", "FAKE_DOCKER_ROOT": str(tmp_path),
            "OTODOCK_MIN_FREE_GB": str(gb), **extra}


def _no_room(said: str, tmp_path) -> bool:
    return re.search(
        rf"Only \d+ GB is free where Docker keeps its images \({re.escape(str(tmp_path))}\)\. The update needs about "
        rf"{NEED} GB\. Remove images you no longer use, then run this again\. docker image ls lists them\. To skip "
        r"this check, set OTODOCK_MIN_FREE_GB=0\.", said) is not None


def test_too_little_free_disk_stops_before_the_pull(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **_disk(tmp_path, NEED))
    _untouched(r, inst, before, tmp_path)
    assert _no_room(_said(r), tmp_path)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", **_disk(tmp_path, NEED))
    assert r.returncode == 0, r.stderr
    assert _no_room(_said(r), tmp_path) and "(the real run stops here)" in _said(r)
    assert _tree(inst) == before


def test_images_already_here_need_no_free_disk(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    images = "ghcr.io/otodock/otodock-proxy:2.1.0 postgres:17-alpine"
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **_disk(tmp_path, NEED, FAKE_IMAGES=images,
                                                               FAKE_LOCAL_IMAGES=images))
    assert r.returncode == 0, r.stderr
    assert "done: this install runs 2.1.0" in r.stdout and not _no_room(_said(r), tmp_path)
    # One image of the target missing: the disk is judged.
    (tmp_path / "two").mkdir()
    inst = _install(tmp_path / "two", ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **_disk(tmp_path, NEED, FAKE_IMAGES=images,
                                                               FAKE_LOCAL_IMAGES="postgres:17-alpine"))
    assert r.returncode == 1 and _no_room(_said(r), tmp_path)


def test_the_setting_zero_skips_the_disk_check(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", **_disk(tmp_path, NEED))
    assert _no_room(_said(r), tmp_path)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **_disk(tmp_path, 0))
    assert r.returncode == 0, r.stderr
    assert "done: this install runs 2.1.0" in r.stdout and "GB is free" not in _said(r)


# ── row 29: the database copied after the wait, new work held meanwhile ─────

def test_the_dump_is_taken_after_the_wait_for_open_work(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY, COLLABORA))
    assert r.returncode == 0, r.stderr
    assert _order(tmp_path) == ["pull", "drain", "dump", "stop", "up", "resume"]
    (snap,) = _snapshots(inst)
    (dump,) = snap.glob("otodock-otodock-*.sql.gz")
    manifest = dict(line.split("=", 1) for line in (snap / "manifest").read_text().splitlines())
    assert manifest["db"] == dump.name and manifest["otodock_version"] == "2.0.0"
    assert "credential_keys_floor" not in manifest
    assert (snap / ".env").read_text() == ON_2_0
    said = _words(r.stdout)
    assert said.index("Nothing is working. New work is held") < said.index("backing up the database")


def test_a_long_dump_keeps_new_work_held(tmp_path, fakebin, raw):
    """The server lets a hold lapse when nobody asks for it again: while the
    copy runs, the hold is asked for again, and the asking ends with it."""
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_DUMP_S="2", OTODOCK_UPGRADE_TEST_HOLD_RENEW_S="0.3")
    assert r.returncode == 0, r.stderr
    assert _order(tmp_path) == ["pull", "drain", "dump", "renew", "up", "resume"]
    renewals = [a for a in _admin(tmp_path) if "--quiet" in a]
    assert len(renewals) >= 2
    assert set(map(tuple, renewals)) == {("exec", "proxy-t2", *ADMIN_CLI, "drain", "--bound", "600", "--quiet")}
    time.sleep(1)
    assert len([a for a in _admin(tmp_path) if "--quiet" in a]) == len(renewals)


def test_a_failed_dump_after_the_wait_gives_the_running_install_back(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_PG_DUMP_RC="1", FAKE_DUMP_S="1",
             OTODOCK_UPGRADE_TEST_HOLD_RENEW_S="0.3")
    assert r.returncode != 0
    assert _order(tmp_path)[:3] == ["pull", "drain", "dump"] and _order(tmp_path)[-1] == "resume"
    assert not _did(tmp_path, "stop") and not _did(tmp_path, "up")
    assert _tree(inst) == before
    assert "back as they were" in _said(r) and "nothing was migrated" in _said(r)
    (snap,) = _snapshots(inst)
    assert not list(snap.glob("*.sql.gz*")) and not (snap / "manifest").exists()


# ── row 26: every service judged before "done" ───────────────────────────────

def _after_up(*containers) -> dict[str, str]:
    return {"FAKE_CONTAINERS_AFTER_UP": json.dumps([PG, NEW_PROXY, *containers])}


def test_a_service_that_does_not_start_is_named_and_the_update_is_not_done(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", OTODOCK_UPGRADE_WAIT_S="0",
             **_after_up(dict(PHONE, status="restarting")))
    assert r.returncode != 0
    assert ("The update started 2.1.0, but these services are not running: otodock-phone. To see why, run: "
            "docker compose logs otodock-phone. Fix the cause and run the update again.") in _said(r)
    assert "done:" not in r.stdout and "may already be migrated" in _said(r)
    # Unhealthy and stopped are failures too, each service named.
    unhealthy = dict(COMPUTE, health="unhealthy")
    stopped = dict(COLLABORA, running=False)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **_after_up(unhealthy, stopped))
    assert r.returncode != 0
    assert ("these services are not running: collabora, otodock-compute. To see why, run: "
            "docker compose logs collabora otodock-compute.") in _said(r)


def test_a_service_that_restarts_is_judged_when_the_wait_ends(tmp_path, fakebin, raw):
    """A service may restart once while it starts: it is waited for, as one
    still starting is, and named only when the wait ends with it restarting."""
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", OTODOCK_UPGRADE_WAIT_S="10",
             **_after_up(dict(PHONE, status="restarting")))
    assert r.returncode != 0 and "these services are not running: otodock-phone." in _said(r)
    said = r.stdout + r.stderr
    waited = said.index("waiting for every service of the stack to start")
    slept = (tmp_path / "sleep.log").read_text().split() if (tmp_path / "sleep.log").exists() else []
    assert slept.count("5") >= 2 and said.index("these services are not running") > waited


def test_a_service_that_keeps_restarting_through_the_wait_is_not_done(tmp_path, fakebin, raw):
    """A service with no health check that restarts over and over looks
    running between two restarts: it counts only once two looks in a row find
    it running."""
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", OTODOCK_UPGRADE_WAIT_S="10",
             **_after_up(dict(PHONE, status=["restarting", "running"])))
    assert r.returncode != 0 and "done:" not in r.stdout
    assert "these services are not running: otodock-phone." in _said(r)
    # Restarting once, then running on two looks: done.
    (tmp_path / "again").mkdir()
    inst = _install(tmp_path / "again", ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", OTODOCK_UPGRADE_WAIT_S="30",
             **_after_up(dict(PHONE, id="phone-once", status=["restarting", "running", "running", "running"])))
    assert r.returncode == 0, r.stderr


def test_a_service_still_in_its_start_period_is_a_warning(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", OTODOCK_UPGRADE_WAIT_S="0",
             **_after_up(dict(COMPUTE, health="starting")))
    assert r.returncode == 0, r.stderr
    assert ("otodock-compute is still starting. Chats and tasks wait until it is ready. To watch it, run: "
            "docker compose ps") in _said(r)
    assert "done: this install runs 2.1.0" in r.stdout


def test_a_container_started_on_demand_is_not_judged(tmp_path, fakebin, raw):
    """A one-shot the server waits for, and the render browser, stopped: Docker
    does not keep them running, so their state says nothing of the update."""
    render = {"id": "render-1", "running": False, "restart": "no",
              "labels": {"com.docker.compose.project": "otodock", "com.docker.compose.service": "render-browser"}}
    db_init = {"id": "dbinit-1", "running": False, "restart": "no",
               "labels": {"com.docker.compose.project": "otodock", "com.docker.compose.service": "otodock-db-init"}}
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **_after_up(render, db_init))
    assert r.returncode == 0, r.stderr
    assert "not running" not in _said(r) and "done: this install runs 2.1.0" in r.stdout
    # Kept running by Docker, the same stopped container is judged.
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **_after_up(dict(render, restart="unless-stopped"), db_init))
    assert r.returncode != 0 and "these services are not running: render-browser." in _said(r)


# ── change 1: the script's own lines of .env, on the file as it is ──────────

def test_a_line_added_to_env_during_the_update_is_kept_when_the_update_stops_before_the_swap(
        tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    ino = (inst / ".env").stat().st_ino
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_PULL_RC="1", **_edit("pull", KEY_LINE))
    assert r.returncode != 0 and "back as they were" in _said(r)
    assert (inst / ".env").read_text() == ON_2_0 + KEY_LINE
    assert (inst / ".env").stat().st_ino == ino
    assert (inst / "docker-compose.yml").read_text().startswith("services:")


def test_a_line_added_to_env_is_kept_when_the_old_release_is_put_back(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    waiting = dict(NEVER_PROXY, name="0123456789ab_otodock-otodock-proxy-1")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1",
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, PROXY, waiting]), **_edit("up", KEY_LINE))
    assert r.returncode == 1, r.stderr
    assert "this install is back on 2.0.0" in _said(r)
    assert (inst / ".env").read_text() == ON_2_0 + KEY_LINE


def test_the_update_sets_back_only_the_lines_it_set(tmp_path, fakebin, raw):
    """Forward the run sets all three of its lines; when it stops before the
    swap each goes back as the copy held it (the scheme line, which the copy
    did not have, leaves), and a line the server rewrote meanwhile stays."""
    (raw / "v2.1.0" / "docker-compose.yml").write_text("# reads COLLABORA_SSL_TERMINATION\n")
    original = (SECRET_ENV + "#OTODOCK_VERSION=1.9.1\n" + PHONE_LINE + "DASHBOARD_PUBLIC_URL=https://otodock.example.com\n"
                + "OTODOCK_VERSION=2.0.0\n")
    inst = _install(tmp_path, original, override="services: {}\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_PULL_RC="1",
             **_edit("pull", KEY_LINE, {"JWT_SECRET=placeholder-jwt": "JWT_SECRET=written-by-the-server"}))
    assert r.returncode != 0
    said = _words(r.stdout)
    assert "COMPOSE_FILE=docker-compose.yml:docker-compose.phone.yml:docker-compose.override.yml" in said
    assert "setting COLLABORA_SSL_TERMINATION=true" in said
    assert (inst / ".env").read_text() == original.replace("placeholder-jwt", "written-by-the-server") + KEY_LINE


def test_the_update_waits_for_the_settings_files_lock(tmp_path, fakebin, raw):
    """The server writes .env under flock on the file: the update reads and
    writes .env only under that lock, and waits for it. A host with no flock
    goes on without it."""
    inst = _install(tmp_path, ON_2_0)
    before = _tree(inst)
    with open(inst / ".env") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        proc = subprocess.Popen(["bash", str(SCRIPTS / "upgrade.sh"), "--to", "2.1.0"], cwd=inst,
                                env=_env(tmp_path, fakebin), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 60
            while not _snapshots(inst):
                assert proc.poll() is None and time.monotonic() < deadline, "the update never reached its copies"
                time.sleep(0.05)
            time.sleep(1.5)
            assert proc.poll() is None, "the update did not wait for the lock"
            assert _tree(inst) == before and not _did(tmp_path, "pull")
        finally:
            fcntl.flock(held, fcntl.LOCK_UN)
            out, err = proc.communicate(timeout=120)
    assert proc.returncode == 0, err
    assert "OTODOCK_VERSION=2.1.0" in (inst / ".env").read_text().splitlines()
    # No flock on the host: the lock another program holds is not waited for.
    (fakebin / "flock").write_text('#!/bin/sh\necho "flock: command not found" >&2\nexit 127\n')
    (fakebin / "flock").chmod(0o755)
    (tmp_path / "two").mkdir()
    inst = _install(tmp_path / "two", ON_2_0)
    with open(inst / ".env") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert "OTODOCK_VERSION=2.1.0" in (inst / ".env").read_text().splitlines()


# ── change 4: the settings file as the new release left it ──────────────────

def _after_update(snap: Path) -> Path:
    kept = snap / ".env.after-update"
    assert stat.S_IMODE(kept.stat().st_mode) == 0o600
    return kept


def test_the_updates_folder_holds_the_settings_file_as_the_new_release_left_it(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **_edit("up", KEY_LINE))
    assert r.returncode == 0, r.stderr
    (snap,) = _snapshots(inst)
    assert _after_update(snap).read_text() == (inst / ".env").read_text()
    assert KEY_LINE in _after_update(snap).read_text() and KEY_LINE not in (snap / ".env").read_text()
    assert f"The settings file as 2.1.0 left it is kept as ./backups/{snap.name}/.env.after-update." in _words(r.stdout)


def test_a_stop_after_the_start_leaves_that_copy_too(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **UP_FAILS, **_edit("up", KEY_LINE))
    assert r.returncode != 0 and "may already be migrated" in _said(r)
    (snap,) = _snapshots(inst)
    assert _after_update(snap).read_text() == (inst / ".env").read_text()
    assert KEY_LINE in _after_update(snap).read_text()
    assert f"The settings file as 2.1.0 left it is kept as ./backups/{snap.name}/.env.after-update." in _said(r)


# ── the way back keeps .env ──────────────────────────────────────────────────

def test_the_way_back_keeps_the_env_file_and_names_its_version_line(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **UP_FAILS)
    assert r.returncode != 0
    (snap,) = _snapshots(inst)
    folder = f"./backups/{snap.name}"
    assert (f"To go back to 2.0.0: 1. Copy docker-compose.yml and docker-compose.phone.yml from {folder} into this "
            "folder. 2. In .env, set OTODOCK_VERSION=2.0.0. Leave the rest of .env as it is. Do not copy the old "
            ".env back. 3. Run: docker compose stop otodock-proxy otodock-compute file-tools 4. Download the "
            "restore script, then run it: curl -fsSLO https://raw.githubusercontent.com/OtoDock/oto-dock/v2.1.0/"
            f"scripts/restore.sh bash restore.sh {folder} 5. Run: docker compose up -d Going back puts the database "
            "back as it was when the update "
            "started. What people did in OtoDock since then is lost. Files that agents wrote since then stay. An "
            "engine or account that signed in again since may ask to sign in again.") in _said(r)
    assert "put back the files from" not in _said(r)


# ── 2.0.0's own script ───────────────────────────────────────────────────────

def test_the_update_script_of_2_0_0_takes_an_install_to_this_release(tmp_path, fakebin, candidate):
    """The script already in a 2.0.0 install's folder, with --compose-dir on
    this tree's compose files: the stand-ins still answer what it asks."""
    assert hashlib.sha256(FIXTURE_2_0_0.read_bytes()).hexdigest() == FIXTURE_2_0_0_SHA256
    inst = _install(tmp_path, ON_2_0)
    r = subprocess.run(["bash", str(FIXTURE_2_0_0), "--to", "2.1.0-rc1", "--compose-dir", str(candidate)],
                       cwd=inst, env=_env(tmp_path, fakebin, (PG, PROXY, COMPUTE),
                                          # This release's image holds no compare script of 2.0.0's.
                                          FAKE_NO_COMPARE="ghcr.io/otodock/otodock-proxy:2.1.0-rc1"),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "done: this install runs 2.1.0-rc1 (was 2.0.0)" in r.stdout
    for name in ("docker-compose.yml", "docker-compose.phone.yml"):
        assert (inst / name).read_bytes() == (candidate / name).read_bytes()
    assert "OTODOCK_VERSION=2.1.0-rc1" in (inst / ".env").read_text().splitlines()
    assert _admin(tmp_path)[0] == ["exec", "proxy-t2", *ADMIN_CLI, "drain", "--bound", "600"]
    assert any("pg_dump" in a for a in _calls(tmp_path))

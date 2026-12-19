"""scripts/upgrade.sh, run against a fake ``docker``, ``curl``, ``ip`` and
``sleep`` on PATH, with a refusing fake of every command that acts on the host.

The upgrade checks the target release's compose files against the install's
own .env before it changes anything, writes no line of .env but
OTODOCK_VERSION and (when needed) COMPOSE_FILE and COLLABORA_SSL_TERMINATION,
stops Collabora before up, builds COMPOSE_FILE base first
without duplicating a file on a re-run, and has three failure regimes: before
``docker compose up`` it puts the files back; an ``up`` that fails before
anything of the new release ran puts the files back and starts the old
release again; once something ran it leaves the new files and points at the
dump. The ``config`` checks run through the real Compose
loader where one is installed (it needs no daemon), so the refusal of a
hostname in OTO_AUDIOSOCKET_PUBLIC_HOST is the loader's own. install.sh lists
an override after the base file on the COMPOSE_FILE line it writes. The
running server waits for its open work between the pull and the swap.
tests/deploy/test_upgrade_order.py holds the update's order and its own
lines of .env.
"""
from __future__ import annotations

import gzip
import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

from tests.deploy.conftest import (
    ADMIN_CLI,
    COLLABORA,
    COMPUTE,
    EVIL_PG,
    NEVER,
    NEVER_PROXY,
    NEW_PROXY,
    PG,
    PHONE,
    PHONE_LINE,
    PROXY,
    REAL_DOCKER,
    REPO,
    SCRIPTS,
    SECRET_ENV,
    _admin,
    _calls,
    _changes,
    _compose_subcommands,
    _did,
    _env,
    _install,
    _order,
    _plain_env,
    _run,
    _said,
    _snapshots,
    _tree,
    _words,
    needs_compose,
)
from tests.deploy.fake_docker import host_commands_named

# ── the check against the real .env (the compose loader's own contract) ──────

@needs_compose
def test_the_compose_pair_accepts_a_sample_env_and_refuses_a_hostname(tmp_path):
    def check(extra: str):
        env_file = tmp_path / "sample.env"
        env_file.write_text("POSTGRES_PASSWORD=sample-pw\n" + extra)
        return subprocess.run(
            [REAL_DOCKER, "compose", "--project-directory", str(tmp_path), "--env-file", str(env_file),
             "-f", str(REPO / "docker-compose.yml"), "-f", str(REPO / "docker-compose.phone.yml"),
             "config", "-q"],
            capture_output=True, text=True, timeout=60, env=_plain_env(),
        )
    assert check("").returncode == 0
    assert check("OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n").returncode == 0
    refused = check("OTO_AUDIOSOCKET_PUBLIC_HOST=pbx.example.lan\n")
    assert refused.returncode != 0
    assert "pbx.example.lan" in refused.stderr
    # OTO_PHONE_BIND takes the publish over, so the hostname stays a dial target only.
    assert check("OTO_AUDIOSOCKET_PUBLIC_HOST=pbx.example.lan\nOTO_PHONE_BIND=192.168.1.10\n").returncode == 0


@needs_compose
def test_a_hostname_stops_the_upgrade_before_anything_changes(tmp_path, fakebin, candidate):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "OTO_AUDIOSOCKET_PUBLIC_HOST=pbx.example.lan\n")
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate), real_config=True)
    assert r.returncode != 0
    assert "OTO_PHONE_BIND" in r.stderr
    assert "Nothing was changed: the running stack was not touched." in r.stderr
    assert _tree(inst) == before
    assert _snapshots(inst) == []
    assert not any(a[:1] == ["exec"] for a in _changes(tmp_path))
    assert not _did(tmp_path, "pull") and not _did(tmp_path, "up")


@needs_compose
def test_the_real_pair_upgrades_a_phone_install(tmp_path, fakebin, candidate):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate),
             real_config=True, FAKE_LOCAL_IMAGES="unused")
    # the candidate's images are not local here: the run stops before up and puts the files back
    assert r.returncode != 0, r.stdout
    assert "neither on the registry nor on this host" in r.stderr
    assert (inst / ".env").read_text() == SECRET_ENV + PHONE_LINE + "OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n"
    assert not _did(tmp_path, "up")
    images = subprocess.run(
        [REAL_DOCKER, "compose", "--env-file", str(inst / ".env"), "-f", str(candidate / "docker-compose.yml"),
         "-f", str(candidate / "docker-compose.phone.yml"), "config", "--images"],
        capture_output=True, text=True, timeout=60, cwd=inst, env=_plain_env(OTODOCK_VERSION="2.1.0"),
    ).stdout.split()
    assert "ghcr.io/otodock/otodock-proxy:2.1.0" in images
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate),
             real_config=True, FAKE_LOCAL_IMAGES=" ".join(images))
    assert r.returncode == 0, r.stderr
    assert (inst / "docker-compose.yml").read_bytes() == (candidate / "docker-compose.yml").read_bytes()
    assert (inst / "docker-compose.phone.yml").read_bytes() == (candidate / "docker-compose.phone.yml").read_bytes()
    assert _did(tmp_path, "--ignore-pull-failures")
    assert ["compose", "up", "-d", "--remove-orphans"] in _calls(tmp_path)


# ── arguments ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("args, message", [
    (["--to", "1.7"], "not a release version"),
    (["--to", "latest"], "not a release version"),
    (["--to", "2.1.0;rm -rf /"], "not a release version"),
    (["--compose-dir", "/nowhere"], "needs --to"),
    (["--to", "2.1.0-rc1"], "--compose-dir"),
    (["--to", "2.1.0", "--compose-dir", "/nowhere"], "has no docker-compose.yml"),
])
def test_bad_arguments_are_refused_before_any_docker_call(tmp_path, fakebin, raw, args, message):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, *args)
    assert r.returncode != 0
    assert message in r.stderr
    assert _calls(tmp_path) == []
    assert _tree(inst) == before


def test_usage(tmp_path, fakebin):
    inst = _install(tmp_path, SECRET_ENV)
    r = _run(inst, tmp_path, fakebin, "--bogus")
    assert r.returncode == 2
    assert "usage:" in r.stderr
    r = _run(inst, tmp_path, fakebin, "--help")
    assert r.returncode == 0
    assert "--dry-run" in r.stdout


def test_not_an_install_dir_or_a_source_checkout(tmp_path, fakebin, raw):
    empty = tmp_path / "empty"
    empty.mkdir()
    r = _run(empty, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode != 0 and "no OtoDock install here" in r.stderr
    inst = _install(tmp_path, SECRET_ENV)
    (inst / "docker-compose.build.yml").write_text("services: {}\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode != 0 and "source checkout" in r.stderr


def test_the_latest_release_comes_from_the_releases_redirect(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--dry-run",
             FAKE_LATEST_URL="https://github.com/OtoDock/oto-dock/releases/tag/v2.1.0")
    assert r.returncode == 0, r.stderr
    assert "upgrading from 2.0.0 to 2.1.0" in r.stdout
    urls = (tmp_path / "curl.log").read_text().splitlines()
    assert "https://raw.githubusercontent.com/OtoDock/oto-dock/v2.1.0/docker-compose.yml" in urls


def test_a_downgrade_is_refused(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + "OTODOCK_VERSION=2.1.0\n")
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.0.0")
    assert r.returncode != 0
    assert "refusing to move it back" in r.stderr
    assert _tree(inst) == before


def test_dry_run_changes_nothing(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE, override="services: {}\n")
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "v2.1.0", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "set OTODOCK_VERSION=2.1.0 in .env" in r.stdout
    assert ("set COMPOSE_FILE=docker-compose.yml:docker-compose.phone.yml:docker-compose.override.yml"
            in r.stdout)
    assert "ADMISSION_QUEUE_WAIT_S" in r.stdout
    assert _tree(inst) == before
    assert not (inst / "backups").exists()
    assert not any(a[:1] == ["exec"] for a in _changes(tmp_path))
    assert not _did(tmp_path, "pull") and not _did(tmp_path, "up")


# ── .env: the version line, nothing else ─────────────────────────────────────

@pytest.mark.parametrize("version_line", [
    "OTODOCK_VERSION=2.0.0\n",
    "#OTODOCK_VERSION=2.0.0\n",
    "  # OTODOCK_VERSION=\n",
    "",
])
def test_env_gets_the_version_line_and_nothing_else(tmp_path, fakebin, raw, version_line):
    original = SECRET_ENV + version_line + PHONE_LINE + "#DASHBOARD_PUBLIC_URL=http://your-server:8400\n"
    inst = _install(tmp_path, original)
    ino = (inst / ".env").stat().st_ino
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    after = (inst / ".env").read_text().splitlines()
    before = original.splitlines()
    assert after.count("OTODOCK_VERSION=2.1.0") == 1
    if version_line:
        i = before.index(version_line.rstrip("\n"))
        assert after[i] == "OTODOCK_VERSION=2.1.0"
        assert after[:i] + after[i + 1:] == before[:i] + before[i + 1:]
    else:
        assert after == before + ["OTODOCK_VERSION=2.1.0"]
    # in place (the running proxy has it mounted), still private
    assert (inst / ".env").stat().st_ino == ino
    assert stat.S_IMODE((inst / ".env").stat().st_mode) == 0o600
    # the new settings are named, never written; the active example value is not injected
    text = (inst / ".env").read_text()
    for key in ("ADMISSION_QUEUE_WAIT_S", "PROXY_BIND_IP", "OTO_PHONE_BIND"):
        assert key in r.stdout
        assert key not in text
    assert "TRUSTED_PROXY" not in r.stdout.split("does not set")[-1]  # .env carries it commented
    assert "DASHBOARD_PUBLIC_URL=http://localhost" not in text
    assert text.count("placeholder-api") == 1 and text.count("placeholder-db") == 1


def test_a_shell_variable_does_not_override_the_run(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0",
             OTODOCK_VERSION="2.0.0", COMPOSE_FILE="docker-compose.yml")
    assert r.returncode == 0, r.stderr
    assert "your shell sets OTODOCK_VERSION" in r.stderr
    assert "OTODOCK_VERSION=2.1.0" in (inst / ".env").read_text().splitlines()


# ── COMPOSE_FILE: base first, an override once, the phone choice kept ────────

def _compose_file_lines(inst: Path) -> list[str]:
    return [line for line in (inst / ".env").read_text().splitlines() if line.startswith("COMPOSE_FILE=")]


def test_an_override_is_added_after_the_base_once(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE, override="services: {}\n")
    want = ["COMPOSE_FILE=docker-compose.yml:docker-compose.phone.yml:docker-compose.override.yml"]
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert _compose_file_lines(inst) == want
    first = (inst / ".env").read_bytes()
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")  # a re-run changes nothing
    assert r.returncode == 0, r.stderr
    assert _compose_file_lines(inst) == want
    assert (inst / ".env").read_bytes() == first
    # the check ran on the files the stack loads: the new pair, then the override
    check = next(a for a in _calls(tmp_path) if a[:1] == ["compose"] and "-f" in a)
    files = [check[i + 1] for i, a in enumerate(check) if a == "-f"]
    assert [Path(f).name for f in files] == [
        "docker-compose.yml", "docker-compose.phone.yml", "docker-compose.override.yml"]
    assert files[2] == "docker-compose.override.yml"  # the operator's own, not a download


def test_no_line_and_no_phone_writes_no_line(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV, override="services: {}\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert _compose_file_lines(inst) == []  # compose loads the base and the override by itself


@pytest.mark.parametrize("override, want", [
    (None, "COMPOSE_FILE=docker-compose.yml:docker-compose.phone.yml"),
    ("services: {}\n", "COMPOSE_FILE=docker-compose.yml:docker-compose.phone.yml:docker-compose.override.yml"),
])
def test_no_line_with_a_phone_container_writes_the_full_list(tmp_path, fakebin, raw, override, want):
    inst = _install(tmp_path, SECRET_ENV, override=override)
    stopped_phone = {**PHONE, "running": False}
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY, stopped_phone),
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, PROXY, PHONE]))
    assert r.returncode == 0, r.stderr
    assert _compose_file_lines(inst) == [want]


def test_a_phone_opt_out_is_kept(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + "COMPOSE_FILE=docker-compose.yml\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY, PHONE))
    assert r.returncode == 0, r.stderr
    assert _compose_file_lines(inst) == ["COMPOSE_FILE=docker-compose.yml"]


def test_a_line_without_the_base_gets_it_first(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + 'COMPOSE_FILE="./docker-compose.phone.yml"\n')
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert _compose_file_lines(inst) == ["COMPOSE_FILE=docker-compose.yml:./docker-compose.phone.yml"]


# ── the backup, and the two failure regimes ──────────────────────────────────

def test_the_dump_and_the_copies_are_private(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    original = (inst / ".env").read_bytes()
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(EVIL_PG, PG, PROXY))
    assert r.returncode == 0, r.stderr
    (snap,) = _snapshots(inst)
    assert stat.S_IMODE(snap.stat().st_mode) == 0o700
    assert (snap / ".env").read_bytes() == original
    assert stat.S_IMODE((snap / ".env").stat().st_mode) == 0o600
    (dump,) = snap.glob("otodock-otodock-*.sql.gz")
    assert gzip.decompress(dump.read_bytes()) == b"-- dump of pg-t2\n"
    dumps = [a for a in _changes(tmp_path) if a[:1] == ["exec"] and "pg_dump" in a]
    assert dumps == [["exec", "pg-t2", "pg_dump", "-U", "otodock", "--clean", "--if-exists", "otodock"]]
    assert (inst / "docker-compose.yml").read_text() == "# the 2.1.0 base file\n"
    assert "done: this install runs 2.1.0 (was 2.0.0)" in r.stdout


def test_no_db_backup_takes_no_dump(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--no-db-backup", containers=(PROXY,))
    assert r.returncode == 0, r.stderr
    assert not any("pg_dump" in a or "psql" in a for a in _calls(tmp_path))
    (snap,) = _snapshots(inst)
    assert list(snap.glob("*.sql.gz")) == []


def test_no_running_postgres_stops_before_anything_changes(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(EVIL_PG, PROXY))
    assert r.returncode != 0
    # Another project's container named for the database is never taken for it.
    assert ("no container of the project otodock is OtoDock's database. These projects have an otodock-postgres "
            "service: otodock-x-mcp-otodock-postgres.") in _said(r)
    assert _tree(inst) == before
    assert _snapshots(inst) == []
    assert not any(a[:1] == ["exec"] for a in _changes(tmp_path))


@pytest.mark.parametrize("failure", [{"FAKE_PULL_RC": "1"}, {"FAKE_BARE_CONFIG_RC": "1"}])
def test_a_failure_before_up_puts_the_files_back(tmp_path, fakebin, raw, failure):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE, phone_file=False)
    before = _tree(inst)
    ino = (inst / ".env").stat().st_ino
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **failure)
    assert r.returncode != 0
    assert _tree(inst) == before
    assert not (inst / "docker-compose.phone.yml").exists()  # this run created it
    assert (inst / ".env").stat().st_ino == ino
    assert not _did(tmp_path, "up")
    assert "back as they were" in _said(r)
    assert "nothing was migrated" in _said(r)
    (snap,) = _snapshots(inst)
    assert not list(snap.glob("*.sql.gz*"))  # the dump comes after the wait for open work
    assert not list(inst.glob("*.upgrade-tmp"))


def test_a_bad_download_stops_before_anything_changes(tmp_path, fakebin, raw):
    (raw / "v2.1.0" / "docker-compose.phone.yml").unlink()
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode != 0
    assert "could not download docker-compose.phone.yml" in r.stderr
    assert _tree(inst) == before
    assert _snapshots(inst) == []


@pytest.mark.parametrize("failure, message", [
    ({"FAKE_UP_RC": "1", "FAKE_STATUS": "exited", "FAKE_CONTAINERS_AFTER_UP": json.dumps([PG, NEW_PROXY])},
     "docker compose up failed"),
    ({"FAKE_HEALTH": "starting", "OTODOCK_UPGRADE_WAIT_S": "0"}, "did not report healthy within 0s"),
    # A crash loop is not waited out, however long the wait is allowed to be.
    ({"FAKE_HEALTH": "starting", "FAKE_STATUS": "restarting", "OTODOCK_UPGRADE_WAIT_S": "600"},
     "not running (state: restarting)"),
])
def test_a_failure_after_up_keeps_the_new_files_and_names_the_dump(tmp_path, fakebin, raw, failure, message):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **failure)
    assert r.returncode != 0
    assert message in _said(r)
    assert (inst / "docker-compose.yml").read_text() == "# the 2.1.0 base file\n"
    assert "OTODOCK_VERSION=2.1.0" in (inst / ".env").read_text().splitlines()
    (snap,) = _snapshots(inst)
    (dump,) = snap.glob("otodock-otodock-*.sql.gz")
    assert "may already be migrated" in _said(r)
    # The snapshot is a restore.sh run directory: the advice names it, not the dump.
    assert f"restore.sh ./backups/{snap.name}" in _said(r)
    assert dump.exists()
    assert "back as they were" not in _said(r)
    assert _compose_subcommands(tmp_path).count("up -d") == 1


def test_a_first_boot_outlasting_the_compose_wait_is_waited_out(tmp_path, fakebin, raw):
    # docker compose up gives up on otodock-proxy the moment Docker calls it
    # unhealthy; a first boot on a slow host can take longer while the proxy is
    # still starting. The script waits for it itself, then starts the services
    # that were waiting on it.
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1",
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, NEW_PROXY]))
    assert r.returncode == 0, r.stderr
    assert "still starting: waiting for it here" in _said(r)
    assert "done: this install runs 2.1.0 (was 2.0.0)" in r.stdout
    assert _compose_subcommands(tmp_path).count("up -d") == 2
    assert "may already be migrated" not in _said(r)


# ── an up that fails before anything of the new release ran is undone ─────

def test_an_up_that_fails_before_anything_ran_puts_the_old_release_back(tmp_path, fakebin, raw):
    # The shape Compose 2.36 leaves on a failed start: the old server
    # stopped and renamed <12 hex>_<name> (its start time unchanged), the new
    # one created under the name and never started. Nothing ran the new
    # release, so the old files go back and the old release starts again.
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    ino = (inst / ".env").stat().st_ino
    renamed = dict(PROXY, name="0123456789ab_otodock-otodock-proxy-1", running=False, status="exited")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1",
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, renamed, NEVER_PROXY]),
             FAKE_CONTAINERS_AFTER_UP2=json.dumps([PG, PROXY]))
    assert r.returncode == 1, r.stderr
    assert _tree(inst) == before
    assert (inst / ".env").stat().st_ino == ino
    said = _said(r)
    assert "the upgrade to 2.1.0 failed before the new server started" in said
    assert "this install is back on 2.0.0" in said and "Nothing was migrated" in said
    assert "bash upgrade.sh --to 2.1.0" in said
    assert "may already be migrated" not in said and "did not finish" not in said
    calls = _calls(tmp_path)
    assert ["rm", "proxy-new"] in calls
    assert ["rename", "proxy-t2", "otodock-otodock-proxy-1"] in calls
    assert not any(a[:1] == ["rm"] and a[-1] == "proxy-t2" for a in calls)
    assert "removing otodock-otodock-proxy-1, which the failed start created and never ran" in r.stdout
    assert "renaming 0123456789ab_otodock-otodock-proxy-1 back to otodock-otodock-proxy-1" in r.stdout
    assert _compose_subcommands(tmp_path).count("up -d") == 2
    (snap,) = _snapshots(inst)
    assert list(snap.glob("otodock-otodock-*.sql.gz"))  # the dump stays


def test_an_up_that_fails_with_the_old_server_untouched_puts_the_old_release_back(tmp_path, fakebin, raw):
    # The shape Compose 2.26 leaves: the old server still runs, the new
    # container waits under a temporary name, never started.
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    waiting = dict(NEVER_PROXY, name="0123456789ab_otodock-otodock-proxy-1")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1",
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, PROXY, waiting]))
    assert r.returncode == 1, r.stderr
    assert "this install is back on 2.0.0" in _said(r)
    calls = _calls(tmp_path)
    assert ["rm", "proxy-new"] in calls
    assert not any(a[:1] == ["rename"] for a in calls)
    assert (inst / "docker-compose.yml").read_text().startswith("services:\n  otodock-proxy:")


def test_a_rollback_that_cannot_start_the_old_release_says_what_to_do(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1", FAKE_UP_AGAIN_RC="1",
             FAKE_STATUS="exited", FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, NEVER_PROXY]))
    assert r.returncode == 1, r.stderr
    said = _said(r)
    assert "putting 2.0.0 back did not finish" in said and "the database is as it was" in said
    assert "docker ps -a --filter label=com.docker.compose.project=otodock" in said
    assert "back on 2.0.0, with the files" not in said
    assert _tree(inst) == before  # the files went back before the second up


def test_a_rollback_to_files_compose_refuses_starts_nothing(tmp_path, fakebin, raw):
    """Compose refuses the old files put back, so an up cannot start the old
    release: the rollback runs no up after the files are back."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1", FAKE_UP_AGAIN_RC="1", FAKE_REFUSED_AFTER_UP="1",
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, PROXY]))
    said = _said(r)
    assert r.returncode == 1 and "putting 2.0.0 back did not finish" in said
    assert [a for a in _calls(tmp_path) if a[:2] == ["compose", "up"]] == [_calls_up_once(tmp_path)]
    assert "still starting" not in said and "starting 2.0.0 again" not in said


def _calls_up_once(tmp_path) -> list[str]:
    (first,) = [a for a in _calls(tmp_path) if a[:2] == ["compose", "up"]][:1]
    return first


def _never_undone(r, inst) -> None:
    said = _said(r)
    assert r.returncode != 0
    assert "may already be migrated" in said and "putting 2.0.0 back" not in said
    assert (inst / "docker-compose.yml").read_text() == "# the 2.1.0 base file\n"


def test_a_failed_up_after_the_database_init_ran_is_not_undone(tmp_path, fakebin, raw):
    # The target's otodock-db-init converges the database's roles before the
    # server starts: once it ran, the old release may not run on that
    # database, so nothing is undone even though the server never started.
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    db_init = {"id": "dbinit-new", "running": False, "status": "exited",
               "labels": {"com.docker.compose.project": "otodock", "com.docker.compose.service": "otodock-db-init"}}
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1", FAKE_STATUS="exited",
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, db_init, NEVER_PROXY]))
    _never_undone(r, inst)


def test_a_server_an_earlier_run_created_and_this_one_started_is_not_undone(tmp_path, fakebin, raw):
    # An interrupted earlier run left the new server created and never
    # started; this up started that same container (its start time moved).
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    waiting = dict(PROXY, running=False, status="created", started=NEVER)
    ran = dict(PROXY, running=False, status="exited")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, waiting), FAKE_UP_RC="1",
             FAKE_STATUS="exited", FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, ran]))
    _never_undone(r, inst)


def test_a_release_raised_from_the_database_is_not_undone(tmp_path, fakebin, raw):
    # .env names an older release than the one that last migrated the
    # database: the copied files would run that older release on it.
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_DB_VERSION="2.0.5", FAKE_UP_RC="1",
             FAKE_STATUS="exited", FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, NEVER_PROXY]))
    assert "last migrated by 2.0.5" in r.stdout
    assert "putting 2.0.5 back" not in _said(r)
    assert "may already be migrated" in _said(r)


def test_an_unknown_server_state_is_never_rolled_back(tmp_path, fakebin, raw):
    # A container that cannot be read counts as one that ran: the files
    # stay, and the advice is the restore.
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    ghost = dict(NEVER_PROXY, id="proxy-ghost", unreadable=True)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1", FAKE_STATUS="exited",
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, ghost]))
    _never_undone(r, inst)


def test_a_named_project_is_the_one_every_lookup_and_compose_call_takes(tmp_path, fakebin, raw):
    def mine(c):
        return dict(c, labels={**c["labels"], "com.docker.compose.project": "otodock-b"})
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    # Another install on this daemon (the project otodock) is never read.
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY),
             OTODOCK_COMPOSE_PROJECT="otodock-b")
    assert r.returncode != 0
    assert "no container of the project otodock-b is OtoDock's database" in _said(r)
    assert not any(a[:1] == ["exec"] for a in _changes(tmp_path))
    (tmp_path / "docker.log").unlink()
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(mine(PG), mine(PROXY)),
             OTODOCK_COMPOSE_PROJECT="otodock-b", FAKE_ENV_LOG=str(tmp_path / "env.log"))
    assert r.returncode == 0, r.stderr
    filters = [a[i + 1] for a in _calls(tmp_path) if a[:1] == ["ps"]
               for i, x in enumerate(a) if x == "--filter" and a[i + 1].startswith("label=com.docker.compose.project=")]
    assert filters and set(filters) == {"label=com.docker.compose.project=otodock-b"}
    assert set((tmp_path / "env.log").read_text().split()) == {"otodock-b"}
    # Unset, the project is the one compose resolves (otodock here), and
    # every compose call is told so.
    (tmp_path / "env.log").unlink()
    inst2 = tmp_path / "second"
    shutil.copytree(inst, inst2, ignore=shutil.ignore_patterns("backups"))
    r = _run(inst2, tmp_path, fakebin, "--to", "2.1.0", FAKE_ENV_LOG=str(tmp_path / "env.log"))
    assert r.returncode == 0, r.stderr
    assert set((tmp_path / "env.log").read_text().split()) == {"otodock"}
    (snap,) = _snapshots(inst)
    assert "project=otodock-b" in (snap / "manifest").read_text().splitlines()


# ── the project when docker compose refuses the folder's files ───────────────

# The fix the update's own refusal asks for: an override that names
# otodock-compute, under an installed release whose compose file has no such
# service. Compose then refuses the folder until the update ran.
NO_PARSE = {"FAKE_PARSE_RC": "1"}
REFUSED_FOLDER = ("docker compose does not accept this folder's files, and the containers started from this folder "
                  "name no single project.")
RUN_AGAIN_NAMED = "Run again with OTODOCK_COMPOSE_PROJECT=<the project of this install>."


def _of(c: dict, project: str, folder, **more) -> dict:
    """``c`` as a container docker compose started from ``folder`` in ``project``."""
    return dict(c, id=f"{c['id']}-{project}", **more,
                labels={**c["labels"], "com.docker.compose.project": project,
                        "com.docker.compose.project.working_dir": str(folder)})


def _projects_used(tmp_path) -> set[str]:
    """The project every label lookup named, and the one every compose pull, stop and up ran under."""
    named = {a[i + 1].rpartition("=")[2] for a in _calls(tmp_path) if a[:1] == ["ps"] for i, x in enumerate(a)
             if x == "--filter" and a[i + 1].startswith("label=com.docker.compose.project=")}
    return named | set((tmp_path / "env.log").read_text().split())


@pytest.mark.parametrize("project", ["otodock", "acme"])
def test_a_folder_compose_refuses_takes_the_project_of_its_own_containers(tmp_path, fakebin, raw, project):
    """Under the name ``otodock``, a guess, a second stack would start beside
    the running one on the same named volumes, a second Postgres on the live
    data folder among them. The project is read from the containers this
    folder started, another install on the same daemon is never taken, and
    --no-db-backup changes nothing of it."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    mine = [_of(c, project, inst) for c in (PG, PROXY, PHONE)]
    theirs = [_of(c, "other", tmp_path / "elsewhere") for c in (PG, PROXY)]
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--no-db-backup", containers=(*theirs, *mine), **NO_PARSE,
             FAKE_ENV_LOG=str(tmp_path / "env.log"))
    assert r.returncode == 0, r.stderr
    assert _did(tmp_path, "up") and _projects_used(tmp_path) == {project}
    # With the dump: this project's database, never the other install's.
    (tmp_path / "docker.log").unlink()
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(*theirs, *mine), **NO_PARSE,
             FAKE_ENV_LOG=str(tmp_path / "env.log"))
    assert r.returncode == 0, r.stderr
    dumps = [a for a in _calls(tmp_path) if a[:1] == ["exec"] and "pg_dump" in a]
    assert [a[1] for a in dumps] == [f"pg-t2-{project}"]
    (snap,) = [s for s in _snapshots(inst) if (s / "manifest").is_file()]
    assert f"project={project}" in (snap / "manifest").read_text().splitlines()


@pytest.mark.parametrize("containers", ["none", "another-folder", "two-projects"])
def test_a_folder_compose_refuses_with_no_single_project_stops_the_update(tmp_path, fakebin, raw, containers):
    """No container of this folder says the project (the stack was removed,
    the folder was moved), or two projects were started from it: the update
    stops before it reads or changes anything, and never guesses a name."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    found = {"none": [],
             "another-folder": [_of(c, "acme", tmp_path / "elsewhere") for c in (PG, PROXY)],
             "two-projects": [_of(PG, "acme", inst), _of(PROXY, "acme", inst), _of(PROXY, "old", inst)]}[containers]
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--no-db-backup", containers=found, **NO_PARSE)
    assert r.returncode == 1
    # The refusal names the projects that hold a database, and never says which one to take.
    dbs = "" if containers == "none" else " These projects have an otodock-postgres service: acme."
    assert f"{REFUSED_FOLDER}{dbs} {RUN_AGAIN_NAMED}" in _said(r)
    assert "unless you changed it" not in _said(r)
    assert _tree(inst) == before and _snapshots(inst) == []
    assert not [a for a in _calls(tmp_path) if a[:1] in (["compose"], ["exec"], ["run"]) and a[:2] != ["compose", "version"]
                and a != ["compose", "config"]]
    # Named by the person, the project is taken as said.
    started = json.dumps([_of(PG, "acme", inst), _of(PROXY, "acme", inst)])
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--no-db-backup", containers=found, **NO_PARSE,
             OTODOCK_COMPOSE_PROJECT="acme", FAKE_ENV_LOG=str(tmp_path / "env.log"),
             FAKE_CONTAINERS_AFTER_UP=started)
    assert r.returncode == 0, r.stderr
    assert _projects_used(tmp_path) == {"acme"}


HOLDS_NO_DATABASE = ("no container of the project otodock is OtoDock's database. These projects have an "
                     "otodock-postgres service: acme. Run again with OTODOCK_COMPOSE_PROJECT=<the project of this "
                     "install>. If none is, start this install's stack first.")


@pytest.mark.parametrize("how", ["typed", "typed-folder-refused", "resolved-by-compose"])
def test_a_project_that_holds_no_database_stops_the_update(tmp_path, fakebin, raw, how):
    """The folder was moved or its containers removed, and the project is a
    name no container carries: typed after the refusal's hint, or the one
    compose makes of a new folder's name. Another project's database runs
    on this daemon. With --no-db-backup nothing else stopped the update
    before `up`, so a second stack would start beside the one that runs, on
    the same named volumes. The update refuses before it reads or changes
    anything and names the projects that hold a database."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    theirs = [_of(c, "acme", tmp_path / "elsewhere") for c in (PG, PROXY)]
    env = {"typed": {"OTODOCK_COMPOSE_PROJECT": "otodock"},
           "typed-folder-refused": {"OTODOCK_COMPOSE_PROJECT": "otodock", **NO_PARSE},
           "resolved-by-compose": {}}[how]
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--no-db-backup", containers=theirs, **env)
    assert r.returncode == 1
    assert HOLDS_NO_DATABASE in _said(r)
    assert not _did(tmp_path, "up") and not _did(tmp_path, "pull")
    assert _tree(inst) == before and _snapshots(inst) == []
    # A daemon with no OtoDock database at all checks nothing: the name is taken as before.
    (tmp_path / "docker.log").unlink()
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--no-db-backup", containers=(PROXY,), **env)
    assert HOLDS_NO_DATABASE not in _said(r)


def test_a_folder_compose_refuses_is_found_through_a_link_and_with_its_containers_stopped(tmp_path, fakebin, raw):
    """Compose records the folder as the shell named it or as the disk does:
    both are tried. Stopped containers still say their project. With the
    stack stopped the dump has no database to read, and the script names a
    start that works while compose refuses the folder."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    link = tmp_path / "link"
    link.symlink_to(inst)
    for recorded in (link, inst):
        (tmp_path / "docker.log").unlink(missing_ok=True)
        (tmp_path / "env.log").unlink(missing_ok=True)
        mine = [_of(c, "acme", recorded) for c in (PG, PROXY)]
        r = subprocess.run(["bash", str(SCRIPTS / "upgrade.sh"), "--to", "2.1.0", "--no-db-backup"], cwd=link,
                           env=_env(tmp_path, fakebin, mine, PWD=str(link), **NO_PARSE,
                                    FAKE_ENV_LOG=str(tmp_path / "env.log")),
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        assert r.returncode == 0, r.stderr
        assert _projects_used(tmp_path) == {"acme"}
    (tmp_path / "docker.log").unlink()
    stopped = [_of(c, "acme", inst, running=False) for c in (PG, PROXY)]
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=stopped, **NO_PARSE)
    assert r.returncode == 1
    assert ("no running otodock-postgres container found: start the database (docker start pg-t2-acme) and re-run, "
            "or pass --no-db-backup when you have a fresh backup of your own.") in _said(r)
    assert "docker compose up -d" not in _said(r)
    assert not _did(tmp_path, "pull") and not _did(tmp_path, "up")
    (tmp_path / "docker.log").unlink()
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--no-db-backup", containers=stopped, **NO_PARSE,
             FAKE_ENV_LOG=str(tmp_path / "env.log"),
             FAKE_CONTAINERS_AFTER_UP=json.dumps([_of(c, "acme", inst) for c in (PG, PROXY)]))
    assert r.returncode == 0, r.stderr
    assert _projects_used(tmp_path) == {"acme"}


def test_optional_example_files_fail_quietly(tmp_path, fakebin, raw):
    # Neither release's config.env.example is there: the new-settings list is
    # replaced by the note, and curl's own error line stays off the screen.
    (raw / "v2.0.0" / "config.env.example").unlink()
    (raw / "v2.1.0" / "config.env.example").unlink()
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert "review config.env.example of 2.1.0" in r.stdout
    assert "curl:" not in r.stderr


# ── install.sh writes the same base-first list ───────────────────────────────

@pytest.mark.parametrize("override, want", [
    (False, "COMPOSE_FILE=docker-compose.yml:docker-compose.phone.yml"),
    (True, "COMPOSE_FILE=docker-compose.yml:docker-compose.phone.yml:docker-compose.override.yml"),
])
def test_install_lists_an_override_after_the_base(tmp_path, fakebin, override, want):
    inst = tmp_path / "inst"
    inst.mkdir()
    (tmp_path / "home").mkdir()
    if override:
        (inst / "docker-compose.override.yml").write_text("services: {}\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("POSTGRES_", "OTODOCK_", "COMPOSE_"))}
    env.update({"PATH": f"{fakebin}:{env.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path / "home"),
                "FAKE_LOG": str(tmp_path / "docker.log"), "FAKE_CURL_LOG": str(tmp_path / "curl.log")})
    r = subprocess.run(["bash", str(SCRIPTS / "install.sh")], cwd=inst, env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    text = (inst / ".env").read_text()
    assert [line for line in text.splitlines() if line.startswith("COMPOSE_FILE=")] == [want], r.stderr
    # the phone ports follow the public host, else loopback; no stale default
    assert "listen on\n# OTO_AUDIOSOCKET_PUBLIC_HOST above, else on 127.0.0.1" in text
    assert "publish on\n# 127.0.0.1 by default" not in text


def test_install_names_the_next_step_when_up_fails(tmp_path, fakebin):
    # A second install.sh is refused in a folder holding the compose files,
    # so a failed start must say to run docker compose up -d there.
    inst = tmp_path / "inst"
    inst.mkdir()
    (tmp_path / "home").mkdir()
    rel = tmp_path / "raw" / "main"
    rel.mkdir(parents=True)
    (rel / "docker-compose.yml").write_text("# the base file\n")
    (rel / "docker-compose.phone.yml").write_text("# the phone overlay\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("POSTGRES_", "OTODOCK_", "COMPOSE_"))}
    env.update({"PATH": f"{fakebin}:{env.get('PATH', '/usr/bin:/bin')}", "HOME": str(tmp_path / "home"),
                "FAKE_LOG": str(tmp_path / "docker.log"), "FAKE_CURL_LOG": str(tmp_path / "curl.log"),
                "FAKE_RAW_ROOT": str(tmp_path / "raw"), "FAKE_UP_RC": "1"})
    r = subprocess.run(["bash", str(SCRIPTS / "install.sh")], cwd=inst, env=env,
                       stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "docker compose up failed" in r.stderr
    assert "run docker compose up -d in that folder" in " ".join(r.stderr.split())
    assert (inst / "docker-compose.yml").is_file() and (inst / ".env").is_file()


# ── the phone publish address: a literal this host does not hold ─────────────

NOT_HELD = "is not an address of this host"


@pytest.mark.parametrize("env_tail, addrs, warned", [
    ("OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n", "127.0.0.1 192.168.1.10", False),
    ("OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n", "127.0.0.1 10.0.0.4", True),
    ('OTO_AUDIOSOCKET_PUBLIC_HOST="192.168.1.10"  # the PBX dials this\n', "127.0.0.1", True),
    ("OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\nOTO_PHONE_BIND=10.0.0.4\n", "10.0.0.4", False),
    ("OTO_AUDIOSOCKET_PUBLIC_HOST=0.0.0.0\n", "10.0.0.4", False),
    ("OTO_AUDIOSOCKET_PUBLIC_HOST=127.0.0.1\n", "10.0.0.4", False),
    ("", "10.0.0.4", False),
])
def test_a_phone_publish_address_this_host_does_not_hold_is_named(
        tmp_path, fakebin, raw, env_tail, addrs, warned):
    """The phone overlay publishes on OTO_PHONE_BIND, else on
    OTO_AUDIOSOCKET_PUBLIC_HOST: a literal address this host does not hold
    passes the file check and fails only when the phone container starts, so
    the upgrade names it before the swap (a warning: the run goes on)."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + env_tail)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_IP_ADDRS=addrs)
    assert r.returncode == 0, r.stderr
    assert (NOT_HELD in r.stderr) is warned, r.stderr
    if warned:
        assert "192.168.1.10" in r.stderr and "OTO_PHONE_BIND" in r.stderr


def test_the_publish_address_is_named_in_a_dry_run(tmp_path, fakebin, raw):
    """Named before anything changes: a dry run, which stops ahead of the
    swap, carries it."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n")
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", FAKE_IP_ADDRS="10.0.0.4")
    assert r.returncode == 0, r.stderr
    assert NOT_HELD in r.stderr
    assert _tree(inst) == before


@pytest.mark.parametrize("env_tail, containers", [
    # A host name is the file check's to refuse, never this one's to judge.
    (PHONE_LINE + "OTO_AUDIOSOCKET_PUBLIC_HOST=pbx.example.lan\n", (PG, PROXY)),
    (PHONE_LINE + "OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1\n", (PG, PROXY)),
    # The overlay not in use: nothing publishes on the address.
    ("COMPOSE_FILE=docker-compose.yml\nOTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n", (PG, PROXY, PHONE)),
    ("OTO_AUDIOSOCKET_PUBLIC_HOST=192.168.1.10\n", (PG, PROXY)),
])
def test_the_publish_address_check_judges_only_a_literal_the_overlay_uses(
        tmp_path, fakebin, raw, env_tail, containers):
    inst = _install(tmp_path, SECRET_ENV + env_tail)
    ip_log = tmp_path / "ip.log"
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=containers,
             FAKE_IP_ADDRS="10.0.0.4", FAKE_IP_LOG=str(ip_log))
    assert r.returncode == 0, r.stderr
    assert NOT_HELD not in r.stderr
    assert not ip_log.exists()


# ── the version check, the upgrade notes and the yes/no values, before anything changes ──

CHANGELOG_2_1_0 = """\
# Changelog

## [Unreleased]

### Added
- Not yet.

## [2.1.0] — 2026-09-29

### Changed
- **Upgrade note:** the foo changed over
  two lines, and admins set FOO.
- Something that is not a note.

## [2.0.0] — 2026-09-15

### Upgrade notes
- An older note, below the starting release.
"""


@pytest.fixture
def raw_with_notes(raw):
    (raw / "v2.1.0" / "CHANGELOG.md").write_text(CHANGELOG_2_1_0)
    return raw


def test_the_upgrade_notes_are_printed_before_anything_changes(tmp_path, fakebin, raw_with_notes):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "upgrade notes from 2.0.0 to 2.1.0" in r.stdout
    assert "the foo changed over two lines, and admins set FOO." in r.stdout
    assert "An older note" not in r.stdout and "not a note" not in r.stdout
    assert r.stdout.index("the foo changed") < r.stdout.index("dry run: nothing is changed")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert r.stdout.index("the foo changed") < r.stdout.index("backing up the database")


def test_without_a_changelog_the_notes_point_at_the_release_page(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "no CHANGELOG.md for 2.1.0 could be read" in r.stdout
    assert "releases/tag/v2.1.0" in r.stdout
    assert "curl:" not in r.stderr


def test_the_database_version_refuses_a_downgrade_before_anything_changes(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_DB_VERSION="2.1.1")
    assert r.returncode != 0
    assert "last migrated by OtoDock 2.1.1" in r.stderr and "downgrade" in r.stderr
    assert _tree(inst) == before and _snapshots(inst) == []
    assert not any(a[:1] == ["exec"] for a in _changes(tmp_path))


def test_the_database_version_raises_the_starting_release(tmp_path, fakebin, raw_with_notes):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", FAKE_DB_VERSION="2.0.2")
    assert r.returncode == 0, r.stderr
    assert "last migrated by 2.0.2" in r.stdout and "upgrading from there" in r.stdout
    assert "upgrade notes from 2.0.2 to 2.1.0" in r.stdout


CHANGELOG_2_2_0 = """\
# Changelog

## [Unreleased]

## [2.2.0] - 2026-10-13

### Upgrade notes
- **The candidate's note:** admins set BAR.

## [2.1.0] - 2026-09-29

### Upgrade notes
- A 2.1.0 note, below the starting release.
"""


def test_a_release_candidate_prints_the_notes_of_the_release_it_precedes(tmp_path, fakebin, raw, candidate):
    """The rc is built from its release's commit: its changelog's section is
    the release's, which the one version rule places after the rc."""
    (candidate / "CHANGELOG.md").write_text(CHANGELOG_2_2_0)
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "OTODOCK_VERSION=2.1.0\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.2.0-rc2", "--compose-dir", str(candidate), "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "upgrade notes from 2.1.0 to 2.2.0-rc2, the notes of 2.2.0" in r.stdout
    assert "admins set BAR." in r.stdout and "A 2.1.0 note" not in r.stdout
    assert "no upgrade notes" not in r.stdout


def test_a_release_candidate_without_notes_links_its_release(tmp_path, fakebin, raw, candidate):
    (candidate / "CHANGELOG.md").write_text("# Changelog\n\n## [2.2.0] - 2026-10-13\n\n### Fixed\n- A fix.\n")
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "OTODOCK_VERSION=2.1.0\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.2.0-rc2", "--compose-dir", str(candidate), "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "no upgrade notes for 2.2.0-rc2" in r.stdout and "releases/tag/v2.2.0\n" in r.stdout


BAD_YESNO = "OIDC_ENABLED=yse\nOTODOCK_AIR_GAPPED=1\nCOOKIE_SECURE=auto\nDASHBOARD_ENABLED=auto\n"


def test_a_value_that_is_not_yes_or_no_warns_in_the_dry_run_and_stops_the_real_run(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + BAD_YESNO)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "not yes/no words" in r.stderr and "OIDC_ENABLED=yse" in r.stderr and "DASHBOARD_ENABLED=auto" in r.stderr
    assert "OTODOCK_AIR_GAPPED=1" not in r.stderr and "COOKIE_SECURE" not in r.stderr
    assert "the real run stops here" in r.stderr
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode != 0
    assert "not yes/no words" in r.stderr and "refuses to start" in r.stderr and "run the upgrade again" in r.stderr
    assert _tree(inst) == before and _snapshots(inst) == []
    assert not any(a[:1] == ["exec"] for a in _changes(tmp_path))
    assert not _did(tmp_path, "pull") and not _did(tmp_path, "up")


@pytest.mark.parametrize("line", ["OTODOCK_CLOUD=true\n", "OTODOCK_CLOUD= On \n", "export OTODOCK_CLOUD=1\n"])
def test_the_hosted_switch_without_its_push_key_stops_the_update(tmp_path, fakebin, raw, line):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + line)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run")
    assert r.returncode == 0, r.stderr
    said = " ".join(r.stderr.split())
    assert ("This install's settings turn on OtoDock cloud's hosted mode (OTODOCK_CLOUD in .env). That switch is "
            "only for installs OtoDock runs: after this upgrade nobody could sign in over plain HTTP. Remove the line "
            "OTODOCK_CLOUD from .env and run the upgrade again. (the real run stops here)") in said
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode != 0 and "OTODOCK_CLOUD from .env and run the upgrade again." in " ".join(r.stderr.split())
    assert _tree(inst) == before and _snapshots(inst) == []
    assert not _did(tmp_path, "pull") and not _did(tmp_path, "up")


@pytest.mark.parametrize("line", ["OTODOCK_CLOUD=true\nOTODOCK_LICENSE_PUSH_TOKEN=" + "p" * 40 + "\n",
                                  "OTODOCK_CLOUD=false\n", ""])
def test_the_hosted_switch_with_its_push_key_or_off_goes_on(tmp_path, fakebin, raw, line):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + line)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert "hosted mode" not in r.stderr


def test_the_snapshot_is_a_restore_run_directory(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    keys = '{"' + "a" * 32 + '": "JWT_SECRET"}'
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_KEYS=keys)
    assert r.returncode == 0, r.stderr
    (snap,) = _snapshots(inst)
    manifest = dict(line.split("=", 1) for line in (snap / "manifest").read_text().splitlines())
    (dump,) = snap.glob("*.sql.gz")
    assert manifest["db"] == dump.name
    assert manifest["otodock_version"] == "2.0.0" and manifest["complete"] == "1"
    assert manifest["trees"] == "none" and "agents" not in manifest and "ssh_keys" not in manifest
    assert manifest["credential_keys"] == keys
    assert "credential_keys_floor" not in manifest
    assert stat.S_IMODE((snap / "manifest").stat().st_mode) & 0o077 == 0


def test_a_release_candidate_below_the_database_release_is_a_downgrade(tmp_path, fakebin, raw, candidate):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "OTODOCK_VERSION=2.1.0\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.2.0-rc2", "--compose-dir", str(candidate), FAKE_DB_VERSION="2.2.0")
    assert r.returncode != 0
    assert "last migrated by OtoDock 2.2.0" in r.stderr and "downgrade" in r.stderr


# ── Collabora 26.04: the Engine floor, the scheme line, the stop before up ─────

def test_an_engine_older_than_26_stops_before_anything_changes(tmp_path, fakebin, raw):
    """The key Collabora signs with is mounted as one file of a volume (a
    subpath, Docker Engine 26): an older engine stops every update while the
    old stack still runs, whatever the target's files hold."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_API_VERSION="1.44")
    assert r.returncode != 0
    assert "Docker Engine 26 or later" in r.stderr
    assert _tree(inst) == before and not (inst / "backups").exists()
    assert not _did(tmp_path, "pull") and not _did(tmp_path, "up")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", FAKE_API_VERSION="1.44")
    assert r.returncode == 0 and "the real run stops here" in r.stderr


@pytest.mark.parametrize("url, line, want", [
    ("https://otodock.example.com", None, "COLLABORA_SSL_TERMINATION=true"),
    ("HTTPS://otodock.example.com", "COLLABORA_SSL_TERMINATION=false", "COLLABORA_SSL_TERMINATION=true"),
    ("http://192.168.1.5:8400", "COLLABORA_SSL_TERMINATION=true", "COLLABORA_SSL_TERMINATION=false"),
    ("http://192.168.1.5:8400", None, None),
    (None, None, None),
])
def test_the_collabora_scheme_line_follows_the_dashboard_url(tmp_path, fakebin, candidate, url, line, want):
    """26.04 cannot derive ssl.termination from DASHBOARD_PUBLIC_URL at
    start: the script owns the line, true for https, false (the file's
    default, so no line is added for it) otherwise."""
    env = SECRET_ENV + PHONE_LINE + (f"DASHBOARD_PUBLIC_URL={url}\n" if url else "") + (f"{line}\n" if line else "")
    inst = _install(tmp_path, env)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate))
    assert r.returncode == 0, r.stderr
    lines = [x for x in (inst / ".env").read_text().splitlines() if x.startswith("COLLABORA_SSL_TERMINATION")]
    if want:
        assert lines == [want]
        assert want in r.stdout
    else:
        assert lines == ([line] if line else [])
        assert "COLLABORA_SSL_TERMINATION" not in r.stdout


def test_the_scheme_line_is_named_in_the_dry_run_and_rolled_back_with_the_rest(tmp_path, fakebin, candidate):
    original = SECRET_ENV + PHONE_LINE + "DASHBOARD_PUBLIC_URL=https://otodock.example.com\n"
    inst = _install(tmp_path, original)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate), "--dry-run")
    assert r.returncode == 0, r.stderr
    assert "set COLLABORA_SSL_TERMINATION=true in .env" in r.stdout
    assert (inst / ".env").read_text() == original
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate),
             FAKE_IMAGES="ghcr.io/otodock/otodock-proxy:9.9.9")
    assert r.returncode != 0
    assert (inst / ".env").read_text() == original


def test_collabora_stops_before_up_so_its_saves_reach_the_running_server(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", containers=(PG, PROXY, COLLABORA))
    assert r.returncode == 0 and "stop Collabora" in r.stdout
    assert not _did(tmp_path, "stop")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY, COLLABORA))
    assert r.returncode == 0, r.stderr
    subs = _compose_subcommands(tmp_path)
    assert ["compose", "stop", "-t", "30", "collabora"] in _calls(tmp_path)
    assert subs.index("stop -t") < subs.index("up -d")


def test_no_collabora_running_means_no_stop(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert not _did(tmp_path, "stop")



def test_a_compose_older_than_2_26_stops_before_anything_changes(tmp_path, fakebin, candidate):
    """Compose 2.25 reads the volume subpath and does not pass it on
    (moby#47687): the editor's key would be the whole volume."""
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate),
             FAKE_COMPOSE_VERSION="2.25.0")
    assert r.returncode != 0 and "older than 2.26" in r.stderr
    assert _tree(inst) == before and not (inst / "backups").exists()
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate),
             FAKE_COMPOSE_VERSION="v2.26.1")
    assert r.returncode == 0, r.stderr


def test_the_scheme_line_holds_through_two_runs(tmp_path, fakebin, candidate):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "DASHBOARD_PUBLIC_URL=https://otodock.example.com\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate))
    assert r.returncode == 0, r.stderr
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.1", "--compose-dir", str(candidate))
    assert r.returncode == 0, r.stderr
    lines = [x for x in (inst / ".env").read_text().splitlines() if "COLLABORA_SSL_TERMINATION" in x]
    assert lines == ["COLLABORA_SSL_TERMINATION=true"]
    assert "setting COLLABORA_SSL_TERMINATION" not in r.stdout


@pytest.mark.parametrize("line, want", [
    ("export COLLABORA_SSL_TERMINATION=false", ["COLLABORA_SSL_TERMINATION=true"]),
    ("# COLLABORA_SSL_TERMINATION=true", ["# COLLABORA_SSL_TERMINATION=true", "COLLABORA_SSL_TERMINATION=true"]),
])
def test_the_scheme_line_reads_every_form(tmp_path, fakebin, candidate, line, want):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE
                    + f"DASHBOARD_PUBLIC_URL=https://otodock.example.com\n{line}\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate))
    assert r.returncode == 0, r.stderr
    assert [x for x in (inst / ".env").read_text().splitlines() if "COLLABORA_SSL_TERMINATION" in x] == want


def test_a_scheme_value_in_the_shell_is_named_and_set_aside(tmp_path, fakebin, candidate):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "DASHBOARD_PUBLIC_URL=https://otodock.example.com\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--compose-dir", str(candidate),
             COLLABORA_SSL_TERMINATION="false")
    assert r.returncode == 0, r.stderr
    assert "your shell sets COLLABORA_SSL_TERMINATION" in r.stderr
    assert "COLLABORA_SSL_TERMINATION=true" in (inst / ".env").read_text()


# ── the wait for open work before the swap ───────────────────────────────────

NO_ANSWER = ("The running server did not say it had finished, so the update does not wait. "
             "Open work is cut and continues after the update.")
ON_2_1 = SECRET_ENV + PHONE_LINE + "OTODOCK_VERSION=2.1.0\n"
ON_2_0 = SECRET_ENV + PHONE_LINE + "OTODOCK_VERSION=2.0.0\n"


def test_no_script_run_here_names_a_host_command_without_a_fake(tmp_path, fakebin):
    """upgrade.sh and install.sh run with the host's PATH behind the fakes: a
    script may name systemctl, loginctl or sudo only while the fake folder
    holds it, and every fake is what its name resolves to."""
    fakes = {p.name for p in fakebin.iterdir()}
    assert {"docker", "curl", "ip", "sleep"} <= fakes
    for script in ("upgrade.sh", "install.sh"):
        assert host_commands_named(SCRIPTS / script) <= fakes, script
    for name in sorted(fakes):
        found = subprocess.run(["bash", "-c", f"command -v {name}"], env=_env(tmp_path, fakebin),
                               capture_output=True, text=True, timeout=10).stdout.strip()
        assert found == str(fakebin / name), name


def test_the_running_server_waits_for_open_work_between_the_pull_and_the_swap(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY, COLLABORA))
    assert r.returncode == 0, r.stderr
    assert _order(tmp_path) == ["pull", "drain", "dump", "stop", "up", "resume"]
    assert _admin(tmp_path) == [["exec", "proxy-t2", *ADMIN_CLI, "drain", "--bound", "600"],
                                ["exec", "proxy-t2", *ADMIN_CLI, "resume"]]
    # The verb's own lines, as the script's.
    assert "upgrade.sh: waiting for open work, up to 10 minutes, before the swap\n" in r.stdout
    assert "upgrade.sh: Waiting for open work: 2 turns. Up to 10 minutes.\n" in r.stdout
    assert "upgrade.sh: Nothing is working. New work is held until the platform is back.\n" in r.stdout
    assert NO_ANSWER not in r.stderr
    # The swap is one up of the whole stack.
    ups = [a for a in _calls(tmp_path) if a[:2] == ["compose", "up"]]
    assert ups == [["compose", "up", "-d", "--remove-orphans"]]
    assert "done: this install runs 2.1.0 (was 2.0.0)" in r.stdout


@pytest.mark.parametrize("env_line, shell, bound, words", [
    ("OTODOCK_DRAIN_BOUND_S=120\n", {}, "120", "2 minutes"),
    ("OTODOCK_DRAIN_BOUND_S=120\n", {"OTODOCK_DRAIN_BOUND_S": "0"}, "0", "0 seconds"),
    ("", {"OTODOCK_DRAIN_BOUND_S": "90"}, "90", "90 seconds"),
    ("OTODOCK_DRAIN_BOUND_S=soon\n", {}, "600", "10 minutes"),
])
def test_the_wait_takes_its_bound_from_the_shell_then_the_env_file(
        tmp_path, fakebin, raw, env_line, shell, bound, words):
    inst = _install(tmp_path, ON_2_0 + env_line)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", **shell)
    assert r.returncode == 0, r.stderr
    assert f"  - wait for open work, up to {words}, before the swap\n" in r.stdout
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", **shell)
    assert r.returncode == 0, r.stderr
    assert _admin(tmp_path)[0] == ["exec", "proxy-t2", *ADMIN_CLI, "drain", "--bound", bound]


def test_a_candidate_of_2_0_can_wait_too(tmp_path, fakebin, raw):
    inst = _install(tmp_path, SECRET_ENV + PHONE_LINE + "OTODOCK_VERSION=2.0.0-rc1\n")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert _order(tmp_path) == ["pull", "drain", "dump", "up", "resume"]
    # The wait, the dump and the wait's end are everything the script runs inside a container.
    assert [a for a in _changes(tmp_path) if a[:1] == ["exec"]] == [
        ["exec", "proxy-t2", *ADMIN_CLI, "drain", "--bound", "600"],
        ["exec", "pg-t2", "pg_dump", "-U", "otodock", "--clean", "--if-exists", "otodock"],
        ["exec", "proxy-t2", *ADMIN_CLI, "resume"]]


@pytest.mark.parametrize("rc, said", [
    ("1", NO_ANSWER),
    ("3", "No server is running, so no work is open. The update goes on."),
])
def test_a_drain_the_server_does_not_answer_warns_and_the_upgrade_goes_on(tmp_path, fakebin, raw, rc, said):
    """Each answer of the drain has its sentence (3: nothing runs), and the
    old server's last log lines stay with the run's files: its own log
    leaves with its container."""
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_DRAIN_RC=rc)
    assert r.returncode == 0, r.stderr
    assert f"upgrade.sh: {said}\n" in r.stderr
    # What the verb said is passed on.
    assert "upgrade.sh: admin_cli: The server did not answer the drain." in r.stdout
    assert _order(tmp_path) == ["pull", "drain", "dump", "up", "resume"]
    assert "done: this install runs 2.1.0 (was 2.0.0)" in r.stdout
    [log] = list((inst / "backups").glob("upgrade-*/otodock-proxy.log"))
    assert log.read_text() == "old server: its last line before the swap\n"


def test_no_running_server_means_nothing_to_wait_for(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", containers=(PG,))
    assert r.returncode == 0 and "wait for open work" not in r.stdout
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG,),
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, PROXY]))
    assert r.returncode == 0, r.stderr
    assert _admin(tmp_path) == [] and _order(tmp_path) == ["pull", "dump", "up"]


def test_the_dry_run_names_the_wait_and_asks_the_server_nothing(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    before = _tree(inst)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", "--dry-run", containers=(PG, PROXY, COLLABORA))
    assert r.returncode == 0, r.stderr
    lines = r.stdout.splitlines()
    wait = lines.index("  - wait for open work, up to 10 minutes, before the swap")
    assert lines.index("  - run docker compose pull") < wait
    assert wait < lines.index("  - stop Collabora (its open documents save to the running server)")
    assert not any(a[:1] == ["exec"] for a in _changes(tmp_path))
    assert _tree(inst) == before


def test_a_run_stopped_while_the_server_waits_calls_the_drain_off(tmp_path, fakebin, raw):
    """The operator stops the run during the wait: nothing was swapped, so
    the files go back and the server is told to take new work again."""
    inst = _install(tmp_path, ON_2_0)
    before = _tree(inst)
    hold = tmp_path / "hold"
    hold.mkdir()
    proc = subprocess.Popen(
        ["bash", str(SCRIPTS / "upgrade.sh"), "--to", "2.1.0"], cwd=inst,
        env=_env(tmp_path, fakebin, FAKE_DRAIN_HOLD=str(hold)),
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 60
        while not (hold / "started").exists():
            assert proc.poll() is None and time.monotonic() < deadline, "the drain never started"
            time.sleep(0.05)
        proc.terminate()
    finally:
        (hold / "release").touch()
        _out, err = proc.communicate(timeout=60)
    assert proc.returncode == 143, err
    assert _order(tmp_path) == ["pull", "drain", "resume"]
    assert _admin(tmp_path)[-1] == ["exec", "proxy-t2", *ADMIN_CLI, "resume"]
    assert "back as they were" in _words(err)
    assert _tree(inst) == before
    assert not _did(tmp_path, "stop") and not _did(tmp_path, "up")


def test_an_up_rolled_back_after_the_wait_calls_the_drain_off(tmp_path, fakebin, raw):
    # The old server never stopped (the shape Compose 2.26 leaves): it holds
    # new work until it is told the update is off.
    inst = _install(tmp_path, ON_2_0)
    waiting = dict(NEVER_PROXY, name="0123456789ab_otodock-otodock-proxy-1")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1",
             FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, PROXY, waiting]))
    assert r.returncode == 1, r.stderr
    assert "this install is back on 2.0.0" in _said(r)
    assert _order(tmp_path) == ["pull", "drain", "dump", "up", "resume"]
    assert _admin(tmp_path)[-1] == ["exec", "proxy-t2", *ADMIN_CLI, "resume"]


def test_a_rollback_that_stops_says_how_long_new_work_is_held(tmp_path, fakebin, raw):
    """Nothing calls the drain off here, since the script cannot say what runs:
    the admin reads the limit and how to end it."""
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_UP_RC="1", FAKE_UP_AGAIN_RC="1",
             FAKE_STATUS="exited", FAKE_CONTAINERS_AFTER_UP=json.dumps([PG, NEVER_PROXY]))
    assert r.returncode == 1, r.stderr
    said = _said(r)
    assert "putting 2.0.0 back did not finish" in said
    assert "It takes new work again by itself" in said and "within 15 minutes" in said
    assert "bash otodock-admin.sh resume" in said


def test_a_failure_once_the_swap_started_calls_the_drain_off(tmp_path, fakebin, raw):
    """The old server may still run, and it would hold new work for 15 minutes
    with no reason given. To a new one the call means nothing."""
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", FAKE_HEALTH="starting", OTODOCK_UPGRADE_WAIT_S="0")
    assert r.returncode != 0 and "may already be migrated" in _said(r)
    assert [a[4] for a in _admin(tmp_path)] == ["drain", "resume"]


def test_an_update_that_recreates_nothing_ends_not_holding(tmp_path, fakebin, raw):
    """A run on the version it is on, the script's own advice after a failure:
    up recreates nothing, so the server that drained is the one that answers.
    It takes new work again before the script says done."""
    inst = _install(tmp_path, ON_2_1)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert "its compose files and .env lines" in _words(r.stdout)
    assert [a[4] for a in _admin(tmp_path)] == ["drain", "resume"]
    calls = _calls(tmp_path)
    up = max(i for i, a in enumerate(calls) if a[:2] == ["compose", "up"])
    resume = next(i for i, a in enumerate(calls) if a[:1] == ["exec"] and a[2:5] == [*ADMIN_CLI, "resume"])
    assert up < resume
    assert "done: this install runs 2.1.0" in r.stdout


# ── the compute machine: ROLL's wait after the swap ──────────────────────────

def test_after_the_swap_the_update_waits_for_the_compute_machine(tmp_path, fakebin, raw):
    """ROLL is the list the wait walks: the server's health, then the
    compute machine's sign-in. The one drain before the swap runs in the
    server's container, never in the compute machine's."""
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY, COMPUTE))
    assert r.returncode == 0, r.stderr
    said = _words(r.stdout)
    assert said.index("waiting for open work") < said.index("waiting for the server to report healthy")
    assert said.index("waiting for the server to report healthy") < said.index(
        "waiting for the compute machine to sign in") < said.index("done: this install runs 2.1.0")
    assert "The compute machine is signed in." in said
    admin = _admin(tmp_path)
    assert {a[1] for a in admin} == {"proxy-t2"}
    assert ["exec", "proxy-t2", *ADMIN_CLI, "compute", "--wait", "300"] in admin


def test_a_compute_machine_that_does_not_sign_in_is_said_and_the_update_ends(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    line = ("The compute machine is not signed in. Claude Code and Codex chats run on the "
            "platform itself until it is.")
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY, COMPUTE),
             FAKE_COMPUTE_RC="1", FAKE_COMPUTE_LINE=line, OTODOCK_UPGRADE_WAIT_S="60")
    assert r.returncode == 0, r.stderr
    assert line in _words(r.stdout) and "done: this install runs 2.1.0" in _words(r.stdout)
    assert (f"It may still be preparing its tools. To see why, run docker compose logs otodock-compute in {inst}."
            in _words(r.stderr))
    assert ["exec", "proxy-t2", *ADMIN_CLI, "compute", "--wait", "60"] in _admin(tmp_path)


def test_an_install_without_a_compute_service_is_not_waited_for(tmp_path, fakebin, raw):
    inst = _install(tmp_path, ON_2_0)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0")
    assert r.returncode == 0, r.stderr
    assert "compute machine" not in _words(r.stdout)
    assert not any("compute" in a for a in _admin(tmp_path))


def test_the_update_has_finished_before_it_waits_for_the_compute_machine(tmp_path, fakebin, raw):
    """A run on the same version takes new work again before the compute wait,
    and a Ctrl+C in that wait never says the database may be migrated."""
    inst = _install(tmp_path, ON_2_1)
    r = _run(inst, tmp_path, fakebin, "--to", "2.1.0", containers=(PG, PROXY, COMPUTE))
    assert r.returncode == 0, r.stderr
    assert [a[4] for a in _admin(tmp_path)] == ["drain", "resume", "compute"]
    (tmp_path / "two").mkdir()
    inst2 = _install(tmp_path / "two", ON_2_0)
    r = _run(inst2, tmp_path / "two", fakebin, "--to", "2.1.0", containers=(PG, PROXY, COMPUTE),
             FAKE_COMPUTE_SIGNAL="INT")
    assert r.returncode != 0
    assert "may already be migrated" not in _said(r)

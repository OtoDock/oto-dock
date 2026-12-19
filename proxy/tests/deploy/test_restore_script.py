"""scripts/restore.sh's order: every check runs before anything changes, the
trees go back before the database, and the install's previous files are kept
until every part of the backup is in place. The trees' table is one block in
backup.sh and restore.sh, and a backup 2.0.0's own backup.sh wrote is
restored here.

The real script runs against the fake docker of fake_docker.py: no daemon,
no database.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

from tests.deploy.test_ops_scripts import (  # noqa: F401 (fakebin is a fixture)
    COMPUTE_T2,
    JWT_A,
    KEY_A,
    KEY_B,
    PG_T1,
    PG_T2,
    PROXY_T2,
    SCRIPTS,
    TOKEN_FILE,
    _archive,
    _calls,
    _env,
    _fed,
    _fingerprint,
    _mounts,
    _one_offs,
    _restore,
    _run,
    _run_dir,
    _stack,
    fakebin,
)
from tests.storage.test_backup_script import _restore_check

REPO = SCRIPTS.parent
BLOCK = re.compile(r"^# --- the trees: one block in backup.sh and restore.sh ---\n.*?^# --- end of the trees ---\n",
                   re.S | re.M)
# backup.sh as 2.0.0 shipped it: taken from 5a8ab405c, the commit 2.0.0 was published from, whose file is
# byte for byte the public tag v2.0.0's. The hash holds those bytes.
FIXTURE_BACKUP_2_0_0 = Path(__file__).resolve().parent / "fixtures" / "backup-2.0.0.sh"
FIXTURE_BACKUP_2_0_0_SHA256 = "39fe156289b1017c7d7e50e8b75334c6107b57ff173a6f6622e8eadd28762754"
NOTHING = "restore.sh: Nothing was changed."


def _trees() -> list[list[str]]:
    block = BLOCK.search((SCRIPTS / "restore.sh").read_text()).group(0)
    rows = re.search(r'^TREES="(.*?)"$', block, re.S | re.M).group(1)
    return [line.split("|") for line in rows.splitlines()]


def _full_stack(tmp_path, *, running=False):
    """The stack of _stack, with the SSH keys and the recover bin in volumes
    of their own, each holding one file of this install."""
    containers, vol = _stack(tmp_path, running=running)
    for name in ("keys", "bin"):
        (tmp_path / f"vol-{name}").mkdir(exist_ok=True)
    (tmp_path / "vol-keys" / "old_key").write_text("old")
    (tmp_path / "vol-bin" / "helper").mkdir(exist_ok=True)
    (tmp_path / "vol-bin" / "helper" / "entry-1").write_text("deleted before")
    proxy = containers[1]
    proxy["mounts"]["/opt/otodock/mcps/custom/ssh-hosts/keys"] = {"name": "vol-keys",
                                                                 "source": str(tmp_path / "vol-keys")}
    proxy["mounts"]["/opt/otodock/recover-bin"] = {"name": "vol-bin", "source": str(tmp_path / "vol-bin")}
    return containers, vol


def _volumes(tmp_path) -> str:
    return json.dumps({f"vol-{n}": str(tmp_path / f"vol-{n}") for n in ("agents", "sessions", "keys", "bin")})


def _full_run(tmp_path, **kw) -> Path:
    """A run folder of this release: the agents, sessions, SSH keys and
    recover bin archives."""
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"}, **kw)
    _archive(d / "ssh-keys.tar.gz", {"./id_ed25519": "KEY"})
    _archive(d / "recover-bin.tar.gz", {"./helper/entry-2": "deleted in the backup"})
    text = (d / "manifest").read_text().replace("ssh_keys=skipped", "ssh_keys=present")
    (d / "manifest").write_text(text.replace("complete=1", "recover_bin=present\ncomplete=1"))
    return d


def _restore_full(tmp_path, fakebin, containers, target, *args, **extra):  # noqa: F811
    extra.setdefault("FAKE_VOLUMES", _volumes(tmp_path))
    return _restore(tmp_path, fakebin, containers, target, *args, **extra)


def _aside(folder: Path) -> Path:
    [aside] = list(folder.glob(".pre-restore-*"))
    return aside


# Loaded by the restore's programs at start (PYTHONPATH): one tree's
# extraction, or one tree's removal of its kept folder, fails.
_FAIL_EXTRACT = """\
import sys, tarfile
if len(sys.argv) > 1 and sys.argv[1].endswith({tree!r}):
    def _stop(self, *a, **k):
        raise OSError("No space left on device")
    tarfile.TarFile.extractall = _stop
"""
_KEEP_ASIDE = """\
import shutil, sys
if len(sys.argv) > 1 and sys.argv[1].endswith({tree!r}):
    def _refuse(path, *a, **k):
        raise PermissionError(13, "Permission denied", str(path))
    shutil.rmtree = _refuse
"""


def _site(tmp_path, text: str) -> str:
    site = tmp_path / "site"
    site.mkdir(exist_ok=True)
    (site / "sitecustomize.py").write_text(text)
    return str(site)


# ── the trees' table ─────────────────────────────────────────────────────────

def test_the_backup_and_the_restore_share_one_trees_block():
    blocks = [BLOCK.findall((SCRIPTS / name).read_text()) for name in ("backup.sh", "restore.sh")]
    assert [len(b) for b in blocks] == [1, 1]
    assert blocks[0][0] == blocks[1][0]
    assert [row[0] for row in _trees()] == ["agents", "ssh-keys", "sessions", "recover-bin", "tools", "skills",
                                            "previews"]


# Every volume of the compose file a backup does not take, with the reason.
LEFT_OUT = {
    "otodock-pgdata": "the database: its dump is the backup's",
    "otodock-pgsock": "a socket",
    "otodock-compute-tools": "the compute service builds every tool again from the tools volume",
    "otodock-compute": "made again at the next start",
    "otodock-compute-link": "made again at the next start",
    "otodock-collabora-proof": "a restore gets a new key, which the server reads from Collabora",
}


def test_every_volume_of_the_compose_file_is_in_the_backup_or_named_left_out():
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())
    proxy_mounts = {}
    for v in compose["services"]["otodock-proxy"].get("volumes", []):
        if isinstance(v, dict):
            proxy_mounts[v["source"]] = v["target"]
        else:
            name, dest = v.split(":")[:2]
            proxy_mounts[name] = dest
    in_backup = {row[2] for row in _trees()}
    for volume in compose["volumes"]:
        placed = proxy_mounts.get(volume) in in_backup
        assert placed != (volume in LEFT_OUT), f"{volume}: in the trees' table or named in LEFT_OUT, once"
    assert set(LEFT_OUT) <= set(compose["volumes"])


def test_the_update_and_the_restore_take_the_same_oldest_release():
    found = {name: re.findall(r"^OLDEST_RELEASE=(\S+)$", (SCRIPTS / name).read_text(), re.M)
             for name in ("upgrade.sh", "restore.sh", "backup.sh")}
    assert found["upgrade.sh"] == found["restore.sh"] == found["backup.sh"] == ["2.0.0"]


# ── before anything changes ──────────────────────────────────────────────────

@pytest.mark.parametrize("version, taken", [("1.9.1", False), ("1.9.1-rc2", False), ("2.0.0-rc3", True)])
def test_a_backup_older_than_the_oldest_release_is_refused(tmp_path, fakebin, version, taken):  # noqa: F811
    """On an install of the oldest release, the two lines run its own restore here."""
    containers, vol = _stack(tmp_path)
    d = _run_dir(tmp_path, version=version, keys={KEY_A: "JWT_SECRET"})
    r = _restore(tmp_path, fakebin, containers, d, FAKE_IMAGE_VERSION="2.0.0")
    if taken:
        assert r.returncode == 0, r.stderr
        return
    assert r.returncode == 1
    assert (f"This backup was taken on OtoDock {version}. This release restores backups of 2.0.0 and later.\n"
            "  This install runs OtoDock 2.0.0: run these two lines in this script's folder:\n"
            "      curl -fsSL -o restore-2.0.0.sh https://raw.githubusercontent.com/OtoDock/oto-dock/v2.0.0/scripts/restore.sh\n"
            f'      bash restore-2.0.0.sh "{d}"\n'
            "  Then start OtoDock once and update it to this release.") in r.stderr
    assert r.stderr.rstrip().endswith(NOTHING)
    assert not _fed(tmp_path) and not _one_offs(tmp_path)[1:] and (vol / "stale.txt").exists()


@pytest.mark.parametrize("running", ["2.1.0", ""])
def test_an_older_backup_on_a_newer_install_gets_no_line_that_restores_it_here(tmp_path, fakebin, running):  # noqa: F811
    """On a newer install the backup goes back through an install of the
    oldest release, and the two lines are named as the lines to run there:
    they name the backup's place on that host, so a paste here restores
    nothing. When the running release cannot be read, the condition comes
    first."""
    containers, vol = _stack(tmp_path)
    d = _run_dir(tmp_path, version="1.9.1", keys={KEY_A: "JWT_SECRET"})
    r = _restore(tmp_path, fakebin, containers, d, FAKE_IMAGE_VERSION=running)
    assert r.returncode == 1 and r.stderr.rstrip().endswith(NOTHING)
    said = r.stderr
    there = ("Restore it on an install of OtoDock 2.0.0 (its install script: "
             "https://raw.githubusercontent.com/OtoDock/oto-dock/v2.0.0/scripts/install.sh).\n"
             "  These two lines restore it there, in that install's folder, never in this one:\n"
             "      curl -fsSL -o restore-2.0.0.sh https://raw.githubusercontent.com/OtoDock/oto-dock/v2.0.0/scripts/restore.sh\n"
             '      bash restore-2.0.0.sh "<the backup\'s folder on that host>"\n'
             "  Then start OtoDock there once and update that install to this release.")
    assert there in said
    if running:
        assert str(d) not in said and "this script's folder" not in said
    else:
        here = "This script could not read which release this install runs. If it runs OtoDock 2.0.0, run these"
        assert said.index(here) < said.index("curl -fsSL") and said.count(f'bash restore-2.0.0.sh "{d}"') == 1
        assert said.index("this script's folder") < said.index("On any other release: " + there)
    assert not _fed(tmp_path) and not _one_offs(tmp_path)[1:] and (vol / "stale.txt").exists()


def test_a_cut_dump_is_refused_before_anything_changes(tmp_path, fakebin):  # noqa: F811
    containers, vol = _stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"})
    with gzip.open(d / "db.sql.gz", "wb") as fh:
        fh.write(b"SELECT 1;\n" * 5000)
    (d / "db.sql.gz").write_bytes((d / "db.sql.gz").read_bytes()[:-40])
    r = _restore(tmp_path, fakebin, containers, d)
    assert r.returncode == 1
    assert "The backup's database file is cut short. Use another backup." in r.stderr
    assert r.stderr.rstrip().endswith(NOTHING)
    assert not _fed(tmp_path) and (vol / "stale.txt").exists() and not list(vol.glob(".pre-restore-*"))


@pytest.mark.parametrize("member, value", [("./a/../../evil", "x"), ("./dev", ("link", "/tmp"))])
def test_a_refused_member_is_one_sentence(tmp_path, fakebin, member, value):  # noqa: F811
    containers, vol = _stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"}, members={"./ok.txt": "y", member: value,
                                                                "./dev/x": "through"})
    r = _restore(tmp_path, fakebin, containers, d)
    assert r.returncode == 1
    said = r.stderr.splitlines()
    sentence = [line for line in said if "holds an entry that cannot be restored safely" in line]
    assert len(sentence) == 1 and sentence[0].startswith("The backup's file agents.tar.gz holds an entry")
    assert sentence[0].endswith(". Use another backup.")
    assert "Traceback" not in r.stderr and said[-1] == NOTHING
    assert not _fed(tmp_path) and (vol / "stale.txt").exists() and not (vol / "ok.txt").exists()


@pytest.mark.parametrize("member", ["./" + "n" * 256, "./" + "d/" * 2100 + "f"])
def test_a_member_too_long_for_its_destination_is_refused_by_the_check(tmp_path, fakebin, member):  # noqa: F811
    containers, vol = _stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"}, members={"./ok.txt": "y", member: "x"})
    r = _restore(tmp_path, fakebin, containers, d)
    assert r.returncode == 1, r.stderr
    assert "The backup's file agents.tar.gz holds an entry that cannot be restored safely" in r.stderr
    assert "is too long for" in r.stderr
    assert not _fed(tmp_path) and (vol / "stale.txt").exists() and not list(vol.glob(".pre-restore-*"))


def test_a_name_the_check_cannot_resolve_is_an_entry_refused_by_name(tmp_path):
    """The check resolves each name under a folder of its own that does not
    exist, longer than a short place: a name within the place's length rule
    that the system cannot resolve there (ENAMETOOLONG from Python 3.13.4 on)
    is an entry refused by name, never a damaged file."""
    member = "./" + "d/" * 2040 + "f"
    archive = tmp_path / "agents.tar.gz"
    with tarfile.open(archive, "w:gz", format=tarfile.PAX_FORMAT) as tf:
        for name in ("./ok.txt", member):
            info = tarfile.TarInfo(name)
            info.size = 1
            tf.addfile(info, io.BytesIO(b"x"))
    r = _restore_check(archive, "/x")
    said = r.stderr.decode()
    assert r.returncode == 1, said
    assert f"holds an entry that cannot be restored safely: {member}. Use another backup." in said
    assert "cannot be resolved as a path" in said and "damaged" not in said and "is too long" not in said


FILE_TOOLS = {"id": "ft-t2", "name": "otodock-file-tools-1", "running": True,
              "labels": {"com.docker.compose.project": "otodock", "com.docker.compose.service": "file-tools"}}
OTHER = {"id": "other-1", "name": "someones-sync", "running": True,
         "labels": {"com.docker.compose.project": "sync", "com.docker.compose.service": "sync"}}
READER = {"id": "reader-1", "name": "otodock-reader", "running": True,
          "labels": {"com.docker.compose.project": "otodock", "com.docker.compose.service": "reader"}}


def test_every_service_that_writes_a_tree_is_named_in_one_refusal(tmp_path, fakebin):  # noqa: F811
    """File Tools mounts the agents' files read-write in every Docker install;
    a container of another project that writes a tree is named by its own
    name; a reader is no writer."""
    containers, vol = _stack(tmp_path, running=True)
    agents = {"name": "vol-agents", "source": str(vol)}
    sessions = {"name": "vol-sessions", "source": str(tmp_path / "vol-sessions")}
    writers = [{**COMPUTE_T2, "mounts": {"/opt/otodock/agents": agents}},
               {**FILE_TOOLS, "mounts": {"/agents": agents}},
               {**OTHER, "mounts": {"/data": sessions}},
               {**READER, "mounts": {"/agents": {**agents, "rw": False}}}]
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"})
    r = _restore(tmp_path, fakebin, [*containers, *writers], d)
    assert r.returncode == 1
    assert r.stderr.splitlines() == [
        "restore.sh: parts of OtoDock still run (otodock-proxy otodock-compute file-tools). Stop them first: "
        f"bash {REPO}/scripts/compose.sh stop otodock-proxy otodock-compute file-tools",
        "restore.sh: these containers still write the files a restore replaces. Stop them first: docker stop "
        "someones-sync",
        NOTHING]
    assert not _fed(tmp_path) and (vol / "stale.txt").exists() and not _one_offs(tmp_path)[1:]
    # With the writers stopped, the reader alone refuses nothing.
    (tmp_path / "docker.log").unlink()
    containers[1]["running"] = False
    r = _restore(tmp_path, fakebin, [*containers, READER | {"mounts": writers[3]["mounts"]}], d)
    assert r.returncode == 0, r.stderr


# ── the trees, then the database ─────────────────────────────────────────────

def test_a_folder_that_cannot_be_removed_is_a_note_and_every_tree_comes_back(tmp_path, fakebin):  # noqa: F811
    containers, vol = _full_stack(tmp_path)
    d = _full_run(tmp_path)
    r = _restore_full(tmp_path, fakebin, containers, d, PYTHONPATH=_site(tmp_path, _KEEP_ASIDE.format(tree="agents")))
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "vol-sessions" / TOKEN_FILE[2:]).is_file()
    assert (tmp_path / "vol-keys" / "id_ed25519").read_text() == "KEY"
    assert (vol / "helper" / "workspace" / "notes.md").read_text() == "restored"
    assert (tmp_path / "vol-bin" / "helper" / "entry-2").is_file() and _fed(tmp_path)
    kept = _aside(vol)
    assert (kept / "stale.txt").read_text() == "old"
    assert (f"The restore is complete. It kept your previous files in {kept.name} in the volume vol-agents (the "
            f"agents' files) and could not remove them.\n  Delete that folder when you no longer need it: bash {SCRIPTS / 'restore.sh'} "
            "--remove-kept") in r.stdout
    for other in ("vol-sessions", "vol-keys", "vol-bin"):
        assert not list((tmp_path / other).glob(".pre-restore-*")), other
    # The kept folders go after the database step, never in a tree's own step.
    calls = _calls(tmp_path)
    fed = max(i for i, a in enumerate(calls) if a[:1] == ["exec"] and "psql" in a and "-v" in a)
    removals = [i for i, a in enumerate(calls) if a[:1] == ["run"] and a[-1].startswith(".pre-restore-")]
    assert len(removals) == 4 and min(removals) > fed


def test_a_stop_while_a_tree_goes_back_leaves_the_database_as_it_was(tmp_path, fakebin):  # noqa: F811
    """The sign-ins go back first: a stop in the agents' tree leaves them and
    the SSH keys back, the rest as it was; the same command run again ends
    the restore and keeps what the first run set aside."""
    containers, vol = _full_stack(tmp_path)
    d = _full_run(tmp_path)
    r = _restore_full(tmp_path, fakebin, containers, d, PYTHONPATH=_site(tmp_path, _FAIL_EXTRACT.format(tree="agents")))
    assert r.returncode == 1
    first = _aside(vol)
    assert r.stderr.splitlines()[-5:] == [
        "restore.sh: The restore stopped while it put back the agents' files.",
        "  Back from the backup: the sign-in tokens and the SSH keys.",
        "  Not back yet: the agents' files, the deleted files and the database.",
        f"  Your previous files are kept in: the sign-in tokens: {_aside(tmp_path / 'vol-sessions').name} in the "
        f"volume vol-sessions; the SSH keys: {_aside(tmp_path / 'vol-keys').name} in the volume vol-keys; the "
        f"agents' files: {first.name} in the volume vol-agents.",
        "  Do not start OtoDock yet. Run the same restore again."]
    assert not _fed(tmp_path)
    assert (first / "stale.txt").read_text() == "old"
    assert (tmp_path / "vol-sessions" / TOKEN_FILE[2:]).is_file()
    assert (tmp_path / "vol-bin" / "helper" / "entry-1").is_file()
    # The same command again.
    (tmp_path / "docker.log").unlink()
    r = _restore_full(tmp_path, fakebin, containers, d)
    assert r.returncode == 0, r.stderr
    assert _fed(tmp_path) and (vol / "helper" / "workspace" / "notes.md").read_text() == "restored"
    assert (first / "stale.txt").read_text() == "old", "an earlier run's kept folder is never removed by a later one"
    assert [p.name for p in vol.glob(".pre-restore-*")] == [first.name]
    assert "Folders kept by an earlier restore are still here: " in r.stdout
    assert f"the agents' files: {first.name} in the volume vol-agents" in r.stdout and f"bash {SCRIPTS / 'restore.sh'} --remove-kept" in r.stdout


def test_a_stop_in_the_database_step_names_the_command_that_finishes_it(tmp_path, fakebin):  # noqa: F811
    containers, vol = _full_stack(tmp_path)
    d = _full_run(tmp_path)
    r = _restore_full(tmp_path, fakebin, containers, d, FAKE_PSQL_FAIL="DROP SCHEMA")
    assert r.returncode == 1
    line = f'bash {SCRIPTS / "restore.sh"} "{d}" --db-only'
    assert ("restore.sh: The restore stopped while it put back the database.\n"
            "  The files are back. The database is not whole: do not start OtoDock on it.\n"
            f"  Run: {line}\n  Your previous files are kept in: ") in r.stderr
    assert (_aside(vol) / "stale.txt").read_text() == "old", "the previous files stay until every step succeeded"
    assert (vol / "helper" / "workspace" / "notes.md").read_text() == "restored"
    (tmp_path / "docker.log").unlink()
    r = _restore_full(tmp_path, fakebin, containers, d, "--db-only")
    assert r.returncode == 0, r.stderr
    assert _fed(tmp_path) and not any(not m.endswith(":ro") for a in _one_offs(tmp_path) for m in _mounts(a))
    assert f"the agents' files: {_aside(vol).name} in the volume vol-agents" in r.stdout, "the kept folders are named"


def test_the_kept_folders_of_a_stopped_run_are_removed_only_when_asked(tmp_path, fakebin):  # noqa: F811
    containers, vol = _full_stack(tmp_path)
    d = _full_run(tmp_path)
    _restore_full(tmp_path, fakebin, containers, d, PYTHONPATH=_site(tmp_path, _FAIL_EXTRACT.format(tree="agents")))
    kept = {name: _aside(tmp_path / name).name for name in ("vol-sessions", "vol-keys", "vol-agents")}
    asked = (f"These folders hold your files from before a restore: the sign-in tokens: {kept['vol-sessions']} in "
             f"the volume vol-sessions; the SSH keys: {kept['vol-keys']} in the volume vol-keys; the agents' files: "
             f"{kept['vol-agents']} in the volume vol-agents.\n"
             "Removing them deletes those files for good. They cannot be brought back.\n"
             "Type 'yes' to remove them: ")
    # The answer comes on a pipe, and the docker CLI reads its input to the end for every run -i.
    r = _run("restore.sh", tmp_path, fakebin, containers, "--remove-kept", stdin="no\n",
             FAKE_VOLUMES=_volumes(tmp_path), OTODOCK_AGENTS_DIR="", FAKE_RUN_DRAINS_STDIN="1")
    assert r.returncode == 1 and asked + "\nAborted. Nothing was removed." in r.stdout
    assert all(_aside(tmp_path / name).name == aside for name, aside in kept.items())
    r = _run("restore.sh", tmp_path, fakebin, containers, "--remove-kept", stdin="yes\n",
             FAKE_VOLUMES=_volumes(tmp_path), OTODOCK_AGENTS_DIR="", FAKE_RUN_DRAINS_STDIN="1")
    assert r.returncode == 0, r.stderr
    assert asked + "\n" in r.stdout
    assert not any(list((tmp_path / name).glob(".pre-restore-*")) for name in kept)
    assert not (vol / "stale.txt").exists() and (tmp_path / "vol-sessions" / TOKEN_FILE[2:]).is_file()


# ── the recover bin ──────────────────────────────────────────────────────────

def test_a_restore_without_the_bins_archive_leaves_the_bins_rows_and_files(tmp_path, fakebin):  # noqa: F811
    containers, _vol = _full_stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"})
    r = _restore_full(tmp_path, fakebin, containers, d)
    assert r.returncode == 0, r.stderr
    assert ("This backup holds no deleted files. The list of deleted files stays as it is on this server."
            in r.stdout)
    assert (tmp_path / "vol-bin" / "helper" / "entry-1").read_text() == "deleted before"
    assert not any("vol-bin" in m for a in _one_offs(tmp_path) for m in _mounts(a))
    assert not any("recover_bin" in " ".join(a) for a in _calls(tmp_path) if a[:1] == ["exec"])


def test_the_bins_rows_and_files_come_back_together(tmp_path, fakebin):  # noqa: F811
    containers, _vol = _full_stack(tmp_path)
    d = _full_run(tmp_path)
    r = _restore_full(tmp_path, fakebin, containers, d)
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in (tmp_path / "vol-bin" / "helper").iterdir()) == ["entry-2"]
    assert not list((tmp_path / "vol-bin").glob(".pre-restore-*")) and _fed(tmp_path)


# ── bare metal ───────────────────────────────────────────────────────────────

def test_a_restore_reads_the_trees_where_the_backup_wrote_them(tmp_path, fakebin):  # noqa: F811
    """On bare metal with no setting, the trees live in the install's data
    folder, as the backup read them."""
    data = tmp_path / "data"
    for tree in ("agents", "sessions", "recover-bin"):
        (data / tree).mkdir(parents=True)
        (data / tree / "before.txt").write_text("old")
    d = _full_run(tmp_path)
    r = _restore(tmp_path, fakebin, [PG_T1], d, OTODOCK_COMPOSE_PROJECT="oto-dock",
                 OTODOCK_POSTGRES_CONTAINER="otodock-postgres", PLATFORM_DATA_DIR=str(data),
                 OTODOCK_SSH_KEYS_DIR=str(tmp_path / "keys"))
    assert r.returncode == 0, r.stderr
    assert (data / "agents" / "helper" / "workspace" / "notes.md").read_text() == "restored"
    assert (data / "sessions" / TOKEN_FILE[2:]).is_file()
    assert (data / "recover-bin" / "helper" / "entry-2").is_file()
    assert (tmp_path / "keys" / "id_ed25519").read_text() == "KEY"
    assert not any((data / tree / "before.txt").exists() for tree in ("agents", "sessions", "recover-bin"))
    assert not (tmp_path / "agents" / "helper").exists(), "never the folder the restore was started from"
    assert "holds no tools" not in r.stdout, "a source install keeps its tools in its checkout"


# ── a 2.0.0 backup ───────────────────────────────────────────────────────────

def test_a_backup_of_2_0_0_is_restored_on_this_release(tmp_path, fakebin):  # noqa: F811
    """The run folder 2.0.0's own backup.sh writes, restored onto another
    install: its trees and its database come back, and the parts 2.0.0 did
    not take are named."""
    assert hashlib.sha256(FIXTURE_BACKUP_2_0_0.read_bytes()).hexdigest() == FIXTURE_BACKUP_2_0_0_SHA256
    source = tmp_path / "source"
    source.mkdir()
    containers, svol = _full_stack(source)
    (svol / "helper" / "workspace").mkdir(parents=True)
    (svol / "helper" / "workspace" / "notes.md").write_text("from 2.0.0")
    (source / "vol-sessions" / "github-tokens").mkdir()
    (source / "vol-sessions" / "github-tokens" / "t.json").write_text('{"access_token": "2.0.0"}')
    env = _env(source, fakebin, containers, FAKE_VOLUMES=_volumes(source), FAKE_DB_VERSION="2.0.0",
               FAKE_KEYS=json.dumps({KEY_A: "JWT_SECRET"}), OTODOCK_AGENTS_DIR="", OTODOCK_BACKUP_RETAIN="0")
    b = subprocess.run(["bash", str(FIXTURE_BACKUP_2_0_0)], cwd=source, env=env, capture_output=True, text=True,
                       timeout=120)
    assert b.returncode == 0, b.stderr
    [run] = list((source / "backups").glob("otodock-*"))
    target = tmp_path / "target"
    target.mkdir()
    containers, vol = _full_stack(target)
    r = _restore_full(target, fakebin, containers, run)
    assert r.returncode == 0, r.stderr
    assert _fed(target) and (vol / "helper" / "workspace" / "notes.md").read_text() == "from 2.0.0"
    assert (target / "vol-sessions" / "github-tokens" / "t.json").read_text() == '{"access_token": "2.0.0"}'
    assert "This backup holds no deleted files." in r.stdout
    assert "This backup holds no skills: on a new server, install them again under Admin, Skills." in r.stdout
    assert (target / "vol-bin" / "helper" / "entry-1").read_text() == "deleted before"
    assert "every key the backup needs is in" in r.stdout
    assert "WARNING" not in r.stderr and "missing:" not in r.stderr and "Traceback" not in r.stderr


# ── what the install is ──────────────────────────────────────────────────────

def _copied(tmp_path, folder: str, *files: str) -> Path:
    """restore.sh copied alone into an install folder holding ``files``."""
    install = tmp_path / folder
    install.mkdir()
    shutil.copy2(SCRIPTS / "restore.sh", install / "restore.sh")
    for name in files:
        (install / name).parent.mkdir(parents=True, exist_ok=True)
        (install / name).write_text("")
    return install


def _checkout(tmp_path, *files: str) -> Path:
    """A checkout: the code beside the scripts, restore.sh in its scripts
    folder, its agents folder holding one file of its own."""
    install = _copied(tmp_path, "install", "proxy/app.py", "docker-compose.yml", "config.env", *files)
    (install / "scripts").mkdir()
    shutil.move(install / "restore.sh", install / "scripts" / "restore.sh")
    (install / "agents").mkdir()
    (install / "agents" / "own.txt").write_text("the checkout's own")
    return install


def _files(folder: Path) -> list[str]:
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*"))


def _restore_in(install: Path, script: Path, tmp_path, fakebin, containers, d, **extra):  # noqa: F811
    """The restore of ``script`` run in ``install``, as _restore runs the stack's."""
    extra = {"FAKE_VOLUMES": json.dumps({"vol-agents": str(tmp_path / "vol-agents"),
                                         "vol-sessions": str(tmp_path / "vol-sessions")}),
             "FAKE_IMAGE_VERSION": "2.1.0", "FAKE_KEYS": json.dumps({KEY_A: "JWT_SECRET"}),
             "OTODOCK_AGENTS_DIR": "", **extra}
    return subprocess.run(["bash", str(script), str(d)], cwd=install, input="yes\n",
                          env=_env(tmp_path, fakebin, containers, **extra), capture_output=True, text=True,
                          timeout=60)


def test_a_checkout_that_runs_in_docker_with_no_server_container_is_refused(tmp_path, fakebin):  # noqa: F811
    """A checkout run through scripts/compose.sh keeps its files in the
    server's volumes. With its database alone running, the restore refuses
    with the commands that work in a checkout, and unpacks nothing into it."""
    install = _checkout(tmp_path)
    before = _files(install)
    d = _full_run(tmp_path)
    r = _restore_in(install, install / "scripts" / "restore.sh", tmp_path, fakebin, [PG_T2], d)
    assert r.returncode == 1
    said = " ".join(r.stderr.split())
    compose = f"bash {install}/scripts/compose.sh"
    assert "this install runs in Docker, and its server container is not there (project otodock)" in said
    assert (f"Start OtoDock once ({compose} up -d), stop it ({compose} stop otodock-proxy otodock-compute "
            "file-tools), then run this restore again.") in said
    assert "docker compose" not in said and r.stderr.rstrip().endswith(NOTHING)
    assert _files(install) == before and not _fed(tmp_path) and not _one_offs(tmp_path)


# Each shape, by what the install is: (its files, its containers, the shell's
# settings). The public stack is a folder with the compose file and .env, no
# code; a checkout in Docker runs the stack's own database service; a checkout
# without Docker runs the t1 file's database and its server as a unit; a new
# server holds the script alone.
# Two databases Compose did not make as the stack's (found by the bare name):
# in a folder with the stack's compose file and no code, the folder decides.
PG_BY_HAND = {"id": "pg-hand", "name": "otodock-postgres", "labels": {}}
PG_OTHER = {"id": "pg-db", "name": "otodock-postgres",
            "labels": {"com.docker.compose.project": "otodock", "com.docker.compose.service": "db"}}
SHAPES = {
    "the public stack": ("stack", PG_T2, {}),
    "the public stack, a database with no label": ("stack", PG_BY_HAND, {}),
    "the public stack, a database of another service": ("stack", PG_OTHER, {}),
    "a checkout in Docker": ("checkout", PG_T2, {}),
    "a checkout without Docker": ("checkout", PG_T1, {"OTODOCK_COMPOSE_PROJECT": "oto-dock",
                                                      "OTODOCK_POSTGRES_CONTAINER": "otodock-postgres"}),
    "a new server": ("empty", None, {}),
}


@pytest.mark.parametrize("shape, server", [
    ("the public stack", True), ("the public stack", False), ("a checkout in Docker", True),
    ("a checkout in Docker", False), ("a checkout without Docker", False), ("a new server", False),
    ("the public stack, a database with no label", False), ("the public stack, a database of another service", False)])
def test_the_restore_knows_the_install_by_what_it_is(tmp_path, fakebin, shape, server):  # noqa: F811
    kind, pg, shell = SHAPES[shape]
    if kind == "stack":
        install = _copied(tmp_path, "install", "docker-compose.yml", ".env", "agents/own.txt")
        script, compose = install / "restore.sh", "docker compose"
    elif kind == "checkout":
        install = _checkout(tmp_path, *(["docker-compose.t1.yml"] if pg is PG_T1 else []))
        script, compose = install / "scripts" / "restore.sh", f"bash {install}/scripts/compose.sh"
    else:
        install = _copied(tmp_path, "install")
        script = install / "restore.sh"
    stack, vol = _stack(tmp_path)
    containers = ([pg] if pg else []) + ([stack[1]] if server else [])
    before = _files(install)
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"})
    r = _restore_in(install, script, tmp_path, fakebin, containers, d,
                    OTODOCK_SSH_KEYS_DIR=str(tmp_path / "keys"), **shell)
    said = " ".join(r.stderr.split())
    if pg is None:
        assert r.returncode == 1 and "no running otodock-postgres container found" in said
    elif pg is PG_T1:
        assert r.returncode == 0, r.stderr
        assert (install / "agents" / "helper" / "workspace" / "notes.md").read_text() == "restored"
        assert ("Restore complete. Start OtoDock with: sudo systemctl start otodock-proxy otodock-compute."
                in r.stdout) and "compose" not in r.stdout + r.stderr
    elif server:
        assert r.returncode == 0, r.stderr
        assert not (vol / "stale.txt").exists() and _files(install) == before
        assert f"Restore complete. Start the platform with: {compose} up -d." in r.stdout
    else:
        assert r.returncode == 1 and f"Start OtoDock once ({compose} up -d)" in said
        assert "this install runs in Docker, and its server container is not there" in said
        assert (vol / "stale.txt").exists() and _files(install) == before
    if pg is not PG_T1 and not server:
        assert not _fed(tmp_path) and _files(install) == before


def test_a_check_never_makes_a_folder(tmp_path, fakebin):  # noqa: F811
    """An install from source with its agents folder and no sessions folder
    yet, and a refused member in the agents' archive: the sessions archive
    is checked first, and nothing is made."""
    install = _copied(tmp_path, "install", "proxy/app.py", "docker-compose.yml")
    (install / "scripts").mkdir()
    shutil.move(install / "restore.sh", install / "scripts" / "restore.sh")
    (install / "agents").mkdir()
    d = _full_run(tmp_path, members={"./ok.txt": "y", "./a/../../evil": "x"})
    r = subprocess.run(["bash", str(install / "scripts" / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n",
                       env=_env(tmp_path, fakebin, [PG_T1], OTODOCK_AGENTS_DIR="", OTODOCK_COMPOSE_PROJECT="oto-dock",
                                OTODOCK_POSTGRES_CONTAINER="otodock-postgres",
                                OTODOCK_SSH_KEYS_DIR=str(tmp_path / "keys")),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1 and "holds an entry that cannot be restored safely" in r.stderr
    assert sorted(p.name for p in install.iterdir()) == ["agents", "docker-compose.yml", "proxy", "scripts"]
    assert not (tmp_path / "keys").exists() and not _fed(tmp_path)


def test_an_install_from_source_without_its_agents_folder_is_refused(tmp_path, fakebin):  # noqa: F811
    install = _copied(tmp_path, "install", "proxy/app.py", "docker-compose.yml")
    (install / "scripts").mkdir()
    shutil.move(install / "restore.sh", install / "scripts" / "restore.sh")
    d = _full_run(tmp_path)
    r = subprocess.run(["bash", str(install / "scripts" / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n",
                       env=_env(tmp_path, fakebin, [PG_T1], OTODOCK_AGENTS_DIR="", OTODOCK_COMPOSE_PROJECT="oto-dock",
                                OTODOCK_POSTGRES_CONTAINER="otodock-postgres"),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 1
    assert f"there is no agents folder at {install}/agents" in r.stderr
    assert f'PLATFORM_DATA_DIR=<folder> bash {install}/scripts/restore.sh "{d}"' in r.stderr
    assert sorted(p.name for p in install.iterdir()) == ["docker-compose.yml", "proxy", "scripts"]


# ── the key ──────────────────────────────────────────────────────────────────

def test_the_key_message_adds_the_backups_keys_and_never_replaces_the_installs_own(tmp_path, fakebin):  # noqa: F811
    containers, _vol = _stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_B: "JWT_SECRET", KEY_A: "CREDENTIAL_ENCRYPTION_KEY entry 2"})
    (d / "env").write_text("JWT_SECRET=from-the-backup\n")
    r = _restore(tmp_path, fakebin, containers, d)
    assert r.returncode == 1
    said = " ".join(r.stderr.split())
    assert f"(missing: JWT_SECRET {KEY_B[:8]}…)" in said
    assert "Add the backup's keys after this install's own, never in their place" in said
    assert f"1. Open the backup's settings file: {d}/env." in said
    assert (f"3. In this install's settings file, {tmp_path}/config.env, add each value at the end of the "
            "CREDENTIAL_ENCRYPTION_KEY line, with a comma before it. If it has no such line, add one: "
            "CREDENTIAL_ENCRYPTION_KEY=<the value>.") in said
    assert "4. Run this restore again." in said and "Start OtoDock once" not in said
    assert "Copy these lines" not in said and "JWT_SECRET, CREDENTIAL_ENCRYPTION_KEY" not in said
    assert not _fed(tmp_path)


def test_a_backup_taken_in_the_middle_restores_with_its_own_env(tmp_path, fakebin):  # noqa: F811
    """A backup taken while the server's pass ran: some secrets under the new
    key, some under JWT_SECRET, so its record names both and no mark. An
    install whose settings file lacks the key is refused, naming it; with the
    backup's own settings file it restores."""
    containers, _vol = _stack(tmp_path)
    key = _fingerprint("the key the pass began with")
    d = _run_dir(tmp_path, keys={key: "CREDENTIAL_ENCRYPTION_KEY entry 1", KEY_A: "JWT_SECRET"}, tree=False)
    (d / "env").write_text(f"JWT_SECRET={JWT_A}\nCREDENTIAL_ENCRYPTION_KEY=the key the pass began with\n")
    r = _restore(tmp_path, fakebin, containers, d)
    assert r.returncode == 1 and f"CREDENTIAL_ENCRYPTION_KEY entry 1 {key[:8]}" in " ".join(r.stderr.split())
    # The record of this install's last start names JWT_SECRET alone: its settings file decides.
    env = _env(tmp_path, fakebin, containers, FAKE_IMAGE_VERSION="2.1.0", OTODOCK_AGENTS_DIR="",
               FAKE_KEYS=json.dumps({KEY_A: "JWT_SECRET"}))
    shutil.copy2(d / "env", tmp_path / "config.env")
    r = subprocess.run(["bash", str(SCRIPTS / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n", text=True,
                       capture_output=True, timeout=60, env=env)
    assert r.returncode == 0, r.stderr
    assert _fed(tmp_path)


def test_the_target_is_read_from_its_own_settings_file(tmp_path, fakebin):  # noqa: F811
    """The keys this install holds are read from its settings file, never
    from the record of its last start: a target that never started is
    checked all the same, and a bare dump is not checked at all."""
    containers, _ = _stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_B: "JWT_SECRET"})
    (d / "env").write_text("JWT_SECRET=x\n")
    r = _restore(tmp_path, fakebin, containers, d, FAKE_KEYS="")
    assert r.returncode == 1 and f"(missing: JWT_SECRET {KEY_B[:8]}…)" in " ".join(r.stderr.split())
    (tmp_path / "docker.log").unlink()
    (tmp_path / "own").mkdir()
    r = _restore(tmp_path, fakebin, containers, _run_dir(tmp_path / "own", keys={KEY_A: "JWT_SECRET"}), FAKE_KEYS="")
    assert r.returncode == 0, r.stderr
    assert f"credential keys: every key the backup needs is in {tmp_path}/config.env." in r.stdout
    dump = tmp_path / "old.sql.gz"
    with gzip.open(dump, "wb") as fh:
        fh.write(b"SELECT 1;\n")
    (tmp_path / "docker.log").unlink()
    r = _restore(tmp_path, fakebin, containers, dump)
    assert r.returncode == 0, r.stderr
    assert "a dump alone" in r.stderr and _fed(tmp_path)
    assert "in the settings file of the install it was taken on" in " ".join(r.stderr.split())
    assert not any(m for a in _one_offs(tmp_path) for m in _mounts(a) if not m.endswith(":ro"))


def test_an_unfinished_backup_asks_every_key_its_record_names(tmp_path, fakebin):  # noqa: F811
    """A backup taken before the server's pass was done (or by 2.0): a
    secret may be under any key its record names, an older entry kept for
    rotation included, so a missing one refuses."""
    containers, _ = _stack(tmp_path)
    k_old = _fingerprint("an older key kept for rotation")
    k_first = _fingerprint("first-key-of-the-test")
    d = _run_dir(tmp_path, keys={k_first: "CREDENTIAL_ENCRYPTION_KEY entry 1", k_old: "CREDENTIAL_ENCRYPTION_KEY entry 2",
                                 KEY_A: "JWT_SECRET"}, tree=False)
    env = _env(tmp_path, fakebin, containers)
    (tmp_path / "config.env").write_text(f"JWT_SECRET={JWT_A}\nCREDENTIAL_ENCRYPTION_KEY=first-key-of-the-test\n")
    r = subprocess.run(["bash", str(SCRIPTS / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n", text=True,
                       capture_output=True, timeout=60, env={**env, **_restore_extra(tmp_path)})
    assert r.returncode == 1 and f"(missing: CREDENTIAL_ENCRYPTION_KEY entry 2 {k_old[:8]}…)" in " ".join(r.stderr.split())
    assert not _fed(tmp_path)


def test_a_backup_whose_mark_was_set_during_its_dump_asks_every_key(tmp_path, fakebin):  # noqa: F811
    """The server's pass set its mark while this release's backup.sh dumped
    the database: the run carries no mark, so its restore asks every key its
    record names, the sign-in secret among them."""
    k_first = _fingerprint("first-key-of-the-test")
    source = tmp_path / "source"
    source.mkdir()
    containers, _ = _full_stack(source)
    env = _env(source, fakebin, containers, FAKE_VOLUMES=_volumes(source), FAKE_DB_VERSION="2.1.0",
               FAKE_KEYS=json.dumps({k_first: "CREDENTIAL_ENCRYPTION_KEY entry 1", KEY_A: "JWT_SECRET"}),
               FAKE_DUMP_SETS_ROWS_KEY=k_first, OTODOCK_AGENTS_DIR="", OTODOCK_BACKUP_RETAIN="0")
    (source / "config.env").write_text(f"JWT_SECRET={JWT_A}\nCREDENTIAL_ENCRYPTION_KEY=first-key-of-the-test\n")
    b = subprocess.run(["bash", str(SCRIPTS / "backup.sh")], cwd=source, env=env, capture_output=True, text=True,
                       timeout=120)
    assert b.returncode == 0, b.stderr
    [run] = list((source / "backups").glob("otodock-*"))
    target = tmp_path / "target"
    target.mkdir()
    containers, _ = _stack(target)
    env = _env(target, fakebin, containers)
    (target / "config.env").write_text("JWT_SECRET=this-install-alone\nCREDENTIAL_ENCRYPTION_KEY=first-key-of-the-test\n")
    r = subprocess.run(["bash", str(SCRIPTS / "restore.sh"), str(run)], cwd=target, input="yes\n", text=True,
                       capture_output=True, timeout=60, env={**env, **_restore_extra(target)})
    assert r.returncode == 1 and f"(missing: JWT_SECRET {KEY_A[:8]}…)" in " ".join(r.stderr.split()), r.stderr
    assert not _fed(target)


def test_a_whole_line_key_never_refuses_a_restore_by_itself(tmp_path, fakebin):  # noqa: F811
    """A key line of two values records one more key, the line read whole
    as 1.7.0 read it. No step of the key message can add that key (its value
    holds commas): a restore that lacks it goes on and says so in one line."""
    containers, _ = _stack(tmp_path)
    k1, k2 = _fingerprint("first-value-of-the-test"), _fingerprint("second-value-of-the-test")
    whole = _fingerprint("first-value-of-the-test,second-value-of-the-test")
    d = _run_dir(tmp_path, keys={k1: "CREDENTIAL_ENCRYPTION_KEY entry 1", k2: "CREDENTIAL_ENCRYPTION_KEY entry 2",
                                 whole: "CREDENTIAL_ENCRYPTION_KEY as one value", KEY_A: "JWT_SECRET"}, tree=False)
    env = _env(tmp_path, fakebin, containers)
    (tmp_path / "config.env").write_text(
        "JWT_SECRET=this-install-alone\nCREDENTIAL_ENCRYPTION_KEY=this-install-own,first-value-of-the-test,"
        f"second-value-of-the-test,{JWT_A}\n")
    r = subprocess.run(["bash", str(SCRIPTS / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n", text=True,
                       capture_output=True, timeout=60, env={**env, **_restore_extra(tmp_path)})
    assert r.returncode == 0, r.stderr
    said = " ".join(r.stderr.split())
    assert ("WARNING: a password or sign-in stored by OtoDock 1.7.0 opens only with the backup's "
            "CREDENTIAL_ENCRYPTION_KEY line exactly as it is.") in said
    assert "missing:" not in said and _fed(tmp_path)
    # The mark says every secret is under the first key: the whole line locks none, and nothing is said of it.
    _mark_done(d, k1)
    (tmp_path / "docker.log").unlink()
    r = subprocess.run(["bash", str(SCRIPTS / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n", text=True,
                       capture_output=True, timeout=60, env={**env, **_restore_extra(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert "1.7.0" not in r.stderr and _fed(tmp_path)


def test_a_backup_that_names_no_keys_is_restored_with_a_calm_line(tmp_path, fakebin):  # noqa: F811
    """A run taken before OtoDock's first start after a restore names no
    keys: the restore says so plainly, on its output, and goes on. Postgres's
    notices about what the schema's drop takes with it are not said."""
    containers, _ = _stack(tmp_path)
    d = _run_dir(tmp_path, tree=False)
    r = _restore(tmp_path, fakebin, containers, d)
    assert r.returncode == 0, r.stderr
    assert ("credential keys: the backup names none, so none is checked (it was taken before OtoDock's first "
            "start after a restore, or by a release before 1.8).") in " ".join(r.stdout.split())
    assert "key check is skipped" not in r.stderr
    drop = [a for a in _calls(tmp_path) if "DROP SCHEMA IF EXISTS public CASCADE" in a]
    assert drop and drop[0].index("SET client_min_messages = warning") < drop[0].index(
        "DROP SCHEMA IF EXISTS public CASCADE")


def test_marks_that_cannot_be_written_stop_the_restore_and_say_what_to_run(tmp_path, fakebin):  # noqa: F811
    """The restore's marks, the key's among them, are one statement: written
    whole or not at all. One that fails is said, with the line that writes
    them before the first start, and never ends in "Restore complete"."""
    containers, _ = _stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"}, tree=False)
    r = _restore(tmp_path, fakebin, containers, d, FAKE_PSQL_FAIL="credential_key_awaited")
    assert r.returncode == 1 and "Restore complete" not in r.stdout
    assert ("the database is back, but the restore could not mark it as restored. Before OtoDock starts, run: "
            f"bash {SCRIPTS / 'restore.sh'} --marks-only") in " ".join(r.stderr.split())
    assert "The restore stopped while it put back the database." not in r.stderr
    marks = [a for a in _calls(tmp_path) if a[:1] == ["exec"] and "platform_restored" in " ".join(a)]
    assert len(marks) == 1 and "'credential_key_fingerprints'" in " ".join(marks[0])
    (tmp_path / "docker.log").unlink()
    r = _run("restore.sh", tmp_path, fakebin, containers, "--marks-only", OTODOCK_AGENTS_DIR="",
             FAKE_PSQL_FAIL="credential_key_awaited")
    assert r.returncode == 1 and "the marks could not be written to the database." in r.stderr
    assert NOTHING in r.stderr


def test_a_finished_backup_asks_its_first_key_alone(tmp_path, fakebin):  # noqa: F811
    """The server's pass was done for its first key (the manifest's mark):
    every secret is under it, so the older entries and JWT_SECRET are not
    asked."""
    containers, _ = _stack(tmp_path)
    k_first = _fingerprint("first-key-of-the-test")
    d = _run_dir(tmp_path, keys={k_first: "CREDENTIAL_ENCRYPTION_KEY entry 1", KEY_B: "CREDENTIAL_ENCRYPTION_KEY entry 2",
                                 KEY_A: "JWT_SECRET"}, tree=False)
    _mark_done(d, k_first)
    env = _env(tmp_path, fakebin, containers)
    (tmp_path / "config.env").write_text("JWT_SECRET=this-install-alone\nCREDENTIAL_ENCRYPTION_KEY=first-key-of-the-test\n")
    r = subprocess.run(["bash", str(SCRIPTS / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n", text=True,
                       capture_output=True, timeout=60, env={**env, **_restore_extra(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert _fed(tmp_path)
    # The mark names another key than its first: every key the record names is asked.
    (tmp_path / "docker.log").unlink()
    _mark_done(d, KEY_B)
    r = subprocess.run(["bash", str(SCRIPTS / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n", text=True,
                       capture_output=True, timeout=60, env={**env, **_restore_extra(tmp_path)})
    assert r.returncode == 1 and "missing:" in r.stderr


def test_a_backup_taken_after_a_start_without_the_key_asks_every_key(tmp_path, fakebin):  # noqa: F811
    """A start that found its key missing cleared the pass's mark: a backup
    taken then carries no mark and asks every key its record names."""
    containers, _ = _stack(tmp_path)
    k_first = _fingerprint("first-key-of-the-test")
    d = _run_dir(tmp_path, keys={k_first: "CREDENTIAL_ENCRYPTION_KEY entry 1", KEY_A: "JWT_SECRET"}, tree=False)
    env = _env(tmp_path, fakebin, containers)
    r = subprocess.run(["bash", str(SCRIPTS / "restore.sh"), str(d)], cwd=tmp_path, input="yes\n", text=True,
                       capture_output=True, timeout=60, env={**env, **_restore_extra(tmp_path)})
    assert r.returncode == 1 and f"(missing: CREDENTIAL_ENCRYPTION_KEY entry 1 {k_first[:8]}…)" in " ".join(r.stderr.split())


def test_a_restore_clears_the_mark_of_the_pass(tmp_path, fakebin):  # noqa: F811
    containers, _ = _stack(tmp_path)
    r = _restore(tmp_path, fakebin, containers, _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"}))
    assert r.returncode == 0, r.stderr
    assert any(a[:1] == ["exec"] and "credential_rows_key" in " ".join(a) and "DELETE" in " ".join(a)
               for a in _calls(tmp_path))


def _mark_done(d: Path, fingerprint: str) -> None:
    lines = [ln for ln in (d / "manifest").read_text().splitlines() if not ln.startswith("credential_rows_key=")]
    lines.insert(-1, f"credential_rows_key={fingerprint}")
    (d / "manifest").write_text("\n".join(lines) + "\n")


def _restore_extra(tmp_path) -> dict:
    return {"FAKE_VOLUMES": json.dumps({"vol-agents": str(tmp_path / "vol-agents"),
                                        "vol-sessions": str(tmp_path / "vol-sessions")}),
            "FAKE_IMAGE_VERSION": "2.1.0", "FAKE_KEYS": "", "OTODOCK_AGENTS_DIR": ""}


# ── the restore's order and the trees' table ─────────────────────────────────

def test_the_restore_puts_back_every_part_a_backup_holds_and_names_each():
    text = (SCRIPTS / "restore.sh").read_text()
    order = re.search(r'^RESTORE_ORDER="([^"]+)"$', text, re.M).group(1).split()
    names = [row[0] for row in _trees()]
    assert sorted(order) == sorted(names) and len(order) == len(set(order))
    words = re.search(r"^tree_words\(\) \{.*?^\}", text, re.S | re.M).group(0)
    for name in names:
        assert re.search(rf"^\s+{re.escape(name)}\) echo \"the ", words, re.M), name


def test_a_backup_with_the_override_file_says_to_copy_it_back(tmp_path, fakebin):  # noqa: F811
    containers, _vol = _stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"})
    (d / "docker-compose.override.yml").write_text("services: {}\n")
    r = _restore(tmp_path, fakebin, containers, d)
    assert r.returncode == 0, r.stderr
    said = " ".join(r.stdout.split())
    assert ("The backup holds the install's docker-compose.override.yml (its shared folders and other changes). "
            f'Copy it from "{d}" into the install folder before OtoDock starts.') in said


def test_the_schemas_owner_is_set_before_the_marks(tmp_path, fakebin):  # noqa: F811
    """The schema the restore recreated belongs to its superuser until it is
    given to OtoDock's own account, which a start's migrations need. That
    comes right after the dump and before the marks: a run that stops at its
    marks has already done it."""
    containers, _ = _stack(tmp_path)
    d = _run_dir(tmp_path, keys={KEY_A: "JWT_SECRET"}, tree=False)
    _restore(tmp_path, fakebin, containers, d, FAKE_SCHEMA_OWNER="otodock_admin", FAKE_APP_ROLE="1",
             FAKE_PSQL_FAIL="platform_restored")
    calls = [" ".join(a) for a in _calls(tmp_path) if a[:1] == ["exec"]]
    owner = [i for i, c in enumerate(calls) if "ALTER SCHEMA public OWNER TO otodock" in c]
    marks = [i for i, c in enumerate(calls) if "platform_restored" in c]
    assert owner and marks and owner[0] < marks[0], calls

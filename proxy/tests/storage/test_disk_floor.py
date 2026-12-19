"""The reading of the agents folder's disk and the line under which new work
stops (``storage/files/disk_floor``): a reading that cannot be trusted, or one
too old, refuses nothing.

Run: cd proxy && venv/bin/pytest tests/storage/test_disk_floor.py -v
"""

from __future__ import annotations

import shutil
from collections import namedtuple
from types import SimpleNamespace

import pytest

import config
from storage.files import disk_floor

_MIB = 1024 * 1024
_Usage = namedtuple("_Usage", "total used free")


@pytest.fixture
def disk(monkeypatch):
    """A disk of 100 GB whose free space a test sets, and the two keys at
    their defaults."""
    state = {"free": 50 * 1024 * _MIB}

    def usage(_path):
        if isinstance(state["free"], Exception):
            raise state["free"]
        return _Usage(100 * 1024 * _MIB, 0, state["free"])
    monkeypatch.setattr(shutil, "disk_usage", usage)
    monkeypatch.setattr(config, "MIN_FREE_DISK_MB", 5120)
    monkeypatch.setattr(config, "MIN_FREE_DISK_PCT", 5.0)
    disk_floor.reset_for_tests()
    yield state
    disk_floor.reset_for_tests()


def _mountinfo(tmp_path, point: str, root: str) -> str:
    path = tmp_path / "mountinfo"
    path.write_text(
        "22 1 253:0 / / rw,relatime shared:1 - ext4 /dev/mapper/vg-root rw\n"
        f"1234 22 253:0 {root} {point} rw,relatime - ext4 /dev/mapper/vg-root rw\n")
    return str(path)


def test_under_the_floor_new_work_stops_and_over_it_starts_again(disk, tmp_path):
    disk["free"] = 4 * 1024 * _MIB
    disk_floor.sample(tmp_path, in_docker=False)
    assert disk_floor.full()
    disk["free"] = 6 * 1024 * _MIB
    disk_floor.sample(tmp_path, in_docker=False)
    assert not disk_floor.full()


def test_no_reading_refuses_nothing(disk):
    assert disk_floor.last() is None and not disk_floor.full()


def test_a_reading_older_than_a_minute_refuses_nothing(disk, tmp_path, monkeypatch):
    # A reading at a whole second: its minute after is exact in floating point.
    monkeypatch.setattr(disk_floor, "time", SimpleNamespace(monotonic=lambda: 1000.0))
    disk["free"] = 1 * _MIB
    reading = disk_floor.sample(tmp_path, in_docker=False)
    assert reading.at == 1000.0
    assert disk_floor.full(now=reading.at + disk_floor.FRESH_S)
    assert not disk_floor.full(now=reading.at + disk_floor.FRESH_S + 1)


def test_a_folder_that_cannot_be_read_refuses_nothing(disk, tmp_path):
    disk["free"] = FileNotFoundError(2, "No such file or directory")
    reading = disk_floor.sample(tmp_path / "gone", in_docker=False)
    assert reading.unknown.startswith(f"The agents folder {tmp_path / 'gone'} cannot be read")
    assert not disk_floor.full()


def test_in_docker_a_folder_that_is_no_mount_refuses_nothing(disk, tmp_path):
    disk["free"] = 1 * _MIB
    info = _mountinfo(tmp_path, "/elsewhere", "/var/lib/docker/volumes/otodock-agents/_data")
    reading = disk_floor.sample(tmp_path, in_docker=True, mountinfo=info)
    assert reading.unknown == f"The agents folder {tmp_path} is no mount of its own."
    assert not disk_floor.full()


def test_in_docker_the_agents_volume_is_named(disk, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OTODOCK_AGENTS_VOLUME", "otodock-agents")
    disk["free"] = 1 * _MIB
    info = _mountinfo(tmp_path, str(tmp_path), "/var/lib/docker/volumes/otodock-agents/_data")
    reading = disk_floor.sample(tmp_path, in_docker=True, mountinfo=info)
    assert (reading.where, reading.unknown) == ("the volume otodock-agents", "")
    assert disk_floor.full()


def test_in_docker_a_folder_an_override_binds_is_named_by_its_path(disk, tmp_path):
    folder = tmp_path / "my agents"
    info = _mountinfo(tmp_path, str(folder).replace(" ", "\\040"), "/srv/otodock/agents")
    reading = disk_floor.sample(folder, in_docker=True, mountinfo=info)
    assert (reading.where, reading.unknown) == (str(folder), "")


def test_the_percentage_never_stops_new_work(disk, tmp_path, monkeypatch):
    """5 % of a 4 TB disk is 200 GB: only the key in megabytes stops work."""
    monkeypatch.setattr(config, "MIN_FREE_DISK_PCT", 50.0)
    disk["free"] = 10 * 1024 * _MIB
    disk_floor.sample(tmp_path, in_docker=False)
    assert not disk_floor.full()


def test_at_zero_new_work_never_stops(disk, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MIN_FREE_DISK_MB", 0)
    disk["free"] = 0
    disk_floor.sample(tmp_path, in_docker=False)
    assert disk_floor.new_work_floor_bytes() == 0 and not disk_floor.full()


def test_the_notice_line_is_the_larger_of_twice_the_floor_and_the_share(disk, monkeypatch):
    total = 100 * 1024 * _MIB
    assert disk_floor.notice_floor_bytes(total) == 10 * 1024 * _MIB
    monkeypatch.setattr(config, "MIN_FREE_DISK_PCT", 20.0)
    assert disk_floor.notice_floor_bytes(total) == 20 * 1024 * _MIB

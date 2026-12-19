"""The free disk an install keeps (``OTODOCK_MIN_FREE_DISK_MB`` and
``OTODOCK_MIN_FREE_DISK_PCT``): the one rule an upload and the Recover bin ask
before they write, and the reading new work asks before it starts.

The reading is of the filesystem that holds the agents folder, where every
session, upload and engine writes. The health loop takes it every few seconds
(``services/infra/health_parts``); ``full`` reads the last one from memory. A
reading that cannot be trusted, or that is older than ``FRESH_S``, refuses
nothing: a misread mount must never stop an install's work.
"""

import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import config

_MIB = 1024 * 1024

#: A reading older than this is no reading: the loop that takes them stopped.
FRESH_S = 60.0


def leaves_floor(path: Path, incoming: int) -> bool:
    """Whether ``incoming`` more bytes under ``path`` leave the filesystem
    above the floor (the larger of ``MIN_FREE_DISK_MB`` and
    ``MIN_FREE_DISK_PCT``; both 0 = no floor). One statvfs: run it where the
    caller already blocks (a thread), never on the loop, and on a directory
    that exists."""
    floor_mb = config.MIN_FREE_DISK_MB
    floor_pct = config.MIN_FREE_DISK_PCT
    if floor_mb <= 0 and floor_pct <= 0:
        return True
    usage = shutil.disk_usage(path)
    floor = max(floor_mb * 1024 * 1024, int(usage.total * floor_pct / 100.0))
    return usage.free - incoming >= floor


@dataclass(frozen=True)
class Reading:
    """One reading of the agents folder's filesystem. ``where`` names it for
    the admins (the agents volume by its name, else the folder); ``unknown``
    says why it cannot be trusted, "" when it can."""
    free: int
    total: int
    at: float
    where: str
    unknown: str = ""


_last: Reading | None = None


def _unescape(field: str) -> str:
    """A ``mountinfo`` path, its octal escapes (``\\040`` for a space) read back."""
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _mount_root(path: str, mountinfo: str = "/proc/self/mountinfo") -> str | None:
    """The root of the mount whose mount point is ``path`` (what it shows of
    its source), None when ``path`` is no mount point of its own."""
    try:
        with open(mountinfo, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return None
    for line in lines:
        fields = line.split(" ")
        if len(fields) > 4 and _unescape(fields[4]) == path:
            return _unescape(fields[3])
    return None


def sample(path: Path, *, in_docker: bool | None = None, mountinfo: str = "/proc/self/mountinfo") -> Reading:
    """One reading of the filesystem that holds ``path``, kept for ``full``.
    In Docker the folder must be a mount of its own (the agents volume, or a
    folder an override binds there): the container's own layer is no data
    disk. Without Docker the folder must exist. Blocking: run it in a thread."""
    global _last
    in_docker = config.RUNNING_IN_DOCKER if in_docker is None else in_docker
    folder = str(Path(path))
    where, unknown = folder, ""
    if in_docker:
        root = _mount_root(folder, mountinfo)
        if root is None:
            unknown = f"The agents folder {folder} is no mount of its own."
        elif f"/volumes/{config.OTODOCK_AGENTS_VOLUME}/" in f"{root}/":
            where = f"the volume {config.OTODOCK_AGENTS_VOLUME}"
    free = total = 0
    if not unknown:
        try:
            usage = shutil.disk_usage(folder)
            free, total = usage.free, usage.total
        except OSError as e:
            unknown = f"The agents folder {folder} cannot be read: {os.strerror(e.errno or 0) or e}."
    _last = Reading(free=free, total=total, at=time.monotonic(), where=where, unknown=unknown)
    return _last


def last() -> Reading | None:
    return _last


def new_work_floor_bytes() -> int:
    """Under this much free space new work does not start (``MIN_FREE_DISK_MB``
    alone: a share of a large disk would stop work far too early); 0 = never."""
    return max(0, config.MIN_FREE_DISK_MB) * _MIB


def notice_floor_bytes(total: int) -> int:
    """Under this much free space the admins are told: the larger of twice the
    new-work floor and the upload floor's share of the disk."""
    return max(2 * new_work_floor_bytes(), int(total * max(0.0, config.MIN_FREE_DISK_PCT) / 100.0))


def fresh(reading: Reading | None, now: float | None = None) -> bool:
    """A trusted reading taken within ``FRESH_S``."""
    if reading is None or reading.unknown:
        return False
    now = time.monotonic() if now is None else now
    return now - reading.at <= FRESH_S


def full(now: float | None = None) -> bool:
    """Whether new work must not start: a fresh, trusted reading under the
    new-work floor. No reading, an old one or one that is not trusted: no."""
    floor = new_work_floor_bytes()
    reading = _last
    return floor > 0 and fresh(reading, now) and reading is not None and reading.free < floor


def reset_for_tests() -> None:
    global _last
    _last = None

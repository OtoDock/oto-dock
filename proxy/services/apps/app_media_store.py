"""An app's own media: copies of files a person put there, which the app
shows to its members and, when its list says so, to a link's visitor
(SECURITY-DECISIONS 42).

The copies sit in ``app-data/<bucket>/<slug>.media/``, BESIDE the app's
data folder and never inside it: the app's server mounts the data folder
alone (``app_sandbox``), so it can neither write, link, rename nor delete
anything here, and no file here is the server's. A slug holds no dot, so the
name meets no app's own folder; ``viewer_data`` keeps ``<slug>.viewers/``
beside the data folder for the same reason. The backup carries the folder
with the agents tree, a purge and a user delete remove it, a hard unpin
keeps it with the data folder (a later pin of the slug finds it).

``index.json`` beside the copies is the record: one entry per copy, its
kind, size and title, the declared folder it came through, who put it and
when. Only the platform reads it. It is the list of what may be served: a
name it does not list is never opened, listed or given an address. The
manager rule reads the folders it names (:func:`sources`), and a record that
cannot be read counts as a folder beyond every pick, never as none.

Every name is opened from the agents root with no link followed, at the
folder and below it (``safe_fs``). One lock per bucket holds the record's
steps of a put (:func:`begin`, then the end of :func:`finish`), a remove and
the record's write together, never a copy's bytes: those are written outside
the lock, on a lane of the file-commit pool. A copy in progress is in the
record from its first byte, marked ``copying``, owned by the process that
writes it. An entry so marked that no copy of this process owns (a restart
cut it short, or it failed while the record could not be written again) is
read as absent by every reader, and the next write of the record takes it
out. The reads take no lock, since the record is replaced in one rename.
One process writes an app's media, the proxy: the sweep, a copy's temporary
file being made and its rename all run under the bucket's lock, and the
running copy's temporary name is known (``_temps``) before the file exists,
so a temporary file no running copy owns is a cut copy's and goes at the
next step under the lock. Synchronous: call these off the loop.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import config
from services.apps import app_quota, media_links, releases
from services.infra import safe_fs
from services.infra.path_confinement import join_under
from storage.files import disk_floor

logger = logging.getLogger("otodock.apps")

MEDIA_SUFFIX = ".media"
INDEX_NAME = "index.json"
INDEX_MAX_BYTES = 4 * 1024 * 1024
# A put's copy runs under this name until it is complete; no media name
# looks like it, so nothing serves it.
TEMP_PREFIX = ".put-"
STALE_S = 3600.0
COPIES_MAX = 2000
COPY_CHUNK = 1024 * 1024
# The name a put gives a copy: 128 random bits and the kind's suffix.
NAME_RE = re.compile(r"[A-Za-z0-9_-]{22}\.[a-z0-9]{2,5}")
# The folder an unreadable record counts as: beyond every pick of the
# External identities card, and named so in a manager's notice.
UNKNOWN_SOURCE = "its media (source unknown)"

DAMAGED = "The app's media cannot be read. A manager can remove them all."
CHANGED = "The file changed. Try again."
NO_DISK = "Not enough free disk space on the platform for this copy."
STILL_COPYING = "This file is still being copied."
REMOVED_WHILE = "The copy was removed while it ran."
FAILED = "The copy failed. Try again."
STORAGE_FULL = "The copy reached the storage limit. Free space or raise the limit."
# The file-commit lane that writes the copies' bytes (``core/file_commit``).
COPY_LANE = "app-media-copies"
# How long the put waits for its copy before it answers "copying": a small
# file lands within it, and the request holds its place no longer.
FIRST_WAIT_S = 1.0
# How long a failed copy's reason is kept for the host's wait call.
FAILED_KEEP_S = 600.0
FAILED_MAX = 1000

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()
# The copies this process is writing, by (root, folder, name): the bytes each
# has yet to write. The storage check counts those of the copy's bucket, the
# disk floor those of every bucket.
_running: dict[tuple[str, str, str], int] = {}
_running_guard = threading.Lock()
# Each copy that failed, by (root, folder, name): its reason and when.
_failed: OrderedDict[tuple[str, str, str], tuple[str, float]] = OrderedDict()
# The temporary file of each running copy, which the sweep never takes.
_temps: dict[tuple[str, str, str], str] = {}


class MediaDamaged(Exception):
    """The media folder is not a real folder, or its record is missing
    beside copies, unreadable or not as the platform writes it."""


def media_dir(row: dict) -> Path:
    agent_dir = config.get_agent_dir(row["agent"])
    return join_under(releases.data_root(agent_dir, row.get("username") or ""),
                      f"{row['slug']}{MEDIA_SUFFIX}")


def _place(row: dict) -> tuple[str, str]:
    return releases.agents_rel(media_dir(row))


def _lock(row: dict) -> threading.Lock:
    key = f"{row.get('agent') or ''}/{row.get('username') or ''}"
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


def version_of(st: os.stat_result) -> str:
    """What a dry run hands the dialog and the copy compares: the file's
    size, change time, inode and device. Only the system's root can set a
    change time."""
    return f"{st.st_size}-{st.st_ctime_ns}-{st.st_ino}-{st.st_dev}"


def _names(root: str, rel: str) -> list[str]:
    walk = safe_fs.walk_beneath(root, rel)
    try:
        step = next(walk)
        return [*step.files, *step.dirs, *step.symlinks, *step.other]
    except StopIteration:
        return []
    finally:
        walk.close()


def _entry_ok(name: str, entry) -> bool:
    return (NAME_RE.fullmatch(name) is not None and isinstance(entry, dict)
            and all(isinstance(entry.get(k), str) and entry.get(k) for k in ("kind", "folder"))
            and isinstance(entry.get("size"), int) and isinstance(entry.get("title", ""), str)
            and isinstance(entry.get("copying", False), bool))


def _key(row: dict, name: str) -> tuple[str, str, str]:
    return (*_place(row), name)


def _owned(row: dict, name: str) -> bool:
    with _running_guard:
        return _key(row, name) in _running


def _live(row: dict, copies: dict[str, dict]) -> dict[str, dict]:
    """The record as every reader takes it: an entry marked ``copying`` that
    no copy of this process owns is absent."""
    return {n: e for n, e in copies.items() if not e.get("copying") or _owned(row, n)}


def read_index(row: dict) -> dict[str, dict]:
    """The copies by name, ``{}`` when the app has no media folder.
    ``MediaDamaged`` when the folder is not a real one, when its record is
    absent while the folder holds anything but a copy in progress, or when
    the record cannot be read as the platform writes it."""
    root, rel = _place(row)
    kind = safe_fs.kind_beneath(root, rel)
    if kind.kind == "missing":
        return {}
    if kind.kind != "dir":
        raise MediaDamaged(rel)
    index = f"{rel}/{INDEX_NAME}"
    found = safe_fs.kind_beneath(root, index)
    if found.kind == "missing":
        if any(not n.startswith(TEMP_PREFIX) for n in _names(root, rel)):
            raise MediaDamaged(index)
        return {}
    try:
        doc = json.loads(safe_fs.read_bytes_beneath(root, index, max_size=INDEX_MAX_BYTES))
    except (OSError, ValueError) as exc:
        raise MediaDamaged(index) from exc
    copies = doc.get("copies") if isinstance(doc, dict) else None
    if not isinstance(copies, dict) or not all(_entry_ok(n, e) for n, e in copies.items()):
        raise MediaDamaged(index)
    return copies


@dataclass(frozen=True)
class Held:
    """What the app's media hold, the record read once: the declared folders
    the copies came through, none twice (one folder no pick opens, alone,
    when the record cannot be read), how many copies and their bytes."""
    folders: tuple[str, ...] = ()
    count: int = 0
    size: int = 0

    @property
    def damaged(self) -> bool:
        return self.folders == (UNKNOWN_SOURCE,)


def held(row: dict) -> Held:
    """The record read once, for the manager rule and the card. A copy in
    progress counts from its first byte."""
    try:
        copies = _live(row, read_index(row))
    except MediaDamaged:
        return Held((UNKNOWN_SOURCE,))
    found: list[str] = []
    for entry in copies.values():
        if entry["folder"] not in found:
            found.append(entry["folder"])
    return Held(tuple(found), len(copies), sum(entry["size"] for entry in copies.values()))


def sources(row: dict) -> tuple[str, ...]:
    """The declared folders the app's copies came through, none twice; one
    folder that no pick opens when the record cannot be read."""
    return held(row).folders


def list_media(row: dict) -> list[dict]:
    """``media.list``: each copy's name, kind, size and title, never the
    folder it came from or who put it."""
    try:
        copies = read_index(row)
    except MediaDamaged as exc:
        raise ValueError(DAMAGED) from exc
    return [{"name": n, "kind": e["kind"], "size": e["size"], "title": e.get("title", "")}
            for n, e in copies.items() if not e.get("copying")]


def describe(row: dict, name: str) -> dict:
    """One copy as ``list_media`` shows it: what the host's question about
    a removal names. Raises ``ValueError``."""
    found = next((c for c in list_media(row) if c["name"] == name), None)
    if found is None:
        raise ValueError("no such media file")
    return found


def open_copy(row: dict, name: str) -> media_links.MediaFile:
    """One copy the record lists, opened with no link followed, its kind by
    the name and by the leading bytes. Raises ``ValueError``."""
    if not isinstance(name, str) or NAME_RE.fullmatch(name) is None:
        raise ValueError("no such media file")
    try:
        copies = _live(row, read_index(row))
    except MediaDamaged as exc:
        raise ValueError(DAMAGED) from exc
    if name not in copies:
        raise ValueError("no such media file")
    if copies[name].get("copying"):
        raise ValueError(STILL_COPYING)
    kind = media_links.copy_kind_of(name)
    if kind is None:
        raise ValueError("no such media file")
    root, rel = _place(row)
    try:
        fd, st = safe_fs.open_regular_for_read(root, f"{rel}/{name}")
    except OSError as exc:
        raise ValueError("no such media file") from exc
    try:
        if not kind.check(os.pread(fd, media_links.HEAD_BYTES, 0)):
            raise ValueError("the file is not what its name says")
    except BaseException:
        os.close(fd)
        raise
    return media_links.MediaFile(fd, st, name, kind.kind, kind.mime, str(copies[name].get("title") or name))


def _write_index(row: dict, copies: dict[str, dict]) -> None:
    releases.write_atomic(media_dir(row) / INDEX_NAME,
                          json.dumps({"copies": copies}, sort_keys=True, separators=(",", ":")))


def _sweep(root: str, rel: str, listed: dict[str, dict]) -> None:
    """Under the bucket's lock: remove a temporary file no copy of this
    process is writing (a copy a stop or a crash cut) at once, and a file the
    record does not list once it is older than ``STALE_S``."""
    now = time.time()
    with _running_guard:
        writing = {temp for (r, f, _n), temp in _temps.items() if (r, f) == (root, rel)}
    for name in _names(root, rel):
        if name == INDEX_NAME or name in listed or name in writing:
            continue
        with contextlib.suppress(OSError):
            st = safe_fs.lstat_beneath(root, f"{rel}/{name}")
            if name.startswith(TEMP_PREFIX) or now - st.st_mtime >= STALE_S:
                safe_fs.unlink_beneath(root, f"{rel}/{name}", missing_ok=True)


def _copy_exactly(src: int, dst: int, size: int, version: str,
                  key: tuple[str, str, str] | None = None) -> None:
    """``size`` bytes of ``src`` into ``dst``; ``ValueError`` when the file
    ends early, holds more at the end or changed while it was read. ``key``:
    the running copy whose bytes still to write the disk floor counts."""
    done = 0
    while done < size:
        chunk = os.pread(src, min(COPY_CHUNK, size - done), done)
        if not chunk:
            raise ValueError(CHANGED)
        view = memoryview(chunk)
        while view:
            view = view[os.write(dst, view):]
        done += len(chunk)
        if key is not None:
            with _running_guard:
                if key in _running:
                    _running[key] = size - done
    if os.pread(src, 1, size) or version_of(os.fstat(src)) != version:
        raise ValueError(CHANGED)
    os.fsync(dst)


@dataclass
class Copy:
    """A copy whose record's entry is written and whose bytes are not:
    :func:`finish` writes them. It owns ``src``, a duplicate of the source's
    descriptor, read at the version the person's question named, and
    ``dst``, its temporary file, made under the bucket's lock."""
    row: dict
    name: str
    temp: str
    src: int
    dst: int
    size: int
    version: str
    kind: str
    title: str


def _remember_failed(key: tuple[str, str, str], reason: str) -> None:
    now = time.monotonic()
    with _running_guard:
        _failed[key] = (reason, now)
        _failed.move_to_end(key)
        while _failed and (len(_failed) > FAILED_MAX or now - next(iter(_failed.values()))[1] > FAILED_KEEP_S):
            _failed.popitem(last=False)


def _bucket(rel: str) -> str:
    return rel.rsplit("/", 1)[0]


def begin(row: dict, src: int, st: os.stat_result, *, title: str, folder: str, by: str) -> Copy:
    """Step one of a copy, under the bucket's lock: every gate, the storage
    check (the bytes the bucket's running copies have yet to write), the
    disk floor (those of every bucket), then the copy marked as running, its
    temporary file made and its entry written, marked ``copying``, so the
    copy counts for the manager rule from its first byte. No file of the
    copy is made in the folder outside the lock. Raises ``ValueError`` with
    its sentence."""
    kind = media_links.copy_kind_of(title)
    if kind is None:
        raise ValueError(media_links.NOT_A_KIND)
    suffix = title[title.rfind("."):].lower()
    version = version_of(st)
    with _lock(row):
        root, rel = _place(row)
        found = safe_fs.kind_beneath(root, rel)
        if found.kind not in ("missing", "dir"):
            raise ValueError(DAMAGED)
        try:
            copies = _live(row, read_index(row))
        except MediaDamaged as exc:
            raise ValueError(DAMAGED) from exc
        with _running_guard:
            pending = sum(_running.values())
            in_bucket = sum(left for (r, f, _n), left in _running.items()
                            if r == root and _bucket(f) == _bucket(rel))
        why = app_quota.put_refusal(row, st.st_size + in_bucket)
        if why:
            raise ValueError(why)
        if not disk_floor.leaves_floor(config.AGENTS_DIR, st.st_size + pending):
            raise ValueError(NO_DISK)
        if len(copies) >= COPIES_MAX:
            raise ValueError(f"the app holds {COPIES_MAX} media files, its most. Remove some first.")
        safe_fs.mkdirs_beneath(root, rel)
        _sweep(root, rel, copies)
        name = f"{secrets.token_urlsafe(16)}{suffix}"
        temp = f"{rel}/{TEMP_PREFIX}{secrets.token_hex(8)}"
        entry = {"kind": kind.kind, "size": st.st_size, "title": title, "folder": folder, "by": by,
                 "at": datetime.now(UTC).isoformat(timespec="seconds"), "copying": True}
        key = (root, rel, name)
        with _running_guard:
            _running[key] = st.st_size
            _temps[key] = temp.rsplit("/", 1)[-1]
        dup = dst = -1
        try:
            dup = os.dup(src)
            dst = safe_fs.open_beneath(root, temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            _write_index(row, {**copies, name: entry})
        except BaseException:
            if dup >= 0:
                os.close(dup)
            if dst >= 0:
                os.close(dst)
                with contextlib.suppress(OSError):
                    safe_fs.unlink_beneath(root, temp, missing_ok=True)
            with _running_guard:
                _running.pop(key, None)
                _temps.pop(key, None)
            raise
    return Copy(row, name, temp, dup, dst, st.st_size, version, kind.kind, title)


def _settle(copy: Copy, done: bool) -> str:
    """Step three, under the bucket's lock: the record read again, and only
    the copy's own entry touched. A folder, a record or an entry that went
    (a purge, a user delete, "Remove all media", a removal) gets nothing
    written back, and the copy's file goes. "" when the copy is in place."""
    row = copy.row
    root, rel = _place(row)
    with _lock(row):
        gone = REMOVED_WHILE
        if safe_fs.kind_beneath(root, rel).kind == "dir":
            try:
                copies = read_index(row)
            except MediaDamaged:
                copies, gone = {}, DAMAGED
            entry = copies.get(copy.name)
            if entry is not None and entry.get("copying"):
                rest = {n: e for n, e in _live(row, copies).items() if n != copy.name}
                if done:
                    safe_fs.rename_beneath(root, copy.temp, f"{rel}/{copy.name}")
                    try:
                        _write_index(row, {**rest, copy.name: {k: v for k, v in entry.items() if k != "copying"}})
                    except BaseException:
                        # The file took its name and the record does not list
                        # it: it goes under that name, never left for a sweep.
                        with contextlib.suppress(OSError):
                            safe_fs.unlink_beneath(root, f"{rel}/{copy.name}", missing_ok=True)
                        raise
                    return ""
                _write_index(row, rest)
                gone = ""
        with contextlib.suppress(OSError):
            safe_fs.unlink_beneath(root, copy.temp, missing_ok=True)
        return gone


def _reason(exc: BaseException) -> str:
    """The sentence of a copy's own failure: a storage limit or a full disk
    named as such."""
    if isinstance(exc, ValueError):
        return str(exc)
    if isinstance(exc, OSError) and exc.errno == errno.EDQUOT:
        return STORAGE_FULL
    if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
        return NO_DISK
    return FAILED


def _given_up(copy: Copy, key: tuple[str, str, str], reason: str) -> str:
    """The copy's entry and file taken back. The sentence it answers is the
    removal's when its place went meanwhile, else ``reason``."""
    gone = ""
    with contextlib.suppress(OSError):
        gone = _settle(copy, done=False)
    reason = gone or reason
    _remember_failed(key, reason)
    return reason


def _release(copy: Copy, key: tuple[str, str, str]) -> None:
    for fd in (copy.src, copy.dst):
        with contextlib.suppress(OSError):
            os.close(fd)
    with _running_guard:
        _running.pop(key, None)
        _temps.pop(key, None)


def _still_owed(copy: Copy) -> bool:
    """Whether a copy that got its turn on the lane is still wanted: the
    record still holds its entry, marked copying. A copy that waited behind
    another app's long copy may find its app purged, its person deleted or its
    media removed meanwhile, and each of those removes the entry (with the
    folder for the first two)."""
    root, rel = _place(copy.row)
    with _lock(copy.row):
        if safe_fs.kind_beneath(root, rel).kind != "dir":
            return False
        try:
            entry = read_index(copy.row).get(copy.name)
        except MediaDamaged:
            return False
        return entry is not None and bool(entry.get("copying"))


def finish(copy: Copy) -> None:
    """Steps two and three of a copy: its bytes outside the lock, from its
    own descriptor into its own temporary file, then :func:`_settle`. Raises
    ``ValueError`` with its sentence when the copy does not land; the reason
    is kept for the host's wait call."""
    root, rel = _place(copy.row)
    key = (root, rel, copy.name)
    try:
        if not _still_owed(copy):
            raise ValueError(_given_up(copy, key, REMOVED_WHILE))
        try:
            _copy_exactly(copy.src, copy.dst, copy.size, copy.version, key)
        except BaseException as exc:
            raise ValueError(_given_up(copy, key, _reason(exc))) from exc
        try:
            why = _settle(copy, done=True)
        except OSError:
            with contextlib.suppress(OSError):
                _settle(copy, done=False)
            why = FAILED
        if why:
            _remember_failed(key, why)
            raise ValueError(why)
    finally:
        _release(copy, key)
    logger.info("app media put: app=%s name=%s size=%d", copy.row.get("slug"), copy.name, copy.size)


def abandon(copy: Copy) -> str:
    """A copy that :func:`begin` started and that no lane took (the platform
    stops): taken back at once, as :func:`finish` takes back one that fails.
    Answers its sentence."""
    root, rel = _place(copy.row)
    key = (root, rel, copy.name)
    try:
        return _given_up(copy, key, FAILED)
    finally:
        _release(copy, key)


def finish_queued(copy: Copy) -> None:
    """:func:`finish` on the copies' lane, where nobody reads the result: a
    copy that does not land is no fault of the platform's, and its reason
    waits for the host's wait call."""
    with contextlib.suppress(ValueError):
        finish(copy)


def copy_state(row: dict, name: str) -> dict:
    """What the host's wait call answers for a copy, from the record first:
    whole when the record holds it with no ``copying`` mark, whatever the
    process remembers; copying while a copy of this process owns it;
    failed, with its reason, while the process remembers the failure;
    gone when the record holds no entry of that name that counts."""
    if not isinstance(name, str) or NAME_RE.fullmatch(name) is None:
        return {"state": "gone"}
    try:
        copies = _live(row, read_index(row))
    except MediaDamaged:
        return {"state": "failed", "reason": DAMAGED}
    entry = copies.get(name)
    if entry is not None and not entry.get("copying"):
        return {"state": "whole", "name": name, "kind": entry["kind"], "size": entry["size"],
                "title": entry.get("title", "")}
    if entry is not None:
        return {"state": "copying"}
    with _running_guard:
        failed = _failed.get(_key(row, name))
    if failed is not None and time.monotonic() - failed[1] <= FAILED_KEEP_S:
        return {"state": "failed", "reason": failed[0]}
    return {"state": "gone"}


def first_answer(copy: Copy, job) -> dict:
    """What the put answers: the whole copy when it landed within
    ``FIRST_WAIT_S`` (a small file, one round trip), else its name and
    ``copying``; the host then asks :func:`copy_state` every two seconds.
    Raises ``ValueError`` with the reason a copy that ended did not land."""
    import concurrent.futures
    with contextlib.suppress(concurrent.futures.TimeoutError):
        job.result(timeout=FIRST_WAIT_S)
    state = copy_state(copy.row, copy.name)
    if state["state"] == "failed":
        raise ValueError(state["reason"])
    if state["state"] == "gone":
        raise ValueError(REMOVED_WHILE)
    answer = {"name": copy.name, "kind": copy.kind, "size": copy.size, "title": copy.title}
    return answer if state["state"] == "whole" else {**answer, "copying": True}


def put(row: dict, src: int, st: os.stat_result, *, title: str, folder: str, by: str) -> dict:
    """A whole copy in one call (:func:`begin`, then :func:`finish` on this
    thread): the record's entry first, so the copy counts for the manager
    rule from its first byte, and a copy that fails takes its entry back
    out. Raises ``ValueError`` with its sentence."""
    copy = begin(row, src, st, title=title, folder=folder, by=by)
    finish(copy)
    return {"name": copy.name, "kind": copy.kind, "size": copy.size, "title": copy.title}


def remove(row: dict, name: str, *, by: str, answering: str = "") -> dict:
    """Remove one copy and its entry; an entry whose file is gone is dropped
    too, and so is a copy still running, which then finds its entry gone and
    takes its own file away. Raises ``ValueError``."""
    if not isinstance(name, str) or NAME_RE.fullmatch(name) is None:
        raise ValueError("no such media file")
    with _lock(row):
        try:
            copies = _live(row, read_index(row))
        except MediaDamaged as exc:
            raise ValueError(DAMAGED) from exc
        if name not in copies:
            raise ValueError("no such media file")
        root, rel = _place(row)
        safe_fs.unlink_beneath(root, f"{rel}/{name}", missing_ok=True)
        rest = {n: e for n, e in copies.items() if n != name}
        _write_index(row, rest)
        _sweep(root, rel, rest)
    media_links.drop_name(row["id"], name)
    logger.info("app media remove: app=%s name=%s by=%s%s", row.get("slug"), name, by,
                f" for={answering}" if answering else "")
    return {"removed": name}


def remove_all(row: dict) -> None:
    """The whole media folder and its record: a manager's "Remove all
    media", a purge, a user delete."""
    with _lock(row):
        root, rel = _place(row)
        kind = safe_fs.kind_beneath(root, rel).kind
        if kind == "dir":
            safe_fs.rmtree_beneath(root, rel, missing_ok=True)
        elif kind != "missing":
            # A link or a file at the folder's name goes as itself; a link's
            # target stays.
            safe_fs.unlink_beneath(root, rel, missing_ok=True)
    media_links.drop_app(row["id"])

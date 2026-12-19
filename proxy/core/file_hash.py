"""One hash of a file, ``sha256:<hex>``: for a manifest, a push, a merge base
and a library's row.

``hash_fd`` reads a descriptor, ``hash_path`` a name the caller may open, and
``HashCache`` remembers what a walk hashed, so an unchanged file is never read
again. Standard library alone: the paired computer's program runs a byte copy
(``satellite/_vendored/file_hash.py``, ``scripts/sync-satellite-code.sh``).
"""

import errno
import hashlib
import logging
import os
import stat
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger("otodock.file-hash")

_PREFIX = "sha256:"
_READ_BYTES = 1024 * 1024

# Git's "racily clean" rule: filesystem mtime granularity is the kernel tick
# (can be milliseconds), so two same-size writes inside one tick are
# indistinguishable by (size, mtime_ns). Never TRUST a cache hit for a file
# modified within this window: re-hash it. Entries older than the window are
# provably keyed by a settled mtime.
RACY_WINDOW_S = 2.0
RACY_WINDOW_NS = int(RACY_WINDOW_S * 1_000_000_000)
# The ceiling covers a fleet's synced trees: a cache that thrashes turns every
# cyclic walk cold, which one INFO line per cache reports the first time.
MAX_ENTRIES = 200_000


def hash_fd(fd: int) -> str:
    """The hash of what ``fd`` holds, streamed (memory-bounded at any size),
    with the descriptor's offset left where it was. The caller owns ``fd``."""
    h = hashlib.sha256()
    if hasattr(os, "pread"):
        at = 0
        while chunk := os.pread(fd, _READ_BYTES, at):
            h.update(chunk)
            at += len(chunk)
    else:
        was = os.lseek(fd, 0, os.SEEK_CUR)
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            while chunk := os.read(fd, _READ_BYTES):
                h.update(chunk)
        finally:
            os.lseek(fd, was, os.SEEK_SET)
    return _PREFIX + h.hexdigest()


def hash_path(path: Path) -> str:
    """The hash of a regular file at ``path``: a descriptor's path or a file
    the caller made. The open never waits, and anything but a regular file is
    refused (``OSError``)."""
    flags = os.O_RDONLY
    for name in ("O_NONBLOCK", "O_CLOEXEC", "O_NOCTTY", "O_BINARY"):
        flags |= getattr(os, name, 0)
    fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        return hash_fd(fd)
    finally:
        os.close(fd)


def digest_of(file_hash: str) -> bytes | None:
    """The raw digest of a ``sha256:<hex>`` text; None for anything else."""
    if not isinstance(file_hash, str) or not file_hash.startswith(_PREFIX):
        return None
    try:
        digest = bytes.fromhex(file_hash[len(_PREFIX):])
    except ValueError:
        return None
    return digest if len(digest) == 32 else None


def bare(file_hash: str) -> str:
    """The hex of a ``sha256:<hex>`` text, as a library's rows hold it."""
    return file_hash[len(_PREFIX):]


def _state(st: os.stat_result) -> tuple[int, int, int, int]:
    # The change time sees a same-size rewrite that puts its mtime back (but
    # for one inside the clock's tick of the change before it).
    return (st.st_size, st.st_mtime_ns, st.st_ino, st.st_ctime_ns)


def same_file(st: os.stat_result, wrote: os.stat_result) -> bool:
    """The file of ``wrote``, unwritten since: its name may have changed (and the
    change time with it), nothing else."""
    return (st.st_ino, st.st_size, st.st_mtime_ns) == (wrote.st_ino, wrote.st_size, wrote.st_mtime_ns)


def _settled(before: os.stat_result, after: os.stat_result, listed: os.stat_result) -> bool:
    """A read that saw one file: unchanged under the read, and the listing's."""
    return _state(before) == _state(after) and (
        (before.st_size, before.st_mtime_ns) == (listed.st_size, listed.st_mtime_ns))


class HashCache:
    """What a file at a path hashed to, by its status: an LRU of (size,
    mtime_ns, inode, ctime_ns, digest, made_ns) under the path's text, made_ns
    the time its read began. Walks run in threads, several at once. The
    digest is the raw 32 bytes, a third of the text."""

    def __init__(self, max_entries: int = MAX_ENTRIES) -> None:
        self.entries: OrderedDict[str, tuple[int, int, int, int, bytes, int]] = OrderedDict()
        self._max = max_entries
        self._lock = threading.Lock()
        self._said_full = False

    def _put(self, key: str, st: os.stat_result, digest: bytes, *, made_ns: int,
             change_ns: int | None = None) -> None:
        # ``change_ns``: the change time as the caller read it, where the
        # status's own is another time (Windows' st_ctime is the creation).
        state = _state(st) if change_ns is None else (st.st_size, st.st_mtime_ns, st.st_ino, change_ns)
        with self._lock:
            self.entries[key] = (*state, digest, made_ns)
            self.entries.move_to_end(key)
            evicted = False
            while len(self.entries) > self._max:
                self.entries.popitem(last=False)
                evicted = True
            say, self._said_full = evicted and not self._said_full, self._said_full or evicted
        if say:
            logger.info("the hash cache is full (%d entries): older files are hashed again on "
                        "the next walk", self._max)

    def listed(self, key: Path, st: os.stat_result,
               open_listed: Callable[[], tuple[int, os.stat_result]]) -> tuple[str, os.stat_result]:
        """The hash of the regular file a walk listed as ``key``, with the
        status it was read at. ``st`` is the listing's own ``lstat``: a hit on
        it outside the racy window reads nothing. A miss opens the file
        (``open_listed``: the descriptor and its status, an ``OSError`` when it
        is no longer that) and hashes the descriptor. The cache holds the
        listing's status, so a hit compares an ``lstat`` with an ``lstat``
        (Windows may give the open file another inode)."""
        text = str(key)
        if time.time() - st.st_mtime >= RACY_WINDOW_S:
            with self._lock:
                hit = self.entries.get(text)
                if hit is not None and hit[:4] == _state(st):
                    self.entries.move_to_end(text)
                    return _PREFIX + hit[4].hex(), st
        made = time.time_ns()
        fd, before = open_listed()
        try:
            file_hash = hash_fd(fd)
            after = os.fstat(fd)
        finally:
            os.close(fd)
        # Cached only when the file provably did not change under the streaming
        # read, nor since its listing (else the hash may be of a torn state or
        # of another file). Caching a racy-fresh entry is fine: reads inside
        # the racy window bypass it.
        digest = digest_of(file_hash)
        if digest is not None and _settled(before, after, st):
            self._put(text, st, digest, made_ns=made)
        return file_hash, before

    def judged(self, key: Path, st: os.stat_result, change_ns: int | None,
               open_listed: Callable[[], tuple[int, os.stat_result]]) -> str:
        """The hash of the copy a write would replace or a delete remove, ``st``
        the writer's own look at it and ``change_ns`` its change time (None
        when it could not be read: the file is read). An entry is taken only
        when it is of that status (size, mtime, inode and change time) and was
        made at least the racy window after the copy's last time (its mtime or
        change time), so a same-size rewrite in the clock's tick of the hash,
        on a coarse clock, is read again. Else the file is read
        (``open_listed``, as ``listed``) and kept by that change time."""
        text = str(key)
        if change_ns is not None:
            with self._lock:
                hit = self.entries.get(text)
            if (hit is not None and hit[:4] == (st.st_size, st.st_mtime_ns, st.st_ino, change_ns)
                    and hit[5] - max(st.st_mtime_ns, change_ns) >= RACY_WINDOW_NS):
                return _PREFIX + hit[4].hex()
        made = time.time_ns()
        fd, before = open_listed()
        try:
            file_hash = hash_fd(fd)
            after = os.fstat(fd)
        finally:
            os.close(fd)
        digest = digest_of(file_hash)
        if change_ns is not None and digest is not None and _settled(before, after, st):
            self._put(text, st, digest, made_ns=made, change_ns=change_ns)
        return file_hash

    def prime(self, path: Path, file_hash: str, wrote: os.stat_result | None = None) -> None:
        """Record a KNOWN-good hash for a file the caller just wrote, so the
        next walk never reads it. ``wrote``: its status before it got its name,
        which the file at ``path`` must still have (``same_file``): another
        writer's bytes there are not the caller's; None for the file there.
        Best effort: a failed stat or a text that is no hash skips it (never
        raises, it runs after a commit). ``judged`` does not trust the entry:
        it was made in the copy's own tick."""
        digest = digest_of(file_hash)
        if digest is None:
            return
        try:
            st = os.lstat(path)
        except OSError:
            return
        if wrote is None or same_file(st, wrote):
            self._put(str(path), st, digest, made_ns=time.time_ns())

    def forget(self, path: Path) -> None:
        """Drop ``path``'s hash, so the next walk reads the file again: for a
        caller that saw the hash fail."""
        with self._lock:
            self.entries.pop(str(path), None)


def self_hash() -> str:
    """SHA256 of this module's source: used by the satellite drift check."""
    try:
        with open(__file__, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""

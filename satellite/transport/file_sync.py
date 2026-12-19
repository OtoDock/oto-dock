"""File synchronization utilities for satellite daemon.

Provides file manifest computation, change detection, and file push/pull
for syncing agent directories between the platform and satellite.
"""

import base64
import contextlib
import errno
import hashlib
import logging
import os
import threading
from collections import OrderedDict
from pathlib import Path
from stat import S_ISDIR, S_ISREG

from .. import config
from .._vendored import file_hash, layout, session_text, sync_rules
from . import sync_mounts

logger = logging.getLogger("satellite")

# LEGACY per-file cap — the fallback when the proxy never sent a cap in the
# auth_result policy handshake (pre-1.4.0 proxies). A NEW satellite against an
# OLD proxy must stay at 100MB: its manifest would otherwise advertise files
# the old proxy's pull leg hard-rejects → permanent sync churn. Effective
# enforcement reads go through ``max_file_size()`` below. Kept as a plain
# module attribute (test monkeypatch seam).
MAX_FILE_SIZE = 100 * 1024 * 1024  # 100MB


def max_file_size() -> int:
    """Effective per-file sync cap: the proxy's handshake value
    (``auth_result`` → ``policy.sync_max_file_bytes``, cached in
    ``satellite_policy``), else the legacy ``MAX_FILE_SIZE``. All post-auth
    enforcement sites (manifest / fingerprint / inbound writes / pull source)
    read this so proxy config is the single source of truth."""
    from ..host.satellite_policy import get_policy
    try:
        v = int(get_policy().get("sync_max_file_bytes") or 0)
    except (TypeError, ValueError):
        v = 0
    return v if v > 0 else MAX_FILE_SIZE


# Max file size for inline base64 encoding (1MB). Larger files use chunked transfer.
CHUNK_THRESHOLD = 1_048_576
CHUNK_SIZE = 524_288  # 512KB


# What a sync lists is ``sync_rules`` (the platform's ``core/sync_rules.py``,
# vendored), so the two walks of one tree list the same files.
def _is_codex_runtime_state(rel_path: str) -> bool:
    """``sync_rules.is_codex_runtime_state`` with this tree's ``session_text``."""
    return sync_rules.is_codex_runtime_state(rel_path, session_text.is_session_file)


# Bounded once-per-dir logging of rule skips so marker-based data-hiding
# stays auditable without per-turn log spam.
_logged_rule_skips: set[str] = set()
_LOGGED_RULE_SKIPS_MAX = 500


def _effective_ignore_matcher() -> "sync_rules._IgnoreMatcher | None":
    """Compiled matcher for the policy's current rule table, or None →
    legacy behavior (no rule exclusions). The table was already
    shape-validated at ``set_policy`` time."""
    from ..host.satellite_policy import get_policy
    return sync_rules.compiled_ignore_matcher(get_policy().get("sync_ignore_rules"))


class _ProgramSide(sync_rules.WalkSide):
    """This machine's side of the one walk (``sync_rules.walk_files``), over
    ``root``, the walk's hold on the agent folder (``host/safe_fs``). On POSIX
    every folder it visits is checked where it stands beneath that hold: one
    swapped for a link since its listing is a skipped ``link`` folder and
    nothing below it is listed or read. On Windows ``os.walk`` follows a
    junction, so each child folder is checked for a name surrogate. A folder
    the walk cannot list, and a link or junction it does not follow, hold
    files whose state is unknown, not absent: ``skipped_dirs`` collects them
    as ``(rel, "unreadable_dir" | "link")``, ``""`` for the agent folder."""

    def __init__(self, agent_dir: Path, root, skipped_dirs: list[tuple[str, str]] | None = None,
                 mounts: sync_mounts.Walk | None = None) -> None:
        self.top, self.root, self.skipped_dirs = agent_dir, root, skipped_dirs
        self.folds = config.HOST.case_insensitive
        self._posix = config.HOST.posix
        self.mounts = mounts

    def refused(self, rel_dir: str, dirs: list[str], files: list[str]) -> str | None:
        if not self._posix:
            return None
        if rel_dir == ".":
            if self.mounts is not None:
                self.mounts.folder(rel_dir, None, dirs, files)
            return None
        why, st = _folder_refused(self.root, rel_dir)
        if why is None and self.mounts is not None and not self.mounts.folder(rel_dir, st, dirs, files):
            # A folder of the unmounted set: nothing below it syncs.
            return sync_mounts.UNMOUNTED
        return why

    def head(self, rel: str, size: int) -> bytes:
        return _tag_head(self.root, rel, self.top / rel, size)

    def link_like(self, path: Path) -> bool:
        if self._posix:
            return False
        from ..host.safe_fs import is_link_like
        if not is_link_like(path):
            return False
        rel = path.relative_to(self.top).as_posix()
        if rel not in _logged_rule_skips and len(_logged_rule_skips) < _LOGGED_RULE_SKIPS_MAX:
            _logged_rule_skips.add(rel)
            logger.info("sync: not following the junction %s (its files stay where the platform has them)", rel)
        return True

    def skipped(self, rel_dir: str, why: str) -> None:
        if self.skipped_dirs is not None:
            self.skipped_dirs.append((rel_dir, why))

    def excluded(self, rel_dir: str) -> None:
        if rel_dir not in _logged_rule_skips and len(_logged_rule_skips) < _LOGGED_RULE_SKIPS_MAX:
            _logged_rule_skips.add(rel_dir)
            logger.info("sync-ignore: excluding generated dir %s", rel_dir)

    def is_session_file(self, name: str) -> bool:
        return session_text.is_session_file(name)


def _mounts_of(agent_dir: Path) -> sync_mounts.Walk | None:
    """A walk's look at the agent's unmounted set (POSIX alone): its
    ``away`` says the whole tree is unmounted, and nothing of it is walked."""
    return sync_mounts.Walk(agent_dir) if config.HOST.posix else None


def walked_folders(agent_dir: Path, root):
    """``(path, rel_dir, files)`` of each folder the one walk lists beneath
    ``root``, its file names as listed (``sync_rules.walk_folders``)."""
    mounts = _mounts_of(agent_dir)
    if mounts is not None and mounts.away:
        return
    yield from sync_rules.walk_folders(agent_dir, _effective_ignore_matcher(),
                                       _ProgramSide(agent_dir, root, mounts=mounts))
    if mounts is not None:
        mounts.end()


def _folder_refused(root, rel: str) -> tuple[str | None, os.stat_result | None]:
    """None and its status when the folder the walk visits at ``rel`` is a
    folder reached beneath ``root`` with no link; ``"link"`` when a link
    stands on its way or at it (its files are unknown, not gone); ``""``
    when it vanished."""
    from ..host import safe_fs
    try:
        st = safe_fs.lstat_beneath(root, rel)
    except FileNotFoundError:
        return "", None
    except OSError:
        return "link", None
    return (None, st) if S_ISDIR(st.st_mode) else ("link", None)


def _tag_head(root, rel: str, path: Path, size: int) -> bytes:
    """A marker file's first ``size`` bytes, read as a listed file is
    (``_open_listed``) with no cap but its own length, ``b""`` when it cannot
    be read."""
    try:
        fd, _st = _open_listed(root, rel, path, None)
    except OSError:
        return b""
    try:
        return os.read(fd, size)
    except OSError:
        return b""
    finally:
        os.close(fd)


class NotARegularFile(OSError):
    """A walk listed something that is not a regular file (a named pipe, a
    socket, a device): never hashed, never synced."""


def _open_listed(root, rel: str, path: Path, cap: int | None) -> tuple[int, os.stat_result]:
    """A file the walk listed, opened for reading: a regular file no larger
    than ``cap`` (None: any size), never waited on. On POSIX beneath the walk's hold on the
    agent folder with no link followed on the way (``host/safe_fs``), so a
    sandboxed session that swaps a part after the listing gains nothing.
    On Windows by its name, as ``file_hash.hash_path`` opens one: the twin's checked
    chain there narrows nothing a process of the same account cannot do,
    and would cost a stat per part. ``OSError`` otherwise; the caller owns
    the descriptor."""
    from ..host import safe_fs
    if config.HOST.posix:
        return safe_fs.open_regular_for_read(root, rel, max_size=cap)
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    try:
        st = os.fstat(fd)
        if not S_ISREG(st.st_mode):
            raise NotARegularFile(errno.EINVAL, "not a regular file", str(path))
        if cap is not None and st.st_size > cap:
            raise safe_fs.FileTooLarge(errno.EFBIG, "file is over the size cap", str(path))
        return fd, st
    except BaseException:
        os.close(fd)
        raise


# The hashes of this machine's agent trees (the platform's own cache,
# ``core/file_hash.py``, vendored): the per-turn snapshot and the manifest
# never read an unchanged file again, and a push's gate takes an entry only
# by its rule (``hash_for_gate``).
HASHES = file_hash.HashCache()


def _hash_listed(root, rel: str, path: Path, st: os.stat_result, cap: int) -> str:
    """The hash of a file the walk listed, ``st`` its listing's ``lstat``
    (``HashCache.listed``): a miss opens it as ``_open_listed`` does."""
    return HASHES.listed(path, st, lambda: _open_listed(root, rel, path, cap))[0]


#: The Unix epoch in a FILETIME's 100 ns units, which count from 1601.
_FILETIME_UNIX_EPOCH = 116_444_736_000_000_000


def _w_change_ns(path: str) -> int | None:
    """The change time Windows keeps for ``path`` itself (``FILE_BASIC_INFO``'s
    ``ChangeTime``, which a write and a rename move and a set time does not),
    in nanoseconds since 1970 as the status's times are; None when it cannot
    be read. ``st_ctime`` there is the creation time."""
    filetime = _w_change_filetime(path)
    return None if filetime is None else (filetime - _FILETIME_UNIX_EPOCH) * 100


def _w_change_filetime(path: str) -> int | None:
    """``FILE_BASIC_INFO``'s ``ChangeTime`` of ``path``, a FILETIME (100 ns
    units since 1601); None when it cannot be read."""
    try:
        import ctypes
        import ctypes.wintypes as wt

        class _BasicInfo(ctypes.Structure):
            _fields_ = [("CreationTime", ctypes.c_longlong), ("LastAccessTime", ctypes.c_longlong),
                        ("LastWriteTime", ctypes.c_longlong), ("ChangeTime", ctypes.c_longlong),
                        ("FileAttributes", wt.DWORD)]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                    wt.DWORD, wt.HANDLE]
        k32.CreateFileW.restype = wt.HANDLE
        k32.GetFileInformationByHandleEx.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
        k32.GetFileInformationByHandleEx.restype = wt.BOOL
        k32.CloseHandle.argtypes = [wt.HANDLE]
        # FILE_READ_ATTRIBUTES, every share mode, OPEN_EXISTING, the name itself
        # (FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS).
        handle = k32.CreateFileW(path, 0x80, 0x7, None, 3, 0x00200000 | 0x02000000, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            return None
        try:
            info = _BasicInfo()
            if not k32.GetFileInformationByHandleEx(handle, 0, ctypes.byref(info), ctypes.sizeof(info)):
                return None
            return int(info.ChangeTime)
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001  # a ctypes call into kernel32 raises by the platform's own rules
        return None


def _change_ns(path: Path, st: os.stat_result) -> int | None:
    """The change time the push gate keys a copy by: the status's own on
    POSIX, Windows' ``ChangeTime`` there; None when it cannot be read."""
    if config.HOST.posix:
        return st.st_ctime_ns
    return _w_change_ns(str(path))


def hash_for_gate(root, rel: str, path: Path, st: os.stat_result, cap: int) -> str:
    """The hash of the copy a push would replace or a delete remove, ``st``
    the push's own look at it (``HashCache.judged``, by the change time
    ``_change_ns`` reads); a miss reads the file beneath ``root`` as a listed
    file is (``_open_listed``)."""
    return HASHES.judged(path, st, _change_ns(path, st), lambda: _open_listed(root, rel, path, cap))


class _SkipTally:
    """What one walk could not read (a file another program locks, an ACL,
    a folder it cannot list, a file past the size cap), counted so the walk
    can say so once. A file that vanished under the walk and a non-regular
    file are expected and never counted."""

    __slots__ = ("hashed", "skipped", "first")

    def __init__(self) -> None:
        self.hashed = 0
        self.skipped = 0
        self.first: tuple[str, str] | None = None

    def note(self, path, why) -> bool:
        """Count a skip; False for a skip that is not a read failure."""
        from ..host.safe_fs import NotRegularFile
        if isinstance(why, (FileNotFoundError, NotARegularFile, NotRegularFile)):
            return False
        self.skipped += 1
        if self.first is None:
            self.first = (str(path), str(why))
        return True


# A skip is invisible on the platform, so each walk sums its skips up, and the
# summary is logged when it differs from the last one for the same walk kind
# and agent folder (a file locked for hours logs once, not every turn).
_last_skip_summary: "OrderedDict[tuple[str, str], tuple[int, str]]" = OrderedDict()
_SKIP_SUMMARY_KEYS_MAX = 64
_skip_summary_lock = threading.Lock()


def _report_skips(kind: str, agent_dir: Path, tally: _SkipTally) -> None:
    key = (kind, str(agent_dir))
    summary = (tally.skipped, tally.first[0] if tally.first else "")
    with _skip_summary_lock:
        last = _last_skip_summary.get(key)
        if last == summary or (last is None and not tally.skipped):
            return
        _last_skip_summary[key] = summary
        _last_skip_summary.move_to_end(key)
        while len(_last_skip_summary) > _SKIP_SUMMARY_KEYS_MAX:
            _last_skip_summary.popitem(last=False)
    if not tally.skipped:
        logger.info("sync %s reads every file in %s again", kind, agent_dir)
        return
    path, why = tally.first or ("", "")
    logger.log(
        logging.ERROR if not tally.hashed else logging.WARNING,
        "sync %s skipped %d of %d files in %s it could not read, e.g. %s (%s)",
        kind, tally.skipped, tally.skipped + tally.hashed, agent_dir, path, why,
    )


def prime_hash_cache(path: Path, file_hash: str, wrote: os.stat_result | None = None) -> None:
    """Record a KNOWN-good hash for a file just written (a committed push
    whose sha256 was verified) so the next snapshot never re-hashes it
    (``HashCache.prime``): ``wrote`` the written file's own status before it
    got its name. The push gate does not trust the entry."""
    HASHES.prime(path, file_hash, wrote)


@contextlib.contextmanager
def _held(agent_dir: Path):
    """The walk's hold on the agent folder (``host/safe_fs``), by its
    realpath: a person's agent folder moved behind a link keeps syncing,
    and a sandboxed session binds only folders below it. None when the
    folder cannot be held (gone since the caller looked)."""
    from ..host import safe_fs
    with contextlib.ExitStack() as stack:
        try:
            root = stack.enter_context(safe_fs.open_root(agent_dir))
        except OSError:
            root = None
        yield root


def _listed_files(agent_dir: Path, root, skipped_dirs: list[tuple[str, str]] | None = None,
                  mounts: sync_mounts.Walk | None = None):
    """``(path, rel, st)`` of every file the sync surfaces consider (snapshot,
    fingerprint, manifest): the one walk of both sides
    (``sync_rules.walk_files``) with this machine's side. ``st`` is the
    listing's own ``lstat`` (None when it failed: the caller's read fails it
    as unreadable); anything but a regular file is left to the caller as
    ``NotARegularFile``, never counted. A folder of the unmounted set
    (``mounts``) is a skipped ``unmounted`` folder."""
    yield from sync_rules.walk_files(agent_dir, _effective_ignore_matcher(),
                                     _ProgramSide(agent_dir, root, skipped_dirs, mounts))
    if mounts is not None:
        mounts.end()


def _listed_regular(f: Path, st: os.stat_result | None) -> os.stat_result:
    """The listing's stat of a regular file, or the ``OSError`` that leaves
    it out (``NotARegularFile`` for a pipe, a socket, a device)."""
    if st is None:
        return os.lstat(f)
    if not S_ISREG(st.st_mode):
        raise NotARegularFile(errno.EINVAL, "not a regular file", str(f))
    return st


def _over_cap(cap: int) -> str:
    return f"over the {cap // (1024 * 1024)} MB sync cap"


def snapshot_agent_dir(agent_dir: Path) -> dict[str, str]:
    """Compute sha256 hashes for all files in agent dir.

    Returns {relative_path: "sha256:<hex>"}.
    """
    result: dict[str, str] = {}
    mounts = _mounts_of(agent_dir)
    if (mounts is not None and mounts.away) or not agent_dir.is_dir():
        return result

    tally = _SkipTally()
    skipped_dirs: list[tuple[str, str]] = []
    cap = max_file_size()
    with _held(agent_dir) as root:
        if root is None:
            return result
        for f, rel, listed in _listed_files(agent_dir, root, skipped_dirs, mounts):
            try:
                st = _listed_regular(f, listed)
                if st.st_size > cap:
                    tally.note(f, _over_cap(cap))
                    continue
                # Streamed + cached — never reads an unchanged file, never
                # holds a whole file in memory.
                result[rel] = _hash_listed(root, rel, f, st, cap)
                tally.hashed += 1
            except OSError as exc:
                tally.note(f, exc)
    for rel_dir, why in skipped_dirs:
        if why == "unreadable_dir":
            tally.note(agent_dir / rel_dir, "the folder could not be listed")
    _report_skips("snapshot", agent_dir, tally)
    return result


def compute_fingerprint(agent_dir: Path) -> str:
    """A cheap STAT-ONLY fingerprint of an agent dir for the proxy's idle
    change-detection.

    A sha256 over the sorted ``(relpath, size, mtime_ns)`` of every sync-relevant
    file — the SAME exclusions as ``snapshot_agent_dir`` / ``compute_manifest`` (so
    it flips only when a file the MERGE would sync changes), but with NO content
    read. It is **opaque** to the proxy: the proxy only compares it to the LAST
    value from the SAME satellite ("did anything change since we last synced?"), so
    the satellite-local mtime clock never matters. Empty/missing dir → ``""``.
    Add / modify / delete / rename all flip it; the one miss is a content edit that
    preserves BOTH size and mtime — acceptable for a backstop (the authoritative
    merge, once triggered, uses content hashes).

    The walk and the file rules are ``_listed_files``, shared with
    ``snapshot_agent_dir`` and ``compute_manifest`` (a drift would only degrade
    the backstop's trigger quality, never correctness: the merge re-validates
    with real hashes).
    """
    mounts = _mounts_of(agent_dir)
    if (mounts is not None and mounts.away) or not agent_dir.is_dir():
        return ""
    entries: list[tuple[str, int, int]] = []
    cap = max_file_size()
    with _held(agent_dir) as root:
        if root is None:
            return ""
        for f, rel, listed in _listed_files(agent_dir, root, mounts=mounts):
            try:
                st = _listed_regular(f, listed)
            except OSError:
                continue
            if st.st_size > cap:
                continue
            entries.append((rel, st.st_size, st.st_mtime_ns))
    if not entries:
        return ""  # missing dir, or no sync-relevant files → nothing to fingerprint
    h = hashlib.sha256()
    for rel, size, mtime_ns in sorted(entries):
        h.update(f"{rel}\0{size}\0{mtime_ns}\n".encode("utf-8", "surrogatepass"))
    return h.hexdigest()


# A session's baseline (its ``_file_snapshot``) is read and moved by a scan in
# a thread and by the writer's claims on the event loop (``pushed_files``:
# ``push_begin`` and ``push_end``). Each check-and-move of an entry holds this
# lock, and no disk step ever does: the loop never waits on a scan's disk.
_baseline_lock = threading.Lock()
# A push's mark on the entry of the path it is changing; never a hash.
_PUSHING = "pushing"


class PushClaim:
    """What ``push_begin`` marked: each session's entry for one path, and
    what it held before."""

    __slots__ = ("targets", "rel_path", "before")

    def __init__(self, targets: list[dict[str, str]], rel_path: str, before: list[str | None]) -> None:
        self.targets = targets
        self.rel_path = rel_path
        self.before = before


def push_begin(targets: list[dict[str, str]], rel_path: str) -> PushClaim:
    """Mark each session's entry for ``rel_path`` while a push changes the
    path on disk: a scan leaves the path to the push (``detect_changes``)."""
    with _baseline_lock:
        before = [snap.get(rel_path) for snap in targets]
        for snap in targets:
            snap[rel_path] = _PUSHING
    return PushClaim(targets, rel_path, before)


def push_end(claim: PushClaim, *, done: bool, after: str | None = None,
             moved_from: str | None = None) -> None:
    """End a claim: each entry holds ``after`` (None: gone) when the push
    changed the path, else what it held before. ``moved_from``: the name the
    file stood under before the push renamed it to the claim's: its entry
    moves to the claim's name, on a refusal too (the file is there now)."""
    with _baseline_lock:
        for snap, old in zip(claim.targets, claim.before, strict=True):
            if moved_from is not None and moved_from != claim.rel_path:
                moved = snap.pop(moved_from, None)
                if old is None:
                    old = moved
            value = after if done else old
            if value is None:
                snap.pop(claim.rel_path, None)
            else:
                snap[claim.rel_path] = value


class Change:
    """One change a scan found in a session's baseline (``scan_changes``),
    claimed only as it is queued (``claim``): ``frame`` the ``file_changed``
    fields it reports (None: the path leaves the baseline and nothing is
    said of it), ``was`` the entry the scan started from, ``found`` what the
    entry holds once claimed (a hash, None: no entry)."""

    __slots__ = ("baseline", "path", "frame", "was", "found", "claimed")

    def __init__(self, baseline: dict[str, str], path: str, frame: dict | None,
                 was: str | None, found: str | None) -> None:
        self.baseline = baseline
        self.path = path
        self.frame = frame
        self.was = was
        self.found = found
        self.claimed = False

    def claim(self) -> bool:
        """Move the baseline's entry to ``found`` when it is still the one the
        scan started from and no push is changing the path (``push_begin``):
        on the loop, right before the frame is queued. False when a push or
        another scan spoke for the path meanwhile: nothing is said, and the
        next scan judges it again. A change claimed stays claimed."""
        with _baseline_lock:
            if self.claimed:
                return True
            if self.was == _PUSHING or self.baseline.get(self.path) != self.was:
                return False
            if self.found is None:
                self.baseline.pop(self.path, None)
            else:
                self.baseline[self.path] = self.found
            self.claimed = True
        return True

    def __repr__(self) -> str:
        return f"Change({self.path!r}, {self.frame and self.frame.get('action')!r})"


def scan_changes(agent_dir: Path, snapshot: dict[str, str]) -> list[Change]:
    """What changed in ``agent_dir`` since the session's baseline
    ``snapshot``, in a thread: each change is claimed later, on the loop, as
    it is queued (``report_changes``), so a scan cut anywhere moved nothing it
    did not send, and a push that began after the scan read its path leaves
    the path to the push. The scan reads a copy of the baseline and moves
    none of it.

    A write names ``path``, ``action``, ``hash``, ``size`` and ``mtime_ns``
    (the stat of the copy read, which the platform records as the machine's)
    and ``content_b64`` for a file small enough to go inline (else the
    platform pulls it); a delete names ``path`` and ``action``. A rename by case comes as the old
    name's delete, before every write."""
    with _baseline_lock:
        seen = dict(snapshot)
    current = snapshot_agent_dir(agent_dir)
    changes: list[Change] = []

    # New or modified files, read as the snapshot reads them (``_open_listed``:
    # beneath the agent folder with no link on the way, never waiting), and
    # an inline write carries the hash of exactly the bytes it carries. Only
    # a file small enough for inline delivery is read into memory: a large
    # one reports hash+size and the platform pulls it (streamed on both
    # ends). A file hashed but not read (locked in between) keeps its
    # baseline entry, so the next turn reports it.
    with _held(agent_dir) as root:
        for rel_path, cur_hash in current.items():
            if seen.get(rel_path) == cur_hash or root is None:
                continue
            # A folder listed lost that no list has named yet: its files are
            # compared with no base at the merge that reads that list, and its
            # baseline entries stay until then.
            if sync_mounts.lost_under(agent_dir, rel_path, unnamed=True):
                continue
            try:
                content, st = _read_inline(root, rel_path, agent_dir / rel_path)
            except OSError:
                continue
            frame: dict = {"path": rel_path, "action": "write", "hash": cur_hash,
                           "size": st.st_size, "mtime_ns": st.st_mtime_ns}
            if content is not None:
                cur_hash = "sha256:" + hashlib.sha256(content).hexdigest()
                frame = {"path": rel_path, "action": "write",
                         "content_b64": base64.b64encode(content).decode(), "hash": cur_hash,
                         "size": len(content), "mtime_ns": st.st_mtime_ns}
            if cur_hash != seen.get(rel_path):
                changes.append(Change(snapshot, rel_path, frame, seen.get(rel_path), cur_hash))

    # Deleted files. A path can vanish from ``current`` for THREE reasons:
    # actually deleted; newly EXCLUDED (a sync-ignore rule table arriving
    # mid-session via auth_result — live sessions survive proxy restarts, so
    # their baseline predates the rules), locked or past the size cap; or
    # out of reach (a folder above it that can no longer be listed). Only a
    # path that is GONE from disk is a delete. A file still there leaves the
    # baseline silently and emits NOTHING: emitting deletes here would let a
    # proxy-side config change delete the platform copies AND record
    # tombstones that could later delete REAL satellite files if the rule is
    # ever retracted (tombstone mtimes would outrank the files'). A path that
    # cannot be stat'ed keeps its baseline entry, emitting nothing. One stat
    # per candidate delete — rare outside rule-change turns. The agent folder
    # itself gone or out of reach (a disk not mounted, a folder moved away) is
    # no delete of its files: as at a merge, a missing tree is never read so.
    if not agent_dir.is_dir():
        return changes
    # Before a delete is reported the unmounted set is asked of the disk
    # again, once: a disk that left during the scan reports nothing, and
    # the entries below it stay. A mount point the person removed holds
    # copies lost on this computer: they leave the baseline in silence.
    away: set[str] | None = None
    # A rename by case on a disk that folds names: the old name still finds
    # the file, which the walk listed under its new spelling alone. The old
    # name is gone, and its delete goes before the new name's write, so the
    # platform never holds the two names as two files. Only when the old
    # name finds the very file listed (its device and inode): on a disk that
    # tells case apart a twin the scan does not list is another file there.
    listed: dict[str, list[str]] = {}
    for rel in current:
        listed.setdefault(layout.fold(rel), []).append(rel)
    renamed: list[Change] = []
    for rel_path, was in seen.items():
        if rel_path in current:
            continue
        if away is None:
            away = sync_mounts.tree_of(agent_dir).second_look() if config.HOST.posix else set()
        if sync_mounts.within(rel_path, away):
            continue
        if sync_mounts.lost_under(agent_dir, rel_path):
            changes.append(Change(snapshot, rel_path, None, was, None))
            continue
        try:
            st = os.stat(agent_dir / rel_path)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                changes.append(Change(snapshot, rel_path, {"path": rel_path, "action": "delete"}, was, None))
            continue
        if S_ISREG(st.st_mode) and _same_file_listed(agent_dir, st, listed.get(layout.fold(rel_path), ())):
            renamed.append(Change(snapshot, rel_path, {"path": rel_path, "action": "delete"}, was, None))
            continue
        gone = None if S_ISREG(st.st_mode) else {"path": rel_path, "action": "delete"}
        changes.append(Change(snapshot, rel_path, gone, was, None))
    return renamed + changes


def _same_file_listed(agent_dir: Path, st: os.stat_result, names) -> bool:
    """Whether one of ``names`` (listed paths) is the file ``st`` is the
    status of, by its device and inode."""
    for rel in names:
        try:
            other = os.stat(agent_dir / rel)
        except OSError:
            continue
        if (other.st_dev, other.st_ino) == (st.st_dev, st.st_ino):
            return True
    return False


async def report_changes(link, changes: list[Change], *, session_id: str, agent_slug: str) -> list[dict]:
    """Queue each change a scan found as a ``file_changed`` frame on
    ``link``, claimed right before it is queued (``Change.claim``) with no
    await between: a scan cut anywhere moved nothing it did not send, and a
    report queued is behind every ack a push queued before its claim. The
    frames queued."""
    sent: list[dict] = []
    for change in changes:
        if not change.claim() or change.frame is None:
            continue
        frame = {"type": "file_changed", "session_id": session_id, "agent_slug": agent_slug, **change.frame}
        await link.enqueue_send(frame)
        sent.append(frame)
    return sent


def detect_changes(agent_dir: Path, snapshot: dict[str, str]) -> list[dict]:
    """A scan and its claims in one call (``scan_changes``, each change
    claimed at once): the changes since ``snapshot``, which moves in place so
    the next call sees only what changed after this one. For a caller with
    no loop beside it; a session scans in a thread and claims on the loop as
    it sends (``report_changes``).

    **Snapshot refresh is load-bearing.** Without it, the snapshot stays
    pinned at session-start state forever and every end-of-turn scan
    re-reports every file modified at any point during the session —
    turn 1's writes flood again at end of turn 2, plus turn 2's, plus
    turn 3's, etc. A long Codex/CLI session would accumulate enough
    "stale" file_changed events to overflow the satellite's send queue
    (10K cap) and force the platform to apply the same writes over and
    over. The caller's snapshot dict is moved in place — by Python
    convention the session's ``_file_snapshot`` is a live reference."""
    return [c.frame for c in scan_changes(agent_dir, snapshot) if c.claim() and c.frame is not None]


def _read_inline(root, rel: str, path: Path) -> tuple[bytes | None, os.stat_result]:
    """A changed file's bytes when it fits an inline write (else None) and
    the status of the copy read; opened as ``_open_listed`` opens a listed
    file."""
    fd, st = _open_listed(root, rel, path, max_file_size())
    try:
        if st.st_size > CHUNK_THRESHOLD:
            return None, st
        with os.fdopen(fd, "rb", closefd=False) as fh:
            content = fh.read(CHUNK_THRESHOLD + 1)
        after = os.fstat(fd)
        return (None if len(content) > CHUNK_THRESHOLD else content), after
    finally:
        os.close(fd)


def prune_empty_parents(file_path: Path, root: Path) -> None:
    """After a file delete, remove now-empty parent directories bottom-up.

    Sync has no rmdir action (manifests/snapshots are file-based), so a tree
    delete propagates per-file deletes and leaves the empty dir skeleton
    behind. Mirror of the platform-side helper: never touches the sync root,
    its depth-1 children (workspace/ users/ config/ …), or per-user roots
    (users/<name>); the first non-empty directory stops the walk."""
    try:
        root_r = Path(root).resolve()
        cur = Path(file_path).parent.resolve()
    except OSError:
        return
    while True:
        try:
            rel = cur.relative_to(root_r)
        except ValueError:
            return
        depth = len(rel.parts)
        if depth < 2 or (depth == 2 and rel.parts[0] == layout.USERS):
            return
        try:
            cur.rmdir()
        except OSError:
            return
        cur = cur.parent


def _prune_empty_parents_beneath(root, rel: str) -> None:
    """``prune_empty_parents`` on the twin: after a delete beneath the root,
    remove the now-empty parents of ``rel`` bottom-up (each ``rmdir`` from
    its checked parent), never the root, its depth-1 children or a per-user
    root; the first directory that is not empty stops the walk."""
    from ..host import safe_fs
    parts = rel.split("/")[:-1]
    while parts:
        depth = len(parts)
        if depth < 2 or (depth == 2 and parts[0] == layout.USERS):
            return
        try:
            safe_fs.rmdir_beneath(root, "/".join(parts))
        except OSError:
            return
        parts.pop()


def compute_manifest(agent_dir: Path, *, report_skipped: bool = False, listing: str | None = None,
                     lost_read: tuple[str, list[str]] | None = None) -> list[dict]:
    """Compute full file manifest for manifest request.

    Returns [{path, hash, size, mtime, mtime_ns}]: ``mtime`` the seconds an
    older platform reads, ``mtime_ns`` the same time as a whole number, as a
    push's stat names it.

    ``report_skipped`` (asked by a 0.5.145+ proxy) also lists what is there
    but could not be hashed, so the merge never reads it as deleted: a file
    as ``{path, skipped: "unreadable" | "too_large", size, mtime}`` (no
    ``hash``; size and mtime 0 when even the stat failed), a folder the walk
    could not list or a junction it did not follow as ``{path, skipped:
    "unreadable_dir" | "link", dir: True}`` (``""`` for the agent folder).
    A folder whose disk is not mounted is ``{path, skipped: "unmounted",
    dir: True}`` with none of its files (``""`` the whole tree), asked of
    the disk again once the walk ends, and a mount point the person removed
    ``{path, skipped: "lost", dir: True}`` until it is named and a file is
    under it again (``sync_mounts``). ``listing``: the id of the request,
    whose platform says which lists it acted on (``lost_read``: the id of
    one, and the lost folders it named). That word names them before the
    walk. None (an older platform): a list names its lost folders at its
    making.
    """
    if lost_read is not None and config.HOST.posix:
        sync_mounts.named_by_platform(agent_dir, *lost_read)
    mounts = _mounts_of(agent_dir)
    if mounts is not None and mounts.away:
        return [{"path": "", "skipped": sync_mounts.UNMOUNTED, "dir": True}] if report_skipped else []
    if not agent_dir.is_dir():
        return []

    entries: list[dict] = []
    tally = _SkipTally()
    skipped_dirs: list[tuple[str, str]] = []
    cap = max_file_size()
    # The walk and the file rules are the snapshot's (``_listed_files``): the
    # manifest never reports venv internals, rule-excluded build dirs, or
    # anything else the snapshot/detect path excludes.
    with _held(agent_dir) as root:
        if root is None:
            return []
        for f, rel, listed in _listed_files(agent_dir, root, skipped_dirs, mounts):
            stat = None
            try:
                stat = _listed_regular(f, listed)
                if stat.st_size > cap:
                    tally.note(f, _over_cap(cap))
                    if report_skipped:
                        entries.append({"path": rel, "skipped": "too_large", "size": stat.st_size,
                                        "mtime": stat.st_mtime, "mtime_ns": stat.st_mtime_ns})
                    continue
                # Streamed + cached (see _hash_listed) — memory-bounded
                # and no re-hash of unchanged files.
                entries.append({
                    "path": rel,
                    "hash": _hash_listed(root, rel, f, stat, cap),
                    "size": stat.st_size,
                    "mtime": stat.st_mtime,
                    "mtime_ns": stat.st_mtime_ns,
                })
                tally.hashed += 1
            except OSError as exc:
                if tally.note(f, exc) and report_skipped:
                    entries.append({"path": rel, "skipped": "unreadable",
                                    "size": stat.st_size if stat else 0,
                                    "mtime": stat.st_mtime if stat else 0,
                                    "mtime_ns": stat.st_mtime_ns if stat else 0})
    for rel_dir, why in skipped_dirs:
        if why == "unreadable_dir":
            tally.note(agent_dir / rel_dir, "the folder could not be listed")
        if report_skipped:
            entries.append({"path": rel_dir, "skipped": why, "dir": True})
    _report_skips("manifest", agent_dir, tally)
    if mounts is None:
        return entries
    # Before the list is sent the unmounted set is asked of the disk again,
    # as a scan asks before it reports a delete: a disk that left while the
    # walk hashed drops nothing of its folder from the list as if gone.
    away = mounts.tree.second_look()
    if "" in away:
        return [{"path": "", "skipped": sync_mounts.UNMOUNTED, "dir": True}] if report_skipped else []
    if away:
        entries = [e for e in entries if not sync_mounts.within(e["path"], away)]
        if report_skipped:
            entries += [{"path": rel, "skipped": sync_mounts.UNMOUNTED, "dir": True} for rel in sorted(away)
                        if not sync_mounts.within(rel, away - {rel})]
    if report_skipped:
        entries += [{"path": rel, "skipped": sync_mounts.LOST, "dir": True} for rel in mounts.lost(listing)]
    return entries

"""Which folders of an agent's tree stand on a disk that is not there now:
the unmounted set. Nothing under such a folder syncs, in either direction:
the walk lists nothing below it (a manifest names it once, ``skipped:
"unmounted"``), a scan reports nothing below it, and a push or a delete
there is refused (``rejected`` ``unmounted``): the judge on the loop reads
this memory alone, and the writer asks the disk again in its own thread
right before it writes (``away_now``).

What the set holds: each folder whose device differs from its parent's (on
Linux a bind mount of the same device too, from ``/proc/self/mountinfo``),
the agent folder itself, always, and the nearest mount point above it, each
noted with up to ``NAMES`` of the names it lists (spread over the sorted
list), in ``<otodock dir>/sync-mounts/<slug>.json``. A mount point is noted
with its device and, where one tells, the identity of its file system
(``_identity``), which a remount and a restart keep. A noted folder is
there while it is a mount point of the disk it was noted on: its identity
when both are known, else its device. One whose file system is the one
noted is back whatever its names, but an empty folder under a share's name
alone (an empty export). Else, asked at the program's start, after it was
seen away, and when its disk changed, it is there only when it lists at
least half the names it had, mount point or not: an empty export or
another disk at the mount point is no return. One the
person removed (its folder gone from a folder the walk listed) is lost:
its copies there count as lost on this computer, listed ``skipped:
"lost"`` until it is named (``named_by_platform``) and a file is under it
again.

The note is written to outlive a crash (each copy fsynced before its rename,
its folder after it), and a copy of it is kept beside it. A note that is
there but cannot be read is never read as no note: the kept copy is read,
and with neither readable the scan and the manifest report no delete of the
tree while it stands.

The agent folder missing or empty, or standing on another device than
noted, or listing fewer than half its noted names, is unmounted, the whole
tree, while the mount point above it is away or fails its names rule. On a
disk that is there the person removed, emptied or changed it, and the files
go as today.

POSIX alone: on Windows a folder mounted to another volume is a junction,
which the walk never follows.
"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
from pathlib import Path

logger = logging.getLogger("satellite")

#: A manifest's word for a folder whose disk is not there, and for a mount
#: point the person removed; a push's refusal below the first.
UNMOUNTED = "unmounted"
LOST = "lost"
#: How many of its names a noted folder keeps.
NAMES = 200
#: How many lists that named a lost folder are known by their request's id.
_LISTS_KEPT = 8
#: What a session's start, a session's move or a sign-in refused while the
#: disk of a folder it writes is away answers. The platform puts the
#: computer's name and the folder into what a person reads.
FOLDER_AWAY = "The agent's folder is on a disk that is not connected. Connect the disk and try again."
#: What a push refused under a folder whose disk is away says.
FILE_AWAY = "This file's folder is on a disk that is not connected."

_NOTE_VERSION = 1
#: The kept copy's suffix, beside the note's name.
_KEPT = ".kept"
_AGENT = ""
_ABOVE = "^"

# Set at the program's start: without it the set lives in memory alone (a
# test, a tool), and nothing is written beside the program's own state.
_notes_dir: Path | None = None
_trees: dict[str, _Tree] = {}
_trees_lock = threading.Lock()


class StartRefused(RuntimeError):
    """A session's start refused while the disk of a folder it writes is
    away: its acknowledgement carries the reason and that folder (``""``:
    the agent's whole folder), and the platform says the sentence."""
    reason = UNMOUNTED

    def __init__(self, folder: str) -> None:
        super().__init__(FOLDER_AWAY)
        self.folder = folder


def keep_notes_in(folder: Path | None) -> None:
    """Where the notes are kept (``<otodock dir>/sync-mounts``), or None. A
    tree is read from and written to the folder named when it was first
    asked of: one known before the folder changed is forgotten, so its next
    walk reads the note there, and a walk of it still running writes no
    note over that one."""
    global _notes_dir
    with _trees_lock:
        if folder != _notes_dir:
            _trees.clear()
        _notes_dir = folder


def _device(path: str, st: os.stat_result) -> int:
    """The device ``path`` stands on, ``st`` its status."""
    return st.st_dev


#: A mount point's identity: the file system's own id, which names the disk
#: itself, or a share's source, which names a place and not what it holds.
_FS, _SOURCE = "fs:", "source:"

#: ``/proc/self/mountinfo`` by mount point: the mount's root within its file
#: system, the file system's type and the mount's source.
Mounts = dict[str, tuple[str, str, str]]


def _mountinfo() -> str:
    """The text of ``/proc/self/mountinfo`` (Linux), ``""`` elsewhere."""
    try:
        with open("/proc/self/mountinfo", encoding="utf-8", errors="surrogateescape") as fh:
            return fh.read()
    except OSError:
        return ""


def _bind_mounts() -> Mounts:
    """The mount points ``/proc/self/mountinfo`` names (Linux), by path: a
    bind mount of the same device is a mount point its device does not tell.
    A later line of one point is the mount on top of it."""
    points: Mounts = {}
    for line in _mountinfo().splitlines():
        fields = line.split(" ")
        if len(fields) <= 4:
            continue
        rest = fields[fields.index("-", 5) + 1:] if "-" in fields[5:] else []
        points[_unescape(fields[4])] = (_unescape(fields[3]), rest[0] if rest else "",
                                        _unescape(rest[1]) if len(rest) > 1 else "")
    return points


def _identity(path: str, binds) -> str | None:
    """What names the file system mounted at ``path``, the same across a
    remount and a restart: its id (``statvfs``'s ``f_fsid``, which ext4,
    btrfs, ZFS and a Windows share take from the file system itself) with
    the mount's root within it, when that id is not the device number; else
    the mount's type and source when the source names no device node (a
    network share, a FUSE mount). None when neither tells: FAT, exFAT and
    XFS on Linux, and macOS, keep the device and the names alone."""
    try:
        fsid = os.statvfs(path).f_fsid
        dev = os.stat(path).st_dev
    except (OSError, AttributeError):
        return None
    root, fstype, source = binds.get(os.path.realpath(path), ("", "", "")) if isinstance(binds, dict) \
        else ("", "", "")
    if fsid and fsid != dev:
        return f"{_FS}{fsid:x}:{root}"
    if source and not source.startswith("/dev/"):
        return f"{_SOURCE}{fstype} {source}"
    return None


def _same_disk(noted: dict, dev: int, ident: str | None) -> bool:
    """Whether a mount point holds the disk it was noted with: by its
    identity when both are known, else by its device."""
    was = noted.get("id")
    if was and ident:
        return bool(was == ident)
    return dev == noted.get("dev")


def _noted(dev: int, names, ident: str | None = None, **more) -> dict:
    """A noted folder: its device, its kept names, and its identity when one
    tells."""
    return {"dev": dev, "names": _kept(names), **({"id": ident} if ident else {}), **more}


def _unescape(field: str) -> str:
    """A mountinfo path: a space, a tab, a newline and a backslash come as
    three octal digits after a backslash."""
    out, i = [], 0
    while i < len(field):
        code = field[i + 1:i + 4]
        if field[i] == "\\" and len(code) == 3 and all(c in "01234567" for c in code):
            out.append(chr(int(code, 8)))
            i += 4
        else:
            out.append(field[i])
            i += 1
    return "".join(out)


def _read_note(path: Path) -> tuple[bool, dict | None]:
    """Whether a note stands at ``path``, and what it holds (None when it is
    missing or cannot be read)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, None
    except OSError:
        return True, None
    try:
        note = json.loads(text)
    except ValueError:
        return True, None
    # A note of another version is read by the keys this program knows: a
    # later version adds keys and never changes the meaning of one.
    if not isinstance(note, dict):
        return True, None
    return True, note


def _write_whole(folder: Path, name: str, data: bytes) -> None:
    """``data`` at ``folder/name`` by a temp fsynced and renamed onto it
    (``safe_fs.atomic_write_beneath``), then the folder fsynced, so the
    rename outlives a crash."""
    from .. import config
    from ..host import safe_fs
    safe_fs.atomic_write_beneath(str(folder), name, data, fsync=True)
    if config.HOST.posix:
        fd = os.open(folder, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _names(path: str) -> list[str] | None:
    """The names a folder lists, None when it cannot be listed."""
    try:
        return os.listdir(path)
    except OSError:
        return None


def _kept(names) -> list[str]:
    """Up to ``NAMES`` of a folder's names, spread over the sorted list: a
    folder whose oldest names go first keeps names to be known by."""
    ordered = sorted(names)
    if len(ordered) <= NAMES:
        return ordered
    return [ordered[i * len(ordered) // NAMES] for i in range(NAMES)]


def _enough(noted: list[str], names) -> bool:
    """The names rule: at least half the names it had."""
    present = set(names)
    return 2 * sum(1 for n in noted if n in present) >= len(noted)


def _inside(rel: object) -> bool:
    """A folder below the tree's top: never ``""``, ``/``, ``.`` or a path
    that climbs out (``auth_paths``), which a note a hand changed would
    else name to end every copy there."""
    from ..host import auth_paths
    return (isinstance(rel, str) and auth_paths.is_authorized_relative_path(rel)
            and all(part not in ("", ".") for part in rel.split("/")))


def _under(rel: str, folder: str) -> bool:
    return folder == "" or rel == folder or rel.startswith(folder + "/")


def _parent(rel: str) -> str:
    return rel.rpartition("/")[0]


def _is_dir(st: os.stat_result) -> bool:
    return stat.S_ISDIR(st.st_mode)


class _Tree:
    """One agent folder's mounts: what its note holds and what this run of
    the program knows (the set away, the folders asked since the start)."""

    def __init__(self, top: str, notes: Path | None = None) -> None:
        self.top = top
        self.lock = threading.Lock()
        self.loaded = False
        self.agent: dict | None = None
        self.above: dict | None = None
        self.mounts: dict[str, dict] = {}
        self.lost: set[str] = set()
        # The lost folders a manifest named: one ends only once named.
        self.named: set[str] = set()
        # The lists that named each lost folder since it was lost, by the id
        # of the platform's request: its word names a folder by one of them.
        self.listed_in: dict[str, list[str]] = {}
        # Swapped whole, never changed in place: a push's first judge reads
        # it on the loop with no lock, while a walk's thread holds the lock
        # across its disk calls.
        self.away: frozenset[str] = frozenset()
        self.asked: set[str] = set()
        self.top_dev: int | None = None
        self.real = top
        self.notes = notes
        self.doubt = False
        self._written = ""

    # -- the note --------------------------------------------------------------------------------

    def _note_names(self) -> tuple[str, str]:
        """The note's name in the notes folder, and its kept copy's."""
        name = f"{os.path.basename(self.top)}.json"
        return name, name + _KEPT

    def load(self) -> None:
        """The note, else its kept copy. A note there that neither copy can
        give is doubt: the tree reports no delete while it stands, and no
        walk writes over it."""
        if self.loaded:
            return
        self.loaded = True
        if self.notes is None:
            return
        name, kept = self._note_names()
        there, note = _read_note(self.notes / name)
        whole = note is not None
        if note is None:
            kept_there, note = _read_note(self.notes / kept)
            if note is not None:
                logger.warning("sync: the mounts note of %s %s: its kept copy is read", self.top,
                               "could not be read" if there else "is gone")
            there = there or kept_there
        if note is None:
            if there:
                self.doubt = True
                logger.warning("sync: the mounts note of %s and its kept copy cannot be read: no file of "
                               "it is reported deleted until a readable note is there or both are removed",
                               self.top)
            return
        self.agent = note.get("agent") if isinstance(note.get("agent"), dict) else None
        self.above = note.get("above") if isinstance(note.get("above"), dict) else None
        mounts = note.get("mounts")
        self.mounts = ({k: v for k, v in mounts.items() if _inside(k) and isinstance(v, dict)}
                       if isinstance(mounts, dict) else {})
        lost = note.get("lost")
        self.lost = {p for p in lost if _inside(p)} if isinstance(lost, list) else set()
        named = note.get("named")
        self.named = {p for p in named if p in self.lost} if isinstance(named, list) else set()
        # Read from the kept copy: the next save writes the note again.
        self._written = self._text() if whole else ""

    def _text(self) -> str:
        return json.dumps({"version": _NOTE_VERSION, "agent": self.agent, "above": self.above,
                           "mounts": self.mounts, "lost": sorted(self.lost),
                           "named": sorted(self.named)}, sort_keys=True)

    def save(self) -> None:
        """Write the note when it changed, then its kept copy, each by a temp
        fsynced and renamed onto its name and the folder fsynced after: a
        crash leaves at least one of the two whole. Never over a note in
        doubt."""
        text = self._text()
        if self.notes is None or self.doubt or text == self._written:
            return
        try:
            self.notes.mkdir(parents=True, exist_ok=True)
            for name in self._note_names():
                _write_whole(self.notes, name, text.encode("utf-8"))
            self._written = text
        except OSError as exc:
            logger.warning("sync: the mounts note of %s could not be written: %s", self.top, exc)

    # -- a noted folder, now ---------------------------------------------------------------------

    def _there(self, key: str, noted: dict, dev: int, mounted: bool, names,
               ident: str | None = None) -> bool:
        """Whether a noted folder stands on its disk now. A mount point of the
        disk it was noted on (``_same_disk``) is, once asked since the start
        and while it was not seen away. One whose file system is the one
        noted is too, whatever its names, but an empty folder under a share's
        name alone. Else the names rule decides (``names`` None: it cannot be
        listed, so it is not there). One noted with no names (noted empty,
        filled since by pushes with no walk between) is known by that mount
        point alone: an empty folder there is no return."""
        known = key in self.asked and key not in self.away
        self.asked.add(key)
        if mounted and known and _same_disk(noted, dev, ident):
            return True
        if not noted.get("names"):
            return mounted and _same_disk(noted, dev, ident)
        if callable(names):
            names = names()
        if names is None:
            return False
        if mounted and ident is not None and ident == noted.get("id") and (ident.startswith(_FS) or names):
            return True
        noted_names = list(noted.get("names") or [])
        if not mounted and len(set(noted_names) & set(names)) < 2:
            # An empty mount point where an agent made one noted name again is
            # no disk come back: a folder that is no mount point returns by at
            # least two of its names.
            return False
        return _enough(noted_names, names)

    def _mounted(self, path: str, st: os.stat_result, binds) -> tuple[int, bool]:
        """The device of ``path`` and whether it is a mount point now."""
        dev = _device(path, st)
        if os.path.realpath(path) in binds:
            return dev, True
        parent = os.path.dirname(path)
        try:
            pst = os.stat(parent)
        except OSError:
            return dev, False
        return dev, parent != path and dev != _device(parent, pst)

    def _above_there(self, binds) -> bool:
        """Whether the mount point above the agent folder stands on its disk:
        a mount point now, and one that passes the names rule when asked. A
        tree never noted is read as there (the first walk knows no disk)."""
        if self.above is None:
            return True
        path = str(self.above.get("path") or "")
        if not path or path == os.path.dirname(path):
            return True
        try:
            st = os.stat(path)
        except OSError:
            return False
        dev, mounted = self._mounted(path, st, binds)
        return mounted and self._there(_ABOVE, self.above, dev, mounted, lambda: _names(path),
                                       _identity(path, binds))

    def _find_above(self, binds) -> None:
        """Note the nearest mount point above the agent folder."""
        at = os.path.dirname(os.path.realpath(self.top))
        while True:
            try:
                st = os.stat(at)
            except OSError:
                return
            dev, mounted = self._mounted(at, st, binds)
            if mounted or at == os.path.dirname(at):
                names = [] if at == os.path.dirname(at) else (_names(at) or [])
                ident = None if at == os.path.dirname(at) else _identity(at, binds)
                self.above = _noted(dev, names, ident, path=at)
                self.asked.add(_ABOVE)
                return
            at = os.path.dirname(at)

    def _left_its_disk(self, names: list[str]) -> bool:
        """Whether the agent folder, noted and no mount point of its own,
        stands on another device than noted or lists fewer than half its
        noted names."""
        if self.agent is None:
            return False
        return self.top_dev != self.agent.get("dev") or not _enough(list(self.agent.get("names") or []), names)

    def begin(self, binds: Mounts | None = None) -> bool:
        """A walk's first look, at the agent folder: True when the whole tree
        is unmounted (``""`` in the set), so nothing of it is walked."""
        binds = _bind_mounts() if binds is None else binds
        with self.lock:
            self.load()
            self.real = os.path.realpath(self.top)
            try:
                st: os.stat_result | None = os.stat(self.top)
                names: list[str] | None = os.listdir(self.top)
            except OSError:
                st, names = None, None
            away = own_mount = False
            ident = None
            if st is not None:
                dev, mounted = self._mounted(self.top, st, binds)
                self.top_dev = dev
                ident = _identity(self.top, binds) if mounted else None
                own_mount = self.agent is not None and bool(self.agent.get("mount") or mounted)
                if own_mount:
                    # A mount point itself: the rule of any noted mount point.
                    away = not self._there(_AGENT, self.agent, dev, mounted, names or [], ident)
            if not away and (not names or (not own_mount and self._left_its_disk(names))):
                # Missing, empty, or no more the folder that was noted (made
                # again on the disk above while that is away): unmounted while
                # the disk above is away.
                away = not self._above_there(binds)
            if not away and st is not None:
                self.agent = _noted(dev, names or [], ident, mount=mounted)
                self.asked.add(_AGENT)
                if self.above is None or _ABOVE not in self.asked:
                    self._find_above(binds)
            if away:
                if "" not in self.away:
                    logger.info("sync: the disk of %s is not mounted: nothing of it syncs until it is back",
                                self.top)
                self.away = self.away | {""}
            else:
                self.away = self.away - {""}
            self.save()
            return away

    # -- the folders of one walk -----------------------------------------------------------------

    def folder(self, rel: str, path: str, st: os.stat_result, parent_dev: int | None,
               names: list[str], binds) -> bool:
        """A folder the walk visits beneath the agent folder: False when it is
        of the set and away (nothing below it is walked). A new mount point
        is noted and listed lost once, beside its files: a disk connected at
        a place whose copies the platform holds brings files that are no
        changes of those copies, so they are compared with no base. A noted
        folder that is no mount point now and passes the names rule leaves
        the set.

        The walk lists a folder (``names``) before it looks at it (``st``):
        a disk that left or came back between the two is not the disk the
        listing shows. So a noted folder is judged by the names it holds
        after that look. The walk's listing is doubted when the folder was
        seen away, when the names rule read the folder again, or when the
        listing is not the noted disk while the folder holds that disk
        after the look. One noted with no names doubts an empty listing. A
        doubted listing must be what the folder holds after the look, else
        the folder stays away for this walk and the next walk lists its
        files. So a disk that leaves or comes back between the listing and
        the look over an empty mount point is named away by that walk, also
        after a restart and across a replug no walk saw.

        A disk the program has known since its start and has not seen away
        reads as before, also when all its names changed and a file lands
        during the walk, and is listed once a walk. At the first walk after
        a start, and after it was seen away, it is listed twice, and a name
        that appears or goes at its top between the two keeps it away for
        that walk. So does a known disk at the walk after more than half
        its names changed, when the folder then holds the noted names
        again. An empty disk noted with no names is listed twice a walk,
        and its first name landing between the two keeps it away for that
        walk."""
        dev = _device(path, st)
        mounted = os.path.join(self.real, rel) in binds or (parent_dev is not None and dev != parent_dev)
        ident = _identity(path, binds) if mounted else None
        with self.lock:
            noted = self.mounts.get(rel)
            if noted is not None:
                was_away = rel in self.away
                held: list[list[str] | None] = []

                def now() -> list[str] | None:
                    if not held:
                        held.append(_names(path))
                    return held[0]

                there = self._there(rel, noted, dev, mounted, now, ident)
                # The walk listed the folder before the look. Its listing is
                # doubted, and must then be what the folder holds now, when:
                seen_away = was_away  # its disk may have come back since
                read_again = bool(held)  # the names rule judged what it holds now
                note = list(noted.get("names") or [])
                not_its_disk = (  # the listing is not the noted disk, which it holds now
                    not _enough(note, names) and _enough(note, now() or ()) if note
                    else not names)  # or, noted with no names, the listing is empty
                if not there or ((seen_away or read_again or not_its_disk) and set(now() or ()) != set(names)):
                    if rel not in self.away:
                        logger.info("sync: the disk of %s is not mounted: nothing in that folder syncs "
                                    "until it is back", path)
                    self.away = self.away | {rel}
                    return False
                self.away = self.away - {rel}
                if mounted:
                    self.mounts[rel] = _noted(dev, names, ident)
                else:
                    del self.mounts[rel]
            elif mounted:
                self.mounts[rel] = _noted(dev, names, ident)
                self.asked.add(rel)
                self._lost_now(rel)
            return True

    def end(self, listed: dict[str, list[str]], with_files: set[str]) -> None:
        """A walk's end: a noted mount point gone from a folder the walk listed
        was removed by the person (lost), and a lost one a manifest named,
        with a file under it again, is no more. One not named yet stays lost:
        the platform ends its copies there by that list alone."""
        with self.lock:
            for rel in list(self.mounts):
                if rel in listed or any(_under(rel, a) for a in self.away):
                    continue
                at, name = _parent(rel), rel.rpartition("/")[2]
                while at and at not in listed:
                    at, name = _parent(at), at.rpartition("/")[2]
                if at in listed and name not in listed[at]:
                    del self.mounts[rel]
                    self._lost_now(rel)
                    self.away = self.away - {rel}
            for rel in list(self.lost):
                if rel in self.named and any(_under(f, rel) for f in with_files):
                    self.lost.discard(rel)
                    self.named.discard(rel)
                    self.listed_in.pop(rel, None)
            self.save()

    def _lost_now(self, rel: str) -> None:
        """``rel`` is lost from now: what was said of it before is of another
        disk, so no earlier list or word names it."""
        self.lost.add(rel)
        self.named.discard(rel)
        self.listed_in.pop(rel, None)

    def look(self, under: str | None = None, *, read: bool = False) -> set[str]:
        """The set away now, asked of the disk with no walk: the whole tree
        (``begin``), the folders seen away, and each noted mount point (at
        or above ``under`` when given) that is no mount point of the disk
        it was noted on now (the next walk asks its names), or whose folder
        is gone or cannot be looked at (a dead network or FUSE mount answers
        ``ENOTCONN``). A mount point the person removed is away for a write
        until a walk reads it lost: nothing is made again on the disk above
        it before the list says the folder is lost.

        ``read``: a stat of ``under``, which every read through the platform
        asks before it pulls, and which also counts away a lost folder the
        platform has not named (``named``) and a mount point above ``under``
        that no walk has noted. A disk connected there brings copies the
        platform has not compared yet: the read serves the platform's own
        and the merge it owes compares them with no base. A read's pull is
        refused so too, and no other pull: the merge that compares them
        pulls there."""
        binds = _bind_mounts()
        if self.begin(binds) or self.doubt:
            # A note neither copy of which can be read: the whole tree, for
            # every writer and reader as for the list.
            return {""}
        away: set[str] = set()
        with self.lock:
            noted = dict(self.mounts)
            away |= {f for f in self.away if f}
            if read:
                away |= {f for f in self.lost if f not in self.named and (under is None or _under(under, f))}
        for rel, note in sorted(noted.items()):
            if under is not None and not _under(under, rel):
                continue
            path = os.path.join(self.top, rel)
            try:
                st = os.lstat(path)
            except OSError:
                away.add(rel)
                continue
            dev, mounted = self._mounted(path, st, binds)
            if not mounted or not _same_disk(note, dev, _identity(path, binds)):
                away.add(rel)
        if read and under:
            away |= self._unnoted_above(under, noted, binds)
        return away

    def _unnoted_above(self, under: str, noted: dict, binds) -> set[str]:
        """The first folder at or above ``under`` that is a mount point now
        and that no walk has noted."""
        parts = under.split("/")
        for i in range(1, len(parts) + 1):
            rel = "/".join(parts[:i])
            path = os.path.join(self.top, rel)
            try:
                st = os.lstat(path)
            except OSError:
                return set()
            if rel not in noted and _is_dir(st) and self._mounted(path, st, binds)[1]:
                return {rel}
        return set()

    def second_look(self) -> set[str]:
        """The set away now (``look``), asked again before a scan reports a
        delete, so a disk that left during the scan reports nothing. A note
        in doubt: the whole tree."""
        return self.look()


def tree_of(agent_dir) -> _Tree:
    top = os.path.abspath(agent_dir)
    with _trees_lock:
        tree = _trees.get(top)
        if tree is None:
            tree = _trees[top] = _Tree(top, _notes_dir)
        return tree


def unmounted_above(agent_dir, rel: str) -> str | None:
    """The folder of the unmounted set at or above ``rel`` (``""``: the whole
    tree), from memory alone: a push's first judge, on the loop."""
    with _trees_lock:
        tree = _trees.get(os.path.abspath(agent_dir))
    if tree is None:
        return None
    return next((f for f in sorted(tree.away) if _under(rel, f)), None)


def away_now(agent_dir, rel: str, *, read: bool = False) -> str | None:
    """The folder of the unmounted set at or above ``rel`` (``""``: the whole
    tree) that is away now: the set in memory, then one look at the disk of
    the agent folder and of each noted mount point above ``rel``, with no
    walk (``_Tree.look``). A writer asks it in its own thread right before it
    stages or removes anything, so a disk that left since the last walk
    takes nothing; never on the loop. ``read``: a stat or a read's pull,
    which a folder whose copies the platform has not compared yet refuses
    too.
    POSIX alone, as the set is: None elsewhere."""
    from .. import config
    if not config.HOST.posix:
        return None
    away = tree_of(agent_dir).look(rel, read=read)
    return next((f for f in sorted(away) if _under(rel, f)), None)


def within(rel: str, folders) -> bool:
    """Whether ``rel`` is at or under one of ``folders`` (``""``: all)."""
    return any(_under(rel, f) for f in folders)


def lost_under(agent_dir, rel: str, *, unnamed: bool = False) -> bool:
    """Whether ``rel`` is under a folder listed lost (a mount point the person
    removed, or one seen for the first time); ``unnamed``: one no list has
    named yet, under which a scan reports nothing."""
    tree = tree_of(agent_dir)
    with tree.lock:
        return any(_under(rel, f) for f in tree.lost if not unnamed or f not in tree.named)


def named_by_platform(agent_dir, listing: str, folders) -> None:
    """The platform says it acted on the list it asked by ``listing``, which
    named ``folders`` lost: each that list named since it was lost is named,
    in the note, so a restart keeps the word. The next walk with a file
    under it ends it. A word of an earlier list, or of a list this run of
    the program did not make, names nothing: every list names the folder
    lost until a word of one of them comes."""
    tree = tree_of(agent_dir)
    with tree.lock:
        tree.load()
        named = {f for f in folders if f in tree.lost and listing and listing in tree.listed_in.get(f, ())}
        if named - tree.named:
            tree.named |= named
            tree.save()


def waiting(agent_dir) -> list[str]:
    """The lost folders a list named that wait for the platform's word."""
    tree = tree_of(agent_dir)
    with tree.lock:
        return sorted(f for f in tree.listed_in if f in tree.lost and f not in tree.named)


def forget() -> None:
    """This run's memory of every tree: a program's start."""
    with _trees_lock:
        _trees.clear()


class Walk:
    """One walk of an agent folder, beside ``sync_rules.walk_folders``."""

    def __init__(self, agent_dir) -> None:
        self.tree = tree_of(agent_dir)
        self.top = self.tree.top
        self.binds = _bind_mounts()
        self.away = self.tree.begin(self.binds)
        self.devs: dict[str, int | None] = {"": self.tree.top_dev}
        self.listed: dict[str, list[str]] = {}
        self.with_files: set[str] = set()

    def folder(self, rel_dir: str, st: os.stat_result | None, dirs: list[str], files: list[str]) -> bool:
        """False for a folder of the set that is away."""
        rel = "" if rel_dir == "." else rel_dir
        self.listed[rel] = list(dirs)
        if files:
            self.with_files.add(rel)
        if not rel or st is None:
            return True
        there = self.tree.folder(rel, os.path.join(self.top, rel), st, self.devs.get(_parent(rel)),
                                 [*dirs, *files], self.binds)
        self.devs[rel] = _device(os.path.join(self.top, rel), st) if there else None
        return there

    def end(self) -> None:
        self.tree.end(self.listed, self.with_files)

    def lost(self, listing: str | None = None) -> list[str]:
        """The lost folders, for a manifest that names them. One whose disk is
        away now is listed as away, and lost once it is back. A folder named
        ends once a file is under it again, at a later walk. ``listing``: the
        id of a request whose platform says which lists it acted on: a folder
        is named only by the word of a list that named it
        (``named_by_platform``), so a list that never arrived ends nothing.
        None: an older platform, each folder named at the list's making."""
        with self.tree.lock:
            listed = {f for f in self.tree.lost if not any(_under(f, a) for a in self.tree.away)}
            if listing is None:
                self.tree.named |= listed
                self.tree.save()
            else:
                for f in listed - self.tree.named:
                    self.tree.listed_in[f] = [*self.tree.listed_in.get(f, [])[-(_LISTS_KEPT - 1):], listing]
            return sorted(listed)

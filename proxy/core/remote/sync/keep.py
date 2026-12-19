"""The one keeper of a copy that is about to go: it puts the platform's copy, a
machine's, or bytes in hand into the recover bin, and says whether it is there. What
an answer allows is the caller's rule (``Copy.safe``: nothing of the copy is lost)."""

import asyncio
import contextlib
import enum
import logging
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard

import config
from core import agent_folder
from core.remote.sync.steps import whole
from services.infra import safe_fs

logger = logging.getLogger("otodock.file-sync")

# A delete's copy up to this size makes room in the bin as a person's own delete
# does. Above it, it takes what room is left.
SMALL_BYTES = 2 * 1024 * 1024
# Captures that copy at once, each a chunk at a time.
_PLACES = 2


class Kept(enum.Enum):
    KEPT = "kept"                # in the bin now
    ALREADY = "already"          # these very bytes of this path were there
    NOTHING = "nothing"          # empty, or no file
    TOO_LARGE = "too large"      # past the bin's size
    UNKEEPABLE = "unkeepable"    # a path the bin takes nothing of
    NO_ROOM = "no room"
    FAILED = "failed"            # not read, or not stored (a full bin under Room.NONE too)


class Room(enum.Enum):
    """How far the bin's own entries give way to a new one, once its file has gone."""
    EVICT = "evict"              # the oldest go (a conflict's loser)
    DELETE = "delete"            # a machine's delete: the oldest go for a small copy, else what is left
    NONE = "none"                # nothing goes


@dataclass(frozen=True)
class Copy:
    kept: Kept
    entry: dict | None = None
    # Taken past the bin's cap until its file has gone (``Held``).
    over: bool = False

    @property
    def safe(self) -> bool:
        """Nothing is lost when the copy goes."""
        return self.kept in (Kept.KEPT, Kept.ALREADY, Kept.NOTHING)

    @property
    def may_replace(self) -> bool:
        """The version this is a copy of may be replaced by the other: nothing of
        it is lost, or the bin takes nothing of its path (a path the platform
        writes itself). Else neither version replaces the other (``told.wait``)."""
        return self.safe or self.kept is Kept.UNKEEPABLE


_places: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None


def _place() -> asyncio.Semaphore:
    global _places
    loop = asyncio.get_running_loop()
    if _places is None or _places[0] is not loop:
        _places = (loop, asyncio.Semaphore(_PLACES))
    return _places[1]


def _refused(rel_path: str, size: int) -> Copy | None:
    """What is known before a byte is read."""
    from storage.files import recover_bin_store
    if size <= 0:
        return Copy(Kept.NOTHING)
    if not recover_bin_store.is_recoverable_path(rel_path):
        return Copy(Kept.UNKEEPABLE)
    if size > config.RECOVER_BIN_MAX_BYTES:
        return Copy(Kept.TOO_LARGE)
    return None


def _bin(agent_slug: str, rel_path: str, source: "bytes | int | Path", size: int, reason: str, room: Room,
         over_cap: bool, file_hash: str = "", notice: dict | None = None, based: bool | None = None) -> Copy:
    """``source`` as the bin's one door takes it: bytes in hand, a descriptor, or
    a file staged in the agent's bin folder. ``notice``: what the copy's person is
    owed, with the entry, or on the entry the copy rests on; ``based`` the same
    way (``recover_bin_store.capture``)."""
    from storage.files import recover_bin_store
    refused = _refused(rel_path, size)
    if refused is not None:
        return refused
    evict = room is Room.EVICT or (room is Room.DELETE and size <= SMALL_BYTES)
    try:
        if room is Room.DELETE and not evict:
            left = recover_bin_store.room_left(agent_slug)
            if left is not None and size > left:
                there = recover_bin_store.binned_entry(agent_slug, rel_path, source)
                if there is not None:
                    recover_bin_store.hand_on(there, notice, based=based)
                return Copy(Kept.ALREADY if _rest(there) else Kept.NO_ROOM)
        over = evict and over_cap
        found: dict = {}
        entry = recover_bin_store.capture(agent_slug, rel_path, source, reason, evict=evict and not over,
                                          over_cap=over, size=size, file_hash=file_hash, found=found,
                                          notice=notice, based=based, held=over_cap)
        if entry is not None:
            return Copy(Kept.KEPT, entry, over)
        if _rest(found.get("entry_id")):
            return Copy(Kept.ALREADY)
        return Copy(Kept.TOO_LARGE if found.get("too_large") else Kept.NO_ROOM if found.get("no_room")
                    else Kept.FAILED)
    except Exception:  # noqa: BLE001  # whatever the store raised, the copy is not there
        logger.warning("the recover bin did not take %s/%s", agent_slug, rel_path, exc_info=True)
        return Copy(Kept.FAILED)


# Entries that answered ``ALREADY``: a copy has gone because of them, so whoever made
# one does not take it back. The oldest go: an entry is taken back within its change.
_RESTED_MAX = 1024
_rested: OrderedDict[str, None] = OrderedDict()
_rested_lock = threading.Lock()


def _rest(entry_id: str | None) -> TypeGuard[str]:
    """The copy rests on ``entry_id``, an entry with its bytes: True. None: False."""
    if entry_id is None:
        return False
    with _rested_lock:
        _rested[entry_id] = None
        while len(_rested) > _RESTED_MAX:
            _rested.popitem(last=False)
    return True


def _take_back(entry_id: str) -> None:
    from storage.files import recover_bin_store
    with _rested_lock:
        if entry_id not in _rested:
            recover_bin_store.delete(entry_id)
        else:
            # Another copy rests on it: it stays, and owes nothing more.
            recover_bin_store.end_claim(entry_id)


# Entries kept for a change that has not ended in this process: their notices
# wait for it (``changing``). A restart ends every change.
_changing: set[str] = set()
_changing_lock = threading.Lock()


def changing() -> frozenset[str]:
    """The entries whose change runs now, whose notice is not due yet."""
    with _changing_lock:
        return frozenset(_changing)


def _keep(agent_slug: str, rel_path: str, source: "bytes | int | Path", size: int, reason: str, room: Room,
          held: "Held | None", file_hash: str = "", notice: dict | None = None,
          based: bool | None = None) -> Copy:
    copy = _bin(agent_slug, rel_path, source, size, reason, room, over_cap=held is not None, file_hash=file_hash,
                notice=notice, based=based)
    if held is not None:
        held.copies.append((agent_slug, copy))
        if copy.entry is not None:
            with _changing_lock:
                _changing.add(copy.entry["entry_id"])
    return copy


async def keep_bytes(agent_slug: str, rel_path: str, data: bytes, reason: str, *,
                     notice: dict | None = None, based: bool | None = None, room: Room = Room.NONE) -> Copy:
    """Bytes the caller holds. They take no other entry's place unless ``room``
    says so: a machine can say many at once, and a person's own unsaved work
    makes room as a refused save on a computer does (``Room.EVICT``). Their
    change has happened, so a notice is due at once."""
    async with _place():
        copy = await asyncio.to_thread(_keep, agent_slug, rel_path, data, len(data), reason, room, None,
                                       notice=notice, based=based)
    if notice is not None and copy.kept in (Kept.KEPT, Kept.ALREADY):
        _tell_soon(agent_slug)
    return copy


async def let_go(entry_id: str) -> None:
    """An entry its keeper replaced with a newer copy of the same work, kept
    first: it goes, unless another copy rests on it."""
    await asyncio.to_thread(_take_back, entry_id)


async def keep_host_save(agent_slug: str, rel_path: str, cache_rel: str, *,
                         notice: dict | None = None, held: "Held | None" = None) -> Copy:
    """A save of a file on a computer outside the agent's folder that the computer
    refused, or the computer's version the document editor's Overwrite replaces:
    the bytes of the host cache's file at ``cache_rel`` beneath the agents folder,
    reached with no link followed, kept under the agent path ``rel_path`` the
    caller names. A person's own work: older entries give way to it, and it is a
    version that lost to another. ``notice``: what its person is owed. ``held``:
    what takes it back when the version it is a copy of does not go."""
    async with _place():
        copy = await whole(asyncio.to_thread(keep_host_save_now, agent_slug, rel_path, cache_rel, notice, held))
    if notice is not None and held is None and copy.kept in (Kept.KEPT, Kept.ALREADY):
        _tell_soon(agent_slug)
    return copy


def keep_host_save_now(agent_slug: str, rel_path: str, cache_rel: str, notice: dict | None = None,
                       held: "Held | None" = None) -> Copy:
    """``keep_host_save``, blocking: the close of a session's host cache asks it."""
    try:
        fd, st = safe_fs.open_regular_for_read(config.AGENTS_DIR, cache_rel)
    except FileNotFoundError:
        return Copy(Kept.NOTHING)
    except (OSError, ValueError):
        return Copy(Kept.FAILED)
    try:
        refused = _refused(rel_path, st.st_size)
        if refused is not None:
            return refused
        return _keep(agent_slug, rel_path, fd, st.st_size, "conflict", Room.EVICT, held, notice=notice, based=True)
    finally:
        os.close(fd)


async def keep_platform_copy(agent_slug: str, rel_path: str, reason: str, *,
                             room: Room = Room.EVICT, held: "Held | None" = None,
                             notice: dict | None = None, based: bool | None = None) -> Copy:
    """The platform's copy of ``rel_path``, a regular file reached beneath the
    agent's folder with no link followed, read from its descriptor. Its size is
    asked before it is read. ``held``: what takes it back when its file does not
    go. ``notice``: what its person is owed once it stands (``told``). ``based``:
    a version that lost, with a base row known or not (``recover_bin_store``)."""
    def _open_and_keep() -> Copy:
        try:
            fd, st = safe_fs.open_regular_for_read(agent_folder.agent_root(agent_slug), rel_path)
        except FileNotFoundError:
            return Copy(Kept.NOTHING)
        except (OSError, ValueError):
            return Copy(Kept.FAILED)
        try:
            refused = _refused(rel_path, st.st_size)
            if refused is not None:
                return refused
            return _keep(agent_slug, rel_path, fd, st.st_size, reason, room, held, notice=notice, based=based)
        finally:
            os.close(fd)

    async with _place():
        # To its end, the open with it: a caller that leaves now still has what
        # it kept to take back, and no descriptor outlives it.
        return await whole(asyncio.to_thread(_open_and_keep))


async def keep_machine_copy(cm, machine_id: str, agent_slug: str, rel_path: str, reason: str, *,
                            size: int | None, room: Room = Room.EVICT, held: "Held | None" = None,
                            listed_hash: str = "", notice: dict | None = None,
                            based: bool | None = None) -> Copy:
    """A machine's copy of ``rel_path``, ``size`` bytes as the machine listed it
    (None: it did not say), ``listed_hash`` its hash there when the machine said
    it: what the bin would not take is never pulled. At the disk's floor a copy
    the bin already holds answers so. The copy is pulled once, into the agent's
    bin folder, and the entry takes it by rename."""
    from services.path_policy_v2 import PathRef
    from storage.files import recover_bin_store
    refused = _refused(rel_path, 1 if size is None else size)
    if refused is not None:
        return refused
    evict = room is Room.EVICT or (room is Room.DELETE and (size or 0) <= SMALL_BYTES)
    over = evict and held is not None
    if size:
        # Asked before a byte is pulled: these bytes in the bin already, a copy the
        # bin can never hold, and for a copy that makes no room, the room.
        verdict, there = await asyncio.to_thread(recover_bin_store.room_refuses, agent_slug, rel_path, size,
                                                 file_hash=listed_hash, evict=evict)
        if verdict == "already" and _rest(there):
            await asyncio.to_thread(recover_bin_store.hand_on, there, notice, based=based)
            return Copy(Kept.ALREADY)
        if verdict == "too large":
            return Copy(Kept.TOO_LARGE)
        if verdict == "no room":
            return Copy(Kept.NO_ROOM)
    if size and await asyncio.to_thread(recover_bin_store.floor_refuses, agent_slug, rel_path, size,
                                        evict=evict and not over, over_cap=over):
        return Copy(Kept.NO_ROOM)            # at the disk's floor: never pulled below it
    try:
        staged = await asyncio.to_thread(recover_bin_store.staging_path, agent_slug)
    except OSError:
        return Copy(Kept.FAILED)
    try:
        came_hash: dict = {}
        try:
            came = await cm.pull_file_to_path(machine_id, PathRef("agent_tree", rel_path), staged,
                                              agent_slug=agent_slug, hash_out=came_hash,
                                              max_bytes=config.RECOVER_BIN_MAX_BYTES)
        except Exception as e:  # noqa: BLE001  # a pull that raised brought nothing
            logger.warning("the pull of %s/%s from %s raised: %s", agent_slug, rel_path, machine_id[:8], e)
            came = False
        if not came:
            return Copy(Kept.FAILED)
        async with _place():
            def _take() -> Copy:
                try:
                    pulled = os.lstat(staged).st_size
                except OSError:
                    return Copy(Kept.FAILED)
                return _keep(agent_slug, rel_path, staged, pulled, reason, room, held,
                             file_hash=str(came_hash.get("hash") or ""), notice=notice, based=based)
            return await whole(asyncio.to_thread(_take))
    finally:
        await asyncio.to_thread(_gone, staged)


def _gone(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()


class Held:
    """The copies kept for one change. Once their files have gone (``gone``) they
    stand, and older entries give way to those that were taken past the cap. Else,
    however the block ends, the bin is left as it was found."""

    def __init__(self) -> None:
        self.copies: list[tuple[str, Copy]] = []
        self._gone = False

    def gone(self) -> None:
        self._gone = True

    async def __aenter__(self) -> "Held":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.end()

    async def end(self) -> None:
        if any(copy.entry is not None for _agent, copy in self.copies):
            await whole(asyncio.to_thread(self._end))
        if self._gone:
            # The copies that stand may owe their notices now.
            for agent_slug in {agent for agent, copy in self.copies if copy.kept in (Kept.KEPT, Kept.ALREADY)}:
                _tell_soon(agent_slug)
        self.copies = []

    def _end(self) -> None:
        from storage.files import recover_bin_store
        try:
            for agent_slug, copy in self.copies:
                if copy.entry is None:
                    continue
                try:
                    if not self._gone:
                        _take_back(copy.entry["entry_id"])
                    elif copy.over:
                        recover_bin_store.make_room(agent_slug, copy.entry["entry_id"])
                    else:
                        # Every claim ends with its change: the copy may give way from now on.
                        recover_bin_store.end_claim(copy.entry["entry_id"])
                except Exception:  # noqa: BLE001  # the change is made or not: its entry's end stops nothing
                    logger.warning("the recover bin's entry of %s/%s was not settled", agent_slug,
                                   copy.entry["rel_path"], exc_info=True)
        finally:
            # Only now: a copy taken back is gone before anyone may tell of it.
            with _changing_lock:
                _changing.difference_update(copy.entry["entry_id"] for _agent, copy in self.copies
                                            if copy.entry is not None)


def _tell_soon(agent_slug: str) -> None:
    """The notices the agent's bin owes are due (``told.tell_soon``)."""
    from core.remote.sync import told
    told.tell_soon(agent_slug)

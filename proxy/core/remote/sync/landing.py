"""What follows a machine's bytes, or its delete, landing on the platform (``on_path``),
and what of the platform's landed there: which of two frames of one path came first."""

import asyncio
import contextlib
import enum
import itertools
import logging
import os
import stat as stat_bits
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Coroutine
from pathlib import Path
from typing import Any

import psycopg

from core import agent_folder, placement
from core.remote.sync import keep
from core.remote.sync.steps import whole
from services.infra import safe_fs
from storage.pg import run_db

logger = logging.getLogger("otodock.file-sync")

# One count for the whole process, raised where a frame is received (one thread,
# so it is in order, across every connection of every machine).
_receipts = itertools.count(1)
# When the platform's own push of a path last landed on a machine, the receipt
# count of its ack, and the hash it carried until the pair's base row says what the
# machine holds (then ""), by (machine, agent, path). Past the bound the oldest go:
# only a report that waits asks, and it waits behind few pushes.
_LANDED_MAX = 4096
_landed: OrderedDict[tuple[str, str, str], tuple[int, str]] = OrderedDict()


def receipt() -> int:
    """The place of a frame received now among all frames."""
    return next(_receipts)


class PushAck(asyncio.Future):
    """The answer a frame of a push waits for, with the place it was received
    at (``receipt``): a task it wakes runs later than the frames behind it."""
    received = 0


def note_push_landed(machine_id: str, agent_slug: str, rel_path: str, received: int,
                     content_hash: str) -> None:
    """The ack of a push of the platform's copy, received at ``received``: from
    then on the machine holds ``content_hash``."""
    key = (machine_id, agent_slug, rel_path)
    _removed.pop(key, None)
    _landed[key] = (received, content_hash)
    _landed.move_to_end(key)
    while len(_landed) > _LANDED_MAX:
        _landed.popitem(last=False)


def push_landed_at(machine_id: str, agent_slug: str, rel_path: str) -> int:
    """The receipt of the last push that landed there, 0 for none known."""
    return _landed.get((machine_id, agent_slug, rel_path), (0, ""))[0]


# -- the pair's base row: written and cleared here alone, so that the hash a push
#    gave, which stands before the row, ends with it.


def _end_given(key: tuple[str, str, str]) -> None:
    if key in _landed:
        _landed[key] = (_landed[key][0], "")


async def record_pushed(machine_id: str, agent_slug: str, rel_path: str, content_hash: str,
                        mtime: float) -> None:
    """The base row of a push whose ack came: the machine holds what it carried.
    Not when something came in since the ack (a later push, the machine's own
    change, a delete): that has a row of its own."""
    from storage.files import sync_state_store
    key = (machine_id, agent_slug, rel_path)
    if _landed.get(key, (0, content_hash))[1] != content_hash:
        return
    await run_db(sync_state_store.record_one, machine_id, agent_slug, rel_path, content_hash, mtime)
    if _landed.get(key, (0, ""))[1] == content_hash:
        _end_given(key)


async def record_base(machine_id: str, agent_slug: str, rel_path: str, content_hash: str, mtime: float, *,
                      seen_at: int) -> bool:
    """Both sides were found to hold ``content_hash``, the machine's copy seen at
    the place ``seen_at`` (``receipt``). False: a push landed there since, and what
    it carried is what the machine holds."""
    from storage.files import sync_state_store
    key = (machine_id, agent_slug, rel_path)
    if push_landed_at(*key) > seen_at:
        return False
    # Ended before the row, as every other door does: a push's own late row
    # finds nothing to write over it.
    _end_given(key)
    await run_db(sync_state_store.record_one, machine_id, agent_slug, rel_path, content_hash, mtime)
    return True


async def clear_base(machine_id: str, agent_slug: str, rel_path: str) -> None:
    """The machine holds nothing of the path, or nothing the platform knows."""
    from storage.files import sync_state_store
    _end_given((machine_id, agent_slug, rel_path))
    await run_db(sync_state_store.clear_one, machine_id, agent_slug, rel_path)


async def gone_there(machine_id: str, agent_slug: str, rel_path: str, *, removed: bool,
                     after: int | None = None, received: int = 0) -> None:
    """A delete of the platform's took effect on the machine: no file at the name
    there now. Its base row ends, and when the machine removed a file there
    (``removed``), its removal is noted by the time of the path's record: a file
    that comes there later was made after it. ``after``: the place of a delete
    answered late (``receipt``): a push of the path that landed after it holds
    the path, and nothing ends. ``received``: the place its answer was received
    at, noted as a landing of the platform's (``push_landed_at``): a report the
    machine sent before it was of a copy the delete removed."""
    deleted_at = await record_read(agent_slug, rel_path) if removed else None
    if after is not None and push_landed_at(machine_id, agent_slug, rel_path) > after:
        return
    if received:
        note_push_landed(machine_id, agent_slug, rel_path, received, "")
    if deleted_at is not None:
        note_removed_there(machine_id, agent_slug, rel_path, deleted_at)
    await clear_base(machine_id, agent_slug, rel_path)


async def last_held(machine_id: str, agent_slug: str, rel_path: str) -> str | None:
    """The hash of the copy the machine and the platform last held in common: the
    one a push gave it, whose ack can come before its base row is written, else
    the merge base."""
    from storage.files import sync_state_store
    given = _landed.get((machine_id, agent_slug, rel_path), (0, ""))[1]
    if given:
        return given
    base = await run_db(sync_state_store.get_one, machine_id, agent_slug, rel_path)
    return base[0] if base else None


# The delete a machine reported, or made while nothing looked, by (machine, agent,
# path): the time of its tombstone. A file there now was made after it. Another
# delete of the path has another time, so a note never speaks for one it is not of.
_REMOVED_MAX = 4096
_removed: OrderedDict[tuple[str, str, str], float] = OrderedDict()


def note_removed_there(machine_id: str, agent_slug: str, rel_path: str, deleted_at: float) -> None:
    key = (machine_id, agent_slug, rel_path)
    _removed[key] = deleted_at
    _removed.move_to_end(key)
    while len(_removed) > _REMOVED_MAX:
        _removed.popitem(last=False)


def removed_there(machine_id: str, agent_slug: str, rel_path: str) -> float | None:
    return _removed.get((machine_id, agent_slug, rel_path))


def file_mtime(agent_slug: str, rel_path: str) -> float | None:
    """The time of the platform's copy, None when no regular file is at the name."""
    try:
        st = safe_fs.lstat_beneath(agent_folder.agent_root(agent_slug), rel_path)
    except (OSError, ValueError):
        return None
    return st.st_mtime if stat_bits.S_ISREG(st.st_mode) else None


def _copy_now(agent_slug: str, rel_path: str) -> tuple[int, ...] | str | None:
    """The platform's copy as a pull's ``replaces`` names it (``seen_copy``),
    ``ABSENT``, or None when it cannot be looked at (the pull judges the name)."""
    from core.remote.satellite_file_verbs import ABSENT, seen_copy
    try:
        st = safe_fs.lstat_beneath(agent_folder.agent_root(agent_slug), rel_path)
    except FileNotFoundError:
        return ABSENT
    except (OSError, ValueError):
        return None
    return seen_copy(st)


async def record_read(agent_slug: str, rel_path: str) -> float | None:
    """The delete (or the hold) recorded for the path now, by its time: the only
    one a door that starts here may end."""
    from storage.files import file_tombstones_store
    row = await run_db(file_tombstones_store.get, agent_slug, rel_path)
    return row["deleted_at_mtime"] if row else None


def _made_since(agent_slug: str, rel_path: str, deleted_at: float) -> bool:
    """A regular file is at the name, written (or put there) after ``deleted_at``."""
    try:
        st = safe_fs.lstat_beneath(agent_folder.agent_root(agent_slug), rel_path)
    except (OSError, ValueError):
        return False
    return stat_bits.S_ISREG(st.st_mode) and st.st_ctime > deleted_at


async def end_record(agent_slug: str, rel_path: str, deleted_at: float | None) -> None:
    """The path is live again: the delete recorded at ``deleted_at`` (``record_read``,
    or what a merge read) ends, over a file that came after it. One recorded since
    stands, and so does one whose file is still the one it named: a folder's delete
    records its files before it removes them."""
    from storage.files import file_tombstones_store
    if deleted_at is None or not await asyncio.to_thread(_made_since, agent_slug, rel_path, deleted_at):
        return
    await run_db(file_tombstones_store.drop_row, agent_slug, rel_path, deleted_at)


class Removal(enum.Enum):
    REMOVED = "removed"
    MOVED = "moved"              # not the copy that was judged: it stands
    REFUSED = "refused"          # the name could not be removed: nothing is recorded


def _seen(st: os.stat_result) -> tuple[int, int, int]:
    return st.st_size, st.st_ino, st.st_ctime_ns


def _remove_file(agent_dir: Path, rel_path: str, seen: os.stat_result | None) -> Removal:
    """The name goes, beneath the agent's folder with no link followed, and the
    folders it emptied. A folder that is gone took the file with it. A directory
    at the name, or a link above it, refuses."""
    from core.remote.file_sync import apply_incoming_file
    try:
        now = safe_fs.lstat_beneath(agent_dir.parent, f"{agent_dir.name}/{rel_path}")
        if seen is None or _seen(now) != _seen(seen):
            return Removal.MOVED
        apply_incoming_file(agent_dir, rel_path, "delete")
    except FileNotFoundError:
        return Removal.REMOVED
    except OSError as e:
        logger.warning("the removal of %s/%s is refused: %s", agent_dir.name, rel_path, e)
        return Removal.REFUSED
    return Removal.REMOVED


async def machines_person(machine_id: str, sec) -> str:
    """Whose change a file on a session's machine is (``sec``: its security
    context): its person's on a machine of their own. On one that several people's
    sessions share nobody says who wrote it, and a wrong name would let the next
    change of that person's keep no copy."""
    from storage import remote_store
    place = getattr(sec, "placement", None)
    if place is None or place.kind != placement.KIND_USER_REMOTE or not sec.username:
        return ""
    # An admin's machine is user-remote to the admin who attached it.
    row = await run_db(remote_store.get_remote_machine, machine_id)
    return "" if placement.machine_is_admin_paired(row) else sec.username


def _writer_of(landed: str, here: str, common: str | None, writer: str) -> str | None:
    """Whom the bytes that landed are named for. They were the platform's own
    already: the author stays (None). They are the older copy the two last held,
    over a newer one here: nobody's change, so nobody is named. Else the
    machine's person."""
    if landed and landed == here:
        return None
    return "" if landed and landed == common else writer


class OnPath:
    """One path with its lock held (``on_path``): the roads a machine's bytes and
    its delete land by, each with everything that follows in one piece."""

    def __init__(self, agent_slug: str, rel_path: str) -> None:
        self.agent_slug, self.rel_path = agent_slug, rel_path
        # The platform's copies kept for the change that is about to land.
        self.kept = keep.Held()
        self._changed: str | None = None         # "write" or "delete", once the platform's copy changed
        self._fan_out: dict[str, Any] | None = None
        # What a pull that changed the platform's copy hands the agent's other
        # machines: taken once the caller gave its pair's lock back (``on_path``).
        self._fan_out_wanted: tuple[Path, str] | None = None

    async def write(self, machine_id: str, agent_dir: Path, content_b64: str, content_hash: str, *,
                    writer: str, stat: dict, replaces: tuple[int, ...] | str | None = None) -> bool:
        """A report's inline bytes. ``writer``: the person who wrote them, ``""``
        for none known. ``stat``: the size and time of the machine's copy as its
        report names them (``reported_stat``), recorded as that copy.
        ``replaces``: the platform copy the report was judged against
        (``_copy_now``'s form), looked at once more right before the write, in
        the write's own thread step. One written since with no path lock stays,
        and nothing lands (``_moved_meanwhile``). False then."""
        from core.remote.file_sync import apply_incoming_file

        record = await record_read(self.agent_slug, self.rel_path)
        landed: list[bool] = []

        def _look_then_write() -> bool:
            if replaces is not None and _copy_now(self.agent_slug, self.rel_path) != replaces:
                return False
            apply_incoming_file(agent_dir, self.rel_path, "write", content_b64)
            return True

        async def _land() -> None:
            if not await asyncio.to_thread(_look_then_write):
                return
            landed.append(True)
            await self._landed(machine_id, content_hash, writer=writer, record=record, stat=stat)
        await whole(_land())
        if not landed:
            self._moved_meanwhile(machine_id, content_hash,
                                  await last_held(machine_id, self.agent_slug, self.rel_path), stat)
        return bool(landed)

    async def pull(self, cm, machine_id: str, dest: Path, *, writer: str, listed_hash: str | None = None,
                   stat: dict | None = None, keep_mtime: float | None = None,
                   replaces: tuple[int, ...] | str | None = None, fans_out: bool = True,
                   read: bool = False, away: list[str | None] | None = None) -> bool:
        """The machine's copy, pulled to ``dest``. ``stat``: its size and time
        there, when a probe or a manifest said them before the pull. ``writer``
        is named for a change alone: a read pulls what nobody changed too.

        It lands only over the platform copy it was judged by: ``replaces``, the
        caller's own look (``_copy_now``'s form), else the copy that stood when
        it started. One written after that with no path lock stays, and nothing
        lands (``pull_file_to_path(replaces=)``). What came then says what the machine
        holds: the platform's own copy, and the save written meanwhile goes there
        expecting ``stat``. Anything else, and the path is left there, a third copy
        for a merge of the pair to judge (``sync.push``).

        Bytes that changed the platform's copy go on to the agent's other
        machines, each push expecting that machine's own copy by content, so an
        edit made there refuses it. ``fans_out`` False: the caller hands them on
        itself (a live write, from the path it checked). ``read`` and ``away``:
        a read through the platform (``pull_file_to_path``)."""
        from core.remote import remote_file_cache
        from services.path_policy_v2 import PathRef
        here = await asyncio.to_thread(remote_file_cache._platform_digest, self.agent_slug, self.rel_path, dest)
        common = await last_held(machine_id, self.agent_slug, self.rel_path)
        record = await record_read(self.agent_slug, self.rel_path)
        if replaces is None:
            replaces = await asyncio.to_thread(_copy_now, self.agent_slug, self.rel_path)
        came: dict = {}
        stayed: dict = {}

        def _land() -> Coroutine[Any, Any, None]:
            landed = came.get("hash") or listed_hash or ""
            if fans_out and landed != here:
                self._fan_out_wanted = (dest, machine_id)
            return self._landed(machine_id, landed, writer=_writer_of(landed, here, common, writer),
                                record=record, stat=stat)
        try:
            ok = await cm.pull_file_to_path(
                machine_id, PathRef("agent_tree", self.rel_path), dest,
                agent_slug=self.agent_slug, hash_out=came, replaces=replaces, came_out=stayed,
                mtime=keep_mtime, read=read)
        except asyncio.CancelledError:
            if came:                             # it was committed before the caller left
                await whole(_land())
            raise
        if ok:
            await whole(_land())
        elif "away" in stayed and away is not None:
            away.append(stayed["away"])
        elif stayed.get("hash"):
            self._moved_meanwhile(machine_id, stayed["hash"], common, stat)
        return ok

    def _moved_meanwhile(self, machine_id: str, came: str, common: str | None, stat: dict | None) -> None:
        """A pull or an inline write that came while the platform copy moved
        landed nothing."""
        from core.remote import machine_push_lane, remote_file_cache
        from core.remote.sync import winner
        key = (machine_id, self.agent_slug, self.rel_path)
        if winner.machine_holds_ours(came, common, remote_file_cache.unlanded_hashes(*key)):
            # Nothing of a person is there: the save goes there, expecting it.
            if stat is not None and stat.get("exists"):
                remote_file_cache._record_agent_stat(key, stat)
            return
        entry = remote_file_cache.leave(*key, remote_file_cache.THIRD)
        entry.verdict, entry.stat = remote_file_cache.THIRD, stat
        machine_push_lane.owe_settle(machine_id, self.agent_slug)

    async def _landed(self, machine_id: str, content_hash: str, *, writer: str | None, record: float | None,
                      stat: dict | None = None) -> None:
        """The machine's bytes are the platform's copy now: the pair's merge base
        is the hash of what landed, the author is the one who wrote them or
        nobody (``writer`` None: as it was), the delete that was recorded before
        them (``record``) has ended, and nothing says the platform is ahead there
        or that a merge left the path. A person's delete takes no path lock: when
        the file is gone again already, its own record and the older base row
        stand."""
        from core.remote import remote_file_cache
        from storage.files import (
            file_author_store,
            file_tombstones_store,
            sync_state_store,
        )
        agent_slug, rel_path = self.agent_slug, self.rel_path
        self._changed = "write"
        self.kept.gone()
        key = (machine_id, agent_slug, rel_path)
        _end_given(key)
        _removed.pop(key, None)
        remote_file_cache.clear_platform_ahead(*key)
        remote_file_cache.drop_merge_left(*key)
        remote_file_cache.end_unlanded(*key, hashes=False)
        if stat is not None and stat.get("exists"):
            remote_file_cache._record_agent_stat(key, stat)

        mtime = await asyncio.to_thread(file_mtime, agent_slug, rel_path)
        if mtime is None:
            return

        def _rows() -> None:
            if content_hash:
                sync_state_store.record_one(machine_id, agent_slug, rel_path, content_hash, mtime)
            if writer:
                file_author_store.record(agent_slug, rel_path, writer)
            elif writer is not None:
                file_author_store.clear(agent_slug, rel_path)
            if record is not None:
                file_tombstones_store.drop_row(agent_slug, rel_path, record)
        try:
            await run_db(_rows)
        except psycopg.Error as e:
            # The bytes landed. The next merge finds both copies equal.
            logger.warning("the state of %s/%s from machine %s was not recorded: %s",
                           agent_slug, rel_path, machine_id[:8], e)

    async def remove(self, machine_id: str, agent_dir: Path, *, origin: str,
                     seen: os.stat_result | None) -> Removal:
        """The platform's copy goes with the machine's. ``seen``: the copy that was
        judged, None when there is none."""
        return await whole(self._remove(machine_id, Path(agent_dir), origin, seen))

    async def _remove(self, machine_id: str, agent_dir: Path, origin: str,
                      seen: os.stat_result | None) -> Removal:
        """The record first, then the removal: a stop in between leaves both, and the
        next merge finishes it. A removal that did not happen puts back the record
        that stood."""
        from core.remote import remote_file_cache
        from services.remote import workspace_fanout
        from storage.files import (
            file_author_store,
            file_tombstones_store,
            sync_state_store,
        )
        agent_slug, rel_path = self.agent_slug, self.rel_path
        before = await run_db(file_tombstones_store.get, agent_slug, rel_path)
        deleted_at = time.time()
        await run_db(file_tombstones_store.record, agent_slug, rel_path, deleted_at, origin=origin)
        done = await asyncio.to_thread(_remove_file, agent_dir, rel_path, seen)
        if done is not Removal.REMOVED:
            await run_db(file_tombstones_store.put_back, agent_slug, rel_path, before)
            return done
        self._changed = "delete"
        self.kept.gone()
        key = (machine_id, agent_slug, rel_path)
        note_removed_there(*key, deleted_at)
        _end_given(key)
        remote_file_cache.clear_platform_ahead(*key)
        remote_file_cache.drop_merge_left(*key)
        remote_file_cache._pull_stat_records.pop(key, None)

        def _rows() -> None:
            sync_state_store.clear_one(machine_id, agent_slug, rel_path)
            file_author_store.clear(agent_slug, rel_path)
        try:
            await run_db(_rows)
        except psycopg.Error as e:
            logger.warning("the state of %s/%s, gone from machine %s, was not cleared: %s",
                           agent_slug, rel_path, machine_id[:8], e)
        await workspace_fanout.fan_out_delete(agent_slug, rel_path, exclude_machine_id=machine_id)
        return done

    async def fan_out(self, source: bytes | Path, *, exclude_machine_id: str) -> None:
        """Hand what landed to the agent's other machines, once the path lock is
        free. They are marked in flight before that: a read there with no pull
        record would otherwise pull the older bytes back first. The fan-out lock
        is taken inside the path lock, so fan-outs of a path keep apply order."""
        from core.remote import remote_file_cache
        from services.remote import workspace_fanout
        marked = await workspace_fanout.mark_fan_out_targets(
            self.agent_slug, self.rel_path, exclude_machine_id=exclude_machine_id)
        lock = await remote_file_cache.acquire_fanout_lock(self.agent_slug, self.rel_path)
        await lock.acquire()
        self._fan_out = {"lock": lock, "source": source, "exclude": exclude_machine_id, "marked": marked}

    async def _publish(self) -> None:
        """After the path lock: the other machines, the dashboard, the libraries. An
        absence inside a library's mirror never reaches its source from here."""
        from core.remote.sync.policy import library_mirror_source
        from services.infra import file_bookkeeping
        from services.notifications import notification_manager
        from services.remote import workspace_fanout
        if self._fan_out is not None:
            try:
                await workspace_fanout.fan_out_write(
                    self.agent_slug, self.rel_path, self._fan_out["source"],
                    exclude_machine_id=self._fan_out["exclude"], marked=self._fan_out["marked"])
            except Exception:
                logger.exception("the fan-out of %s/%s failed", self.agent_slug, self.rel_path)
            finally:
                self._fan_out["lock"].release()
        if self._changed is None:
            return
        try:
            await notification_manager.broadcast_file_updated(self.agent_slug, self.rel_path, source="disk")
        except Exception:
            logger.exception("the dashboard was not told of %s/%s", self.agent_slug, self.rel_path)
        deleted = self._changed == "delete"
        if not (deleted and library_mirror_source(self.rel_path) is not None):
            file_bookkeeping.schedule_library_projection(self.agent_slug, self.rel_path, deleted=deleted)


@contextlib.asynccontextmanager
async def on_path(agent_slug: str, rel_path: str) -> AsyncIterator[OnPath]:
    """The path lock, for a machine's change of the platform's copy, and after it
    what everyone else hears of what landed, whatever ended the block."""
    from core.remote import remote_file_cache
    road = OnPath(agent_slug, rel_path)
    lock = await remote_file_cache._acquire_global_path_lock(agent_slug, rel_path)
    try:
        async with lock:
            try:
                yield road
            finally:
                # Inside the path lock, so fan-outs of a path keep their order,
                # and after the caller's block, whose pair's lock is given back.
                wanted = road._fan_out_wanted
                if wanted is not None and road._fan_out is None:
                    try:
                        await whole(road.fan_out(wanted[0], exclude_machine_id=wanted[1]))
                    except Exception:
                        logger.exception("the fan-out of %s/%s was not started", agent_slug, rel_path)
    finally:
        try:
            await road.kept.end()
        finally:
            # Whatever ended the settling: the fan-out lock is given back here alone.
            if road._changed is not None or road._fan_out is not None:
                await whole(road._publish())


async def note_in_step(machine_id: str, agent_slug: str, rel_path: str, content_hash: str, *,
                       seen_at: int) -> None:
    """The machine and the platform hold the same bytes, and neither was
    written: that copy is their merge base, the path is live, and no merge has
    anything left to judge. Nobody changed the file, so no author, no fan-out and
    no dashboard hears of it. ``seen_at``: the place of the report that said so."""
    from core.remote import remote_file_cache
    record = await record_read(agent_slug, rel_path)
    mtime = await asyncio.to_thread(file_mtime, agent_slug, rel_path)
    if mtime is None or not await record_base(machine_id, agent_slug, rel_path, content_hash, mtime,
                                              seen_at=seen_at):
        return
    await end_record(agent_slug, rel_path, record)
    remote_file_cache.drop_merge_left(machine_id, agent_slug, rel_path)

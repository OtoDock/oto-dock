"""One push of the platform's copy of an agent file to a machine, and what each
answer leaves behind.

Every push of a path to a machine takes that pair's lock (``pair_lock``), and
the lock is innermost: whoever holds it is past the merge's locks, the path
lock and the machine's transfer gate, and waits for nothing but the link, a
thread and the store. So two pushes of one path to one machine never run at
once, and the platform's copy is opened under the lock, as it is then: a push
that waited never sends bytes older than the copy.

A path the machine refused to take, because it was changing its own copy, is
left there (``remote_file_cache.leave``): nothing of it goes to that machine
before the machine's lane settles it under the pair's lock. Any other door that
meets a left path answers LEFT and puts the name on the lane. The settling
compares the machine's copy with the platform's: the same bytes are recorded as
the base, the copy the two last held gets the platform's, a third copy is left
for a merge of the pair and its person is told when it lasts (``sweep``).
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
import os
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

from core import agent_folder, file_hash
from core.remote.sync import landing, winner
from core.remote.sync.paths import UNMOUNTED
from core.remote.sync.told import _tell, _told_mounts, tell_name, tell_owed

logger = logging.getLogger("otodock.file-sync")

# How long a door that holds the path lock waits for a pair lock another push
# holds, before it leaves the path to that push.
PAIR_WAIT_S = 20.0
# A machine's copy up to this size is pulled to be compared, larger ones are
# compared by the machine's own list, one list of the pair a minute at most.
COMPARE_PULL_MAX = 8 * 1024 * 1024
_COMPARE_PLACES = 2
_COMPARE_WAIT_S = 10.0
_LIST_EVERY_S = 60.0
# Settlings of one left path at once, before the sweep takes it over.
SETTLE_AT_ONCE = 3
# The sweep: tries of a name nothing settled, the pause that doubles from here,
# probes of a machine in one pass, and the age at which a person is told.
SWEEP_TRIES = 5
SWEEP_PAUSE_S = 30.0
SWEEP_PROBES = 32

# Who a door is: the lane settles a left path, a merge goes by its own list, a
# scrub asks nothing (what a machine may not hold always goes).
LANE, MERGE, TOOL, READ, SCRUB = "lane", "merge", "tool", "read", "scrub"


class Outcome(enum.Enum):
    LANDED = "landed"            # the machine holds the copy now
    HELD = "held"                # it held these bytes already (its base)
    STALE = "stale"              # the machine is changing its copy and refused
    GONE = "gone"                # no regular file at the name here
    MOVED = "moved"              # the copy is not the one the caller wanted pushed
    CUT = "cut"                  # the link went with the push under way
    FAILED = "failed"            # no ack, a refusal, a raise
    BUSY = "busy"                # another push of the pair holds its lock
    STOPPED = "stopped"          # a report of the file came: nothing was written there
    UNHOLDABLE = "unholdable"    # the machine cannot hold that name (``names``): never sent
    SENT = "sent"                # a delete's frame went out (the machine answers nothing)
    TWIN = "twin"                # a delete not sent: the machine holds the name for another platform file
    LEFT = "left"                # the path is left there, and nothing was sent
    UNMOUNTED = "unmounted"      # its folder there is not mounted: nothing goes before it is back


@dataclass
class Pushed:
    outcome: Outcome
    # The hash and the (size, mtime_ns) of the copy that was pushed or judged.
    content_hash: str = ""
    stat: tuple[int, int] | None = None
    # The machine's copy the push expected (a stat record), and the stale ack's facts.
    record: dict | None = None
    stale: dict = field(default_factory=dict)


# What the holder of a pair's lock does: a live report of the path stops a push
# or a settling, and waits for the rest.
PUSHING, PULLING, SETTLING, DELETING, APPLYING = "pushing", "pulling", "settling", "deleting", "applying"


@dataclass
class Holder:
    kind: str
    stop: asyncio.Event = field(default_factory=asyncio.Event)


_holders: dict[tuple[str, str, str], Holder] = {}


def pair_lock(machine_id: str, agent_slug: str, rel_path: str):
    """The lock of one path on one machine (``remote_file_cache``'s third table)."""
    from core.remote import remote_file_cache
    return remote_file_cache._get_or_create_lock(
        remote_file_cache._pair_locks, (machine_id, agent_slug, rel_path))


def holder(machine_id: str, agent_slug: str, rel_path: str) -> Holder | None:
    return _holders.get((machine_id, agent_slug, rel_path))


def stop_for_report(machine_id: str, agent_slug: str, rel_path: str) -> bool:
    """A report of the path came while a push or a settling holds the pair's lock:
    it is told to stop (``push_file(stop=)``, the settling between two steps)."""
    held = _holders.get((machine_id, agent_slug, rel_path))
    if held is None or held.kind not in (PUSHING, SETTLING):
        return False
    held.stop.set()
    return True


@contextlib.asynccontextmanager
async def pair(machine_id: str, agent_slug: str, rel_path: str, *,
               wait: float | None = None, kind: str = PUSHING) -> AsyncIterator[Holder | None]:
    """Hold the pair's lock for the block. ``wait``: None waits as long as it
    takes, 0 takes it only when it is free, else that many seconds. Yields the
    holder (``kind``, and the stop a report sets), None when the lock is not
    held: a block that did not get it does nothing of the pair."""
    lock = pair_lock(machine_id, agent_slug, rel_path)
    if wait == 0:
        # Taken only if it is free now: a lock just released to a waiter reads
        # as unlocked, and its acquire would wait for that waiter's whole hold.
        try:
            async with asyncio.timeout(0):
                await lock.acquire()
            got = True
        except TimeoutError:
            got = False
    elif wait is None:
        await lock.acquire()
        got = True
    else:
        try:
            await asyncio.wait_for(lock.acquire(), wait)
            got = True
        except TimeoutError:
            got = False
    key = (machine_id, agent_slug, rel_path)
    held = Holder(kind) if got else None
    if held is not None:
        _holders[key] = held
    try:
        yield held
    finally:
        if held is not None:
            if _holders.get(key) is held:
                del _holders[key]
            lock.release()


async def expectation(machine_id: str, agent_slug: str, rel_path: str, *, stat: dict | None = None,
                      also: tuple[str, ...] | list[str] = (), cm=None) -> dict:
    """What a frame of ``rel_path`` to ``machine_id`` expects there, at every door:
    ``hashes``, the copies the machine may hold and lose (the one the two last
    held, every push of the path that did not land, and the door's own ``also``:
    the manifest's copy for a merge, the copy a settling compared, the one a
    capture kept), and the stat known of the copy there (``stat``: a record or
    the manifest's), for a program that reads no hashes. An empty list says
    nothing known is there. Toward a machine (``cm`` given) that may fold
    names (``names.may_fold``), a name with no base of its own takes the base
    of the one other name of its fold, unless the machine says it holds the
    two as two files (``names.ask``), while the platform holds no other file of
    that fold (a rename by case here: the file there is this one under its
    older spelling)."""
    from core.remote import remote_file_cache
    base = await landing.last_held(machine_id, agent_slug, rel_path)
    if base is None and cm is not None:
        base = await _base_of_its_fold(cm, machine_id, agent_slug, rel_path)
    hashes = [h for h in dict.fromkeys(
        (base, *remote_file_cache.unlanded_hashes(machine_id, agent_slug, rel_path), *also)) if h]
    out: dict = {"hashes": hashes}
    known = remote_file_cache.stat_of(stat)
    if known is not None:
        out.update(known)
    return out


async def _base_of_its_fold(cm, machine_id: str, agent_slug: str, rel_path: str) -> str | None:
    from core.remote.sync import names
    from storage.files import sync_state_store
    from storage.pg import run_db
    if not names.may_fold(cm, machine_id):
        return None
    if await asyncio.to_thread(names.platform_twins, agent_folder.agent_root(agent_slug), rel_path):
        return None
    others = await run_db(sync_state_store.bases_of_other_cases, machine_id, agent_slug, rel_path)
    folded = names.fold(rel_path)
    same = [(name, held) for name, held in others.items() if names.fold(name) == folded]
    if len(same) != 1:
        return None
    name, held = same[0]
    # Only the machine's own word that the two are two files forbids it: with
    # no answer the system's default stands.
    return None if await names.ask(cm, machine_id, agent_slug, rel_path, name) == names.TWO else held


def _open(agent_slug: str, rel_path: str) -> tuple[int, os.stat_result]:
    """The platform's copy, a regular file reached beneath the agent's folder with
    no component followed. ``OSError`` otherwise."""
    from services.infra import safe_fs
    return safe_fs.open_regular_for_read(agent_folder.agent_root(agent_slug), rel_path)


def _size_now(agent_slug: str, rel_path: str) -> int | None:
    import stat as stat_bits

    from services.infra import safe_fs
    try:
        st = safe_fs.lstat_beneath(agent_folder.agent_root(agent_slug), rel_path)
    except (OSError, ValueError):
        return None
    return st.st_size if stat_bits.S_ISREG(st.st_mode) else None


async def push_platform_copy(
    cm, machine_id: str, agent_slug: str, rel_path: str, *,
    door: str,
    person: str = "",
    planned_hash: str | None = None,
    expect: dict | None = None,
    also: tuple[str, ...] = (),
    mark_baseline: bool = False,
    skip_held: bool = False,
    gate: bool = True,
    gate_size: int | None = None,
    in_flight: bool = False,
    pair_wait: float | None = None,
    still: Callable[[os.stat_result], bool] | None = None,
    fallback: dict | None = None,
    mark_failures: bool = True,
    progress: Callable[[int, int], Awaitable[None]] | None = None,
    on_state: Callable[[str], Awaitable[None]] | None = None,
) -> Pushed:
    """Push the platform's copy of ``rel_path`` to ``machine_id``.

    In order: the machine's transfer gate (``gate``, by the copy's size or
    ``gate_size``), the pair's lock (``pair_wait``, as ``pair``), then the copy
    opened under the lock. ``still(stat)`` false: MOVED. ``planned_hash`` pins the
    bytes (a merge's plan), else the descriptor is hashed. ``skip_held``: a
    machine whose base is that hash answers HELD. ``in_flight``: a read there
    serves the platform's copy while the push may run. The push expects by
    content (``expectation``, with the door's ``also``), and the stat of
    ``expect`` when given, else of the machine's copy last pulled, probed or
    pushed there, else (``mark_baseline``) of the standing mark's baseline. A
    machine that refuses the name (``rejected`` ``name``) is UNHOLDABLE, told
    once. One whose folder for the path is not mounted (``rejected``
    ``unmounted``) is UNMOUNTED: the path is left for the merge after the folder
    is back. Every door but a merge's that meets it asks the machine first,
    before the copy is hashed: away still, it answers UNMOUNTED, and back, the
    push expects by content alone. Its answer is
    settled here: LANDED records the base and clears the mark, STALE marks the
    copy ahead with the machine's stat, CUT marks it with what the push
    expected, FAILED is the failure's rule (``fallback``: the baseline when the
    machine does not answer its probe). ``mark_failures`` false: a push that did
    not land leaves the marks to its caller.

    A left path is settled first by the lane (``door`` LANE), and pushed as the
    merge's list says by a merge. Any other door answers LEFT. A refusal leaves
    the path, for the save of ``person`` (a user sub)."""
    from core.remote import remote_file_flow, transfer_gate
    from core.remote.satellite_file_verbs import push_ceiling_s
    from services.infra import safe_fs
    from services.path_policy_v2 import PathRef

    size = gate_size if gate_size is not None else await asyncio.to_thread(_size_now, agent_slug, rel_path)
    if size is None:
        return Pushed(Outcome.GONE)
    slot = (transfer_gate.slot(machine_id, agent_slug, rel_path, size, on_state=on_state) if gate
            else contextlib.nullcontext())
    async with slot, pair(machine_id, agent_slug, rel_path, wait=pair_wait) as got:
        if got is None:
            return Pushed(Outcome.BUSY)
        try:
            src_fd, st = await asyncio.to_thread(_open, agent_slug, rel_path)
        except (OSError, ValueError):
            return Pushed(Outcome.GONE)
        try:
            return await _push_open(
                cm, machine_id, agent_slug, rel_path, src_fd, st, planned_hash=planned_hash,
                expect=expect, also=also, mark_baseline=mark_baseline, skip_held=skip_held,
                in_flight_s=push_ceiling_s(st.st_size) if in_flight else 0.0, still=still,
                fallback=fallback, mark_failures=mark_failures, progress=progress,
                ref=PathRef("agent_tree", rel_path), fd_path=Path(safe_fs.fd_path(src_fd)),
                notes=remote_file_flow, door=door, person=person, held=got)
        finally:
            os.close(src_fd)


async def _push_open(cm, machine_id: str, agent_slug: str, rel_path: str, src_fd: int,
                     st: os.stat_result, *, planned_hash, expect, also, mark_baseline, skip_held,
                     in_flight_s, still, fallback, mark_failures, progress, ref, fd_path,
                     notes, door, person, held: Holder) -> Pushed:
    stat = (st.st_size, st.st_mtime_ns)
    stop = held.stop
    if still is not None and not still(st):
        return Pushed(Outcome.MOVED, stat=stat)
    back = False
    if door != MERGE and _not_mounted_there(machine_id, agent_slug, rel_path):
        # Its folder was not mounted there: the machine is asked whether it is
        # back before the copy is hashed or sent, never answered from the
        # refusal. Away still, or no answer: nothing goes.
        if await _probe(cm, machine_id, agent_slug, rel_path) is None:
            _not_mounted(cm, notes, machine_id, agent_slug, rel_path, stat, person, machine=None,
                         mark=mark_failures)
            return Pushed(Outcome.UNMOUNTED, stat=stat)
        back = True
    held_as = await _not_held_there(cm, machine_id, agent_slug, rel_path)
    if held_as is not None:
        await tell_name(cm, machine_id, agent_slug, rel_path, person, twin=held_as)
        return Pushed(Outcome.UNHOLDABLE, stat=stat)
    try:
        content_hash = planned_hash or await asyncio.to_thread(file_hash.hash_fd, src_fd)
    except OSError as e:
        # A copy that cannot be read for its hash goes with none, so no base.
        logger.warning("push of %s goes with no hash to check: %s", rel_path, e)
        content_hash = ""
    # A left path: what the machine holds is not known, so no record may stand
    # in for it, the base among them.
    entry = notes.left_entry(machine_id, agent_slug, rel_path)
    # What the push expects of the copy there was said (by the caller, or by
    # the settling's compare): no record stands in for it. Its folder back,
    # what the disk holds is judged by content alone.
    said = expect is not None or back
    if back:
        expect = None
    if entry is not None and entry.silent:
        entry.told = entry.silent = False
    if entry is not None and door != MERGE and not back:
        if door != LANE:
            to_lane(machine_id, agent_slug, rel_path, person=person)
            return Pushed(Outcome.LEFT, content_hash, stat)
        held.kind = SETTLING
        settled = await _settle(cm, machine_id, agent_slug, rel_path, entry, content_hash, st, stop)
        held.kind = PUSHING
        if isinstance(settled, Outcome):
            return Pushed(settled, content_hash, stat)
        expect, also, said = settled.stat, settled.also, True
    elif skip_held and await landing.last_held(machine_id, agent_slug, rel_path) == content_hash:
        # A merge, a push or the machine's own change brought it there.
        notes.clear_platform_ahead(machine_id, agent_slug, rel_path, stat=stat)
        return Pushed(Outcome.HELD, content_hash, stat)
    if in_flight_s:
        # Until the push lands the machine holds older bytes: a read there
        # serves the platform's copy, for as long as the push may run.
        notes.note_platform_ahead(machine_id, agent_slug, rel_path, *stat, in_flight_s=in_flight_s)
    # A caller that says what the push expects keeps the record for the ack.
    record = notes.take_push_record(machine_id, agent_slug, rel_path) if not said else None
    if record is None and not said:
        # What a push that did not land expected, never a probe after it: an
        # edit made there since refuses this one.
        record = notes.unlanded_expect(machine_id, agent_slug, rel_path)
    if record is None and mark_baseline:
        # A push the link cut took the record with it and left it on the mark.
        standing = notes._platform_ahead.get((machine_id, agent_slug, rel_path))
        record = standing["machine"] if standing else None
    stale: dict = {}
    answer: dict = {}
    conn = cm.get_connection(machine_id)
    expected = await expectation(machine_id, agent_slug, rel_path, stat=expect if said else record,
                                 also=also, cm=cm)
    try:
        ok = await cm.push_file(
            machine_id, ref, fd_path, agent_slug=agent_slug, progress_cb=progress,
            content_hash=content_hash or None, expect=expected, stale_out=stale, stop=stop,
            ack_out=answer)
    except Exception as exc:  # noqa: BLE001  # a push that raised missed its machine: the failure's rule
        logger.warning("push of %s to %s failed: %s", rel_path, machine_id[:8], exc)
        ok = False
    if ok:
        # The base names the bytes the machine got: the hash and the time are
        # the descriptor's the push sent.
        if content_hash:
            await _record_landed(machine_id, agent_slug, rel_path, content_hash, st.st_mtime)
        notes.clear_platform_ahead(machine_id, agent_slug, rel_path, stat=stat)
        notes.drop_merge_left(machine_id, agent_slug, rel_path)
        notes.end_unlanded(machine_id, agent_slug, rel_path, hashes=True)
        return Pushed(Outcome.LANDED, content_hash, stat, record)
    if stale:
        _refused(machine_id, agent_slug, rel_path, person, stale=stale)
    elif answer.get("rejected") == "name":
        # The machine's system cannot hold that name: nothing goes there.
        notes.clear_platform_ahead(machine_id, agent_slug, rel_path, stat=stat)
        await tell_name(cm, machine_id, agent_slug, rel_path, person, twin="")
        return Pushed(Outcome.UNHOLDABLE, content_hash, stat, record)
    elif answer.get("rejected") == UNMOUNTED:
        # The path's folder is not mounted there: nothing was written.
        _not_mounted(cm, notes, machine_id, agent_slug, rel_path, stat, person,
                     machine=record if record is not None else fallback, mark=mark_failures)
        return Pushed(Outcome.UNMOUNTED, content_hash, stat, record)
    else:
        # It may have landed with its answer lost: its bytes are the platform's own.
        at = notes.note_unlanded(machine_id, agent_slug, rel_path, expected, content_hash,
                                 link=getattr(conn, "link", 0))
        cancelled = answer.get("cancelled")
        if cancelled is not None:
            # The program drops it before its commit, or past it answers its ok.
            notes.note_given_up(cancelled["command_id"], {
                "kind": "write", "key": (machine_id, agent_slug, rel_path), "hash": content_hash,
                "mtime": st.st_mtime, "stat": stat, "at": at, "last": cancelled["last"]})
        if stop.is_set():
            # A report of the file came: it is applied now, and settles the path.
            # The save did not get there: kept should the report replace it.
            if mark_failures:
                notes.note_platform_ahead(machine_id, agent_slug, rel_path, *stat,
                                          machine=record if record is not None else fallback, failed=True)
            return Pushed(Outcome.STOPPED, content_hash, stat, record)
    if not mark_failures:
        cut = conn is None or cm.get_connection(machine_id) is not conn
        return Pushed(Outcome.STALE if stale else Outcome.CUT if cut else Outcome.FAILED,
                      content_hash, stat, record, stale)
    if stale:
        # The machine is changing the file: its copy stays. The ack's stat is the
        # mark's baseline, and the next merge compares both.
        notes.note_platform_ahead(machine_id, agent_slug, rel_path, *stat,
                                  machine=notes.stale_machine_stat(stale), stale=True)
        logger.info("push of %s to %s held: the file is being changed there", rel_path, machine_id[:8])
        return Pushed(Outcome.STALE, content_hash, stat, record, stale)
    if conn is None or cm.get_connection(machine_id) is not conn:
        # The link went with the push under way: marked ahead with what it
        # expected (nothing is asked of a machine that is away). The connection
        # itself is compared: a machine back already reads as connected. A save
        # that did not get there is kept should the machine's copy win first.
        notes.note_platform_ahead(machine_id, agent_slug, rel_path, *stat,
                                  machine=record if record is not None else fallback, failed=True)
        return Pushed(Outcome.CUT, content_hash, stat, record)
    await notes.note_push_failed(cm, machine_id, agent_slug, rel_path, *stat,
                                 fallback=fallback if fallback is not None else record, person=person)
    return Pushed(Outcome.FAILED, content_hash, stat, record)


async def send_delete(cm, machine_id: str, agent_slug: str, rel_path: str, *, door: str,
                      pair_wait: float | None = None, also: tuple[str, ...] = (), person: str = "",
                      stat: dict | None = None) -> Outcome:
    """The delete of ``rel_path`` to ``machine_id``, under the pair's lock
    (``pair_wait`` as ``pair``). It expects by content (``expectation``, with the
    door's ``also``: the hash a capture kept) and the stat known there (``stat``,
    else the machine's record), and the machine's answer is its outcome:

    - GONE: no file at the name there now (removed, or none there); the base
      ends, and a removal is noted (``landing.gone_there``),
    - STALE: the copy there is another one, and stays; the path is left, and
      the lane compares it (``person``: whose delete it was),
    - UNHOLDABLE: the machine's system cannot hold the name,
    - UNMOUNTED: the path's folder is not mounted there; the base stays, and
      the merge after the folder is back decides,
    - FAILED: refused for another reason, an error, or no answer in time with
      the link up (the machine is told to drop it, ``file_push_cancel``, and an
      ok that still comes is read as the outcome); the base stays, the merge
      decides,
    - CUT: the link went; the name waits.

    Also BUSY, TWIN when the machine holds the name for a platform file of
    another case (that file goes there instead), and HELD at a merge's delete of
    a file a save brought back. A left path is settled first by the lane: LEFT
    when the machine holds another copy than the two last held. A scrub
    expects nothing and waits for no answer: SENT."""
    async with pair(machine_id, agent_slug, rel_path, wait=pair_wait, kind=DELETING) as got:
        if got is None:
            return Outcome.BUSY
        from core.remote import remote_file_cache
        if door == MERGE and await asyncio.to_thread(_size_now, agent_slug, rel_path) is not None:
            # A save brought the file back while the merge waited for the lock:
            # it goes there by the lane, and the next merge judges the path.
            return Outcome.HELD
        twin = await _standing_twin(cm, machine_id, agent_slug, rel_path) if door != SCRUB else None
        if twin is not None:
            # The machine holds this name's file for a platform file of another
            # case: that file goes into it, expecting the copy that is there now,
            # so an edit made there since refuses it.
            probe = await _probe(cm, machine_id, agent_slug, rel_path)
            if probe is not None and probe.get("exists"):
                remote_file_cache._record_agent_stat((machine_id, agent_slug, twin), probe)
            to_lane(machine_id, agent_slug, twin)
            return Outcome.TWIN
        frame: dict = {"type": "file_push", "agent_slug": agent_slug, "action": "delete", "path": rel_path,
                 "path_kind": "agent_tree"}
        if door == SCRUB:
            # What a person's machine may not hold always goes, by its name.
            return await _send_scrub(cm, machine_id, frame)
        if door == LANE and _not_mounted_there(machine_id, agent_slug, rel_path):
            # Its folder is not mounted there: the merge after it is back decides.
            return Outcome.UNMOUNTED
        if door == LANE and remote_file_cache.left_entry(machine_id, agent_slug, rel_path) is not None:
            got.kind = SETTLING
            verdict = await _settle_delete(cm, machine_id, agent_slug, rel_path, got.stop, also)
            got.kind = DELETING
            if isinstance(verdict, Outcome):
                return verdict
            stat, also = verdict.stat, verdict.also
        elif stat is None:
            stat = remote_file_cache._pull_stat_records.get((machine_id, agent_slug, rel_path))
        frame["expect"] = await expectation(machine_id, agent_slug, rel_path, stat=stat, also=also, cm=cm)
        return await _delete_answered(cm, machine_id, agent_slug, rel_path, frame, person)


async def _send_scrub(cm, machine_id: str, frame: dict) -> Outcome:
    conn = cm.get_connection(machine_id)
    try:
        await cm.send_fire_and_forget(machine_id, frame)
    except Exception:  # noqa: BLE001  # whether a send that raised put its frame out is not known
        logger.warning("the delete of %s to %s may not have gone", frame["path"], machine_id[:8], exc_info=True)
        return Outcome.FAILED
    if conn is None or cm.get_connection(machine_id) is not conn:
        return Outcome.CUT
    return Outcome.SENT


async def _delete_answered(cm, machine_id: str, agent_slug: str, rel_path: str, frame: dict,
                           person: str) -> Outcome:
    """The delete frame sent, its answer awaited and read as its outcome."""
    import config
    from core.remote import remote_file_cache
    conn = cm.get_connection(machine_id)
    if conn is None:
        return Outcome.CUT
    try:
        command_id, answer = await cm.begin_command(
            machine_id, frame, future=landing.PushAck(loop=asyncio.get_running_loop()))
    except RuntimeError:
        return Outcome.CUT
    except Exception:  # noqa: BLE001  # whether a send that raised put its frame out is not known
        logger.warning("the delete of %s to %s may not have gone", rel_path, machine_id[:8], exc_info=True)
        return Outcome.FAILED
    try:
        ack = await asyncio.wait_for(answer, float(getattr(config, "PUSH_STALL_S", 90.0)))
    except TimeoutError:
        cm.forget_command(command_id)
        if cm.get_connection(machine_id) is not conn:
            return Outcome.CUT
        # The program drops it before it removes anything, or answers its ok.
        remote_file_cache.note_given_up(command_id, {"kind": "delete", "key": (machine_id, agent_slug, rel_path),
                                                     "at": landing.receipt()})
        with contextlib.suppress(Exception):
            conn.enqueue_send_nowait({"type": "file_push_cancel", "command_id": command_id})
        logger.warning("the delete of %s on %s got no answer: the next merge decides", rel_path, machine_id[:8])
        return Outcome.FAILED
    except RuntimeError:
        return Outcome.CUT
    status = ack.get("status")
    if status == "ok":
        await _gone(machine_id, agent_slug, rel_path, removed=ack.get("removed"),
                    received=getattr(answer, "received", 0))
        return Outcome.GONE
    if status == remote_file_cache.PUSH_ACK_STALE:
        # Another copy than the platform's own stands there: it stays, the lane
        # compares it, and a third copy is the merge's to keep.
        logger.info("the delete of %s on %s was refused: the file there was changed", rel_path, machine_id[:8])
        _refused(machine_id, agent_slug, rel_path, person, stale=ack, deleted=True)
        return Outcome.STALE
    if status == "rejected" and ack.get("reason") == "name":
        return Outcome.UNHOLDABLE
    if status == "rejected" and ack.get("reason") == UNMOUNTED:
        # Its folder is not mounted there: nothing was removed, the base stays.
        logger.info("the delete of %s on %s waits: its folder there is not mounted", rel_path, machine_id[:8])
        remote_file_cache.leave(machine_id, agent_slug, rel_path, remote_file_cache.UNMOUNTED, person=person)
        _owe_notice(cm, machine_id, agent_slug, rel_path)
        return Outcome.UNMOUNTED
    logger.warning("the delete of %s on %s was not carried out: %s", rel_path, machine_id[:8],
                   ack.get("error") or ack.get("reason") or status)
    return Outcome.FAILED


async def _gone(machine_id: str, agent_slug: str, rel_path: str, *, removed, at: int | None = None,
                received: int = 0) -> None:
    """No file at the name there any more: nothing of the path is on its way
    there, it is no longer left, and its base ends (``removed`` True: the
    machine removed a file, noted as its removal). ``at``: the place of a
    delete given up on whose ``ok`` came late (``landing.receipt`` at the
    give-up). What went out after it came after it there too, so only the
    pushes noted up to it end, and a push of the path that landed after it
    keeps the path and its base. ``received``: where the delete's answer was
    received, so a report received before it is older than the delete."""
    from core.remote import remote_file_cache
    remote_file_cache.end_unlanded(machine_id, agent_slug, rel_path, hashes=True, upto=at)
    if at is not None and landing.push_landed_at(machine_id, agent_slug, rel_path) > at:
        return
    remote_file_cache.take_push_record(machine_id, agent_slug, rel_path)
    remote_file_cache.drop_merge_left(machine_id, agent_slug, rel_path)
    await landing.gone_there(machine_id, agent_slug, rel_path, removed=removed is True, after=at,
                             received=received)


async def _late_gone(machine_id: str, agent_slug: str, rel_path: str, *, removed, at: int) -> None:
    """``_gone`` for a delete's late ``ok``, under the pair's lock, taken at the
    task's first step. The machine's report of a file made there after the
    delete comes behind the ``ok`` and lands under that lock too, so it lands
    after this and keeps its base."""
    async with pair(machine_id, agent_slug, rel_path, kind=DELETING):
        await _gone(machine_id, agent_slug, rel_path, removed=removed, at=at)


def late_answer(cm, machine_id: str, msg: dict) -> None:
    """An answer to a frame the platform gave up on with the link up
    (``file_push_cancel``). ``dropped``: nothing was written, and what that push
    carried ends. A push's ``ok`` is read as its landing, a delete's as its
    outcome (GONE), also when it follows a ``dropped``. Anything else changes
    nothing: the give-up's failure stands. Any other answer after the first is
    logged and changes nothing."""
    from core.background import spawn
    from core.remote import remote_file_cache, satellite_push_run
    cid = str(msg.get("command_id") or "")
    facts = remote_file_cache._given_up.get(cid)
    if facts is None or facts["key"][0] != machine_id:
        return
    status = msg.get("status")
    agent_slug, rel_path = facts["key"][1], facts["key"][2]
    before = remote_file_cache.read_given_up(cid, str(status))
    if before and not (before == "dropped" and status == "ok"):
        logger.info("the %s of %s on %s, given up on, answered %s after %s: nothing changes",
                    facts["kind"], rel_path, machine_id[:8], status, before)
        return
    if status == "dropped":
        if facts["kind"] == "write":
            remote_file_cache.drop_unlanded_push(machine_id, agent_slug, rel_path, facts["at"])
        return
    if status == "ok" and facts["kind"] == "delete":
        spawn(_late_gone(machine_id, agent_slug, rel_path, removed=msg.get("removed"), at=facts["at"]),
              name="late_delete", owner="sync_push")
        return
    if status != "ok" or facts["kind"] != "write" or not facts["last"] or not facts["hash"]:
        return
    satellite_push_run.landed_late(machine_id, agent_slug, rel_path, facts["hash"])
    remote_file_cache.record_committed_stat(machine_id, agent_slug, rel_path, msg)
    remote_file_cache.clear_platform_ahead(machine_id, agent_slug, rel_path, stat=facts["stat"])
    remote_file_cache.drop_merge_left(machine_id, agent_slug, rel_path)
    remote_file_cache.end_unlanded(machine_id, agent_slug, rel_path, hashes=True, upto=facts["at"])
    spawn(_record_landed(machine_id, agent_slug, rel_path, facts["hash"], facts["mtime"]),
          name="late_landing", owner="sync_push")


async def _not_held_there(cm, machine_id: str, agent_slug: str, rel_path: str, *,
                          guess: bool = True) -> str | None:
    """None when the machine can hold ``rel_path`` under that name. Else "" for a
    name its system refuses, or the platform name it holds the file under
    (``guess`` False: "" too while no merge of this connection said which)."""
    from core.remote.sync import names
    os_word = getattr(cm, "satellite_os", lambda _machine: None)(machine_id)
    if names.unholdable(os_word if isinstance(os_word, str) else None, rel_path):
        return ""
    twins = await asyncio.to_thread(names.platform_twins, agent_folder.agent_root(agent_slug), rel_path)
    if not twins:
        return None

    async def has_base(name: str) -> bool:
        return await landing.last_held(machine_id, agent_slug, name) is not None

    holder = await names.held_name(cm, machine_id, agent_slug, rel_path, twins, has_base, guess=guess)
    return None if holder in (None, rel_path) else holder


async def lands_as_itself(cm, machine_id: str, agent_slug: str, rel_path: str) -> bool:
    """Whether the machine's file at ``rel_path`` may land on the platform's copy
    of that name, for a read or a report. A name the platform does not hold lands
    as a new file (a rename by case there). Not one it holds as one file with
    another platform file, unless the last merge on this connection read that
    file as this name: its bytes may be the other's."""
    from core.remote.satellite_file_verbs import ABSENT
    if await asyncio.to_thread(landing._copy_now, agent_slug, rel_path) == ABSENT:
        return True
    return await _not_held_there(cm, machine_id, agent_slug, rel_path, guess=False) is None


async def _standing_twin(cm, machine_id: str, agent_slug: str, rel_path: str) -> str | None:
    """A platform file whose name folds with ``rel_path`` that the machine may hold
    under this name, else None."""
    from core.remote.sync import names
    twins = await asyncio.to_thread(names.platform_twins, agent_folder.agent_root(agent_slug), rel_path)
    for twin in twins:
        if await names.ask(cm, machine_id, agent_slug, rel_path, twin) != names.TWO:
            return twin
    return None


def _under_told(cm, machine_id: str, agent_slug: str, rel_path: str) -> bool:
    """Whether ``rel_path`` lies under a folder the last merge of the pair listed
    as not mounted on the machine (the folders told), as the machine tells names
    apart."""
    from core import layout
    from core.remote.sync import names
    folds = names.may_fold(cm, machine_id)
    rel = layout.name_on(rel_path, folds=folds)
    return any(agent == agent_slug and (not folder or rel.startswith(layout.name_on(folder, folds=folds) + "/"))
               for agent, folder in _told_mounts.get(machine_id, ()))


def read_serves_ours(cm, machine_id: str, agent_slug: str, rel_path: str, *, said: bool | None) -> bool:
    """Whether a read of ``rel_path`` from the machine serves the platform's copy
    and pulls nothing, its folder being away there: the machine said so
    (``said`` True), or the last merge listed the folder as not mounted, or the
    path is left so (``said`` False: the machine answered with its copy, None:
    no answer). The empty mount point is never read, and a machine's word that
    the folder is away owes the folder's notice as a refusal does. A copy it
    answers with under a folder told away says the folder is back: the pair is
    owed the merge that ends the folder's mark, and reads pull again after it."""
    from core.remote import machine_push_lane
    if said:
        heard_away(cm, machine_id, agent_slug, rel_path)
        return True
    if _under_told(cm, machine_id, agent_slug, rel_path):
        if said is False:
            machine_push_lane.owe_settle(machine_id, agent_slug)
        return True
    return _not_mounted_there(machine_id, agent_slug, rel_path)


async def _record_landed(machine_id: str, agent_slug: str, rel_path: str, content_hash: str,
                         mtime: float) -> None:
    """Best effort: a store that does not answer leaves the base to the next merge."""
    import psycopg
    try:
        await landing.record_pushed(machine_id, agent_slug, rel_path, content_hash, mtime)
    except psycopg.Error as e:
        logger.warning("the merge base of %s on machine %s was not recorded: %s",
                       rel_path, machine_id[:8], e)


# -- the left paths ------------------------------------------------------------


def to_lane(machine_id: str, agent_slug: str, rel_path: str, *, person: str = "",
            deleted: bool = False) -> None:
    """The machine's lane takes the name (``deleted``: its delete): it settles a
    left path as its next step. The name waited (a mark, a left path), so whether
    the machine may still hold it is asked again."""
    from core.remote import machine_push_lane
    machine_push_lane.mark(machine_id, agent_slug, rel_path, person=person, waited=True, deleted=deleted)


def _not_mounted(cm, notes, machine_id: str, agent_slug: str, rel_path: str, stat: tuple[int, int],
                 person: str, *, machine: dict | None, mark: bool) -> None:
    """The path's folder is not mounted on the machine: the path is left for the
    merge after the folder is back, and (``mark``) the save is kept should the
    copy there win then (``machine``: what is known of that copy), as a save the
    machine refused, whose author is told. Nobody is told of the save meanwhile:
    the folder's notice says it (``tell_mounts``)."""
    from core.remote import remote_file_cache
    notes.leave(machine_id, agent_slug, rel_path, remote_file_cache.UNMOUNTED, person=person)
    if mark:
        notes.note_platform_ahead(machine_id, agent_slug, rel_path, *stat, machine=machine, stale=True,
                                  person=person)
    _owe_notice(cm, machine_id, agent_slug, rel_path)


def _owe_notice(cm, machine_id: str, agent_slug: str, rel_path: str) -> None:
    """The machine said the path's folder is not mounted there: while no merge's
    list has told that folder, the pair is owed a merge at once, with a session
    open there too. Its list names the folder, and the folder's notice goes then."""
    from core.remote import machine_push_lane
    if not _under_told(cm, machine_id, agent_slug, rel_path):
        machine_push_lane.owe_settle(machine_id, agent_slug)


def heard_away(cm, machine_id: str, agent_slug: str, rel_path: str) -> None:
    """A look at the path found its folder is not mounted on the machine: a left
    path is left so, and the folder's notice is owed as at a refusal."""
    from core.remote import remote_file_cache
    if remote_file_cache.left_entry(machine_id, agent_slug, rel_path) is not None:
        remote_file_cache.leave(machine_id, agent_slug, rel_path, remote_file_cache.UNMOUNTED)
    _owe_notice(cm, machine_id, agent_slug, rel_path)


def _not_mounted_there(machine_id: str, agent_slug: str, rel_path: str) -> bool:
    """The path is left because its folder is not mounted on the machine."""
    from core.remote import remote_file_cache
    entry = remote_file_cache.left_entry(machine_id, agent_slug, rel_path)
    return entry is not None and entry.why == remote_file_cache.UNMOUNTED


def _refused(machine_id: str, agent_slug: str, rel_path: str, person: str, *, stale: dict,
             deleted: bool = False) -> None:
    """The machine refused the platform's copy (``deleted``: its delete): the path
    is left there, and its lane settles it at once, a few times, then the sweep.
    The copy the refusal named, with its hash when the program hashed it, is what
    the settling compares a probe of that very copy by."""
    from core.remote import remote_file_cache
    entry = remote_file_cache.leave(machine_id, agent_slug, rel_path, remote_file_cache.REFUSED,
                                    person=person)
    seen = remote_file_cache.stale_machine_stat(stale)
    entry.answered = {**seen, "hash": stale["hash"]} if seen is not None and stale.get("hash") else None
    entry.settled += 1
    if entry.settled <= SETTLE_AT_ONCE:
        to_lane(machine_id, agent_slug, rel_path, person=entry.person, deleted=deleted)


def dropped(machine_id: str, agent_slug: str, rel_path: str) -> None:
    """The lane drops a name its machine may no longer hold: no push of it goes
    there, so its mark ends. Its left path stays, since nobody compared what the
    machine holds, and it is marked told: no save of it is on its way to be told."""
    from core.remote import remote_file_cache
    remote_file_cache.clear_platform_ahead(machine_id, agent_slug, rel_path)
    entry = remote_file_cache.left_entry(machine_id, agent_slug, rel_path)
    if entry is not None:
        entry.told = entry.silent = True


def waits_for_compare(machine_id: str, agent_slug: str, rel_path: str, *,
                      crossed: dict | None = None, copy: tuple[int, int] | None = None) -> bool:
    """Whether a machine's write over a platform copy changed since the two last
    held (or deleted since: a delete refused there) lands nothing, its path being
    left for a compare of the two copies: it puts the name on the lane, whose
    compare decides by the clocks, a delete as a merge does. Landed, a report
    that waited could put an older copy over a newer save, or bring back a file
    deleted after it. A delete needs no such stop: its own judge never takes a
    changed copy. A person's own folder waits the same: the merge the lane owes
    compares its left path as that person.

    ``crossed``: the report (its ``hash``, and the ``size`` and ``mtime_ns`` it
    names) of a change the clocks do not put after the platform's
    (``winner.CROSSED``), on a path not left yet. The platform's save (its
    ``copy``: size and time) or its delete (no ``copy``) is refused there now, as
    its push would be, and the path is left so: the save is marked as refused, and
    the compare keeps whichever copy loses."""
    from core.remote import remote_file_cache
    left = remote_file_cache.left_entry(machine_id, agent_slug, rel_path)
    if left is None and crossed is None:
        return False
    if left is None:
        logger.info("the report of %s from %s is not applied: it crossed the platform's change, and the two "
                    "are compared", rel_path, machine_id[:8])
        _refused(machine_id, agent_slug, rel_path, "", stale=crossed or {}, deleted=copy is None)
        if copy is not None:
            remote_file_cache.note_platform_ahead(
                machine_id, agent_slug, rel_path, *copy,
                machine=remote_file_cache.stale_machine_stat(crossed or {}), stale=True)
        return True
    logger.info("the report of %s from %s is not applied: the path waits for a compare of the two copies",
                rel_path, machine_id[:8])
    to_lane(machine_id, agent_slug, rel_path, person=left.person)
    return True


def report_came(machine_id: str, agent_slug: str, rel_path: str, received: int, *, ends: bool) -> None:
    """The machine's own report of a left path, received at ``received``: one that
    says what the machine holds (``ends``) settles the path, any other puts its
    name back on the lane, since the machine's copy moved."""
    from core.remote import remote_file_cache
    entry = remote_file_cache.left_entry(machine_id, agent_slug, rel_path)
    if entry is None or received <= entry.at:
        return
    if ends:
        remote_file_cache.drop_merge_left(machine_id, agent_slug, rel_path)
    else:
        to_lane(machine_id, agent_slug, rel_path, person=entry.person)


@dataclass
class _Expect:
    """What a settled push expects there: the stat of the copy compared (None
    when there is none) and the hash it was compared by."""
    stat: dict | None
    also: tuple[str, ...] = ()


_places: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Semaphore]] = {}
# The machine's last list of each pair: (when, {path: entry}).
_lists: dict[tuple[str, str], tuple[float, dict[str, dict]]] = {}


def _place(machine_id: str) -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    held = _places.get(machine_id)
    if held is None or held[0] is not loop:
        held = _places[machine_id] = (loop, asyncio.Semaphore(_COMPARE_PLACES))
    return held[1]


async def _settle(cm, machine_id: str, agent_slug: str, rel_path: str, entry, p_hash: str,
                  st: os.stat_result, stop: asyncio.Event) -> Outcome | _Expect:
    """A left path, under the pair's lock: an Outcome when nothing is sent (HELD:
    both hold the platform's copy, LEFT: it stays left), else what the push of
    the platform's copy expects there. A report of the path that comes stops it
    between two steps: what the report says settles the path."""
    from core.remote import machine_push_lane, remote_file_cache
    seen_at = landing.receipt()
    probe = await _probe(cm, machine_id, agent_slug, rel_path)
    if probe is None or stop.is_set():
        return Outcome.LEFT
    common = await landing.last_held(machine_id, agent_slug, rel_path)
    if not probe.get("exists"):
        remote_file_cache.drop_merge_left(machine_id, agent_slug, rel_path)
        if common is not None and common == p_hash:
            # An absence of the copy the two last held: the merge's to judge.
            machine_push_lane.owe_settle(machine_id, agent_slug)
            return Outcome.LEFT
        # Nothing is there: what the platform's own copies were is all it expects.
        return _Expect(None)
    if entry.verdict == remote_file_cache.THIRD and remote_file_cache._same_machine_copy(entry.stat or {}, probe):
        machine_push_lane.owe_settle(machine_id, agent_slug)
        return Outcome.LEFT
    s_hash, probe = await _compared_hash(cm, machine_id, agent_slug, rel_path, probe, entry)
    if s_hash is None or stop.is_set():
        return Outcome.LEFT
    if s_hash == p_hash:
        await landing.record_base(machine_id, agent_slug, rel_path, p_hash, st.st_mtime, seen_at=seen_at)
        # The copy compared is the machine's: the next push expects exactly it.
        remote_file_cache._record_agent_stat((machine_id, agent_slug, rel_path), probe)
        remote_file_cache.clear_platform_ahead(machine_id, agent_slug, rel_path,
                                               stat=(st.st_size, st.st_mtime_ns))
        remote_file_cache.drop_merge_left(machine_id, agent_slug, rel_path)
        return Outcome.HELD
    if winner.machine_holds_ours(s_hash, common, remote_file_cache.unlanded_hashes(machine_id, agent_slug,
                                                                                  rel_path)):
        # The machine holds the platform's own copy: the platform's goes there,
        # expecting the very copy that was compared.
        return _Expect({"size": probe["size"], "mtime_ns": probe["mtime_ns"]}, (s_hash,))
    entry.verdict, entry.stat = remote_file_cache.THIRD, probe
    machine_push_lane.owe_settle(machine_id, agent_slug)
    logger.info("%s/%s is changed on machine %s and here: left for a merge of the two",
                agent_slug, rel_path, machine_id[:8])
    return Outcome.LEFT


# What a read's compare found the machine's copy to be.
SAME, OURS, THIRD_COPY, UNREAD = "same", "ours", "third", "unread"


async def compare_for_read(cm, machine_id: str, agent_slug: str, rel_path: str, probe: dict,
                           p_hash: str, common: str | None) -> tuple[str, dict]:
    """A read's compare of the machine's copy that ``probe`` saw with the platform's
    (``p_hash``), under the pair's lock the read holds: SAME bytes, OURS (the copy
    the two last held, ``common``, or the bytes of a push that got no answer), a
    THIRD_COPY, or UNREAD (past ``COMPARE_PULL_MAX``, or no hash came: the lane
    settles it by the machine's list). With the probe the verdict holds for."""
    from core.remote import remote_file_cache
    if probe["size"] > COMPARE_PULL_MAX:
        return UNREAD, probe
    s_hash, probe = await _compared_hash(cm, machine_id, agent_slug, rel_path, probe)
    if s_hash is None:
        return UNREAD, probe
    if s_hash == p_hash:
        return SAME, probe
    if winner.machine_holds_ours(s_hash, common, remote_file_cache.unlanded_hashes(machine_id, agent_slug,
                                                                                  rel_path)):
        return OURS, probe
    return THIRD_COPY, probe


async def _settle_delete(cm, machine_id: str, agent_slug: str, rel_path: str,
                         stop: asyncio.Event, also: tuple[str, ...] = ()) -> Outcome | _Expect:
    """A left path whose platform copy was deleted, under the pair's lock: what the
    delete expects when the machine holds the copy the two last held, or one of
    the delete's own (``also``: the copy a person's delete put into the Recover
    bin), so the delete goes; else the outcome in its place (GONE: no file there
    either). A report of the path stops it, as ``_settle``."""
    from core.remote import machine_push_lane, remote_file_cache
    entry = remote_file_cache.left_entry(machine_id, agent_slug, rel_path)
    probe = await _probe(cm, machine_id, agent_slug, rel_path)
    if probe is None or stop.is_set():
        return Outcome.LEFT
    if entry is None:
        return _Expect(None)
    if not probe.get("exists"):
        await _gone(machine_id, agent_slug, rel_path, removed=None)
        return Outcome.GONE
    if entry.verdict == remote_file_cache.THIRD and remote_file_cache._same_machine_copy(entry.stat or {}, probe):
        machine_push_lane.owe_settle(machine_id, agent_slug)
        return Outcome.LEFT
    s_hash, probe = await _compared_hash(cm, machine_id, agent_slug, rel_path, probe, entry)
    if s_hash is None or stop.is_set():
        return Outcome.LEFT
    if winner.machine_holds_ours(s_hash, await landing.last_held(machine_id, agent_slug, rel_path),
                                 (*remote_file_cache.unlanded_hashes(machine_id, agent_slug, rel_path), *also)):
        # The platform's own copy is there: it goes, expecting the very copy compared.
        return _Expect({"size": probe["size"], "mtime_ns": probe["mtime_ns"]}, (s_hash,))
    entry.verdict, entry.stat = remote_file_cache.THIRD, probe
    machine_push_lane.owe_settle(machine_id, agent_slug)
    return Outcome.LEFT


async def _compared_hash(cm, machine_id: str, agent_slug: str, rel_path: str,
                         probe: dict, entry=None) -> tuple[str | None, dict]:
    """The hash of the machine's copy and the probe it holds for, bracketed by a
    second probe: None when it cannot be read or keeps moving (being written:
    once more, then the sweep). A probe of the very copy a refusal named by its
    hash (``entry.answered``) is that hash, with nothing pulled."""
    from core.remote import remote_file_cache
    answered = getattr(entry, "answered", None)
    if answered is not None and remote_file_cache._same_machine_copy(answered, probe):
        return answered["hash"], probe
    for _ in range(2):
        s_hash = await _machine_hash(cm, machine_id, agent_slug, rel_path, probe)
        if s_hash is None:
            return None, probe
        again = await _probe(cm, machine_id, agent_slug, rel_path)
        if again is None:
            return None, probe
        if remote_file_cache._same_machine_copy(probe, again):
            return s_hash, probe
        probe = again
    return None, probe


async def _probe(cm, machine_id: str, agent_slug: str, rel_path: str, *,
                 away: list[str | None] | None = None) -> dict | None:
    """The machine's copy of the path, None when it gave no answer with its size
    and time. Its folder not mounted there is None too (``away`` takes the
    folder the answer names)."""
    from core.remote import remote_file_cache
    from services.path_policy_v2 import PathRef
    said: list[str | None] = []
    probe = await remote_file_cache._probe_stat(cm, machine_id, PathRef("agent_tree", rel_path),
                                                agent_slug=agent_slug, away=said)
    if said:
        heard_away(cm, machine_id, agent_slug, rel_path)
        if away is not None:
            away.extend(said)
        return None
    if probe is None or (probe.get("exists") and not (
            isinstance(probe.get("size"), int) and isinstance(probe.get("mtime_ns"), int))):
        return None
    return probe


async def _machine_hash(cm, machine_id: str, agent_slug: str, rel_path: str, probe: dict) -> str | None:
    """The hash of the machine's copy that ``probe`` saw, or None: a small one is
    pulled into a private file, a large one is read off the machine's list when
    the list names that very copy."""
    if probe["size"] > COMPARE_PULL_MAX:
        return await _listed_hash(cm, machine_id, agent_slug, rel_path, probe)
    place = _place(machine_id)
    try:
        await asyncio.wait_for(place.acquire(), _COMPARE_WAIT_S)
    except TimeoutError:
        return None
    try:
        return await _pulled_hash(cm, machine_id, agent_slug, rel_path)
    finally:
        place.release()


async def _pulled_hash(cm, machine_id: str, agent_slug: str, rel_path: str) -> str | None:
    from services.path_policy_v2 import PathRef
    folder = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="oto-compare-"))
    try:
        came: dict = {}
        try:
            ok = await cm.pull_file_to_path(machine_id, PathRef("agent_tree", rel_path), folder / "copy",
                                            agent_slug=agent_slug, max_bytes=COMPARE_PULL_MAX,
                                            hash_out=came)
        except Exception as e:  # noqa: BLE001  # a pull that raised brought nothing to compare
            logger.info("the compare of %s on %s pulled nothing: %s", rel_path, machine_id[:8], e)
            return None
        return came.get("hash") if ok else None
    finally:
        await asyncio.to_thread(shutil.rmtree, folder, True)


async def _listed_hash(cm, machine_id: str, agent_slug: str, rel_path: str, probe: dict) -> str | None:
    from core.remote import remote_file_cache
    from core.remote.remote_workspace_sync import manifest_entries, manifest_request
    key = (machine_id, agent_slug)
    when, listed = _lists.get(key, (0.0, {}))
    if time.monotonic() - when >= _LIST_EVERY_S:
        try:
            reply = await cm.send_command(machine_id, manifest_request(agent_slug), timeout=30.0)
        except (RuntimeError, TimeoutError) as e:
            logger.info("the list of %s on %s did not come: %s", agent_slug, machine_id[:8], e)
            return None
        entries = manifest_entries(machine_id, agent_slug, reply)
        if entries is None:
            return None
        listed = {e["path"]: e for e in entries if e.get("hash")}
        _lists[key] = (time.monotonic(), listed)
    entry = listed.get(rel_path)
    # An entry counts only for the very copy the probe saw: a list asked before
    # an edit there would name the older bytes.
    if entry is None or entry.get("stat") is None or not remote_file_cache._same_machine_copy(
            probe, {"exists": True, **entry["stat"]}):
        return None
    return entry["hash"]


# -- the sweep ------------------------------------------------------------------


async def sweep(cm) -> None:
    """The second owner of what is left on a connected machine, every round: the
    name of a left path nothing settled goes back on its lane, a few times with a
    pause that doubles; one whose compare found a third copy is looked at again
    when the machine's copy moved; a save whose push failed with the link up is
    sent again the same way (W41). A save that has not reached its machine after
    a while is told to its person, once, but for one left because its folder is
    not mounted there: the folder's notice tells it. Such a path is asked of the
    machine at every round, one under each folder it says is away: its first
    answer with the copy there leaves it as any path a merge must judge, and the
    pair is owed that merge.

    The notices the Recover bin owes go out at every round, whatever its other
    steps did."""
    try:
        await _left_round(cm)
    except Exception:  # noqa: BLE001  # the bin's owed notices go out all the same
        logger.warning("the sweep of left paths failed", exc_info=True)
    # The notices the bin owes: a cancel, an error or a restart left them.
    await tell_owed()


async def _left_round(cm) -> None:
    """One round of the sweep over what is left on the connected machines."""
    from core.remote import machine_push_lane, remote_file_cache
    now = time.monotonic()
    connected = set(cm.get_connected_machines())
    for (machine_id, agent_slug), left in list(remote_file_cache._merge_left.items()):
        if machine_id not in connected:
            continue
        probes = 0
        away: list[str | None] = []
        for rel_path, entry in sorted(list(left.items()), key=lambda item: item[1].made):
            if machine_push_lane.owed(machine_id, agent_slug, rel_path):
                continue
            if entry.why == remote_file_cache.UNKEPT:
                continue                # it waits, and takes no probe: its merge reads the machine's list
            if entry.why == remote_file_cache.UNMOUNTED:
                if probes >= SWEEP_PROBES or any(
                        isinstance(f, str) and (not f or rel_path.startswith(f + "/")) for f in away):
                    continue
                probes += 1
                if await _probe(cm, machine_id, agent_slug, rel_path, away=away) is not None:
                    # Its folder is back there.
                    remote_file_cache.leave(machine_id, agent_slug, rel_path, remote_file_cache.UNJUDGED)
                    machine_push_lane.owe_settle(machine_id, agent_slug)
                continue
            if entry.verdict == remote_file_cache.THIRD:
                if probes >= SWEEP_PROBES:
                    continue
                probes += 1
                probe = await _probe(cm, machine_id, agent_slug, rel_path)
                if probe is not None and not remote_file_cache._same_machine_copy(entry.stat or {}, probe):
                    entry.settled = 0
                    to_lane(machine_id, agent_slug, rel_path, person=entry.person)
            elif entry.tries < SWEEP_TRIES and now >= entry.retry_at:
                entry.tries += 1
                entry.retry_at = now + SWEEP_PAUSE_S * 2 ** entry.tries
                entry.settled = 0
                to_lane(machine_id, agent_slug, rel_path, person=entry.person)
    for (machine_id, agent_slug, rel_path), mark in list(remote_file_cache._platform_ahead.items()):
        if (machine_id not in connected or not mark.get("failed") or mark["in_flight_until"] > now
                or machine_push_lane.owed(machine_id, agent_slug, rel_path)):
            continue
        if mark["tries"] < SWEEP_TRIES and now >= mark["retry_at"]:
            mark["tries"] += 1
            mark["retry_at"] = now + SWEEP_PAUSE_S * 2 ** mark["tries"]
            to_lane(machine_id, agent_slug, rel_path, person=mark.get("person", ""))
    await _waits_round(connected)
    for machine_id in connected:
        machine_push_lane.kick(machine_id)
    await _tell(cm, connected, now)


# A wait whose copy did not come is tried again this long after its last try, or
# after the last merge the sweep owed for it.
WAIT_RETRY_S = 3600.0
# The bin's last answer for each machine, agent and room the sweep asked, with the
# wait it asked for: a merge is owed when it turns from no to yes, or the question
# moves to another wait, not at every round it stays yes (a merge that cannot act
# on a file leaves its wait as it was).
_waits_answered: dict[tuple[str, str, bool], tuple[str, bool]] = {}
# The waits the sweep owed a merge for: (machine, agent, path) to the wait's last
# try then and when it was owed. A door that makes the wait again moves its last
# try, which ends the mark. Memory: a restart owes each wait one merge more.
_waits_owed: dict[tuple[str, str, str], tuple[float, float]] = {}


async def _waits_round(connected: set[str]) -> None:
    """A pair with a path that waits is owed a merge only when the keep that refused
    would now answer yes: an hour passed since a copy that did not come was tried,
    or since the last merge the sweep owed for it, or the bin's answer for a
    waiting copy, asked as its keep asks (``_keep_would_take``), turned from no to
    yes. The bin is asked once for each room the agent's waits asked for, with the
    smallest copy among the waits that have not had a merge the sweep owed for
    them: when that one cannot be kept, no larger one of that room can, and a wait
    that stood through its merge (one the merge cannot act on) answers for no other."""
    from core.remote import machine_push_lane
    from core.remote.sync import told
    from storage.pg import run_db
    now = time.time()
    asked: set[tuple[str, str, bool]] = set()
    waits: set[tuple[str, str, str]] = set()
    for machine_id in sorted(connected):
        agents = sorted({agent for agent, _rel in told._waits.get(machine_id, {})})
        for agent_slug in agents:
            smallest: dict[bool, tuple[int, str, float]] = {}
            due: list[tuple[str, float]] = []
            for rel_path, wait in told.waiting(machine_id, agent_slug).items():
                tried = float(wait.get("tried_at") or 0)
                waits.add((machine_id, agent_slug, rel_path))
                mark = _waits_owed.get((machine_id, agent_slug, rel_path))
                owed_at = mark[1] if mark is not None and mark[0] == tried else None
                if wait.get("kept") == "failed":
                    if now - (tried if owed_at is None else owed_at) >= WAIT_RETRY_S:
                        due.append((rel_path, tried))
                    continue
                if owed_at is not None:
                    continue
                free_only, size = bool(wait.get("free_only")), max(int(wait.get("size") or 0), 1)
                if free_only not in smallest or size < smallest[free_only][0]:
                    smallest[free_only] = (size, rel_path, tried)
            for free_only, (size, rel_path, tried) in smallest.items():
                key = (machine_id, agent_slug, free_only)
                asked.add(key)
                yes = await run_db(_keep_would_take, agent_slug, rel_path, size, free_only)
                if yes and _waits_answered.get(key) != (rel_path, True):
                    due.append((rel_path, tried))
                _waits_answered[key] = (rel_path, yes)
            for rel_path, tried in due:
                _waits_owed[(machine_id, agent_slug, rel_path)] = (tried, now)
            if due:
                machine_push_lane.owe_settle(machine_id, agent_slug)
    for key in [k for k in _waits_answered if k not in asked and k[0] in connected]:
        del _waits_answered[key]
    for owed_key in [k for k in _waits_owed if k not in waits and k[0] in connected]:
        del _waits_owed[owed_key]


def _keep_would_take(agent_slug: str, rel_path: str, size: int, free_only: bool) -> bool:
    """Whether the bin would keep a copy of ``size`` bytes as a clash's keep asks: a
    copy that takes free room alone fits under the cap as it is, any other may make
    room (it is held for its change, so it makes room past the cap), and at the
    disk's floor the floor answers as it does for that keep. Blocking."""
    from storage.files import recover_bin_store
    verdict, _entry = recover_bin_store.room_refuses(agent_slug, rel_path, size, evict=not free_only)
    if verdict not in ("", "already"):
        return False
    return not recover_bin_store.floor_refuses(agent_slug, rel_path, size, evict=False, over_cap=not free_only)

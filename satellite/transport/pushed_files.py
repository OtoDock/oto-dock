"""The paired program's one writer: every ``file_push`` frame the platform
sends, the agent tree's and a host path's, is written or removed here.

A frame is judged on the loop (``sessions/file_channel.py``) and handed to
``Writer.submit`` before any await, so frames keep the order they came in.
Each joins the queue of its key, ``(the root by realpath, layout's fold of
the path)``: names that fold together wait for each other on every host,
and other keys run apart. A key's worker takes its frames one at a time:
``begin`` on the loop (the baselines' claim, ``file_sync.push_begin``), the
disk step in a thread of the writer's own executor, ``end`` on the loop with
the frame's ack queued in the same step, so a scan meets the path marked
until its ack is on its way, and a report made after the push goes after
its ack.

The writer's threads are its own (four), so the scans and fingerprints on
the loop's default pool are never starved, and one device takes at most
two of them, so a slow disk never holds them all. A thread that does not
answer in ten minutes (a share that hangs) is given up: its baseline is put
back, its frame answers ``error``, and the key's later frames wait for it
no more. ``end`` runs on every exit of a step: a raise, a refusal, a cancel.

A frame the platform gave up on (``void``: a cancel, the link's end, a
thread given up) is asked right before its commit, in the same thread call:
a frame voided before then writes nothing. Order across keys is not kept.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import functools
import hashlib
import logging
import os
import re
import secrets
import stat
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from .. import background
from .._vendored import layout
from ..host import safe_fs
from . import file_sync, sync_mounts

logger = logging.getLogger("satellite")

#: The writer's own threads, and how many of them one device may hold.
THREADS = 4
PER_DEVICE = 2
#: A disk step that has not returned by then is given up.
HUNG_S = 600.0
#: How long a stop waits for a step's thread before it ends the worker.
STOP_S = 30.0

Key = tuple[str, str]


def key_of(root_real: str, rel: str) -> Key:
    """The queue a frame joins: its root by realpath and layout's fold of its
    path beneath that root, so two names one folding disk holds as one file
    never land at once."""
    return (root_real, layout.fold(rel))


class Dropped(Exception):
    """The frame was given up before its commit: nothing was written."""


class Outcome:
    """What one frame's disk step did. ``status`` is the ack's (``ok``,
    ``stale``, ``rejected``, ``error``, ``dropped``) with ``fields`` beside
    it; ``changed`` says the path now holds ``after`` (a hash, None for
    gone) and the baselines follow it, else they are put back; ``wrote``
    says something was written or removed at the name; ``moved_from`` is the
    name the file stood under before a rename by case."""

    __slots__ = ("status", "fields", "changed", "after", "wrote", "moved_from")

    def __init__(self, status: str, fields: dict | None = None, *, changed: bool = False,
                 after: str | None = None, wrote: bool = False, moved_from: str | None = None) -> None:
        self.status = status
        self.fields = dict(fields or {})
        self.changed = changed
        self.after = after
        self.wrote = wrote
        self.moved_from = moved_from

    @classmethod
    def failed(cls, exc: BaseException) -> Outcome:
        return cls("error", {"error": f"{type(exc).__name__}: {exc}"})

    def __repr__(self) -> str:
        return f"Outcome({self.status!r}, {self.fields!r}, changed={self.changed})"


DROPPED = "dropped"
STALE = "stale"


class Job:
    """One frame on its way through the writer.

    ``step`` runs in a writer thread and answers an ``Outcome`` (it raises
    ``Dropped`` when ``commit_gate`` finds the frame given up). ``targets``
    answers, on the loop at ``begin``, the session baselines the step's path
    is claimed in (``claims``: the step may change ``rel_path``'s file).
    ``answer`` queues the frame's ack on the link."""

    def __init__(self, key: Key, step: Callable[[Job], Outcome], *, device: int = 0,
                 rel_path: str = "", claims: bool = False,
                 targets: Callable[[], list[dict[str, str]]] | None = None,
                 answer: Callable[[Job, Outcome], Any] | None = None,
                 command_id: str = "", transfer: str = "", link: object = None) -> None:
        self.key = key
        self.step = step
        self.device = device
        self.rel_path = rel_path
        self.claims = claims
        self.targets = targets
        self.answer = answer
        self.command_id = command_id
        self.transfer = transfer
        self.link = link
        self.lock = threading.Lock()
        self.void = ""
        # A rename by case that happened before the step raised: end moves
        # the baseline's entry still.
        self.moved_from: str | None = None
        self.done: asyncio.Future | None = None
        self._waiter: asyncio.Future | None = None

    def give_up(self, why: str) -> None:
        """Void the frame (on the loop): its step writes nothing from its next
        ``commit_gate`` on, and a wait for a thread ends."""
        with self.lock:
            if not self.void:
                self.void = why
        if self._waiter is not None and not self._waiter.done():
            self._waiter.set_result(None)

    def commit_gate(self) -> None:
        """Right before the commit, in the step's thread: ``Dropped`` when the
        platform gave the frame up (a cancel, the link's end, the ten
        minutes)."""
        with self.lock:
            if self.void:
                raise Dropped(self.void)


class Writer:
    """The queues by key, their workers, the executor and its slots."""

    def __init__(self, *, threads: int = THREADS, per_device: int = PER_DEVICE,
                 executor: concurrent.futures.Executor | None = None) -> None:
        self._threads = threads
        self._per_device = per_device
        self._executor: concurrent.futures.Executor | None = executor
        self.queues: dict[Key, deque[Job]] = {}
        self.workers: dict[Key, asyncio.Task] = {}
        self.in_work: dict[Key, Job] = {}
        self._busy: dict[int, int] = {}
        self._slot_waiters: dict[int, list[asyncio.Future]] = {}

    # -- the queues --------------------------------------------------------

    def submit(self, job: Job) -> asyncio.Future:
        """Queue ``job`` behind its key's frames (on the loop, no await); a
        future of its ``Outcome``. The key's worker starts when it has none."""
        job.done = asyncio.get_running_loop().create_future()
        self.queues.setdefault(job.key, deque()).append(job)
        if job.key not in self.workers:
            self.workers[job.key] = background.spawn(
                self._work(job.key), name="pushed_files", owner="writer")
        return job.done

    def jobs(self) -> list[Job]:
        """Every frame queued or in work."""
        return [*self.in_work.values(), *(j for q in self.queues.values() for j in q)]

    def void(self, picks: Callable[[Job], bool], why: str) -> list[Job]:
        """Give up the frames ``picks`` names: one not begun is dropped, one
        in work writes nothing from its next look on. The ones voided."""
        hit = [job for job in self.jobs() if picks(job)]
        for job in hit:
            job.give_up(why)
        return hit

    async def _work(self, key: Key) -> None:
        try:
            while True:
                queue = self.queues.get(key)
                if not queue:
                    return
                job = queue.popleft()
                self.in_work[key] = job
                try:
                    await self._run(job)
                finally:
                    self.in_work.pop(key, None)
        except asyncio.CancelledError:
            # The program stops: the frames not begun get no answer.
            for job in self.queues.pop(key, ()):
                if job.done is not None and not job.done.done():
                    job.done.cancel()
            raise
        finally:
            self.workers.pop(key, None)
            if not self.queues.get(key):
                self.queues.pop(key, None)

    # -- one frame ---------------------------------------------------------

    async def _run(self, job: Job) -> None:
        if not await self._take_slot(job):
            self._settle(job, None, Outcome(DROPPED, {"error": job.void}))
            return
        claim = None
        outcome: Outcome | None = None
        cancelled = False
        try:
            if job.claims and job.targets is not None:
                claim = file_sync.push_begin(job.targets(), job.rel_path)
            fut = self._start(job)
            try:
                outcome = await asyncio.wait_for(asyncio.shield(fut), HUNG_S)
            except asyncio.TimeoutError:
                job.give_up("the disk did not answer for ten minutes")
                logger.warning("file push of %s given up: the disk did not answer for ten minutes",
                               job.rel_path or job.key[1])
                outcome = Outcome("error", {"error": "the disk did not answer for ten minutes"})
            except asyncio.CancelledError:
                # The program stops: the thread's call ends first, then end.
                cancelled = True
                outcome = await self._outlive(fut)
        except Exception as exc:  # noqa: BLE001  # a step's raise is its frame's error answer
            outcome = Outcome.failed(exc)
        finally:
            self._settle(job, claim, outcome)
            if outcome is not None and job.answer is not None and outcome.status != DROPPED:
                await job.answer(job, outcome)
        if cancelled:
            raise asyncio.CancelledError

    def _settle(self, job: Job, claim: file_sync.PushClaim | None, outcome: Outcome | None) -> None:
        """``end``: the baselines follow the outcome or are put back, and the
        frame's future is answered. On the loop, with no await."""
        if claim is not None:
            changed = outcome is not None and outcome.changed
            moved = outcome.moved_from if outcome is not None and outcome.moved_from else job.moved_from
            file_sync.push_end(claim, done=changed, after=outcome.after if changed else None,
                               moved_from=moved)
        if job.done is not None and not job.done.done():
            job.done.set_result(outcome or Outcome("error", {"error": "the step ended with no answer"}))

    async def _outlive(self, fut: asyncio.Future) -> Outcome | None:
        """The answer of a step whose worker is cancelled, awaited under a
        shield within ``STOP_S``; None when it does not come."""
        try:
            return await asyncio.wait_for(asyncio.shield(fut), STOP_S)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            return None
        except Exception as exc:  # noqa: BLE001  # a raise in the thread is the step's error
            return Outcome.failed(exc)

    # -- the threads -------------------------------------------------------

    def _pool(self) -> concurrent.futures.Executor:
        if self._executor is None:
            self._executor = concurrent.futures.ThreadPoolExecutor(
                max_workers=self._threads, thread_name_prefix="pushed-files")
        return self._executor

    def _start(self, job: Job) -> asyncio.Future:
        """The step in a writer thread; the device's slot is freed when the
        thread returns, whenever that is."""
        fut = asyncio.wrap_future(self._pool().submit(_call, job))
        fut.add_done_callback(lambda _f, device=job.device: self._free_slot(device))
        return fut

    async def _take_slot(self, job: Job) -> bool:
        """One of the device's slots for ``job``; False when it was given up
        while it waited."""
        loop = asyncio.get_running_loop()
        while self._busy.get(job.device, 0) >= self._per_device:
            if job.void:
                return False
            waiter = loop.create_future()
            self._slot_waiters.setdefault(job.device, []).append(waiter)
            job._waiter = waiter
            try:
                await waiter
            finally:
                job._waiter = None
                waiters = self._slot_waiters.get(job.device, [])
                if waiter in waiters:
                    waiters.remove(waiter)
        if job.void:
            return False
        self._busy[job.device] = self._busy.get(job.device, 0) + 1
        return True

    def _free_slot(self, device: int) -> None:
        self._busy[device] = max(0, self._busy.get(device, 0) - 1)
        for waiter in self._slot_waiters.pop(device, []):
            if not waiter.done():
                waiter.set_result(None)

    def close(self) -> None:
        """Let the executor's idle threads go (the program stops)."""
        if self._executor is not None:
            self._executor.shutdown(wait=False)
            self._executor = None


def _call(job: Job) -> Outcome:
    """A writer thread's call: nothing for a frame given up before it began."""
    if job.void:
        return Outcome(DROPPED, {"error": job.void})
    try:
        return job.step(job)
    except Dropped as gone:
        return Outcome(DROPPED, {"error": str(gone)})


# -- the rule ----------------------------------------------------------------

#: No ``hashes`` (a platform that sends no hashes): a copy written within this
#: window, by this machine's clock, is being written.
LIVE_WRITE_WINDOW_S = 5.0
#: A manifest's mtime is a float of seconds: a stat the platform got from one
#: is off by that rounding.
EXPECT_MTIME_SLACK_NS = 1_000


class Verdict:
    """What the rule says of the copy at a name: ``holds`` (the push may
    replace it, the delete remove it), else refused for ``reason``
    (``changed`` or ``live``), with the copy's ``hash`` when it was hashed."""

    __slots__ = ("holds", "hash", "reason")

    def __init__(self, holds: bool, hash_: str | None = None, reason: str = "changed") -> None:
        self.holds = holds
        self.hash = hash_
        self.reason = reason

    def __repr__(self) -> str:
        return f"Verdict({self.holds}, {self.hash!r}, {self.reason!r})"


def expectation_holds(st: os.stat_result | None, expect, own_hash: str | None, *,
                      hash_of: Callable[[os.stat_result], str], cap: int) -> Verdict:
    """Whether the copy whose look is ``st`` may be replaced or removed by a
    frame that expects ``expect`` and carries ``own_hash`` (a write's hash;
    None for a delete). No regular file at the name holds (a write lands, a
    delete removes nothing), and so does no expectation (a rolled-back
    platform's scrub). With ``hashes`` (an empty list: nothing known is
    there) the copy's hash decides: in the list or the push's own, it holds;
    else it is refused with that hash. A copy past the sync's limit cannot be
    one of them: refused unhashed. Without ``hashes``, a platform that sends
    no hashes: a stat within ``EXPECT_MTIME_SLACK_NS``, else no copy
    written in the last ``LIVE_WRITE_WINDOW_S``. ``hash_of`` reads the copy's
    hash (``file_sync.hash_for_gate``)."""
    if st is None or not stat.S_ISREG(st.st_mode) or expect is None:
        return Verdict(True)
    hashes = expect.get("hashes") if isinstance(expect, dict) else None
    if isinstance(hashes, list):
        if st.st_size > cap:
            return Verdict(False)
        found = hash_of(st)
        known = {h for h in hashes if isinstance(h, str)}
        return Verdict(found in known or (bool(own_hash) and found == own_hash), found)
    if isinstance(expect, dict):
        size, mtime_ns = expect.get("size"), expect.get("mtime_ns")
        if isinstance(size, int) and isinstance(mtime_ns, int):
            if st.st_size == size and abs(st.st_mtime_ns - mtime_ns) <= EXPECT_MTIME_SLACK_NS:
                return Verdict(True)
            return Verdict(False)
    age = time.time() - st.st_mtime
    if 0 <= age < LIVE_WRITE_WINDOW_S:
        return Verdict(False, reason="live")
    return Verdict(True)


def device_of(path: str) -> int:
    """The device a root lies on (0 when it cannot be read): the key of its
    share of the threads."""
    with contextlib.suppress(OSError):
        return os.stat(path).st_dev
    return 0


# -- the road of a frame ------------------------------------------------------

#: A push's ``transfer``: it becomes part of a file name.
TRANSFER = re.compile(r"[0-9a-f]{12}")
#: A transfer the worker has heard nothing of for this long is forgotten and
#: its staging file removed (its link dropped between two chunks).
TRANSFER_IDLE_S = 3600.0
#: The sweep takes the program's own staging files older than this.
STAGING_AGE_S = 86400.0
#: How many committed frames the writer keeps for a cancel that comes late.
LANDED_KEPT = 512
#: Why a frame is refused before it is queued (``rejected``'s ``reason``).
NAME, PATH, ACTION, TRANSFER_WORD, ENGINE_HOME = "name", "path", "action", "transfer", "engine_home"


class Refused(ValueError):
    """A frame refused before it is queued: ``reason`` is the ack's."""

    def __init__(self, reason: str, error: str) -> None:
        super().__init__(error)
        self.reason = reason
        self.error = error


def transfer_word_ok(word: object) -> bool:
    """A ``transfer`` the writer takes: exactly twelve lowercase hex."""
    return isinstance(word, str) and TRANSFER.fullmatch(word) is not None


class Place:
    """Where a frame writes: the folder it holds (``slug`` beneath the agents
    root reached strictly, or a host path's parent by its realpath, ``slug``
    empty) and the path beneath it. ``baseline`` is the sessions' key for the
    path, empty for a host path, which no session lists."""

    __slots__ = ("base", "slug", "rel", "root_real", "baseline", "host")

    def __init__(self, base: str, slug: str, rel: str, *, host: bool = False) -> None:
        self.base = base
        self.slug = slug
        self.rel = rel
        self.host = host
        self.root_real = os.path.realpath(os.path.join(base, slug) if slug else base)
        self.baseline = "" if host else rel

    @contextlib.contextmanager
    def held(self, *, make: bool = False) -> Iterator[safe_fs.Root]:
        """The place's root, held. ``make``: an agent's folder that is not
        there yet is made beneath the agents folder first (a write's)."""
        if make and self.slug:
            with contextlib.suppress(FileExistsError):
                safe_fs.mkdirs_beneath(self.base, self.slug)
        with safe_fs.open_root(self.base, self.slug) as root:
            yield root

    def make_parent(self) -> None:
        """A host path's folder when it is missing, as a host write makes it
        (the path was judged by the host policy)."""
        if self.host:
            os.makedirs(self.base, exist_ok=True)

    def path(self) -> Path:
        """The file's path as the walk and the hash cache name it."""
        return (Path(self.base) / self.slug / self.rel) if self.slug else Path(self.base) / self.rel


class _Refused(Exception):
    """The second look found a copy the rule refuses."""

    def __init__(self, st: os.stat_result, verdict: Verdict) -> None:
        super().__init__("changed before the commit")
        self.st = st
        self.verdict = verdict


class _Transfer:
    """A chunked push the worker is staging: its word, its staging file
    beneath the place's root, the running hash and offset of what came, the
    first chunk's look and expectation, and when it was last heard of."""

    __slots__ = ("word", "key", "place", "staging", "hasher", "offset", "next", "first", "expect", "seen")

    def __init__(self, word: str, key: Key, place: Place, first: os.stat_result | None, expect) -> None:
        self.word = word
        self.key = key
        self.place = place
        self.staging = staging_rel(place.rel, word)
        self.hasher = hashlib.sha256()
        self.offset = 0
        self.next = 0
        self.first = first
        self.expect = expect
        self.seen = time.monotonic()


def staging_rel(rel: str, word: str) -> str:
    """The hidden staging file of ``rel`` for the transfer ``word``, beside it."""
    parent, _, name = rel.rpartition("/")
    staged = safe_fs._temp_name(name, word)
    return f"{parent}/{staged}" if parent else staged


def _look(root, rel: str) -> os.stat_result | None:
    """The name's own status beneath the root; None when nothing stands there."""
    try:
        return safe_fs.lstat_beneath(root, rel)
    except (FileNotFoundError, NotADirectoryError):
        return None


def _same(a: os.stat_result | None, b: os.stat_result | None) -> bool:
    """The same copy at both looks: its kind, size, mtime, inode and change time."""
    if a is None or b is None:
        return a is b
    return ((a.st_mode, a.st_size, a.st_mtime_ns, a.st_ino, a.st_ctime_ns)
            == (b.st_mode, b.st_size, b.st_mtime_ns, b.st_ino, b.st_ctime_ns))


def _stale(st: os.stat_result, verdict: Verdict, *, name: str | None = None,
           moved_from: str | None = None) -> Outcome:
    fields: dict = {"reason": verdict.reason, "size": st.st_size, "mtime_ns": st.st_mtime_ns}
    if verdict.hash:
        fields["hash"] = verdict.hash
    if name is not None:
        fields["name"] = name
    return Outcome(STALE, fields, moved_from=moved_from)


def _other_spelling(root, rel: str) -> str | None:
    """The path the file found at ``rel`` is stored under when its folder
    holds it under another spelling of the last part (a folder that folds
    names, asked by its own device and inode: ``safe_fs.exact_name``),
    compared NFC; None when it is stored as ``rel`` names it. Asked only of a
    file the look found."""
    found = safe_fs.exact_name(root, rel)
    parent, _, name = rel.rpartition("/")
    if found is None or unicodedata.normalize("NFC", found) == unicodedata.normalize("NFC", name):
        return None
    return f"{parent}/{found}" if parent else found


def _committed(st: os.stat_result) -> dict:
    """The committed file's stat for the ack: what the platform expects at
    its next push of the path when its rule is a stat's."""
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def ack_of(job: Job, outcome: Outcome) -> dict:
    """The ``ack`` frame of a frame's outcome."""
    return {"type": "ack", "command_id": job.command_id, "status": outcome.status, "error": "",
            **outcome.fields}


class Pushes:
    """The program's writer of pushed files: each frame's road over a
    ``Writer``, the transfers it stages, the roots' shape locks.
    ``sessions_of(slug)`` answers the baselines of the agent's live sessions."""

    def __init__(self, agents_dir, *, sessions_of: Callable[[str], list[dict[str, str]]] | None = None,
                 writer: Writer | None = None) -> None:
        self.agents_dir = str(agents_dir)
        self.writer = writer if writer is not None else Writer()
        self.sessions_of = sessions_of or (lambda slug: [])
        self._transfers: dict[str, _Transfer] = {}
        self._minted: dict[Key, str] = {}
        self._lock = threading.Lock()
        self._shapes: dict[str, threading.Lock] = {}
        self._devices: dict[str, int] = {}
        self._idle_checked = time.monotonic()
        self._landed: OrderedDict[tuple[str, str], dict] = OrderedDict()

    # -- where -------------------------------------------------------------

    def agent_place(self, slug: str, rel: str) -> Place:
        return Place(self.agents_dir, slug, rel)

    @staticmethod
    def host_place(path: str) -> Place:
        """A host path's place: the realpath of its parent, and its name (a
        link at the name is replaced by the write, never followed)."""
        parent, name = os.path.split(os.path.normpath(path))
        return Place(os.path.realpath(parent), "", name, host=True)

    def _shape(self, root_real: str) -> threading.Lock:
        """The root's shape lock: held across making a write's parents and its
        staging file, and across a delete's pruning."""
        with self._lock:
            return self._shapes.setdefault(root_real, threading.Lock())

    def _device(self, place: Place) -> int:
        known = self._devices.get(place.root_real)
        if known is None:
            known = self._devices[place.root_real] = device_of(place.root_real)
        return known

    # -- the frames --------------------------------------------------------

    def submit(self, frame: dict, place: Place, *, answer: Callable[[Job, Outcome], Any] | None = None,
               link: object = None) -> asyncio.Future:
        """Queue one judged frame on its key (on the loop, before any await):
        a future of its ``Outcome``."""
        self._forget_idle()
        return self.writer.submit(self.job_for(frame, place, answer=answer, link=link))

    def job_for(self, frame: dict, place: Place, *, answer: Callable[[Job, Outcome], Any] | None = None,
                link: object = None) -> Job:
        """The job of one judged frame: its key, its road, its claim."""
        action = frame.get("action", "write")
        key = key_of(place.root_real, place.rel)
        word = frame.get("transfer") or ""
        claims = action in ("write", "delete")
        if action == "write":
            step = functools.partial(self._whole, frame, place)
        elif action == "write_chunk":
            index = int(frame.get("chunk_index", 0) or 0)
            if not word:
                # A platform that sends no word: one is minted at chunk 0 and
                # kept by the path's key (it sends one push of a path at a time).
                if index == 0:
                    word = self._minted[key] = secrets.token_hex(6)
                else:
                    word = self._minted.get(key, "")
            last = bool(frame.get("hash"))
            claims = last
            step = functools.partial(self._chunk, frame, place, key, word, index, last)
        elif action == "delete":
            step = functools.partial(self._delete, frame, place)
        elif action == "mkdir":
            step = functools.partial(self._mkdir, place)
        else:
            raise ValueError(f"unknown action: {action!r}")
        if not place.host and (action != "write_chunk" or index == 0):
            step = functools.partial(self._not_away, place, step)
        return Job(key, functools.partial(self._noted, step), device=self._device(place),
                   rel_path=place.baseline, claims=claims and not place.host,
                   targets=None if place.host else (lambda slug=place.slug: self.sessions_of(slug)),
                   answer=answer, command_id=str(frame.get("command_id") or ""), transfer=word, link=link)

    def _noted(self, step: Callable[[Job], Outcome], job: Job) -> Outcome:
        """The step, and what it wrote kept a while for a cancel that comes
        after it (``landed``)."""
        outcome = step(job)
        if outcome.wrote:
            with self._lock:
                for key in (("command", job.command_id), ("transfer", job.transfer)):
                    if key[1]:
                        self._landed[key] = dict(outcome.fields)
                        self._landed.move_to_end(key)
                while len(self._landed) > LANDED_KEPT:
                    self._landed.popitem(last=False)
        return outcome

    @staticmethod
    def _not_away(place: Place, step: Callable[[Job], Outcome], job: Job) -> Outcome:
        """The step of a frame in the agent tree, once the disk of each noted
        mount point above its path is asked again (``sync_mounts.away_now``),
        in the step's thread right before it makes, stages or removes
        anything: under a folder whose disk is away, ``rejected``
        ``unmounted`` and nothing written. A chunked push asks at chunk 0."""
        folder = sync_mounts.away_now(os.path.join(place.base, place.slug), place.rel)
        if folder is not None:
            logger.info("file push of %s refused: %s is on a disk that is not connected", place.rel,
                        folder or "the agent's folder")
            return Outcome("rejected", {"reason": sync_mounts.UNMOUNTED, "error": sync_mounts.FILE_AWAY})
        return step(job)

    def landed(self, *, transfer: str = "", command_id: str = "") -> dict | None:
        """The ack fields of a push or delete the writer committed lately,
        named by its ``transfer`` or ``command_id``; None when none is known."""
        with self._lock:
            for key in (("command", command_id), ("transfer", transfer)):
                if key[1] and key in self._landed:
                    return dict(self._landed[key])
        return None

    # -- what the platform gave up ------------------------------------------

    def cancel(self, *, transfer: str = "", command_id: str = "") -> list[asyncio.Future]:
        """The platform gave up on a push (by ``transfer``) or a delete (by
        ``command_id``) with the link up: its frames not begun are dropped,
        the one in work writes nothing from its commit's look on, and a
        transfer between two chunks loses its staging file. The futures of
        the frames voided."""
        def picks(job: Job) -> bool:
            return bool((transfer and job.transfer == transfer)
                        or (command_id and job.command_id == command_id))

        hit = self.writer.void(picks, "the platform gave the push up")
        with self._lock:
            tr = self._transfers.get(transfer) if transfer else None
        if tr is not None:
            self.forget_transfer(tr)
        return [job.done for job in hit if job.done is not None]

    def drop_link(self) -> int:
        """The link ended: every frame that came on it is given up (the
        platform failed them), the one in work at its commit's look. Its
        transfers wait for the next push's first chunk or their hour. The
        number given up."""
        return len(self.writer.void(lambda job: job.link is not None, "the link to the platform ended"))

    # -- the steps (a writer thread) ----------------------------------------

    def _rule(self, root, place: Place, st: os.stat_result | None, expect, own: str | None,
              cap: int) -> Verdict:
        return expectation_holds(
            st, expect, own, cap=cap,
            hash_of=lambda look: file_sync.hash_for_gate(root, place.rel, place.path(), look, cap))

    def _second_look(self, job: Job, root, place: Place, first: os.stat_result | None, expect,
                     own: str | None, cap: int) -> Callable[[os.stat_result | None], None]:
        """``before_commit``: the name as the first look saw it, else the rule
        again; then whether the frame was given up."""
        def look(now: os.stat_result | None) -> None:
            if not _same(first, now):
                verdict = self._rule(root, place, now, expect, own, cap)
                if not verdict.holds and now is not None:
                    raise _Refused(now, verdict)
            job.commit_gate()
        return look

    def _beside_host_name(self, root, place: Place) -> None:
        """Beside a host path only the name's own staging files are swept."""
        if place.host:
            with contextlib.suppress(OSError):
                safe_fs.sweep_temps_beneath(root, place.rel, older_than_s=STAGING_AGE_S)

    def _whole(self, frame: dict, place: Place, job: Job) -> Outcome:
        if "content_b64" not in frame:
            # "" is a real zero-byte write; no key at all is no write.
            raise ValueError(f"a write frame with no content: {place.rel}")
        data = base64.b64decode(frame.get("content_b64") or "")
        cap = file_sync.max_file_size()
        if len(data) > cap:
            raise ValueError(f"pushed file exceeds MAX_FILE_SIZE ({len(data)} > {cap}): {place.rel}")
        own = "sha256:" + hashlib.sha256(data).hexdigest()
        sent = frame.get("hash") or ""
        if sent and sent != own:
            raise ValueError(f"hash mismatch on write: got {own} expected {sent}: {place.rel}")
        expect = frame.get("expect")
        place.make_parent()
        wrote: list[os.stat_result] = []
        with place.held(make=True) as root:
            first = _look(root, place.rel)
            other = _other_spelling(root, place.rel) if first is not None and stat.S_ISREG(first.st_mode) else None
            verdict = self._rule(root, place, first, expect, own, cap)
            if not verdict.holds and first is not None:
                return _stale(first, verdict, name=other)
            if other is not None:
                # This file under an older spelling: the stored name takes the
                # frame's first, and the write replaces it second.
                safe_fs.rename_beneath(root, other, place.rel, replace=True)
                first = _look(root, place.rel)
            self._beside_host_name(root, place)
            try:
                safe_fs.atomic_write_beneath(
                    root, place.rel, data, mkdirs=True, word=frame.get("transfer") or None,
                    before_commit=self._second_look(job, root, place, first, expect, own, cap),
                    wrote=wrote.append, shape_lock=self._shape(place.root_real))
            except _Refused as no:
                return _stale(no.st, no.verdict, moved_from=other)
            except BaseException:
                if other is not None:
                    job.moved_from = other
                raise
        file_sync.prime_hash_cache(place.path(), own, wrote[0])
        return Outcome("ok", _committed(wrote[0]), changed=True, after=own, wrote=True, moved_from=other)

    def _chunk(self, frame: dict, place: Place, key: Key, word: str, index: int, last: bool,
               job: Job) -> Outcome:
        cap = file_sync.max_file_size()
        data = base64.b64decode(frame.get("content_b64") or "")
        sent = frame.get("hash") or ""
        if index == 0:
            place.make_parent()
        with place.held(make=index == 0) as root:
            if index == 0:
                first = _look(root, place.rel)
                expect = frame.get("expect")
                other = _other_spelling(root, place.rel) if first is not None and stat.S_ISREG(first.st_mode) else None
                verdict = self._rule(root, place, first, expect, sent or None, cap)
                if not verdict.holds and first is not None:
                    return _stale(first, verdict, name=other)
                # A push stopped or cut and sent again from its start leaves
                # no second staging file.
                self._drop_key(root, key, keep=word)
                self._beside_host_name(root, place)
                tr = _Transfer(word, key, place, first, expect)
                with self._shape(place.root_real):
                    fd = safe_fs.open_append_beneath(root, tr.staging, exclusive=True, mkdirs=True)
                with self._lock:
                    self._transfers[word] = tr
            else:
                with self._lock:
                    tr = self._transfers.get(word)
                if tr is None or tr.key != key:
                    raise ValueError(f"no transfer in progress: {place.rel}")
                if index != tr.next:
                    self._drop(root, tr)
                    raise ValueError(f"chunk {index} of {place.rel} came where {tr.next} was due")
                fd = safe_fs.open_append_beneath(root, tr.staging, mkdirs=False, create=False)
                held = os.fstat(fd)
                if not stat.S_ISREG(held.st_mode) or held.st_nlink != 1 or held.st_size != tr.offset:
                    os.close(fd)
                    self._drop(root, tr)
                    raise ValueError(f"the staging file of {place.rel} is not what this push wrote")
            try:
                with os.fdopen(fd, "ab") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                    wrote = os.fstat(fh.fileno())
            except BaseException:
                self._drop(root, tr)
                raise
            tr.hasher.update(data)
            tr.offset += len(data)
            tr.next = index + 1
            tr.seen = time.monotonic()
            if tr.offset > cap:
                self._drop(root, tr)
                raise ValueError(f"pushed file exceeds MAX_FILE_SIZE: {place.rel}")
            if not last:
                return Outcome("ok")
            got = "sha256:" + tr.hasher.hexdigest()
            if got != sent:
                self._drop(root, tr)
                raise ValueError(f"chunked hash mismatch: got {got} expected {sent}: {place.rel}")
            moved = None
            try:
                now = _look(root, place.rel)
                if now is not None and stat.S_ISREG(now.st_mode):
                    moved = _other_spelling(root, place.rel)
                if moved is not None:
                    # Judged at chunk 0 and again at the commit's look: the
                    # stored name takes the frame's first.
                    safe_fs.rename_beneath(root, moved, place.rel, replace=True)
                safe_fs.commit_partial(
                    root, tr.staging, place.rel,
                    before_commit=self._second_look(job, root, place, tr.first, tr.expect, sent, cap))
            except _Refused as no:
                self._drop(root, tr)
                return _stale(no.st, no.verdict, moved_from=moved)
            except BaseException:
                self._drop(root, tr)
                if moved is not None:
                    job.moved_from = moved
                raise
            self._forget(tr)
        file_sync.prime_hash_cache(place.path(), sent, wrote)
        return Outcome("ok", _committed(wrote), changed=True, after=sent, wrote=True, moved_from=moved)

    def _delete(self, frame: dict, place: Place, job: Job) -> Outcome:
        """One thread call: the look, the rule (a hash, through the cache),
        the look again, then the unlink and the parents pruned under the
        shape lock. A copy whose status moved between the two looks is not
        what was hashed: refused. ``removed`` says whether a file went: no
        regular file at the name (none, a folder, a link) removes nothing. A
        file the folder stores under another spelling of the name is judged
        by content, as a write's is. Expected, it goes, and so does its
        baseline entry. Else the answer is ``stale`` with its ``name``.
        Without ``hashes`` it is not this file, and it stays."""
        cap = file_sync.max_file_size()
        expect = frame.get("expect")
        with place.held() as root:
            first = _look(root, place.rel)
            if first is None or not stat.S_ISREG(first.st_mode):
                return Outcome("ok", {"removed": False}, changed=True)
            other = _other_spelling(root, place.rel)
            if other is not None and not (isinstance(expect, dict) and isinstance(expect.get("hashes"), list)):
                return Outcome("ok", {"removed": False}, changed=True)
            verdict = self._rule(root, place, first, expect, None, cap)
            if not verdict.holds:
                return _stale(first, verdict, name=other)
            again = _look(root, place.rel)
            if again is None or not stat.S_ISREG(again.st_mode):
                return Outcome("ok", {"removed": False}, changed=True)
            if not _same(first, again):
                return _stale(again, Verdict(False), name=other)
            job.commit_gate()
            removed = safe_fs.unlink_beneath(root, place.rel, missing_ok=True)
            if not place.host:
                with self._shape(place.root_real):
                    file_sync._prune_empty_parents_beneath(root, place.rel)
        return Outcome("ok", {"removed": removed}, changed=True, wrote=removed,
                       moved_from=other if removed else None)

    def _mkdir(self, place: Place, job: Job) -> Outcome:
        with place.held(make=True) as root, self._shape(place.root_real):
            safe_fs.mkdirs_beneath(root, place.rel)
        return Outcome("ok")

    # -- the transfers ------------------------------------------------------

    def _forget(self, tr: _Transfer) -> None:
        with self._lock:
            if self._transfers.get(tr.word) is tr:
                del self._transfers[tr.word]
            if self._minted.get(tr.key) == tr.word:
                del self._minted[tr.key]

    def _drop(self, root, tr: _Transfer) -> None:
        """A refused, failed or cut transfer: its own staging file goes."""
        self._forget(tr)
        with contextlib.suppress(OSError):
            safe_fs.unlink_beneath(root, tr.staging, missing_ok=True)

    def _drop_key(self, root, key: Key, *, keep: str) -> None:
        """The key's other transfers the worker knows, and their staging files."""
        with self._lock:
            others = [tr for tr in self._transfers.values() if tr.key == key and tr.word != keep]
        for tr in others:
            self._drop(root, tr)
        with self._lock:
            stale = self._transfers.get(keep)
        if stale is not None:
            self._drop(root, stale)

    def _forget_idle(self) -> None:
        """At most once a minute, on the loop: a transfer idle past
        ``TRANSFER_IDLE_S`` is dropped by a step on its own key."""
        now = time.monotonic()
        if now - self._idle_checked < 60.0:
            return
        self._idle_checked = now
        with self._lock:
            idle = [tr for tr in self._transfers.values() if now - tr.seen >= TRANSFER_IDLE_S]
        for tr in idle:
            self.forget_transfer(tr)

    def forget_transfer(self, tr: _Transfer) -> asyncio.Future:
        """Drop ``tr`` and its staging file, in a step of its key's queue."""
        def step(job: Job, tr: _Transfer = tr) -> Outcome:
            with tr.place.held() as root:
                self._drop(root, tr)
            return Outcome(DROPPED)
        return self.writer.submit(Job(tr.key, step, device=self._device(tr.place), transfer=tr.word))

    def transfers(self) -> list[_Transfer]:
        with self._lock:
            return list(self._transfers.values())


def sweep_staging(agents_dir, *, older_than_s: float = STAGING_AGE_S) -> int:
    """The program's own staging files (``.<name>.<12 hex>.partial``) older
    than ``older_than_s``, beneath each agent folder, in the folders the walk
    lists alone (a push writes nowhere else). The number removed."""
    removed = 0
    try:
        listed = safe_fs.list_beneath(os.path.abspath(agents_dir), max_entries=100_000)
    except OSError:
        return 0
    for name in listed.dirs:
        if name.startswith("."):
            continue
        agent_dir = Path(agents_dir) / name
        with file_sync._held(agent_dir) as root:
            if root is None:
                continue
            for _folder, rel, files in file_sync.walked_folders(agent_dir, root):
                if not any(safe_fs._TEMP_SHAPE.fullmatch(f) for f in files):
                    continue
                with contextlib.suppress(OSError):
                    removed += safe_fs.sweep_temps_in(root, "" if rel == "." else rel,
                                                      older_than_s=older_than_s)
    return removed


async def sweep_daily(agents_dir) -> None:
    """``sweep_staging`` once a day, for as long as the program runs."""
    while True:
        await asyncio.sleep(STAGING_AGE_S)
        try:
            swept = await asyncio.to_thread(sweep_staging, agents_dir)
        except Exception:  # noqa: BLE001  # a sweep that fails waits for the next day
            logger.warning("the daily sweep of push staging files failed", exc_info=True)
            continue
        if swept:
            logger.info("file pushes: %d day-old staging file(s) swept", swept)

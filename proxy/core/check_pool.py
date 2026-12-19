"""The one door to the command check for the server's own callers, and the
reader processes behind it.

``await read(session_id, call)`` answers a call of ``auth/check_call.py``.
The reading never runs here: the pool hands the call to a reader process
(``auth/check_worker.py``) and this module awaits its answer. With no pool
started every call that needs a reading is refused (``no_worker``), so
nothing is ever read on the event loop for want of a reader.

A call whose answer the check gives before it reads a value of it
(``check_call.needs_reading``) is asked of the check where it stands, and
the check's own answer is taken.

Every answer leaves sealed (``check_call.sealed``): one of a failed reading
is closed in every field, so no caller can read it as an allow.

The pool's rules:

1.  One reading in flight a session. A session's next call waits for its own
    first, and at most ``check_call.SESSION_WAITING_MAX`` of its calls wait:
    the next is refused at once (``busy``).
2.  A fair queue for a free reader: the session whose readings took the
    least processor time in the last ``check_call.FAIR_WINDOW_S`` seconds
    goes first, then the one that waited longest. No session holds two
    readers.
3.  A call waits for a reader for ``check_call.queue_limit_s`` at most, by
    the clock, from its arrival. Past it the call is refused (``busy``).
4.  Past the outer bound (``check_call.OUTER_BOUND_LIMITS`` limits by the
    clock, from the moment the frame is handed over, its write included) the
    pool ends the reader, and the call is refused (``late``).
5.  Every frame carries a call id the pool makes, and the answer repeats it.
    An answer with another id is a refusal, and its reader is ended.
6.  A reader is free only when the answer to its last frame was read, or
    when it was ended. Nothing else frees it.
7.  A caller that goes away does not end its reading. The reading belongs to
    the pool until the reader answers or the outer bound ends it: until then
    the session's slot stays taken and the reader stays busy.
8.  A reader that holds over ``check_call.MEMORY_KEPT_FACTOR`` times its
    memory at the start, after a reading, is replaced.
9.  The pool ends a reader with SIGKILL. It answers the refusal and starts
    the successor without waiting for the ended reader's exit. At most
    ``check_call.ENDED_NOT_GONE_FACTOR`` times the readers' count may be
    ended and not yet gone: past that no successor starts.
10. A reader that ended by itself is a refusal of the call it held
    (``worker_ended``), and its log line names the signal or the exit code.
11. With no reader alive, every call that needs a reading is refused at
    once (``no_worker``). A call waits for a reader that is starting only
    in that start's first seconds: a successor is ready in about one.
12. After ``check_call.NO_WORKER_NOTICE_S`` with no reader, the admins are
    told, once until a reader lived again.
13. A session's allowance: its readings may take
    ``check_call.ALLOWANCE_LIMITS`` limits of processor time in any
    ``check_call.ALLOWANCE_WINDOW_LIMITS`` limits by the clock. Then every
    call of it that needs a reading is refused (``paused``) for
    ``check_call.ALLOWANCE_PAUSE_LIMITS`` limits, and it starts again with a
    whole allowance. A reading at the limit, and one that ended its reader,
    count a whole limit. The times of a session's last three stopped
    readings are kept, and nothing is decided on them.

A log line of the pool names the session, the agent, the person, the
call's kind (its question, its tool's role and payload: never the tool's
name, which is the session's own text), the failure and how long the text
was: never the text, and no hash of it.

The pool's records are its own loop's alone. A call asked from another loop
(the Direct layer's programs run on one of their own thread) is handed to
the pool's loop and awaited from the caller's.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import datetime
import itertools
import json
import logging
import os
import signal
import sys
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any, Protocol

import config
from auth import check_call, check_worker
from auth.check_call import Answer, Call
from core import background, host_os
from core.events import tool_roles

logger = logging.getLogger("otodock.check")

Reader = Callable[[str, Call], Awaitable[Answer]]

OWNER = "check"
#: A start that failed is tried again after this long, doubled at each
#: failure in a row up to the bound: a reader that cannot start is not
#: started in a loop.
_RETRY_FIRST_S = 0.5
_RETRY_BOUND_S = 30.0
#: A start this young is one a call may wait for (rule 11).
_YOUNG_START_S = 5.0
#: The planned stop waits this long for the readers it ended to be gone.
_STOP_WAIT_S = 2.0
#: The sessions' records are swept of the idle ones past this many.
_SESSIONS_SWEPT_PAST = 256
#: A session with all its waiting places taken is said in the log this often.
_FULL_SAID_EVERY_S = 60.0
#: A session's readings are kept as one sum for each stretch this long.
_SPENT_STEP_S = 1.0
#: A caller on another loop waits this long past the pool's own bounds.
_OTHER_LOOP_GRACE_S = 5.0
#: The platform setting that keeps which time with no reader the admins
#: were told of, and what they read.
_TOLD_MARK = "check_no_reader_told"
NOTICE_TITLE = "OtoDock cannot check tool calls"
NOTICE_LINE = ("OtoDock could not start the part that checks tool calls, so every tool call that needs a check is "
               "refused. Restart OtoDock, and read its log if this happens again.")

_reader: Reader | None = None
_pool: Pool | None = None


class Process(Protocol):
    """What the pool needs of a reader's process: asyncio's own."""

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def stdin(self) -> Any: ...

    @property
    def stdout(self) -> Any: ...

    def kill(self) -> None: ...

    async def wait(self) -> int: ...


Launch = Callable[[], Awaitable[Process]]


def install_reader(reader: Reader | None) -> Reader | None:
    """Make ``reader`` the one that answers ``read``; the reader it replaced
    is returned. The pool installs its own at the server's start."""
    global _reader
    previous, _reader = _reader, reader
    return previous


async def read(session_id: str, call: Call) -> Answer:
    """The check's answer to ``call`` for ``session_id``. It never raises
    for a reading that failed: the answer's ``failure`` says so, and such an
    answer refuses in every field."""
    if call.question == check_call.ACCESS and not check_call.needs_reading(call.tool_name, call.tool_input):
        return check_call.sealed(call, check_call.read_or_refuse(call))
    reader = _reader
    if reader is None:
        return check_call.closed(call, check_call.NO_WORKER)
    try:
        answer = await reader(session_id, call)
    except Exception:  # every failure of a reading is a refusal
        logger.exception("check: a reader failed outside its own answer (session=%s, question=%s)",
                         session_id, call.question)
        return check_call.closed(call, check_call.RAISED)
    return check_call.sealed(call, answer)


async def start(*, workers: int, limit_s: float) -> bool:
    """Start the server's pool and make it the one that answers ``read``.
    Whether a reader was ready within ``check_call.START_WAIT_S``: without
    one the server serves all the same, and every call that needs a reading
    is refused until a reader lives."""
    global _pool
    if _pool is not None:
        raise RuntimeError("the check's pool is started once")
    _pool = Pool(workers=workers, limit_s=limit_s)
    install_reader(_pool.read)
    return await _pool.start()


async def stop() -> None:
    """End the server's pool: its readers go, and every call from here on is
    refused (``no_worker``)."""
    global _pool
    pool, _pool = _pool, None
    if pool is None:
        return
    install_reader(None)
    await pool.stop()


def forget_session(session_id: str) -> None:
    """Drop what the pool keeps for a session that ended."""
    if _pool is not None:
        _pool.forget(session_id)


def stats() -> dict[str, float | int]:
    """The ``check`` block of the admin's health answer."""
    return _pool.stats() if _pool is not None else {"workers": 0}


# --- The pool -----------------------------------------------------------------

class _Job:
    """One call that waits for a reader, or that a reader holds."""

    __slots__ = ("arrived", "call", "expiry", "future", "handed", "session_id")

    def __init__(self, session_id: str, call: Call, arrived: float, future: asyncio.Future[Answer]) -> None:
        self.session_id, self.call, self.arrived, self.future = session_id, call, arrived, future
        self.expiry: asyncio.TimerHandle | None = None
        self.handed = False


class _Session:
    """A session's slot: its calls that wait, whether a reader holds one,
    and what its readings took: one entry a second, the clock time of the
    entry's first reading and the processor seconds of all of them. The
    record then grows with the time it keeps and never with the session's
    rate: the loop sums it for every call."""

    __slots__ = ("counted_from", "full_said", "in_flight", "paused_until", "spent", "stopped_at", "waiting")

    def __init__(self) -> None:
        self.waiting: collections.deque[_Job] = collections.deque()
        self.in_flight = False
        self.spent: collections.deque[list[float]] = collections.deque()
        self.full_said = float("-inf")
        # The allowance: until when the session is paused, and from when its
        # readings count again.
        self.paused_until = float("-inf")
        self.counted_from = float("-inf")
        # The clock times of its last three stopped readings: kept, and
        # nothing is decided on them.
        self.stopped_at: collections.deque[float] = collections.deque(maxlen=3)

    def spent_since(self, since: float) -> float:
        return sum(cpu for when, cpu in self.spent if when >= since)

    def charge(self, now: float, cpu_s: float, kept_s: float) -> None:
        """Count a reading that ended now, and drop what is older than
        ``kept_s``. A pause closes the entry before it: what was spent
        before a pause is never counted after it."""
        last = self.spent[-1] if self.spent else None
        if last is not None and now - last[0] < _SPENT_STEP_S and last[0] >= self.counted_from:
            last[1] += cpu_s
        else:
            self.spent.append([now, cpu_s])
        while self.spent[0][0] < now - kept_s:
            self.spent.popleft()

    @property
    def idle(self) -> bool:
        return not self.in_flight and not self.waiting


class _Worker:
    """One ready reader process."""

    __slots__ = ("free", "jobs", "process", "rss_kb", "serving", "start_rss_kb")

    def __init__(self, process: Process, start_rss_kb: int) -> None:
        self.process, self.start_rss_kb = process, start_rss_kb
        # Its memory after its last reading, as its answer said it.
        self.rss_kb = start_rss_kb
        self.jobs: asyncio.Queue[_Job] = asyncio.Queue(maxsize=1)
        self.free = True
        self.serving: asyncio.Task[Any] | None = None


def reader_environment(*, out_of_reach: bool) -> dict[str, str]:
    """A reader's environment: the server's, or, where the server took itself
    out of reach of ``/proc`` (``startup.not_dumpable``), the server's less
    every value config.env holds as it stands there, with the mark that has
    the reader take itself out of reach as it starts. A reader reads
    config.env itself and a setting is the environment's before the file's,
    so each setting it reads is its server's. The settings read from the
    environment alone (``config.ENVIRONMENT_ONLY``, the folders) are
    handed as the server resolved them, whatever the file holds."""
    env = dict(os.environ)
    if out_of_reach:
        held = config._file_cfg
        env = {key: value for key, value in env.items() if held.get(key) != value}
        env.update((key, str(value)) for key, value in config.ENVIRONMENT_ONLY)
        env[check_call.OUT_OF_REACH_ENV] = "1"
    return env


async def launch_reader(**more: str) -> Process:
    """A reader as the server's own child: the server's interpreter, folder,
    module path and environment (``reader_environment``), with the reader's
    mark. Its error stream is the server's own. ``more`` is added to its
    environment (a suite's readers get their folders so)."""
    env = {**reader_environment(out_of_reach=host_os.out_of_reach()), check_call.WORKER_ENV: "1",
           "PYTHONPATH": os.pathsep.join(path for path in sys.path if path), **more}
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "auth.check_worker", cwd=str(config.BASE_DIR), env=env,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)


async def _frame_from(stream: asyncio.StreamReader) -> bytes:
    """One frame's body. A stream that ends raises
    ``asyncio.IncompleteReadError``, a frame past the longest one
    ``ValueError``."""
    (size,) = check_worker.HEAD.unpack(await stream.readexactly(check_worker.HEAD.size))
    if size > check_worker.frame_max_bytes():
        raise ValueError("a frame past the longest one")
    return await stream.readexactly(size)


def _chars(call: Call) -> int:
    """How long the text is that the check reads for ``call``: the only
    thing of that text a log line says."""
    if call.question == check_call.GIT_READ:
        return len(call.command)
    if call.question != check_call.ACCESS:
        return sum(len(text) for text in (item.get("text") for item in call.items) if isinstance(text, str))
    if not isinstance(call.tool_input, dict):
        return 0
    if tool_roles.role_of(call.tool_name):
        return len(tool_roles.payload_value(call.tool_name, call.tool_input))
    # A tool the vocabulary does not hold: the check reads every value of it.
    return sum(len(value) for value in call.tool_input.values() if isinstance(value, str))


def _about(job: _Job) -> str:
    """Whose call it is and what kind, for a log line: the call by its
    kind alone (``check_call.kind_of``), never its tool's name."""
    call = job.call
    return (f"session={job.session_id}, agent={call.context.agent}, person={call.context.username}, "
            f"{check_call.kind_of(call)}, chars={_chars(call)}")


def _how_ended(process: Process) -> str:
    """How a reader's process ended, for the log: its signal or exit code."""
    code = process.returncode
    if code is None:
        return "still running"
    if code < 0:
        with contextlib.suppress(ValueError):
            return f"signal {signal.Signals(-code).name}"
        return f"signal {-code}"
    return f"exit code {code}"


class Pool:
    """The reader processes and the queue in front of them. One event loop's
    own, the one that called ``start``: ``read`` alone may be awaited on
    another loop, and hands its call to that one."""

    def __init__(self, *, workers: int, limit_s: float, launch: Launch = launch_reader,
                 folders: list[str] | None = None) -> None:
        self._size, self._limit_s, self._launch = workers, limit_s, launch
        # How long a reading's time is kept: the longest window that counts it.
        self._kept_s = max(check_call.FAIR_WINDOW_S, check_call.ALLOWANCE_WINDOW_LIMITS * limit_s)
        self._folders = folders
        self._workers: list[_Worker] = []
        self._starting = 0
        self._young = 0
        self._failed_starts = 0
        self._retry: asyncio.TimerHandle | None = None
        self._ended_not_gone = 0
        self._sessions: dict[str, _Session] = {}
        self._ids = itertools.count(1)
        self._stopping = False
        self._first_ready = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        # Since when no reader lives, by the loop's clock and by the day's:
        # None while one does.
        self._none_since: tuple[float, str] | None = None
        self._notice: asyncio.TimerHandle | None = None
        self._refusing = False
        self._counts: collections.Counter[str] = collections.Counter()
        self._dearest_s = 0.0
        self._longest_wait_s = 0.0
        self._tasks: set[asyncio.Task[Any]] = set()

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task[Any]:
        """A job of the pool's own, through the platform's starter. None of
        them ends by itself in time for a stop: each is cancelled there."""
        task = background.spawn(coro, name=name, owner=OWNER, at_stop=background.CANCEL)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # --- The start and the stop ---

    async def start(self, wait_s: float = check_call.START_WAIT_S) -> bool:
        """Start the readers and wait for a first one, ``wait_s`` at most.
        A start that cannot begin at all is said, counts as no reader from
        now (so the admins are told) and answers false."""
        self._loop = asyncio.get_running_loop()
        try:
            if self._folders is None:
                self._folders = check_worker.folders()
            self._fill()
        except Exception:
            logger.exception("check: the readers could not be started: every call that needs a reading is refused")
            self._no_reader()
            return False
        try:
            async with asyncio.timeout(wait_s):
                await self._first_ready.wait()
        except TimeoutError:
            logger.error("check: no reader was ready after %.0f s: every call that needs a reading is "
                         "refused until one is", wait_s)
            self._no_reader()
            return False
        return True

    async def stop(self) -> None:
        """End every reader and refuse every call that waits. The readers
        hold nothing to finish: each is ended at once."""
        self._stopping = True
        for timer in (self._retry, self._notice):
            if timer is not None:
                timer.cancel()
        self._refuse_waiting(check_call.NO_WORKER)
        # Each job ends its own reader as it is cancelled, and the jobs that
        # wait for those readers to be gone start meanwhile: two rounds.
        for _round in range(2):
            tasks = list(self._tasks)
            if not tasks:
                break
            for task in tasks:
                if _round == 0 or task.get_name().startswith(f"{OWNER}:start") \
                        or task.get_name().startswith(f"{OWNER}:reader-"):
                    task.cancel()
            await asyncio.wait(tasks, timeout=_STOP_WAIT_S)
        for task in list(self._tasks):
            task.cancel()

    def _fill(self) -> None:
        """Start a reader for each one that lacks. None while too many ended
        ones are not yet gone (rule 9)."""
        self._retry = None
        if self._stopping:
            return
        while len(self._workers) + self._starting < self._size:
            if self._ended_not_gone >= check_call.ENDED_NOT_GONE_FACTOR * self._size:
                logger.error("check: %d ended readers are not gone yet: no reader starts until one is",
                             self._ended_not_gone)
                break
            self._starting += 1
            self._young += 1
            self._spawn(self._bring_up(), "start")
        self._settle()

    async def _bring_up(self) -> None:
        """Start one reader and take it in when it says it is ready, with
        the server's own folders. A start that fails is tried again later."""
        process: Process | None = None
        ready: dict[str, Any] | None = None
        young = [True]

        def aged() -> None:
            young[0] = False
            self._young -= 1
            self._settle()

        timer = asyncio.get_running_loop().call_later(_YOUNG_START_S, aged)
        try:
            process = await self._launch()
            async with asyncio.timeout(check_call.START_WAIT_S):
                said = json.loads(await _frame_from(process.stdout))
            fault = self._ready_fault(said)
            if fault:
                logger.error("check: a reader was not taken in: %s", fault)
            else:
                ready = said
        except (OSError, ValueError, TimeoutError, asyncio.IncompleteReadError) as exc:
            logger.error("check: a reader did not start (%s, %s)", type(exc).__name__,
                         _how_ended(process) if process is not None else "no process")
        finally:
            self._starting -= 1
            timer.cancel()
            if young[0]:
                self._young -= 1
            if ready is None and process is not None:
                self._end(process)
        if ready is None:
            self._failed_starts += 1
            self._counts["failed_starts"] += 1
            if not self._stopping and self._retry is None:
                delay = min(_RETRY_BOUND_S, _RETRY_FIRST_S * 2 ** (self._failed_starts - 1))
                self._retry = asyncio.get_running_loop().call_later(delay, self._fill)
            self._settle()
            return
        assert process is not None
        self._failed_starts = 0
        if not ready["warm"]:
            logger.error("check: reader %d failed a branch of its warm-up: its calls of that branch are refused",
                         process.pid)
        worker = _Worker(process, ready["rss_kb"])
        self._workers.append(worker)
        worker.serving = self._spawn(self._serve(worker), f"reader-{process.pid}")
        self._spawn(self._watch(worker), f"watch-{process.pid}")
        self._first_ready.set()
        self._a_reader_lives()
        self._dispatch()

    async def _watch(self, worker: _Worker) -> None:
        """A reader that ends by itself while it holds no call is replaced
        before a call is handed to it. One that ends with a call in hand is
        its exchange's to answer (rule 10)."""
        await worker.process.wait()
        if worker in self._workers and worker.free and worker.serving is not None:
            self._counts["ended_by_itself"] += 1
            logger.error("check: reader %d ended by itself (%s)", worker.process.pid, _how_ended(worker.process))
            worker.free = False
            worker.serving.cancel()

    def _ready_fault(self, said: object) -> str:
        """Why a reader's first frame is not one to take it in on, or ``""``."""
        if not isinstance(said, dict) or said.get("ready") is not True:
            return "its first frame does not say ready"
        if not isinstance(said.get("warm"), bool) or isinstance(said.get("rss_kb"), bool) \
                or not isinstance(said.get("rss_kb"), int):
            return "its first frame is not whole"
        if said.get("folders") != self._folders:
            return "its folders are not the server's"
        return ""

    def _end(self, process: Process) -> None:
        """End a reader's process at once, and count it until it is gone."""
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        self._ended_not_gone += 1
        self._spawn(self._gone(process), f"gone-{process.pid}")

    async def _gone(self, process: Process) -> None:
        try:
            await process.wait()
        finally:
            self._ended_not_gone -= 1
        if not self._stopping and self._retry is None:
            self._fill()

    def _settle(self) -> None:
        """With no reader alive and no young start, no call waits: each is
        refused (rule 11)."""
        if not self._workers and not self._young:
            if not self._refusing and not self._stopping:
                self._refusing = True
                logger.error("check: no reader lives: every call that needs a reading is refused until one does")
            self._refuse_waiting(check_call.NO_WORKER)

    def _no_reader(self) -> None:
        """No reader lives from now: the admins are told if it lasts (rule
        12)."""
        if self._none_since is not None or self._workers or self._stopping:
            return
        loop = asyncio.get_running_loop()
        day = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")
        self._none_since = (loop.time(), day)
        self._notice = loop.call_later(check_call.NO_WORKER_NOTICE_S, self._tell)

    def _a_reader_lives(self) -> None:
        if self._none_since is not None:
            logger.warning("check: a reader lives again, after %.0f s with none",
                           asyncio.get_running_loop().time() - self._none_since[0])
        elif self._refusing:
            logger.warning("check: a reader lives again")
        if self._notice is not None:
            self._notice.cancel()
        self._none_since, self._notice, self._refusing = None, None, False

    def _tell(self) -> None:
        self._notice = None
        if self._none_since is not None and not self._workers and not self._stopping:
            self._spawn(self._tell_admins(self._none_since[1]), "notice")

    async def _tell_admins(self, since: str) -> None:
        """One notice for this time with no reader, by the platform's own
        road for a fault it tells once."""
        from services.notifications import notification_manager
        try:
            await notification_manager.tell_admins_once(
                _TOLD_MARK, [("readers", since, NOTICE_LINE)], title=NOTICE_TITLE, source="check",
                source_id="no-reader", severity="warning")
        except Exception:
            logger.exception("check: the admins were not told that no reader lives")

    def _refuse_waiting(self, failure: str) -> None:
        for session in list(self._sessions.values()):
            while session.waiting:
                self._refuse(session.waiting.popleft(), failure)
        self._sweep()

    def _refuse(self, job: _Job, failure: str) -> None:
        if job.expiry is not None:
            job.expiry.cancel()
        self._counts[failure] += 1
        if not job.future.done():
            job.future.set_result(check_call.closed(job.call, failure))

    # --- A call ---

    async def read(self, session_id: str, call: Call) -> Answer:
        """``call``'s answer from a reader, or its refusal. Asked on another
        loop than the pool's own, the call is handed to the pool's and
        awaited here, for no longer than a call may wait and be read."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return check_call.closed(call, check_call.NO_WORKER)
        if asyncio.get_running_loop() is loop:
            return await self._read(session_id, call)
        handed = asyncio.run_coroutine_threadsafe(self._read(session_id, call), loop)
        bound_s = (check_call.queue_limit_s(call.question, self._limit_s)
                   + check_call.OUTER_BOUND_LIMITS * self._limit_s + _OTHER_LOOP_GRACE_S)
        try:
            async with asyncio.timeout(bound_s):
                return await asyncio.wrap_future(handed)
        except TimeoutError:
            # The pool's loop did not answer at all: it is stopping, or held.
            handed.cancel()
            logger.error("check: the pool's loop gave no answer in %.0f s to a call of another loop (session=%s)",
                         bound_s, session_id)
            return check_call.closed(call, check_call.NO_WORKER)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                # This caller went away: its call is cancelled on the pool's loop too.
                handed.cancel()
                raise
            # Nobody cancelled this caller: the pool's own loop dropped the call as it stopped.
            logger.error("check: the pool's loop dropped a call of another loop (session=%s)", session_id)
            return check_call.closed(call, check_call.NO_WORKER)

    async def _read(self, session_id: str, call: Call) -> Answer:
        """``read`` on the pool's own loop."""
        if self._stopping or (not self._workers and not self._young):
            self._counts[check_call.NO_WORKER] += 1
            return check_call.closed(call, check_call.NO_WORKER)
        session = self._sessions.get(session_id)
        if session is None:
            session = self._sessions[session_id] = _Session()
        loop = asyncio.get_running_loop()
        if loop.time() < session.paused_until:
            self._counts[check_call.PAUSED] += 1
            return check_call.closed(call, check_call.PAUSED)
        if len(session.waiting) >= check_call.SESSION_WAITING_MAX:
            self._counts[check_call.BUSY] += 1
            # One line a minute for a session, however many calls it sends.
            if loop.time() - session.full_said >= _FULL_SAID_EVERY_S:
                session.full_said = loop.time()
                logger.warning("check: %d calls of one session wait, and its next ones are refused (session=%s, "
                               "agent=%s, person=%s)", len(session.waiting), session_id, call.context.agent,
                               call.context.username)
            return check_call.closed(call, check_call.BUSY)
        job = _Job(session_id, call, loop.time(), loop.create_future())
        job.expiry = loop.call_at(job.arrived + check_call.queue_limit_s(call.question, self._limit_s),
                                  self._expire, job)
        session.waiting.append(job)
        self._dispatch()
        try:
            return await job.future
        except asyncio.CancelledError:
            # A call that still waits leaves the queue with its caller. One a
            # reader holds stays the pool's (rule 7).
            if not job.handed:
                job.expiry.cancel()
                with contextlib.suppress(ValueError):
                    session.waiting.remove(job)
                self._sweep()
            raise

    def _expire(self, job: _Job) -> None:
        """The queue's limit passed for a call that still waits (rule 3)."""
        if job.handed or job.future.done():
            return
        session = self._sessions.get(job.session_id)
        if session is not None:
            with contextlib.suppress(ValueError):
                session.waiting.remove(job)
        logger.warning("check: a call waited %.0f s for a reader and was refused (%s)",
                       asyncio.get_running_loop().time() - job.arrived, _about(job))
        self._refuse(job, check_call.BUSY)
        self._sweep()

    def _dispatch(self) -> None:
        """Hand the calls that may go to the readers that are free (rules 1
        and 2)."""
        # A reader whose process has ended is its watcher's to replace: no
        # call is handed to it in the step before the watcher runs.
        free = [worker for worker in self._workers if worker.free and worker.process.returncode is None]
        if not free:
            return
        since = asyncio.get_running_loop().time() - check_call.FAIR_WINDOW_S
        while free:
            ready = [session for session in list(self._sessions.values())
                     if session.waiting and not session.in_flight]
            if not ready:
                return
            session = min(ready, key=lambda one: (one.spent_since(since), one.waiting[0].arrived))
            job = session.waiting.popleft()
            if job.future.done():
                continue
            worker = free.pop()
            if job.expiry is not None:
                job.expiry.cancel()
            job.handed, session.in_flight, worker.free = True, True, False
            worker.jobs.put_nowait(job)

    async def _serve(self, worker: _Worker) -> None:
        """One reader's calls, one at a time, until the reader is ended.
        However this ends, the reader goes with it and a successor starts."""
        job: _Job | None = None
        try:
            while True:
                job = await worker.jobs.get()
                keep = await self._exchange(worker, job)
                job = None
                if not keep:
                    return
                worker.free = True
                self._dispatch()
        finally:
            self._workers.remove(worker)
            worker.free = False
            if not self._workers:
                self._no_reader()
            # The stop, or a fault of this loop itself, with a call in hand
            # or handed and not yet taken.
            held = [job] if job is not None else []
            while not worker.jobs.empty():
                held.append(worker.jobs.get_nowait())
            for one in held:
                self._finish(one, check_call.closed(one.call, check_call.NO_WORKER), 0.0)
            self._end(worker.process)
            if not self._stopping:
                self._counts["replaced"] += 1
                self._fill()
                self._dispatch()

    async def _exchange(self, worker: _Worker, job: _Job) -> bool:
        """Hand ``job`` to ``worker`` and settle it with the answer or the
        refusal. Whether the reader may be handed another call: only when
        the whole answer to this one was read (rule 6)."""
        loop = asyncio.get_running_loop()
        call_id, began = next(self._ids), loop.time()
        limit_s = self._limit_s
        self._longest_wait_s = max(self._longest_wait_s, began - job.arrived)
        if job.future.done():
            # Its caller left before anything was handed over: nobody waits
            # for this reading, and the reader is whole.
            self._finish(job, check_call.closed(job.call, check_call.BUSY), 0.0, count="left")
            return True
        try:
            data = check_worker.frame(check_call.pack_call(call_id, limit_s, job.call))
        except Exception as exc:  # noqa: BLE001  # the class alone: nothing was handed over, and the reader is whole
            logger.error("check: a call could not be framed (%s, %s)", type(exc).__name__, _about(job))
            self._finish(job, check_call.closed(job.call, check_call.FRAME), 0.0, said=True)
            return True
        failure, answer = "", None
        try:
            async with asyncio.timeout_at(began + check_call.OUTER_BOUND_LIMITS * limit_s):
                worker.process.stdin.write(data)
                del data
                await worker.process.stdin.drain()
                raw = await _frame_from(worker.process.stdout)
        except TimeoutError:
            failure = check_call.LATE
            logger.warning("check: reader %d did not answer in %.0f s and is ended (%s)",
                           worker.process.pid, loop.time() - began, _about(job))
        except (asyncio.IncompleteReadError, OSError, RuntimeError):
            # A write to a process that has ended raises a broken pipe on
            # asyncio's loop and a RuntimeError on uvloop, the server's.
            failure = check_call.WORKER_ENDED
            self._counts["ended_by_itself"] += 1
        except ValueError:
            failure = check_call.FRAME
        else:
            try:
                back_id, answer = check_call.unpack_answer(raw)
            except ValueError:
                failure = check_call.FRAME
            else:
                if back_id != call_id:
                    failure, answer = check_call.WRONG_ID, None
        if failure:
            if failure in (check_call.FRAME, check_call.WRONG_ID):
                logger.error("check: reader %d answered with no frame of this call and is ended (%s, %s)",
                             worker.process.pid, failure, _about(job))
            # The reading ended its reader: it counts as a whole limit.
            self._finish(job, check_call.closed(job.call, failure), limit_s, said=True, stopped=True)
            if failure == check_call.WORKER_ENDED:
                # The call is answered: only the log's line waits for how the reader ended.
                with contextlib.suppress(TimeoutError):
                    async with asyncio.timeout(1.0):
                        await worker.process.wait()
                logger.error("check: reader %d ended by itself with a call in hand (%s, %s)",
                             worker.process.pid, _how_ended(worker.process), _about(job))
            return False
        assert answer is not None
        worker.rss_kb = answer.rss_kb or worker.rss_kb
        keep = not (worker.start_rss_kb and answer.rss_kb > check_call.MEMORY_KEPT_FACTOR * worker.start_rss_kb)
        if not keep:
            logger.warning("check: reader %d holds %d MB after a reading, over twice its start, and is replaced "
                           "(%s)", worker.process.pid, answer.rss_kb // 1024, _about(job))
        took = min(max(answer.cpu_s, 0.0), loop.time() - began)
        # A reading at its limit took the limit, whatever its reader says.
        whole = not keep or answer.failure == check_call.LATE
        self._finish(job, check_call.sealed(job.call, answer), limit_s if whole else took,
                     stopped=whole or answer.failure == check_call.MEMORY)
        return keep

    def _finish(self, job: _Job, answer: Answer, cpu_s: float, *, count: str = "", said: bool = False,
                stopped: bool = False) -> None:
        """Settle a call a reader held: its session's slot is free again,
        its time is counted against its allowance, and its caller, if it
        still waits, is answered. A refusal the reader itself answered is
        said here."""
        if answer.failure and not said and not count and not self._stopping:
            logger.warning("check: a reading was refused (%s, %.2f s of processor, %s)", answer.failure,
                           answer.cpu_s, _about(job))
        self._dearest_s = max(self._dearest_s, cpu_s)
        session = self._sessions.get(job.session_id)
        if session is not None:
            now = asyncio.get_running_loop().time()
            session.in_flight = False
            session.charge(now, cpu_s, self._kept_s)
            if stopped:
                session.stopped_at.append(now)
                self._counts["stopped"] += 1
        self._counts[count or answer.failure or "read"] += 1
        if not job.future.done():
            job.future.set_result(answer)
        if session is not None:
            self._allow(session, job, now)
        self._sweep()

    def _allow(self, session: _Session, job: _Job, now: float) -> None:
        """Pause a session whose readings spent its allowance (rule 13)."""
        limit_s = self._limit_s
        since = max(now - check_call.ALLOWANCE_WINDOW_LIMITS * limit_s, session.counted_from)
        spent = session.spent_since(since)
        if spent < check_call.ALLOWANCE_LIMITS * limit_s or self._stopping:
            return
        pause_s = check_call.ALLOWANCE_PAUSE_LIMITS * limit_s
        session.paused_until = session.counted_from = now + pause_s
        self._counts["pauses"] += 1
        logger.warning("check: a session's readings took %.1f s of processor, and its calls are refused for %.0f s "
                       "(session=%s, agent=%s, person=%s)", spent, pause_s, job.session_id, job.call.context.agent,
                       job.call.context.username)
        while session.waiting:
            self._refuse(session.waiting.popleft(), check_call.PAUSED)

    # --- The sessions' records ---

    def forget(self, session_id: str) -> None:
        """Drop a session that ended. One with a call that waits or that a
        reader holds is left to the sweep. From another thread the drop is
        handed to the pool's loop: the records are the loop's own."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            here = asyncio.get_running_loop() is loop
        except RuntimeError:
            here = False
        if here:
            self._forget(session_id)
        else:
            loop.call_soon_threadsafe(self._forget, session_id)

    def _forget(self, session_id: str) -> None:
        session = self._sessions.get(session_id)
        if session is not None and session.idle:
            del self._sessions[session_id]

    def _sweep(self) -> None:
        """Past ``_SESSIONS_SWEPT_PAST`` records, drop the idle sessions
        whose readings are older than the fair queue's window."""
        if len(self._sessions) <= _SESSIONS_SWEPT_PAST:
            return
        since = asyncio.get_running_loop().time() - self._kept_s
        for session_id, session in list(self._sessions.items()):
            while session.spent and session.spent[0][0] < since:
                session.spent.popleft()
            if session.idle and not session.spent:
                del self._sessions[session_id]

    def stats(self) -> dict[str, float | int]:
        """What the pool holds and counted since its start."""
        counts, loop = self._counts, self._loop
        none_s = 0.0
        if self._none_since is not None and loop is not None and not loop.is_closed():
            none_s = loop.time() - self._none_since[0]
        return {
            "workers": len(self._workers),
            "workers_set": self._size,
            "limit_s": self._limit_s,
            "reader_mb": max((worker.rss_kb for worker in self._workers), default=0) // 1024,
            "in_hand": sum(1 for worker in self._workers if not worker.free),
            "waiting": sum(len(session.waiting) for session in list(self._sessions.values())),
            "read": counts["read"],
            "late": counts[check_call.LATE],
            "memory": counts[check_call.MEMORY],
            "raised": counts[check_call.RAISED],
            "busy": counts[check_call.BUSY],
            "paused": counts[check_call.PAUSED],
            "pauses": counts["pauses"],
            "stopped": counts["stopped"],
            "no_worker": counts[check_call.NO_WORKER],
            "no_frame": counts[check_call.FRAME] + counts[check_call.WRONG_ID],
            "worker_ended": counts[check_call.WORKER_ENDED],
            "ended_by_itself": counts["ended_by_itself"],
            "replaced": counts["replaced"],
            "failed_starts": counts["failed_starts"],
            "dearest_s": round(self._dearest_s, 3),
            "longest_wait_s": round(self._longest_wait_s, 3),
            "no_reader_s": round(none_s, 1),
        }

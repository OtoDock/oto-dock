"""The command check's pool (``core/check_pool.py``): its rules, each with a
reader the row drives. A row's reader is an object that sees every frame the
pool hands it and answers when the row says, so the order of every step is
the row's own and no row waits on a real process."""

from __future__ import annotations

import asyncio
import concurrent.futures
import itertools
import json
import logging
import re
import threading

import pytest

from auth import check_call, check_worker
from auth.check_call import Answer, Call, Decision
from core import background, check_pool
from core.check_pool import Pool
from tests._paths import PROXY_DIR
from tests.auth import test_floor_corpus as fc

_FOLDERS = ["/agents", "/proxy", "/home", "/plans"]
_WAIT_S = 30.0
_pids = itertools.count(5000)


class _Stdin:
    #: What a write to an ended process raises: asyncio's loop a broken pipe, uvloop a ``RuntimeError``.
    ended: type[Exception] = BrokenPipeError

    def __init__(self, process: _Reader) -> None:
        self._process, self._held = process, b""

    def write(self, data: bytes) -> None:
        if self._process.returncode is not None:
            raise self.ended
        self._held += data
        while len(self._held) >= 4:
            (size,) = check_worker.HEAD.unpack(self._held[:4])
            if len(self._held) < 4 + size:
                return
            body, self._held = self._held[4:4 + size], self._held[4 + size:]
            self._process.calls.put_nowait(check_call.unpack_call(body))

    async def drain(self) -> None:
        if self._process.returncode is not None:
            raise BrokenPipeError


class _Reader:
    """A reader's process as the pool sees it, driven by the row."""

    def __init__(self, *, lingers: bool = False) -> None:
        self.pid = next(_pids)
        self.returncode: int | None = None
        self.stdout = asyncio.StreamReader()
        self.stdin = _Stdin(self)
        self.calls: asyncio.Queue[tuple[int, float, Call]] = asyncio.Queue()
        self.killed = False
        self._lingers = lingers
        self._gone = asyncio.Event()

    def say(self, body: bytes) -> None:
        self.stdout.feed_data(check_worker.frame(body))

    def say_ready(self, **over) -> None:
        ready = {"ready": True, "warm": True, "pid": self.pid, "rss_kb": 70_000, "wall": 1, "folders": _FOLDERS}
        self.say(json.dumps({**ready, **over}).encode("ascii"))

    def answer(self, call_id: int, answer: Answer | None = None) -> None:
        self.say(check_call.pack_answer(call_id, answer or Answer(decision=Decision(True), cpu_s=0.01,
                                                                   rss_kb=70_000)))

    def end(self, code: int = -11) -> None:
        """The process ends by itself."""
        self.returncode = code
        self.stdout.feed_eof()
        self._gone.set()

    def kill(self) -> None:
        if self._gone.is_set():
            raise ProcessLookupError
        self.killed = True
        if not self._lingers:
            self.let_go()

    def let_go(self) -> None:
        self.returncode = -9
        self.stdout.feed_eof()
        self._gone.set()

    async def wait(self) -> int:
        await self._gone.wait()
        assert self.returncode is not None
        return self.returncode

    async def next_call(self) -> tuple[int, float, Call]:
        return await asyncio.wait_for(self.calls.get(), _WAIT_S)


class _Farm:
    """Every reader a pool starts, in order. ``ready`` says whether a new
    one says it is ready at once."""

    def __init__(self, *, ready: bool = True, lingers: bool = False, fails: int = 0) -> None:
        self.readers: list[_Reader] = []
        self.ready, self.lingers, self.fails = ready, lingers, fails

    async def launch(self) -> _Reader:
        if self.fails:
            self.fails -= 1
            raise OSError(12, "no process")
        reader = _Reader(lingers=self.lingers)
        self.readers.append(reader)
        if self.ready:
            reader.say_ready()
        return reader

    @property
    def alive(self) -> list[_Reader]:
        return [reader for reader in self.readers if not reader.killed and reader.returncode is None]


async def _until(holds, what: str = "") -> None:
    async with asyncio.timeout(_WAIT_S):
        while not holds():  # noqa: ASYNC110  # the pool's own state, which no event of the row's says
            await asyncio.sleep(0.002)
    assert holds(), what


def _call(command: str = "ls", tool: str = "Bash") -> Call:
    return Call(check_call.ACCESS, fc._matrix()["editor"], tool_name=tool, tool_input={"command": command})


def _path_call() -> Call:
    return Call(check_call.PATH, fc._matrix()["editor"], items=({"text": "/workspace/a"},))


def _ask(pool: Pool, session: str, call: Call | None = None) -> asyncio.Future[Answer]:
    return asyncio.ensure_future(pool.read(session, call or _call()))


async def _started(workers: int = 1, limit_s: float = 10.0, **farm) -> tuple[Pool, _Farm]:
    rig = _Farm(**farm)
    pool = Pool(workers=workers, limit_s=limit_s, launch=rig.launch, folders=_FOLDERS)
    assert await pool.start() is True
    await _until(lambda: pool.stats()["workers"] == workers)
    return pool, rig


def _refused(answer: Answer, failure: str, call: Call | None = None) -> None:
    assert answer == check_call.closed(call or _call(), failure)


@pytest.fixture(autouse=True)
def _no_real_readers_at_boot():
    """This module's rows ask the pool's own start and stop, with readers
    the rows drive: the suite's stand-ins for the two are set aside."""
    return


@pytest.fixture(autouse=True)
def _pool_left_nothing():
    yield
    assert background.running(check_pool.OWNER) == []


# --- The start ------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_pool_starts_its_readers_and_hands_a_call_with_an_id_and_the_limit():
    pool, rig = await _started(workers=2, limit_s=7.0)
    assert len(rig.readers) == 2
    asked = _ask(pool, "s")
    reader = next(r for r in rig.readers if not r.calls.empty()) if any(
        not r.calls.empty() for r in rig.readers) else None
    if reader is None:
        await _until(lambda: any(not r.calls.empty() for r in rig.readers))
        reader = next(r for r in rig.readers if not r.calls.empty())
    call_id, limit_s, call = await reader.next_call()
    assert limit_s == 7.0 and call == _call() and isinstance(call_id, int)
    reader.answer(call_id, Answer(decision=Decision(False, "Bash denied: no"), cpu_s=0.25, rss_kb=71_000))
    answer = await asked
    assert answer == Answer(decision=Decision(False, "Bash denied: no"), cpu_s=0.25, rss_kb=71_000)
    await pool.stop()
    assert all(r.killed for r in rig.readers)


@pytest.mark.asyncio
async def test_a_start_with_no_ready_reader_says_so_and_every_call_is_refused(caplog, monkeypatch):
    monkeypatch.setattr(check_pool, "_YOUNG_START_S", 0.05)
    rig = _Farm(ready=False)
    pool = Pool(workers=2, limit_s=10.0, launch=rig.launch, folders=_FOLDERS)
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        assert await pool.start(wait_s=0.05) is False
    assert "no reader was ready" in caplog.text
    await _until(lambda: pool._young == 0)
    _refused(await pool.read("s", _call()), check_call.NO_WORKER)
    rig.readers[0].say_ready()
    await _until(lambda: pool.stats()["workers"] == 1)
    asked = _ask(pool, "s")
    call_id, _limit, _c = await rig.readers[0].next_call()
    rig.readers[0].answer(call_id)
    assert (await asked).decision.allowed
    await pool.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("said, why", [
    ({"folders": ["/other", "/proxy", "/home", "/plans"]}, "its folders are not the server's"),
    ({"ready": False}, "does not say ready"), ({"rss_kb": "70"}, "is not whole"), ({"rss_kb": True}, "is not whole"),
    ({"warm": "yes"}, "is not whole"),
])
async def test_a_reader_whose_first_frame_is_not_the_servers_own_is_ended_and_never_handed_a_call(
        caplog, monkeypatch, said, why):
    monkeypatch.setattr(check_pool, "_RETRY_FIRST_S", 3600.0)
    rig = _Farm(ready=False)
    pool = Pool(workers=1, limit_s=10.0, launch=rig.launch, folders=_FOLDERS)
    waiting = asyncio.ensure_future(pool.start(wait_s=_WAIT_S))
    await _until(lambda: len(rig.readers) == 1)
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        rig.readers[0].say_ready(**said)
        await _until(lambda: rig.readers[0].killed)
    assert why in caplog.text and pool.stats()["workers"] == 0
    _refused(await pool.read("s", _call()), check_call.NO_WORKER)
    assert rig.readers[0].calls.empty()
    waiting.cancel()
    await pool.stop()


@pytest.mark.asyncio
async def test_a_first_frame_that_is_no_frame_or_never_comes_ends_the_reader(caplog, monkeypatch):
    monkeypatch.setattr(check_pool, "_RETRY_FIRST_S", 3600.0)
    monkeypatch.setattr(check_call, "START_WAIT_S", 0.05)
    for first in (b"no json", None):
        rig = _Farm(ready=False)
        pool = Pool(workers=1, limit_s=10.0, launch=rig.launch, folders=_FOLDERS)
        with caplog.at_level(logging.ERROR, logger="otodock.check"):
            started = asyncio.ensure_future(pool.start(wait_s=0.01))
            await _until(lambda rig=rig: len(rig.readers) == 1)
            if first is not None:
                rig.readers[0].say(first)
            await _until(lambda rig=rig: rig.readers[0].killed)
        assert await started is False and "a reader did not start" in caplog.text
        await pool.stop()


@pytest.mark.asyncio
async def test_a_start_that_fails_is_tried_again_later_and_not_in_a_loop(monkeypatch, caplog):
    monkeypatch.setattr(check_pool, "_RETRY_FIRST_S", 0.01)
    rig = _Farm(fails=3)
    pool = Pool(workers=1, limit_s=10.0, launch=rig.launch, folders=_FOLDERS)
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        assert await pool.start() is True
    assert caplog.text.count("a reader did not start (OSError, no process)") == 3
    assert len(rig.readers) == 1 and pool._failed_starts == 0
    await pool.stop()


@pytest.mark.asyncio
async def test_a_reader_that_failed_its_warm_up_is_taken_in_and_said(caplog):
    rig = _Farm(ready=False)
    pool = Pool(workers=1, limit_s=10.0, launch=rig.launch, folders=_FOLDERS)
    started = asyncio.ensure_future(pool.start())
    await _until(lambda: len(rig.readers) == 1)
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        rig.readers[0].say_ready(warm=False)
        assert await started is True
    assert "failed a branch of its warm-up" in caplog.text and pool.stats()["workers"] == 1
    await pool.stop()


# --- One reading a session, and the fair queue ---------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_sessions_next_call_waits_for_its_own_first_and_another_sessions_does_not():
    pool, rig = await _started(workers=2)
    first, second, other = _ask(pool, "a", _call("one")), _ask(pool, "a", _call("two")), _ask(pool, "b", _call("b"))
    await _until(lambda: sum(r.calls.qsize() for r in rig.readers) == 2)
    seen = {}
    for reader in rig.readers:
        call_id, _limit, call = await reader.next_call()
        seen[call.tool_input["command"]] = (reader, call_id)
    assert set(seen) == {"one", "b"}
    reader_b, id_b = seen["b"]
    reader_b.answer(id_b)
    await other
    await asyncio.sleep(0.05)
    # A reader is free and the session's second call still waits for its first.
    assert reader_b.calls.empty() and not second.done()
    reader_a, id_a = seen["one"]
    reader_a.answer(id_a)
    await first
    await _until(lambda: sum(r.calls.qsize() for r in rig.readers) == 1)
    reader = next(r for r in rig.readers if not r.calls.empty())
    call_id, _limit, call = await reader.next_call()
    assert call.tool_input["command"] == "two"
    reader.answer(call_id)
    assert (await second).decision.allowed
    await pool.stop()


@pytest.mark.asyncio
async def test_the_calls_of_a_session_that_wait_are_sixty_four_and_the_next_is_refused_at_once():
    pool, rig = await _started(workers=1)
    asked = [_ask(pool, "a", _call(f"c{n}")) for n in range(1 + check_call.SESSION_WAITING_MAX)]
    await asyncio.sleep(0)
    assert check_call.SESSION_WAITING_MAX == 64
    over = await pool.read("a", _call("over"))
    _refused(over, check_call.BUSY)
    assert not any(one.done() for one in asked)
    # Another session is not held by it.
    other = _ask(pool, "b")
    await asyncio.sleep(0)
    assert not other.done()
    reader = rig.readers[0]
    for _ in range(len(asked) + 1):
        call_id, _limit, _c = await reader.next_call()
        reader.answer(call_id)
    for one in [*asked, other]:
        assert (await one).decision.allowed
    await pool.stop()


@pytest.mark.asyncio
async def test_the_session_that_spent_least_goes_first_then_the_one_that_waited_longest():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]

    async def one(session: str, cpu_s: float) -> None:
        asked = _ask(pool, session)
        call_id, _limit, _c = await reader.next_call()
        reader.answer(call_id, Answer(decision=Decision(True), cpu_s=cpu_s, rss_kb=70_000))
        await asked

    blocker = _ask(pool, "blocker")
    block_id, _limit, _c = await reader.next_call()
    # While the one reader is busy: "heavy" spent time before, the others none.
    pool._sessions.setdefault("heavy", check_pool._Session()).spent.append([asyncio.get_running_loop().time(), 5.0])
    order = [_ask(pool, "heavy", _call("heavy")), _ask(pool, "first", _call("first")),
             _ask(pool, "second", _call("second"))]
    await asyncio.sleep(0)
    reader.answer(block_id)
    await blocker
    went = []
    for _ in order:
        call_id, _limit, call = await reader.next_call()
        went.append(call.tool_input["command"])
        reader.answer(call_id)
    await asyncio.gather(*order)
    assert went == ["first", "second", "heavy"]
    await one("heavy", 0.0)
    await pool.stop()


@pytest.mark.asyncio
async def test_a_reading_older_than_the_window_no_longer_counts_in_the_queue(monkeypatch):
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    now = asyncio.get_running_loop().time()
    blocker = _ask(pool, "blocker")
    block_id, _limit, _c = await reader.next_call()
    pool._sessions.setdefault("old", check_pool._Session()).spent.append([now - check_call.FAIR_WINDOW_S - 1, 50.0])
    pool._sessions.setdefault("new", check_pool._Session()).spent.append([now, 0.5])
    order = [_ask(pool, "new", _call("new")), _ask(pool, "old", _call("old"))]
    await asyncio.sleep(0)
    reader.answer(block_id)
    await blocker
    went = []
    for _ in order:
        call_id, _limit, call = await reader.next_call()
        went.append(call.tool_input["command"])
        reader.answer(call_id)
    await asyncio.gather(*order)
    assert went == ["old", "new"]
    await pool.stop()


# --- The queue's limit ---------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_call_that_waits_past_the_queues_limit_is_refused_busy_and_never_handed(monkeypatch):
    limits = {check_call.ACCESS: 0.06, check_call.PATH: 0.02}
    monkeypatch.setattr(check_call, "queue_limit_s", lambda question, limit_s: limits[question])
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    loop = asyncio.get_running_loop()
    began = loop.time()
    blocker = _ask(pool, "a")
    block_id, _limit, _c = await reader.next_call()
    waits, own, path = _ask(pool, "b", _call("waits")), _ask(pool, "a", _call("own")), _ask(pool, "c", _path_call())
    ended: list[str] = []
    for name, one in (("waits", waits), ("own", own), ("path", path)):
        one.add_done_callback(lambda _done, name=name: ended.append(name))
    _refused(await path, check_call.BUSY, _path_call())
    _refused(await waits, check_call.BUSY)
    # The wait for the session's own slot is inside the same limit.
    _refused(await own, check_call.BUSY)
    # Each limit ran from its call's arrival, and the shorter one ended first: the order, whatever the loop's pace.
    await _until(lambda: len(ended) == 3)
    assert ended[0] == "path" and sorted(ended) == ["own", "path", "waits"]
    assert loop.time() - began >= 0.06
    # The reader held one call all along, and no refused call reaches it later.
    reader.answer(block_id)
    assert (await blocker).decision.allowed
    await asyncio.sleep(0.02)
    assert reader.calls.empty() and not reader.killed
    await pool.stop()


@pytest.mark.asyncio
async def test_the_queues_limit_is_the_contracts_for_each_question():
    pool, rig = await _started(workers=1, limit_s=4.0)
    seen: list[float] = []
    loop = asyncio.get_running_loop()
    real = loop.call_at
    loop.call_at = lambda when, *a: (seen.append(round(when - loop.time(), 1)), real(when, *a))[1]
    try:
        asked = [_ask(pool, "a"), _ask(pool, "b", _path_call()),
                 _ask(pool, "c", Call(check_call.GIT_READ, fc._matrix()["judge"], command="git log"))]
        await asyncio.sleep(0)
    finally:
        del loop.call_at
    assert check_call.queue_limit_s(check_call.ACCESS, 4.0) == 14.0
    assert [limit for limit in seen if limit in (14.0, 8.0)] == [14.0, 8.0, 14.0]
    await pool.stop()
    for one in asked:
        assert (await one).failure == check_call.NO_WORKER


@pytest.mark.asyncio
async def test_a_caller_that_goes_away_while_its_call_waits_takes_it_out_of_the_queue():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    blocker = _ask(pool, "a")
    block_id, _limit, _c = await reader.next_call()
    gone, stays = _ask(pool, "b", _call("gone")), _ask(pool, "c", _call("stays"))
    await asyncio.sleep(0)
    gone.cancel()
    await asyncio.sleep(0)
    reader.answer(block_id)
    await blocker
    call_id, _limit, call = await reader.next_call()
    assert call.tool_input["command"] == "stays"
    reader.answer(call_id)
    await stays
    assert reader.calls.empty() and "b" not in [s for s, one in pool._sessions.items() if one.waiting]
    await pool.stop()


@pytest.mark.asyncio
async def test_a_call_whose_caller_left_before_it_was_handed_over_is_not_read():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    gone = _ask(pool, "a", _call("gone"))
    await asyncio.sleep(0)
    gone.cancel()
    stays = _ask(pool, "a", _call("stays"))
    call_id, _limit, call = await reader.next_call()
    assert call.tool_input["command"] == "stays" and pool._counts["left"] == 1
    reader.answer(call_id)
    assert (await stays).decision.allowed and reader.calls.empty()
    await pool.stop()


# --- A reader is free only when its answer was read -----------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_caller_that_goes_away_does_not_end_its_reading_or_free_its_reader():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    left = _ask(pool, "a", _call("left"))
    left_id, _limit, _c = await reader.next_call()
    left.cancel()
    await asyncio.sleep(0.01)
    same, other = _ask(pool, "a", _call("same")), _ask(pool, "b", _call("other"))
    await asyncio.sleep(0.05)
    # The reader still holds the call its caller left: nothing else is handed, to it or for that session.
    assert reader.calls.empty() and not reader.killed and pool._sessions["a"].in_flight
    reader.answer(left_id, Answer(decision=Decision(True), cpu_s=0.001, rss_kb=70_000))
    seen = []
    for _ in range(2):
        call_id, _limit, call = await reader.next_call()
        assert call_id != left_id
        seen.append(call.tool_input["command"])
        reader.answer(call_id, Answer(decision=Decision(False, f"Bash denied: {call.tool_input['command']}")))
    # Each call got its own answer, and the left call's time counts against its session.
    assert (await same).decision.reason == "Bash denied: same"
    assert (await other).decision.reason == "Bash denied: other"
    assert seen == ["other", "same"]
    assert pool._sessions["a"].spent_since(float("-inf")) == 0.001
    await pool.stop()


@pytest.mark.asyncio
async def test_an_answer_with_another_calls_id_is_a_refusal_and_ends_the_reader(caplog):
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    asked = _ask(pool, "a")
    call_id, _limit, _c = await reader.next_call()
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        reader.answer(call_id + 1, Answer(decision=Decision(True)))
        _refused(await asked, check_call.WRONG_ID)
    assert reader.killed and "no frame of this call" in caplog.text
    await _until(lambda: len(rig.readers) == 2 and pool.stats()["workers"] == 1)
    again = _ask(pool, "a")
    next_id, _limit, _c = await rig.readers[1].next_call()
    rig.readers[1].answer(next_id)
    assert (await again).decision.allowed
    await pool.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    b"no json", b"[]", b'{"id": 1}', json.dumps({"id": "1", "failure": "", "results": []}).encode(),
    json.dumps({"id": 1, "failure": "a new failure", "decision": {"allowed": True}, "results": []}).encode(),
    json.dumps({"id": 1, "failure": "", "decision": {"allowed": "yes"}, "results": []}).encode(),
])
async def test_an_answer_that_is_not_the_contracts_shape_is_a_refusal_and_ends_the_reader(raw):
    pool, rig = await _started(workers=1)
    asked = _ask(pool, "a")
    await rig.readers[0].next_call()
    rig.readers[0].say(raw)
    _refused(await asked, check_call.FRAME)
    assert rig.readers[0].killed
    await pool.stop()


@pytest.mark.asyncio
async def test_a_frame_past_the_longest_one_is_a_refusal_and_ends_the_reader(monkeypatch):
    pool, rig = await _started(workers=1)
    asked = _ask(pool, "a")
    await rig.readers[0].next_call()
    rig.readers[0].stdout.feed_data(check_worker.HEAD.pack(check_worker.frame_max_bytes() + 1))
    _refused(await asked, check_call.FRAME)
    assert rig.readers[0].killed
    await pool.stop()


@pytest.mark.asyncio
async def test_an_answer_as_long_as_the_longest_frame_is_read_whole():
    """The bound the pool reads an answer to is the one the reader sends
    it by: an answer of the longest frame's length is the reader's answer."""
    pool, rig = await _started(workers=1)
    asked = _ask(pool, "a")
    call_id, _limit_s, _call_sent = await rig.readers[0].next_call()
    empty = len(check_call.pack_answer(call_id, Answer(decision=Decision(False, ""))))
    reason = "x" * (check_worker.frame_max_bytes() - empty)
    rig.readers[0].answer(call_id, Answer(decision=Decision(False, reason)))
    answer = await asked
    assert answer.failure == "" and answer.decision is not None and answer.decision.reason == reason
    assert not rig.readers[0].killed
    await pool.stop()


@pytest.mark.asyncio
async def test_an_answer_that_lacks_what_its_question_holds_is_sealed_and_the_reader_lives():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    call = _path_call()
    asked = _ask(pool, "a", call)
    call_id, _limit, _c = await reader.next_call()
    reader.answer(call_id, Answer(results=()))
    answer = await asked
    assert answer.failure == check_call.FRAME and answer.results[0]["allowed"] is False
    assert not reader.killed and pool.stats()["workers"] == 1
    await pool.stop()


@pytest.mark.asyncio
async def test_a_failed_answer_of_a_reader_reaches_its_caller_closed_in_every_field():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    for failure in (check_call.LATE, check_call.MEMORY, check_call.RAISED):
        for call in (_call(), _path_call(), Call(check_call.GIT_READ, fc._matrix()["judge"], command="git log")):
            asked = _ask(pool, f"{failure}-{call.question}", call)
            call_id, _limit, _c = await reader.next_call()
            reader.answer(call_id, Answer(failure=failure, decision=Decision(True), refusal="",
                                          results=({"allowed": True, "role_allowed": True},), cpu_s=0.01))
            answer = await asked
            assert answer.failure == failure
            assert (answer.decision, answer.refusal, answer.results) == (
                lambda shut: (shut.decision, shut.refusal, shut.results))(check_call.closed(call, failure))
    assert not reader.killed
    await pool.stop()


# --- The outer bound ------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_reader_that_does_not_answer_in_the_outer_bound_is_ended_and_the_call_is_late(caplog):
    pool, rig = await _started(workers=1, limit_s=0.05)
    loop = asyncio.get_running_loop()
    began = loop.time()
    asked = _ask(pool, "a")
    await rig.readers[0].next_call()
    with caplog.at_level(logging.WARNING, logger="otodock.check"):
        _refused(await asked, check_call.LATE)
    assert loop.time() - began >= check_call.OUTER_BOUND_LIMITS * 0.05
    assert rig.readers[0].killed and "did not answer" in caplog.text
    # The whole limit counts against the session, and a successor reads the next call.
    assert pool._sessions["a"].spent[-1][1] == 0.05
    await _until(lambda: len(rig.readers) == 2 and pool.stats()["workers"] == 1)
    again = _ask(pool, "a")
    call_id, _limit, _c = await rig.readers[1].next_call()
    rig.readers[1].answer(call_id)
    assert (await again).decision.allowed
    await pool.stop()


@pytest.mark.asyncio
async def test_a_reader_that_does_not_read_its_frame_is_ended_like_one_that_does_not_answer(monkeypatch):
    pool, rig = await _started(workers=1, limit_s=0.05)
    never = asyncio.Event()

    async def stuck() -> None:
        await never.wait()

    monkeypatch.setattr(rig.readers[0].stdin, "drain", stuck)
    _refused(await pool.read("a", _call()), check_call.LATE)
    assert rig.readers[0].killed
    await pool.stop()


# --- A reader that ends, and its successor ---------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("code, how", [(-11, "signal SIGSEGV"), (-9, "signal SIGKILL"), (3, "exit code 3")])
async def test_a_reader_that_ends_by_itself_with_a_call_in_hand_is_a_refusal_and_its_log_says_how(caplog, code, how):
    pool, rig = await _started(workers=1)
    asked = _ask(pool, "a")
    await rig.readers[0].next_call()
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        rig.readers[0].end(code)
        _refused(await asked, check_call.WORKER_ENDED)
        # The call is answered first: the log's line follows when the pool has read how the reader ended.
        await _until(lambda: "ended by itself with a call in hand" in caplog.text)
    assert f"ended by itself with a call in hand ({how}, session=a, agent={fc.AGENT}, person={fc.OWN}, " \
           "access, shell tool, command payload, chars=2)" in caplog.text
    assert pool._counts["ended_by_itself"] == 1 and pool._sessions["a"].spent[-1][1] == 10.0
    await _until(lambda: len(rig.readers) == 2 and pool.stats()["workers"] == 1)
    await pool.stop()


@pytest.mark.asyncio
async def test_a_reader_that_ends_by_itself_while_idle_is_replaced_before_any_call_is_handed_to_it(caplog):
    pool, rig = await _started(workers=1)
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        rig.readers[0].end(-9)
        await _until(lambda: len(rig.readers) == 2 and pool.stats()["workers"] == 1)
    assert "ended by itself (signal SIGKILL)" in caplog.text and pool._counts["ended_by_itself"] == 1
    asked = _ask(pool, "a")
    call_id, _limit, _c = await rig.readers[1].next_call()
    rig.readers[1].answer(call_id)
    assert (await asked).decision.allowed and rig.readers[0].calls.empty()
    await pool.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("raised", [BrokenPipeError, ConnectionResetError, RuntimeError])
async def test_a_reader_that_ends_as_the_frame_is_written_is_a_refusal(monkeypatch, caplog, raised):
    monkeypatch.setattr(_Stdin, "ended", raised)
    pool, rig = await _started(workers=1)
    job = check_pool._Job("a", _call(), asyncio.get_running_loop().time(), asyncio.get_running_loop().create_future())
    pool._sessions.setdefault("a", check_pool._Session()).in_flight = True
    # Its process ends after the call was given to it and before its frame is written.
    rig.readers[0].returncode = -9
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        assert await pool._exchange(pool._workers[0], job) is False
    _refused(job.future.result(), check_call.WORKER_ENDED)
    assert "ended by itself with a call in hand (signal SIGKILL, session=a, " in caplog.text
    assert pool.stats()["ended_by_itself"] == 1 and pool.stats()["worker_ended"] == 1
    rig.readers[0].end(-9)
    await pool.stop()


@pytest.mark.asyncio
async def test_a_reader_that_keeps_over_twice_its_memory_is_replaced_and_its_answer_stands(caplog):
    pool, rig = await _started(workers=1, limit_s=10.0)
    reader = rig.readers[0]
    asked = _ask(pool, "a")
    call_id, _limit, _c = await reader.next_call()
    reader.answer(call_id, Answer(decision=Decision(True), cpu_s=0.0, rss_kb=140_000))
    assert (await asked).decision.allowed and not reader.killed
    asked = _ask(pool, "a")
    call_id, _limit, _c = await reader.next_call()
    with caplog.at_level(logging.WARNING, logger="otodock.check"):
        reader.answer(call_id, Answer(decision=Decision(False, "Bash denied: no"), cpu_s=0.1, rss_kb=140_001))
        answer = await asked
    assert answer.failure == "" and answer.decision == Decision(False, "Bash denied: no")
    await _until(lambda: reader.killed and len(rig.readers) == 2)
    assert "over twice its start" in caplog.text
    # The reading ended its reader: it counts as a whole limit.
    assert pool._sessions["a"].spent_since(float("-inf")) == 10.0
    await pool.stop()


@pytest.mark.asyncio
async def test_the_time_a_reader_says_is_counted_within_what_the_reading_took_by_the_clock():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    asked = _ask(pool, "a")
    call_id, _limit, _c = await reader.next_call()
    reader.answer(call_id, Answer(decision=Decision(True), cpu_s=3600.0, rss_kb=70_000))
    assert (await asked).decision.allowed
    assert 0.0 <= pool._sessions["a"].spent_since(float("-inf")) < 5.0
    # A time under nothing is no answer at all: a refusal, and the reader that wrote it is ended.
    asked = _ask(pool, "b")
    call_id, _limit, _c = await reader.next_call()
    reader.answer(call_id, Answer(decision=Decision(True), cpu_s=-5.0, rss_kb=70_000))
    _refused(await asked, check_call.FRAME)
    assert reader.killed
    await pool.stop()


@pytest.mark.asyncio
async def test_no_call_is_handed_to_a_reader_whose_process_has_ended_before_its_watcher_ran():
    pool, rig = await _started(workers=1)
    first = rig.readers[0]
    # The loop knows the exit, and the watcher has not had its turn.
    first.returncode = -9
    asked = _ask(pool, "a")
    await asyncio.sleep(0.02)
    assert first.calls.empty() and not asked.done()
    first.end(-9)
    await _until(lambda: len(rig.readers) == 2)
    call_id, _limit, _c = await rig.readers[1].next_call()
    rig.readers[1].answer(call_id)
    assert (await asked).decision.allowed and first.calls.empty()
    # The session is charged nothing for a reader that ended under nobody's call.
    assert pool._sessions["a"].spent_since(float("-inf")) < 1.0 and pool.stats()["worker_ended"] == 0
    await pool.stop()


@pytest.mark.asyncio
async def test_too_many_ended_readers_that_are_not_gone_start_no_successor(caplog):
    pool, rig = await _started(workers=1, limit_s=0.02, lingers=True)
    cap = check_call.ENDED_NOT_GONE_FACTOR * 1
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        for n in range(cap):
            await _until(lambda n=n: len(rig.readers) == n + 1 and pool.stats()["workers"] == 1)
            _refused(await pool.read("a", _call()), check_call.LATE)
        await _until(lambda: pool._ended_not_gone == cap)
        await asyncio.sleep(0.05)
    assert len(rig.readers) == cap and "ended readers are not gone yet" in caplog.text
    assert all(reader.killed for reader in rig.readers) and pool.stats()["workers"] == 0
    _refused(await pool.read("a", _call()), check_call.NO_WORKER)
    rig.lingers = False
    rig.readers[0].let_go()
    await _until(lambda: len(rig.readers) == cap + 1 and pool.stats()["workers"] == 1)
    for reader in rig.readers[1:cap]:
        reader.let_go()
    await pool.stop()


# --- No reader ------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_with_no_reader_and_no_young_start_a_call_is_refused_at_once_and_the_ones_that_wait_too(monkeypatch):
    monkeypatch.setattr(check_pool, "_RETRY_FIRST_S", 3600.0)
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    held, waits = _ask(pool, "a", _call("held")), _ask(pool, "b", _call("waits"))
    await reader.next_call()
    rig.fails = 99
    reader.end(1)
    _refused(await held, check_call.WORKER_ENDED)
    _refused(await waits, check_call.NO_WORKER)
    _refused(await pool.read("c", _call()), check_call.NO_WORKER)
    assert pool.stats()["workers"] == 0
    await pool.stop()


@pytest.mark.asyncio
async def test_a_call_waits_for_a_successor_that_is_starting(monkeypatch):
    monkeypatch.setattr(check_pool, "_YOUNG_START_S", 600.0)
    pool, rig = await _started(workers=1)
    rig.ready = False
    rig.readers[0].end(-9)
    await _until(lambda: len(rig.readers) == 2)
    assert pool.stats()["workers"] == 0
    asked = _ask(pool, "a")
    await asyncio.sleep(0.02)
    assert not asked.done()
    rig.readers[1].say_ready()
    call_id, _limit, _c = await rig.readers[1].next_call()
    rig.readers[1].answer(call_id)
    assert (await asked).decision.allowed
    await pool.stop()


@pytest.mark.asyncio
async def test_a_start_that_is_no_longer_young_holds_no_call(monkeypatch):
    monkeypatch.setattr(check_pool, "_YOUNG_START_S", 0.03)
    pool, rig = await _started(workers=1)
    rig.ready = False
    rig.readers[0].end(-9)
    await _until(lambda: len(rig.readers) == 2)
    asked = _ask(pool, "a")
    _refused(await asked, check_call.NO_WORKER)
    _refused(await pool.read("a", _call()), check_call.NO_WORKER)
    await pool.stop()


# --- A caller on another loop -----------------------------------------------------------------------------------

class _OtherLoop:
    """A loop on a thread of its own, as the Direct layer's programs have."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._thread.start()

    def ask(self, coro) -> concurrent.futures.Future:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(_WAIT_S)
        self.loop.close()


@pytest.mark.asyncio
async def test_a_call_asked_on_another_loop_is_read_on_the_pools_own_and_answered_there():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    other = _OtherLoop()
    try:
        asked = [other.ask(pool.read(f"s{n % 3}", _call(f"echo {n}"))) for n in range(12)]
        mine = [_ask(pool, f"m{n}", _call(f"mine {n}")) for n in range(4)]
        for _ in range(16):
            call_id, _limit, call = await reader.next_call()
            reader.answer(call_id, Answer(decision=Decision(False, f"Bash denied: {call.tool_input['command']}")))
        for n, one in enumerate(asked):
            answer = await asyncio.wrap_future(one)
            assert answer.decision.reason == f"Bash denied: echo {n}"
        for n, one in enumerate(mine):
            assert (await one).decision.reason == f"Bash denied: mine {n}"
        # One reading in flight a session held across the two loops.
        assert pool.stats()["read"] == 16 and pool.stats()["in_hand"] == 0
    finally:
        other.close()
    await pool.stop()


@pytest.mark.asyncio
async def test_a_caller_on_another_loop_that_goes_away_takes_its_waiting_call_out_of_the_queue():
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    other = _OtherLoop()
    try:
        blocker = _ask(pool, "a")
        block_id, _limit, _c = await reader.next_call()
        ended: list[object] = []

        async def asks() -> None:
            try:
                ended.append(await pool.read("b", _call("gone")))
            except asyncio.CancelledError:
                ended.append("cancelled")
                raise

        gone = other.ask(asks())
        await _until(lambda: "b" in pool._sessions and len(pool._sessions["b"].waiting) == 1)
        gone.cancel()
        await _until(lambda: "b" not in pool._sessions or not pool._sessions["b"].waiting)
        # The caller's own cancel reaches it: it is never answered in its place.
        await _until(lambda: bool(ended))
        assert ended == ["cancelled"]
        reader.answer(block_id)
        await blocker
        await asyncio.sleep(0.02)
        assert reader.calls.empty()
    finally:
        other.close()
    await pool.stop()


@pytest.mark.asyncio
async def test_a_call_of_another_loop_is_refused_when_the_pools_loop_gives_no_answer(monkeypatch, caplog):
    monkeypatch.setattr(check_pool, "_OTHER_LOOP_GRACE_S", 0.05)
    monkeypatch.setattr(check_call, "queue_limit_s", lambda question, limit_s: 0.0)
    pool, _rig = await _started(workers=1, limit_s=0.01)
    never = asyncio.Event()

    async def held(session_id: str, call: Call) -> Answer:
        await never.wait()
        raise AssertionError

    monkeypatch.setattr(pool, "_read", held)
    other = _OtherLoop()
    try:
        with caplog.at_level(logging.ERROR, logger="otodock.check"):
            answer = await asyncio.wrap_future(other.ask(pool.read("a", _call())))
        _refused(answer, check_call.NO_WORKER)
        assert "gave no answer" in caplog.text
    finally:
        other.close()
    monkeypatch.undo()
    await pool.stop()


@pytest.mark.asyncio
async def test_a_pool_that_was_never_started_refuses_every_call():
    pool = Pool(workers=1, limit_s=10.0, launch=_Farm().launch, folders=_FOLDERS)
    _refused(await pool.read("a", _call()), check_call.NO_WORKER)


@pytest.mark.asyncio
async def test_a_pool_whose_loop_is_closed_refuses_every_call():
    other = _OtherLoop()
    pool = Pool(workers=1, limit_s=10.0, launch=_Farm().launch, folders=_FOLDERS)
    assert await asyncio.wrap_future(other.ask(pool.start())) is True
    await asyncio.wrap_future(other.ask(pool.stop()))
    other.close()
    assert pool._loop is not None and pool._loop.is_closed()
    _refused(await pool.read("a", _call()), check_call.NO_WORKER)
    pool.forget("a")


@pytest.mark.asyncio
async def test_a_call_of_another_loop_that_the_pools_loop_drops_is_a_refusal_and_no_cancel(caplog):
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    other = _OtherLoop()
    try:
        blocker = _ask(pool, "a")
        block_id, _limit, _c = await reader.next_call()
        waits = other.ask(pool.read("b", _call("waits")))
        await _until(lambda: "b" in pool._sessions and len(pool._sessions["b"].waiting) == 1)
        handed = [task for task in asyncio.all_tasks() if getattr(task.get_coro(), "__qualname__", "") == "Pool._read"
                  and task is not blocker]
        assert len(handed) == 1
        with caplog.at_level(logging.ERROR, logger="otodock.check"):
            # The pool's own loop drops the call. Nobody cancelled the caller on the other loop.
            handed[0].cancel()
            _refused(await asyncio.wrap_future(waits), check_call.NO_WORKER, _call("waits"))
        assert "dropped a call of another loop (session=b)" in caplog.text
        reader.answer(block_id)
        await blocker
    finally:
        other.close()
    await pool.stop()


@pytest.mark.asyncio
async def test_a_start_that_cannot_begin_is_said_and_counts_as_no_reader(monkeypatch, caplog):
    def no_folders() -> list[str]:
        raise RuntimeError("the check's folders could not be read")

    monkeypatch.setattr(check_worker, "folders", no_folders)
    monkeypatch.setattr(check_call, "NO_WORKER_NOTICE_S", 3600.0)
    rig = _Farm()
    pool = Pool(workers=1, limit_s=10.0, launch=rig.launch)
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        assert await pool.start() is False
    assert "the readers could not be started" in caplog.text and rig.readers == []
    # The pool knows its loop and that no reader lives: a call is refused at once, and the admins' notice is armed.
    assert pool._loop is asyncio.get_running_loop() and pool._none_since is not None and pool._notice is not None
    _refused(await pool.read("a", _call()), check_call.NO_WORKER)
    await pool.stop()


# --- The admins are told --------------------------------------------------------------------------------------

def _told(monkeypatch) -> list[dict]:
    from services.notifications import notification_manager
    told: list[dict] = []

    async def tell(mark, items, **kw):
        told.append({"mark": mark, "items": items, **kw})
        return len(items)

    monkeypatch.setattr(notification_manager, "tell_admins_once", tell)
    return told


@pytest.mark.asyncio
async def test_after_a_minute_with_no_reader_the_admins_are_told_once_until_one_lived_again(monkeypatch, caplog):
    monkeypatch.setattr(check_call, "NO_WORKER_NOTICE_S", 0.05)
    monkeypatch.setattr(check_pool, "_RETRY_FIRST_S", 0.01)
    monkeypatch.setattr(check_pool, "_RETRY_BOUND_S", 0.01)
    told = _told(monkeypatch)
    pool, rig = await _started(workers=1)
    with caplog.at_level(logging.WARNING, logger="otodock.check"):
        rig.fails = 10 ** 6
        rig.readers[0].end(1)
        await _until(lambda: len(told) == 1)
        await asyncio.sleep(0.2)
        assert len(told) == 1
        assert caplog.text.count("no reader lives: every call that needs a reading is refused") == 1
        rig.fails = 0
        await _until(lambda: pool.stats()["workers"] == 1)
        assert "a reader lives again, after" in caplog.text
        rig.fails = 10 ** 6
        rig.readers[-1].end(1)
        await _until(lambda: len(told) == 2)
    first, second = told
    assert first["mark"] == "check_no_reader_told" and first["title"] == check_pool.NOTICE_TITLE
    assert first["source"] == "check" and first["source_id"] == "no-reader" and first["severity"] == "warning"
    ((slot, since, line),) = first["items"]
    assert (slot, line) == ("readers", check_pool.NOTICE_LINE) and since != second["items"][0][1]
    await pool.stop()


@pytest.mark.asyncio
async def test_a_reader_that_is_back_before_the_minute_ends_tells_nobody(monkeypatch):
    told = _told(monkeypatch)
    pool, rig = await _started(workers=1)
    # The successor waits for the row's word, so the row sees the notice armed and then taken back.
    rig.ready = False
    rig.readers[0].end(-9)
    await _until(lambda: pool._notice is not None and len(rig.readers) == 2)
    notice = pool._notice
    assert pool._none_since is not None and not notice.cancelled()
    rig.readers[1].say_ready()
    await _until(lambda: pool.stats()["workers"] == 1)
    assert notice.cancelled() and pool._none_since is None and pool._notice is None
    # And a notice that fired all the same finds a reader and tells nobody.
    pool._tell()
    await asyncio.sleep(0)
    assert told == []
    await pool.stop()


@pytest.mark.asyncio
async def test_the_notice_is_never_sent_while_a_reader_lives(monkeypatch):
    told = _told(monkeypatch)
    pool, _rig = await _started(workers=1)
    # A record of "no reader since" beside a living reader is no state the pool leaves: the notice holds all the same.
    pool._none_since = (asyncio.get_running_loop().time(), "since")
    pool._tell()
    for _ in range(3):
        await asyncio.sleep(0)
    assert told == [] and not [task for task in pool._tasks if task.get_name() == "check:notice"]
    pool._none_since = None
    await pool.stop()


@pytest.mark.asyncio
async def test_a_start_with_no_ready_reader_tells_the_admins_after_the_minute(monkeypatch):
    monkeypatch.setattr(check_call, "NO_WORKER_NOTICE_S", 0.05)
    told = _told(monkeypatch)
    rig = _Farm(ready=False)
    pool = Pool(workers=1, limit_s=10.0, launch=rig.launch, folders=_FOLDERS)
    assert await pool.start(wait_s=0.01) is False
    await _until(lambda: len(told) == 1)
    await pool.stop()


@pytest.mark.asyncio
async def test_the_stop_tells_nobody(monkeypatch):
    monkeypatch.setattr(check_call, "NO_WORKER_NOTICE_S", 0.02)
    told = _told(monkeypatch)
    pool, _rig = await _started(workers=2)
    await pool.stop()
    await asyncio.sleep(0.1)
    assert told == [] and pool._notice is None


@pytest.mark.asyncio
async def test_the_notice_goes_by_the_platforms_own_road_and_the_same_time_is_told_once(monkeypatch):
    from services.notifications import notification_manager
    from storage import database as task_store
    fired: list[dict] = []

    async def fire(**kw):
        fired.append(kw)

    monkeypatch.setattr(notification_manager, "fire_notification", fire)
    task_store.set_platform_setting(check_pool._TOLD_MARK, "")
    pool = Pool(workers=1, limit_s=10.0, launch=_Farm().launch, folders=_FOLDERS)
    await pool._tell_admins("2026-01-01T00:00:00.000001Z")
    await pool._tell_admins("2026-01-01T00:00:00.000001Z")
    assert len(fired) == 1 and fired[0]["scope"] == "admin" and fired[0]["severity"] == "warning"
    assert fired[0]["title"] == check_pool.NOTICE_TITLE and fired[0]["body"] == check_pool.NOTICE_LINE
    await pool._tell_admins("2026-01-02T00:00:00.000001Z")
    assert len(fired) == 2
    assert json.loads(task_store.get_platform_setting(check_pool._TOLD_MARK)) == {
        "readers": "2026-01-02T00:00:00.000001Z"}


@pytest.mark.asyncio
async def test_a_notice_that_cannot_be_sent_is_logged_and_nothing_more(monkeypatch, caplog):
    from services.notifications import notification_manager

    async def failing(*a, **kw):
        raise RuntimeError("no store")

    monkeypatch.setattr(notification_manager, "tell_admins_once", failing)
    pool = Pool(workers=1, limit_s=10.0, launch=_Farm().launch, folders=_FOLDERS)
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        await pool._tell_admins("x")
    assert "the admins were not told" in caplog.text


def test_the_notices_words_are_ones_an_admin_can_act_on():
    for text in (check_pool.NOTICE_TITLE, check_pool.NOTICE_LINE):
        assert "(" not in text and "_" not in text and "reader" not in text and "worker" not in text
    for one in check_pool.NOTICE_LINE.split(". "):
        assert len(one.split()) <= 20, one


# --- A call that cannot cross ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_call_that_cannot_be_framed_is_a_refusal_and_the_reader_stays(monkeypatch, caplog):
    pool, rig = await _started(workers=1)
    real = check_call.pack_call

    def failing(call_id, limit_s, call):
        if call.tool_input["command"] == "cannot cross":
            raise TypeError("a value that does not pickle")
        return real(call_id, limit_s, call)

    monkeypatch.setattr(check_call, "pack_call", failing)
    with caplog.at_level(logging.ERROR, logger="otodock.check"):
        _refused(await pool.read("a", _call("cannot cross")), check_call.FRAME, _call("cannot cross"))
    assert "could not be framed (TypeError, session=a, " in caplog.text and "does not pickle" not in caplog.text
    assert not rig.readers[0].killed and rig.readers[0].calls.empty()
    asked = _ask(pool, "a")
    call_id, _limit, _c = await rig.readers[0].next_call()
    rig.readers[0].answer(call_id)
    assert (await asked).decision.allowed
    await pool.stop()


# --- The allowance --------------------------------------------------------------------------------------------

async def _one(pool: Pool, reader: _Reader, session: str, answer: Answer | None = None,
               call: Call | None = None) -> Answer:
    """One reading that took no processor time, unless ``answer`` says more."""
    asked = _ask(pool, session, call)
    call_id, _limit, _c = await reader.next_call()
    reader.answer(call_id, answer or Answer(decision=Decision(True), cpu_s=0.0, rss_kb=70_000))
    return await asked


@pytest.mark.asyncio
async def test_two_readings_at_the_limit_pause_a_sessions_every_call_that_needs_a_reading(caplog):
    pool, rig = await _started(workers=1, limit_s=0.4)
    reader = rig.readers[0]
    loop = asyncio.get_running_loop()
    late = Answer(failure=check_call.LATE, cpu_s=0.0)
    assert (await _one(pool, reader, "a", late)).failure == check_call.LATE
    with caplog.at_level(logging.WARNING, logger="otodock.check"):
        assert (await _one(pool, reader, "a", late)).failure == check_call.LATE
    # None of the four asks waits on anything: they are refused in the step the pause began in.
    for call in (_call(), _path_call(), Call(check_call.GIT_READ, fc._matrix()["judge"], command="git log"),
                 Call(check_call.PATHS, fc._matrix()["editor"], items=({"text": "/a"}, {"text": "/b"}))):
        _refused(await pool.read("a", call), check_call.PAUSED, call)
    assert reader.calls.empty()
    assert "took 0.8 s of processor, and its calls are refused for 1 s (session=a, " in caplog.text
    # Another session is read meanwhile.
    assert (await _one(pool, reader, "b")).decision.allowed
    # After three limits the session is read again, and starts with a whole allowance.
    paused_until = pool._sessions["a"].paused_until
    await _until(lambda: loop.time() >= paused_until)
    assert (await _one(pool, reader, "a")).decision.allowed
    assert (await _one(pool, reader, "a", late)).failure == check_call.LATE
    assert (await _one(pool, reader, "a")).decision.allowed
    got = pool.stats()
    assert (got["paused"], got["pauses"], got["stopped"]) == (4, 1, 3)
    await pool.stop()


@pytest.mark.asyncio
async def test_a_reading_that_ended_its_reader_counts_a_whole_limit_against_the_session():
    pool, rig = await _started(workers=1, limit_s=10.0)
    for n in range(2):
        await _until(lambda n=n: len(rig.readers) == n + 1 and pool.stats()["workers"] == 1)
        asked = _ask(pool, "a")
        call_id, _limit, _c = await rig.readers[n].next_call()
        rig.readers[n].answer(call_id + 1)
        assert (await asked).failure == check_call.WRONG_ID
    _refused(await pool.read("a", _call()), check_call.PAUSED)
    assert pool._sessions["a"].spent_since(float("-inf")) == 20.0
    assert pool._sessions["a"].paused_until - asyncio.get_running_loop().time() > 29.0
    await pool.stop()


@pytest.mark.asyncio
async def test_readings_under_the_allowance_or_outside_its_window_pause_nobody():
    pool, rig = await _started(workers=1, limit_s=10.0)
    reader = rig.readers[0]
    for _ in range(40):
        assert (await _one(pool, reader, "a")).decision.allowed
    now = asyncio.get_running_loop().time()
    session = pool._sessions["a"]
    # 19.9 s in the last minute is under two limits of ten.
    session.spent.clear()
    session.spent.extend([[now - 30, 10.0], [now - 1, 9.9]])
    assert (await _one(pool, reader, "a")).decision.allowed and session.paused_until < now
    # A reading older than six limits no longer counts.
    session.spent.clear()
    session.spent.extend([[now - 61, 10.0], [now - 2, 9.9]])
    assert (await _one(pool, reader, "a")).decision.allowed and session.paused_until < now
    # And 20.1 s inside the window is over them: the reading that ends then pauses the session.
    session.spent.append([now, 10.2])
    assert (await _one(pool, reader, "a")).decision.allowed
    _refused(await pool.read("a", _call()), check_call.PAUSED)
    await pool.stop()


@pytest.mark.asyncio
async def test_the_allowances_window_is_six_limits_and_not_all_the_pool_keeps():
    # At a limit of five the pool keeps a minute for the queue's order, and the allowance counts thirty seconds.
    pool, rig = await _started(workers=1, limit_s=5.0)
    reader = rig.readers[0]
    now = asyncio.get_running_loop().time()
    session = pool._sessions.setdefault("a", check_pool._Session())
    session.spent.extend([[now - 40, 9.9], [now - 2, 9.9]])
    assert (await _one(pool, reader, "a")).decision.allowed
    assert session.spent[0] == [now - 40, 9.9] and session.paused_until < now
    assert (await _one(pool, reader, "a")).decision.allowed
    # Inside the thirty seconds the same two would be over the allowance of ten.
    session.spent.clear()
    session.spent.extend([[now - 20, 9.9], [now - 2, 9.9]])
    assert (await _one(pool, reader, "a")).decision.allowed
    _refused(await pool.read("a", _call()), check_call.PAUSED)
    await pool.stop()


@pytest.mark.asyncio
async def test_the_allowance_follows_the_limit_an_install_sets():
    # At a limit of twenty seconds one honest reading of fifteen spends no session's allowance.
    pool, rig = await _started(workers=1, limit_s=20.0)
    reader = rig.readers[0]
    now = asyncio.get_running_loop().time()
    session = pool._sessions.setdefault("a", check_pool._Session())
    session.spent.extend([[now - 100, 15.0], [now - 50, 15.0]])
    assert (await _one(pool, reader, "a")).decision.allowed and session.paused_until < now
    session.spent.append([now, 10.0])
    assert (await _one(pool, reader, "a")).decision.allowed
    assert session.paused_until - asyncio.get_running_loop().time() > 59.0
    assert pool._kept_s == 120.0
    await pool.stop()


@pytest.mark.asyncio
async def test_a_sessions_calls_that_wait_as_its_pause_begins_are_refused_paused():
    pool, rig = await _started(workers=1, limit_s=10.0)
    reader = rig.readers[0]
    session = pool._sessions.setdefault("a", check_pool._Session())
    session.spent.append([asyncio.get_running_loop().time(), 10.0])
    first = _ask(pool, "a", _call("first"))
    call_id, _limit, _c = await reader.next_call()
    waits = [_ask(pool, "a", _call(f"w{n}")) for n in range(3)]
    other = _ask(pool, "b", _call("other"))
    await asyncio.sleep(0)
    reader.answer(call_id, Answer(failure=check_call.LATE))
    assert (await first).failure == check_call.LATE
    for n, one in enumerate(waits):
        _refused(await one, check_call.PAUSED, _call(f"w{n}"))
    call_id, _limit, call = await reader.next_call()
    assert call.tool_input["command"] == "other"
    reader.answer(call_id)
    assert (await other).decision.allowed
    await pool.stop()


@pytest.mark.asyncio
async def test_a_paused_sessions_call_that_needs_no_reading_gets_the_checks_own_answer(monkeypatch):
    pool, _rig = await _started(workers=1, limit_s=10.0)
    monkeypatch.setattr(check_pool, "_reader", pool.read)
    session = pool._sessions.setdefault("a", check_pool._Session())
    session.paused_until = asyncio.get_running_loop().time() + 3600
    paused = await check_pool.read("a", _call())
    _refused(paused, check_call.PAUSED)
    unread = Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="TodoWrite", tool_input={"todos": []})
    answer = await check_pool.read("a", unread)
    assert answer.failure == "" and answer.decision.allowed
    over = _call("x" * (check_call.COMMAND_MAX_BYTES + 1))
    assert (await check_pool.read("a", over)).decision == Decision(False, check_call.sentence(check_call.SIZE, "Bash"))
    await pool.stop()


@pytest.mark.asyncio
async def test_the_times_of_a_sessions_last_three_stopped_readings_are_kept_and_decide_nothing():
    pool, rig = await _started(workers=1, limit_s=10.0)
    reader = rig.readers[0]
    loop = asyncio.get_running_loop()
    stopped = (Answer(failure=check_call.LATE), Answer(failure=check_call.MEMORY))
    times = []
    for n in range(5):
        # Each in a session's own time: the allowance of this row's session is set aside.
        pool._sessions.setdefault("a", check_pool._Session()).spent.clear()
        pool._sessions["a"].paused_until = float("-inf")
        before = loop.time()
        assert (await _one(pool, reader, "a", stopped[n % 2])).failure
        times.append((before, loop.time()))
    assert (await _one(pool, reader, "a")).decision.allowed
    assert (await _one(pool, reader, "a", Answer(failure=check_call.RAISED))).failure == check_call.RAISED
    kept = list(pool._sessions["a"].stopped_at)
    assert len(kept) == 3 and kept == sorted(kept)
    for at, (before, after) in zip(kept, times[2:], strict=True):
        assert before <= at <= after
    # A reading the check itself failed, and one that was read, are no stopped readings.
    assert pool.stats()["stopped"] == 5
    assert (await _one(pool, reader, "b")).decision.allowed and not pool._sessions["b"].stopped_at
    await pool.stop()


# --- What an admin sees ---------------------------------------------------------------------------------------

_MARK = "a-text-no-log-may-hold-7c1e"


@pytest.mark.asyncio
async def test_no_log_line_of_the_pool_holds_a_calls_text_and_each_says_whose_it_is(monkeypatch, caplog):
    monkeypatch.setattr(check_call, "queue_limit_s", lambda question, limit_s: 0.03)
    monkeypatch.setattr(check_pool, "_RETRY_FIRST_S", 0.01)
    calls = {
        "Bash": _call(f"echo {_MARK}"),
        "apply_patch": Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="apply_patch",
                            tool_input={"command": f"*** Begin Patch\n*** Add File: {_MARK}\n*** End Patch"}),
        "SomeNewTool": Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="SomeNewTool",
                            tool_input={"note": _MARK, "more": _MARK * 2, "count": 3}),
        "git_read": Call(check_call.GIT_READ, fc._matrix()["judge"], tool_name="", command=f"git log {_MARK}"),
        "named": Call(check_call.ACCESS, fc._matrix()["editor"],
                      tool_name=f"mcp__a__b\ncheck: a line of {_MARK}" + "z" * 100_000, tool_input={"note": "n"}),
        "paths": Call(check_call.PATHS, fc._matrix()["editor"],
                      items=({"text": f"/workspace/{_MARK}"}, {"text": f"~/{_MARK}", "writing": True})),
    }
    with caplog.at_level(logging.DEBUG, logger="otodock.check"):
        pool, rig = await _started(workers=1, limit_s=0.05)
        for name, call in calls.items():
            reader = rig.readers[-1]
            # Said by the reader itself, then a wait past the queue's limit, then the outer bound.
            asked = _ask(pool, name, call)
            call_id, _limit, _c = await reader.next_call()
            waits = _ask(pool, f"{name}-waits", call)
            _refused(await waits, check_call.BUSY, call)
            reader.answer(call_id, Answer(failure=check_call.LATE, cpu_s=0.0))
            assert (await asked).failure == check_call.LATE
            _refused(await pool.read(name, call), check_call.LATE, call)
            await _until(lambda: pool.stats()["workers"] == 1)
        for name, call in calls.items():
            reader = rig.readers[-1]
            for wrong in ("id", "frame", "end", "memory"):
                asked = _ask(pool, f"{name}-{wrong}", call)
                call_id, _limit, _c = await reader.next_call()
                if wrong == "id":
                    reader.answer(call_id + 7)
                elif wrong == "frame":
                    reader.say(_MARK.encode())
                elif wrong == "memory":
                    reader.answer(call_id, Answer(decision=Decision(False), cpu_s=0.01, rss_kb=300_000))
                else:
                    reader.end(1)
                assert (await asked).failure or wrong == "memory"
                await _until(lambda reader=reader: rig.readers[-1] is not reader and pool.stats()["workers"] == 1)
                reader = rig.readers[-1]
        real, cannot = check_call.pack_call, {id(call) for call in calls.values()}

        def failing(call_id, limit_s, call):
            if id(call) in cannot:
                raise TypeError("a value that does not pickle")
            return real(call_id, limit_s, call)

        monkeypatch.setattr(check_call, "pack_call", failing)
        for name, call in calls.items():
            _refused(await pool.read(f"{name}-cannot", call), check_call.FRAME, call)
        await pool.stop()
    lines = [record.getMessage() for record in caplog.records if record.name == "otodock.check"]
    assert len(lines) >= 6 * len(calls)
    assert not [line for line in lines if "\n" in line or "zzz" in line or len(line) > 300]
    assert not [line for line in lines if _MARK in line]
    assert not [line for line in lines if re.search(r"[0-9a-f]{12,}", line)]
    refused = [line for line in lines if "session=" in line]
    for name, call in calls.items():
        who = (f"agent={call.context.agent}, person={call.context.username}, {check_call.kind_of(call)}, "
               f"chars={check_pool._chars(call)})")
        assert [line for line in refused if f"session={name}, {who}" in line], name
        assert [line for line in refused if f"session={name}-waits, {who}" in line and "waited" in line], name
        assert [line for line in refused if f"session={name}-cannot, {who}" in line and "framed" in line], name
    for needle in ("a reading was refused (late, 0.00 s of processor, ", "did not answer in", "waited 0 s for a reader",
                   "answered with no frame of this call and is ended (wrong_id, ",
                   "answered with no frame of this call and is ended (frame, ", "ended by itself with a call in hand",
                   "after a reading, over twice its start, and is replaced", "could not be framed (TypeError, "):
        assert [line for line in lines if needle in line], needle


def test_a_log_line_says_how_long_the_text_was_that_the_check_reads():
    ctx = fc._matrix()["editor"]

    def access(tool: str, tool_input) -> int:
        return check_pool._chars(Call(check_call.ACCESS, ctx, tool_name=tool, tool_input=tool_input))

    assert access("Bash", {"command": "ls -la", "description": "x" * 50}) == 6
    assert access("Write", {"file_path": "/workspace/a.md", "content": "x" * 5000}) == 15
    assert access("SomeNewTool", {"a": "xx", "b": "yyy", "c": 4, "d": ["zzzz"]}) == 5
    assert access("Bash", {}) == 0 and access("Bash", "no object") == 0 and access("Bash", None) == 0
    assert check_pool._chars(Call(check_call.GIT_READ, ctx, command="git log")) == 7
    items = ({"text": "/workspace/a"}, {"text": "~/b"}, {"text": 5}, {})
    assert check_pool._chars(Call(check_call.PATHS, ctx, items=items)) == 15


@pytest.mark.asyncio
async def test_a_session_with_every_waiting_place_taken_is_said_once_a_minute(caplog):
    pool, rig = await _started(workers=1)
    asked = [_ask(pool, "a") for _ in range(1 + check_call.SESSION_WAITING_MAX)]
    await asyncio.sleep(0)
    with caplog.at_level(logging.WARNING, logger="otodock.check"):
        for _ in range(50):
            _refused(await pool.read("a", _call(_MARK)), check_call.BUSY, _call(_MARK))
        assert caplog.text.count("64 calls of one session wait") == 1 and _MARK not in caplog.text
        pool._sessions["a"].full_said -= check_pool._FULL_SAID_EVERY_S
        await pool.read("a", _call())
        assert caplog.text.count("64 calls of one session wait") == 2
    assert pool.stats()["busy"] == 51 and pool.stats()["waiting"] == 64 and pool.stats()["in_hand"] == 1
    await pool.stop()
    for one in asked:
        assert (await one).failure == check_call.NO_WORKER


@pytest.mark.asyncio
async def test_the_health_block_counts_what_the_pool_did(monkeypatch):
    monkeypatch.setattr(check_pool, "_RETRY_FIRST_S", 0.01)
    rig = _Farm(fails=1)
    pool = Pool(workers=1, limit_s=0.05, launch=rig.launch, folders=_FOLDERS)
    assert pool.stats()["workers"] == 0 and pool.stats()["no_reader_s"] == 0.0
    assert await pool.start() is True
    reader = rig.readers[0]
    for cpu_s, failure in ((0.0, ""), (0.0, ""), (0.0, check_call.MEMORY), (0.0, check_call.RAISED)):
        asked = _ask(pool, "a")
        call_id, _limit, _c = await reader.next_call()
        reader.answer(call_id, Answer(failure=failure, decision=None if failure else Decision(True), cpu_s=cpu_s))
        await asked
    _refused(await pool.read("b", _call()), check_call.LATE)
    await _until(lambda: pool.stats()["workers"] == 1)
    asked = _ask(pool, "c")
    call_id, _limit, _c = await rig.readers[1].next_call()
    rig.readers[1].answer(call_id + 1)
    await asked
    await _until(lambda: pool.stats()["workers"] == 1)
    asked = _ask(pool, "d")
    await rig.readers[2].next_call()
    rig.readers[2].end(-9)
    await asked
    await _until(lambda: pool.stats()["workers"] == 1)
    got = pool.stats()
    assert got["reader_mb"] == 70_000 // 1024
    assert {key: got[key] for key in ("workers", "workers_set", "limit_s", "in_hand", "waiting", "read", "late",
                                      "memory", "raised", "busy", "paused", "pauses", "stopped", "no_worker",
                                      "no_frame", "worker_ended", "ended_by_itself", "replaced", "failed_starts",
                                      "no_reader_s")} == {
        "workers": 1, "workers_set": 1, "limit_s": 0.05, "in_hand": 0, "waiting": 0, "read": 2, "late": 1,
        "memory": 1, "raised": 1, "busy": 0, "paused": 0, "pauses": 0, "stopped": 4, "no_worker": 0,
        "no_frame": 1, "worker_ended": 1, "ended_by_itself": 1, "replaced": 3, "failed_starts": 1,
        "no_reader_s": 0.0}
    assert got["dearest_s"] == 0.05 and got["longest_wait_s"] >= 0.0
    assert set(got) == {"workers", "workers_set", "limit_s", "reader_mb", "in_hand", "waiting", "read", "late", "memory",
                        "raised", "busy", "paused", "pauses", "stopped", "no_worker", "no_frame", "worker_ended",
                        "ended_by_itself", "replaced", "failed_starts", "dearest_s", "longest_wait_s",
                        "no_reader_s"}
    assert all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in got.values())
    rig.fails = 10 ** 6
    rig.readers[-1].end(1)
    await _until(lambda: pool.stats()["workers"] == 0 and pool.stats()["no_reader_s"] > 0.0)
    await pool.stop()


@pytest.mark.asyncio
async def test_the_health_block_says_the_largest_of_the_readers_memory_after_their_last_reading():
    pool, rig = await _started(workers=2)
    assert pool.stats()["reader_mb"] == 70_000 // 1024
    asked = _ask(pool, "a")
    await _until(lambda: any(not reader.calls.empty() for reader in rig.readers))
    reader = next(reader for reader in rig.readers if not reader.calls.empty())
    call_id, _limit, _c = await reader.next_call()
    reader.answer(call_id, Answer(decision=Decision(True), rss_kb=96 * 1024))
    await asked
    assert pool.stats()["reader_mb"] == 96
    await pool.stop()
    assert pool.stats()["reader_mb"] == 0


# --- The stop -------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_stop_ends_every_reader_and_refuses_what_waits_and_what_a_reader_holds():
    pool, rig = await _started(workers=2)
    held = [_ask(pool, "a", _call("a")), _ask(pool, "b", _call("b"))]
    await _until(lambda: sum(r.calls.qsize() for r in rig.readers) == 2)
    waits = _ask(pool, "c", _call("c"))
    await asyncio.sleep(0)
    await pool.stop()
    for asked, command in ((held[0], "a"), (held[1], "b"), (waits, "c")):
        _refused(await asked, check_call.NO_WORKER, _call(command))
    assert all(reader.killed for reader in rig.readers) and len(rig.readers) == 2
    _refused(await pool.read("d", _call()), check_call.NO_WORKER)
    assert pool._tasks == set()


@pytest.mark.asyncio
async def test_a_pool_stopped_before_its_first_start_ran_refuses_at_once():
    """The starts never ran, so nothing took back what they had counted: the
    stop itself is what refuses, and no call waits for a reader that will
    never come."""
    rig = _Farm()
    pool = Pool(workers=2, limit_s=10.0, launch=rig.launch, folders=_FOLDERS)
    pool._loop = asyncio.get_running_loop()
    pool._fill()
    await pool.stop()
    assert rig.readers == [] and pool._young == 2
    _refused(await asyncio.wait_for(pool.read("a", _call()), _WAIT_S), check_call.NO_WORKER)


@pytest.mark.asyncio
async def test_the_stop_ends_a_reader_that_is_still_starting():
    rig = _Farm(ready=False)
    pool = Pool(workers=2, limit_s=10.0, launch=rig.launch, folders=_FOLDERS)
    started = asyncio.ensure_future(pool.start())
    await _until(lambda: len(rig.readers) == 2)
    await pool.stop()
    started.cancel()
    assert all(reader.killed for reader in rig.readers)


# --- The sessions' records ------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_sessions_kept_readings_grow_with_the_time_kept_and_not_with_its_rate():
    """The loop sums a session's record for every call: five thousand
    readings in a few seconds leave no more entries than seconds."""
    pool, _rig = await _started(workers=1, limit_s=10.0)
    loop = asyncio.get_running_loop()
    began = loop.time()
    for n in range(5000):
        job = check_pool._Job("a", _call(), loop.time(), loop.create_future())
        pool._sessions.setdefault("a", check_pool._Session()).in_flight = True
        pool._finish(job, Answer(decision=Decision(True)), 0.001)
        assert job.future.result().decision.allowed and not pool._sessions["a"].in_flight, n
    session = pool._sessions["a"]
    assert len(session.spent) <= int(loop.time() - began) + 1
    assert session.spent_since(float("-inf")) == pytest.approx(5.0)
    assert pool.stats()["read"] == 5000
    await pool.stop()


def test_a_sessions_record_keeps_a_sum_a_second_and_a_pause_starts_a_new_one():
    session = check_pool._Session()
    for n in range(300):
        session.charge(100.0 + n / 100, 0.01, 60.0)
    assert [when for when, _cpu in session.spent] == [100.0, 101.0, 102.0]
    assert session.spent_since(0.0) == pytest.approx(3.0) and session.spent_since(101.0) == pytest.approx(2.0)
    # A pause that ends at 102.5, inside the last entry's second: what was spent before it is no part of
    # the entry after it.
    session.counted_from = 102.5
    session.charge(102.6, 0.5, 60.0)
    session.charge(102.7, 0.25, 60.0)
    assert list(session.spent)[-2:] == [[102.0, pytest.approx(1.0)], [102.6, 0.75]]
    assert session.spent_since(session.counted_from) == 0.75
    # What is older than the time kept goes.
    session.charge(170.0, 1.0, 60.0)
    assert [when for when, _cpu in session.spent] == [170.0]

@pytest.mark.asyncio
async def test_a_session_that_ended_is_forgotten_and_one_with_a_reading_in_hand_when_it_ends(monkeypatch):
    pool, rig = await _started(workers=1)
    reader = rig.readers[0]
    asked = _ask(pool, "a")
    call_id, _limit, _c = await reader.next_call()
    pool.forget("a")
    assert "a" in pool._sessions
    reader.answer(call_id)
    await asked
    pool.forget("a")
    pool.forget("never seen")
    assert pool._sessions == {}
    monkeypatch.setattr(check_pool, "_SESSIONS_SWEPT_PAST", 3)
    now = asyncio.get_running_loop().time()
    for n in range(6):
        one = pool._sessions.setdefault(f"old{n}", check_pool._Session())
        one.spent.append([now - pool._kept_s - 1, 1.0])
    asked = _ask(pool, "fresh")
    call_id, _limit, _c = await reader.next_call()
    reader.answer(call_id)
    await asked
    assert set(pool._sessions) == {"fresh"}
    await pool.stop()


# --- The module's own pool -------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_servers_start_asks_for_the_readers_the_install_sets_and_serves_when_it_fails(monkeypatch, caplog):
    import config
    import startup
    asked: list[dict] = []

    async def started(**settings) -> bool:
        asked.append(settings)
        return True

    monkeypatch.setattr(check_pool, "start", started)
    await startup._boot_check_pool()
    assert asked == [{"workers": config.COMMAND_CHECK_WORKERS, "limit_s": config.COMMAND_CHECK_LIMIT_S}]

    async def failing(**_settings) -> bool:
        raise RuntimeError("no process could be started")

    monkeypatch.setattr(check_pool, "start", failing)
    with caplog.at_level(logging.ERROR, logger="otodock"):
        await startup._boot_check_pool()
    assert "the command check's readers did not start (continuing)" in caplog.text


def test_a_test_that_boots_the_server_starts_no_real_reader():
    """The suite's stand-ins for the pool's start and stop are in every
    other module's rows: a lifespan client leaves the suite's reader as it
    found it."""
    conftest = (PROXY_DIR / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert "def _no_real_readers_at_boot(monkeypatch):" in conftest
    assert 'monkeypatch.setattr(check_pool, "start", _the_suites_reader_stands)' in conftest
    assert 'monkeypatch.setattr(check_pool, "stop", _nothing_to_stop)' in conftest
    # In this module the real two are in place.
    assert check_pool.start.__name__ == "start" and check_pool.stop.__name__ == "stop"

@pytest.mark.asyncio
async def test_the_servers_pool_is_started_once_and_its_stop_refuses_every_call(monkeypatch):
    rig = _Farm()
    made: list[Pool] = []

    def pool_of(**kw) -> Pool:
        made.append(Pool(launch=rig.launch, folders=_FOLDERS, **kw))
        return made[-1]

    monkeypatch.setattr(check_pool, "Pool", pool_of)
    monkeypatch.setattr(check_pool, "_reader", None)
    monkeypatch.setattr(check_pool, "_pool", None)
    assert check_pool.stats() == {"workers": 0}
    check_pool.forget_session("a")
    assert await check_pool.start(workers=2, limit_s=4.0) is True
    with pytest.raises(RuntimeError):
        await check_pool.start(workers=2, limit_s=4.0)
    await _until(lambda: check_pool.stats()["workers"] == 2)
    assert made[0]._limit_s == 4.0 and len(made) == 1
    asked = asyncio.ensure_future(check_pool.read("a", _call()))
    await _until(lambda: any(not r.calls.empty() for r in rig.readers))
    reader = next(r for r in rig.readers if not r.calls.empty())
    call_id, limit_s, _c = await reader.next_call()
    reader.answer(call_id)
    assert limit_s == 4.0 and (await asked).decision.allowed
    check_pool.forget_session("a")
    assert made[0]._sessions == {}
    await check_pool.stop()
    await check_pool.stop()
    assert check_pool._reader is None and check_pool._pool is None
    _refused(await check_pool.read("a", _call()), check_call.NO_WORKER)


@pytest.mark.asyncio
async def test_a_reader_of_a_server_out_of_reach_starts_without_the_settings_files_values(monkeypatch):
    """Where the server took itself out of reach of /proc, its reader's
    environment holds no value config.env holds as it stands there, and the
    mark that has the reader take itself out too. A setting the environment
    gives another value stays, as do the reader's own marks. Elsewhere the
    reader gets the server's environment whole."""
    import config
    from core import host_os
    monkeypatch.setattr(config, "_file_cfg", {"JWT_SECRET": "from-the-file", "AGENTS_DIR": "/srv/in-the-file"})
    monkeypatch.setenv("JWT_SECRET", "from-the-file")
    monkeypatch.setenv("AGENTS_DIR", "/srv/in-the-environment")
    started: list[dict[str, str]] = []

    async def start(*_args, env, **_kw):
        started.append(env)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    for reach in (True, False):
        monkeypatch.setattr(host_os, "out_of_reach", lambda reach=reach: reach)
        started.clear()
        await check_pool.launch_reader()
        env = started[0]
        assert ("JWT_SECRET" in env) is not reach and env.get(check_call.OUT_OF_REACH_ENV) == ("1" if reach else None)
        assert env["AGENTS_DIR"] == "/srv/in-the-environment" and env[check_call.WORKER_ENV] == "1"


def test_a_reader_of_a_server_out_of_reach_keeps_the_servers_folders(monkeypatch):
    """The folders are read from the environment alone: where config.env
    names them too, as an install from source's unit gives them, a reader
    of a server out of reach is still handed them, as the server resolved
    them."""
    import config
    held = {key: str(value) for key, value in config.ENVIRONMENT_ONLY}
    assert set(held) == {"PLATFORM_DATA_DIR", "PLATFORM_CONFIG_DIR"}
    monkeypatch.setattr(config, "_file_cfg", {**held, "JWT_SECRET": "from-the-file"})
    for key, value in held.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("JWT_SECRET", "from-the-file")
    env = check_pool.reader_environment(out_of_reach=True)
    assert {key: env.get(key) for key in held} == held and "JWT_SECRET" not in env


"""The command check behind real reader processes (the fixture
``real_check_pool``): the door answers as the check does, each call gets its
own answer, and a reader that stops answering or ends is a refusal and is
replaced. A row holds a real reader still with the system's own stop signal,
so no row needs a line that is slow to read."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal

import pytest

from auth import check_call, path_policy
from auth.check_call import Call
from core import check_pool
from tests._check_reader import RealPool
from tests.auth import test_floor_corpus as fc

# The rows wait for real processes by the clock, far longer than a full box needs.
pytestmark = pytest.mark.timeout(900)

_COMMANDS = ("ls -la", "rm -rf /", "cat /etc/shadow", "git status && echo done", "cat workspace/a.md > /tmp/b.md",
             "curl https://example.com/a -o a.md")


@pytest.fixture(autouse=True)
def _both_readers_ready(real_check_pool):
    """A row before this one may have ended a reader: each row starts with
    both ready, however long a full box takes to start the successor."""
    real_check_pool.until(lambda: len(real_check_pool.pids()) == 2)


def _bash(command: str, place: str = "editor") -> Call:
    return Call(check_call.ACCESS, fc._matrix()[place], tool_name="Bash", tool_input={"command": command})


def _same_as_the_check(call: Call, answer) -> None:
    want, plan = path_policy.check_tool_access(call.tool_name, call.tool_input, call.context, cwd=call.cwd)
    assert answer.failure == "" and answer.path_decision(call.tool_name, call.tool_input) == want
    assert answer.new_plan_file == plan


@pytest.mark.asyncio
async def test_the_door_answers_from_real_readers_as_the_check_does(real_check_pool):
    assert check_pool._reader == real_check_pool.read and len(real_check_pool.pids()) == 2
    for place in ("editor", "viewer", "admin-agent", "judge", "remote-windows-editor"):
        for command in _COMMANDS:
            call = _bash(command, place)
            _same_as_the_check(call, await check_pool.read("s", call))
        for tool, tool_input in (("Read", {"file_path": f"/workspace/{fc.AGENT}/a.md"}),
                                 ("Write", {"file_path": "/workspace/a.md", "content": "a"}),
                                 ("Glob", {"pattern": "/workspace/**/*.md"})):
            call = Call(check_call.ACCESS, fc._matrix()[place], tool_name=tool, tool_input=tool_input)
            _same_as_the_check(call, await check_pool.read("s", call))
    answer = await check_pool.read("s", Call(check_call.GIT_READ, fc._matrix()["judge"], command="git push"))
    assert answer.failure == "" and answer.refusal


@pytest.mark.asyncio
async def test_many_sessions_at_once_each_get_their_own_answer(real_check_pool):
    calls = [(f"session-{n % 8}", _bash(f"echo {n}" if n % 3 else "rm -rf /")) for n in range(64)]
    answers = await asyncio.gather(*(check_pool.read(session, call) for session, call in calls))
    for (_session, call), answer in zip(calls, answers, strict=True):
        _same_as_the_check(call, answer)
    assert sum(answer.decision.allowed for answer in answers) == len([n for n in range(64) if n % 3])


@pytest.mark.asyncio
async def test_an_input_of_megabytes_crosses_and_is_answered(real_check_pool):
    content = "a line of a file\n" * (8 * 1024 * 1024 // 17)
    call = Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="Write",
                tool_input={"file_path": "/workspace/a.md", "content": content})
    _same_as_the_check(call, await check_pool.read("s", call))


@pytest.mark.asyncio
async def test_a_real_reader_that_stops_answering_is_ended_at_the_outer_bound_and_replaced(real_check_pool):
    before = real_check_pool.pids()
    for pid in before:
        os.kill(pid, signal.SIGSTOP)
    with real_check_pool.limit(0.2):
        answer = await check_pool.read("stopped", _bash("ls"))
    assert answer == check_call.closed(_bash("ls"), check_call.LATE)
    real_check_pool.until(lambda: len(real_check_pool.pids()) == 2 and set(real_check_pool.pids()) != set(before))
    for pid in before:
        if pid in real_check_pool.pids():
            os.kill(pid, signal.SIGCONT)
    call = _bash("ls")
    _same_as_the_check(call, await check_pool.read("stopped", call))


@pytest.mark.asyncio
async def test_a_real_reader_that_ends_while_idle_is_replaced_and_no_call_is_refused(real_check_pool):
    before = real_check_pool.pids()
    os.kill(before[0], signal.SIGKILL)
    real_check_pool.until(lambda: len(real_check_pool.pids()) == 2 and before[0] not in real_check_pool.pids())
    for n in range(8):
        call = _bash(f"echo {n}")
        _same_as_the_check(call, await check_pool.read(f"s{n}", call))


@pytest.mark.asyncio
async def test_a_real_reader_that_ends_with_a_call_in_hand_is_a_refusal(real_check_pool):
    before = real_check_pool.pids()
    for pid in before:
        os.kill(pid, signal.SIGSTOP)
    asked = asyncio.ensure_future(check_pool.read("held", _bash("ls")))
    await asyncio.sleep(0)
    # The pool has given the call to one of the two held readers: no time is waited for it.
    real_check_pool.until(lambda: real_check_pool.pool.stats()["in_hand"] == 1)
    assert not asked.done()
    for pid in before:
        os.kill(pid, signal.SIGKILL)
    assert await asked == check_call.closed(_bash("ls"), check_call.WORKER_ENDED)
    real_check_pool.until(lambda: len(real_check_pool.pids()) == 2 and not set(real_check_pool.pids()) & set(before))
    call = _bash("ls")
    _same_as_the_check(call, await check_pool.read("held", call))


@pytest.mark.asyncio
async def test_the_pool_runs_its_real_readers_on_the_servers_own_kind_of_loop(tmp_path):
    """The server's loop is uvloop's: its child processes, pipes and timers
    are that loop's own, so the pool's rules are asked there too."""
    import uvloop
    pool = RealPool(tmp_path, new_loop=uvloop.new_event_loop)
    try:
        assert type(pool.loop).__module__.startswith("uvloop")
        pool.until(lambda: len(pool.pids()) == 2)
        calls = [(f"s{n % 4}", _bash(f"echo {n}" if n % 2 else "rm -rf /")) for n in range(24)]
        for (_session, call), answer in zip(calls, await asyncio.gather(*(pool.read(s, c) for s, c in calls)),
                                            strict=True):
            _same_as_the_check(call, answer)
        before = pool.pids()
        os.kill(before[0], signal.SIGKILL)
        pool.until(lambda: len(pool.pids()) == 2 and before[0] not in pool.pids())
        stopped = pool.pids()
        for pid in stopped:
            os.kill(pid, signal.SIGSTOP)
        with pool.limit(0.2):
            assert await pool.read("stopped", _bash("ls")) == check_call.closed(_bash("ls"), check_call.LATE)
        for pid in stopped:
            # The pool ended the one that held the call: the other is still stopped.
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        pool.until(lambda: len(pool.pids()) == 2 and not set(pool.pids()) & set(stopped))
        call = _bash("ls")
        _same_as_the_check(call, await pool.read("stopped", call))
        assert pool.pool.stats()["late"] == 1 and pool.pool.stats()["workers"] == 2
    finally:
        pool.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["asyncio", "uvloop"])
async def test_a_frame_written_to_a_real_reader_that_is_gone_is_a_refusal_on_each_kind_of_loop(
        tmp_path, monkeypatch, caplog, kind):
    """A write to a process that has ended raises a broken pipe on asyncio's
    loop and another error on uvloop, the server's: both are a reader that
    ended by itself."""
    import uvloop

    async def held_back(self, worker) -> None:
        await worker.process.wait()     # the watcher sees the end and replaces nothing: the exchange meets it

    monkeypatch.setattr(check_pool.Pool, "_watch", held_back)
    pool = RealPool(tmp_path, workers=1, new_loop=uvloop.new_event_loop if kind == "uvloop" else asyncio.new_event_loop)
    try:
        worker = pool.pool._workers[0]
        os.kill(worker.process.pid, signal.SIGKILL)
        pool.until(lambda: worker.process.returncode is not None)
        call = _bash("ls")

        async def hand_over():
            loop = asyncio.get_running_loop()
            job = check_pool._Job("s", call, loop.time(), loop.create_future())
            pool.pool._sessions.setdefault("s", check_pool._Session()).in_flight = True
            return await pool.pool._exchange(worker, job), job.future.result()

        with caplog.at_level("ERROR", logger="otodock.check"):
            keep, answer = pool._on_loop(hand_over())
        assert keep is False and answer == check_call.closed(call, check_call.WORKER_ENDED)
        assert f"reader {worker.process.pid} ended by itself with a call in hand (signal SIGKILL, session=s, " \
            in caplog.text
        assert pool.pool.stats()["ended_by_itself"] == 1
    finally:
        pool.close()


@pytest.mark.asyncio
async def test_a_reader_of_a_server_out_of_reach_with_its_folders_in_config_env_is_taken_in(tmp_path, monkeypatch):
    """An install from source may name its data and settings folders in
    config.env, which its unit hands the server: a reader the server starts
    out of reach then judges in the server's own folders, is taken in and
    answers."""
    from pathlib import Path

    import config
    from core import host_os
    (tmp_path / "agents").symlink_to(config.AGENTS_DIR, target_is_directory=True)
    held = {"PLATFORM_DATA_DIR": str(tmp_path), "PLATFORM_CONFIG_DIR": str(tmp_path)}
    (tmp_path / "config.env").write_text("".join(f"{key}={value}\n" for key, value in held.items()))
    for key, value in held.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(config, "_file_cfg", held)
    monkeypatch.setattr(config, "ENVIRONMENT_ONLY", tuple((key, Path(value)) for key, value in held.items()))
    monkeypatch.setattr(host_os, "out_of_reach", lambda: True)
    pool = check_pool.Pool(workers=1, limit_s=10.0, launch=check_pool.launch_reader)
    try:
        assert await pool.start(60.0), "no reader was taken in"
        answer = await pool.read("s-folders", Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="Bash",
                                                  tool_input={"command": "ls"}))
        assert answer.failure == "" and answer.decision.allowed
    finally:
        await pool.stop()


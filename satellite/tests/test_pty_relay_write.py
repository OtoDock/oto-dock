"""The machine's PTY relay: input buffering and the terminal's life.

The master fd is non-blocking, so a paste larger than the kernel PTY buffer
into a child that isn't reading yet hits partial writes / EAGAIN; the relay
must buffer and flush the remainder instead of dropping it (a dropped tail
breaks bracketed-paste framing and loses injected prompts — the delegate-wake
bug). Its life: a terminate takes down the child's whole group, a resize
reaches the PTY, a second close is no second exit, a spawn with no ``TERM``
gets one, and a program that is not there fails the spawn with no fd left.
Unix-only: exercises the real ``pty_relay`` backend.
"""

from __future__ import annotations

import asyncio
import fcntl
import os
import struct
import sys
import termios

import pytest

if sys.platform == "win32":  # pragma: no cover - unix backend under test
    pytest.skip("unix pty backend", allow_module_level=True)

from satellite.terminal.pty_relay import spawn_pty

_ENV = {"TERM": "xterm-256color", "PATH": os.environ.get("PATH", "/usr/bin:/bin")}


@pytest.mark.asyncio
async def test_large_write_survives_busy_child():
    child = (
        "import os,sys,time,tty\n"
        "tty.setraw(0)\n"
        "sys.stdout.write('READY');sys.stdout.flush()\n"
        "time.sleep(0.7)\n"
        "n=0\n"
        "while n < 200000:\n"
        "    n += len(os.read(0, 65536))\n"
        "sys.stdout.write('GOT:%d:END' % n);sys.stdout.flush()\n"
    )
    out = bytearray()
    proc = spawn_pty([sys.executable, "-u", "-c", child], env=_ENV,
                     on_output=out.extend)
    try:
        for _ in range(100):
            if b"READY" in bytes(out):
                break
            await asyncio.sleep(0.05)
        assert b"READY" in bytes(out)
        proc.write(b"x" * 200000)
        for _ in range(160):
            if b"GOT:200000:END" in bytes(out):
                break
            await asyncio.sleep(0.05)
        assert b"GOT:200000:END" in bytes(out)
    finally:
        proc.terminate()
        await asyncio.sleep(0.2)


async def _until(predicate, tries: int = 100) -> bool:
    for _ in range(tries):
        if predicate():
            return True
        await asyncio.sleep(0.05)
    return predicate()


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.asyncio
async def test_a_terminate_takes_down_a_long_child_and_reports_the_exit_once():
    """The child is its group's leader: a terminate signals the group, so a
    background job it started ends with it, and on_exit hears one end."""
    out, exits = bytearray(), []
    # The job ignores a hang-up: only the group's signal ends it.
    proc = spawn_pty(["/bin/sh", "-c", "trap '' HUP; sleep 60 & echo BG:$!; wait"], env=_ENV,
                     on_output=out.extend, on_exit=exits.append)
    assert await _until(lambda: b"BG:" in bytes(out) and b"\n" in bytes(out).split(b"BG:", 1)[1])
    background = int(bytes(out).split(b"BG:", 1)[1].split()[0])
    assert _alive(background)
    proc.terminate()
    assert await _until(lambda: len(exits) == 1)
    assert await _until(lambda: not _alive(background))
    proc.close()
    await asyncio.sleep(0.2)
    assert len(exits) == 1


@pytest.mark.asyncio
async def test_a_resize_reaches_the_pty():
    proc = spawn_pty(["/bin/sh", "-c", "sleep 30"], env=_ENV, on_output=lambda _d: None)
    try:
        proc.resize(33, 101)
        rows, cols, _x, _y = struct.unpack("HHHH", fcntl.ioctl(
            proc.master_fd, termios.TIOCGWINSZ, struct.pack("HHHH", 0, 0, 0, 0)))
        assert (rows, cols) == (33, 101) == (proc.rows, proc.cols)
    finally:
        proc.terminate()
        await asyncio.sleep(0.2)
    proc.resize(10, 10)   # after the close: nothing, no error
    assert (proc.rows, proc.cols) == (33, 101)


@pytest.mark.asyncio
async def test_a_spawn_with_no_term_gets_one():
    out = bytearray()
    proc = spawn_pty(["/bin/sh", "-c", "echo TERM=$TERM; sleep 5"],
                     env={"PATH": _ENV["PATH"]}, on_output=out.extend)
    try:
        assert await _until(lambda: b"TERM=xterm-256color" in bytes(out))
    finally:
        proc.terminate()
        await asyncio.sleep(0.2)


def test_a_missing_program_fails_the_spawn_and_leaves_no_fd(tmp_path):
    before = set(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None

    async def _spawn():
        spawn_pty([str(tmp_path / "no-such-program")], env=_ENV, on_output=lambda _d: None)

    with pytest.raises(FileNotFoundError):
        asyncio.run(_spawn())
    if before is not None:
        assert set(os.listdir("/proc/self/fd")) <= before

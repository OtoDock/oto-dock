"""The suite's reader for the command check, and a real one for the rows
that need a process.

Production reads every call in a worker process (``core/check_pool.py``).
The suite reads in the test's own thread, through the same frame: the call
is packed and unpacked, read, and its answer packed and unpacked. So every
row that asks the hook's decision proves what crosses, and a field of the
context or of the answer that does not cross fails where it is used.

``tests/conftest.py`` installs it for every test process. A row that needs
real workers installs its own reader and puts this one back.

``Reader`` starts one real reader process with its folders in a tree of the
row's own, and ``reader_probe`` runs a row's script in a process that stands
as a reader after its warm-up. ``RealPool`` is the server's own pool with
real readers that judge paths in the suite's own folders (the fixture
``real_check_pool`` of ``tests/conftest.py``). All wait by the clock with a
long bound: a full box makes a reader slow, never wrong.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import fcntl
import functools
import itertools
import json
import os
import select
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from auth import check_call, check_worker
from auth.check_call import Answer, Call
from core import check_pool
from tests._paths import PROXY_DIR

_ids = itertools.count(1)
_LIMIT_S = 10.0
#: How long a row waits for a real process, by the clock. Far past what a
#: reader needs on a full box: a row that meets it has a reader that hangs.
#: A module whose rows wait this long sets its own ``pytest.mark.timeout``.
PROCESS_WAIT_S = 300.0

#: The check's own files: every reader a call's text passes through.
CHECK_FILES = (
    "auth/check_call.py", "auth/check_paths.py", "auth/git_reads.py", "auth/path_policy.py",
    *sorted(path.relative_to(PROXY_DIR).as_posix() for path in (PROXY_DIR / "auth").glob("path_shell*.py")),
    "services/path_policy_v2.py", "services/path_roles.py", "core/events/tool_roles.py", "core/placement.py",
    "auth/security_context.py", "auth/roles.py",
)


def _tree_file(module: str) -> str:
    """A module's file as a path from ``proxy/``, or ``""`` for one that is no file of the tree."""
    path = PROXY_DIR.joinpath(*module.split("."))
    for file in (path.with_suffix(".py"), path / "__init__.py"):
        if file.is_file():
            return file.relative_to(PROXY_DIR).as_posix()
    return ""


def _imported_by(rel: str) -> set[str]:
    """The tree's files that ``rel`` imports, at its top or inside a function."""
    found: set[str] = set()
    for node in ast.walk(ast.parse((PROXY_DIR / rel).read_text(encoding="utf-8"))):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = [node.module, *(f"{node.module}.{alias.name}" for alias in node.names)]
        found.update(file for file in map(_tree_file, names) if file)
    return found


#: The check's road: its own files and every file of the tree they import. A
#: reading runs code of each, so a stop can land in any of them.
ROAD = tuple(sorted(set(CHECK_FILES).union(*(_imported_by(rel) for rel in CHECK_FILES))))


async def read_in_thread(session_id: str, call: Call) -> Answer:
    """One call through the whole boundary, with no process and no limit."""
    call_id = next(_ids)
    got_id, _limit_s, sent = check_call.unpack_call(check_call.pack_call(call_id, _LIMIT_S, call))
    back_id, answer = check_call.unpack_answer(check_call.pack_answer(got_id, check_call.read_or_refuse(sent)))
    if back_id != call_id:
        return Answer(failure=check_call.WRONG_ID)
    return answer


def reader_env(tree: Path, **more: str) -> dict[str, str]:
    """The environment of a real reader whose settings and folders stand in
    ``tree``: this process's own, with the reader's mark and this process's
    module path."""
    env = {**os.environ, "PLATFORM_CONFIG_DIR": str(tree), "PLATFORM_DATA_DIR": str(tree),
           check_call.WORKER_ENV: "1", "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    env.update(more)
    return env


def tree_state(tree: Path) -> list[tuple[str, int, bytes]]:
    """Every path under ``tree`` with its mode and, for a file, its bytes."""
    return sorted((path.relative_to(tree).as_posix(), path.lstat().st_mode,
                   path.read_bytes() if path.is_file() and not path.is_symlink() else b"")
                  for path in tree.rglob("*"))


class Reader:
    """One real reader process (``python -m auth.check_worker``)."""

    def __init__(self, tree: Path, *, env: dict[str, str] | None = None, wait_ready: bool = True) -> None:
        self._log = tempfile.TemporaryFile()
        self.process = subprocess.Popen(
            [sys.executable, "-m", "auth.check_worker"], cwd=PROXY_DIR, env=env or reader_env(tree),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self._log)
        self.ready: dict[str, Any] = json.loads(self.frame()) if wait_ready else {}

    def _take(self, size: int, deadline: float) -> bytes:
        assert self.process.stdout is not None
        fd, got = self.process.stdout.fileno(), b""
        while len(got) < size:
            if not select.select([fd], [], [], max(0.0, deadline - time.monotonic()))[0]:
                self.process.kill()
                raise AssertionError(f"a reader did not answer in {PROCESS_WAIT_S:.0f} s: {self.said()[-800:]}")
            piece = os.read(fd, size - len(got))
            if not piece:
                raise EOFError(f"a reader ended (exit code {self.process.wait(timeout=PROCESS_WAIT_S)}): "
                               f"{self.said()[-800:]}")
            got += piece
        return got

    def frame(self) -> bytes:
        """The next frame the reader wrote."""
        deadline = time.monotonic() + PROCESS_WAIT_S
        (size,) = check_worker.HEAD.unpack(self._take(check_worker.HEAD.size, deadline))
        return self._take(size, deadline)

    def send(self, body: bytes) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(check_worker.frame(body))
        self.process.stdin.flush()

    def ask(self, call: Call, limit_s: float = _LIMIT_S) -> tuple[int, int, Answer]:
        """The id sent, the id that came back, and the answer."""
        call_id = next(_ids)
        self.send(check_call.pack_call(call_id, limit_s, call))
        back_id, answer = check_call.unpack_answer(self.frame())
        return call_id, back_id, answer

    def said(self) -> str:
        """What the reader wrote to its error stream so far."""
        self._log.seek(0)
        return self._log.read().decode("utf-8", "replace")

    def close(self) -> int:
        """The reader's exit code after its input ended."""
        if self.process.stdin is not None and not self.process.stdin.closed:
            self.process.stdin.close()
        try:
            return self.process.wait(timeout=PROCESS_WAIT_S)
        except subprocess.TimeoutExpired:
            self.process.kill()
            raise

    def kill(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
            self.process.wait(timeout=PROCESS_WAIT_S)
        for stream in (self.process.stdin, self.process.stdout):
            if stream is not None and not stream.closed:
                stream.close()
        self._log.close()


_PROBE_HEAD = """
import importlib.util, json, sys
# The probe stands as a reader: the mark is in its environment, and the
# settings also ask for the main module's name.
sys.modules["__main__"].__spec__ = importlib.util.find_spec("auth.check_worker")
from auth import check_call, check_worker
check_worker.load_settings()
out = {}
"""


def once_a_run(tmp_path_factory: Any, name: str, make: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """``make()``'s answer, made once for a whole run: the suite's worker
    processes share it through a file of the run's own folder, so a probe
    of many seconds runs in one of them."""
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        return make()
    path = tmp_path_factory.getbasetemp().parent / name
    with open(f"{path}.lock", "w", encoding="ascii") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.is_file():
            path.write_text(json.dumps(make()), encoding="utf-8")
        made: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        return made


def reader_probe(script: str, tree: Path, **env: str) -> dict[str, Any]:
    """Run ``script`` in a new process that stands as a reader, its settings
    loaded as a reader loads them. The script fills ``out`` (plain data) and
    calls ``check_worker.warm_up()`` itself where it wants one. ``out`` comes
    back, with what the process wrote to its error stream as ``"said"``."""
    done = subprocess.run(
        [sys.executable, "-c", _PROBE_HEAD + script + "\nprint(json.dumps(out))\n"], cwd=PROXY_DIR,
        env=reader_env(tree, **env), capture_output=True, text=True, timeout=PROCESS_WAIT_S, check=False)
    assert done.returncode == 0, done.stderr[-2000:]
    out: dict[str, Any] = json.loads(done.stdout.strip().splitlines()[-1])
    out["said"] = done.stderr
    return out



class RealPool:
    """The server's pool with real readers, on a loop of its own thread, so
    one pool serves every row of a module whatever loop the row runs on.

    Its readers judge paths in the suite's own folders: their settings stand
    in ``tree``, whose ``agents`` folder is a link to the suite's. A row that
    moves ``config.AGENTS_DIR`` does not use it."""

    def __init__(self, tree: Path, *, workers: int = 2, limit_s: float = 10.0,
                 new_loop: Callable[[], asyncio.AbstractEventLoop] = asyncio.new_event_loop) -> None:
        import config
        (tree / "agents").symlink_to(config.AGENTS_DIR, target_is_directory=True)
        self.loop = new_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="check-pool-of-the-suite", daemon=True)
        self._thread.start()
        launch = functools.partial(check_pool.launch_reader, PLATFORM_CONFIG_DIR=str(tree),
                                   PLATFORM_DATA_DIR=str(tree))
        self.pool = self._on_loop(self._make(workers, limit_s, launch))
        assert self._on_loop(self.pool.start(PROCESS_WAIT_S)), "no real reader was ready"

    @staticmethod
    async def _make(workers: int, limit_s: float, launch: Any) -> check_pool.Pool:
        return check_pool.Pool(workers=workers, limit_s=limit_s, launch=launch)

    def _on_loop(self, coro: Any) -> Any:
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(PROCESS_WAIT_S)

    async def read(self, session_id: str, call: Call) -> Answer:
        """The pool's answer, awaited from the row's own loop: the pool
        itself hands a call of another loop to its own."""
        return await self.pool.read(session_id, call)

    @contextlib.contextmanager
    def limit(self, limit_s: float) -> Iterator[None]:
        """The readings' limit for the rows inside, then the one before."""
        before, self.pool._limit_s = self.pool._limit_s, limit_s
        try:
            yield
        finally:
            self.pool._limit_s = before

    def pids(self) -> list[int]:
        """The ready readers' process ids."""
        return [worker.process.pid for worker in list(self.pool._workers)]

    def until(self, holds: Callable[[], bool]) -> None:
        """Wait, by the clock, until ``holds()``."""
        deadline = time.monotonic() + PROCESS_WAIT_S
        while not holds():
            assert time.monotonic() < deadline, "the pool did not get there"
            time.sleep(0.01)

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._on_loop(self.pool.stop())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(PROCESS_WAIT_S)
        self.loop.close()

"""The command check's reader process: ``python -m auth.check_worker``.

The server starts it as its own child (``core/check_pool.py``), in the
server's folder and environment. It reads one framed call at a time from
its standard input, reads it under a limit of its own processor seconds
(``guarded_read``), and writes the answer to a descriptor of its own. It
opens no connection and starts no thread.

Before it serves it loads the settings as its server did, with nothing
written and nothing said (``config.CHECK_WORKER``), and asks one call of
each branch of the check (``warm_up``), so every module a reading loads is
loaded: a stop never lands inside an import. Then it sets a wall on its own
memory (``set_wall``) and says it is ready, with the folders it judges paths
in: the server ends a reader whose folders are not its own.

Every failure is a refusal. A reading past its limit answers ``late``, one
that meets the wall ``memory``, one that raises ``raised``
(``check_call.read_or_refuse``). A frame that cannot be read ends the
process: the server answers the call it held as a refusal and starts
another reader. Otherwise the process ends when its input ends, or when
its server ends it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import logging
import os
import resource
import signal
import struct
import sys
import threading
import time
from types import FrameType
from typing import Any, BinaryIO

from auth import check_call
from auth.check_call import Answer, Call
from core.events import tool_roles

logger = logging.getLogger("otodock.check")

#: A frame is its length as four bytes, little end first, then its body.
HEAD = struct.Struct("<I")
#: How many times an answer carries its call's input at most: a path
#: question's result holds the path as its access path, its reference and
#: its place under the folder (``auth/check_paths.py``).
INPUT_COPIES = 3
#: What a frame holds past the input it carries: the call's other fields
#: and its context, an answer's keys and numbers (``frame_max_bytes``).
FRAME_SLACK_BYTES = 1024 * 1024
#: How far the reader lowers its own priority: two readers at full work
#: then never take a core from the server, the database or an engine.
_NICE = 10
#: A limit past this is no limit a server of this tree asks for.
_LIMIT_MAX_S = 3600.0
#: Where the system keeps this process's score for its memory killer.
_OOM_SCORE_FILE = "/proc/self/oom_score_adj"
#: A warm-up line as PowerShell is handed one encoded: ``Get-ChildItem
#: .\a.txt``. A literal, so the codec that decodes it is loaded by the
#: check's own reading of that line and by nothing else of the warm-up.
_ENCODED_LINE = "RwBlAHQALQBDAGgAaQBsAGQASQB0AGUAbQAgAC4AXABhAC4AdAB4AHQA"
#: The process's exit code after a frame it could not read.
EXIT_FRAME = 3
#: After a limit that fired, one more shot this long later for as long as
#: the reading runs: a raise that Python dropped (it landed in a finalizer
#: or in a callback of the collector) is raised again.
_AGAIN_S = 0.25


class _Late(BaseException):
    """The limit's signal, raised into the reading. No ``Exception``: no
    handler on the check's road catches it."""


_reading = False
_fired = False


def _on_timer(_signum: int, _frame: FrameType | None) -> None:
    # Raised only while a reading runs: a signal that arrives as one ends is
    # dropped, never carried into the next call. A limit that fired is
    # marked, so the call is refused whatever becomes of this raise, and one
    # more shot is armed in case Python drops it.
    global _fired
    if _reading:
        _fired = True
        signal.setitimer(signal.ITIMER_PROF, _AGAIN_S)
        raise _Late


def guarded_read(call: Call, limit_s: float) -> Answer:
    """The check's answer to ``call`` under ``limit_s`` seconds of this
    process's own processor time, one shot: a reading past it is stopped
    where it stands and answers ``late``. A reading whose limit fired
    answers ``late`` also where Python dropped the raise and the reading
    went on to an answer of its own. Every answer leaves sealed
    (``check_call.sealed``), with what the reading cost.

    On the process's main thread alone: a signal's handler runs there, so
    only a reading there can be stopped. Asked anywhere else, or with a
    limit that is none, it refuses and reads nothing.

    The time a reading waits for a processor or a disk is not counted: the
    server's own bound by the clock ends such a reader. The handler stays
    installed after the call: it does nothing outside a reading.
    """
    global _reading, _fired
    if threading.current_thread() is not threading.main_thread():
        logger.error("check: a guarded reading was asked off the main thread")
        return check_call.closed(call, check_call.RAISED)
    if not 0 < limit_s <= _LIMIT_MAX_S:
        logger.error("check: a guarded reading was asked with no limit")
        return check_call.closed(call, check_call.RAISED)
    if signal.getsignal(signal.SIGPROF) is not _on_timer:
        signal.signal(signal.SIGPROF, _on_timer)
    started = time.process_time()
    _fired = False
    try:
        try:
            _reading = True
            signal.setitimer(signal.ITIMER_PROF, limit_s)
            answer = check_call.read_or_refuse(call)
        finally:
            _reading = False
            signal.setitimer(signal.ITIMER_PROF, 0)
    except _Late:
        # Again, and first: a shot on the first line of the block above
        # skips it, and the stopped reading's frames are released only when
        # this handler ends. No shot may land after that.
        _reading = False
        signal.setitimer(signal.ITIMER_PROF, 0)
        answer = Answer(failure=check_call.LATE)
    if _fired:
        answer = Answer(failure=check_call.LATE)
    return dataclasses.replace(check_call.sealed(call, answer),
                               cpu_s=round(time.process_time() - started, 4), rss_kb=rss_kb())


# --- The process's own memory -------------------------------------------------

def _statm(field: int) -> int:
    """A field of ``/proc/self/statm`` in bytes, or 0 where the system has
    no such file."""
    try:
        with open("/proc/self/statm", encoding="ascii") as fh:
            return int(fh.read().split()[field]) * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError):
        return 0


def rss_kb() -> int:
    """This process's resident memory, in KiB."""
    return _statm(1) // 1024


def set_wall() -> int:
    """The wall on this process's memory: its own address space now and
    ``check_call.MEMORY_WALL_EXTRA_BYTES`` more, as a limit it cannot raise
    again. A lower limit that already stands is kept. The wall in bytes, or
    0 where the system does not say how large the process is: then the
    server's bound by the clock alone ends a reading that grows."""
    own = _statm(0)
    if not own:
        return 0
    wall = own + check_call.MEMORY_WALL_EXTRA_BYTES
    for standing in resource.getrlimit(resource.RLIMIT_AS):
        if standing != resource.RLIM_INFINITY:
            wall = min(wall, standing)
    resource.setrlimit(resource.RLIMIT_AS, (wall, wall))
    return wall


def _step_back() -> None:
    """A lower priority, and a higher score for the system's memory killer:
    a machine short of a processor or of memory takes it from a reader
    before the server, the database or a session."""
    with contextlib.suppress(OSError):
        os.nice(_NICE)
    with contextlib.suppress(OSError, ValueError):
        with open(_OOM_SCORE_FILE, "r+", encoding="ascii") as fh:
            # Only upward: a score the system already set higher stays.
            if int(fh.read().strip()) < check_call.OOM_SCORE_ADJ:
                fh.seek(0)
                fh.write(str(check_call.OOM_SCORE_ADJ))


def out_of_reach() -> bool:
    """Out of reach of ``/proc`` where its server is (``check_call.OUT_OF_REACH_ENV``),
    before it reads config.env and after its own score is written: from here
    on its ``/proc`` files are root's. A failure is logged, as the server's
    is. True when set."""
    if os.environ.get(check_call.OUT_OF_REACH_ENV) != "1":
        return False
    from core import host_os
    try:
        host_os.take_out_of_reach()
    except (OSError, AttributeError):
        logger.warning("the reader could not take itself out of reach of /proc", exc_info=True)
        return False
    return True


# --- The start ----------------------------------------------------------------

def load_settings() -> None:
    """The settings as the server read them. Their notes were said at the
    server's own start: a reader's import says none again."""
    with contextlib.redirect_stderr(io.StringIO()):
        import config  # noqa: F401


#: What the warm-up hands a declared tool, by the kind of payload the check
#: reads of it: each text is one a branch of that kind has a turn for.
_WARM_PATHS = (
    "/workspace/a.md", "/knowledge/shared/a.md", "/config/checks/a.json",
    # A session's own store and its own home, under an engine's state folder.
    "/workspace/.claude/projects/a/b.jsonl", "/workspace/.codex/own/warm-up-home/sessions/a.jsonl",
    "C:\\Users\\warm\\a.md",
)
_WARM_LINES = {
    tool_roles.POSIX: ("ls -la workspace && cat ~/a.md > /tmp/b.md",
                       "curl https://ex\u00e4mple.com/a -o a.md && ssh warm@10.0.0.1 ls"),
    tool_roles.POWERSHELL: ("Get-ChildItem C:\\Users\\warm; Remove-Item .\\a.txt",
                            f"powershell -EncodedCommand {_ENCODED_LINE}"),
}
_WARM_TEXTS = {
    tool_roles.FILE_PATH: _WARM_PATHS,
    tool_roles.SEARCH_PATH: ("/workspace",),
    tool_roles.PATCH: ("*** Begin Patch\n*** Update File: workspace/a.md\n*** Move to: workspace/b.md\n@@\n-a\n+b\n"
                       "*** End Patch",),
    tool_roles.URL: ("https://example.com/a", "https://ex\u00e4mple.com/a", "http://[::1]:8400/a"),
}


def _warm_inputs() -> list[tuple[str, dict[str, Any]]]:
    """A call for every tool of the vocabulary and every text of its kind,
    and one for a tool the vocabulary does not hold. The list follows the
    vocabulary: a tool added there is warmed with no edit here."""
    inputs: list[tuple[str, dict[str, Any]]] = []
    for name in tool_roles.TOOL_ROLES:
        kind = tool_roles.payload_of(name)
        lines = _WARM_LINES.get(tool_roles.dialect_of(name), _WARM_LINES[tool_roles.POSIX])
        texts = lines if kind == tool_roles.COMMAND else _WARM_TEXTS.get(kind, ())
        key = tool_roles.PAYLOAD_KEYS[kind][0] if texts else ""
        inputs += [(name, {key: text}) for text in texts] or [(name, {})]
        if tool_roles.role_of(name) == tool_roles.GLOB:
            inputs.append((name, {tool_roles.PAYLOAD_KEYS[tool_roles.GLOB_PATTERN][0]: "/workspace/**/*.md"}))
    unknown = "a-tool-the-vocabulary-does-not-hold"
    inputs += [(unknown, {"note": "a"}), (unknown, {tool_roles.SHELL_PAYLOAD_KEYS[0]: "ls"})]
    return inputs


def _warm_calls() -> list[Call]:
    """One call of each branch of the check, in places of the session kinds
    it tells apart. What they ask is of no account: each loads what its
    branch imports at a first call."""
    from auth import roles
    from auth.security_context import SecurityContext
    from core import placement
    from core.placement import PlacementCapabilities

    def stand_in(role: str, **more: Any) -> SecurityContext:
        # A place no session runs in: it carries no agent's tool limits.
        return SecurityContext(**{"role": role, "username": "warm", "agent": "warm-up", "is_admin_agent": False,
                                  **more})

    def paired(os_name: str, home: str) -> PlacementCapabilities:
        return PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="warm", label="warm", os=os_name,
                                     home_dir=home, agents_dir=f"{home}/.oto-dock/agents", os_user="warm")

    local = stand_in(roles.EDITOR)
    linux = stand_in(roles.EDITOR, placement=paired("linux", "/home/warm"))
    windows = stand_in(roles.EDITOR, placement=paired("windows", "C:/Users/warm"))
    admin = stand_in(roles.ADMIN, is_admin_agent=True)
    outside = stand_in(roles.VIEWER, username="", session_scope="agent", principal="external",
                       external_channel="phone", external_id="warm", external_home="/caller")
    calls = [Call(check_call.ACCESS, place, tool_name=tool, tool_input=tool_input, cwd="/workspace")
             for place in (local, linux, windows, admin, outside) for tool, tool_input in _warm_inputs()]
    calls.append(Call(check_call.GIT_READ, local, command="git log --no-textconv -1"))
    for place in (local, linux, windows):
        items = ({"text": "/workspace/a.md"}, {"text": "~/a.md", "writing": True})
        calls.append(Call(check_call.PATH, place, items=items[:1]))
        calls.append(Call(check_call.PATHS, place, items=items))
        # A hook's path with a first look under the agents' folder, in each of its two kinds.
        for first_look in ("agent", "agents"):
            calls.append(Call(check_call.PATH, place,
                              items=({"text": "warm-up/workspace/a.md", "first_look": first_look},)))
    return calls


def warm_up() -> bool:
    """Ask one call of each branch, so no later reading loads a module.
    Whether every one of them got the check's own answer: a branch that
    fails here fails at its calls too, each a refusal."""
    whole = True
    for call in _warm_calls():
        whole = not check_call.read_or_refuse(call).failure and whole
    return whole


def folders() -> list[str]:
    """The folders this process judges paths in, read once at the check's
    import. The server compares them with its own."""
    from auth import path_policy
    return [str(path_policy._AGENTS_DIR), str(path_policy._PROXY_DIR), str(path_policy._HOME),
            str(path_policy._PLANS_DIR)]


# --- The frames ---------------------------------------------------------------

def frame_max_bytes() -> int:
    """The longest frame either end takes: the largest request the routes
    accept (``config.MAX_JSON_BODY_BYTES``) ``INPUT_COPIES`` times, as an
    answer in UTF-8 takes no more bytes for a text than the request that
    brought it, and ``FRAME_SLACK_BYTES``. Both ends read it from the same
    settings, a reader once it has loaded its own (``load_settings``)."""
    import config
    return INPUT_COPIES * config.MAX_JSON_BODY_BYTES + FRAME_SLACK_BYTES


def read_frame(stream: BinaryIO) -> bytes | None:
    """One frame's body, or None at the stream's end. A frame cut short or
    past ``frame_max_bytes`` raises ``ValueError``."""
    head = stream.read(HEAD.size)
    if not head:
        return None
    if len(head) < HEAD.size:
        raise ValueError("a frame's length was cut short")
    (size,) = HEAD.unpack(head)
    if size > frame_max_bytes():
        raise ValueError("a frame past the longest one")
    body = stream.read(size)
    if len(body) < size:
        raise ValueError("a frame was cut short")
    return body


def frame(body: bytes) -> bytes:
    """``body`` as one frame."""
    if len(body) > frame_max_bytes():
        raise ValueError("a frame past the longest one")
    return HEAD.pack(len(body)) + body


def _refused(call: Call, answer: Answer, failure: str) -> Answer:
    """``failure``'s refusal of ``call``, at what the reading cost."""
    return dataclasses.replace(check_call.closed(call, failure), cpu_s=answer.cpu_s, rss_kb=answer.rss_kb)


def _answer_frame(call_id: int, call: Call, answer: Answer, asked_bytes: int) -> bytes:
    """An answer's frame. One that cannot be made (a value of the check's
    answer that is no plain data, no memory left for it, which the wall's
    own failure says) is a refusal, and one past the longest frame is
    refused as too long to check. Each is said in one line with the call's
    kind and sizes, never its text."""
    kind = f"{check_call.kind_of(call)}, asked in {asked_bytes} bytes"
    try:
        body = check_call.pack_answer(call_id, answer)
    except (TypeError, ValueError, MemoryError, RecursionError) as exc:
        logger.warning("check: an answer could not be made (%s, %s)", type(exc).__name__, kind)
        failure = check_call.MEMORY if isinstance(exc, MemoryError) else check_call.RAISED
        return frame(check_call.pack_answer(call_id, _refused(call, answer, failure)))
    longest = frame_max_bytes()
    if len(body) > longest:
        logger.warning("check: an answer of %d bytes is past the longest frame of %d and is refused as too "
                       "long (%s)", len(body), longest, kind)
        del body
        return frame(check_call.pack_answer(call_id, _refused(call, answer, check_call.SIZE)))
    return frame(body)


def _say_new_modules(known: set[str]) -> None:
    """A reading that loaded a module is said in the log, by the modules'
    names alone: the warm-up lacks its branch, and a stop could land inside
    such an import."""
    if len(sys.modules) == len(known):
        return
    new = sorted(set(sys.modules) - known)
    known.update(new)
    logger.warning("check: a reading loaded %d modules after the warm-up: %s", len(new), ", ".join(new[:8]))


def serve(calls: BinaryIO, answers: BinaryIO) -> None:
    """Answer every call of ``calls`` until its end. A frame that is no
    call's ends the process: nothing is read from a stream this reader can
    no longer follow."""
    known = set(sys.modules)
    while True:
        try:
            body = read_frame(calls)
            if body is None:
                return
            call_id, limit_s, call = check_call.unpack_call(body)
        except Exception as exc:  # noqa: BLE001  # the class alone: an error's words can quote what was read
            logger.error("check: a call's frame could not be read (%s)", type(exc).__name__)
            raise SystemExit(EXIT_FRAME) from None
        asked_bytes = len(body)
        del body
        try:
            answer = guarded_read(call, limit_s)
        except MemoryError:
            answer = check_call.closed(call, check_call.MEMORY)
        try:
            answers.write(_answer_frame(call_id, call, answer, asked_bytes))
            answers.flush()
        except BrokenPipeError:
            return
        del call, answer
        _say_new_modules(known)


def own_answers() -> BinaryIO:
    """The stream the answers leave by: a descriptor of their own, taken
    from the standard output, which from here on is the error stream. So
    whatever an import or a reading prints goes to the server's log, never
    between two frames."""
    answers = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    return answers


def main() -> None:
    answers = own_answers()
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING,
                        format=f"%(levelname)s %(name)s[reader {os.getpid()}]: %(message)s")
    if os.environ.get(check_call.WORKER_ENV) != "1":
        raise SystemExit("auth.check_worker is started by the server alone")
    # A reader ends when its input ends or when its server ends it. A stop
    # sent to the server's whole group is the server's to act on: its
    # readers answer until its planned stop ends them.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    _step_back()
    out_of_reach()
    load_settings()
    warm = warm_up()
    # After the warm-up: the wall leaves room for what the check loads, and
    # holds what one reading may take.
    wall = set_wall()
    ready = {"ready": True, "warm": warm, "pid": os.getpid(), "rss_kb": rss_kb(), "wall": wall,
             "folders": folders()}
    answers.write(frame(json.dumps(ready).encode("ascii")))
    answers.flush()
    serve(sys.stdin.buffer, answers)


if __name__ == "__main__":
    main()

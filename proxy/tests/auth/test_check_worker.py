"""The command check's reader process (``auth/check_worker.py``): the
guarded reading and its limit, the frames, the wall, and a real reader's
start: what it loads, that it writes and says nothing, and that every
failure is a refusal."""

from __future__ import annotations

import ast
import dataclasses
import inspect
import io
import math
import os
import re
import resource
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from auth import check_call, check_paths, check_worker, path_policy
from auth.check_call import Answer, Call, Decision
from core.events import tool_roles
from tests._check_reader import (
    CHECK_FILES,
    PROCESS_WAIT_S,
    ROAD,
    Reader,
    once_a_run,
    reader_env,
    reader_probe,
    tree_state,
)
from tests._paths import PROXY_DIR
from tests.auth import test_floor_corpus as fc

# The rows with a real process wait for it by the clock, far longer than a full box needs.
pytestmark = pytest.mark.timeout(900)

_NOTE_LINE = "OTODOCK_METRICS_TOKEN=short\n"


def _ctx(place: str = "editor"):
    return fc._matrix()[place]


def _bash(command: str, place: str = "editor") -> Call:
    return Call(check_call.ACCESS, _ctx(place), tool_name="Bash", tool_input={"command": command})


def _every_question() -> list[Call]:
    ctx = _ctx()
    items = ({"text": "/workspace/a"}, {"text": "/workspace/b", "writing": True})
    return [_bash("ls"), Call(check_call.ACCESS, ctx, tool_name="Read", tool_input={"file_path": "/workspace/a"}),
            Call(check_call.GIT_READ, ctx, tool_name="Bash", command="git log"),
            Call(check_call.PATH, ctx, items=items[:1]), Call(check_call.PATHS, ctx, items=items)]


def _spin(_call: Call) -> Answer:
    while True:
        sum(range(2000))


def _spin_past_every_handler(_call: Call) -> Answer:
    while True:
        try:
            sum(range(2000))
        except Exception:  # noqa: BLE001  # the row's point: a handler of everything an error is does not hold the stop
            continue


def _allows_nothing(call: Call, answer: Answer, failure: str) -> None:
    assert answer == check_call.sealed(call, answer) and answer.failure == failure
    assert answer.decision is None or not answer.decision.allowed
    assert answer.refusal or call.question != check_call.GIT_READ
    assert len(answer.results) == len(call.items)
    assert not any(result["allowed"] or result["role_allowed"] for result in answer.results)


# --- The guarded reading -------------------------------------------------------------------------------------

def test_the_suite_reads_on_its_main_thread():
    assert threading.current_thread() is threading.main_thread()


def test_a_guarded_reading_gives_the_checks_own_answer_and_what_it_cost():
    for place, ctx in fc._matrix().items():
        for tool, tool_input in (("Bash", {"command": "ls -la"}), ("Bash", {"command": "rm -rf /"}),
                                 ("Read", {"file_path": "/workspace/a.md"}),
                                 ("Write", {"file_path": "/workspace/a.md", "content": "a"})):
            call = Call(check_call.ACCESS, ctx, tool_name=tool, tool_input=tool_input)
            answer = check_worker.guarded_read(call, 10.0)
            want, plan = path_policy.check_tool_access(tool, tool_input, ctx)
            assert answer.failure == "" and answer.path_decision(tool, tool_input) == want, (place, tool)
            assert answer.new_plan_file == plan and answer.cpu_s >= 0 and answer.rss_kb > 0
    assert signal.getitimer(signal.ITIMER_PROF)[0] == 0


@pytest.mark.parametrize("slow", [_spin, _spin_past_every_handler])
def test_a_reading_past_its_limit_is_stopped_and_refused_and_the_next_is_read(monkeypatch, slow):
    with monkeypatch.context() as patched:
        patched.setattr(check_call, "read", slow)
        for call in _every_question():
            answer = check_worker.guarded_read(call, 0.2)
            _allows_nothing(call, answer, check_call.LATE)
            assert 0.15 <= answer.cpu_s < 30
            assert signal.getitimer(signal.ITIMER_PROF)[0] == 0 and check_worker._reading is False
    call = _bash("ls")
    assert check_worker.guarded_read(call, 0.2).path_decision("Bash", call.tool_input).allowed


def test_the_limits_signal_is_no_error_a_handler_of_errors_holds():
    assert issubclass(check_worker._Late, BaseException) and not issubclass(check_worker._Late, Exception)


def test_the_limits_signal_outside_a_reading_is_dropped():
    check_worker.guarded_read(_bash("ls"), 10.0)
    assert signal.getsignal(signal.SIGPROF) is check_worker._on_timer and check_worker._reading is False
    check_worker._on_timer(signal.SIGPROF, None)
    os.kill(os.getpid(), signal.SIGPROF)
    assert sum(range(5000)) > 0
    call = _bash("ls")
    assert check_worker.guarded_read(call, 10.0).failure == ""


def test_the_limits_signal_inside_a_reading_stops_it(monkeypatch):
    def signalled(_call: Call) -> Answer:
        os.kill(os.getpid(), signal.SIGPROF)
        for _ in range(10_000_000):
            pass
        return Answer(decision=Decision(True))

    monkeypatch.setattr(check_call, "read", signalled)
    call = _bash("ls")
    _allows_nothing(call, check_worker.guarded_read(call, 60.0), check_call.LATE)


# --- A limit whose raise Python drops ----------------------------------------------------------------------------
# Python drops a raise that lands in a finalizer or in a callback of its collector, and goes on.

def _works(seconds: float) -> None:
    until = time.process_time() + seconds
    while time.process_time() < until:
        sum(range(2000))


class _WorksAsItGoes:
    """An object whose finalizer works for a while."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds

    def __del__(self) -> None:
        _works(self.seconds)


def _dropped(monkeypatch) -> list[type]:
    seen: list[type] = []
    monkeypatch.setattr(sys, "unraisablehook", lambda unraisable: seen.append(unraisable.exc_type))
    return seen


def test_a_limit_whose_raise_was_dropped_refuses_the_call_whatever_the_reading_answers(monkeypatch):
    def reading(_call: Call) -> Answer:
        _WorksAsItGoes(0.4)
        return Answer(decision=Decision(True, permission_tier="read"))

    dropped = _dropped(monkeypatch)
    monkeypatch.setattr(check_call, "read", reading)
    for call in _every_question():
        answer = check_worker.guarded_read(call, 0.2)
        _allows_nothing(call, answer, check_call.LATE)
        assert signal.getitimer(signal.ITIMER_PROF)[0] == 0 and check_worker._reading is False
    # The limit's raise landed in the finalizer each time, and Python dropped it there.
    assert dropped and set(dropped) == {check_worker._Late}
    monkeypatch.undo()
    call = _bash("ls")
    assert check_worker.guarded_read(call, 10.0).path_decision("Bash", call.tool_input).allowed


def test_a_reading_that_goes_on_past_a_swallowed_raise_is_refused(monkeypatch):
    def swallows(_call: Call) -> Answer:
        try:
            os.kill(os.getpid(), signal.SIGPROF)
            for _ in range(10_000_000):
                pass
        except BaseException:  # noqa: BLE001  # stands for Python dropping the raise (a finalizer, a callback)
            pass
        return Answer(decision=Decision(True))

    monkeypatch.setattr(check_call, "read", swallows)
    call = _bash("ls")
    _allows_nothing(call, check_worker.guarded_read(call, 60.0), check_call.LATE)
    assert signal.getitimer(signal.ITIMER_PROF)[0] == 0 and check_worker._reading is False
    assert check_worker.guarded_read(call, 60.0).failure == check_call.LATE
    monkeypatch.undo()
    assert check_worker.guarded_read(call, 10.0).failure == ""


def test_a_dropped_raise_is_raised_again_and_the_reading_stops(monkeypatch):
    def reading(_call: Call) -> Answer:
        _WorksAsItGoes(0.3)
        _works(20.0)
        return Answer(decision=Decision(True))

    dropped = _dropped(monkeypatch)
    monkeypatch.setattr(check_call, "read", reading)
    call = _bash("ls")
    answer = check_worker.guarded_read(call, 0.2)
    _allows_nothing(call, answer, check_call.LATE)
    # The limit, and no more than four more shots of the reader's own processor time.
    assert answer.cpu_s <= 0.2 + 4 * check_worker._AGAIN_S + 0.5
    assert dropped and signal.getitimer(signal.ITIMER_PROF)[0] == 0 and check_worker._reading is False
    monkeypatch.undo()
    assert check_worker.guarded_read(call, 10.0).failure == ""


def test_a_shot_on_the_clean_ups_first_line_leaves_no_timer_and_no_mark(monkeypatch):
    """The clean-up after a reading is two lines. A shot that lands on the
    first skips both, so the handler of the stop repeats them, before the
    stopped reading's frames are released."""
    source, first = inspect.getsourcelines(check_worker.guarded_read)
    at = next(n for n, line in enumerate(source) if line.strip() == "finally:") + 1
    assert source[at].strip() == "_reading = False"
    shots: list[int] = []

    def lines(frame, event, _arg):
        if event == "line" and frame.f_lineno == first + at and not shots:
            shots.append(frame.f_lineno)
            check_worker._on_timer(signal.SIGPROF, None)    # raises into that line, as the signal's handler does
        return lines

    def calls(frame, _event, _arg):
        return lines if frame.f_code is check_worker.guarded_read.__code__ else None

    monkeypatch.setattr(check_call, "read", lambda call: Answer(decision=Decision(True)))
    call = _bash("ls")
    sys.settrace(calls)
    try:
        answer = check_worker.guarded_read(call, 60.0)
        left = (signal.getitimer(signal.ITIMER_PROF)[0], check_worker._reading)
    finally:
        sys.settrace(None)
        signal.setitimer(signal.ITIMER_PROF, 0)
        check_worker._reading = False
    assert shots and left == (0, False)
    _allows_nothing(call, answer, check_call.LATE)


def test_a_shot_at_the_stop_handlers_first_call_lands_inside_the_guard(monkeypatch):
    """A shot pending as the stop's handler begins runs at its first call: the
    mark is down and the timer cleared before that call, or the raise escapes."""
    source, first = inspect.getsourcelines(check_worker.guarded_read)
    at = next(n for n, line in enumerate(source) if line.strip() == "finally:") + 1
    shots: list[int] = []

    def lines(frame, event, _arg):
        if event == "line" and frame.f_lineno == first + at and not shots:
            shots.append(frame.f_lineno)
            check_worker._on_timer(signal.SIGPROF, None)
        return lines

    def calls(frame, _event, _arg):
        return lines if frame.f_code is check_worker.guarded_read.__code__ else None

    real = check_worker.Answer

    def after_a_shot(*args, **kwargs):
        check_worker._on_timer(signal.SIGPROF, None)    # the pending shot runs at the handler's first call
        return real(*args, **kwargs)

    monkeypatch.setattr(check_call, "read", lambda call: Answer(decision=Decision(True)))
    monkeypatch.setattr(check_worker, "Answer", after_a_shot)
    call, escaped, answer = _bash("ls"), False, None
    sys.settrace(calls)
    try:
        answer = check_worker.guarded_read(call, 60.0)
    except check_worker._Late:
        escaped = True
    finally:
        sys.settrace(None)
        left = (signal.getitimer(signal.ITIMER_PROF)[0], check_worker._reading)
        signal.setitimer(signal.ITIMER_PROF, 0)
        check_worker._reading = False
    assert shots and not escaped and left == (0, False)
    _allows_nothing(call, answer, check_call.LATE)


@pytest.mark.parametrize("limit_s", [0.0, -1.0, math.nan, math.inf, 3600.5])
def test_a_reading_with_no_limit_is_refused_unread(monkeypatch, caplog, limit_s):
    read: list[Call] = []
    monkeypatch.setattr(check_call, "read", lambda call: read.append(call) or Answer(decision=Decision(True)))
    for call in _every_question():
        with caplog.at_level("ERROR", logger="otodock.check"):
            _allows_nothing(call, check_worker.guarded_read(call, limit_s), check_call.RAISED)
    assert read == [] and "no limit" in caplog.text
    assert signal.getitimer(signal.ITIMER_PROF)[0] == 0


def test_a_reading_off_the_main_thread_is_refused_unread(monkeypatch, caplog):
    read: list[Call] = []
    monkeypatch.setattr(check_call, "read", lambda call: read.append(call) or Answer(decision=Decision(True)))
    got: list[Answer] = []
    call = _bash("ls")
    with caplog.at_level("ERROR", logger="otodock.check"):
        thread = threading.Thread(target=lambda: got.append(check_worker.guarded_read(call, 10.0)))
        thread.start()
        thread.join(PROCESS_WAIT_S)
    assert read == [] and "off the main thread" in caplog.text
    _allows_nothing(call, got[0], check_call.RAISED)


@pytest.mark.parametrize("raised, failure", [
    (MemoryError(), check_call.MEMORY), (ValueError("the text it read"), check_call.RAISED),
    (RecursionError(), check_call.RAISED), (KeyError("x"), check_call.RAISED), (OSError(5, "x"), check_call.RAISED),
])
def test_a_reading_that_raises_is_a_refusal_in_every_field(monkeypatch, caplog, raised, failure):
    def raising(_call: Call) -> Answer:
        raise raised

    monkeypatch.setattr(check_call, "read", raising)
    with caplog.at_level("ERROR", logger="otodock.check"):
        for call in _every_question():
            _allows_nothing(call, check_worker.guarded_read(call, 10.0), failure)
    assert "the text it read" not in caplog.text
    assert signal.getitimer(signal.ITIMER_PROF)[0] == 0 and check_worker._reading is False


def test_an_answer_that_lacks_what_its_question_holds_leaves_the_reader_as_a_refusal(monkeypatch):
    monkeypatch.setattr(check_call, "read", lambda call: Answer())
    for call in _every_question():
        answer = check_worker.guarded_read(call, 10.0)
        if call.question == check_call.GIT_READ:
            assert answer.failure == "" and answer.refusal == ""
        else:
            _allows_nothing(call, answer, check_call.FRAME)


# --- No handler on the check's road holds the stop ----------------------------------------------------------------

def _holds_everything(handler: ast.ExceptHandler) -> bool:
    """Whether a handler catches everything and does not raise it again as
    its last statement: such a handler would hold the limit's stop."""
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    if not any(kind is None or (isinstance(kind, ast.Name) and kind.id == "BaseException") for kind in kinds):
        return False
    last = handler.body[-1]
    return not (isinstance(last, ast.Raise) and last.exc is None)


def test_no_reader_on_the_checks_road_can_hold_the_stop():
    held: list[str] = []
    for rel in ROAD:
        tree = ast.parse((PROXY_DIR / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ExceptHandler) and _holds_everything(node):
                held.append(f"{rel}:{node.lineno} catches everything and holds it")
            if isinstance(node, ast.Try):
                for last in node.finalbody:
                    for inner in ast.walk(last):
                        if isinstance(inner, (ast.Return, ast.Break, ast.Continue)):
                            held.append(f"{rel}:{inner.lineno} leaves a finally block")
            if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", "")) == "suppress":
                if any(isinstance(arg, ast.Name) and arg.id == "BaseException" for arg in node.args):
                    held.append(f"{rel}:{node.lineno} suppresses everything")
    assert held == []
    # The road is the check's own files and every file of the tree they import, at the top or inside a function.
    assert set(CHECK_FILES) < set(ROAD) and len(CHECK_FILES) >= 20 and len(ROAD) >= 40
    assert {"auth/patch_files.py", "core/host_os.py", "core/sandbox/session_home.py",
            "core/sandbox/session_config_dir.py", "services/mcp/mcp_registry.py"} <= set(ROAD)
    assert all((PROXY_DIR / rel).is_file() for rel in ROAD)


def test_a_handler_that_raises_again_holds_no_stop_and_one_that_does_not_holds_it():
    def handlers(source: str) -> list[bool]:
        return [_holds_everything(node) for node in ast.walk(ast.parse(source)) if isinstance(node, ast.ExceptHandler)]

    assert handlers("try:\n    f()\nexcept BaseException:\n    undo()\n    raise\n") == [False]
    assert handlers("try:\n    f()\nexcept:\n    raise\n") == [False]
    assert handlers("try:\n    f()\nexcept BaseException:\n    undo()\n") == [True]
    assert handlers("try:\n    f()\nexcept:\n    pass\n") == [True]
    assert handlers("try:\n    f()\nexcept BaseException as exc:\n    raise Other() from exc\n") == [True]
    assert handlers("try:\n    f()\nexcept (ValueError, BaseException):\n    return 1\n") == [True]
    assert handlers("try:\n    f()\nexcept Exception:\n    pass\n") == [False]


# --- The frames ----------------------------------------------------------------------------------------------

def test_a_frame_crosses_whole_and_a_cut_one_is_no_frame(monkeypatch):
    for body in (b"", b"x", b"\x00" * 70_000):
        stream = io.BytesIO(check_worker.frame(body) * 2)
        assert check_worker.read_frame(stream) == body and check_worker.read_frame(stream) == body
        assert check_worker.read_frame(stream) is None
    whole = check_worker.frame(b"abcdef")
    for cut in range(1, len(whole)):
        with pytest.raises(ValueError):
            check_worker.read_frame(io.BytesIO(whole[:cut]))
    import config
    monkeypatch.setattr(config, "MAX_JSON_BODY_BYTES", 2)
    monkeypatch.setattr(check_worker, "FRAME_SLACK_BYTES", 2)
    assert check_worker.frame_max_bytes() == 8
    with pytest.raises(ValueError):
        check_worker.frame(b"x" * 9)
    with pytest.raises(ValueError):
        check_worker.read_frame(io.BytesIO(check_worker.HEAD.pack(9) + b"x" * 9))
    assert check_worker.read_frame(io.BytesIO(check_worker.frame(b"x" * 8))) == b"x" * 8


def _served(calls: list[bytes]) -> list[tuple[int, Answer]]:
    out = io.BytesIO()
    check_worker.serve(io.BytesIO(b"".join(check_worker.frame(body) for body in calls)), out)
    out.seek(0)
    got = []
    while (body := check_worker.read_frame(out)) is not None:
        got.append(check_call.unpack_answer(body))
    return got


def test_the_loop_answers_each_call_in_order_with_its_own_id():
    calls = [_bash("ls"), _bash("rm -rf /"), Call(check_call.GIT_READ, _ctx(), command="git push"), _bash("ls")]
    got = _served([check_call.pack_call(100 + n, 10.0, call) for n, call in enumerate(calls)])
    assert [call_id for call_id, _ in got] == [100, 101, 102, 103]
    assert [answer.failure for _, answer in got] == ["", "", "", ""]
    assert got[0][1].decision.allowed and not got[1][1].decision.allowed and got[2][1].refusal
    assert _served([]) == []


@pytest.mark.parametrize("bad", [b"no pickle", b"", check_call.pack_answer(1, Answer())])
def test_a_frame_that_is_no_call_ends_the_reader_and_its_log_names_the_error_alone(caplog, bad):
    out = io.BytesIO()
    stream = io.BytesIO(check_worker.frame(check_call.pack_call(1, 10.0, _bash("ls"))) + check_worker.frame(bad)
                        + check_worker.frame(check_call.pack_call(2, 10.0, _bash("ls"))))
    with caplog.at_level("ERROR", logger="otodock.check"), pytest.raises(SystemExit) as ended:
        check_worker.serve(stream, out)
    assert ended.value.code == check_worker.EXIT_FRAME
    assert "a call's frame could not be read" in caplog.text and "no pickle" not in caplog.text
    out.seek(0)
    assert check_call.unpack_answer(check_worker.read_frame(out))[0] == 1
    assert check_worker.read_frame(out) is None


def test_a_cut_stream_ends_the_reader():
    whole = check_worker.frame(check_call.pack_call(1, 10.0, _bash("ls")))
    with pytest.raises(SystemExit) as ended:
        check_worker.serve(io.BytesIO(whole[:-3]), io.BytesIO())
    assert ended.value.code == check_worker.EXIT_FRAME


@pytest.mark.parametrize("fault", [TypeError("x"), ValueError("x"), MemoryError(), RecursionError()])
def test_an_answer_that_cannot_be_framed_is_a_refusal(monkeypatch, caplog, fault):
    real, failed = check_call.pack_answer, []

    def failing(call_id: int, answer: Answer) -> bytes:
        if not failed:
            failed.append(answer)
            raise fault
        return real(call_id, answer)

    monkeypatch.setattr(check_call, "pack_answer", failing)
    call = _bash("ls")
    asked = check_call.pack_call(7, 10.0, call)
    with caplog.at_level("WARNING", logger="otodock.check"):
        ((call_id, answer),) = _served([asked])
    assert call_id == 7 and failed[0].decision.allowed
    _allows_nothing(call, answer, check_call.MEMORY if isinstance(fault, MemoryError) else check_call.RAISED)
    said = [record.getMessage() for record in caplog.records if record.getMessage().startswith("check: an answer")]
    assert said == [f"check: an answer could not be made ({type(fault).__name__}, access, shell tool, command "
                    f"payload, asked in {len(asked)} bytes)"]


def test_an_answer_past_the_longest_frame_is_refused_as_too_long_and_said(monkeypatch, caplog):
    """A path question carries its path three times in its answer: with the
    body cap set so the call's frame fits and its answer does not, the call
    is refused as too long to check, at what its reading cost, in one line
    with its kind and sizes and none of its text, and the next call is read."""
    import config
    path = "/workspace/" + "q" * 100_000
    call = Call(check_call.PATH, _ctx(), items=(check_paths.item(path),))
    asked = check_call.pack_call(9, 10.0, call)
    answered = len(check_call.pack_answer(9, check_call.read(call)))
    monkeypatch.setattr(check_worker, "FRAME_SLACK_BYTES", 0)
    monkeypatch.setattr(config, "MAX_JSON_BODY_BYTES", (len(asked) + answered) // 2 // check_worker.INPUT_COPIES)
    longest = check_worker.frame_max_bytes()
    assert len(asked) + 1000 < longest < answered - 1000
    real = check_worker.guarded_read
    monkeypatch.setattr(check_worker, "guarded_read",
                        lambda call, limit_s: dataclasses.replace(real(call, limit_s), cpu_s=1.25))
    with caplog.at_level("WARNING", logger="otodock.check"):
        (refused, after) = _served([asked, check_call.pack_call(10, 10.0, _bash("ls"))])
    assert refused[0] == 9 and refused[1].cpu_s == 1.25
    _allows_nothing(call, refused[1], check_call.SIZE)
    assert refused[1].results[0]["error"] == check_call.SIZE_CALL_SENTENCE
    assert after[0] == 10 and after[1].decision.allowed
    said = [record.getMessage() for record in caplog.records if record.getMessage().startswith("check: an answer")]
    assert len(said) == 1 and re.fullmatch(
        rf"check: an answer of \d+ bytes is past the longest frame of {longest} and is refused as too long "
        rf"\(path with no tool, asked in {len(asked)} bytes\)", said[0]), said
    assert "q" * 40 not in caplog.text


@pytest.mark.parametrize("answer", [Answer(decision=Decision(False, "x" * 4096)),
                                    Answer(decision=Decision(True, updated={"a": object()}))])
def test_a_line_about_an_answer_holds_none_of_its_calls_text(monkeypatch, caplog, answer):
    """A tool's name is the session's own text: the line about an answer
    too long to send, or one that cannot be made, says the call's kind as
    the server derives it, and none of the name."""
    import config
    monkeypatch.setattr(config, "MAX_JSON_BODY_BYTES", 256)
    monkeypatch.setattr(check_worker, "FRAME_SLACK_BYTES", 0)
    name = "mcp__a__b\ncheck: a forged line " + "z" * 100_000
    call = Call(check_call.ACCESS, _ctx(), tool_name=name, tool_input={"text": "t"})
    with caplog.at_level("WARNING", logger="otodock.check"):
        sent = check_worker._answer_frame(3, call, answer, 4321)
    assert check_call.unpack_answer(check_worker.read_frame(io.BytesIO(sent)))[1].failure in (
        check_call.SIZE, check_call.RAISED)
    said = [record.getMessage() for record in caplog.records if record.name == "otodock.check"]
    assert len(said) == 1 and said[0].endswith("access, unknown tool, no payload, asked in 4321 bytes)"), said
    assert "\n" not in said[0] and "forged" not in said[0] and "zzz" not in said[0] and len(said[0]) < 200


def test_the_largest_answers_cross_a_real_reader(tmp_path):
    """A batch of paths that fills the body cap, each path carried three
    times in the answer, and a Windows path of the cap's length whose answer
    escapes every sign: each answer is larger than the frame once was, and
    a real reader sends it whole."""
    import config
    cap, count = config.MAX_JSON_BODY_BYTES, check_call.BATCH_MAX_ITEMS
    each = (cap - 64 * count) // count // len("\u00e9".encode())
    batch = Call(check_call.PATHS, _ctx(), items=tuple(
        check_paths.item("/workspace/" + "\u00e9" * (each - 11)) for _ in range(count)))
    windows = Call(check_call.ACCESS, _ctx("remote-windows-editor"), tool_name="Read",
                   tool_input={"file_path": "C:" + "\\" * cap + "x"})
    reader = Reader(tmp_path)
    try:
        for call in (batch, windows):
            sent, back, answer = reader.ask(call, 10.0)
            assert (sent == back, answer.failure) == (True, ""), call.question
            assert 16 * 1024 * 1024 < len(check_call.pack_answer(back, answer)) <= check_worker.frame_max_bytes()
        assert "past the longest frame" not in reader.said()
    finally:
        reader.kill()


def test_no_memory_left_around_a_reading_is_a_refusal(monkeypatch):
    def none_left(call: Call, limit_s: float) -> Answer:
        raise MemoryError

    monkeypatch.setattr(check_worker, "guarded_read", none_left)
    call = _bash("ls")
    ((call_id, answer),) = _served([check_call.pack_call(8, 10.0, call)])
    assert call_id == 8
    _allows_nothing(call, answer, check_call.MEMORY)


def test_a_server_that_went_away_ends_the_loop_quietly():
    class Gone(io.BytesIO):
        def write(self, _data) -> int:
            raise BrokenPipeError

    calls = io.BytesIO(check_worker.frame(check_call.pack_call(1, 10.0, _bash("ls"))) * 2)
    check_worker.serve(calls, Gone())
    assert calls.read() != b""


def test_a_reading_that_loads_a_module_is_said_by_the_modules_name(monkeypatch, caplog):
    def loading(_call: Call) -> Answer:
        sys.modules["a_module_of_the_row"] = sys
        return Answer(decision=Decision(True))

    monkeypatch.setattr(check_call, "read", loading)
    monkeypatch.delitem(sys.modules, "a_module_of_the_row", raising=False)
    try:
        with caplog.at_level("WARNING", logger="otodock.check"):
            _served([check_call.pack_call(n, 10.0, _bash("ls")) for n in (1, 2)])
    finally:
        sys.modules.pop("a_module_of_the_row", None)
    said = [record.getMessage() for record in caplog.records if "after the warm-up" in record.getMessage()]
    assert said == ["check: a reading loaded 1 modules after the warm-up: a_module_of_the_row"]


# --- The wall -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("own, standing, want", [
    (100, (resource.RLIM_INFINITY, resource.RLIM_INFINITY), 100 + check_call.MEMORY_WALL_EXTRA_BYTES),
    (100, (50, resource.RLIM_INFINITY), 50),
    (100, (resource.RLIM_INFINITY, 70), 70),
    (100, (2**40, 2**41), 100 + check_call.MEMORY_WALL_EXTRA_BYTES),
])
def test_the_wall_is_the_readers_own_size_and_the_contracts_room_and_never_above_one_that_stands(
        monkeypatch, own, standing, want):
    set_to: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(check_worker, "_statm", lambda field: own if field == 0 else 0)
    monkeypatch.setattr(resource, "getrlimit", lambda which: standing)
    monkeypatch.setattr(resource, "setrlimit", lambda which, limits: set_to.append((which, limits)))
    assert check_worker.set_wall() == want
    assert set_to == [(resource.RLIMIT_AS, (want, want))]


def test_a_system_that_does_not_say_the_readers_size_gets_no_wall(monkeypatch):
    monkeypatch.setattr(check_worker, "_statm", lambda field: 0)
    monkeypatch.setattr(resource, "setrlimit", lambda *a: pytest.fail("a wall was set from no size"))
    assert check_worker.set_wall() == 0


def test_the_reader_reads_its_own_size():
    assert check_worker._statm(0) >= check_worker._statm(1) > 0
    assert check_worker.rss_kb() == pytest.approx(check_worker._statm(1) // 1024, rel=0.2)
    assert check_worker._statm(99) == 0


# --- A real reader --------------------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def reader(tmp_path_factory):
    """One real reader for the module, its settings and folders in a tree
    of its own. The tree holds one settings file other accounts can read,
    with a line the server answers with a note at its start."""
    tree = tmp_path_factory.mktemp("check-reader")
    (tree / "config.env").write_text(_NOTE_LINE, encoding="utf-8")
    os.chmod(tree / "config.env", 0o664)
    before = tree_state(tree)
    one = Reader(tree)
    one.tree, one.before = tree, before
    yield one
    one.kill()


def test_a_real_reader_says_it_is_ready_with_its_folders_and_its_wall(reader):
    ready = reader.ready
    assert set(ready) == {"ready", "warm", "pid", "rss_kb", "wall", "folders"}
    assert ready["ready"] is True and ready["warm"] is True and ready["pid"] == reader.process.pid
    # The four folders the check judges paths in, as this reader's settings make them.
    assert ready["folders"] == [str((reader.tree / "agents").resolve()), str(path_policy._PROXY_DIR),
                                str(path_policy._HOME), str(path_policy._PLANS_DIR)]
    assert len(set(ready["folders"])) == 4 and ready["folders"][1] == str(PROXY_DIR)
    assert ready["rss_kb"] > 20_000
    size = int(Path(f"/proc/{reader.process.pid}/statm").read_text().split()[0]) * os.sysconf("SC_PAGE_SIZE")
    assert size < ready["wall"] <= size + check_call.MEMORY_WALL_EXTRA_BYTES + 64 * 1024 * 1024
    limits = [line for line in Path(f"/proc/{reader.process.pid}/limits").read_text().splitlines()
              if line.startswith("Max address space")]
    assert limits[0].split()[3:5] == [str(ready["wall"]), str(ready["wall"])]


def test_a_real_reader_writes_nothing_and_says_nothing_at_its_start(reader):
    # The same settings make a server write its secrets, close the file's mode and print a note.
    assert tree_state(reader.tree) == reader.before
    assert [name for name, _mode, _data in reader.before] == ["config.env"]
    assert reader.said() == ""


def test_the_same_settings_in_a_process_that_is_no_reader_are_written_and_said(tmp_path):
    (tmp_path / "config.env").write_text(_NOTE_LINE, encoding="utf-8")
    os.chmod(tmp_path / "config.env", 0o664)
    done = subprocess.run(
        [sys.executable, "-c", "import config; print(config.CHECK_WORKER)"], cwd=PROXY_DIR, env=reader_env(tmp_path),
        capture_output=True, text=True, timeout=PROCESS_WAIT_S, check=False)
    assert done.returncode == 0 and done.stdout.strip() == "False", done.stderr[-800:]
    assert "OTODOCK_METRICS_TOKEN is shorter" in done.stderr
    text = (tmp_path / "config.env").read_text(encoding="utf-8")
    assert "JWT_SECRET=" in text and "PHONE_API_SECRET=" in text
    assert (tmp_path / "config.env").stat().st_mode & 0o077 == 0


def test_a_reader_started_without_the_servers_mark_does_nothing(tmp_path):
    env = reader_env(tmp_path)
    del env[check_call.WORKER_ENV]
    done = subprocess.run([sys.executable, "-m", "auth.check_worker"], cwd=PROXY_DIR, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=PROCESS_WAIT_S, check=False)
    assert done.returncode == 1 and done.stdout == ""
    assert "started by the server alone" in done.stderr
    assert tree_state(tmp_path) == []


def test_a_real_reader_answers_as_the_check_does_and_repeats_each_id(reader):
    for place in ("editor", "viewer", "admin-agent", "judge"):
        for command in ("ls -la", "rm -rf /", "cat /etc/shadow", "git status && echo done"):
            call = _bash(command, place)
            sent, back, answer = reader.ask(call)
            want, _plan = path_policy.check_tool_access("Bash", call.tool_input, call.context)
            assert back == sent and answer.failure == ""
            assert answer.path_decision("Bash", call.tool_input) == want, (place, command)
    sent, back, answer = reader.ask(Call(check_call.GIT_READ, _ctx(), command="git push"))
    assert back == sent and answer.refusal
    over = {"command": "x" * (check_call.COMMAND_MAX_BYTES + 1)}
    sent, back, answer = reader.ask(Call(check_call.ACCESS, _ctx(), tool_name="Bash", tool_input=over))
    assert back == sent and answer.decision == Decision(False, check_call.sentence(check_call.SIZE, "Bash"))


@pytest.mark.parametrize("stands, left", [("0\n", "500"), ("-17\n", "500"), ("499", "500"), ("500\n", "500\n"),
                                           ("900\n", "900\n"), ("no number\n", "no number\n")])
def test_the_reader_lowers_its_priority_and_only_raises_its_memory_score(monkeypatch, tmp_path, stands, left):
    """The suite's own process may already run at both values: this row asks
    the step itself, with the score's file in the row's hands."""
    asked: list[int] = []
    score = tmp_path / "oom_score_adj"
    score.write_text(stands, encoding="ascii")
    monkeypatch.setattr(os, "nice", lambda step: asked.append(step) or 0)
    monkeypatch.setattr(check_worker, "_OOM_SCORE_FILE", str(score))
    check_worker._step_back()
    assert asked == [10] and check_call.OOM_SCORE_ADJ == 500
    assert score.read_text(encoding="ascii")[:len(left)] == left and score.read_text(encoding="ascii").startswith(left)


def test_a_system_that_refuses_the_step_back_leaves_the_reader_to_start(monkeypatch, tmp_path):
    def refused(_step: int) -> int:
        raise PermissionError(1, "not permitted")

    monkeypatch.setattr(os, "nice", refused)
    monkeypatch.setattr(check_worker, "_OOM_SCORE_FILE", str(tmp_path / "no such file"))
    check_worker._step_back()


def test_what_a_reader_prints_never_lands_between_its_answers():
    """After the reader took the answers' stream, its standard output is its
    error stream: a line some import prints reaches the log, never a frame."""
    script = ("import sys\nfrom auth import check_worker\nanswers = check_worker.own_answers()\n"
              "print('a line some import printed')\nsys.stdout.flush()\n"
              "answers.write(check_worker.frame(b'an answer'))\nanswers.flush()\n")
    done = subprocess.run([sys.executable, "-c", script], cwd=PROXY_DIR, capture_output=True, timeout=PROCESS_WAIT_S,
                          check=False, env={**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
    assert done.returncode == 0, done.stderr[-500:]
    assert done.stdout == check_worker.frame(b"an answer")
    assert b"a line some import printed" in done.stderr


def test_a_real_reader_stands_back_for_the_server(reader):
    pid = reader.process.pid
    assert os.getpriority(os.PRIO_PROCESS, pid) == min(19, os.getpriority(os.PRIO_PROCESS, 0) + 10)
    own = int(Path("/proc/self/oom_score_adj").read_text())
    assert int(Path(f"/proc/{pid}/oom_score_adj").read_text()) == max(own, check_call.OOM_SCORE_ADJ)


def test_a_real_reader_of_a_server_out_of_reach_takes_itself_out_as_it_starts(reader, tmp_path):
    """Where its server took itself out of reach of /proc, a reader does too
    as it starts: its environment is no longer its own OS user's to read,
    and it answers as any reader. Elsewhere it stays as it was."""
    assert Path(f"/proc/{reader.process.pid}/environ").read_bytes()
    one = Reader(tmp_path, env=reader_env(tmp_path, **{check_call.OUT_OF_REACH_ENV: "1"}))
    try:
        with pytest.raises(PermissionError):
            Path(f"/proc/{one.process.pid}/environ").read_bytes()
        sent, back, answer = one.ask(_bash("ls"))
        assert back == sent and answer.decision.allowed
        assert one.close() == 0 and one.said() == ""
    finally:
        one.kill()


def test_a_reader_takes_itself_out_of_reach_before_it_reads_the_settings(monkeypatch):
    """The settings bring config.env's values into a reader's memory: the
    reader steps back first (its own score is written while its files are
    still its own), then takes itself out of reach, then reads them."""
    done: list[str] = []
    monkeypatch.setenv(check_call.WORKER_ENV, "1")
    monkeypatch.setattr(signal, "signal", lambda *_args: None)
    monkeypatch.setattr(check_worker.logging, "basicConfig", lambda **_kw: None)
    for name, gives in (("own_answers", io.BytesIO()), ("_step_back", None), ("out_of_reach", True),
                        ("load_settings", None), ("warm_up", True), ("set_wall", 0), ("rss_kb", 0),
                        ("folders", []), ("serve", None)):
        monkeypatch.setattr(check_worker, name, lambda *_a, _name=name, _gives=gives: done.append(_name) or _gives)
    check_worker.main()
    assert done[done.index("_step_back"):done.index("load_settings") + 1] == ["_step_back", "out_of_reach",
                                                                               "load_settings"]


def test_a_real_reader_has_one_thread_and_no_connection(reader):
    pid = reader.process.pid
    reader.ask(_bash("ls"))
    assert len(os.listdir(f"/proc/{pid}/task")) == 1
    links = [os.readlink(f"/proc/{pid}/fd/{fd}") for fd in os.listdir(f"/proc/{pid}/fd")]
    assert not [link for link in links if link.startswith("socket:")]


def test_a_frame_that_is_no_call_ends_a_real_reader(tmp_path):
    one = Reader(tmp_path)
    try:
        one.send(b"no call")
        assert one.close() == check_worker.EXIT_FRAME
        assert "a call's frame could not be read (UnpicklingError)" in one.said() and "no call" not in one.said()
    finally:
        one.kill()


def test_a_stop_sent_to_the_servers_group_does_not_end_a_real_reader(tmp_path):
    one = Reader(tmp_path)
    try:
        for stop in (signal.SIGTERM, signal.SIGINT):
            os.kill(one.process.pid, stop)
            sent, back, answer = one.ask(_bash("ls"))
            assert back == sent and answer.decision.allowed and one.process.poll() is None
        assert one.close() == 0 and one.said() == ""
    finally:
        one.kill()


def test_a_real_reader_ends_when_its_input_ends(tmp_path):
    one = Reader(tmp_path)
    try:
        sent, back, answer = one.ask(_bash("ls"))
        assert back == sent and answer.decision.allowed
        assert one.close() == 0 and one.said() == ""
    finally:
        one.kill()


# --- What a reader loads --------------------------------------------------------------------------------------

_LOADS = """
import socket, threading
opened, started = [], []
real_connect, real_start = socket.socket.connect, threading.Thread.start
socket.socket.connect = lambda self, *a: (opened.append(1), real_connect(self, *a))[1]
threading.Thread.start = lambda self: (started.append(self.name), real_start(self))[1]
import config, gc
out["worker"] = config.CHECK_WORKER
out["warm"] = check_worker.warm_up()
out["collector_callbacks"] = len(gc.callbacks)
warmed = set(sys.modules)
out["modules"] = sorted(warmed)
from tests.auth import test_floor_corpus as fc
inputs = json.loads((fc.DATA / "inputs.json").read_text())
before = set(sys.modules)
asked = 0
for tool, tool_input, *_ in inputs["tool_calls"]:
    for ctx in fc._matrix().values():
        check_call.read_or_refuse(check_call.Call(check_call.ACCESS, ctx, tool_name=tool, tool_input=tool_input))
        asked += 1
for call in check_worker._warm_calls():
    check_call.read_or_refuse(call)
out["asked"] = asked
out["loaded_by_a_reading"] = sorted(set(sys.modules) - before)
out["threads"], out["opened"], out["started"] = threading.active_count(), len(opened), started
"""


@pytest.fixture(scope="module")
def loads(tmp_path_factory):
    return once_a_run(tmp_path_factory, "check-loads.json",
                      lambda: reader_probe(_LOADS, tmp_path_factory.mktemp("check-loads")))


def test_the_warm_up_asks_every_branch_and_each_gets_the_checks_own_answer(loads):
    assert loads["worker"] is True and loads["warm"] is True
    calls = check_worker._warm_calls()
    assert {call.question for call in calls} == set(check_call.QUESTIONS)
    asked = [call for call in calls if call.question == check_call.ACCESS]
    tools = {call.tool_name for call in asked}
    # Every tool of the vocabulary, with a text for each kind of payload the check reads, and one it does not hold.
    assert tools > set(tool_roles.TOOL_ROLES) and len(tools - set(tool_roles.TOOL_ROLES)) == 1
    read = {call.tool_name for call in asked if check_call.needs_reading(call.tool_name, call.tool_input)}
    for name in tool_roles.TOOL_ROLES:
        kind = tool_roles.payload_of(name)
        reads = kind in (tool_roles.COMMAND, tool_roles.FILE_PATH, tool_roles.SEARCH_PATH, tool_roles.PATCH,
                         tool_roles.URL) or tool_roles.role_of(name) == tool_roles.GLOB
        assert (name in read) is reads, name
    for dialect in (tool_roles.POSIX, tool_roles.POWERSHELL):
        lines = {call.tool_input["command"] for call in asked if tool_roles.dialect_of(call.tool_name) == dialect}
        assert len(lines) >= 2, dialect
    assert any(check_worker._ENCODED_LINE in str(call.tool_input.get("command", "")) for call in asked)
    globs = [call for call in asked if tool_roles.role_of(call.tool_name) == tool_roles.GLOB]
    assert any("pattern" in call.tool_input for call in globs)
    places = {(call.context.role, call.context.is_admin_agent, call.context.placement.os, call.context.principal)
              for call in calls}
    assert len(places) >= 5
    looks = {(call.context.placement.os, call.items[0].get("first_look"))
             for call in calls if call.question == check_call.PATH}
    assert looks >= {(os_name, look) for os_name in ("", "linux", "windows") for look in (None, "agent", "agents")}


def test_no_reading_loads_a_module_after_the_warm_up(loads):
    # Every recorded tool call in every place of the corpus, asked after the warm-up.
    assert loads["asked"] > 20_000
    assert loads["loaded_by_a_reading"] == []


def test_a_reader_starts_no_thread_and_opens_no_connection(loads):
    assert loads["threads"] == 1 and loads["started"] == [] and loads["opened"] == 0


def test_a_readers_collector_has_no_callback_after_the_warm_up(loads):
    # A callback of the collector is Python that drops a raise: a reader has none for the limit to land in.
    assert loads["collector_callbacks"] == 0


# A function of the check's files that the check never calls, with who does.
_OFF_THE_ROAD = {
    # The permission route asks it in the server, in a thread, before the check: it reads the store.
    ("services/path_policy_v2.py", "check_target_still_valid"),
}


def _named_inside_a_function(rel: str) -> set[str]:
    package = rel[:-3].replace("/", ".").rsplit(".", 1)[0]
    found: set[str] = set()
    for func in ast.walk(ast.parse((PROXY_DIR / rel).read_text(encoding="utf-8"))):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) or (rel, func.name) in _OFF_THE_ROAD:
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.Import):
                found.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0, f"{rel}:{node.lineno} imports by a relative name"
                found.add(node.module or package)
                found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def test_every_module_the_checks_files_import_inside_a_function_is_loaded_by_the_warm_up(loads):
    warmed, named, missing = set(loads["modules"]), 0, []
    for rel in CHECK_FILES:
        for name in sorted(_named_inside_a_function(rel)):
            named += 1
            # ``from a import b`` names a module ``a.b`` or a value of ``a``: one of the two is loaded.
            if name not in warmed and name.rsplit(".", 1)[0] not in warmed:
                missing.append(f"{rel}: {name}")
            elif name not in warmed and name.count(".") and _is_module(name):
                missing.append(f"{rel}: {name}")
    assert missing == [] and named >= 20
    for rel, name in _OFF_THE_ROAD:
        assert f"def {name}(" in (PROXY_DIR / rel).read_text(encoding="utf-8")
    assert "storage.remote_store" not in warmed


def _is_module(name: str) -> bool:
    import importlib.util
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


# --- The wall and the limit in a process of their own ---------------------------------------------------------------

_WALL = """
check_worker.warm_up()
out["wall"] = check_worker.set_wall()
from auth import roles
from auth.security_context import SecurityContext
ctx = SecurityContext(role=roles.EDITOR, username="u", agent="a", is_admin_agent=False)
call = check_call.Call(check_call.ACCESS, ctx, tool_name="Bash", tool_input={"command": "ls"})
real = check_call.read
def grows(_call):
    held = [bytearray(64 * 1024 * 1024) for _ in range(64)]
    return check_call.Answer(decision=check_call.Decision(True))
check_call.read = grows
answer = check_worker.guarded_read(call, 60.0)
out["grown"] = [answer.failure, answer.decision.allowed, answer.decision.reason]
def spins(_call):
    while True:
        sum(range(2000))
check_call.read = spins
answer = check_worker.guarded_read(call, 0.5)
out["slow"] = [answer.failure, answer.decision.allowed, answer.cpu_s]
check_call.read = real
answer = check_worker.guarded_read(call, 60.0)
out["next"] = [answer.failure, answer.decision.allowed]
"""


def test_a_reading_that_meets_the_wall_is_refused_and_the_reader_reads_the_next_call(tmp_path):
    out = reader_probe(_WALL, tmp_path)
    assert out["wall"] > check_call.MEMORY_WALL_EXTRA_BYTES
    assert out["grown"] == [check_call.MEMORY, False, check_call.sentence(check_call.MEMORY, "Bash")]
    assert out["slow"][:2] == [check_call.LATE, False] and 0.4 <= out["slow"][2] < 30
    assert out["next"] == ["", True]


# --- The settings in a reader ---------------------------------------------------------------------------------

def test_the_settings_know_a_reader_by_its_mark_and_its_main_module_together():
    import config
    assert config.CHECK_WORKER is False and check_call.WORKER_ENV == "OTODOCK_CHECK_WORKER"
    source = (PROXY_DIR / "config.py").read_text(encoding="utf-8")
    assert f'os.environ.get("{check_call.WORKER_ENV}") == "1"' in source
    assert '"auth.check_worker"' in source


def test_every_write_of_the_settings_import_stands_behind_the_readers_mode():
    # The settings' import writes in these places and no other: a new one is added here with its guard.
    source = (PROXY_DIR / "config.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    guarded = {
        "_tighten_config_mode(_config_env, in_container=RUNNING_IN_DOCKER)",
        "SESSIONS_DIR.mkdir(parents=True, exist_ok=True)",
        "HOOKS_DIR.mkdir(exist_ok=True)",
        "sync_collabora_scheme()",
    }
    found = set()
    for node in tree.body:
        # The guard alone, as written: a test that anything else can make true is no guard.
        if isinstance(node, ast.If) and ast.unparse(node.test) == "not CHECK_WORKER":
            found.update(ast.unparse(stmt.value) for stmt in node.body if isinstance(stmt, ast.Expr))
    assert guarded <= found
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            text = ast.unparse(node.value)
            assert not any(word in text for word in ("mkdir", "_tighten", "sync_collabora", "chmod", "write")), text
    functions = {node.name: ast.unparse(node) for node in tree.body if isinstance(node, ast.FunctionDef)}
    assert "if CHECK_WORKER:\n        raise ConfigNotWritten" in functions["_edit_config_env"]
    assert "if CHECK_WORKER:\n        return value" in functions["_persist_secret"]
    # The two that fetch and make at import: each a chain of "and" whose last link is the guard itself.
    tests = [ast.unparse(node.test) for node in tree.body if isinstance(node, ast.If)]
    assert "OIDC_ENABLED and OIDC_DISCOVERY_URL and (not CHECK_WORKER)" in tests
    assert "(not VAPID_PUBLIC_KEY or not VAPID_PRIVATE_KEY) and (not CHECK_WORKER)" in tests

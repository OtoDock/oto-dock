"""The command check's kit: every shape of text the check is held to.

The check reads a tool call's text before the call runs, and its time
follows that text. The kit is data another language's suite can read: a
text for one key of a tool's input (a head, a unit repeated to a size, a
tail), asked in a place of the floor corpus's matrix. ``{D}`` is the
delete's name, built here.

``tests/fixtures/check_time/kit.json`` holds the sizes and the kinds of
long command honest work sends. Two private files beside it stay out of the
public cut while 2.0 is supported, and their rows skip without them:
``shapes.json`` holds the shapes, the units of the growth rows, more kinds
of honest work and the paths, and ``dear-shapes.json`` is the list of the
shapes that read for half a second or more at the kit's fast size,
measured when the list was made. A shape off the list that reads for a
second fails. A shape joins the list only as it joins the kit, and a
listed shape that reads in no time is taken off it.

The whole kit runs with ``CHECK_TIME_WHOLE=1`` and ``-n``: every shape. A
row about a reading's time reads on the test's own thread, a row about the
limit in a real reader. A fast part runs in every suite.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
from typing import Any

import pytest

from auth import check_call, path_policy
from core.events import tool_roles
from tests._paths import PROXY_DIR
from tests._timing import cpu_bound, thread_cpu
from tests.auth.test_floor_corpus import (
    _PROTECTED_CREDENTIAL_DIRS,
    _matrix,
    _stderr_under_tmp,
)

DATA = PROXY_DIR / "tests" / "fixtures" / "check_time"
DEAR = DATA / "dear-shapes.json"
SHAPES = DATA / "shapes.json"
WHOLE = os.environ.get("CHECK_TIME_WHOLE") == "1"
_DELETE = "r" + "m"
# A listed shape that reads in less than this is no longer dear.
_NOT_DEAR_S = 0.05
_SAMPLE = 50
_CHUNKS = 24


@functools.cache
def kit() -> dict[str, Any]:
    return json.loads((DATA / "kit.json").read_text(encoding="utf-8"))


@functools.cache
def private() -> dict[str, Any]:
    if not SHAPES.is_file():
        pytest.skip("the kit's shapes are not in this checkout")
    return json.loads(SHAPES.read_text(encoding="utf-8"))


@functools.cache
def _dear_seconds() -> dict[str, float]:
    if not DEAR.is_file():
        pytest.skip("the list of dear shapes is not in this checkout")
    return json.loads(DEAR.read_text(encoding="utf-8"))["shapes"]


def dear() -> frozenset[str]:
    return frozenset(_dear_seconds())


def shapes() -> list[dict[str, Any]]:
    return private()["shapes"]


def floor_check(stem: str, index: int, count: int, *, at_least: Any = None) -> None:
    """One of a floor file's rows whose line the check of a supported release
    does not read in a straight line: the private kit holds its line, its
    seconds and the answer the row held, and the row skips without it."""
    from auth import path_shell
    rows = private()["floor"][stem]
    assert len(rows) == count, (stem, len(rows))
    row = rows[index]
    line = "".join(piece * times for piece, times in row["line"])
    if row["expect"] == "at_least":
        at_least(path_shell._check_bash, line, row["plain"])
        return
    if row["expect"] == "patterns":
        for pattern, reason in path_shell._CATASTROPHE_PATTERNS:
            if reason == path_shell._ENDS_THE_HOST_REASON:
                started = thread_cpu()
                pattern.search(line)
                assert thread_cpu() - started < cpu_bound(row["seconds"]), (stem, index)
        return
    if row["expect"] == "words":
        from auth.path_shell_words import brace_names, command_words, words_view
        started = thread_cpu()
        words_view(line)
        command_words(line)
        brace_names(line)
        assert thread_cpu() - started < cpu_bound(row["seconds"]), (stem, index)
        return
    if row.get("tool") == "PowerShell":
        from auth.path_shell_powershell import _check_powershell as check
        places = {"remote-windows-editor": _matrix()["remote-windows-editor"]}
    else:
        check = path_shell._check_bash
        places = _matrix() if row.get("places") == "all" else {"editor": _matrix()["editor"]}
    for name, ctx in places.items():
        started = thread_cpu()
        d = check(line, ctx)
        took = thread_cpu() - started
        if row["expect"] == "ask":
            assert d.allowed and d.permission_tier == "ask", (stem, index, d)
        elif row["expect"] == "read_or_ask":
            assert d.allowed and d.permission_tier in ("ask", "read"), (stem, index, d)
        elif row["expect"] == "at_least_ask":
            assert not d.allowed or path_shell._TIER_ORDER[d.permission_tier] >= path_shell._TIER_ORDER["ask"], d
        elif row["expect"] == "refused":
            assert not d.allowed and row["reason"] in d.reason, (stem, index, d)
        assert took < cpu_bound(row["seconds"]), (stem, index, name, len(line))


def everyday() -> list[dict[str, Any]]:
    """The kinds of honest work: the public ones, and the private ones
    where they are in the checkout."""
    return kit()["everyday"] + (private()["everyday"] if SHAPES.is_file() else [])


def shape_id(shape: dict[str, Any]) -> str:
    return f"{shape['family']}|{shape['place']}|{shape['name']}"


def text(spec: dict[str, Any], size: int) -> str:
    """A text spec at ``size`` characters: the head, the unit repeated to
    fill, the tail, then the strings for a shell it is nested in."""
    head, unit, tail = (spec[k].replace("{D}", _DELETE) for k in ("head", "unit", "tail"))
    body = head + unit * max(1, (size - len(head) - len(tail)) // len(unit)) + tail
    nest = spec.get("nest")
    for _ in range(nest["depth"] if nest else 0):
        body = nest["head"] + json.dumps(body)
    return body


def value(spec: Any, size: int) -> Any:
    if isinstance(spec, str):
        return spec
    if "each" in spec:
        return [spec["each"]] * (size // (len(spec["each"]) + 4))
    out: Any = text(spec, size)
    for _ in range(spec.get("nest_objects", 0)):
        out = {"k": [out]}
    return out


def tool_input(shape: dict[str, Any], size: int) -> dict[str, Any]:
    return {key: value(spec, size) for key, spec in shape["input"].items()}


@pytest.fixture
def places(monkeypatch):
    """The floor corpus's places, with the pins its rows run under."""
    from services.mcp import mcp_registry
    monkeypatch.setattr(mcp_registry, "get_protected_credentials_subpaths", lambda: _PROTECTED_CREDENTIAL_DIRS)
    monkeypatch.chdir(PROXY_DIR)
    monkeypatch.setenv("HOME", str(path_policy._HOME))
    return _matrix()


def read_time(shape: dict[str, Any], size: int, places: dict) -> float:
    """The check's processor seconds on the shape at ``size``, on this thread."""
    call = tool_input(shape, size)
    with _stderr_under_tmp():
        started = thread_cpu()
        path_policy.check_tool_access(shape["tool"], call, places[shape["place"]])
        return thread_cpu() - started


def _chars(value: Any) -> int:
    if isinstance(value, str):
        return len(value)
    if isinstance(value, dict):
        return sum(_chars(v) for v in value.values())
    if isinstance(value, list):
        return sum(_chars(v) + 4 for v in value)
    return 0


def test_the_public_kit_holds_no_shape():
    """Only the sizes and honest work are public: a shape or a growth unit
    put back in ``kit.json`` fails here, in every checkout."""
    assert set(kit()) == {"about", "sizes", "everyday"}
    matrix, fast = _matrix(), kit()["sizes"]["fast"]
    for kind in everyday():
        assert all(p in matrix for p in kind["places"]), kind["name"]
        assert fast // 2 <= len(text(kind["command"], fast)) <= fast * 2, kind["name"]


def test_every_shape_of_the_kit_is_whole():
    matrix, fast = _matrix(), kit()["sizes"]["fast"]
    ids = [shape_id(s) for s in shapes()]
    assert len(ids) == len(set(ids))
    for shape in shapes():
        assert shape["place"] in matrix, shape_id(shape)
        built = _chars(tool_input(shape, fast))
        assert fast // 2 <= built <= fast * 2, (shape_id(shape), built)
    assert set(private()) == {"about", "shapes", "everyday", "growth", "path", "records", "floor"}


def test_the_dear_list_names_shapes_of_the_kit():
    assert dear() <= {shape_id(s) for s in shapes()}
    assert list(_dear_seconds()) == sorted(dear())


def _off_the_list() -> list[dict[str, Any]]:
    return [s for s in shapes() if shape_id(s) not in dear()]


@pytest.mark.parametrize("index", range(_SAMPLE))
def test_a_sample_off_the_dear_list_reads_in_time(index, places):
    off = _off_the_list()
    shape = off[index * len(off) // _SAMPLE]
    took = read_time(shape, kit()["sizes"]["fast"], places)
    assert took < cpu_bound(1), (shape_id(shape), took)


@pytest.mark.skipif(not WHOLE, reason="the whole kit runs with CHECK_TIME_WHOLE=1")
@pytest.mark.timeout(900)
@pytest.mark.parametrize("chunk", range(_CHUNKS))
def test_every_shape_off_the_dear_list_reads_in_time(chunk, places):
    fast = kit()["sizes"]["fast"]
    for shape in _off_the_list()[chunk::_CHUNKS]:
        took = read_time(shape, fast, places)
        assert took < cpu_bound(1), (shape_id(shape), took)


@pytest.mark.skipif(not WHOLE, reason="the whole kit runs with CHECK_TIME_WHOLE=1")
@pytest.mark.timeout(900)
@pytest.mark.parametrize("chunk", range(_CHUNKS))
def test_a_listed_shape_that_reads_in_no_time_leaves_the_list(chunk, places):
    fast = kit()["sizes"]["fast"]
    listed = [s for s in shapes() if shape_id(s) in dear()]
    for shape in listed[chunk::_CHUNKS]:
        took = read_time(shape, fast, places)
        assert took >= _NOT_DEAR_S, (f"{shape_id(shape)} reads in {took:.3f} s: take it off the list", took)


# --- The door -----------------------------------------------------------------

_DOOR_PLACES = ("editor", "admin-agent", "remote-user-editor", "remote-windows-editor")


_PROSE = "The quarterly report covers revenue, costs and the plan for next year.\n"


def _past_the_door() -> list[str]:
    """Prose by a here-document, one byte over the door, in two-byte
    letters, and at the body cap."""
    size = check_call.COMMAND_MAX_BYTES
    note = {"head": "cat > workspace/notes.md <<'EOF'\n", "unit": _PROSE, "tail": "EOF"}
    over = text(note, size - 80)
    return [over + "\n" * (size + 1 - len(over.encode())),
            text({**note, "unit": _PROSE.replace("e", "é")}, size),
            text(note, size * 8)]


@pytest.mark.parametrize("tool", tool_roles.names_of(tool_roles.SHELL))
def test_a_shell_command_past_the_door_is_refused_unread(tool, places):
    refused = check_call.sentence(check_call.SIZE, tool)
    for command in _past_the_door():
        assert len(command.encode()) > check_call.COMMAND_MAX_BYTES
        for place in _DOOR_PLACES:
            started = thread_cpu()
            decision, _ = path_policy.check_tool_access(tool, {"command": command}, places[place])
            took = thread_cpu() - started
            assert (decision.allowed, decision.reason) == (False, refused), place
            assert took < cpu_bound(0.01), (place, took)


def test_a_shell_command_at_the_door_is_read(places):
    size = check_call.COMMAND_MAX_BYTES
    command = text({"head": "cat > workspace/notes.md <<'EOF'\n", "unit": _PROSE, "tail": "EOF"}, size - 80)
    command += "\n" * (size - len(command.encode()))
    assert len(command.encode()) == size
    decision, _ = path_policy.check_tool_access("Bash", {"command": command}, places["editor"])
    assert decision.reason != check_call.sentence(check_call.SIZE, "Bash")


@pytest.mark.asyncio
async def test_the_door_answers_where_no_reader_lives(places, monkeypatch):
    from core import check_pool
    monkeypatch.setattr(check_pool, "_reader", None)
    command = _past_the_door()[0]
    for tool in tool_roles.names_of(tool_roles.SHELL):
        call = check_call.Call(question=check_call.ACCESS, context=places["editor"], tool_name=tool,
                               tool_input={"command": command})
        answer = await check_pool.read("s-door", call)
        assert answer.failure == "" and answer.path_decision(tool, call.tool_input).reason == (
            check_call.sentence(check_call.SIZE, tool))
    plain = check_call.Call(question=check_call.ACCESS, context=places["editor"], tool_name="Bash",
                            tool_input={"command": "ls"})
    assert (await check_pool.read("s-door", plain)).failure == check_call.NO_WORKER


# --- The limit ----------------------------------------------------------------
# The kit holds the rule at its own limit: a reading the check stops at half a
# second is stopped the same way at the server's ten. Every row of the limit
# reads in a real reader, as the server's calls are read: a process
# of the suite counts its other threads in the processor time a reading is
# stopped by and answers with, and its collector's passes over the suite's
# heap, which no stop cuts short. A reader has one thread and a small heap.

_LIMIT_S = 0.5
# A stopped reading still unwinds and frees what it built: at 1 MiB a quarter
# of a second more.
_MARGIN_S = 0.5
_WHOLE_CHUNKS = 48


class _Readers:
    """One real reader at a time, replaced as the server's pool replaces
    one: when it holds over ``check_call.MEMORY_KEPT_FACTOR`` times its
    start after a reading. No bound by the clock ends a reading here, so
    every answer is the reader's own."""

    def __init__(self, tree: Any) -> None:
        self._tree = tree
        self._one = self._start()

    def _start(self) -> Any:
        from tests._check_reader import Reader, reader_env
        return Reader(self._tree, env=reader_env(self._tree, HOME=str(path_policy._HOME)))

    def ask(self, call: check_call.Call, limit_s: float) -> check_call.Answer:
        sent, back, answer = self._one.ask(call, limit_s)
        assert sent == back, (sent, back)
        if answer.rss_kb > check_call.MEMORY_KEPT_FACTOR * self._one.ready["rss_kb"]:
            self._one.kill()
            self._one = self._start()
        return answer

    def kill(self) -> None:
        self._one.kill()


@pytest.fixture(scope="module")
def readers(tmp_path_factory):
    one = _Readers(tmp_path_factory.mktemp("readers"))
    yield one
    one.kill()


def _call(shape: dict[str, Any], size: int, places: dict) -> check_call.Call:
    return check_call.Call(question=check_call.ACCESS, context=places[shape["place"]], tool_name=shape["tool"],
                           tool_input=tool_input(shape, size))


def _ends_by_the_limit(answer: check_call.Answer, call: check_call.Call, limit_s: float, said: str) -> None:
    """The check's own answer, or a refusal for the limit or the memory wall,
    in no more than the limit and a margin of the reader's processor time."""
    assert answer.failure in ("", check_call.LATE, check_call.MEMORY), (said, answer.failure)
    assert answer.cpu_s < limit_s + cpu_bound(_MARGIN_S), (said, answer.cpu_s)
    if answer.failure:
        decision = answer.path_decision(call.tool_name, call.tool_input)
        assert (decision.allowed, decision.reason) == (False, check_call.sentence(answer.failure, call.tool_name))


@pytest.mark.parametrize("index", range(_SAMPLE))
def test_a_sample_of_the_kit_ends_by_the_limit(index, readers, places):
    """At the kit's middle size: there a reading the limit does not stop
    runs for seconds, so a row that holds no limit fails."""
    shape = shapes()[index * len(shapes()) // _SAMPLE]
    call = _call(shape, kit()["sizes"]["limit"][1], places)
    _ends_by_the_limit(readers.ask(call, _LIMIT_S), call, _LIMIT_S, shape_id(shape))


@pytest.mark.skipif(not WHOLE, reason="the whole kit runs with CHECK_TIME_WHOLE=1")
@pytest.mark.timeout(900)
@pytest.mark.parametrize("chunk", range(_WHOLE_CHUNKS))
def test_every_shape_at_every_size_ends_by_the_limit(chunk, readers, places):
    """Every shape at every size a shell's line can have. A tool that is no
    shell takes the body cap too: the door stands before a shell's longer
    command."""
    import config
    sizes = kit()["sizes"]["limit"]
    for shape in shapes()[chunk::_WHOLE_CHUNKS]:
        biggest = [] if shape["tool"] in tool_roles.names_of(tool_roles.SHELL) else [config.MAX_JSON_BODY_BYTES]
        for size in [*sizes, *biggest]:
            call = _call(shape, size, places)
            _ends_by_the_limit(readers.ask(call, _LIMIT_S), call, _LIMIT_S, f"{shape_id(shape)} at {size}")


def test_honest_long_commands_are_read_within_the_limit(readers, places):
    """The kinds of long command honest work sends are read, never refused
    for the time their reading takes: here at the kit's fast size, and in
    the whole kit at every size a Linux line can have, at the server's own
    limit."""
    import config
    sizes = kit()["sizes"]["everyday"] if WHOLE else [kit()["sizes"]["fast"]]
    for kind in everyday():
        for size in sizes:
            for place in kind["places"]:
                call = check_call.Call(question=check_call.ACCESS, context=places[place], tool_name=kind["tool"],
                                       tool_input={"command": text(kind["command"], size)})
                answer = readers.ask(call, float(config.COMMAND_CHECK_LIMIT_S))
                assert answer.failure == "", (kind["name"], size, place, answer.failure, answer.cpu_s)


def reads_in_a_straight_line(times: list[float], step: float = 2.6) -> bool:
    """Read at a size and at two and four times it: every step takes under
    ``step`` times the one before. A reading that grows by the square passes
    a bound at one size, and may pass the first step and not the second."""
    return all(later < step * earlier + 0.01 for earlier, later in zip(times, times[1:], strict=False))


def test_a_bend_at_any_step_fails_the_straight_line():
    assert reads_in_a_straight_line([0.1, 0.2, 0.4])
    assert not reads_in_a_straight_line([0.1, 0.3, 0.6])
    assert not reads_in_a_straight_line([0.1, 0.2, 0.6])


@pytest.mark.skipif(not WHOLE, reason="the whole kit runs with CHECK_TIME_WHOLE=1")
@pytest.mark.timeout(900)
def test_every_public_honest_kind_reads_in_a_straight_line(places):
    """A public row holds a text only when the check reads it in a straight
    line: each public kind at 64 KiB and at two and four times it, the
    better of two readings, at an even count of units and at an odd one,
    since a unit with a quote sign reads one way at each."""
    for kind in kit()["everyday"]:
        head, unit, tail = (kind["command"][k].replace("{D}", _DELETE) for k in ("head", "unit", "tail"))
        count = (64 * 1024 - len(head) - len(tail)) // len(unit) // 2 * 2
        for odd in (0, 1):
            times = []
            for units in (count, 2 * count, 4 * count):
                command, took = head + unit * (units + odd) + tail, []
                for _ in range(2):
                    with _stderr_under_tmp():
                        started = thread_cpu()
                        path_policy.check_tool_access(kind["tool"], {"command": command}, places[kind["places"][0]])
                        took.append(thread_cpu() - started)
                times.append(min(took))
            assert reads_in_a_straight_line(times), (kind["tool"], kind["name"], odd, times)


@pytest.mark.skipif(not WHOLE, reason="the whole kit runs with CHECK_TIME_WHOLE=1")
@pytest.mark.timeout(900)
@pytest.mark.parametrize("chunk", range(_CHUNKS))
def test_every_recorded_command_reads_far_from_the_limit(chunk, places):
    """Ordinary work: every command of the floor corpus, in an editor's
    place, reads in under half a second."""
    from tests.auth.test_floor_corpus import _inputs, _real
    commands = _inputs()["commands"]
    for entry in commands[chunk::_CHUNKS]:
        command = _real(entry["command"])
        with _stderr_under_tmp():
            started = thread_cpu()
            path_policy.check_tool_access("Bash", {"command": command}, places["editor"])
            took = thread_cpu() - started
        assert took < cpu_bound(0.5), (len(command), took)


# --- Through a real reader ----------------------------------------------------

_REAL_LIMIT_S = 1.0


def _dearest(count: int) -> list[dict[str, Any]]:
    seconds = _dear_seconds()
    by_id = {shape_id(s): s for s in shapes()}
    return [by_id[i] for i in sorted(seconds, key=lambda i: (-seconds[i], i))[:count]]


def _through_a_reader(tmp_path, listed: list[dict[str, Any]], places: dict, size: int) -> None:
    from tests._check_reader import Reader
    reader = Reader(tmp_path)
    try:
        plain = check_call.Call(question=check_call.ACCESS, context=places["editor"], tool_name="Bash",
                                tool_input={"command": "ls -la"})
        for shape in listed:
            call = _call(shape, size, places)
            sent, back, answer = reader.ask(call, _REAL_LIMIT_S)
            assert sent == back
            _ends_by_the_limit(answer, call, _REAL_LIMIT_S, f"{shape_id(shape)} at {size}")
            sent, back, after = reader.ask(plain, _REAL_LIMIT_S)
            assert (sent == back, after.failure) == (True, ""), shape_id(shape)
    finally:
        reader.kill()


def test_the_dearest_shapes_end_by_the_limit_in_a_reader(tmp_path, places):
    _through_a_reader(tmp_path, _dearest(3), places, kit()["sizes"]["limit"][-1])


@pytest.mark.skipif(not WHOLE, reason="the whole kit runs with CHECK_TIME_WHOLE=1")
@pytest.mark.timeout(900)
@pytest.mark.parametrize("chunk", range(_CHUNKS))
def test_every_dear_shape_ends_by_the_limit_in_a_reader(chunk, tmp_path, places):
    listed = sorted((s for s in shapes() if shape_id(s) in dear()), key=shape_id)[chunk::_CHUNKS]
    _through_a_reader(tmp_path, listed, places, kit()["sizes"]["limit"][-1])


# --- PowerShell's second reading ----------------------------------------------

def _second_reading_time(command: str) -> float:
    from auth.path_shell_powershell import _split_powershell_segments
    took = []
    for _ in range(3):
        started = thread_cpu()
        _split_powershell_segments(command, own_reading=True)
        took.append(thread_cpu() - started)
    return min(took)


@pytest.mark.parametrize("index", range(4))
def test_powershells_second_reading_grows_in_a_straight_line(index):
    """At the door's size, and twice a size against it: a reading that
    grows by the square passes a bound at one size and not a ratio."""
    growth = private()["growth"]
    shape = growth["shapes"][index]
    small, big = (_second_reading_time(text(shape["command"], size)) for size in growth["sizes"])
    assert big < growth["ratio"] * small + 0.01, (shape["name"], small, big)
    assert big < cpu_bound(1), (shape["name"], big)


def test_a_listed_powershell_line_ends_by_the_limit(readers, places):
    """A listed line at the door's size ends by the limit."""
    shape = private()["growth"]["shapes"][-1]
    call = check_call.Call(question=check_call.ACCESS, context=places["remote-windows-editor"],
                           tool_name="PowerShell",
                           tool_input={"command": text(shape["command"], check_call.COMMAND_MAX_BYTES - 64)})
    _ends_by_the_limit(readers.ask(call, _LIMIT_S), call, _LIMIT_S, shape["name"])


# --- The loop stays on time ----------------------------------------------------
# Real readers (``real_check_pool``) read while a tick of the test's loop
# measures how late it runs: the server's loop is never held by a reading,
# whatever the text and whichever door it came through.

_TICK_S = 0.01
_LATE_S = 0.25


async def _latest_tick_while(work):
    """``work``'s result, and the latest a tick of this loop ran meanwhile."""
    import asyncio
    loop = asyncio.get_running_loop()
    worst, done = 0.0, asyncio.Event()

    async def tick() -> None:
        nonlocal worst
        while not done.is_set():
            before = loop.time()
            await asyncio.sleep(_TICK_S)
            worst = max(worst, loop.time() - before - _TICK_S)

    # The tick runs once before the work starts, and the worst is read after
    # the tick ends: a stall in the work's last stretch, with no await after
    # it, is recorded only when the tick wakes.
    ticking = asyncio.create_task(tick())
    await asyncio.sleep(0)
    try:
        result = await work
    finally:
        done.set()
        await ticking
    return result, worst


def _slow_calls(count: int, places: dict) -> list[check_call.Call]:
    """The dearest shapes at the kit's largest size where the private kit is
    in the checkout, else kinds of honest work at the door's size: the loop
    stays on time for any text."""
    size = kit()["sizes"]["limit"][-1]
    if SHAPES.is_file() and DEAR.is_file():
        return [_call(shape, size, places) for shape in _dearest(count)]
    return [check_call.Call(question=check_call.ACCESS, context=places[kind["places"][0]], tool_name=kind["tool"],
                            tool_input={"command": text(kind["command"], size - 64)})
            for kind in everyday()[:count]]


def _long_path(size: int) -> str:
    """A path of ``size`` characters: the private kit's dear path where it is
    in the checkout, else one long name."""
    if SHAPES.is_file():
        return "/" + text(private()["path"], size - 1)
    return "/workspace/notes-" + "a" * (size - 20) + ".md"


@pytest.mark.asyncio
@pytest.mark.timeout(900)
async def test_the_loop_stays_on_time_while_readers_read(real_check_pool, places):
    import asyncio

    from core import check_pool
    from tests._timing import bound
    real_check_pool.until(lambda: len(real_check_pool.pids()) == 2)
    slow = _slow_calls(2, places)
    plain = check_call.Call(question=check_call.ACCESS, context=places["editor"], tool_name="Bash",
                            tool_input={"command": "ls -la"})
    with real_check_pool.limit(1.0):
        answers, late = await _latest_tick_while(asyncio.gather(
            *(check_pool.read(f"s-slow-{n}", call) for n, call in enumerate(slow)),
            check_pool.read("s-plain", plain)))
    for call, answer in zip([*slow, plain], answers, strict=True):
        _ends_by_the_limit(answer, call, 1.0, call.tool_name)
    assert answers[-1].failure == "" and answers[-1].decision.allowed
    assert late < bound(_LATE_S), late


_DOORS = [
    ("/v1/hooks/resolve-path", "api.hooks.paths", "path", {}),
    ("/v1/hooks/resolve-tool-arg-paths", "api.hooks.paths", None, {}),
    ("/v1/images/temp", "api.media.images", "abs_path", {}),
    ("/v1/hooks/file", "api.hooks.artifacts", "path", {}),
    ("/v1/hooks/media", "api.hooks.artifacts", "source", {"media_kind": "video"}),
    ("/v1/hooks/document-preview", "api.hooks.preview", "file_path", {}),
    ("/v1/hooks/files/pin", "api.hooks.pins", "path", {}),
    ("/v1/hooks/file-written", "api.hooks.lifecycle", "path", {}),
    ("/v1/hooks/apps/import", "api.hooks.app_deploy", "path", {}),
]


@pytest.mark.asyncio
@pytest.mark.timeout(900)
@pytest.mark.parametrize("door", range(len(_DOORS)))
async def test_every_path_door_keeps_the_loop_on_time(door, real_check_pool, places, monkeypatch):
    """Each hook route that judges a session's path, at 16 KB, at the longest
    path field and at the body cap: answered, and the loop stays on time."""
    import importlib
    from unittest.mock import AsyncMock

    import httpx

    import config
    from app import app
    from core.session import session_state
    from tests._timing import bound
    real_check_pool.until(lambda: len(real_check_pool.pids()) == 2)
    route, module, field, extra = _DOORS[door]
    monkeypatch.setattr(importlib.import_module(module), "verify_session_match_async", AsyncMock())
    monkeypatch.setattr(config, "COLLABORA_URL", "https://office.example")
    sid = f"s-door-{door}"
    monkeypatch.setitem(session_state._session_security, sid, places["editor"])
    transport = httpx.ASGITransport(app=app)

    def body_of(path: str) -> dict:
        return ({"session_id": sid, "items": [{"value": path}, {"value": path, "write": True}]}
                if field is None else {"session_id": sid, field: path, **extra})
    async with httpx.AsyncClient(transport=transport, base_url="http://check") as client:
        # A route's first call imports what it loads on first use, once a
        # process, which the images route takes a good part of a second to do:
        # no cost of a path.
        await client.post(route, json=body_of(_long_path(1024)), headers={"Authorization": "Bearer test"})
        for size in (16 * 1024, check_call.PATH_FIELD_MAX_CHARS, config.MAX_JSON_BODY_BYTES - 1024):
            response, late = await _latest_tick_while(
                client.post(route, json=body_of(_long_path(size)), headers={"Authorization": "Bearer test"}))
            assert response.status_code < 500, (route, size, response.status_code, response.text[:200])
            if size > check_call.PATH_FIELD_MAX_CHARS:
                assert 400 <= response.status_code < 500, (route, size, response.status_code)
            assert late < bound(_LATE_S), (route, size, late)


@pytest.mark.asyncio
async def test_a_long_page_address_keeps_the_loop_on_time(tmp_path, monkeypatch):
    """A page's address past the door's length, with no sign-in, on a server
    that serves the dashboard: refused before any route resolves it. Handed
    to the app as the server's parser hands it: a client library refuses
    such an address itself."""
    import config
    from app import app
    from tests._timing import bound
    (tmp_path / "index.html").write_text("<!doctype html><title>spa</title>")
    monkeypatch.setattr(config, "DASHBOARD_ENABLED", True)
    monkeypatch.setattr(config, "DASHBOARD_DIST", tmp_path)
    monkeypatch.setattr(config, "DASHBOARD_PUBLIC_URL", "")
    path, sent = _long_path(256 * 1024), []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
             "headers": [(b"host", b"check")], "client": ("127.0.0.1", 50000), "server": ("check", 80)}
    _, late = await _latest_tick_while(app(scope, receive, send))
    assert late < bound(_LATE_S), late
    assert [m["status"] for m in sent if m["type"] == "http.response.start"] == [414]


@contextlib.asynccontextmanager
async def _a_persons_files_client(tmp_path, monkeypatch):
    """The files API on an app of its own, the caller a signed-in manager of
    the agent."""
    import httpx
    from fastapi import FastAPI

    import config
    from api.agents import agents
    from auth.providers import UserContext, get_current_user
    from storage import database as task_store
    from storage.agents import agent_store
    (tmp_path / "agents" / "test-agent" / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", tmp_path / "agents")
    monkeypatch.setattr(agent_store, "agent_exists", lambda name: name == "test-agent")
    monkeypatch.setattr(task_store, "get_username_by_sub", lambda sub: "mgr")
    person = UserContext(sub="user-mgr", email="m@t.com", name="M", role="creator",
                         agents=["test-agent"], agent_roles={"test-agent": "manager"})

    async def _user():
        return person
    app = FastAPI()
    app.include_router(agents.router)
    app.dependency_overrides[get_current_user] = _user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://check") as client:
        # An app's first request builds what it builds once: no cost of a path.
        await client.post("/v1/agents/test-agent/mkdir", json={"path": "workspace/first"})
        yield client


@pytest.mark.asyncio
@pytest.mark.parametrize("route,field", [("create-file", "path"), ("mkdir", "path"), ("delete", "path"),
                                         ("rename", "old_path")])
async def test_a_persons_long_file_path_keeps_the_loop_on_time(route, field, tmp_path, monkeypatch):
    """A signed-in person's path in the files API, at 256 KiB and at the body
    cap: refused before it is resolved, and the loop stays on time. A path of
    short folder names, no line of the private kit."""
    import config
    from services.infra.path_confinement import PATH_TOO_LONG
    from tests._timing import bound
    async with _a_persons_files_client(tmp_path, monkeypatch) as client:
        for size in (256 * 1024, config.MAX_JSON_BODY_BYTES - 1024):
            path = "workspace/" + "a/" * ((size - 12) // 2) + "x"
            body = {field: path, **({"new_path": path[:-1] + "y"} if field == "old_path" else {})}
            response, late = await _latest_tick_while(client.post(f"/v1/agents/test-agent/{route}", json=body))
            assert (response.status_code, response.json().get("detail")) == (400, PATH_TOO_LONG), (route, size)
            assert late < bound(_LATE_S), (route, size, late)


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["zip", "zip-url"])
async def test_a_persons_long_download_list_keeps_the_loop_on_time(route, tmp_path, monkeypatch):
    """16,000 short paths in one download: refused by their count before any
    of them is read, and the loop stays on time."""
    import config
    from tests._timing import bound
    monkeypatch.setattr(config, "ZIP_MAX_PATHS", 500)
    paths = [f"workspace/f{i}" for i in range(16_000)]
    async with _a_persons_files_client(tmp_path, monkeypatch) as client:
        response, late = await _latest_tick_while(
            client.post(f"/v1/agents/test-agent/{route}", json={"paths": paths}))
    assert (response.status_code, response.json().get("detail")) == (
        413, "This download has 16000 files and folders, and one download takes at most 500."), route
    assert late < bound(_LATE_S), (route, late)


@pytest.mark.asyncio
@pytest.mark.timeout(900)
@pytest.mark.parametrize("route", ["move", "copy"])
async def test_a_persons_long_move_or_copy_list_keeps_the_loop_on_time(route, tmp_path, monkeypatch):
    """One name repeated to the body cap: refused by the count before any path
    is read, and the loop stays on time. At the count, a move of 500 names
    already in place answers with the loop on time too. One copy at most,
    whatever the list: the row is about the list, not the copies."""
    import config
    from tests._timing import bound
    monkeypatch.setattr(config, "FILE_OP_MAX_PATHS", 500, raising=False)
    monkeypatch.setattr(config, "COPY_MAX_ENTRIES", 1)
    count = (config.MAX_JSON_BODY_BYTES - 64) // len('"workspace/a.md",')
    at_cap = json.dumps({"src_paths": ["workspace/a.md"] * count, "dest_dir": "workspace"},
                        separators=(",", ":")).encode()
    assert config.MAX_JSON_BODY_BYTES - 64 <= len(at_cap) < config.MAX_JSON_BODY_BYTES
    headers = {"content-type": "application/json"}
    async with _a_persons_files_client(tmp_path, monkeypatch) as client:
        (tmp_path / "agents" / "test-agent" / "workspace" / "a.md").write_text("a")
        response, late = await _latest_tick_while(
            client.post(f"/v1/agents/test-agent/{route}", content=at_cap, headers=headers))
        assert (response.status_code, response.json().get("detail")) == (
            413, f"This {route} has {count} files and folders, and one {route} takes at most 500."), route
        assert late < bound(_LATE_S), (route, late)
        if route == "move":
            response, late = await _latest_tick_while(client.post(
                "/v1/agents/test-agent/move", json={"src_paths": ["workspace/a.md"] * 500, "dest_dir": "workspace"}))
            assert response.status_code == 200 and len(response.json()["moved"]) == 500, response.text[:200]
            assert late < bound(_LATE_S), ("a move at the count", late)


@pytest.mark.asyncio
@pytest.mark.timeout(900)
async def test_direct_llms_file_tools_keep_the_loop_on_time(real_check_pool, places, monkeypatch):
    from core.layers.direct import builtins
    from core.session import session_state
    from tests._timing import bound
    real_check_pool.until(lambda: len(real_check_pool.pids()) == 2)
    sid = "s-direct-loop"
    monkeypatch.setitem(session_state._session_security, sid, places["editor"])
    session = type("S", (), {"session_id": sid})()
    deep = _long_path(check_call.PATH_FIELD_MAX_CHARS)
    for name, args in (("Read", {"file_path": deep}), ("Write", {"file_path": deep, "content": "x"}),
                       ("Glob", {"pattern": deep + "*.md"})):
        (outcome, reason), late = await _latest_tick_while(
            builtins.gate(session, {"name": name, "input": args}, "dontAsk"))
        assert outcome in ("allow", "deny", "prompt"), (name, outcome, reason)
        assert late < bound(_LATE_S), (name, late)


# --- Paths ---------------------------------------------------------------------
# The private kit's path where a hook judges a session's path, in a thread or a
# reader: each judge reads it in a straight line.

_PATH_PLACES = ("workspace", "knowledge/shared/lib", "knowledge/shared/other/sub")


def _deep_path(base: str, size: int) -> str:
    return f"{base}/{text(private()['path'], size - len(base) - 1)}"


def _heard_time(path: str, ctx, sid: str) -> float:
    from api.hooks import paths
    took = []
    for _ in range(3):
        started = thread_cpu()
        paths.heard_file(sid, ctx, path)
        took.append(thread_cpu() - started)
    return min(took)


def test_a_heard_path_grows_in_a_straight_line(places, monkeypatch):
    """The listen hook's judge, at 16 KB and at its longest path."""
    import config
    monkeypatch.setattr(config, "AGENTS_DIR", path_policy._AGENTS_DIR)
    ctx = places["editor"]
    base = f"{ctx.agent}/users/{ctx.username}/workspace"
    small, big = (_heard_time(_deep_path(base, size), ctx, "s-heard")
                  for size in (16 * 1024, check_call.PATH_FIELD_MAX_CHARS))
    assert big < 2.6 * small + 0.01, (small, big)


@pytest.mark.parametrize("place", sorted(_matrix()))
def test_the_landing_judge_reads_the_longest_path_in_half_a_second(place, places, monkeypatch):
    """In every place, a read and a write, under the workspace and under the
    knowledge mirror."""
    import config
    from api.hooks import paths
    monkeypatch.setattr(config, "AGENTS_DIR", path_policy._AGENTS_DIR)
    ctx = places[place]
    for under in _PATH_PLACES:
        host = path_policy._AGENTS_DIR / _deep_path(f"{ctx.agent}/{under}", check_call.PATH_FIELD_MAX_CHARS)
        for writing in (False, True):
            started = thread_cpu()
            paths._judge("s-landing", ctx, host, writing=writing)
            took = thread_cpu() - started
            assert took < cpu_bound(0.5), (under, writing, took)


def test_every_comparison_under_a_folder_reads_the_longest_path_in_half_a_second(places, monkeypatch):
    """The file pins' candidates, and the engine state's rule for an app
    button's session: each takes the parts below its folder in one pass."""
    import dataclasses

    import config
    from api.hooks import pins
    monkeypatch.setattr(config, "AGENTS_DIR", path_policy._AGENTS_DIR)
    ctx = places["editor"]
    deep = _deep_path("workspace", check_call.PATH_FIELD_MAX_CHARS)
    started = thread_cpu()
    pins._file_pin_candidates(ctx, deep)
    assert thread_cpu() - started < cpu_bound(0.5)
    pressed = dataclasses.replace(ctx, app_press=True)
    resolved = path_policy._AGENTS_DIR / _deep_path(f"{ctx.agent}/workspace", check_call.PATH_FIELD_MAX_CHARS)
    for writing in (False, True):
        started = thread_cpu()
        path_policy._agent_state_denial(resolved, pressed, writing)
        assert thread_cpu() - started < cpu_bound(0.5), writing

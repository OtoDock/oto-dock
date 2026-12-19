"""The command check's contract (``auth/check_call.py``) and its door
(``core/check_pool.py``): what a call and an answer hold, that both cross
whole, which calls need no reading and who answers them, and that every
failure is a refusal in every field."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re

import pytest

import config
from auth import check_call, git_reads, path_policy
from auth.check_call import Answer, Call, Decision
from core import check_pool
from core.events import tool_roles
from tests._check_reader import read_in_thread
from tests._paths import PROXY_DIR
from tests.auth import test_floor_corpus as fc

_INPUTS = json.loads((fc.DATA / "inputs.json").read_text())
_EVERY_INPUT = (
    {}, {"command": "ls"}, {"file_path": "/workspace/a.md"}, {"path": "/workspace"}, {"pattern": "*.md"},
    {"url": "https://example.com/"}, {"query": "x"}, {"description": "x", "prompt": "ls"}, {"todos": []},
    {"file_path": "/workspace/a.md", "content": "x"}, {"notebook_path": "/workspace/a.ipynb"},
)


def _through_the_frame(call: Call) -> Answer:
    return asyncio.run(read_in_thread("s", call))


def _on_one_loop(row) -> None:
    """A record's row on one loop: a loop for each of its calls makes the
    row as long as the record is, under a loop that is slowed."""
    asyncio.run(row())


# --- A call that needs no reading ---------------------------------------------------------------------------

def test_a_call_that_needs_no_reading_is_one_the_check_allows_on_its_name():
    names = [*tool_roles.TOOL_ROLES, "mcp__files__read_document", "mcp__x__y", "SomeNewTool", ""]
    unread = 0
    for name in names:
        for tool_input in _EVERY_INPUT:
            if check_call.needs_reading(name, tool_input):
                continue
            unread += 1
            for place, ctx in fc._matrix().items():
                assert path_policy.check_tool_access(name, tool_input, ctx) == (path_policy._ALLOW, None), (name, place)
    assert unread > 100


def test_the_recorded_tool_calls_that_need_no_reading_are_allowed_in_every_place():
    unread = 0
    for tool, tool_input, *_ in _INPUTS["tool_calls"]:
        if check_call.needs_reading(tool, tool_input):
            continue
        unread += 1
        for place, ctx in fc._matrix().items():
            assert path_policy.check_tool_access(tool, tool_input, ctx) == (path_policy._ALLOW, None), (tool, place)
    assert unread


@pytest.mark.parametrize("name, tool_input", [
    ("Bash", {"command": "ls"}), ("PowerShell", {"command": "ls"}), ("Monitor", {"command": "ls"}),
    ("Read", {"file_path": "a"}), ("Write", {"file_path": "a"}), ("Glob", {"pattern": "*"}), ("Grep", {"pattern": "x"}),
    ("apply_patch", {"command": "x"}), ("WebFetch", {"url": "https://example.com"}), ("view_image", {"path": "a"}),
    ("SomeNewTool", {"note": "x"}), ("SomeNewTool", {"command": "ls"}), ("", {}), ("Bash", {}), ("Bash", None),
    ("Bash", {"command": "x" * check_call.COMMAND_MAX_BYTES}), ("Read", "no object"),
])
def test_every_other_call_is_read(name, tool_input):
    assert check_call.needs_reading(name, tool_input)


@pytest.mark.asyncio
@pytest.mark.parametrize("name, tool_input", [
    ("mcp__x__y", "no object"), ("mcp__x__y", None), ("Agent", None), ("TodoWrite", ["a"]), ("WebSearch", 3),
])
async def test_a_call_that_needs_no_reading_gets_the_checks_own_answer_where_it_stands(monkeypatch, name, tool_input):
    # The check refuses an input that is no object before the name's rule: the door asks it, and allows nothing itself.
    monkeypatch.setattr(check_pool, "_reader", None)
    assert not check_call.needs_reading(name, tool_input)
    for place, ctx in fc._matrix().items():
        answer = await check_pool.read("s", Call(check_call.ACCESS, ctx, tool_name=name, tool_input=tool_input))
        want, _plan = path_policy.check_tool_access(name, tool_input, ctx)
        assert not want.allowed and want.reason == path_policy.NOT_AN_OBJECT_REASON
        assert answer.failure == "" and answer.path_decision(name, tool_input) == want, place


# --- The size at the door -----------------------------------------------------------------------------------

def test_the_door_counts_a_commands_bytes():
    size = check_call.COMMAND_MAX_BYTES
    assert size == 1024 * 1024
    assert not check_call.over_door("x" * size) and check_call.over_door("x" * (size + 1))
    assert not check_call.over_door("\u00e9" * (size // 2)) and check_call.over_door("\u00e9" * (size // 2 + 1))
    assert not check_call.over_door("\u20ac" * (size // 3)) and check_call.over_door("\u20ac" * (size // 3 + 1))
    assert check_call.over_door("\ud800" * (size // 3 + 1))
    for other in (None, 3, b"x" * (size + 1), ["x" * (size + 1)], {}, ""):
        assert not check_call.over_door(other)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["Bash", "PowerShell", "Monitor"])
async def test_a_command_over_the_door_needs_no_reader_and_is_refused_with_its_sentence(monkeypatch, tool):
    asked: list[Call] = []

    async def reader(session_id, call):
        asked.append(call)
        return Answer(decision=Decision(True))

    monkeypatch.setattr(check_pool, "_reader", reader)
    over = {"command": "x" * (check_call.COMMAND_MAX_BYTES + 1)}
    under = {"command": "x" * check_call.COMMAND_MAX_BYTES}
    assert not check_call.needs_reading(tool, over) and check_call.needs_reading(tool, under)
    ctx = fc._matrix()["remote-windows-editor" if tool == "PowerShell" else "editor"]
    answer = await check_pool.read("s", Call(check_call.ACCESS, ctx, tool_name=tool, tool_input=over))
    assert asked == [] and answer.failure == ""
    decision = answer.path_decision(tool, over)
    assert not decision.allowed and decision.reason == check_call.sentence(check_call.SIZE, tool)
    assert decision.reason.endswith(check_call.SIZE_SENTENCE)
    # A reader that is handed such a command all the same refuses it unread.
    assert check_call.read(Call(check_call.ACCESS, ctx, tool_name=tool, tool_input=over)).decision == Decision(
        False, check_call.sentence(check_call.SIZE, tool))
    await check_pool.read("s", Call(check_call.ACCESS, ctx, tool_name=tool, tool_input=under))
    assert len(asked) == 1


# --- The frame ---------------------------------------------------------------------------------------------

def test_a_call_crosses_whole():
    for place, ctx in fc._matrix().items():
        call = Call(check_call.ACCESS, ctx, tool_name="Write", tool_input={"file_path": "~/a.md", "content": "x"}, cwd="/w")
        call_id, limit_s, got = check_call.unpack_call(check_call.pack_call(7, 10, call))
        assert (call_id, limit_s) == (7, 10.0) and isinstance(limit_s, float)
        assert got == call, place
        # ``ssh_hosts`` is left out of a context's own comparison.
        assert got.context.ssh_hosts == ctx.ssh_hosts, place
        assert dataclasses.asdict(got.context) == dataclasses.asdict(ctx), place


def test_an_answer_crosses_whole_as_plain_data():
    answers = [
        Answer(decision=Decision(True)),
        Answer(decision=Decision(False, "Bash denied: no", "ask", True)),
        Answer(decision=Decision(True, updated={"file_path": "/home/office/a.md"}), new_plan_file="p.md"),
        Answer(decision=Decision(True, updated={"a": 1, "b": [1, {"c": None}]}, replaces=True)),
        Answer(refusal=git_reads.JUDGE_REFUSAL),
        Answer(results=({"access_path": "/a", "allowed": True}, {"allowed": False, "error": "no"})),
        Answer(failure=check_call.LATE, cpu_s=10.01, rss_kb=71_000),
        Answer(decision=Decision(False, "a reason with \ud800 and é and \x00")),
    ]
    for answer in answers:
        frame = check_call.pack_answer(41, answer)
        assert isinstance(json.loads(frame.decode("utf-8", "surrogatepass")), dict)
        assert check_call.unpack_answer(frame) == (41, answer)


@pytest.mark.parametrize("unit", ["\\", '"', "\x01", "\u00e9", "\u4e00", "\U0001d11e", "\u2028", "\ud800"])
def test_an_answer_takes_no_more_bytes_for_a_text_than_the_request_that_brought_it(unit):
    """A path question's result carries its path three times. In UTF-8 each
    copy takes the bytes the path took in the request's own JSON, so the
    frame's bound follows the body cap (``check_worker.frame_max_bytes``)."""
    text = "/workspace/" + unit * 10_000
    brought = len(json.dumps(text, ensure_ascii=False).encode("utf-8", "surrogatepass"))
    answer = Answer(results=({"access_path": text, "path_ref_value": text, "sandbox_relative": text},))
    frame = check_call.pack_answer(7, answer)
    assert len(frame) < 3 * brought + 512, (unit, len(frame), brought)
    assert check_call.unpack_answer(frame) == (7, answer)


@pytest.mark.parametrize("frame", [
    b"", b"[]", b"null", b"{}", b"\xff", b'{"id": 1}', b"x" * 10,
    json.dumps({"id": True, "failure": "", "decision": None, "new_plan_file": None, "refusal": "", "results": [],
                "cpu_s": 0, "rss_kb": 0}).encode(),
    json.dumps({"id": 1, "failure": "fine", "decision": None, "new_plan_file": None, "refusal": "", "results": [],
                "cpu_s": 0, "rss_kb": 0}).encode(),
    json.dumps({"id": 1, "failure": "", "decision": {"allowed": 1, "reason": "", "permission_tier": "",
                                                      "destructive": False, "updated": None, "replaces": False},
                "new_plan_file": None, "refusal": "", "results": [], "cpu_s": 0, "rss_kb": 0}).encode(),
    json.dumps({"id": 1, "failure": "", "decision": "allowed", "new_plan_file": None, "refusal": "", "results": [],
                "cpu_s": 0, "rss_kb": 0}).encode(),
    json.dumps({"id": 1, "failure": "", "decision": None, "new_plan_file": 3, "refusal": "", "results": [],
                "cpu_s": 0, "rss_kb": 0}).encode(),
    json.dumps({"id": 1, "failure": "", "decision": None, "new_plan_file": None, "refusal": "", "results": ["x"],
                "cpu_s": 0, "rss_kb": 0}).encode(),
    json.dumps({"id": 1, "failure": "", "decision": None, "new_plan_file": None, "refusal": None, "results": [],
                "cpu_s": 0, "rss_kb": 0}).encode(),
    b"[" * 100_000,
])
def test_an_answer_of_any_other_shape_is_no_answer(frame):
    with pytest.raises(ValueError):
        check_call.unpack_answer(frame)


@pytest.mark.parametrize("cost", ["NaN", "Infinity", "-Infinity", "-0.5", "1" + "0" * 400, '"1.5"', "true", "null"])
def test_an_answer_whose_cost_is_no_time_is_no_answer(cost):
    """A reading's cost is counted against its session: one that is not
    finite, under nothing or past a number's range would pause a chat or
    end the pool's own job. Only a reader gone wrong writes one."""
    frame = ('{"id": 1, "failure": "", "decision": null, "new_plan_file": null, "refusal": "", "results": [], '
             f'"cpu_s": {cost}, "rss_kb": 0}}').encode()
    with pytest.raises(ValueError):
        check_call.unpack_answer(frame)
    whole = frame.replace(f'"cpu_s": {cost}'.encode(), b'"cpu_s": 2')
    assert check_call.unpack_answer(whole) == (1, Answer(cpu_s=2.0))


def test_a_frame_that_is_no_call_is_refused():
    import pickle
    call = Call(check_call.ACCESS, fc._matrix()["editor"])
    for value in ((1, 10.0, "a call"), ("1", 10.0, call), (1, 10, call), (1, 10.0, None)):
        with pytest.raises(ValueError):
            check_call.unpack_call(pickle.dumps(value))


# --- The answer that crosses is the check's own ------------------------------------------------------------

def test_every_recorded_tool_call_gets_the_checks_own_answer_through_the_frame():
    async def every_call() -> None:
        for tool, tool_input, *_ in _INPUTS["tool_calls"]:
            for place, ctx in fc._matrix().items():
                want, plan = path_policy.check_tool_access(tool, tool_input, ctx)
                got = await read_in_thread("s", Call(check_call.ACCESS, ctx, tool_name=tool, tool_input=tool_input))
                assert got.failure == "", (tool, place)
                assert got.path_decision(tool, tool_input) == want, (tool, place)
                assert got.new_plan_file == plan, (tool, place)

    _on_one_loop(every_call)


def test_recorded_commands_get_the_checks_own_answer_through_the_frame():
    commands = [entry["command"] for entry in _INPUTS["commands"]][::40]
    matrix = fc._matrix()

    async def every_command() -> None:
        for place in ("editor", "viewer", "remote-user-editor", "remote-windows-editor", "admin-agent"):
            tool = "PowerShell" if "windows" in place else "Bash"
            for command in commands:
                tool_input = {"command": command}
                want, _plan = path_policy.check_tool_access(tool, tool_input, matrix[place])
                got = await read_in_thread(
                    "s", Call(check_call.ACCESS, matrix[place], tool_name=tool, tool_input=tool_input))
                assert got.path_decision(tool, tool_input) == want, (place, command[:60])

    _on_one_loop(every_command)


def test_a_rewritten_input_crosses_as_the_key_that_changed():
    ctx = fc._matrix()["remote-user-editor"]
    tool_input = {"file_path": "~/notes/a.md", "content": "x" * 2_000_000}
    want, _plan = path_policy.check_tool_access("Write", tool_input, ctx)
    assert want.updated_input is not None and want.updated_input["file_path"] != tool_input["file_path"]
    answer = check_call.read(Call(check_call.ACCESS, ctx, tool_name="Write", tool_input=tool_input))
    assert answer.decision is not None and answer.decision.updated == {"file_path": want.updated_input["file_path"]}
    assert not answer.decision.replaces
    assert len(check_call.pack_answer(1, answer)) < 2048
    assert answer.path_decision("Write", tool_input) == want


def test_a_rewrite_that_drops_a_key_crosses_whole(monkeypatch):
    def rewrites(tool_name, tool_input, ctx, *, cwd=None):
        return path_policy.PathDecision(True, updated_input={"file_path": "/b"}), None

    monkeypatch.setattr(path_policy, "check_tool_access", rewrites)
    tool_input = {"file_path": "/a", "extra": 1}
    answer = _through_the_frame(Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="Read", tool_input=tool_input))
    assert answer.decision == Decision(True, updated={"file_path": "/b"}, replaces=True)
    assert answer.path_decision("Read", tool_input).updated_input == {"file_path": "/b"}


def test_a_judges_git_command_gets_the_readers_own_answer():
    ctx = fc._matrix()["judge"]
    for command in ("git log --no-textconv", "git log", "git push", "ls", "", "git diff --no-textconv --no-ext-diff"):
        got = _through_the_frame(Call(check_call.GIT_READ, ctx, command=command))
        assert (got.failure, got.refusal) == ("", git_reads.git_read_refusal(command)), command


def test_a_path_question_answers_with_the_resolution_and_the_role_check():
    from services import path_policy_v2 as v2
    matrix = fc._matrix()
    texts = ["/workspace/a.md", "/config/agent.md", "/users/bob/workspace/x", "~/a.md", "/etc/passwd", "a/../b", "",
             "/knowledge/shared/lib/x.md", "C:\\Users\\frank\\a.md"]
    for place in ("editor", "viewer", "remote-user-editor", "remote-full-viewer", "remote-windows-editor", "external"):
        ctx = matrix[place]
        policy = v2.context_from_security(ctx)
        for writing in (False, True):
            items = tuple({"text": text, "writing": writing} for text in texts)
            single = [_through_the_frame(Call(check_call.PATH, ctx, items=(item,))).results[0] for item in items]
            batch = _through_the_frame(Call(check_call.PATHS, ctx, items=items)).results
            for text, one, many in zip(texts, single, batch, strict=True):
                res = v2.resolve_path_for_session(policy, text, writing=writing)
                role = path_policy.enforce_agent_tree_rbac(res, ctx, writing=writing)
                assert (one["allowed"], one["access_path"], one["error"]) == (res.allowed, res.access_path, res.error)
                assert (one["role_allowed"], one["role_reason"]) == (role.allowed, role.reason), (place, text)
                declared = v2.resolve_path_batch(policy, [v2.ResolveItem(raw_path=text, write=writing)])[0]
                assert (many["allowed"], many["access_path"], many["error"]) == (
                    declared.allowed, declared.access_path, declared.error), (place, text)
                assert set(one) == set(many) and all(isinstance(key, str) for key in one)


# --- Every failure is a refusal ----------------------------------------------------------------------------

def test_a_reading_that_raises_is_a_refusal_and_its_error_line_holds_no_text(monkeypatch, caplog):
    secret = "the text that was read"

    def raises(tool_name, tool_input, ctx, *, cwd=None):
        raise RuntimeError(secret)

    monkeypatch.setattr(path_policy, "check_tool_access", raises)
    call = Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="Bash", tool_input={"command": secret})
    with caplog.at_level("ERROR", logger="otodock.check"):
        answer = _through_the_frame(call)
    assert answer == Answer(failure=check_call.RAISED)
    assert not answer.path_decision("Bash", call.tool_input).allowed
    assert "RuntimeError" in caplog.text and secret not in caplog.text


def test_a_reading_that_meets_the_memory_wall_is_a_refusal(monkeypatch):
    def raises(tool_name, tool_input, ctx, *, cwd=None):
        raise MemoryError

    monkeypatch.setattr(path_policy, "check_tool_access", raises)
    call = Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="Bash", tool_input={"command": "ls"})
    assert check_call.read_or_refuse(call) == Answer(failure=check_call.MEMORY)


def test_a_question_the_contract_does_not_hold_is_a_refusal():
    assert check_call.read_or_refuse(Call("other", fc._matrix()["editor"])) == Answer(failure=check_call.RAISED)


@pytest.mark.parametrize("answer", [
    Answer(), Answer(failure=check_call.LATE, decision=Decision(True)), Answer(failure="a new failure"),
    Answer(refusal=""), Answer(results=({"allowed": True},)),
    *(Answer(failure=failure) for failure in sorted(check_call.FAILURES)),
])
def test_an_answer_with_a_failure_or_with_no_decision_allows_nothing(answer):
    for tool in ("Bash", "PowerShell", "apply_patch", "Read", "mcp__x__y", ""):
        decision = answer.path_decision(tool, {"command": "ls"})
        assert not decision.allowed and decision.reason, (tool, answer)
        assert decision.updated_input is None


_OPEN = Answer(decision=Decision(True, updated={"file_path": "/x"}), new_plan_file="p.md", refusal="",
               results=({"allowed": True, "role_allowed": True, "access_path": "/x", "error": ""},) * 2)


def _calls(ctx):
    items = ({"text": "/workspace/a"}, {"text": "/workspace/b", "writing": True})
    return [
        Call(check_call.ACCESS, ctx, tool_name="Bash", tool_input={"command": "ls"}),
        Call(check_call.ACCESS, ctx, tool_name="Read", tool_input={"file_path": "/workspace/a"}),
        Call(check_call.GIT_READ, ctx, tool_name="Bash", command="git log"),
        Call(check_call.GIT_READ, ctx, command="git log"),
        Call(check_call.PATH, ctx, items=items[:1]),
        Call(check_call.PATHS, ctx, items=items),
    ]


@pytest.mark.parametrize("failure", [*sorted(check_call.FAILURES), "a new failure"])
def test_a_failed_answer_is_closed_in_every_field_whatever_else_it_held(failure):
    for call in _calls(fc._matrix()["editor"]):
        got = check_call.sealed(call, dataclasses.replace(_OPEN, failure=failure, cpu_s=1.5, rss_kb=9))
        named = failure if failure in check_call.FAILURES else check_call.FRAME
        words = check_call.sentence(named, call.tool_name)
        assert got.failure == named and (got.cpu_s, got.rss_kb) == (1.5, 9)
        assert got.new_plan_file is None
        if call.question == check_call.ACCESS:
            assert got.decision == Decision(False, words)
            assert got.path_decision(call.tool_name, call.tool_input) == path_policy.PathDecision(False, words)
        elif call.question == check_call.GIT_READ:
            # The judge's caller allows on an empty refusal: a failed reading's is never empty.
            assert got.refusal == words and got.decision is None
        else:
            assert len(got.results) == len(call.items)
            for result in got.results:
                assert result["allowed"] is False and result["role_allowed"] is False
                assert result["error"] == words and result["access_path"] == ""
        assert got == check_call.closed(call, named) or (got.cpu_s, got.rss_kb) == (1.5, 9)


def test_an_answer_that_lacks_what_its_question_answers_with_is_a_failure_of_the_frame():
    ctx = fc._matrix()["editor"]
    access, _read, git, _git, path, paths = _calls(ctx)
    assert check_call.sealed(access, Answer()).failure == check_call.FRAME
    assert check_call.sealed(access, Answer(refusal="", results=_OPEN.results)).decision == Decision(
        False, check_call.sentence(check_call.FRAME, "Bash"))
    for call, results in ((path, ()), (path, _OPEN.results), (paths, _OPEN.results[:1]),
                          (paths, ({"allowed": True}, {"allowed": True, "role_allowed": True})),
                          (paths, ({"allowed": 1, "role_allowed": True},) * 2)):
        got = check_call.sealed(call, Answer(results=results))
        assert got.failure == check_call.FRAME and len(got.results) == len(call.items)
        assert not any(result["allowed"] or result["role_allowed"] for result in got.results)
    whole = Answer(results=_OPEN.results)
    assert check_call.sealed(paths, whole) is whole
    assert check_call.sealed(git, Answer(refusal="")).failure == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", sorted(check_call.FAILURES))
async def test_the_door_hands_out_no_failed_answer_that_could_allow(monkeypatch, failure):
    async def reader(session_id, call):
        return dataclasses.replace(_OPEN, failure=failure)

    monkeypatch.setattr(check_pool, "_reader", reader)
    for call in _calls(fc._matrix()["judge"]):
        got = await check_pool.read("s", call)
        assert got.failure == failure
        assert got.refusal or call.question != check_call.GIT_READ
        assert got.decision is None or not got.decision.allowed
        assert not any(result["allowed"] or result["role_allowed"] for result in got.results)


def test_each_failure_has_its_sentence_and_each_tool_its_prefix():
    assert check_call.sentence(check_call.LATE, "Bash") == "Bash denied: " + check_call.LATE_SENTENCE
    assert check_call.sentence(check_call.MEMORY, "PowerShell") == "PowerShell denied: " + check_call.LATE_SENTENCE
    assert check_call.sentence(check_call.LATE, "apply_patch") == "apply_patch denied: " + check_call.LATE_CALL_SENTENCE
    assert check_call.sentence(check_call.LATE, "Read") == check_call.LATE_CALL_SENTENCE
    assert check_call.sentence(check_call.BUSY, "Monitor") == "Bash denied: " + check_call.BUSY_SENTENCE
    assert check_call.sentence(check_call.BUSY, "") == check_call.BUSY_CALL_SENTENCE
    assert check_call.sentence(check_call.PAUSED, "Bash") == (
        "Bash denied: This chat's commands took too long to check. Wait 30 seconds, then send shorter commands.")
    assert check_call.sentence(check_call.PAUSED, "Write") == (
        "This chat's calls took too long to check. Wait 30 seconds before you try again.")
    assert check_call.sentence(check_call.PAUSED, "apply_patch") == (
        "apply_patch denied: This chat's calls took too long to check. Wait 30 seconds before you try again.")
    assert check_call.sentence(check_call.SIZE, "Bash") == "Bash denied: " + check_call.SIZE_SENTENCE
    assert check_call.sentence(check_call.SIZE, "PowerShell") == "PowerShell denied: " + check_call.SIZE_SENTENCE
    assert check_call.sentence(check_call.SIZE, "Read") == check_call.SIZE_CALL_SENTENCE
    assert check_call.sentence(check_call.SIZE, "") == check_call.SIZE_CALL_SENTENCE
    assert check_call.sentence(check_call.SIZE, "apply_patch") == "apply_patch denied: " + check_call.SIZE_CALL_SENTENCE
    assert check_call.SIZE in check_call.FAILURES
    for failure in (check_call.NO_WORKER, check_call.RAISED, check_call.WORKER_ENDED, check_call.WRONG_ID,
                    check_call.FRAME, "", "a new failure"):
        assert check_call.sentence(failure) == check_call.UNAVAILABLE_CALL_SENTENCE, failure
        assert check_call.sentence(failure, "mcp__x__y") == check_call.UNAVAILABLE_CALL_SENTENCE
        assert check_call.sentence(failure, "Bash") == "Bash denied: " + check_call.UNAVAILABLE_SENTENCE


def test_the_sentences_for_a_tool_that_is_no_shell_are_the_contracts_own():
    assert check_call.LATE_CALL_SENTENCE == "This call took too long to check, so it was not run."
    assert check_call.BUSY_CALL_SENTENCE == (
        "OtoDock is checking other calls, so this one was not run. Wait a few seconds before you try it again.")
    assert check_call.UNAVAILABLE_CALL_SENTENCE == (
        "OtoDock cannot check calls right now, so this one was not run. If it happens again, stop and tell an admin.")
    assert check_call.PAUSED_CALL_SENTENCE == (
        "This chat's calls took too long to check. Wait {wait} before you try again.")
    assert check_call.PAUSED_SENTENCE == (
        "This chat's commands took too long to check. Wait {wait}, then send shorter commands.")


@pytest.mark.parametrize("limit_s, words", [
    (1.0, "3 seconds"), (2.5, "8 seconds"), (10.0, "30 seconds"), (29.0, "87 seconds"), (29.9, "2 minutes"),
    (30.0, "2 minutes"), (40.0, "2 minutes"), (45.0, "3 minutes"), (60.0, "3 minutes"),
])
def test_a_pauses_sentence_says_how_long_the_pause_is_at_the_limit_an_install_sets(monkeypatch, limit_s, words):
    """An agent that waits as long as the sentence says is read again: the
    time said is the pause's own, rounded up, never the default's."""
    assert check_call.pause_words(limit_s) == words
    monkeypatch.setattr(config, "COMMAND_CHECK_LIMIT_S", limit_s)
    assert check_call.pause_words() == words
    for tool in ("Bash", "PowerShell", "Read", ""):
        assert f" Wait {words}" in check_call.sentence(check_call.PAUSED, tool)
    said = int(words.split()[0]) * (60 if words.endswith("minutes") else 1)
    assert said >= check_call.ALLOWANCE_PAUSE_LIMITS * limit_s > said - (60 if words.endswith("minutes") else 1)
    call = Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="Bash", tool_input={"command": "ls"})
    assert check_call.closed(call, check_call.PAUSED).decision.reason == check_call.sentence(check_call.PAUSED, "Bash")


def test_each_sentence_is_one_a_person_can_read():
    names = [name for name in vars(check_call) if name.endswith("_SENTENCE")]
    assert len(names) == 10
    for name in names:
        text = getattr(check_call, name).replace("{wait}", "30 seconds")
        for one in re.split(r"(?<=\.) ", text):
            assert len(one.split()) <= 20 and one.endswith("."), (name, one)
        assert not re.search(r"[()\[\]{};_—–`]", text), name


# --- The door ----------------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_with_no_reader_a_call_that_needs_a_reading_is_refused(monkeypatch):
    monkeypatch.setattr(check_pool, "_reader", None)
    ctx = fc._matrix()["editor"]
    for call in _calls(ctx):
        answer = await check_pool.read("s", call)
        assert answer == check_call.closed(call, check_call.NO_WORKER) and answer.failure == check_call.NO_WORKER


@pytest.mark.asyncio
async def test_a_call_allowed_on_its_name_never_reaches_a_reader(monkeypatch):
    asked: list[Call] = []

    async def reader(session_id, call):
        asked.append(call)
        return Answer(failure=check_call.BUSY)

    ctx = fc._matrix()["editor"]
    for installed in (None, reader):
        monkeypatch.setattr(check_pool, "_reader", installed)
        for tool, tool_input in (("mcp__files__write", {"content": "x" * 100_000}), ("TodoWrite", {"todos": []}),
                                 ("Agent", {"description": "x", "prompt": "ls"})):
            answer = await check_pool.read("s", Call(check_call.ACCESS, ctx, tool_name=tool, tool_input=tool_input))
            assert answer.failure == "" and answer.path_decision(tool, tool_input) == path_policy._ALLOW
    assert asked == []


@pytest.mark.asyncio
async def test_a_reader_that_fails_is_a_refusal(monkeypatch, caplog):
    async def reader(session_id, call):
        raise OSError("the pipe is gone")

    monkeypatch.setattr(check_pool, "_reader", reader)
    call = Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="Bash", tool_input={"command": "ls"})
    with caplog.at_level("ERROR", logger="otodock.check"):
        assert await check_pool.read("s", call) == check_call.closed(call, check_call.RAISED)
    assert "a reader failed" in caplog.text


@pytest.mark.asyncio
async def test_the_suites_reader_is_installed_and_answers_as_the_check():
    assert check_pool._reader is read_in_thread
    ctx = fc._matrix()["editor"]
    for tool_input in ({"command": "ls -la"}, {"command": "cat /users/bob/workspace/x"}, {"command": ""}):
        want, _plan = path_policy.check_tool_access("Bash", tool_input, ctx)
        got = await check_pool.read("s", Call(check_call.ACCESS, ctx, tool_name="Bash", tool_input=tool_input))
        assert got.path_decision("Bash", tool_input) == want


def test_the_reader_in_the_tests_own_thread_comes_from_the_suites_fixture_alone():
    conftest = (PROXY_DIR / "tests" / "conftest.py").read_text(encoding="utf-8")
    assert conftest.count("install_reader(read_in_thread)") == 1
    assert "def check_reader_in_thread():" in conftest
    for path in PROXY_DIR.rglob("*.py"):
        rel = path.relative_to(PROXY_DIR).as_posix()
        if rel.startswith(("tests/", "venv/")):
            continue
        assert "_check_reader" not in path.read_text(encoding="utf-8"), rel


def test_install_reader_gives_back_the_one_it_replaced():
    async def other(session_id, call):
        return check_call.ALLOWED

    previous = check_pool.install_reader(other)
    try:
        assert previous is read_in_thread and check_pool._reader is other
    finally:
        assert check_pool.install_reader(previous) is other
    assert check_pool._reader is read_in_thread


def test_nothing_but_the_pool_installs_a_reader():
    callers = []
    for path in PROXY_DIR.rglob("*.py"):
        rel = path.relative_to(PROXY_DIR).as_posix()
        if rel.startswith(("tests/", "venv/")) or "/venv/" in rel:
            continue
        if "install_reader(" in path.read_text(encoding="utf-8"):
            callers.append(rel)
    assert callers == ["core/check_pool.py"]


# --- The keys ----------------------------------------------------------------------------------------------

def test_the_two_keys_have_their_defaults_and_their_bounds():
    import os

    import config_limits
    from configuration import readers
    assert config.COMMAND_CHECK_LIMIT_S == 10.0
    assert config.COMMAND_CHECK_WORKERS == (2 if len(os.sched_getaffinity(0)) > 1 else 1)
    assert config_limits._cores() == len(os.sched_getaffinity(0))
    assert readers._parse_float("COMMAND_CHECK_LIMIT_S", "0.01", 10.0, 1.0) == 1.0
    assert {"COMMAND_CHECK_LIMIT_S", "COMMAND_CHECK_WORKERS"} <= config._CFG_KEYS_READ
    example = (PROXY_DIR.parent / "config.env.example").read_text(encoding="utf-8")
    assert "# COMMAND_CHECK_LIMIT_S=10\n" in example and "# COMMAND_CHECK_WORKERS=2\n" in example


def test_the_queues_limit_is_the_outer_bound_and_two_seconds_and_eight_for_a_path():
    assert check_call.queue_limit_s(check_call.ACCESS, 10.0) == 32.0
    assert check_call.queue_limit_s(check_call.GIT_READ, 10.0) == 32.0
    assert check_call.queue_limit_s(check_call.PATH, 10.0) == check_call.queue_limit_s(check_call.PATHS, 60.0) == 8.0
    assert check_call.SESSION_WAITING_MAX == 64
    assert (check_call.ALLOWANCE_LIMITS, check_call.ALLOWANCE_WINDOW_LIMITS, check_call.ALLOWANCE_PAUSE_LIMITS) == (
        2.0, 6.0, 3.0)
    assert check_call.MEMORY_WALL_EXTRA_BYTES == 128 * 1024 * 1024

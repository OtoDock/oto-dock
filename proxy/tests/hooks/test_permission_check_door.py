"""The permission hook asks the command check through its one door
(``core/check_pool.py``): it reads no call's text itself, a reading that
failed is a refusal with its own sentence in every mode, and for want of a
reader the hook's route holds the call (a 503)."""

from __future__ import annotations

import ast
import json

import pytest

from api.hooks import permission, routing
from auth import check_call, git_reads
from auth.check_call import Answer, Call, Decision
from core import check_pool
from core.execution_layer import PERMISSION_MODES
from tests._paths import PROXY_DIR
from tests.auth import test_floor_corpus as fc

_MODES = sorted({*PERMISSION_MODES, "auto", "default"})
_PLACES = ("editor", "manager", "admin", "admin-agent", "service", "judge")
_CLIENTS = ("dashboard", "task")
_OPEN = Answer(decision=Decision(True, permission_tier="read"), refusal="", new_plan_file="p.md",
               results=({"allowed": True, "role_allowed": True},))


@pytest.fixture
def session(monkeypatch):
    """A session whose lookups are stubbed: the row sets its mode, its
    client and its place."""
    state = {"mode": "auto", "client": "task", "place": "editor"}
    monkeypatch.setattr(permission, "record_hook_activity", lambda sid: None)
    monkeypatch.setattr(routing, "get_meeting_session_info", lambda sid: None)
    monkeypatch.setattr(permission, "get_session_mode", lambda sid: state["mode"])
    monkeypatch.setattr(permission, "get_session_client_type", lambda sid: state["client"])
    monkeypatch.setattr(permission, "get_session_security", lambda sid: fc._matrix()[state["place"]])
    from services import path_policy_v2
    monkeypatch.setattr(path_policy_v2, "check_target_still_valid", lambda ctx: "")
    return state


def _reader(monkeypatch, answer_of):
    asked: list[tuple[str, Call]] = []

    async def reader(session_id: str, call: Call) -> Answer:
        asked.append((session_id, call))
        return answer_of(call)

    monkeypatch.setattr(check_pool, "_reader", reader)
    return asked


def test_the_hook_reads_no_calls_text_itself():
    tree = ast.parse((PROXY_DIR / "api" / "hooks" / "permission.py").read_text(encoding="utf-8"))
    called = {getattr(node.func, "attr", getattr(node.func, "id", "")) for node in ast.walk(tree)
              if isinstance(node, ast.Call)}
    assert not called & {"check_tool_access", "git_read_refusal", "resolve_path_for_session", "resolve_path_batch",
                         "_check_bash", "_check_powershell", "read_or_refuse", "guarded_read"}
    assert not hasattr(permission, "check_tool_access")
    assert "read" in called and "await check_pool.read(" in ast.unparse(tree)


@pytest.mark.asyncio
async def test_the_hook_asks_the_door_with_the_sessions_id_and_the_call_as_it_came(session, monkeypatch):
    asked = _reader(monkeypatch, lambda call: Answer(decision=Decision(True, permission_tier="read")))
    out = await permission.decide_tool_permission("sess-1", "Bash", {"command": "ls"}, cwd="/work")
    assert out["decision"] == "allow"
    assert asked == [("sess-1", Call(check_call.ACCESS, fc._matrix()["editor"], tool_name="Bash",
                                     tool_input={"command": "ls"}, cwd="/work"))]
    asked.clear()
    await permission.decide_tool_permission("sess-1", "Bash", None)
    assert asked[0][1].tool_input == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", sorted(check_call.FAILURES))
async def test_a_reading_that_failed_is_a_refusal_with_its_sentence_in_every_mode(session, monkeypatch, failure):
    """The reader hands back an answer whose other fields would allow: the
    failure alone decides."""
    import dataclasses
    asked = _reader(monkeypatch, lambda call: dataclasses.replace(_OPEN, failure=failure))
    for mode in _MODES:
        for client in _CLIENTS:
            for place in _PLACES:
                session.update(mode=mode, client=client, place=place)
                for tool, tool_input in (("Bash", {"command": "ls"}), ("Read", {"file_path": "/workspace/a.md"}),
                                         ("apply_patch", {"command": "*** Begin Patch\n*** End Patch"})):
                    out = await permission.decide_tool_permission("s", tool, tool_input)
                    where = (mode, client, place, tool)
                    assert out == {"decision": "deny", "reason": check_call.sentence(failure, tool)}, where
                    assert isinstance(out, permission.CheckUnavailable) == (failure == check_call.NO_WORKER), where
    assert len(asked) == len(_MODES) * len(_CLIENTS) * len(_PLACES) * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", sorted(check_call.FAILURES))
async def test_a_judges_git_reading_that_failed_never_allows_whatever_its_refusal_holds(
        session, monkeypatch, failure):
    """The judge's caller allows on an empty refusal: a failed reading's
    never decides, empty or not."""
    def answer_of(call: Call) -> Answer:
        if call.question == check_call.ACCESS:
            return Answer(decision=Decision(True, permission_tier="edit"))
        return Answer(failure=failure, refusal="")

    asked = _reader(monkeypatch, answer_of)
    session.update(mode="judge", client="task", place="judge")
    out = await permission.decide_tool_permission("s", "Bash", {"command": "git log -1"})
    assert out == {"decision": "deny", "reason": check_call.sentence(failure, "Bash")}
    assert isinstance(out, permission.CheckUnavailable) == (failure == check_call.NO_WORKER)
    assert [call.question for _sid, call in asked] == [check_call.ACCESS, check_call.GIT_READ]
    assert asked[1] == ("s", Call(check_call.GIT_READ, fc._matrix()["judge"], tool_name="Bash", command="git log -1"))


@pytest.mark.asyncio
async def test_a_judges_git_reading_runs_on_the_checks_own_empty_refusal_alone(session, monkeypatch):
    refusal = [""]

    def answer_of(call: Call) -> Answer:
        if call.question == check_call.ACCESS:
            return Answer(decision=Decision(True, permission_tier="edit"))
        return Answer(refusal=refusal[0])

    _reader(monkeypatch, answer_of)
    session.update(mode="judge", client="task", place="judge")
    assert await permission.decide_tool_permission("s", "Bash", {"command": "git log -1"}) == {"decision": "allow"}
    refusal[0] = git_reads.FLAGS_SENTENCE
    assert await permission.decide_tool_permission("s", "Bash", {"command": "git log -1"}) == {
        "decision": "deny", "reason": git_reads.FLAGS_SENTENCE}


@pytest.mark.asyncio
async def test_a_judges_git_reading_through_the_suites_reader_is_the_checks(session):
    session.update(mode="judge", client="task", place="judge")
    for command, reads in (("git log --no-textconv -1", True), ("git push", False), ("git log -1", False)):
        out = await permission.decide_tool_permission("s", "Bash", {"command": command})
        assert (out["decision"] == "allow") is reads, command
        if not reads:
            assert out["reason"] in (git_reads.git_read_refusal(command), git_reads.JUDGE_REFUSAL)


@pytest.mark.asyncio
async def test_a_call_that_needs_no_reading_reaches_no_reader(session, monkeypatch):
    asked = _reader(monkeypatch, lambda call: Answer(failure=check_call.BUSY))
    for mode in ("auto", "dontAsk"):
        session.update(mode=mode)
        out = await permission.decide_tool_permission("s", "TodoWrite", {"todos": []})
        assert out["decision"] == "allow"
    assert asked == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool, place", [("Bash", "editor"), ("PowerShell", "remote-windows-editor")])
async def test_a_command_over_the_door_is_refused_with_its_sentence_and_no_reader(session, monkeypatch, tool, place):
    asked = _reader(monkeypatch, lambda call: Answer(decision=Decision(True)))
    over = {"command": "x" * (check_call.COMMAND_MAX_BYTES + 1)}
    for mode in _MODES:
        session.update(mode=mode, place=place)
        out = await permission.decide_tool_permission("s", tool, over)
        assert out == {"decision": "deny", "reason": check_call.sentence(check_call.SIZE, tool)}, mode
        assert not isinstance(out, permission.CheckUnavailable)
    assert asked == []


@pytest.mark.asyncio
async def test_with_no_reader_the_hooks_route_holds_the_call(session, monkeypatch):
    monkeypatch.setattr(check_pool, "_reader", None)
    decision = permission.decide_tool_permission("s", "Bash", {"command": "ls"})
    resp = await permission._answer_with_keepalive(decision, {"decision": "deny"})
    assert resp.status_code == 503
    assert json.loads(resp.body) == {"error": check_call.UNAVAILABLE_ERROR,
                                     "reason": "Bash denied: " + check_call.UNAVAILABLE_SENTENCE}


@pytest.mark.asyncio
async def test_a_refusal_of_the_check_itself_is_the_hooks_as_before(session):
    out = await permission.decide_tool_permission("s", "Bash", {"command": "rm -rf /"})
    assert out["decision"] == "deny" and out["reason"].startswith("Bash denied: ")
    assert not isinstance(out, permission.CheckUnavailable)
    out = await permission.decide_tool_permission("s", "Bash", {"command": "ls"})
    assert out["decision"] == "allow"

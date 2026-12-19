"""A refusal of the platform reads as a sentence in every first-party tool.

The tools that read a platform answer turn a refused call into what was not
done, then the route's own sentence for why (``_refusal.py``, a copy of
``mcps/_shared/refusal.py`` in each), else one of three fixed sentences. The
raw answer (its JSON, its status) never reaches the agent, which passes what
it reads on to a person.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys

import httpx
import pytest

from tests._paths import CUSTOM_MCPS, REPO_ROOT, load_mcp_server

REFERENCE = REPO_ROOT / "mcps" / "_shared" / "refusal.py"
# Every tool that carries a copy, and one call of each that the platform refuses.
CALLS: tuple[tuple[str, str, dict], ...] = (
    ("agent-config-mcp", "reload_session", {"reason": "A tool was enabled."}),
    ("agent-creator-mcp", "propose_move", {"agent": "alpha", "department_id": "dept-1", "level_id": "lvl-2"}),
    ("call-control-mcp", "end_call", {"reason": "The caller said goodbye."}),
    ("checks-mcp", "attach_check", {"name": "coding"}),
    ("conversations-mcp", "list_people", {}),
    ("delegation-mcp", "delegate", {"name": "Draft", "prompt": "Write the draft.", "surface": "task"}),
    ("display-mcp", "send_url", {"url": "https://example.com/a", "title": "A page"}),
    ("display-mcp", "app_push", {"slug": "board", "payload": {"n": 1}}),
    ("file-tools-mcp", "read_document", {"path": "report.docx"}),
    ("image-search-mcp", "search_by_image", {"image_path": str(CUSTOM_MCPS / "image-search-mcp" / "icon.png")}),
    ("location-mcp", "get_user_location", {}),
    ("mcps-mcp", "list_enabled_mcps", {}),
    ("meetings-mcp", "start_meeting", {"topic": "The Q3 plan", "agents": ["cfo"]}),
    ("memory-mcp", "memory", {"command": "view", "path": "/memories/agent/notes.md"}),
    ("notifications-mcp", "create_notification", {"title": "Rent", "body": "Pay the rent."}),
    ("phone-mcp", "make_call", {"phone_number": "+302101234567", "task_description": "Book a table for two."}),
    ("schedules-mcp", "create_one_time_task", {"name": "Rent", "prompt": "Pay the rent.", "delay_seconds": 60,
                                               "notification_mode": "auto"}),
    ("settings-mcp", "show_card", {"title": "Wake word", "text": "Turn the wake word on?",
                                   "buttons": [{"kind": "say", "label": "Yes", "message": "Yes."}]}),
    ("ssh-hosts", "list_ssh_hosts", {}),
    ("transcribe-mcp", "transcribe_audio_file", {"file_path": str(CUSTOM_MCPS / "transcribe-mcp" / "icon.png")}),
    ("triggers-mcp", "create_trigger", {"name": "Deploy hook"}),
    ("tts-mcp", "list_voices", {}),
)
TOOLS = tuple(sorted({tool for tool, _call, _args in CALLS}))
ROUTE_SAYS = "Only a manager of this agent may do that"
# What a row needs beyond the fixture's session: the tools list nothing without it.
ENV = {
    "agent-config-mcp": {"OTO_SCOPE": "user"},
    "agent-creator-mcp": {"OTO_CAN_CREATE_AGENTS": "true"},
    "image-search-mcp": {"SERPAPI_KEY": "serp-key"},
    "mcps-mcp": {"OTO_SCOPE": "agent"},
}
# A tool whose program is not ``server.py`` (its manifest's entry).
ENTRY = {"display-mcp": "display_server.py", "phone-mcp": "make_call_server.py"}


def _load():
    spec = importlib.util.spec_from_file_location("refusal_reference", REFERENCE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("tool", TOOLS)
def test_each_tool_carries_the_reference_copy(tool):
    assert (CUSTOM_MCPS / tool / "_refusal.py").read_bytes() == REFERENCE.read_bytes(), (
        f"{tool}/_refusal.py drifted from mcps/_shared/refusal.py: copy it again")


def test_every_tool_with_a_copy_is_listed_here():
    assert {p.parent.name for p in CUSTOM_MCPS.glob("*/_refusal.py")} == set(TOOLS)


class _Answer:
    def __init__(self, status: int, body=None, text: str = ""):
        self.status_code = status
        self._body, self._text = body, text

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body


@pytest.mark.parametrize("status,body,reason", [
    (403, {"detail": "Only a manager may do that"}, "Only a manager may do that."),
    (409, {"detail": "It is already running."}, "It is already running."),
    (400, {"error": "The file is too large"}, "The file is too large."),
    (422, {"detail": [{"loc": ["body", "title"], "msg": "field required"}]},
     "One of the values was not accepted. Check them and call again."),
    (502, None, "The platform could not finish it. Try again in a moment."),
    (404, {"detail": "   "}, "The platform gave no reason. Tell the person it was refused."),
    # An object keeps its names, and a machine's code is never a word.
    (400, {"detail": {"error": "MCPs not visible to this agent", "not_visible": ["notion", "jira"]}},
     "MCPs not visible to this agent: notion, jira."),
    (400, {"detail": {"error": "missing_mcps", "missing": ["notion"],
                      "message": "Template requires 1 MCP that is not in the catalog: notion"}},
     "Template requires 1 MCP that is not in the catalog: notion."),
    (504, {"error": "tunnel-no-response"}, "The platform could not finish it. Try again in a moment."),
])
def test_a_refusal_reads_what_was_not_done_then_the_routes_sentence(status, body, reason):
    refusal = _load()
    assert refusal.refused("The reminder was not created.", _Answer(status, body)) == (
        f"The reminder was not created. {reason}")


def _refusing(monkeypatch, status: int = 403, body: dict | None = None) -> list[httpx.Request]:
    """Every request a tool sends is answered with a refusal that names its
    reason: what reached the platform is kept."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json={"detail": ROUTE_SAYS} if body is None else body, request=request)

    async def send(self, request, *args, **kwargs):
        return answer(request)

    def send_sync(self, request, *args, **kwargs):
        return answer(request)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    monkeypatch.setattr(httpx.Client, "send", send_sync)
    return seen


def _text(result) -> str:
    content = getattr(result, "content", result)
    if isinstance(content, str):
        return content
    if isinstance(content, (list, tuple)):
        return "\n".join(str(getattr(c, "text", c)) for c in content)
    return str(content)


@pytest.fixture
def platform_env(monkeypatch, tmp_path):
    for name, value in (("PROXY_URL", "http://platform.test"), ("PROXY_API_KEY", "session-pass"),
                        ("OTO_AGENT_NAME", "studio"), ("OTO_SESSION_ID", "11111111-1111-1111-1111-111111111111"),
                        ("OTO_CHAT_ID", "chat-1"), ("OTO_USER_SUB", "ana"), ("OTO_USERNAME", "ana")):
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _load_tool(monkeypatch, tool: str):
    """The tool's program, read afresh: its folder's siblings are dropped from
    the module cache for the test (one reads the platform's address when it
    is imported), and put back after it."""
    folder = CUSTOM_MCPS / tool
    for path in folder.glob("*.py"):
        if path.stem in sys.modules and path.stem != "server":
            monkeypatch.delitem(sys.modules, path.stem)
    entry = ENTRY.get(tool)
    if entry is None:
        return load_mcp_server(folder)
    monkeypatch.syspath_prepend(str(folder))
    spec = importlib.util.spec_from_file_location(f"{tool.replace('-', '_')}_entry", folder / entry)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _called(mod, tool: str, call: str, args: dict):
    if tool == "file-tools-mcp":
        # file-tools serves every session from one program: the session rides the request.
        shared = sys.modules["shared"]
        shared._session_id_var.set("11111111-1111-1111-1111-111111111111")
        shared._auth_header_var.set("Bearer session-pass")
    return await mod.call_tool(call, dict(args))


@pytest.mark.parametrize("tool,call,args", CALLS, ids=[f"{t}:{c}" for t, c, _a in CALLS])
def test_every_first_party_tool_says_a_refusal_in_a_sentence(monkeypatch, platform_env, tool, call, args):
    for name, value in ENV.get(tool, {}).items():
        monkeypatch.setenv(name, value)
    mod = _load_tool(monkeypatch, tool)
    seen = _refusing(monkeypatch)
    text = _text(asyncio.run(_called(mod, tool, call, args)))
    assert seen, "the call reached the platform"
    assert ROUTE_SAYS in text, text
    assert '"detail"' not in text and "'detail'" not in text and "403" not in text, text


# The calls that start work: a failure says it may have been done, never "try again".
STARTS_WORK: tuple[tuple[str, str, dict], ...] = (
    ("agent-creator-mcp", "create_agent", {"path": "/agents/studio/workspace/template"}),
    ("checks-mcp", "run_check", {"name": "coding"}),
    ("delegation-mcp", "delegate", {"name": "Draft", "prompt": "Write the draft.", "surface": "task"}),
    ("meetings-mcp", "start_meeting", {"topic": "The Q3 plan", "agents": ["cfo"]}),
    ("phone-mcp", "make_call", {"phone_number": "+302101234567", "task_description": "Book a table for two."}),
    ("schedules-mcp", "run_task", {"task_id": "task-1"}),
)


@pytest.mark.parametrize("status,body", [(500, {}), (502, {"error": "tunnel-disconnected"})])
@pytest.mark.parametrize("tool,call,args", STARTS_WORK, ids=[f"{t}:{c}" for t, c, _a in STARTS_WORK])
def test_a_failure_of_a_call_that_starts_work_says_it_may_have_been_done(monkeypatch, platform_env, tool, call,
                                                                         args, status, body):
    for name, value in ENV.get(tool, {}).items():
        monkeypatch.setenv(name, value)
    mod = _load_tool(monkeypatch, tool)
    seen = _refusing(monkeypatch, status, body)
    text = _text(asyncio.run(_called(mod, tool, call, args)))
    assert seen, "the call reached the platform"
    # The shared sentence, or a tool's own for its link (delegation's).
    assert _load().MAY_HAVE_BEEN_DONE in text or "may still have been" in text, text
    assert "Try again" not in text and "was not" not in text and "tunnel" not in text, text


# ---------------------------------------------------------------------------
# file-tools: a file the platform refused never reads as saved (row 36)
# ---------------------------------------------------------------------------

_CHANGED = "This file was changed on the computer after you opened it, so it was not saved."


def _hook_answers(monkeypatch, status: int, body: dict):
    async def send(self, request, *args, **kwargs):
        return httpx.Response(status, json=body, request=request)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)


def _file_tools(monkeypatch):
    _load_tool(monkeypatch, "file-tools-mcp")
    shared = sys.modules["shared"]
    shared._session_id_var.set("11111111-1111-1111-1111-111111111111")
    shared._auth_header_var.set("Bearer session-pass")
    return shared


@pytest.mark.parametrize("status,body,reason", [
    (200, {"ok": False, "kind": "satellite_host", "error": _CHANGED}, _CHANGED),
    (200, {"ok": False, "detail": "this session may not write that file"}, "this session may not write that file."),
    (403, {"detail": "Session token does not match request session_id"},
     "Session token does not match request session_id."),
])
def test_a_save_the_platform_refused_answers_its_sentence(monkeypatch, platform_env, status, body, reason):
    shared = _file_tools(monkeypatch)
    _hook_answers(monkeypatch, status, body)
    with pytest.raises(shared.SaveRefused) as refused:
        asyncio.run(shared._notify_file_written("/agents/studio/workspace/report.docx"))
    assert str(refused.value) == f"report.docx was not saved. {reason}"


@pytest.mark.parametrize("status,body,told", [
    (200, {"ok": True, "local": True}, True),
    (200, {"ok": False, "kind": "satellite_host"}, False),     # a push that did not land: best effort
    (502, {"detail": "The platform could not finish it."}, False),
])
def test_a_save_the_platform_took_or_could_not_push_stays_best_effort(monkeypatch, platform_env, status, body, told):
    shared = _file_tools(monkeypatch)
    _hook_answers(monkeypatch, status, body)
    assert asyncio.run(shared._notify_file_written("/agents/studio/workspace/report.docx")) is told


def test_a_preview_of_a_file_the_session_may_not_write_still_shows(monkeypatch, platform_env):
    """A preview saves nothing: the platform's answer that the session may not
    write the file (a read-only file on a paired computer) never stops it."""
    server = _load_tool(monkeypatch, "file-tools-mcp")
    shared = sys.modules["shared"]
    shared._session_id_var.set("11111111-1111-1111-1111-111111111111")
    shared._auth_header_var.set("Bearer session-pass")
    handbook = platform_env / "handbook.pdf"
    handbook.write_bytes(b"%PDF-1.4\n")

    async def resolve(path, writing=False):
        return str(handbook)
    monkeypatch.setattr(server, "_resolve_path", resolve)
    seen: list[str] = []

    async def send(self, request, *args, **kwargs):
        seen.append(request.url.path)
        if request.url.path.endswith("/file-written"):
            return httpx.Response(200, json={"ok": False, "detail": "this session may not write that file"},
                                  request=request)
        return httpx.Response(200, json={"ok": True}, request=request)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    answer = asyncio.run(server._handle_preview_document({"path": "knowledge/handbook.pdf"}))
    assert answer.startswith("Preview pushed for:") and seen[-1].endswith("/document-preview")

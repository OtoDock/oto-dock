"""How long one call of a Direct LLM session may take, and what a turn that
waits on one is spared: a tool's declared limit (``server.tool_timeout_sec``)
in a chat and a task, a phone session's, a spoken turn's and an app button's own."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import pytest

from core.events.common_events import TOOL_ANSWER
from core.layers.direct import mcp as mcpmod, session as sess
from core.layers.direct.layer import DirectLLMExecutionLayer
from tests.execution import test_direct_tool_fees as fees

direct = fees.direct   # a fixture

# --- how long a call may take --------------------------------------------------


def _manifest(declared: int):
    return SimpleNamespace(server=SimpleNamespace(tool_timeout_sec=declared))


@pytest.fixture
def declared(monkeypatch):
    from services.mcp import mcp_manifest_store, mcp_session_config
    limits = {"long": 1800, "short": 60, "docker": 600}
    monkeypatch.setattr(mcp_manifest_store, "get_manifest_by_config_key",
                        lambda name: _manifest(limits.get(name, 0)) if name != "unknown" else None)
    monkeypatch.setattr(mcp_session_config, "_is_container_entry", lambda name, entry: name == "docker")
    return limits


def _limits(mgr) -> dict[str, int]:
    from core.stdio_path_interceptor import STANDIN_ENV
    standin = {"type": "stdio", "command": "x", "env": {STANDIN_ENV: "{}"}}
    return {name: mgr._limit_of(name, {"type": "http", "url": "http://x/mcp"} if name == "docker" else standin)
            for name in ("long", "short", "none", "unknown", "docker")}


def test_a_chat_waits_as_long_as_a_tool_declares_and_never_less_than_before(declared):
    from services.containers import door
    mgr = mcpmod.AgentMCPManager("a", tool_timeout=mcpmod.TOOL_CALL_TIMEOUT_CHAT, declared_limits=True)
    assert _limits(mgr) == {"long": 1800, "short": 300, "none": 300, "unknown": 300,
                            "docker": 600 + int(door.WAKE_BUDGET_S)}


def test_a_button_and_a_phone_session_keep_their_own(declared):
    button = mcpmod.AgentMCPManager("a")
    phone = mcpmod.AgentMCPManager("a", tool_timeout=mcpmod.TOOL_CALL_TIMEOUT_CHAT, phone_mode=True)
    assert set(_limits(button).values()) == {60} and set(_limits(phone).values()) == {300}


@pytest.mark.asyncio
@pytest.mark.parametrize(("phone", "follows"), [(False, True), (True, False)])
async def test_the_pool_lets_every_session_but_a_phones_follow(monkeypatch, phone, follows):
    made = {}

    class _Mgr:
        def __init__(self, agent, **kw):
            made.update(kw)
            self.started = None

        async def start(self):
            pass
    monkeypatch.setattr(mcpmod, "AgentMCPManager", _Mgr)
    await mcpmod.MCPPool().get_or_create("s1", "a", phone_mode=phone, tool_timeout=300)
    assert made["declared_limits"] is follows


@pytest.mark.asyncio
async def test_each_server_is_started_with_its_own_limit(monkeypatch, tmp_path, declared):
    seen = {}

    class _Conn:
        def __init__(self, name, config, **kw):
            self.name, self.tools, self.session, self.warm = name, [], None, False
            seen[name] = kw["tool_timeout"]

        async def start(self):
            pass

        async def rest_until_called(self):
            return False
    monkeypatch.setattr(mcpmod, "MCPServerConnection", _Conn)
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": {n: {"type": "stdio", "command": "x"} for n in ("long", "none")}}))
    mgr = mcpmod.AgentMCPManager("a", session_id="s", prebuilt_config=(cfg, {}), declared_limits=True,
                                 tool_timeout=300)
    await mgr._start_impl()
    assert seen == {"long": 1800, "none": 300}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["http", "sse"])
@pytest.mark.parametrize(("cap", "read"), [(60, 300), (300, 300), (1800, 1830)])
async def test_an_http_servers_stream_is_read_past_its_cap(monkeypatch, kind, cap, read):
    """The SDK drops a stream that is silent past its read bound, and the
    call then hangs although the server answered."""
    seen = {}

    class _Client:
        def __init__(self, url, **kw):
            seen.update(kw)

        async def __aenter__(self):
            raise RuntimeError("far enough")

        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(mcpmod, "streamablehttp_client", _Client)
    monkeypatch.setattr(mcpmod, "sse_client", _Client)
    monkeypatch.setattr(mcpmod.MCPServerConnection, "_client_factory", lambda self, url: {})
    conn = mcpmod.MCPServerConnection("x", {"type": kind, "url": "http://x/mcp"}, tool_timeout=cap)
    with pytest.raises(RuntimeError, match="far enough"):
        await conn._start_remote()
    assert seen["sse_read_timeout"] == read


# --- a spoken turn: nobody waits on a silent line for a declared limit ----------


class _Slow:
    """A server's session whose call answers after a while."""

    def __init__(self, seconds: float):
        self.seconds = seconds

    async def call_tool(self, name, arguments):
        await asyncio.sleep(self.seconds)
        return SimpleNamespace(content=[SimpleNamespace(text="Made.")], isError=False)


def _one_server(seconds: float, limit: float) -> mcpmod.AgentMCPManager:
    mgr = mcpmod.AgentMCPManager("a", tool_timeout=300, declared_limits=True)
    conn = mcpmod.MCPServerConnection("x", {"type": "http", "url": "http://x/mcp"}, tool_timeout=limit)
    conn.session = _Slow(seconds)
    conn.tools = [{"name": "mcp__x__make", "_original_name": "make"}]
    mgr._tool_index = {"mcp__x__make": conn}
    return mgr


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "cap", "cut_at"), [
    (1800, 0.05, 0.05),    # the turn's own bound is the shorter one
    (0.05, 300, 0.05),     # and it makes no server's limit longer
    (1800, None, None),    # a turn that is not spoken waits
])
async def test_a_turns_cap_is_the_shorter_of_the_two(limit, cap, cut_at):
    mgr = _one_server(0.4, limit)
    [got] = await mgr._execute_tools_impl([{"id": "t1", "name": "mcp__x__make", "input": {}}], cap)
    if cut_at is None:
        assert got["content"] == "Made." and not got["is_error"]
    else:
        assert got["timed_out"] and got["is_error"] and f"did not finish within {cut_at} seconds" in got["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("spoken", "cap"), [({"spoken": True}, mcpmod.TOOL_CALL_TIMEOUT_CHAT), ({}, None)])
async def test_a_spoken_turn_caps_each_of_its_calls(direct, monkeypatch, spoken, cap):
    """From the send a call and a voice conversation make, down to the batch."""
    asked = []

    async def execute_tools(calls, call_cap=None, *, keep_on_stop=False):
        asked.append(call_cap)
        return [{"tool_use_id": c["id"], "content": "Made.", "is_error": False} for c in calls]
    monkeypatch.setattr(direct.mcp_manager, "execute_tools", execute_tools)
    monkeypatch.setattr(sess, "_direct_sessions", {direct.session_id: direct})
    fees._ADAPTER.scripts = [[("a", fees.TOOL, {})], [("b", fees.TOOL, {})]]
    layer = DirectLLMExecutionLayer()
    events = [e async for e in layer.send_message(direct.session_id, "hi", **spoken)]
    assert [e.type for e in events].count(TOOL_ANSWER) == 2 and asked == [cap, cap]


# --- the idle reaper and a turn one call holds ---------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("age", "in_turn", "reaped"), [
    (1500, True, False),      # past the idle time, a call still running
    (1500, False, True),      # the same age with no turn: idle
    (8000, True, True),       # past the ceiling every running turn has
])
async def test_a_session_in_a_turn_is_not_idle(monkeypatch, age, in_turn, reaped):
    from core.session import background_leash, session_state
    gone = []

    async def idle_time():
        return 900

    async def reap(sid, close):
        gone.append(sid)
    monkeypatch.setattr(session_state, "cached_idle_timeout", idle_time)
    monkeypatch.setattr(background_leash, "background_work_ceiling", lambda: 7200.0)
    monkeypatch.setattr(session_state, "reap", reap)
    monkeypatch.setattr("core.layers.direct.session.config.get_agent_model", lambda agent: "")
    session = sess.DirectSession(session_id="s-idle", agent_name="pa", system_prompt="P")
    session.last_activity = time.monotonic() - age
    sid = session.session_id
    monkeypatch.setattr(sess, "_direct_sessions", {sid: session})
    task = asyncio.create_task(asyncio.sleep(30))
    if in_turn:
        DirectLLMExecutionLayer._active_streams[sid] = task
    try:
        await sess._reap_idle_direct_pass()
    finally:
        DirectLLMExecutionLayer._active_streams.pop(sid, None)
        task.cancel()
    assert (sid in gone) is reaped

"""The memory tool's answers when the platform is slow: a save whose answer
did not come in time may have been written, so the agent reads the topic
before it saves again."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tests._paths import CUSTOM_MCPS, load_mcp_server

SLOW = "The save took longer than 30 seconds, so it may have been written. Read the topic before you save it again."
SLOW_CHANGE = ("The change took longer than 30 seconds, so it may have been made. Read the topic before you change "
               "it again.")


@pytest.fixture
def memory(monkeypatch):
    for name, value in (("PROXY_URL", "http://platform.test"), ("PROXY_API_KEY", "session-pass"),
                        ("OTO_AGENT_NAME", "studio"), ("OTO_USER_SUB", "ana"),
                        ("OTO_MEMORY_SCOPES", "agent,user")):
        monkeypatch.setenv(name, value)
    return load_mcp_server(CUSTOM_MCPS / "memory-mcp")


def _timing_out(monkeypatch, error: type[httpx.TimeoutException]) -> None:
    async def send(self, request, *args, **kwargs):
        raise error("timed out", request=request)
    monkeypatch.setattr(httpx.AsyncClient, "send", send)


def _text(answer) -> str:
    return "\n".join(c.text for c in answer)


@pytest.mark.parametrize("error", [httpx.ReadTimeout, httpx.WriteTimeout])
@pytest.mark.parametrize("args,said", [
    ({"command": "create", "path": "/memories/agent/notes.md", "file_text": "# Notes\n"}, SLOW),
    ({"command": "str_replace", "path": "/memories/agent/notes.md", "old_str": "a", "new_str": "b"}, SLOW),
    ({"command": "delete", "path": "/memories/agent/notes.md"}, SLOW_CHANGE),
    ({"command": "rename", "old_path": "/memories/agent/notes.md", "new_path": "/memories/agent/old.md"},
     SLOW_CHANGE),
])
def test_a_timed_out_save_says_it_may_have_been_written(memory, monkeypatch, error, args, said):
    _timing_out(monkeypatch, error)
    assert _text(asyncio.run(memory.call_tool("memory", dict(args)))) == said


def test_a_save_that_never_left_and_a_slow_read_keep_their_error(memory, monkeypatch):
    _timing_out(monkeypatch, httpx.ConnectTimeout)
    sent = _text(asyncio.run(memory.call_tool("memory", {"command": "create", "path": "/memories/agent/notes.md",
                                                         "file_text": "# Notes\n"})))
    _timing_out(monkeypatch, httpx.ReadTimeout)
    read = _text(asyncio.run(memory.call_tool("memory", {"command": "view", "path": "/memories/agent/notes.md"})))
    assert sent.startswith("Error: ") and read.startswith("Error: ") and SLOW not in sent + read

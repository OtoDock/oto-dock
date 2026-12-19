"""delegation-mcp and what a worker's result brings: ``delegate``'s
``full_trail`` (the worker's report, or every message of its round) and the
words that tell the worker which of its messages go back."""

from __future__ import annotations

import asyncio

import pytest

from services.scheduler import lanes
from tests._paths import CUSTOM_MCPS, load_mcp_server

_MCP_DIR = CUSTOM_MCPS / "delegation-mcp"


@pytest.fixture
def mcp(monkeypatch):
    """The server, with the bodies its spawns post."""
    mod = load_mcp_server(_MCP_DIR)
    mod.posted = []

    async def _post(path, body, *, timeout=30.0):
        mod.posted.append(body)
        return {"task_id": "dyn-1", "run_id": "run-1", "agent": mod.AGENT}

    monkeypatch.setattr(mod, "_post", _post)
    return mod


def _delegate(mod, **args) -> dict:
    asyncio.run(mod.list_tools())
    asyncio.run(mod.call_tool("delegate", {"name": "n", "prompt": "Count the files.", "surface": "task", **args}))
    return mod.posted[-1]


def test_delegate_asks_for_the_report_or_the_full_trail(mcp):
    schema = next(t for t in asyncio.run(mcp.list_tools()) if t.name == "delegate").inputSchema
    assert schema["properties"]["full_trail"]["type"] == "boolean"
    assert "full_trail" not in schema["required"]
    assert _delegate(mcp)["full_trail"] is False
    assert _delegate(mcp, full_trail=False)["full_trail"] is False
    assert _delegate(mcp, full_trail=True)["full_trail"] is True


@pytest.mark.parametrize("args", [{}, {"full_trail": True}, {"continue_id": "dyn-9"}])
def test_a_worker_is_told_that_its_report_alone_goes_back(mcp, args):
    prompt = _delegate(mcp, **args)["prompt"]
    assert prompt.startswith("[DELEGATED_WORK]\n") and prompt.endswith("[/DELEGATED_WORK]\n\nCount the files.")
    words = prompt.partition("[/DELEGATED_WORK]")[0]
    assert "Only the report is delivered: what you write before it stays in this chat." in words
    assert "End it with one line that starts with 'Blocked on:'." in words
    # The words themselves are no report's line.
    assert lanes._BLOCKED_ON_RE.search(words) is None


def test_the_guide_names_the_option_and_what_comes_back():
    guide = (_MCP_DIR / "skills" / "delegation-guide" / "SKILL.md").read_text()
    assert "full_trail?)`" in guide and "**What comes back**" in guide
    # A long working message comes back: the guide says the short ones stay.
    assert "Its short working\nmessages, the words before each step, stay in its chat." in guide

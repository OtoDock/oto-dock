"""The persona tool's words (``update_persona``). The platform tells every
tool at a session's start whether the agent's persona has two parts
(``OTO_PERSONA_PARTS`` is ``"two"``, read by ``server.py``): the community's
part, which only an update changes, and the agent's own instructions in
``config/agent.md``, read after it. Such an agent reads the words below;
every other agent reads the tool's words of a whole persona, kept in
``agent_config_tool_schemas`` and ``server.py``, unchanged."""

from __future__ import annotations

import copy
from typing import Any

DESCRIPTION = (
    "Replace this agent's own instructions, `config/agent.md`, as a whole. "
    "This agent's persona also has the community's part, which comes first in "
    "your prompt and which only an update changes: never copy it here. Your "
    "current own instructions stand in your prompt under the heading \"This "
    "agent's own instructions\" (there are none when that heading is missing). "
    "The text you send replaces all of them, so send every line that should "
    "remain together with the change. They are read after the community's part "
    "and win. An empty text removes the own instructions. Takes effect in the "
    "next new session. Requires manager/admin role with a user present."
)
CONTENT = (
    "All of this agent's own instructions in markdown, the whole file: every "
    "line that should remain, with the change. Empty removes them."
)


def schema(whole: dict[str, Any], two_parts: bool) -> dict[str, Any]:
    """The tool's listing for this session: ``whole`` as it is, or the words
    of an agent in two parts, where an empty text is allowed."""
    if not two_parts:
        return whole
    listed = copy.deepcopy(whole)
    listed["description"] = DESCRIPTION
    content = listed["inputSchema"]["properties"]["content"]
    content.pop("minLength", None)
    content["description"] = CONTENT
    return listed


def written(size: int) -> str:
    """The answer after a write of an agent in two parts."""
    if not size:
        return (
            "✅ This agent's own instructions are removed: `config/agent.md` "
            "is empty, and the community's part alone is the persona from the "
            "next new session."
        )
    return (
        f"✅ Own instructions written to `config/agent.md` ({size} bytes). "
        "They are read after the community's part, and they win. This "
        "session keeps the prompt it started with, so they take effect in the "
        "next new session."
    )

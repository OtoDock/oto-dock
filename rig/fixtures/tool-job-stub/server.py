"""A stand-in tool for tests on a running install: ``wait`` waits the seconds it is
asked, reports how far it is, and goes on as a job after 20 seconds through
the shared helper (``_tool_job.py``). ``make`` stands in for a paid provider:
its request goes out at once, it is made in the seconds asked and saved as a
small file, and a stop asked of it answers the word the call names (the
central rule for a stopped job). No vendor is asked and nothing is spent."""

import asyncio
import os
from pathlib import Path

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

from _tool_job import HANDED_ON, MADE, NOT_STARTED, RUNNING, ToolJob, close_all

server = Server("tool-job-stub")
HAND_ON_AFTER_SECONDS = 20.0


# What the stand-in provider answers a stop with, by the call's ``answers``.
_WORDS = {"made": MADE, "running": RUNNING, "never_started": NOT_STARTED, "stopped": RUNNING}


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [Tool(name="wait", description="Waits the seconds asked, then says so.",
                 inputSchema={"type": "object", "properties": {"seconds": {"type": "number"}},
                              "required": ["seconds"]}),
            Tool(name="make", description="A stand-in paid provider: makes a small file in the seconds asked. "
                                          "answers: what it says when asked to stop (running, made, never_started, "
                                          "stopped).",
                 inputSchema={"type": "object", "properties": {
                     "seconds": {"type": "number"}, "answers": {"type": "string", "enum": list(_WORDS)}},
                     "required": ["seconds"]})]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    if name == "make":
        return await _make(arguments)
    seconds = max(1, int(arguments.get("seconds") or 1))
    job = await ToolJob.open(mcp="tool-job-stub", tool="wait", arguments=arguments,
                             title=f"Stand-in wait, {seconds} seconds", declared_s=120)

    async def work() -> list[TextContent]:
        for done in range(seconds):
            job.progress(done / seconds, f"{done} of {seconds} seconds")
            await asyncio.sleep(1)
        return [TextContent(type="text", text=f"Waited {seconds} seconds.")]
    handed_on = [TextContent(type="text", text=f"{HANDED_ON}\nThe wait goes on as a job.")]
    return await job.run(work(), handed_on=handed_on, hand_on_after_s=HAND_ON_AFTER_SECONDS)


async def _make(arguments: dict) -> list[TextContent]:
    seconds = max(1, int(arguments.get("seconds") or 1))
    answers = str(arguments.get("answers") or "running")
    job = await ToolJob.open(mcp="tool-job-stub", tool="make", arguments=arguments,
                             title=f"Stand-in file, {seconds} seconds", declared_s=120)
    asked = asyncio.Event()

    async def stop() -> str:
        asked.set()
        return _WORDS.get(answers, RUNNING)

    async def work() -> list[TextContent]:
        job.sent(stop)
        for done in range(seconds):
            job.progress(done / seconds, f"{done} of {seconds} seconds")
            await asyncio.sleep(1)
            if asked.is_set() and answers == "stopped":
                raise RuntimeError("The stand-in provider stopped the file.")
        job.made()
        folder = Path(os.environ.get("STUB_SAVE_DIR") or os.getcwd()) / "generated-assets"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"stand-in-{job.id[:8] or 'call'}.txt"
        path.write_text(f"A stand-in file, made in {seconds} seconds.\n")
        job.made(saved=str(path))
        return [TextContent(type="text", text=f"Made the stand-in file. Saved to: {path}.")]
    handed_on = [TextContent(type="text", text=f"{HANDED_ON}\nThe file is being made. It comes to this chat when "
                                               "it is ready, so do not ask for it again.")]
    return await job.run(work(), handed_on=handed_on, hand_on_after_s=HAND_ON_AFTER_SECONDS, noun="file")


async def main() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
    await close_all()


if __name__ == "__main__":
    asyncio.run(main())

"""A tool's long call as a job on a fresh install: the stand-in tool
(``fixtures/tool-job-stub``, no vendor) waits longer than its hand-on, so the
call answers that it goes on as a job, the chat gets the job's own line, and
the agent's next reply comes from the job's wake, once. Then the same across a
restart of the proxy, with the session on the compute machine."""
from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path

from lib.chat import script, tool_rows, tool_said
from lib.scenario import check, scenario
from lib.tools import tool_on
from run import ENGINES, wait_ready

CLAUDE, CLAUDE_MODEL = ENGINES["claude"]
STUB = "tool-job-stub"
STUB_DIR = Path(__file__).resolve().parent.parent / "fixtures" / STUB
HANDED_ON = "Still running as a job."
LINE = "The job Stand-in wait, 40 seconds finished."


def _install_stub(ctx) -> None:
    """The stand-in installed as an admin uploads a tool's package."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for path in STUB_DIR.iterdir():
            if path.is_file():
                z.write(path, f"{STUB}/{path.name}")
    boundary = "rig-tool-job-stub"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{STUB}.zip\"\r\n"
            "Content-Type: application/zip\r\n\r\n").encode() + buf.getvalue() + f"\r\n--{boundary}--\r\n".encode()
    status, _, _ = ctx.owner.raw("POST", "/v1/admin/mcps/install", body=body,
                              headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    check(status == 200, f"the stand-in's install answered {status}")


def _job_lines(rows: list[dict]) -> list[str]:
    return [str(r.get("content") or "") for r in rows if r.get("event_type") == "tool_job"]


def _a_long_call(ctx, *, restart_proxy: bool = False) -> None:
    _install_stub(ctx)
    with tool_on(ctx, STUB):
        chat = ctx.owner.chat(ctx.agent, engine=CLAUDE, model=CLAUDE_MODEL, text="Wait forty seconds. " + script(
            {"tool": f"mcp__{STUB}__wait", "input": {"seconds": 40}}, {"text": "Asked."}))
        try:
            chat.wait_done(timeout=300)
            calls = tool_rows(chat.rows(), "wait")
            check(calls, "the stand-in's wait was never called")
            check(str(calls[-1].get("tool_result") or "").startswith(HANDED_ON),
                  tool_said(calls[-1], "the wait"))
            if restart_proxy:
                ctx.compose("restart", "otodock-proxy", timeout=300)
                wait_ready(ctx)
            deadline = time.monotonic() + 180
            while time.monotonic() < deadline and not _job_lines(chat.rows()):
                time.sleep(3)
            lines = _job_lines(chat.rows())
            check(lines == [LINE], f"the chat's job lines are {lines!r}")
            # The stand-in costs a cent a wait: its job counts it once, its hand-on answer never.
            fees = [r for r in chat.rows() if r.get("event_type") == "mcp_cost"]
            check(len(fees) == 1, f"the chat has {len(fees)} fee rows for one job")
        finally:
            chat.close()


@scenario("tool-job-hands-on", needs=("turn-claude",),
          about="A long call goes on as a job: its line comes to the chat once, its fee is counted once.")
def tool_job_hands_on(ctx):
    _a_long_call(ctx)


@scenario("tool-job-across-a-restart", needs=("turn-claude",),
          about="A job whose session runs on the compute machine keeps running across a restart of the proxy.")
def tool_job_across_a_restart(ctx):
    _a_long_call(ctx, restart_proxy=True)

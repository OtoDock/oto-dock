"""The image tool on the shared job helper: a picture stopped while its vendor
makes it is settled by the central rule (``mcps/_shared/tool_job.py``). One
stand-in server answers as the platform (``/v1/agents/...``, a Stop at the
job's first beat) and as the vendors through the relay. No paid call."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from services.mcp import mcp_cost_engine
from services.mcp.mcp_registry import _parse_costs_block
from services.tool_jobs import jobs
from tests._paths import CUSTOM_MCPS, load_mcp_server
from tests.mcp.test_image_gen_mcp import (
    PICTURE,
    PNG,
    PNG_B64,
    RELAY_TOKEN,
    SENT,
    SPLIT_THINK,
    _StandIn,
)

MCP_DIR = CUSTOM_MCPS / "image-gen-mcp"
VENDOR_SECONDS = 0.6


class _PlatformAndVendor(_StandIn):
    """The platform's job routes, and a vendor that answers each picture
    after ``VENDOR_SECONDS`` (``server.vendor``: None for a picture, else a
    (status, body, headers) it answers instead)."""

    def do_POST(self):
        path = urlsplit(self.path).path
        if path.startswith("/v1/agents/"):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            step = path.rsplit("/", 1)[-1]
            self.server.posts.append((step, body))
            if step == "tool-jobs":
                answer = {"job": "j1", "key": "k1", "wait_s": self.server.wait_s}
            elif (step == "beat" and not body.get("made") and not self.server.stopped
                  and time.monotonic() >= self.server.stop_at):
                self.server.stopped = True
                answer = {"go": False, "why": "stop", "say": "This job was stopped with the reply."}
            else:
                answer = {"go": True, "ok": True}
            self._json(200, answer)
            return
        if path.startswith("/v1/hooks/"):        # the tool's own previews: at once
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self._json(200, {"ok": True})
            return
        time.sleep(self.server.delay)
        if self.server.vendor:
            status, answer, headers = self.server.vendor.pop(0)
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.server.seen.append({"path": path, "query": "", "headers": dict(self.headers), "body": b""})
            self._json(status, answer, headers)
            return
        super().do_POST()

    def _json(self, status: int, answer: dict, headers: dict | None = None) -> None:
        out = json.dumps(answer).encode()
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture()
def world(monkeypatch, tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _PlatformAndVendor)
    server.seen, server.posts, server.refusal, server.stopped, server.vendor = [], [], None, False, []
    server.stop_at = 0.0                    # the stop comes at the first beat from then
    server.wait_s, server.delay = 600.0, VENDOR_SECONDS
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    for key in ("GOOGLE_AI_API_KEY", "OPENAI_IMAGE_API_KEY", "OTODOCK_RELAY_ERROR"):
        monkeypatch.delenv(key, raising=False)
    for name, value in (("OTODOCK_RELAY_BASE", f"http://{host}:{port}/v1/relay"), ("OTODOCK_RELAY_TOKEN", RELAY_TOKEN),
                        ("IMAGE_SAVE_DIR", str(tmp_path)), ("PROXY_URL", f"http://{host}:{port}"),
                        ("PROXY_API_KEY", "pass"), ("OTO_AGENT_NAME", "studio")):
        monkeypatch.setenv(name, value)
    mod = load_mcp_server(MCP_DIR)
    helper = sys.modules[mod.ToolJob.__module__]
    for name, value in (("BEAT_EVERY_S", 0.1), ("LOOK_S", 3.0), ("CANCEL_GRACE_S", 0.5)):
        monkeypatch.setattr(helper, name, value)
    try:
        yield mod, helper, server, tmp_path
    finally:
        server.shutdown()
        server.server_close()


def _called(mod, helper, tool: str, args: dict):
    async def main():
        answer = await mod.call_tool(tool, dict(args))
        await asyncio.wait_for(asyncio.gather(*helper._followers), 15)
        return answer
    return asyncio.run(main())


def _finish(server) -> dict:
    return [b for s, b in server.posts if s == "finish"][-1]


def _counts(server) -> int:
    return sum(1 for s, b in server.posts if s == "beat" and b.get("made"))


@pytest.mark.parametrize("tool,model", [
    ("generate_image", "nano-banana-3"), ("generate_image", "gpt-image"),
    ("edit_image_ai", "nano-banana-3"), ("edit_image_ai", "gpt-image"),
])
def test_a_picture_stopped_while_it_is_made_is_saved_and_counted(world, tool, model):
    """The request already out is not cut: the picture it answers is saved
    and counted once, on Google's road and OpenAI's, a new one and an edit."""
    mod, helper, server, tmp_path = world
    args = {"prompt": "a harbour at dawn", "model": model}
    if tool == "edit_image_ai":
        (tmp_path / "in.png").write_bytes(PNG)
        args["image_path"] = str(tmp_path / "in.png")
    answer = _called(mod, helper, tool, args)
    assert answer.isError is True                      # the call said who stopped it, at once
    end = _finish(server)
    assert end["settled"] == "saved" and end["noun"] == "picture" and end["saved_in"] == "generated-assets"
    assert _counts(server) == 1 and end["outcome"] == "stopped"
    assert len(list((tmp_path / "generated-assets").glob("*.png"))) == 1


def test_a_stopped_picture_call_asks_for_no_next_picture(world):
    mod, helper, server, tmp_path = world
    _called(mod, helper, "generate_image", {"prompt": "p", "model": "nano-banana-3", "num_images": 4})
    end = _finish(server)
    assert len(server.seen) == 1 and end["settled"] == "saved"
    assert end["answer"].startswith("Generated 1 of 4 images with Nano Banana 3, counted as 1 picture.")
    assert "The other 3 were not asked for after the stop." in end["answer"]


def test_a_stopped_call_whose_first_answer_came_back_blank_asks_no_next_picture(world):
    """The stop is read before every further request, whatever the last one
    answered: a blank answer (a safety block) asks no next picture."""
    mod, helper, server, tmp_path = world
    blank = (200, {"candidates": [{"content": {"parts": [{"text": "I cannot make that picture."}]}}]}, {})
    server.vendor = [blank, blank, blank, blank]
    _called(mod, helper, "generate_image", {"prompt": "p", "model": "nano-banana-3", "num_images": 4})
    assert len(server.seen) == 1 and _finish(server)["settled"] == "none" and _counts(server) == 0


def test_a_picture_the_vendor_refuses_after_a_stop_counts_nothing(world):
    mod, helper, server, tmp_path = world
    server.vendor = [(400, {"error": {"message": "The prompt was refused."}}, {})]
    _called(mod, helper, "generate_image", {"prompt": "p", "model": "gpt-image"})
    assert _finish(server)["settled"] == "none" and _counts(server) == 0


def test_a_busy_relay_is_not_asked_again_after_a_stop(world):
    """The relay's busy answer sends nothing to the vendor: after a stop it is
    not sent again, and nothing is counted."""
    mod, helper, server, tmp_path = world
    server.vendor = [(503, {"detail": "relay_busy"}, {"retry-after": "1"})]
    _called(mod, helper, "generate_image", {"prompt": "p", "model": "nano-banana-3"})
    assert len(server.seen) == 1 and _finish(server)["settled"] == "none" and _counts(server) == 0


@pytest.mark.parametrize("model", ["nano-banana-3", "gpt-image"])
def test_a_picture_named_inside_the_minute_finishes_its_save_past_it(world, monkeypatch, model):
    """The minute bounds the wait for the vendor's word, not the save: a
    picture the vendor answered inside it is saved though its save outlasts
    it."""
    mod, helper, server, tmp_path = world
    monkeypatch.setattr(helper, "LOOK_S", 0.8)
    real = mod._save_and_show

    async def slow(*args, **kwargs):
        await asyncio.sleep(1.0)
        return await real(*args, **kwargs)
    monkeypatch.setattr(mod, "_save_and_show", slow)
    _called(mod, helper, "generate_image", {"prompt": "a harbour at dawn", "model": model})
    assert _finish(server)["settled"] == "saved" and _counts(server) == 1


def test_a_stop_before_the_relay_said_busy_waits_for_no_retry(world):
    """The stop came before the relay's busy answer: the call does not sit out
    the relay's wait, so it ends with the busy answer, asks nothing again and
    is not counted (a call cut at the minute's end would be)."""
    mod, helper, server, tmp_path = world
    server.vendor = [(503, {"detail": "relay_busy"}, {"retry-after": "5"})]
    started = time.monotonic()
    _called(mod, helper, "generate_image", {"prompt": "p", "model": "nano-banana-3"})
    assert len(server.seen) == 1 and time.monotonic() - started < helper.LOOK_S
    assert _counts(server) == 0 and _finish(server)["settled"] == "none"


def test_a_stop_during_the_relays_wait_sends_nothing_again(world):
    """The stop came while the call sat out the relay's busy answer: nothing
    is sent again after the wait."""
    mod, helper, server, tmp_path = world
    server.stop_at = time.monotonic() + 1.0      # after the busy answer, inside its wait
    server.vendor = [(503, {"detail": "relay_busy"}, {"retry-after": "2"})]
    _called(mod, helper, "generate_image", {"prompt": "p", "model": "nano-banana-3"})
    assert len(server.seen) == 1 and _counts(server) == 0


def test_a_split_handed_on_as_a_job_is_priced_by_its_answer(world, monkeypatch):
    """A split longer than the caller's wait goes on as a job. Its end is
    priced from its answer as the call's own would be: a split's row, with
    the names it asked among the job's arguments."""
    mod, helper, server, tmp_path = world
    server.stop_at = float("inf")                       # nobody stops it
    server.wait_s, server.delay = helper.MARGIN_S + 1.0, 2.0   # handed on after one second
    layers = {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": PNG_B64}}] * 4}}],
              "usageMetadata": {"candidatesTokenCount": 4480}}
    server.vendor = [(200, layers, {})]
    (tmp_path / "in.png").write_bytes(PNG)
    args = {"prompt": "p", "image_path": str(tmp_path / "in.png"), "layers": ["the house", "the sun", "the tree"]}
    answer = _called(mod, helper, "edit_image_ai", args)
    assert answer[0].text.startswith(helper.HANDED_ON)
    end = _finish(server)
    assert end["outcome"] == "done" and end["answered_in_call"] is False
    assert end["answer"].startswith("Split the picture into 4 layers with Nano Banana 3, counted as 4 pictures.")
    assert len(list((tmp_path / "generated-assets").glob("layers_*.png"))) == 4
    opened = next(b for s, b in server.posts if s == "tool-jobs")
    block = _parse_costs_block(json.loads((MCP_DIR / "manifest.json").read_text())["costs"], "image-gen-mcp")
    monkeypatch.setattr(mcp_cost_engine, "find_costs_block_for_tool",
                        lambda name: ("image-gen-mcp", "edit_image_ai", block))
    fee = jobs.fee_of_job({"mcp": "image-gen-mcp", "tool": "edit_image_ai", "arguments": opened["arguments"]},
                          end["answer"])
    assert fee.amount == pytest.approx(4 * PICTURE + SENT + SPLIT_THINK)

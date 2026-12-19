"""Unit tests for image-gen-mcp: the requests it sends for Nano Banana 3
and GPT Image 2.6, with reference pictures, their prices, and the names it shows.

The wire tests run the tool in hosted mode against a stand-in on loopback (a
threaded ``http.server`` on 127.0.0.1) that records each request and answers
with the vendor's documented answer: OpenAI's Image API returns
``data[].b64_json``, Gemini's ``generateContent`` returns ``inlineData``
parts. No vendor is ever called.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import threading
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from services.mcp import mcp_cost_engine
from services.mcp.mcp_registry import _parse_costs_block
from tests._paths import CUSTOM_MCPS, load_mcp_server
from tests.mcp.media_charge import charge, text_of

MCP_DIR = CUSTOM_MCPS / "image-gen-mcp"
RELAY_TOKEN = "relay-token-for-tests"


def _png() -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGBA", (8, 8), (10, 20, 30, 128)).save(buf, format="PNG")
    return buf.getvalue()


PNG = _png()
PNG_B64 = base64.b64encode(PNG).decode()

# Nano Banana 3's prices (https://aistudio.google.com/docs/pricing): a 1K
# picture, a picture sent in (1,120 tokens at $1.50 a million), and a call's
# thinking at $7.50 a million as the measured calls counted it: 774 tokens for a
# call of one picture, 1,806 for a split.
PICTURE, SENT, THINK, SPLIT_THINK = 0.0336, 0.0017, 0.0058, 0.0135
MADE = PICTURE + THINK              # a picture of generate_image
EDITED = PICTURE + SENT + THINK     # an edit of one picture


class _StandIn(BaseHTTPRequestHandler):
    """Answers like the vendors' documented responses, records every request.
    A server's ``refusal`` (status, body), when set, answers every request."""

    seen: list[dict]

    def log_message(self, *args):  # the test output stays quiet
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        url = urlsplit(self.path)
        self.server.seen.append({
            "path": url.path, "query": url.query, "headers": dict(self.headers), "body": body,
        })
        status = 200
        if self.server.refusal is not None:
            status, answer = self.server.refusal
        elif url.path.endswith("/v1/images/generations"):
            n = json.loads(body).get("n", 1)
            answer = {"created": 1, "data": [{"b64_json": PNG_B64}] * n}
        elif url.path.endswith("/v1/images/edits"):
            answer = {"created": 1, "data": [{"b64_json": PNG_B64}]}
        elif url.path.endswith(":generateContent"):
            answer = {"candidates": [{"content": {"parts": [
                {"inlineData": {"mimeType": "image/png", "data": PNG_B64}},
            ]}}]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        out = json.dumps(answer).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@pytest.fixture()
def standin():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _StandIn)
    server.seen = []
    server.refusal = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture()
def mod(monkeypatch, tmp_path, standin):
    """The server module in hosted mode, its relay base pointed at the stand-in."""
    for key in ("GOOGLE_AI_API_KEY", "OPENAI_IMAGE_API_KEY", "PROXY_URL", "OTO_SESSION_ID",
                "OTODOCK_RELAY_ERROR"):
        monkeypatch.delenv(key, raising=False)
    host, port = standin.server_address
    monkeypatch.setenv("OTODOCK_RELAY_BASE", f"http://{host}:{port}/v1/relay")
    monkeypatch.setenv("OTODOCK_RELAY_TOKEN", RELAY_TOKEN)
    monkeypatch.setenv("IMAGE_SAVE_DIR", str(tmp_path))
    return load_mcp_server(MCP_DIR)


def _call(mod, name, args):
    """The tool's answer as its text blocks, an error result's too."""
    res = asyncio.run(mod.call_tool(name, args))
    return getattr(res, "content", res)


def _failed(mod, name, args) -> str:
    """The text of an answer that must be an error result (never charged)."""
    res = asyncio.run(mod.call_tool(name, args))
    assert getattr(res, "isError", False), res
    return res.content[0].text


def _parts(request: dict) -> list[tuple[str, bytes]]:
    """A multipart body's parts in order, repeated names kept."""
    raw = (f"Content-Type: {request['headers']['Content-Type']}\r\n\r\n").encode() + request["body"]
    msg = BytesParser(policy=HTTP).parsebytes(raw)
    return [(part.get_param("name", header="content-disposition"), part.get_payload(decode=True))
            for part in msg.iter_parts()]


def _multipart(request: dict) -> dict[str, bytes]:
    raw = (f"Content-Type: {request['headers']['Content-Type']}\r\n\r\n").encode() + request["body"]
    msg = BytesParser(policy=HTTP).parsebytes(raw)
    return {part.get_param("name", header="content-disposition"): part.get_payload(decode=True)
            for part in msg.iter_parts()}


# ───────────────────────────── GPT Image 2.6 ─────────────────────────────────


class TestGptImageWire:
    def test_standard_runs_flare_at_medium(self, mod, standin, tmp_path):
        out = _call(mod, "generate_image", {
            "prompt": "a lighthouse", "model": "gpt-image", "aspect_ratio": "16:9", "num_images": 2,
        })
        assert out[0].text.startswith("Generated 2 image(s) with GPT Image 2.6 Flare.")
        (req,) = standin.seen
        assert req["path"] == "/v1/relay/openai-image/v1/images/generations"
        assert req["headers"]["Authorization"] == f"Bearer {RELAY_TOKEN}"
        assert json.loads(req["body"]) == {
            "model": "gpt-image-2.6-flare", "prompt": "a lighthouse",
            "n": 2, "size": "1536x1024", "quality": "medium",
        }
        saved = sorted((tmp_path / "generated-assets").iterdir())
        assert len(saved) == 2 and saved[0].read_bytes() == PNG

    def test_high_runs_sunburst_at_high(self, mod, standin):
        out = _call(mod, "generate_image", {"prompt": "a chart", "model": "gpt-image", "quality": "high"})
        assert "GPT Image 2.6 Sunburst" in out[0].text
        body = json.loads(standin.seen[0]["body"])
        assert body["model"] == "gpt-image-2.6-sunburst"
        assert body["quality"] == "high"
        assert body["size"] == "1024x1024"

    @pytest.mark.parametrize(("ratio", "size"), [
        ("1:1", "1024x1024"), ("9:16", "1024x1536"), ("3:4", "1024x1536"), ("2:3", "1024x1536"),
        ("4:3", "1536x1024"), ("3:2", "1536x1024"), ("21:9", "1536x1024"),
    ])
    def test_sizes_are_the_vendors_recommended_three(self, mod, standin, ratio, size):
        _call(mod, "generate_image", {"prompt": "p", "model": "gpt-image", "aspect_ratio": ratio})
        assert json.loads(standin.seen[0]["body"])["size"] == size

    def test_edit_runs_sunburst_with_the_mask(self, mod, standin, tmp_path):
        src = tmp_path / "in.png"
        mask = tmp_path / "mask.png"
        src.write_bytes(PNG)
        mask.write_bytes(PNG)
        out = _call(mod, "edit_image_ai", {
            "image_path": str(src), "prompt": "add a boat", "model": "gpt-image",
            "mask_path": str(mask),
        })
        assert out[0].text.startswith("Edited image with GPT Image 2.6 Sunburst.")
        (req,) = standin.seen
        assert req["path"] == "/v1/relay/openai-image/v1/images/edits"
        parts = _multipart(req)
        assert parts["model"] == b"gpt-image-2.6-sunburst"
        assert parts["quality"] == b"medium"
        assert parts["size"] == b"1024x1024"
        assert parts["n"] == b"1"
        assert parts["image"] == PNG and parts["mask"] == PNG

    def test_edit_high_quality(self, mod, standin, tmp_path):
        src = tmp_path / "in.png"
        src.write_bytes(PNG)
        _call(mod, "edit_image_ai", {"image_path": str(src), "prompt": "p", "model": "gpt-image",
                                     "quality": "high"})
        assert _multipart(standin.seen[0])["quality"] == b"high"

    def test_vendor_refusal_reads_as_an_error(self, mod, monkeypatch):
        async def refuse(*a, **kw):
            import httpx
            req = httpx.Request("POST", "http://127.0.0.1/v1/images/generations")
            raise httpx.HTTPStatusError("400 Bad Request", request=req,
                                        response=httpx.Response(400, request=req))
        monkeypatch.setattr(mod, "_generate_openai", refuse)
        # An error result is never charged (the cost engine skips it).
        assert _failed(mod, "generate_image", {"prompt": "p", "model": "gpt-image"}).startswith(
            "Error generating image:")

    @pytest.mark.parametrize("tool,helper,args,said", [
        ("generate_image", "_generate_openai", {"prompt": "p", "model": "gpt-image"},
         "The hosted relay does not offer GPT Image 2.6 yet. Use the model nano-banana-3 (Nano Banana 3) instead."),
        ("edit_image_ai", "_edit_openai", {"prompt": "p", "model": "gpt-image"},
         "The hosted relay does not offer GPT Image 2.6 yet. Use the model nano-banana-3 (Nano Banana 3) instead."),
        ("generate_image", "_generate_nano_banana", {"prompt": "p", "model": "nano-banana-3"},
         "The hosted relay does not offer Nano Banana 3 to this install."),
    ])
    def test_a_model_the_relay_does_not_offer_is_one_sentence(self, mod, monkeypatch, tmp_path, tool, helper,
                                                             args, said):
        async def refuse(*a, **kw):
            import httpx
            req = httpx.Request("POST", "http://127.0.0.1/v1/images/generations")
            raise httpx.HTTPStatusError("400 Bad Request", request=req, response=httpx.Response(
                400, request=req, json={"detail": "model_not_allowed", "model": "gemini-nano-banana-3"}))
        monkeypatch.setattr(mod, helper, refuse)
        if tool == "edit_image_ai":
            src = tmp_path / "in.png"
            src.write_bytes(PNG)
            args = {**args, "image_path": str(src)}
        text = _failed(mod, tool, args)
        assert text.startswith("Error ") and text.endswith(said)
        assert "{" not in text

    # The relay's answers for a model, and for a vendor with its key saved,
    # that staff switched off.
    _PAUSED_MODEL = (400, {"detail": "model_not_allowed", "model": "m", "reason": "switched_off",
                           "message": "This model is paused on OtoDock for a while."})
    _PAUSED_VENDOR = (403, {"detail": "vendor_disabled", "reason": "switched_off",
                            "message": "This service is paused on OtoDock for a while. Try again "
                                       "later, or use your own API key."})
    _MODEL_SAID = "The hosted relay has paused this picture model for a while. Try again later."
    _VENDOR_SAID = "The hosted relay has paused this picture service for a while. Try again later."

    @pytest.mark.parametrize("tool,model,vendor", [
        ("generate_image", "nano-banana-3", "google-ai"),
        ("edit_image_ai", "nano-banana-3", "google-ai"),
        ("generate_image", "gpt-image", "openai-image"),
        ("edit_image_ai", "gpt-image", "openai-image"),
    ])
    @pytest.mark.parametrize("answer,said", [(_PAUSED_MODEL, _MODEL_SAID), (_PAUSED_VENDOR, _VENDOR_SAID)],
                             ids=["model", "service"])
    def test_a_model_or_service_the_relay_paused_says_it_comes_back(self, mod, standin, tmp_path,
                                                                     tool, model, vendor, answer, said):
        standin.refusal = answer
        args = {"prompt": "p", "model": model}
        if tool == "edit_image_ai":
            src = tmp_path / "in.png"
            src.write_bytes(PNG)
            args["image_path"] = str(src)
        out = _call(mod, tool, args)
        verb = "editing" if tool == "edit_image_ai" else "generating"
        assert out[0].text == f"Error {verb} image: {said}"
        assert standin.seen and all(r["path"].startswith(f"/v1/relay/{vendor}/") for r in standin.seen)
        # The sentence names no model: the tool's options change apart from it.
        names = {model, "Nano Banana", "nano-banana", "Pro", "GPT Image", "gpt-image", "Gemini", "Flare", "Sunburst"}
        assert not [n for n in names if n.lower() in out[0].text.lower()]

    _RUNNING = "Other pictures of this account are being made. Try again when one of them is done."

    @pytest.mark.parametrize("model", ["nano-banana-3", "gpt-image"])
    @pytest.mark.parametrize("answer,said", [
        ({"detail": "relay_busy"}, "OtoDock is busy right now. Try again in a minute."),
        ({"detail": "relay_busy", "message": _RUNNING}, _RUNNING),
    ], ids=["busy", "pictures running"])
    def test_a_busy_relay_says_so(self, mod, standin, model, answer, said):
        standin.refusal = (503, answer)
        out = _call(mod, "generate_image", {"prompt": "p", "model": model})
        assert out[0].text == f"Error generating image: {said}"

    _TOO_LONG = ("The picture took longer than 115 seconds, so the relay stopped waiting. "
                 "Nothing was charged.")

    @pytest.mark.parametrize("answer", [(504, {"detail": "vendor_timeout", "message": _TOO_LONG}),
                                        (429, {"detail": "pictures_paused", "message": _RUNNING})],
                             ids=["too long", "paused"])
    def test_a_relay_refusal_in_words_is_that_sentence(self, mod, standin, answer):
        """A split makes the relay's stop at 115 s likelier: the person must
        read that nothing was charged, not the relay's JSON."""
        standin.refusal = answer
        out = _call(mod, "generate_image", {"prompt": "p", "model": "nano-banana-3"})
        assert out[0].text == f"Error generating image: {answer[1]['message']}"

    def test_a_message_with_no_relay_code_keeps_the_status(self, mod, standin):
        """A gateway in front of the relay is not the relay: its words stay
        beside the status, as before."""
        standin.refusal = (504, {"message": self._TOO_LONG})
        out = _call(mod, "generate_image", {"prompt": "p", "model": "nano-banana-3"})
        assert out[0].text == f'Error generating image: The OtoDock relay answered 504: {{"message": "{self._TOO_LONG}"}}'

    def test_a_picture_service_never_set_up_keeps_the_answers_own_words(self, mod, standin):
        # Without the reason the vendor was never set up: nothing comes back.
        standin.refusal = (403, {"detail": "vendor_disabled"})
        out = _call(mod, "generate_image", {"prompt": "p", "model": "nano-banana-3"})
        assert out[0].text == 'Error generating image: The OtoDock relay answered 403: {"detail": "vendor_disabled"}'

    def test_another_refusal_shows_the_answers_own_words(self, mod, monkeypatch):
        # Any other answer keeps its code and its words: the agent reads them.
        async def refuse(*a, **kw):
            import httpx
            req = httpx.Request("POST", "http://127.0.0.1/v1/images/generations")
            raise httpx.HTTPStatusError("429 Too Many", request=req, response=httpx.Response(
                429, request=req, json={"detail": "rate_limited"}))
        monkeypatch.setattr(mod, "_generate_openai", refuse)
        text = _failed(mod, "generate_image", {"prompt": "p", "model": "gpt-image"})
        assert 'The OtoDock relay answered 429: {"detail": "rate_limited"}' in text

    def test_byo_goes_to_openai_with_the_key(self, monkeypatch, tmp_path):
        for key in ("OTODOCK_RELAY_BASE", "OTODOCK_RELAY_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("OPENAI_IMAGE_API_KEY", "sk-test-not-a-key")
        monkeypatch.setenv("IMAGE_SAVE_DIR", str(tmp_path))
        mod = load_mcp_server(MCP_DIR)
        url, headers = mod._vendor_request_args("openai-image", "/v1/images/generations")
        assert url == "https://api.openai.com/v1/images/generations"
        assert headers == {"Authorization": "Bearer sk-test-not-a-key"}

    def test_byo_goes_to_google_with_the_key_in_its_header(self, monkeypatch, tmp_path):
        """Never in the address: where the credential exit carries the key the
        tool holds a placeholder, which the exit fills in this header alone."""
        for key in ("OTODOCK_RELAY_BASE", "OTODOCK_RELAY_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("GOOGLE_AI_API_KEY", "g-test-not-a-key")
        monkeypatch.setenv("IMAGE_SAVE_DIR", str(tmp_path))
        mod = load_mcp_server(MCP_DIR)
        url, headers = mod._vendor_request_args("google-ai", "/v1beta/models/m:generateContent")
        assert url == "https://generativelanguage.googleapis.com/v1beta/models/m:generateContent"
        assert headers == {"x-goog-api-key": "g-test-not-a-key"}


# ───────────────────────────── the default: Nano Banana 3 ───────────────────


class TestTheDefault:
    def test_a_picture_with_no_model_is_nano_banana_3(self, mod, standin):
        out = _call(mod, "generate_image", {"prompt": "a cat", "aspect_ratio": "9:16"})
        assert out[0].text.startswith("Generated 1 image(s) with Nano Banana 3, counted as 1 picture.\nDisplayed to user.")
        (req,) = standin.seen
        assert req["path"] == "/v1/relay/google-ai/v1beta/models/gemini-nano-banana-3:generateContent"
        body = json.loads(req["body"])
        assert body["generationConfig"] == {"responseModalities": ["IMAGE"],
                                            "imageConfig": {"aspectRatio": "9:16", "imageSize": "1K"},
                                            "responseFormat": {"image": {"mimeType": "IMAGE_PNG"}}}

    def test_an_edit_sends_its_picture_by_what_the_file_holds(self, mod, standin, tmp_path):
        src = tmp_path / "in.jpg"          # a PNG named like a JPEG
        src.write_bytes(PNG)
        _call(mod, "edit_image_ai", {"image_path": str(src), "prompt": "warmer light"})
        (req,) = standin.seen
        assert req["path"] == "/v1/relay/google-ai/v1beta/models/gemini-nano-banana-3:generateContent"
        parts = json.loads(req["body"])["contents"][0]["parts"]
        assert parts[0]["inlineData"]["mimeType"] == "image/png"



# ───────────────────────────── a word of an earlier version ──────────────────


# Released 2.0.0 offered "nano-banana" (Nano Banana Pro) and wrote "Nano Banana
# Pro" in its answers; the 2.1 work offered "nano-banana-2.1". A task, an app's
# button or an agent's memory may hold any of them.
OLD_NAMES = ["nano-banana", "nano-banana-pro", "nano-banana-2.1", "Nano Banana Pro", "NANO_BANANA",
             "Nano Banana 2.1"]


class TestAStoredName:
    @pytest.mark.parametrize("name", OLD_NAMES)
    @pytest.mark.parametrize("tool", ["generate_image", "edit_image_ai"])
    def test_a_stored_name_runs_on_nano_banana_3(self, mod, standin, tmp_path, monkeypatch, tool, name):
        asyncio.run(mod.list_tools())
        told: list[str] = []

        async def making(prompt, model):
            told.append(model)
            return True
        monkeypatch.setattr(mod, "_push_generating", making)
        args = {"prompt": "a cat", "model": name}
        if tool == "edit_image_ai":
            (tmp_path / "in.png").write_bytes(PNG)
            args["image_path"] = str(tmp_path / "in.png")
        out = _call(mod, tool, args)
        assert "Nano Banana 3" in out[0].text.split("\n", 1)[0], out[0].text
        (req,) = standin.seen
        assert req["path"] == "/v1/relay/google-ai/v1beta/models/gemini-nano-banana-3:generateContent"
        assert told == ["nano-banana-3"]

    def test_the_job_opens_with_the_option_that_runs(self, mod, monkeypatch):
        opened: list[dict] = []
        real = mod.ToolJob.open

        async def open_(**kw):
            opened.append(kw)
            return await real(**kw)
        monkeypatch.setattr(mod.ToolJob, "open", open_)
        asyncio.run(mod.list_tools())
        _call(mod, "generate_image", {"prompt": "a cat", "model": "nano-banana"})
        [job] = opened
        assert job["arguments"]["model"] == "nano-banana-3" and job["title"] == "Nano Banana 3 picture"

    def test_a_name_no_version_had_is_refused_with_the_options(self, mod, standin):
        asyncio.run(mod.list_tools())
        text = _failed(mod, "generate_image", {"prompt": "p", "model": "nano-banana-4"})
        assert '"nano-banana-3", "gpt-image"' in text and not standin.seen

    @pytest.mark.parametrize(("model", "listed"), [("nano-banana", False), ("rig-no-such-model", True)])
    def test_an_earlier_option_beside_a_wrong_argument_is_refused_for_that_alone(self, mod, standin, model, listed):
        """The rig's row: the refusal of the other argument names the model
        only when the model was not taken, and nothing is sent."""
        asyncio.run(mod.list_tools())
        text = _failed(mod, "generate_image", {"prompt": "p", "model": model, "aspect_ratio": "rig-no-such-ratio"})
        assert "aspect_ratio must be one of" in text and ("model must be one of" in text) is listed
        assert not standin.seen

    def test_the_map_ends_on_an_option_the_tool_offers(self, mod):
        tools = {t.name: t for t in asyncio.run(mod.list_tools())}
        for name in ("generate_image", "edit_image_ai"):
            offered = tools[name].inputSchema["properties"]["model"]["enum"]
            assert set(mod.MODEL_SUCCESSORS.values()) <= set(offered)
            assert not set(mod.MODEL_SUCCESSORS) & set(offered)


# ───────────────────────────── Nano Banana 3 ───────────────────────────────


class TestNanoBanana3Wire:
    @pytest.mark.parametrize("spelling", ["nano-banana-3", "Nano Banana 3", "NANO_BANANA_3"])
    def test_generate_calls_google_s_3(self, mod, standin, spelling):
        # A client lists the tools first: the argument check reads the listed schema.
        asyncio.run(mod.list_tools())
        out = _call(mod, "generate_image", {"prompt": "a cat", "model": spelling})
        assert out[0].text.startswith("Generated 1 image(s) with Nano Banana 3, counted as 1 picture.\nDisplayed to user.")
        (req,) = standin.seen
        assert req["path"] == "/v1/relay/google-ai/v1beta/models/gemini-nano-banana-3:generateContent"
        body = json.loads(req["body"])
        assert body["generationConfig"] == {"responseModalities": ["IMAGE"],
                                            "imageConfig": {"aspectRatio": "1:1", "imageSize": "1K"},
                                            "responseFormat": {"image": {"mimeType": "IMAGE_PNG"}}}

    def test_edit_calls_google_s_3(self, mod, standin, tmp_path):
        src = tmp_path / "in.png"
        src.write_bytes(PNG)
        out = _call(mod, "edit_image_ai", {"image_path": str(src), "prompt": "warmer light",
                                           "model": "nano-banana-3"})
        assert out[0].text.startswith("Edited image with Nano Banana 3, counted as 1 picture.\nDisplayed to user.")
        (req,) = standin.seen
        assert req["path"] == "/v1/relay/google-ai/v1beta/models/gemini-nano-banana-3:generateContent"

    def test_3_is_the_default(self, mod):
        tools = {t.name: t for t in asyncio.run(mod.list_tools())}
        for name in ("generate_image", "edit_image_ai"):
            model = tools[name].inputSchema["properties"]["model"]
            assert model["default"] == "nano-banana-3"
            assert model["enum"] == ["nano-banana-3", "gpt-image"]

    @staticmethod
    def _picture(path: Path, alpha: int | None) -> str:
        from PIL import Image
        if alpha is None:
            Image.new("RGB", (8, 8), (10, 20, 30)).save(path, format="PNG")
        else:
            Image.new("RGBA", (8, 8), (10, 20, 30, alpha)).save(path, format="PNG")
        return str(path)

    @pytest.mark.parametrize("alpha", [128, 0, 255, None])
    def test_an_edit_asks_the_same_of_every_picture(self, mod, standin, tmp_path, alpha):
        """Google refused a see-through layer sent with ``background``, counted
        as 131,209 input tokens (a measured call): no edit asks it, whatever
        its picture's alpha."""
        src = self._picture(tmp_path / "in.png", alpha)
        _call(mod, "edit_image_ai", {"image_path": src, "prompt": "bluer"})
        config = json.loads(standin.seen[0]["body"])["generationConfig"]
        assert config["imageConfig"] == {"imageSize": "1K"}
        assert config["responseFormat"] == {"image": {"mimeType": "IMAGE_PNG"}}

    def test_gpt_image_is_asked_none_of_google_s_fields(self, mod, standin, tmp_path):
        src = self._picture(tmp_path / "in.png", 128)
        _call(mod, "edit_image_ai", {"image_path": src, "prompt": "p", "model": "gpt-image"})
        assert "background" not in _multipart(standin.seen[0])

    @pytest.mark.parametrize("constant, field", [
        ("GOOGLE_IMAGE_SIZE", "imageSize"), ("GOOGLE_IMAGE_FORMAT", "responseFormat")])
    def test_each_field_a_measured_call_may_drop_is_one_constant(self, mod, standin, tmp_path, monkeypatch,
                                                                 constant, field):
        monkeypatch.setattr(mod, constant, None)
        src = self._picture(tmp_path / "in.png", 128)
        _call(mod, "edit_image_ai", {"image_path": src, "prompt": "p"})
        _call(mod, "generate_image", {"prompt": "p"})
        for req in standin.seen:
            assert field not in json.dumps(json.loads(req["body"])["generationConfig"])


    def test_a_draft_picture_is_never_the_answer(self, mod):
        """A thinking model may send its drafts first, each part marked
        ``thought`` (Google's generateContent answer): the picture is the part
        that is not."""
        draft = base64.b64encode(b"draft").decode()
        answer = {"candidates": [{"content": {"parts": [
            {"text": "Planning the composition.", "thought": True},
            {"inlineData": {"mimeType": "image/png", "data": draft}, "thought": True},
            {"inlineData": {"mimeType": "image/png", "data": PNG_B64}},
        ]}}]}
        got = mod._gemini_pictures(answer)
        assert got == [PNG] and got.counted == 1
        only_drafts = {"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": draft}, "thought": True},
        ]}}]}
        got = mod._gemini_pictures(only_drafts)
        assert got == [] and got.counted == 0


class TestTheSavedFormat:
    """A saved picture's bytes are in the format its name says, whatever the
    vendor sent: Google sends JPEG when no format is asked."""

    @staticmethod
    def _sent(kind: str, mode: str = "RGB") -> bytes:
        from PIL import Image
        buf = io.BytesIO()
        Image.new(mode, (8, 8), (200, 10, 10) if mode == "RGB" else (200, 10, 10, 100)).save(buf, format=kind)
        return buf.getvalue()

    @staticmethod
    def _kind(path: Path) -> tuple[str, str]:
        from PIL import Image
        with Image.open(path) as img:
            return img.format, img.mode

    @pytest.mark.parametrize(("name", "sent", "mode", "kept", "saved"), [
        ("a.png", "PNG", "RGBA", True, ("PNG", "RGBA")),
        ("a.png", "JPEG", "RGB", False, ("PNG", "RGB")),
        ("a.png", "WEBP", "RGBA", False, ("PNG", "RGBA")),
        ("a.jpg", "PNG", "RGBA", False, ("JPEG", "RGB")),
        ("a.JPEG", "JPEG", "RGB", True, ("JPEG", "RGB")),
        ("a.webp", "PNG", "RGB", False, ("WEBP", "RGB")),
        ("a", "JPEG", "RGB", False, ("PNG", "RGB")),
    ])
    def test_the_name_says_the_format(self, mod, tmp_path, name, sent, mode, kept, saved):
        data = self._sent(sent, mode)
        out = mod._in_format(data, str(tmp_path / name))
        assert (out == data) is kept
        (tmp_path / name).write_bytes(out)
        assert self._kind(tmp_path / name) == saved

    @pytest.mark.parametrize(("name", "there", "saved"), [
        ("poster.gif", None, "poster.gif.png"), ("poster.BMP", None, "poster.BMP.png"), ("poster", None, "poster.png"),
        ("poster.webp", None, "poster.webp"),
        # The changed name never lands on a picture the call did not name.
        ("poster.gif", "poster.png", "poster.gif.png"), ("poster", "poster.png", "poster_2.png"),
        ("poster.gif", "poster.gif.png", "poster.gif_2.png")])
    def test_a_name_in_a_format_the_tool_does_not_write_ends_in_png(self, mod, standin, tmp_path, name, there, saved):
        folder = tmp_path / "generated-assets"
        if there:
            folder.mkdir()
            (folder / there).write_bytes(b"the picture that was there")
        out = _call(mod, "generate_image", {"prompt": "p", "save_path": name})
        assert sorted(p.name for p in folder.iterdir()) == sorted({saved, there} - {None})
        assert str(folder / saved) in out[0].text
        assert self._kind(folder / saved)[0] == {".png": "PNG", ".webp": "WEBP"}[Path(saved).suffix]
        if there:
            assert (folder / there).read_bytes() == b"the picture that was there"

    def test_a_jpeg_holds_see_through_pixels_on_white(self, mod, tmp_path):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGBA", (8, 8), (0, 0, 0, 0)).save(buf, format="PNG")
        (tmp_path / "a.jpg").write_bytes(mod._in_format(buf.getvalue(), str(tmp_path / "a.jpg")))
        with Image.open(tmp_path / "a.jpg") as img:
            assert all(c > 245 for c in img.getpixel((4, 4)))

    def test_a_jpeg_answer_is_saved_as_png(self, mod, standin, tmp_path):
        standin.RequestHandlerClass = _ScriptedStandIn
        jpeg = base64.b64encode(self._sent("JPEG")).decode()
        standin.script = [(200, {}, {"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/jpeg", "data": jpeg}}]}}]})]
        out = _call(mod, "generate_image", {"prompt": "p", "save_path": "sea.png"})
        assert "Error" not in out[0].text
        assert self._kind(tmp_path / "generated-assets" / "sea.png") == ("PNG", "RGB")

    def test_bytes_no_one_can_read_are_not_saved_and_say_so(self, mod, standin, tmp_path):
        standin.RequestHandlerClass = _ScriptedStandIn
        standin.script = [(200, {}, {"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(b"not a picture").decode()}}]}}]})]
        out = _call(mod, "generate_image", {"prompt": "p"})
        assert out[0].text.startswith("Not saved, and counted") and not list(tmp_path.rglob("*.png"))


# ───────────────────────────── names and prices ──────────────────────────────


class TestTexts:
    def test_every_text_names_gpt_image_2_6(self, mod):
        manifest = json.loads((MCP_DIR / "manifest.json").read_text())
        skill = (MCP_DIR / "skills" / "image-gen.md").read_text()
        tools = json.dumps([t.model_dump() for t in asyncio.run(mod.list_tools())])
        for text in (manifest["description"], skill, tools, (MCP_DIR / "server.py").read_text()):
            assert "GPT Image 1.5" not in text
            assert "gpt-image-1" not in text
        assert "GPT Image 2.6" in manifest["description"]
        assert "GPT Image 2.6" in skill
        assert "Nano Banana 3" in manifest["description"]
        assert "nano-banana-3" in skill
        assert tuple(int(part) for part in manifest["version"].split(".")) >= (2, 0, 0)
        # An earlier version's word stands in the tool's map alone.
        server = (MCP_DIR / "server.py").read_text()
        for old in mod.MODEL_SUCCESSORS:
            assert server.count(f'"{old}"') == 1
        for text in (json.dumps(manifest), skill, tools, server):
            assert "Nano Banana Pro" not in text and "gemini-3-pro-image" not in text
            assert "Nano Banana 2.1" not in text and "gemini-nano-banana-2.1" not in text
        for text in (json.dumps(manifest), skill, tools):
            assert not [old for old in mod.MODEL_SUCCESSORS if f'"{old}"' in text]


def _answer(tool: str, label: str, n: int = 1) -> str:
    """The tool's own answer on success: Google's says what it is counted
    for, which its rows read, and an answer with no words of it (a job's
    stop, the engine's own text) is priced by its arguments. So each row is
    checked with it and without it."""
    counted = f", counted as {n} picture{'s' if n > 1 else ''}" if label.startswith("Nano Banana") else ""
    if tool == "generate_image":
        return f"Generated {n} image(s) with {label}{counted}.\nDisplayed to user. Saved to: /w/x.png"
    return f"Edited image with {label}{counted}.\nDisplayed to user. Saved to: /w/x.png"


class TestCosts:
    """Every row against the vendor's own price: Google's (``PICTURE``,
    ``SENT``, ``THINK``, ``SPLIT_THINK`` above). The GPT Image rows are
    OpenAI's, a reference at its $8 a million input tokens, an estimate until
    a real call's bill sets it."""

    @pytest.fixture()
    def block(self):
        manifest = json.loads((MCP_DIR / "manifest.json").read_text())
        return _parse_costs_block(manifest["costs"], "image-gen-mcp")

    @pytest.mark.parametrize(("args", "label", "amount"), [
        ({"model": "gpt-image"}, "GPT Image 2.6 Flare", 0.0435),
        ({"model": "gpt-image", "aspect_ratio": "1:1"}, "GPT Image 2.6 Flare", 0.0435),
        ({"model": "gpt-image", "aspect_ratio": "16:9"}, "GPT Image 2.6 Flare", 0.034),
        ({"model": "gpt-image", "quality": "high"}, "GPT Image 2.6 Sunburst", 0.0527),
        ({"model": "gpt-image", "quality": "high", "aspect_ratio": "9:16"}, "GPT Image 2.6 Sunburst", 0.0412),
        ({"model": "gpt-image", "num_images": 3}, "GPT Image 2.6 Flare", 0.1305),
        ({}, "Nano Banana 3", MADE),
        ({"num_images": 4}, "Nano Banana 3", 4 * MADE),
        ({"model": "nano-banana-3"}, "Nano Banana 3", MADE),
        ({"model": "nano-banana-3", "num_images": 3}, "Nano Banana 3", 3 * MADE),
        ({"model": "Nano Banana 3"}, "Nano Banana 3", MADE),
        ({"model": "GPT-Image", "quality": "High"}, "GPT Image 2.6 Sunburst", 0.0527),
        # A word of an earlier version costs what the option that runs it costs.
        *(({"model": old}, "Nano Banana 3", MADE) for old in OLD_NAMES),
        ({"model": "nano-banana", "num_images": 3}, "Nano Banana 3", 3 * MADE),
    ])
    def test_generate_rows(self, block, args, label, amount):
        for answer in (None, _answer("generate_image", label, args.get("num_images", 1))):
            hit = mcp_cost_engine.evaluate("image-gen-mcp", "generate_image", {"prompt": "p", **args}, block,
                                           tool_result=answer)
            assert hit is not None and hit.amount == pytest.approx(amount), answer

    def test_every_row_counts_at_most_the_pictures_the_tool_makes(self, mod, block):
        """The tool cuts a larger number to its own maximum, and says nothing of it."""
        [schema] = [t.inputSchema for t in asyncio.run(mod.list_tools()) if t.name == "generate_image"]
        most = schema["properties"]["num_images"]["maximum"]
        assert {r.multiply_max for r in block.rules if r.multiply_by} == {most} == {4}

    def test_every_edit_row_counts_at_most_the_references_the_tool_sends(self, mod, block):
        """The vendor's pictures in all, less the picture to edit, and a split's
        names as the tool's schema bounds them."""
        most = {"gpt-image": mod.OPENAI_MAX_PICTURES - 1}
        [schema] = [t.inputSchema for t in asyncio.run(mod.list_tools()) if t.name == "edit_image_ai"]
        for r in block.rules:
            if r.tool != "edit_image_ai":
                continue
            if "layers" in r.extra:
                assert r.multiply_max == schema["properties"]["layers"]["maxItems"] == 5, r
            elif "layers" in r.match:         # a split sends no reference
                assert not r.extra, r
            else:
                assert r.multiply_max == most.get(r.match.get("model"), mod.GOOGLE_MAX_PICTURES - 1), r

    @pytest.mark.parametrize("default", [1, 1000])
    @pytest.mark.parametrize(("args", "amount"), [
        ({"model": "gpt-image", "reference_paths": ["a.png"] * 15}, 0.0555 + 0.012 * 15),
        ({"reference_paths": ["a.png"] * 13}, EDITED + SENT * 13),
        ({"reference_paths": ["a.png"] * 5000}, EDITED + SENT * 13),
    ])
    def test_the_most_an_edit_adds_counts_whole(self, monkeypatch, block, args, amount, default):
        monkeypatch.setattr(mcp_cost_engine, "DEFAULT_MULTIPLY_MAX", default)
        hit = mcp_cost_engine.evaluate("image-gen-mcp", "edit_image_ai", args, block)
        assert hit.amount == pytest.approx(amount)

    @pytest.mark.parametrize("given", [5, 1_000_000, float("inf"), 10 ** 400])
    def test_a_larger_number_counts_what_the_tool_makes(self, block, given):
        hit = mcp_cost_engine.evaluate("image-gen-mcp", "generate_image", {"num_images": given}, block)
        assert hit.amount == pytest.approx(MADE * 4)

    @pytest.mark.parametrize(("args", "label", "amount"), [
        # An edit counts the picture it sends beside the picture it makes.
        ({"model": "gpt-image"}, "GPT Image 2.6 Sunburst", 0.0555),
        ({"model": "gpt-image", "quality": "high"}, "GPT Image 2.6 Sunburst", 0.0647),
        ({}, "Nano Banana 3", EDITED),
        ({"reference_paths": ["a.png", "b.png"]}, "Nano Banana 3", EDITED + 2 * SENT),
        ({"model": "nano-banana-3"}, "Nano Banana 3", EDITED),
        ({"model": "gpt-image", "reference_paths": ["a.png"]}, "GPT Image 2.6 Sunburst", 0.0675),
        ({"model": "nano banana 3"}, "Nano Banana 3", EDITED),
        *(({"model": old}, "Nano Banana 3", EDITED) for old in OLD_NAMES),
        ({"model": "nano-banana-pro", "reference_paths": ["a.png", "b.png"]}, "Nano Banana 3", EDITED + 2 * SENT),
    ])
    def test_edit_rows(self, block, args, label, amount):
        for answer in (None, _answer("edit_image_ai", label)):
            hit = mcp_cost_engine.evaluate("image-gen-mcp", "edit_image_ai", {"prompt": "p", **args}, block,
                                           tool_result=answer)
            assert hit is not None and hit.amount == pytest.approx(amount), answer

    @pytest.mark.parametrize("n", range(1, 25))
    @pytest.mark.parametrize("model", [None, "nano-banana-3", *OLD_NAMES])
    def test_a_picture_call_is_counted_by_the_pictures_its_answers_name(self, mod, block, n, model):
        """Whatever the call asked: Google may send more or fewer pictures,
        and bills each. A call asks up to four times and adds what each answer
        holds (six at most), so it counts up to 24. Past eight, two to four
        requests thought: the rows carry four. The words are the tool's own
        (``_counted_as``)."""
        args = {"prompt": "p", "num_images": 4} | ({"model": model} if model else {})
        said = f"Generated 1 of 4 images with Nano Banana 3{mod._counted_as(n)}.\nDisplayed to user."
        hit = mcp_cost_engine.evaluate("image-gen-mcp", "generate_image", args, block, tool_result=said)
        assert hit.amount == pytest.approx(MADE * n if n <= 8 else PICTURE * n + 4 * THINK)

    @pytest.mark.parametrize("n", range(1, 9))
    @pytest.mark.parametrize("model", [None, "nano-banana-3", *OLD_NAMES])
    def test_an_edit_or_a_split_is_counted_by_the_pictures_it_names(self, mod, block, n, model):
        """One request, one answer of six pictures at most (Google's page)."""
        args = {"prompt": "p"} | ({"model": model} if model else {})
        said = f"Edited image with Nano Banana 3{mod._counted_as(n)}.\nDisplayed to user."
        edit = mcp_cost_engine.evaluate("image-gen-mcp", "edit_image_ai", {**args, "reference_paths": ["a", "b"]},
                                        block, tool_result=said)
        assert edit.amount == pytest.approx(PICTURE * n + SENT * 3 + THINK)
        # A split thinks more than an edit: its rows read the layers asked.
        said = f"Split the picture into 4 layers with Nano Banana 3{mod._counted_as(n)}.\nDisplayed to user."
        split = mcp_cost_engine.evaluate("image-gen-mcp", "edit_image_ai", {**args, "layers": ["a", "b", "c"]},
                                         block, tool_result=said)
        assert split.amount == pytest.approx(PICTURE * n + SENT + SPLIT_THINK)

    def test_rows_count_up_to_the_most_a_call_can_count(self, block):
        """A picture call counts up to 24 (four answers), an edit or a split
        up to eight (one answer: Google documents six). Past that a call is
        priced by what was asked."""
        def rows(tool):
            return [r.result_has for r in block.rules if r.result_has and r.tool == tool]
        words = ["counted as 1 picture", *(f"counted as {n} pictures" for n in range(2, 25))]
        assert rows("generate_image") == words
        assert rows("edit_image_ai") == words[:8] * 2     # a split, then an edit
        # No row's words are a part of another's.
        assert not [a for a in words for b in words if a != b and a in b]

    def test_every_row_s_model_is_one_the_tool_offers(self, block, mod):
        tools = {t.name: t for t in asyncio.run(mod.list_tools())}
        for rule in block.rules:
            schema = tools[rule.tool].inputSchema["properties"]
            for key, value in rule.match.items():
                assert key in schema, (rule.tool, key)
                if isinstance(value, dict):      # {"present": true}: given, whatever it holds
                    continue
                for member in (value if isinstance(value, list) else [value]):
                    assert member in schema[key]["enum"], (rule.tool, key, member)


# ───────────────────────────── reference pictures ────────────────────────────


class TestReferences:
    def _pictures(self, tmp_path, n: int) -> list[str]:
        out = []
        for i in range(n):
            p = tmp_path / f"ref{i}.png"
            p.write_bytes(PNG)
            out.append(str(p))
        return out

    def test_google_gets_every_picture_inline_in_order(self, mod, standin, tmp_path):
        src, *refs = self._pictures(tmp_path, 3)
        out = _call(mod, "edit_image_ai", {"image_path": src, "prompt": "the first picture in the "
                                           "second's room", "reference_paths": refs})
        assert "The pictures, in order: ref0.png, ref1.png, ref2.png." in out[0].text
        parts = json.loads(standin.seen[0]["body"])["contents"][0]["parts"]
        assert [p["inlineData"]["data"] for p in parts[:3]] == [PNG_B64] * 3
        assert parts[3] == {"text": "the first picture in the second's room"}

    def test_openai_gets_repeated_image_parts_with_the_mask_last(self, mod, standin, tmp_path):
        src, *refs = self._pictures(tmp_path, 3)
        img = asyncio.run(mod._edit_openai(src, "p", src, "standard", refs))
        assert img == PNG
        names = [name for name, _ in _parts(standin.seen[0]) if name in ("image", "image[]", "mask")]
        assert names == ["image[]", "image[]", "image[]", "mask"]

    def test_one_openai_picture_keeps_the_single_image_part(self, mod, standin, tmp_path):
        (src,) = self._pictures(tmp_path, 1)
        asyncio.run(mod._edit_openai(src, "p", None, "standard"))
        assert [n for n, _ in _parts(standin.seen[0]) if n.startswith("image")] == ["image"]

    def test_a_file_that_is_not_a_picture_is_refused_before_any_call(self, mod, standin, tmp_path):
        (src,) = self._pictures(tmp_path, 1)
        fake = tmp_path / "fake.png"
        fake.write_bytes(b"not a picture")
        text = _failed(mod, "edit_image_ai", {"image_path": src, "prompt": "p", "reference_paths": [str(fake)]})
        assert "fake.png is not a picture" in text and not standin.seen

    def test_a_phones_jpeg_with_a_second_picture_is_a_jpeg(self, mod, standin, tmp_path):
        """Pillow names a phone's two-picture JPEG MPO, and it goes as a JPEG."""
        from PIL import Image
        photo = tmp_path / "phone.jpg"
        Image.new("RGB", (8, 8), (9, 9, 9)).save(photo, format="MPO", save_all=True,
                                                 append_images=[Image.new("RGB", (8, 8))])
        with Image.open(photo) as img:
            assert img.format == "MPO"
        out = _call(mod, "edit_image_ai", {"image_path": str(photo), "prompt": "p"})
        assert "Error" not in out[0].text
        part = json.loads(standin.seen[0]["body"])["contents"][0]["parts"][0]
        assert part["inlineData"]["mimeType"] == "image/jpeg"

    def test_a_picture_of_too_many_pixels_is_a_sentence(self, mod, standin, tmp_path, monkeypatch):
        from PIL import Image
        monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 4)
        (src,) = self._pictures(tmp_path, 1)
        text = _failed(mod, "edit_image_ai", {"image_path": src, "prompt": "p"})
        assert text == "Error: ref0.png has too many pixels to be read here. Make it smaller first."
        assert not standin.seen

    @pytest.mark.parametrize("kind", ["GIF", "BMP", "TIFF"])
    def test_a_picture_of_another_format_is_named(self, mod, standin, tmp_path, kind):
        from PIL import Image
        src = tmp_path / "old.png"
        Image.new("RGB", (8, 8)).save(src, format=kind)
        text = _failed(mod, "edit_image_ai", {"image_path": str(src), "prompt": "p"})
        assert f"old.png is a {kind} picture: send PNG, JPEG or WebP." in text and not standin.seen

    @pytest.mark.parametrize("blank", [[" "], ["", "a.png"], [None], [3]])
    def test_a_reference_that_names_no_file_is_refused_never_dropped(self, mod, standin, tmp_path, blank):
        """Every entry is priced as it was sent."""
        (src,) = self._pictures(tmp_path, 1)
        res = asyncio.run(mod._handle_edit({"image_path": src, "prompt": "p", "reference_paths": blank}))
        assert res.isError and "reference_paths holds an entry that names no file" in res.content[0].text
        assert not standin.seen

    def test_the_mask_is_read_like_every_picture(self, mod, standin, tmp_path):
        (src,) = self._pictures(tmp_path, 1)
        mask = tmp_path / "mask.png"
        mask.write_text("not a picture")
        args = {"image_path": src, "prompt": "p", "model": "gpt-image", "mask_path": str(mask)}
        assert "mask.png is not a picture" in _failed(mod, "edit_image_ai", args) and not standin.seen

    def test_a_mask_that_is_not_there_is_refused(self, mod, standin, tmp_path):
        """Dropped, the paid edit would change the whole picture."""
        (src,) = self._pictures(tmp_path, 1)
        args = {"image_path": src, "prompt": "p", "model": "gpt-image", "mask_path": str(tmp_path / "gone.png")}
        assert "file not found" in _failed(mod, "edit_image_ai", args) and not standin.seen

    def test_a_mask_is_no_reference(self, mod, standin, tmp_path):
        src, mask = self._pictures(tmp_path, 2)
        out = _call(mod, "edit_image_ai", {"image_path": src, "prompt": "p", "model": "gpt-image", "mask_path": mask})
        assert "The pictures, in order" not in out[0].text
        assert [n for n, _ in _parts(standin.seen[0]) if n in ("image", "image[]", "mask")] == ["image", "mask"]

    def test_the_hosted_bound_fits_the_relays_request(self, mod, standin, tmp_path):
        """The real 5 MiB: what it lets through is a request of under 8 MB,
        and one picture more is refused before any call."""
        src, big = self._pictures(tmp_path, 2)
        room = mod.HOSTED_PICTURE_BYTES - len(PNG)
        Path(big).write_bytes(PNG + b"\0" * (room - len(PNG)))
        out = _call(mod, "edit_image_ai", {"image_path": src, "prompt": "p" * 20_000, "reference_paths": [big]})
        assert "Error" not in out[0].text
        assert 6_900_000 < len(standin.seen[0]["body"]) < 8_000_000
        Path(big).write_bytes(PNG + b"\0" * (room - len(PNG) + 1))
        text = _failed(mod, "edit_image_ai", {"image_path": src, "prompt": "p", "reference_paths": [big]})
        assert "this edit sends 5 MB at most" in text and len(standin.seen) == 1

    def test_too_many_pictures_for_google(self, mod, standin, tmp_path):
        src, *refs = self._pictures(tmp_path, 15)
        text = _failed(mod, "edit_image_ai", {"image_path": src, "prompt": "p", "reference_paths": refs})
        assert "takes 14 pictures in all (got 15)" in text and not standin.seen

    def test_hosted_gpt_image_takes_no_references_yet(self, mod, standin, tmp_path):
        src, ref = self._pictures(tmp_path, 2)
        text = _failed(mod, "edit_image_ai", {"image_path": src, "prompt": "p", "model": "gpt-image",
                                              "reference_paths": [ref]})
        assert "Use nano-banana-3 for this edit." in text and not standin.seen

    def test_hosted_pictures_are_bounded_by_the_relays_request(self, mod, standin, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "HOSTED_PICTURE_BYTES", len(PNG))
        src, ref = self._pictures(tmp_path, 2)
        text = _failed(mod, "edit_image_ai", {"image_path": src, "prompt": "p", "reference_paths": [ref]})
        assert "Shrink them with file-tools' edit_image first." in text and not standin.seen

    def test_the_reference_list_is_a_declared_path(self):
        manifest = json.loads((MCP_DIR / "manifest.json").read_text())
        assert manifest["tool_arg_paths"]["edit_image_ai"]["reference_paths[*]"] == {"mode": "read"}


# ─────────────────────────── a relay too busy to start ───────────────────────


class _ScriptedStandIn(_StandIn):
    """Gives each answer of the server's ``script`` once (None: the vendor's),
    then the vendors'."""

    def do_POST(self):
        scripted = self.server.script.pop(0) if self.server.script else None
        if scripted is None:
            super().do_POST()
            return
        status, headers, answer = scripted
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append({"path": urlsplit(self.path).path, "query": "", "headers": dict(self.headers),
                                 "body": body})
        out = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class TestWhatIsCounted:
    """What the vendor billed is a plain answer its own row counts; what it did
    not is an error result. Through the platform's own charge step."""

    _DOWN = (500, {}, {"error": "down"})
    _BUSY = (503, {"retry-after": "0"}, {"detail": "relay_busy"})

    def _ran(self, monkeypatch, mod, standin, answers, args, tool="generate_image"):
        standin.RequestHandlerClass = _ScriptedStandIn
        standin.script = list(answers)
        result = asyncio.run(mod.call_tool(tool, dict(args)))
        failed, dollars = charge(monkeypatch, "image-gen-mcp", tool, args, result)
        assert failed is bool(getattr(result, "isError", False))
        return text_of(result), failed, dollars

    def test_a_later_picture_that_fails_keeps_the_ones_before_it(self, monkeypatch, mod, standin, tmp_path):
        args = {"prompt": "p", "model": "nano-banana-3", "num_images": 4}
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [None, None, self._DOWN], args)
        # A refusal is not billed: the two made are what Google bills.
        assert not failed and dollars == pytest.approx(2 * MADE)
        assert text.startswith("Generated 2 of 4 images with Nano Banana 3, counted as 2 pictures.\nDisplayed to "
                               "user. The rest failed: The OtoDock relay answered 500")
        assert "high" not in text
        assert len(list((tmp_path / "generated-assets").iterdir())) == 2 and len(standin.seen) == 3

    def test_the_same_after_a_second_busy(self, monkeypatch, mod, standin, tmp_path):
        args = {"prompt": "p", "model": "nano-banana-3", "num_images": 2}
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [None, self._BUSY, self._BUSY], args)
        assert not failed and dollars == pytest.approx(MADE)
        assert text.startswith("Generated 1 of 2 images with Nano Banana 3, counted as 1 picture.\nDisplayed to user. "
                               "The rest failed: OtoDock is busy right now. Try again in a minute. Saved to: ")

    @pytest.mark.parametrize("model, num", [("nano-banana-3", 3), ("gpt-image", 1)])
    def test_the_first_that_fails_is_an_error(self, monkeypatch, mod, standin, model, num):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [self._DOWN],
                                          {"prompt": "p", "model": model, "num_images": num})
        assert failed and dollars == 0 and text.startswith("Error generating image: ")

    def test_pictures_google_left_out_are_said(self, monkeypatch, mod, standin):
        nothing = (200, {}, {"candidates": [{"content": {"parts": [{"text": "no"}]}}]})
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [None, nothing, None],
                                          {"prompt": "p", "model": "nano-banana-3", "num_images": 3})
        assert not failed and dollars == pytest.approx(2 * MADE)
        assert text.startswith("Generated 2 of 3 images with Nano Banana 3, counted as 2 pictures.\nDisplayed to user. "
                               "No more came back. Saved to: ")

    @pytest.mark.parametrize("tool", ["generate_image", "edit_image_ai"])
    def test_a_picture_that_cannot_be_saved_is_counted(self, monkeypatch, mod, standin, tmp_path, tool):
        args = {"prompt": "p", "model": "nano-banana-3"}
        if tool == "edit_image_ai":
            src = tmp_path / "in.png"
            src.write_bytes(PNG)
            args["image_path"] = str(src)

        def full(self, data):
            raise OSError("no space left")

        monkeypatch.setattr(Path, "write_bytes", full)
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [], args, tool)
        assert not failed and dollars == pytest.approx(MADE if tool == "generate_image" else EDITED)
        assert text == ("Not saved, and counted as 1 picture: Nano Banana 3 made what you asked for and billed it.\n"
                        "Making it again is billed again. It could not be saved: no space left.")

    @pytest.mark.parametrize("save_path", ["error.png", "Errors/terror.png"])
    @pytest.mark.parametrize("tool", ["generate_image", "edit_image_ai"])
    def test_a_files_own_name_never_reads_as_a_failure(self, monkeypatch, mod, standin, tmp_path, tool, save_path):
        """Claude Code's hook reads "error" in a first line as a failed call."""
        args = {"prompt": "p", "model": "nano-banana-3", "save_path": save_path}
        if tool == "edit_image_ai":
            for name in ("in.png", "error.png"):
                (tmp_path / name).write_bytes(PNG)
            args |= {"image_path": str(tmp_path / "in.png"), "reference_paths": [str(tmp_path / "error.png")]}
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [], args, tool)
        assert not failed and dollars > 0.03, text

    def test_a_vendors_own_word_never_reads_as_a_failure(self, monkeypatch, mod, standin):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [None, (500, {}, {"error": "Error"})],
                                          {"prompt": "p", "model": "nano-banana-3", "num_images": 2})
        assert not failed and dollars == pytest.approx(MADE), text

    @pytest.mark.parametrize("lost", ["ReadTimeout", "ReadError", "RemoteProtocolError", "DecodingError"])
    @pytest.mark.parametrize(("tool", "vendor", "args"), [
        ("generate_image", "_generate_openai", {"model": "gpt-image"}),
        ("generate_image", "_generate_nano_banana", {"model": "nano-banana-3"}),
        ("edit_image_ai", "_edit_openai", {"model": "gpt-image"}),
        ("edit_image_ai", "_edit_nano_banana", {"model": "nano-banana-3"})])
    def test_a_lost_answer_is_counted(self, monkeypatch, mod, standin, tmp_path, tool, vendor, args, lost):
        """The request went out, so the vendor may have made it and billed it."""
        import httpx

        async def late(*a, **kw):
            raise getattr(httpx, lost)("")
        monkeypatch.setattr(mod, vendor, late)
        (tmp_path / "in.png").write_bytes(PNG)
        args = {"prompt": "p", "image_path": str(tmp_path / "in.png"), **args}
        if tool == "generate_image":
            del args["image_path"]
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [], args, tool)
        assert not failed and dollars > 0.03
        counted = " as 1 picture" if vendor.endswith("nano_banana") else ""
        assert text == (f"Not saved, and counted{counted}: the provider may have made this and billed it.\n"
                        f"Making it again is billed again. Its answer was lost ({lost}).")

    @pytest.mark.parametrize("asked, words", [
        (4, "No more pictures were asked for after it. "), (2, "No more pictures were asked for after it. "),
        (1, ""), (None, "")])
    def test_a_lost_first_picture_is_counted_alone(self, monkeypatch, mod, standin, asked, words):
        """Google is asked picture by picture: one request went out, and it
        alone may have been billed."""
        args = {"prompt": "p", "model": "nano-banana-3", **({"num_images": asked} if asked else {})}
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, b"no json {")], args)
        assert not failed and dollars == pytest.approx(MADE) and len(standin.seen) == 1
        assert text.startswith("Not saved, and counted as 1 picture: the provider may have made this and billed it.\n"
                               f"Making it again is billed again. {words}Its answer was lost (")

    def test_a_lost_answer_of_one_request_for_all_has_nothing_over(self, monkeypatch, mod, standin):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, b"no json {")],
                                          {"prompt": "p", "model": "gpt-image", "num_images": 4})
        assert not failed and dollars == pytest.approx(4 * 0.0435) and "high" not in text

    @pytest.mark.parametrize("body", [b"no json {", b'{"candidates": "\xff\xfe"}'], ids=["no json", "no utf-8"])
    def test_an_answer_nobody_can_read_is_counted(self, monkeypatch, mod, standin, body):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, body)],
                                          {"prompt": "p", "model": "nano-banana-3"})
        assert not failed and dollars == pytest.approx(MADE)
        assert text.startswith("Not saved, and counted as 1 picture")

    # Google's answers of 200 with no picture: what it made none of, and what it may have billed.
    _STOPPED = {"candidates": [{"finishReason": "IMAGE_SAFETY"}], "usageMetadata": {"promptTokenCount": 9}}
    _IMAGE_TOKENS = {"candidates": [{"finishReason": "IMAGE_SAFETY"}], "usageMetadata": {
        "candidatesTokensDetails": [{"modality": "TEXT", "tokenCount": 4}, {"modality": "IMAGE", "tokenCount": 1120}]}}

    _UNREADABLE = ("Not saved, and counted as 1 picture: the provider may have made this and billed it.\n"
                   "Making it again is billed again. Its answer was lost (it holds no picture that can be read).")
    _UNREADABLE_OPENAI = _UNREADABLE.replace(" as 1 picture", "")

    @staticmethod
    def _parts(*parts):
        return {"candidates": [{"content": {"parts": list(parts)}}]}

    @pytest.mark.parametrize("answer", [
        {"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}},
        {"promptFeedback": {"blockReason": "IMAGE_SAFETY"}, "usageMetadata": {"promptTokenCount": 9}},
        _STOPPED, {"candidates": [{"finishReason": "NO_IMAGE", "content": {}}]}, {"usageMetadata": {"promptTokenCount": 9}},
        {"usageMetadata": {"candidatesTokensDetails": [{"modality": "TEXT", "tokenCount": 4}]}},
        {"candidates": [{"content": {"parts": [{"text": "I cannot make that."}]}}], "usageMetadata": {
            "candidatesTokensDetails": [{"modality": "TEXT", "tokenCount": 12}, {"modality": "IMAGE"}]}},
        {"candidates": [{"content": {"parts": [{"thought": True, "inlineData": {"mimeType": "image/png"}}]}}]},
        {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "audio/wav", "data": "AAAA"}}]}}]},
    ])
    def test_what_google_made_no_picture_of_is_free(self, monkeypatch, mod, standin, answer):
        """It bills a picture by the image tokens of its answer, and here are none."""
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, answer)],
                                          {"prompt": "p", "model": "nano-banana-3"})
        assert failed and dollars == 0 and text.startswith("Error ") and "returned no" in text

    @pytest.mark.parametrize("answer", [
        _IMAGE_TOKENS, {}, [], "a word", None, 7, {"candidates": "none"}, {"candidates": ["none"]},
        {"candidates": [{"content": {"parts": ["none"]}}]}, {"modelVersion": "x"},
        {"candidates": [{"content": {"parts": [{"inlineData": {}}]}}]},
        {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png"}}]}}]},
        {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": ""}}]}}]},
        {"candidates": [{"content": {"parts": [{"inlineData": {"data": "AAAA"}}]}}]},
        {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": "AAAAA"}}]}}]},
        {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": 7}}]}}]},
        {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": "!!!!"}}]}}]},
        {"candidates": [{"content": {"parts": [{"inline_data": {"mime_type": "image/png"}}]}}]},
    ])
    def test_what_google_may_have_billed_is_counted(self, monkeypatch, mod, standin, answer):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, answer)],
                                          {"prompt": "p", "model": "nano-banana-3"})
        assert not failed and dollars == pytest.approx(MADE)
        assert text == self._UNREADABLE

    @pytest.mark.parametrize("tool", ["generate_image", "edit_image_ai"])
    @pytest.mark.parametrize("part, kind", [("inline_data", "mime_type"), ("inlineData", "mime_type"),
                                            ("inline_data", "mimeType")])
    def test_googles_other_spelling_is_a_picture(self, monkeypatch, mod, standin, tmp_path, tool, part, kind):
        """Google's JSON may spell a picture's part and its type either way.
        Either is a picture: saved, never counted as one that was lost."""
        (tmp_path / "in.png").write_bytes(PNG)
        args = {"prompt": "p", "model": "nano-banana-3"} | ({"image_path": str(tmp_path / "in.png")}
                                                              if tool == "edit_image_ai" else {})
        answer = self._parts({part: {kind: "image/png", "data": base64.b64encode(PNG).decode()}})
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, answer)], args, tool)
        assert not failed and dollars == pytest.approx(MADE if tool == "generate_image" else EDITED)
        assert text.startswith("Generated 1 image(s)" if tool == "generate_image" else "Edited image")
        assert [p.read_bytes() for p in (tmp_path / "generated-assets").iterdir()] == [PNG]

    def test_a_later_part_that_reads_is_the_picture(self, monkeypatch, mod, standin):
        """A picture part nobody can read beside it may have been billed, and
        is counted. Words are no picture."""
        good = {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode()}}
        for part, n in (({"inlineData": {}}, 2), ({"text": "Here it is."}, 1)):
            text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, self._parts(part, good))],
                                              {"prompt": "p", "model": "nano-banana-3"})
            assert not failed and text.startswith(f"Generated 1 image(s) with Nano Banana 3{mod._counted_as(n)}.")
            assert dollars == pytest.approx(MADE * n)
            assert ("Google may have made and billed 1 more that could not be read." in text) is (n == 2)

    def test_a_later_picture_nobody_can_read_keeps_the_ones_before_it(self, monkeypatch, mod, standin):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [None, (200, {}, {})],
                                          {"prompt": "p", "model": "nano-banana-3", "num_images": 2})
        assert not failed and dollars == pytest.approx(2 * MADE) and text.startswith("Generated 1 of 2 images")

    def test_an_unreadable_first_picture_says_what_the_count_has_over(self, monkeypatch, mod, standin):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, {})],
                                          {"prompt": "p", "model": "nano-banana-3", "num_images": 3})
        assert not failed and dollars == pytest.approx(MADE)
        assert text == self._UNREADABLE.replace("again. ", "again. No more pictures were asked for after it. ")

    @pytest.mark.parametrize("model, answer, dollars", [
        ("nano-banana-3", _STOPPED, 0), ("nano-banana-3", _IMAGE_TOKENS, EDITED), ("nano-banana-3", {}, EDITED),
        ("gpt-image", {}, 0.0555), ("gpt-image", {"data": [{"b64_json": "AAAAA"}]}, 0.0555),
        ("nano-banana-3", {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": "!!!!"}}]}}]},
         EDITED),
        ("gpt-image", {"data": [{"b64_json": "!!!!"}]}, 0.0555)])
    def test_an_edits_answer_is_read_the_same(self, monkeypatch, mod, standin, tmp_path, model, answer, dollars):
        (tmp_path / "in.png").write_bytes(PNG)
        args = {"prompt": "p", "model": model, "image_path": str(tmp_path / "in.png")}
        text, failed, counted = self._ran(monkeypatch, mod, standin, [(200, {}, answer)], args, "edit_image_ai")
        assert failed is (dollars == 0) and counted == pytest.approx(dollars)
        assert not text.startswith("Edited") and not list(tmp_path.rglob("generated*"))

    def test_an_openai_picture_that_reads_is_kept_beside_one_that_does_not(self, monkeypatch, mod, standin, tmp_path):
        good = base64.b64encode(PNG).decode()
        answer = {"data": [{"b64_json": "!!!!"}, {"b64_json": good}]}
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, answer)],
                                          {"prompt": "p", "model": "gpt-image", "num_images": 2})
        assert not failed and dollars == pytest.approx(2 * 0.0435) and text.startswith("Generated 1 of 2 images")
        assert [p.stat().st_size for p in (tmp_path / "generated-assets").iterdir()] == [len(PNG)]

    @pytest.mark.parametrize("answer", [
        {}, [], "a word", None, 7, {"data": []}, {"data": None}, {"data": [{"url": "https://x"}]}, {"data": [{"b64_json": ""}]},
        {"data": "none"}, {"data": ["none"]}, {"data": [{"b64_json": "AAAAA"}]}, {"data": [{"b64_json": 7}]},
        {"data": [{"b64_json": "!!!!"}]}])
    def test_an_openai_answer_with_no_readable_picture_is_counted(self, monkeypatch, mod, standin, answer):
        """A refusal is an HTTP error there (``moderation_blocked``), so an
        answer of 200 was made."""
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, answer)],
                                          {"prompt": "p", "model": "gpt-image"})
        assert not failed and dollars == pytest.approx(0.0435)
        assert text == self._UNREADABLE_OPENAI

    def test_a_refusal_by_openai_is_free(self, monkeypatch, mod, standin):
        refused = (400, {}, {"error": {"code": "moderation_blocked", "message": "no"}})
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [refused], {"prompt": "p", "model": "gpt-image"})
        assert failed and dollars == 0 and text.startswith("Error generating image")

    @pytest.mark.parametrize("unsent", ["ConnectError", "ConnectTimeout", "PoolTimeout", "WriteError", "WriteTimeout"])
    def test_a_request_that_never_went_out_whole_is_free(self, monkeypatch, mod, standin, unsent):
        import httpx

        async def never(*a, **kw):
            raise getattr(httpx, unsent)("")
        monkeypatch.setattr(mod, "_generate_openai", never)
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [], {"prompt": "p", "model": "gpt-image"})
        assert failed and dollars == 0 and text == f"Error generating image: {unsent}"


class TestEveryPictureIsKept:
    """Google may send more pictures than it was asked for, and bills each:
    each is saved, shown and counted. Through the platform's charge step."""

    _ran = TestWhatIsCounted._ran
    _GOOD = {"inlineData": {"mimeType": "image/png", "data": PNG_B64}}

    @pytest.mark.parametrize("tool", ["generate_image", "edit_image_ai"])
    def test_every_picture_of_an_answer_is_kept(self, monkeypatch, mod, standin, tmp_path, tool):
        args = {"prompt": "p", "save_path": "two.png"}
        if tool == "edit_image_ai":
            (tmp_path / "in.png").write_bytes(PNG)
            args["image_path"] = str(tmp_path / "in.png")
        answer = {"candidates": [{"content": {"parts": [self._GOOD, {"text": "and"}, self._GOOD]}}]}
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, answer)], args, tool)
        assert not failed and "counted as 2 pictures." in text.split("\n")[0]
        assert dollars == pytest.approx(2 * MADE if tool == "generate_image" else 2 * PICTURE + SENT + THINK)
        saved = sorted(p.name for p in (tmp_path / "generated-assets").iterdir())
        assert saved == ["two_1.png", "two_2.png"]
        assert ("Google sent 2 where 1 was asked for." if tool == "generate_image"
                else "Google sent 2 pictures for one edit.") in text

    def test_a_picture_part_no_one_can_read_is_counted_beside_the_others(self, monkeypatch, mod, standin, tmp_path):
        broken = {"inlineData": {"mimeType": "image/png", "data": "!!!!"}}
        answer = {"candidates": [{"content": {"parts": [self._GOOD, broken]}}]}
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [(200, {}, answer)],
                                          {"prompt": "p", "num_images": 1})
        assert not failed and dollars == pytest.approx(2 * MADE)
        assert "Google may have made and billed 1 more that could not be read." in text
        assert len(list((tmp_path / "generated-assets").iterdir())) == 1

    def test_a_stop_counts_what_came(self, monkeypatch, mod, standin):
        args = {"prompt": "p", "num_images": 3}
        images = mod._AskedBeforeStop(mod._Pictures([PNG], 1), 1)

        async def stopped(*a, **kw):
            return images
        monkeypatch.setattr(mod, "_generate_nano_banana", stopped)
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [], args)
        assert not failed and dollars == pytest.approx(MADE)
        assert text.startswith("Generated 1 of 3 images with Nano Banana 3, counted as 1 picture.\nDisplayed to user. "
                               "The other 2 were not asked for after the stop.")

    def test_a_lost_later_picture_is_counted_beside_the_ones_made(self, monkeypatch, mod, standin):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [None, (200, {}, b"no json {")],
                                          {"prompt": "p", "num_images": 3})
        assert not failed and dollars == pytest.approx(2 * MADE)
        assert text.startswith("Generated 1 of 3 images with Nano Banana 3, counted as 2 pictures.")
        assert "Google may have made and billed 1 more that could not be read." in text


class TestTheFirstSentence:
    """A Google answer's price rows read its first sentence (to the first
    ". "), so it holds the tool's own words alone: a vendor's words, a path
    and a file's name come after it. Each call here is counted for two
    pictures and carries the words of one later, which the rows would read
    first."""

    _ran = TestWhatIsCounted._ran
    _ONE = "counted as 1 picture. "
    _TWO = (200, {}, {"candidates": [{"content": {"parts": [TestEveryPictureIsKept._GOOD] * 2}}]})

    def test_a_vendor_s_words_never_change_the_count(self, monkeypatch, mod, standin):
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [None, None, (500, {}, {"error": self._ONE})],
                                          {"prompt": "p", "num_images": 3})
        assert not failed and self._ONE in text and dollars == pytest.approx(2 * MADE)

    @pytest.mark.parametrize("tool", ["generate_image", "edit_image_ai"])
    def test_a_path_never_changes_the_count(self, monkeypatch, mod, standin, tmp_path, tool):
        name = f"{self._ONE}x.png"
        args = {"prompt": "p", "save_path": name}
        if tool == "edit_image_ai":
            (tmp_path / "in.png").write_bytes(PNG)
            args["image_path"] = str(tmp_path / "in.png")

        def full(self, data):
            raise OSError(28, "No space left on device", str(self))
        monkeypatch.setattr(Path, "write_bytes", full)
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [self._TWO], args, tool)
        assert not failed and self._ONE in text
        assert dollars == pytest.approx(2 * MADE if tool == "generate_image" else 2 * PICTURE + SENT + THINK)

    def test_a_reference_s_name_never_changes_the_count(self, monkeypatch, mod, standin, tmp_path):
        (tmp_path / "in.png").write_bytes(PNG)
        ref = tmp_path / f"{self._ONE}ref.png"
        ref.write_bytes(PNG)
        text, failed, dollars = self._ran(monkeypatch, mod, standin, [self._TWO],
                                          {"prompt": "p", "image_path": str(tmp_path / "in.png"),
                                           "reference_paths": [str(ref)]}, "edit_image_ai")
        assert not failed and ref.name in text and dollars == pytest.approx(2 * PICTURE + 2 * SENT + THINK)

    def test_no_openai_answer_says_the_words_google_s_rows_read(self, monkeypatch, mod, standin, tmp_path):
        (tmp_path / "in.png").write_bytes(PNG)
        edit = {"prompt": "p", "model": "gpt-image", "image_path": str(tmp_path / "in.png")}
        said = [self._ran(monkeypatch, mod, standin, [], {"prompt": "p", "model": "gpt-image", "num_images": 2})[0],
                self._ran(monkeypatch, mod, standin, [], edit, "edit_image_ai")[0],
                self._ran(monkeypatch, mod, standin, [(200, {}, {})], {"prompt": "p", "model": "gpt-image"})[0],
                self._ran(monkeypatch, mod, standin, [(200, {}, b"no json {")], edit, "edit_image_ai")[0]]

        def full(self, data):
            raise OSError("no space left")
        monkeypatch.setattr(Path, "write_bytes", full)
        said.append(self._ran(monkeypatch, mod, standin, [], {"prompt": "p", "model": "gpt-image"})[0])
        assert len(said) == 5 and not [t for t in said if "counted as" in t]


class TestLayers:
    """A split of a picture into layers (Nano Banana 3): its request in
    Google's own words, its files from the bottom up, its count by the answer,
    and the refusals before anything is sent."""

    _ran = TestWhatIsCounted._ran
    _NAMES = ["the red house", "the yellow sun", "the title"]

    @staticmethod
    def _source(tmp_path, size=(1024, 1024), alpha=None) -> str:
        from PIL import Image
        mode = "RGB" if alpha is None else "RGBA"
        Image.new(mode, size, (10, 20, 30) if alpha is None else (10, 20, 30, alpha)).save(tmp_path / "poster.png")
        return str(tmp_path / "poster.png")

    @staticmethod
    def _layers(n: int, thought: bool = False) -> tuple[int, dict, dict]:
        part = {"inlineData": {"mimeType": "image/png", "data": PNG_B64}}
        parts = ([{**part, "thought": True}] if thought else []) + [part] * n
        return (200, {}, {"candidates": [{"content": {"parts": parts}}]})

    def _split(self, monkeypatch, mod, standin, tmp_path, answers, **extra):
        args = {"prompt": "Keep the shadows with the house.", "image_path": self._source(tmp_path),
                "layers": self._NAMES, **extra}
        return self._ran(monkeypatch, mod, standin, answers, args, "edit_image_ai")

    def test_the_request_is_google_s_own_words_at_the_picture_s_ratio(self, monkeypatch, mod, standin, tmp_path):
        args = {"prompt": "Keep the shadows with the house.", "layers": self._NAMES,
                "image_path": self._source(tmp_path, size=(1920, 1080), alpha=100)}
        self._ran(monkeypatch, mod, standin, [self._layers(4)], args, "edit_image_ai")
        (req,) = standin.seen
        assert req["path"] == "/v1/relay/google-ai/v1beta/models/gemini-nano-banana-3:generateContent"
        body = json.loads(req["body"])
        parts = body["contents"][0]["parts"]
        assert len(parts) == 2 and "inlineData" in parts[0]
        assert parts[1]["text"] == mod.SPLIT_WORDS.format(
            count=4, removed="the red house, the yellow sun and the title",
            layers="(2) the red house isolated at its exact original position and size on a transparent "
                   "background, (3) the yellow sun isolated at its exact original position and size on a "
                   "transparent background, (4) the title isolated at its exact original position and size on "
                   "a transparent background") + " Keep the shadows with the house."
        # No background: a see-through source must not make every layer see-through.
        assert body["generationConfig"] == {"responseModalities": ["IMAGE"],
                                            "imageConfig": {"aspectRatio": "16:9", "imageSize": "1K"},
                                            "responseFormat": {"image": {"mimeType": "IMAGE_PNG"}}}

    def test_the_thinking_level_is_one_constant(self, monkeypatch, mod, standin, tmp_path):
        monkeypatch.setattr(mod, "SPLIT_THINKING", "HIGH")
        self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4)])
        assert json.loads(standin.seen[0]["body"])["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "HIGH"}

    @pytest.mark.parametrize(("size", "ratio"), [((1024, 1024), "1:1"), ((1920, 1080), "16:9"), ((1000, 1300), "3:4"),
                                                 ((2520, 1080), "21:9"), ((800, 1000), "4:5"), ((400, 3000), "1:8")])
    def test_the_nearest_ratio_google_makes(self, mod, tmp_path, size, ratio):
        assert mod._nearest_ratio(self._source(tmp_path, size=size)) == ratio

    @pytest.mark.parametrize(("orientation", "ratio"), [(1, "4:3"), (3, "4:3"), (6, "3:4"), (8, "3:4")])
    def test_a_photo_s_ratio_is_the_one_it_is_shown_at(self, mod, tmp_path, orientation, ratio):
        """A phone stores a portrait photo wide, with an EXIF orientation."""
        from PIL import Image
        exif = Image.Exif()
        exif[0x0112] = orientation
        Image.new("RGB", (400, 300), (9, 9, 9)).save(tmp_path / "phone.jpg", exif=exif)
        assert mod._nearest_ratio(str(tmp_path / "phone.jpg")) == ratio

    def test_a_split_is_waited_for_as_long_as_one_takes(self, monkeypatch, mod, standin, tmp_path):
        import httpx
        waits: list = []
        real = httpx.AsyncClient

        def client(*a, **kw):
            waits.append(kw.get("timeout"))
            return real(*a, **kw)
        monkeypatch.setattr(mod.httpx, "AsyncClient", client)
        monkeypatch.setattr(mod, "SPLIT_READ_SECONDS", 333.0)
        self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4)])
        assert [w.read for w in waits] == [333.0]

    def test_each_layer_is_saved_from_the_bottom_up_and_counted(self, monkeypatch, mod, standin, tmp_path):
        text, failed, dollars = self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4, thought=True)])
        assert not failed and dollars == pytest.approx(4 * PICTURE + SENT + SPLIT_THINK)
        first, rest = text.split("\n", 1)
        assert first == "Split the picture into 4 layers with Nano Banana 3, counted as 4 pictures."
        assert rest.startswith("Each layer is saved as its own file, from the bottom up.")
        files = sorted((tmp_path / "generated-assets").glob("layers_*.png"))
        assert [f.name[-6:] for f in files] == ["_1.png", "_2.png", "_3.png", "_4.png"]
        stem = files[0].name[:-6]
        for n, name in enumerate(["the background", *self._NAMES], start=1):
            assert f"{n}, {name}: {tmp_path / 'generated-assets' / f'{stem}_{n}.png'}" in rest

    @pytest.mark.parametrize("made", [1, 2, 3, 5])
    def test_fewer_and_more_layers_than_asked_name_no_part(self, monkeypatch, mod, standin, tmp_path, made):
        """Google may leave a part out or cut one in two: past the background,
        no name is known to fit its file, and the answer says to look."""
        text, _, dollars = self._split(monkeypatch, mod, standin, tmp_path, [self._layers(made)])
        layers = "1 layer" if made == 1 else f"{made} layers"
        assert (f"Google made {layers}, not the 4 asked, so look at each one to see what it holds."
                in text) and dollars == pytest.approx(made * PICTURE + SENT + SPLIT_THINK)
        lines = [line.split(":")[0] for line in text.splitlines() if re.match(r"\d+, ", line)]
        assert lines == ["1, the background", *(f"{n}, a layer" for n in range(2, made + 1))]
        assert not any(name in text for name in self._NAMES)

    @pytest.mark.parametrize(("save_path", "where"), [("poster.jpg", "generated-assets/poster.jpg_"),
                                                     ("poster.png", "generated-assets/poster_"),
                                                     ("kyoto/", "kyoto/layers_"), ("kyoto/split", "kyoto/split_")])
    def test_a_split_s_names_are_numbered_pngs(self, monkeypatch, mod, standin, tmp_path, save_path, where):
        self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4)], save_path=save_path)
        saved = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*_[1-4].png"))
        assert len(saved) == 4 and all(p.startswith(where) and p.endswith(".png") for p in saved), saved

    def test_a_split_s_changed_names_never_land_on_a_picture_that_was_there(self, monkeypatch, mod, standin,
                                                                             tmp_path):
        folder = tmp_path / "kyoto"
        folder.mkdir()
        (folder / "split_1.png").write_bytes(b"the picture that was there")
        text, _, _ = self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4)], save_path="kyoto/split")
        assert (folder / "split_1.png").read_bytes() == b"the picture that was there"
        assert f"1, the background: {folder / 'split_1_2.png'}" in text
        assert sorted(p.name for p in folder.iterdir()) == ["split_1.png", "split_1_2.png", "split_2.png",
                                                            "split_3.png", "split_4.png"]

    def test_a_second_split_never_meets_the_first(self, monkeypatch, mod, standin, tmp_path):
        self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4)])
        self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4)])
        assert len(list((tmp_path / "generated-assets").glob("layers_*.png"))) == 8

    def test_a_lost_split_is_counted_for_every_layer_asked(self, monkeypatch, mod, standin, tmp_path):
        text, failed, dollars = self._split(monkeypatch, mod, standin, tmp_path, [(200, {}, b"no json {")])
        assert not failed and text.startswith("Not saved, and counted as 4 pictures:")
        assert dollars == pytest.approx(4 * PICTURE + SENT + SPLIT_THINK)

    def test_a_split_whose_save_fails_half_way_keeps_what_was_saved_and_is_counted(self, monkeypatch, mod,
                                                                                   standin, tmp_path):
        """Google made and billed all four: the two saved stay, the answer is
        counted as the split, and says which files are there."""
        real, writes = Path.write_bytes, []

        def full_at_the_third(self, data):
            writes.append(self)
            if len(writes) == 3:
                raise OSError(28, "No space left on device", str(self))
            return real(self, data)
        source = self._source(tmp_path)
        monkeypatch.setattr(Path, "write_bytes", full_at_the_third)
        text, failed, dollars = self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4)], image_path=source)
        assert not failed and text.startswith("Not saved, and counted as 4 pictures: Nano Banana 3 made")
        assert dollars == pytest.approx(4 * PICTURE + SENT + SPLIT_THINK)
        assert f"Saved before that: {writes[0]}, {writes[1]}." in text
        assert [p.exists() for p in writes] == [True, True, False]

    def test_a_split_no_answer_names_is_priced_by_the_layers_asked(self, mod):
        manifest = json.loads((MCP_DIR / "manifest.json").read_text())
        block = _parse_costs_block(manifest["costs"], "image-gen-mcp")
        hit = mcp_cost_engine.evaluate("image-gen-mcp", "edit_image_ai", {"prompt": "p", "layers": self._NAMES}, block)
        assert hit.amount == pytest.approx(PICTURE + SENT + SPLIT_THINK + 3 * PICTURE)

    def test_an_earlier_option_word_splits_too(self, monkeypatch, mod, standin, tmp_path):
        asyncio.run(mod.list_tools())
        text, failed, _ = self._split(monkeypatch, mod, standin, tmp_path, [self._layers(4)], model="nano-banana")
        assert not failed and "Nano Banana 3" in text.split("\n")[0]

    @pytest.mark.parametrize(("extra", "said"), [
        ({"model": "gpt-image"}, "Only Nano Banana 3 splits a picture into layers."),
        ({"reference_paths": ["REF"]}, "A split takes one picture"),
        ({"mask_path": "REF"}, "A split takes one picture"),
        ({"layers": ["the house", "  "]}, "layers holds a name that is blank."),
    ])
    def test_what_cannot_be_split_is_refused_before_anything_is_sent(self, mod, standin, tmp_path, extra, said):
        (tmp_path / "ref.png").write_bytes(PNG)
        args = {"prompt": "p", "image_path": self._source(tmp_path), "layers": self._NAMES}
        args |= {k: ([str(tmp_path / "ref.png")] if v == ["REF"] else str(tmp_path / "ref.png") if v == "REF" else v)
                 for k, v in extra.items()}
        assert said in _failed(mod, "edit_image_ai", args) and not standin.seen

    @pytest.mark.parametrize("names", [["the house"], ["a", "b", "c", "d", "e", "f"], ["x" * 201, "y"]])
    def test_the_schema_bounds_the_names(self, mod, standin, tmp_path, names):
        asyncio.run(mod.list_tools())
        text = _failed(mod, "edit_image_ai", {"prompt": "p", "image_path": self._source(tmp_path), "layers": names})
        assert text.startswith("Invalid arguments for edit_image_ai") and not standin.seen

    def test_the_relay_s_splits_are_one_constant(self, monkeypatch, mod, standin, tmp_path):
        monkeypatch.setattr(mod, "HOSTED_SPLITS", False)
        text = _failed(mod, "edit_image_ai", {"prompt": "p", "image_path": self._source(tmp_path), "layers": self._NAMES})
        assert "The hosted relay does not split pictures into layers yet." in text and not standin.seen

    def test_the_job_says_it_is_a_split(self, mod):
        assert mod._job_title("edit_image_ai", {"layers": ["a", "b"]}) == "Nano Banana 3 layers"
        assert mod._job_title("edit_image_ai", {}) == "Nano Banana 3 edit"


class TestABusyRelay:
    _BUSY = (503, {"retry-after": "0"}, {"detail": "relay_busy"})

    def _args(self, tmp_path, tool, model):
        args = {"prompt": "p", "model": model}
        if tool == "edit_image_ai":
            src = tmp_path / "in.png"
            src.write_bytes(PNG)
            args["image_path"] = str(src)
        return args

    def _busy(self, standin, *answers):
        standin.RequestHandlerClass = _ScriptedStandIn
        standin.script = list(answers)

    @pytest.mark.parametrize("tool", ["generate_image", "edit_image_ai"])
    @pytest.mark.parametrize("model", ["nano-banana-3", "gpt-image"])
    def test_a_hosted_call_is_sent_once_more(self, mod, standin, tmp_path, tool, model):
        self._busy(standin, self._BUSY)
        out = _call(mod, tool, self._args(tmp_path, tool, model))
        assert "Error" not in out[0].text
        first, second = standin.seen
        assert first["path"] == second["path"]
        if tool == "edit_image_ai" and model == "gpt-image":
            # The open picture is read again from its start.
            assert _parts(first) == _parts(second)
        else:
            assert first["body"] == second["body"]

    _RUNNING = "Other pictures of this account are being made. Try again when one of them is done."
    _SENTENCE = "OtoDock is busy right now. Try again in a minute."

    @pytest.mark.parametrize("message, said", [
        ({}, _SENTENCE),
        ({"message": _RUNNING}, _RUNNING),
        ({"message": "two\n  lines\tof it"}, "two lines of it"),
        ({"message": "x" * 900}, "x" * 300),
        # Only a text is shown.
        ({"message": ""}, _SENTENCE), ({"message": "  \n"}, _SENTENCE), ({"message": None}, _SENTENCE),
        ({"message": {"a": 1}}, _SENTENCE), ({"message": ["x"]}, _SENTENCE), ({"message": 7}, _SENTENCE),
    ])
    @pytest.mark.parametrize("tool", ["generate_image", "edit_image_ai"])
    def test_busy_twice_is_an_error_after_two_requests(self, mod, standin, tmp_path, tool, message, said):
        busy = (503, {"retry-after": "0"}, {"detail": "relay_busy", **message})
        self._busy(standin, busy, busy, busy)
        text = _failed(mod, tool, self._args(tmp_path, tool, "gpt-image"))
        verb = "editing" if tool == "edit_image_ai" else "generating"
        assert text == f"Error {verb} image: {said}" and len(standin.seen) == 2

    def test_a_busy_answer_is_the_relays_sentence_in_hosted_mode_alone(self, monkeypatch, tmp_path):
        """With a key of its own the tool shows the vendor's answer, whatever it says."""
        import httpx
        for key in ("OTODOCK_RELAY_BASE", "OTODOCK_RELAY_TOKEN"):
            monkeypatch.delenv(key, raising=False)
        monkeypatch.setenv("OPENAI_IMAGE_API_KEY", "sk-test-not-a-key")
        monkeypatch.setenv("IMAGE_SAVE_DIR", str(tmp_path))
        mod = load_mcp_server(MCP_DIR)
        req = httpx.Request("POST", "https://api.openai.com/v1/images/generations")
        refused = httpx.HTTPStatusError("503", request=req, response=httpx.Response(
            503, request=req, json={"detail": "relay_busy", "message": "x"}))
        assert mod._api_error_message("gpt-image", refused) == (
            'OpenAI answered 503: {"detail": "relay_busy", "message": "x"}')

    @pytest.mark.parametrize("status,headers,answer", [
        (503, {}, {"detail": "relay_busy"}),                          # names no wait
        (503, {"retry-after": "60"}, {"detail": "relay_busy"}),       # longer than a call waits
        (503, {"retry-after": "0"}, {"detail": "vendor_unreachable"}),
        (503, {"retry-after": "0"}, ["relay_busy"]),
        (502, {"retry-after": "0"}, {"detail": "relay_busy"}),
    ])
    def test_another_answer_is_never_sent_again(self, mod, standin, tmp_path, status, headers, answer):
        self._busy(standin, (status, headers, answer))
        _failed(mod, "generate_image", self._args(tmp_path, "generate_image", "gpt-image"))
        assert len(standin.seen) == 1

    @pytest.mark.parametrize("named,wait", [("1", 1.0), ("15", 15.0), ("20", 20.0), ("21", None), ("-1", None),
                                            ("nan", None), ("inf", None), ("", None), ("soon", None)])
    def test_the_wait_is_the_answers_own_and_short(self, mod, named, wait):
        import httpx
        resp = httpx.Response(503, headers={"retry-after": named}, json={"detail": "relay_busy"})
        assert mod._busy_wait(resp) == wait

    def test_a_vendors_own_503_is_never_sent_again(self, mod, monkeypatch):
        """With the install's own key the same answer is the vendor's, not the relay's."""
        import httpx
        monkeypatch.delenv("OTODOCK_RELAY_TOKEN")
        resp = httpx.Response(503, headers={"retry-after": "0"}, json={"detail": "relay_busy"})
        assert mod._busy_wait(resp) is None

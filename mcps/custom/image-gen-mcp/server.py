"""Image Generation MCP Server — AI image generation and editing via Nano Banana 3
and GPT Image 2.6, an edit taking reference pictures beside its image.

Stdio transport. Generates images from text prompts, saves full-res to disk,
pushes resized preview inline to dashboard. The manifest's `costs` block
declares the cost, and the proxy evaluates it when the tool's result arrives.
The server reports none.
"""

import asyncio
import base64
import contextlib
import contextvars
import io
import json
import logging
import math
import os
from pathlib import Path

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

import _path_guard
from _tool_args import ToolArgs, _fold
from _tool_job import HANDED_ON, ToolJob, close_all

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

PROXY_URL = os.environ.get("PROXY_URL", "")
PROXY_API_KEY = os.environ.get("PROXY_API_KEY", "")
SESSION_ID = os.environ.get("OTO_SESSION_ID", "")
GOOGLE_AI_API_KEY = os.environ.get("GOOGLE_AI_API_KEY", "")
OPENAI_IMAGE_API_KEY = os.environ.get("OPENAI_IMAGE_API_KEY", "")
IMAGE_SAVE_DIR = os.environ.get("IMAGE_SAVE_DIR", "")

MAX_PREVIEW_DIM = 1568  # Max dimension for inline preview (matches display-mcp)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("image-gen")

# Image generation is slow — allow a long read timeout.
HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=180.0, write=30.0, pool=10.0)

# Vendor REST bases (BYO mode). Hosted mode routes to {OTODOCK_RELAY_BASE}/{vendor}.
_VENDOR_BASE = {
    "google-ai": "https://generativelanguage.googleapis.com",
    "openai-image": "https://api.openai.com",
}


def _hosted() -> bool:
    """Hosted (OtoDock relay) mode: the framework injected the relay base + a
    per-user token instead of vendor keys. Read fresh for test-friendliness."""
    return bool(
        os.environ.get("OTODOCK_RELAY_BASE") and os.environ.get("OTODOCK_RELAY_TOKEN")
    )


def _relay_error() -> str:
    """When the platform routes this MCP through the relay but the relay isn't
    available, the framework injects OTODOCK_RELAY_ERROR instead of keys/token —
    surface it verbatim so the user sees a clear message."""
    return os.environ.get("OTODOCK_RELAY_ERROR", "")


def _vendor_available(byo_key: str) -> bool:
    """A provider is callable if we're hosted (the relay supplies the key) or a
    BYO key is configured for it."""
    return _hosted() or bool(byo_key)


def _vendor_request_args(vendor: str, path: str) -> tuple[str, dict]:
    """Build (url, headers) for a POST to ``vendor`` + ``path``.

    Hosted: route through the OtoDock relay — ``{OTODOCK_RELAY_BASE}/{vendor}{path}``
    with a per-user Bearer token; the relay injects the real vendor key, meters the
    call, and proxies. BYO: hit the vendor directly with the configured key, each in
    a header of its own (Gemini ``x-goog-api-key``, OpenAI ``Authorization: Bearer``),
    never in the address: where the credential exit carries the key, the tool holds a
    placeholder the exit fills in that header alone. The hosted branch is identical for every
    vendor — only the BYO auth differs. ``OTODOCK_RELAY_BASE`` already includes the
    manifest ``relay_path`` (``/v1/relay``)."""
    headers: dict = {}
    if _hosted():
        base = os.environ["OTODOCK_RELAY_BASE"].rstrip("/")
        headers["Authorization"] = f"Bearer {os.environ['OTODOCK_RELAY_TOKEN']}"
        return f"{base}/{vendor}{path}", headers
    base = _VENDOR_BASE[vendor]
    if vendor == "google-ai":
        headers["x-goog-api-key"] = GOOGLE_AI_API_KEY
    elif vendor == "openai-image":
        headers["Authorization"] = f"Bearer {OPENAI_IMAGE_API_KEY}"
    return f"{base}{path}", headers


# The tool's default option, and the one a hosted install always offers: the
# answer names it when the relay refuses another one.
DEFAULT_MODEL = "nano-banana-3"
_RELAY_DEFAULT = DEFAULT_MODEL

# Option words an agent may still hold from an earlier version (a task's
# prompt, an app's button, its memory), and the option that runs them today.
MODEL_SUCCESSORS = {"nano-banana": "nano-banana-3", "nano-banana-pro": "nano-banana-3",
                    "nano-banana-2.1": "nano-banana-3"}


def _current_model(arguments: dict) -> dict:
    """``arguments`` with a model word of an earlier version as the option that
    runs it today, compared as the enum check compares (``_fold``). Every call
    passes here before its check, so no stored word is refused."""
    model = arguments.get("model")
    if isinstance(model, str):
        for old, new in MODEL_SUCCESSORS.items():
            if _fold(model) == _fold(old):
                logger.info("The model %s runs as %s.", old, new)
                return {**arguments, "model": new}
    return arguments

# A refusal before anything was charged or sent (``relay_busy``). The relay's own
# words come first when it has some: the account's other pictures still run.
_BUSY = "OtoDock is busy right now. Try again in a minute."
_WORDS_SHOWN = 300


def _busy_sentence(body: dict) -> str:
    """The relay's own ``message`` when it is a text, as one line and no longer
    than _WORDS_SHOWN, else the busy sentence."""
    said = body.get("message")
    return (" ".join(said.split())[:_WORDS_SHOWN] if isinstance(said, str) else "") or _BUSY


# What a refusal the relay marks ``"reason": "switched_off"`` says, by its code:
# OtoDock switched the model or the picture service off for a while.
_PAUSED = {
    "model_not_allowed": "The hosted relay has paused this picture model for a while. Try again later.",
    "vendor_disabled": "The hosted relay has paused this picture service for a while. Try again later.",
}


def _api_error_message(model: str, e: httpx.HTTPStatusError) -> str:
    """A refusal with the answer's own words beside its status, a vendor's
    reason included. The relay's refusal of a model it does not offer yet
    (``{"detail": "model_not_allowed"}``) is one sentence naming the
    option that works. A model or a picture service it paused
    (``"reason": "switched_off"`` beside ``model_not_allowed`` or
    ``vendor_disabled``) is one sentence that says it comes back, and names
    no model. Any other refusal of the relay, its code in ``detail`` and a
    ``message`` in words beside it (the picture that took too long, the
    account's pictures paused), is that sentence. A body with no code (a
    gateway's) keeps the status and its own words. The proxy's
    ``relay_client.relay_refusal_message`` reads the same codes for a chat and
    shows no ``message``: this process cannot import it, so both own the codes."""
    status = e.response.status_code
    try:
        body = e.response.json()
        detail = json.dumps(body)[:300]
    except ValueError:
        body, detail = None, e.response.text[:300]
    code = body.get("detail") if isinstance(body, dict) else None
    if _hosted() and isinstance(code, str) and code in _PAUSED and body.get("reason") == "switched_off":
        return _PAUSED[code]
    if _hosted() and code == "relay_busy":
        return _busy_sentence(body)
    if _hosted() and code == "model_not_allowed":
        name = _GEMINI_MODELS[model][1] if _is_google(model) else "GPT Image 2.6" if model == "gpt-image" else model
        default = f"the model {_RELAY_DEFAULT} ({_GEMINI_MODELS[_RELAY_DEFAULT][1]})"
        if model == _RELAY_DEFAULT:
            return f"The hosted relay does not offer {name} to this install."
        return f"The hosted relay does not offer {name} yet. Use {default} instead."
    said = body.get("message") if _hosted() and isinstance(code, str) and code.strip() else None
    if isinstance(said, str) and said.strip():
        return " ".join(said.split())[:_WORDS_SHOWN]
    if _hosted():
        who, key = "The OtoDock relay", ""
    elif model == "gpt-image":
        who, key = "OpenAI", "OPENAI_IMAGE_API_KEY"
    else:
        who, key = "Google AI", "GOOGLE_AI_API_KEY"
    if status in (401, 403) and key:
        return (f"{who} rejected the request ({status}). Check {key} in the image-gen-mcp "
                f"admin page, and that the account behind it has access. Detail: {detail}")
    return f"{who} answered {status}: {detail}"


def _failure(model: str, e: Exception) -> str:
    """Why a vendor call failed, as its sentence (a timeout has no words of its own)."""
    if isinstance(e, httpx.HTTPStatusError):
        return _api_error_message(model, e)
    return str(e) or type(e).__name__


_ERROR = "Error"


def _error(text: str) -> CallToolResult:
    """A refusal or a failure: an error result, so no cost row charges it."""
    if not text.startswith(_ERROR):
        text = f"Error: {text}"
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


def _answer(first: str, rest: str) -> list[TextContent]:
    """A plain answer. Its first line holds the tool's own words alone: a price
    row may read it, so a file's name or a vendor's words never stand there."""
    return [TextContent(type="text", text=f"{first}\n{rest}")]


def _unavailable_msg(provider_label: str, key_name: str) -> str:
    err = _relay_error()
    if err:
        return f"Error: {err}"
    return (
        f"Error: {provider_label} not configured. Ask an admin to set {key_name} "
        f"in the image-gen-mcp admin page."
    )


class _Unreadable(ValueError):
    """An answer of 200 in which nobody can read a picture the vendor may have
    made and billed, and how many such pictures it holds (``count``). The log
    has what it was read by (its cause)."""

    def __init__(self, count: int = 1) -> None:
        super().__init__()
        self.count = count

    def __str__(self) -> str:
        return "it holds no picture that can be read"


class _Pictures(list):
    """The pictures of a Google call, and how many it is counted for
    (``counted``): each picture part the vendor sent, read or not, and a
    request whose answer was lost after it went out."""

    def __init__(self, images=(), counted: int = 0) -> None:
        super().__init__(images)
        self.counted = counted


def _gemini_pictures(data: dict) -> _Pictures:
    """Every picture of a Gemini generateContent answer (REST JSON uses
    camelCase ``inlineData``; tolerate snake_case too), counted with the
    picture parts nobody can read: Google may send more pictures than it was
    asked for, and bills each. A part marked ``thought`` is a draft a thinking
    model made on the way, never a picture of the answer.

    Empty: Google made no picture (a blocked prompt, a stopped answer, words
    alone). It bills a picture by the image tokens its answer names
    (https://aistudio.google.com/docs/pricing), so an answer that names some,
    whose every picture part nobody can read, or that says nothing at all, its
    usage either, is ``_Unreadable``. An empty list is left out of its JSON."""
    pictures: list[bytes] = []
    unread = 0
    try:
        said_nothing = not {"candidates", "promptFeedback", "usageMetadata"} & data.keys()
        for cand in data.get("candidates") or []:
            for part in ((cand.get("content") or {}).get("parts") or []):
                inline = part.get("inlineData", part.get("inline_data"))
                if part.get("thought") is True or inline is None:
                    continue
                mime = inline.get("mimeType") or inline.get("mime_type") or ""
                if mime and not mime.startswith("image/"):
                    continue
                picture = _decoded(inline.get("data")) if mime else b""
                if picture:
                    pictures.append(picture)
                else:
                    unread += 1
        used = (data.get("usageMetadata") or {}).get("candidatesTokensDetails") or []
        billed = any(u.get("modality") == "IMAGE" and u.get("tokenCount") for u in used)
    except (AttributeError, TypeError, ValueError) as e:
        raise _Unreadable from e
    if not pictures and (unread or said_nothing or billed):
        raise _Unreadable(max(unread, 1))
    return _Pictures(pictures, len(pictures) + unread)


def _decoded(data: object) -> bytes:
    """A picture part's bytes, or none when its text holds none that read."""
    try:
        return base64.b64decode(data) if isinstance(data, str) and data else b""
    except ValueError:
        return b""


def _pictures(n: int) -> str:
    return "1 picture" if n == 1 else f"{n} pictures"


def _openai_images(data: dict) -> list[bytes]:
    """The pictures of an OpenAI answer, each one that reads. OpenAI refuses
    with an HTTP error (``moderation_blocked``), so an answer of 200 was made:
    with nothing readable in it, it is ``_Unreadable``."""
    try:
        images = [picture for item in data.get("data") or [] if item.get("b64_json")
                  if (picture := base64.b64decode(item["b64_json"]))]
    except (AttributeError, TypeError, ValueError) as e:
        raise _Unreadable from e
    if not images:
        raise _Unreadable
    return images


OPENAI_SIZE_MAP = {
    "1:1": "1024x1024",
    "16:9": "1536x1024",
    "9:16": "1024x1536",
    "4:3": "1536x1024",
    "3:4": "1024x1536",
    "3:2": "1536x1024",
    "2:3": "1024x1536",
    "21:9": "1536x1024",
}

# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

server = Server("image-gen")
TOOL_ARGS = ToolArgs()


@server.list_tools()
async def list_tools() -> list[Tool]:
    tools = [
        Tool(
            name="generate_image",
            description=(
                "Generate an AI image from a text description. "
                "The image is saved to disk and displayed to the user in the chat.\n\n"
                "Default model: Nano Banana 3 (Google), for most pictures: photorealism, "
                "product shots, scenes, variations.\n"
                "Use model='gpt-image' (GPT Image 2.6) for text in pictures, creative work "
                "and the most detailed results. Its standard quality runs Flare, made for fast "
                "iteration; high runs Sunburst, made for detailed work.\n\n"
                "By default the image is saved under the workspace's `generated-assets/` "
                "subfolder with an auto-generated filename. Pass `save_path` (relative or "
                "absolute under the workspace) to save into a specific subfolder."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Detailed text description of the image to generate.",
                    },
                    "model": {
                        "type": "string",
                        "enum": [DEFAULT_MODEL, "gpt-image"],
                        "default": DEFAULT_MODEL,
                        "description": f"{DEFAULT_MODEL} (default) or gpt-image (text in pictures, creative work).",
                    },
                    "aspect_ratio": {
                        "type": "string",
                        "enum": ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9"],
                        "default": "1:1",
                        "description": "Aspect ratio. 16:9 for presentations, 9:16 for stories, 1:1 for avatars.",
                    },
                    "quality": {
                        "type": "string",
                        "enum": ["standard", "high"],
                        "default": "standard",
                        "description": ("GPT Image only: high is more detailed and costs more. "
                                        "Nano Banana 3 ignores it."),
                    },
                    "style": {
                        "type": "string",
                        "description": "Optional style (e.g., 'watercolor', 'photorealistic', 'flat illustration').",
                    },
                    "save_path": {
                        "type": "string",
                        "description": (
                            "Optional save location. Default: workspace's "
                            "`generated-assets/` subfolder with an auto-generated filename. "
                            "Pass a relative path (e.g. `\"projects/2026/icon.png\"`) "
                            "to save into a specific subfolder under the workspace — "
                            "the subfolder is created if missing. Absolute sandbox-style "
                            "paths under the workspace also work (e.g. "
                            "`\"/users/{u}/workspace/portraits/sarah.png\"`). Paths "
                            "outside the workspace are re-anchored to "
                            "`generated-assets/<basename>` for safety."
                        ),
                    },
                    "num_images": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 4,
                        "default": 1,
                        "description": "Number of images to generate (1-4).",
                    },
                },
                "required": ["prompt"],
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
        Tool(
            name="edit_image_ai",
            description=(
                "Edit an existing image using AI. Provide the image and edit instructions. "
                "The edited image is saved and displayed to the user.\n\n"
                "`reference_paths` sends more pictures with it, in order after the image: "
                "a person's face for a character sheet, a place, an object, a style. Say in "
                "the prompt which picture is which ('the first picture', 'the second "
                "picture'). Nano Banana 3 takes 14 pictures in all, GPT Image 16. "
                "Nano Banana 3 returns about one megapixel, whatever the size of the picture sent.\n\n"
                "`layers` splits the picture into layers instead of editing it, on Nano Banana 3: the "
                "background at the bottom, then one see-through layer for each part named, back to front."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "image_path": {
                        "type": "string",
                        "description": "Absolute path to the source image.",
                    },
                    "prompt": {
                        "type": "string",
                        "description": "Edit instruction (e.g., 'make the background a beach sunset').",
                    },
                    "model": {
                        "type": "string",
                        "enum": [DEFAULT_MODEL, "gpt-image"],
                        "default": DEFAULT_MODEL,
                        "description": f"{DEFAULT_MODEL} (default) or gpt-image.",
                    },
                    "quality": {
                        "type": "string",
                        "enum": ["standard", "high"],
                        "default": "standard",
                        "description": (
                            "GPT Image only: 'high' for sharper, more detailed edits "
                            "(higher cost); 'standard' (medium) is the default. "
                            "GPT Image edits run on GPT Image 2.6 Sunburst."
                        ),
                    },
                    "mask_path": {
                        "type": "string",
                        "description": "Optional mask image (white=edit, black=keep). GPT Image only.",
                    },
                    "reference_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "More pictures (PNG, JPEG or WebP) the edit uses, after the image.",
                    },
                    "layers": {
                        "type": "array",
                        "items": {"type": "string", "minLength": 1, "maxLength": 200},
                        "minItems": 2,
                        "maxItems": 5,
                        "description": (
                            "Split the picture into layers instead of editing it, on Nano Banana 3. Name each "
                            "part that gets a layer of its own, from back to front, 2 to 5 of them. The "
                            "background is the bottom layer. Each layer is billed as a picture, about $0.034, "
                            "and the split's thinking about $0.015, so a split into four layers costs about "
                            "$0.15."
                        ),
                    },
                    "save_path": {
                        "type": "string",
                        "description": (
                            "Optional save location. Default: workspace's "
                            "`generated-assets/` subfolder. Same conventions as "
                            "`generate_image.save_path` — relative paths join under "
                            "the workspace; absolute sandbox paths under the workspace "
                            "are kept; out-of-workspace paths are re-anchored to "
                            "`generated-assets/<basename>`."
                        ),
                    },
                },
                "required": ["image_path", "prompt"],
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
    ]
    return TOOL_ARGS.listed(tools)


@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict) -> list[TextContent] | CallToolResult:
    if isinstance(arguments, dict):
        arguments = _current_model(arguments)
    arguments, refusal = TOOL_ARGS.check(name, arguments)
    if refusal is not None:
        return refusal
    handler = {"generate_image": _handle_generate, "edit_image_ai": _handle_edit}.get(name)
    if handler is not None:
        return await _as_job(name, arguments, handler)
    return _error(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# The call as a job
# ---------------------------------------------------------------------------

# How long a picture's call is waited for: the manifest's tool_timeout_sec.
DECLARED_SECONDS = 600.0
# The call's job, for the vendor requests its work sends.
_call_job: contextvars.ContextVar[ToolJob | None] = contextvars.ContextVar("image_gen_call_job", default=None)


def _job_title(name: str, args: dict) -> str:
    """What the chat's badge and line call the job."""
    label = _model_label(args.get("model", DEFAULT_MODEL), _openai_model(args.get("quality", "standard")))
    if name == "edit_image_ai":
        return f"{label} layers" if args.get("layers") else f"{label} edit"
    return f"{label} picture"


async def _as_job(name: str, args: dict, handler) -> list[TextContent] | CallToolResult:
    """A paid call as a job where a chat can take its result: a picture
    answers inside its call, and a call that is stopped while its vendor
    makes the picture is settled by the shared job helper's rule (the
    picture still made is saved and counted)."""
    job = await ToolJob.open(mcp="image-gen-mcp", tool=name, arguments=args,
                             title=_job_title(name, args), declared_s=DECLARED_SECONDS)

    async def work():
        _call_job.set(job if job.id else None)
        return await handler(args)
    vendor = "Google" if _is_google(args.get("model", DEFAULT_MODEL)) else "OpenAI"
    handed_on = _answer(HANDED_ON, f"The picture is being made at {vendor}. It comes to this chat when it is "
                                   "ready, so do not ask for it again.")
    return await job.run(work(), handed_on=handed_on, noun="picture")


# ---------------------------------------------------------------------------
# Proxy hooks
# ---------------------------------------------------------------------------

async def _hook_post(endpoint: str, payload: dict, *, read_timeout: float = 30.0,
                     attempts: int = 1) -> bool:
    """POST to proxy hook endpoint. Returns True on success, False on every-attempt
    failure (also logs each failure loudly). Non-raising — callers must check the
    bool to react to failures (e.g. clear a stuck UI placeholder).
    """
    if not PROXY_URL or not SESSION_ID:
        return False
    last_err: Exception | None = None
    for i in range(max(1, attempts)):
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5, read=read_timeout, write=read_timeout, pool=5),
            ) as client:
                resp = await client.post(
                    f"{PROXY_URL}{endpoint}",
                    json={"session_id": SESSION_ID, **payload},
                    headers={"Authorization": f"Bearer {PROXY_API_KEY}", "Content-Type": "application/json"},
                )
                resp.raise_for_status()
                return True
        except httpx.HTTPError as e:
            last_err = e
            logger.warning(
                "Hook %s attempt %d/%d failed: %s",
                endpoint, i + 1, attempts, e,
            )
    logger.error("Hook %s gave up after %d attempt(s): %s", endpoint, attempts, last_err)
    return False


async def _push_generating(prompt: str, model: str) -> bool:
    return await _hook_post("/v1/hooks/image-generating", {
        "prompt_preview": prompt[:100],
        "model": model,
    })


async def _push_image_preview(image_bytes: bytes, mime: str, caption: str) -> bool:
    """Push resized preview inline to dashboard. Returns False if the preview
    couldn't be encoded OR the POST failed after retries — caller MUST clear
    the `image_generating` placeholder in that case (otherwise it sticks
    forever and gets persisted to chat history).
    """
    from PIL import Image
    try:
        img = Image.open(io.BytesIO(image_bytes))
        if max(img.size) > MAX_PREVIEW_DIM:
            img.thumbnail((MAX_PREVIEW_DIM, MAX_PREVIEW_DIM), Image.LANCZOS)
        img = _flattened(img)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=85)
        b64 = base64.b64encode(buf.getvalue()).decode()
    except Exception as e:
        logger.exception("Preview encode failed: %s", e)
        return False
    # Larger payloads (base64-encoded JPEGs at 1568px) can take longer than the
    # default 30s if the proxy is busy; retry once on failure before giving up.
    # Posts a 1-item gallery — the unified /v1/hooks/images endpoint renders
    # single images identically to the old /v1/hooks/image flow.
    return await _hook_post(
        "/v1/hooks/images",
        {"images": [{
            "image_data": b64,
            "mime_type": "image/jpeg",
            "caption": caption,
        }]},
        read_timeout=120.0,
        attempts=2,
    )


async def _push_file_download(file_path: str, filename: str):
    """Push a file download link to the dashboard."""
    await _hook_post("/v1/hooks/file", {
        "path": file_path,
        "filename": filename,
        "description": "Generated image (full resolution)",
    })


async def _push_failed():
    await _hook_post("/v1/hooks/image-gen-failed", {})


# ---------------------------------------------------------------------------
# Image saving
# ---------------------------------------------------------------------------

def _get_save_paths(save_path: str | None, count: int) -> list[str]:
    """Where the pictures of one call are saved (``_path_guard.save_paths``):
    a folder gets a name of its own for each, a file's name is numbered. A
    name in a format the tool does not write (``x.gif``, or none) ends in
    ``.png`` (``_png_name``), so the name says what the file holds."""
    paths = _path_guard.save_paths(IMAGE_SAVE_DIR, save_path, count, ext="png", prefix="generated",
                                   root_name="IMAGE_SAVE_DIR")
    return [p if os.path.splitext(p)[1].lower() in _WRITTEN else _png_name(p) for p in paths]


def _png_name(path: str) -> str:
    """``path`` with ``.png`` after it, its own ending kept inside the name
    (``logo.gif.png``), in a name no file holds: the tool changed the name, so
    it never lands on a picture the call did not name. A name with no ending
    has none to keep, so one that is taken takes the next free number."""
    name, n = f"{path}.png", 1
    while os.path.exists(name):
        n += 1
        name = f"{path}_{n}.png"
    return name


def _save_refusal() -> str | None:
    """Asked before any paid call (``_path_guard.save_refusal``)."""
    return _path_guard.save_refusal(IMAGE_SAVE_DIR)


def _flattened(img):
    """The picture as RGB, its see-through pixels on white: a JPEG holds none."""
    from PIL import Image
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        return bg
    return img if img.mode == "RGB" else img.convert("RGB")


# The format a saved picture's name says, by its suffix. Any other name is a PNG.
_SAVED_FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
_WRITTEN = {".png", *_SAVED_FORMATS}
# The pairs (format sent, format saved) the log has named once.
_said_converted: set[tuple[str, str]] = set()


def _in_format(img_bytes: bytes, path: str) -> bytes:
    """The picture in the format its file's name says: the bytes as they came
    when they are in it already, else converted. A picture nobody can read
    raises, and its call answers that it was not saved."""
    from PIL import Image
    wanted = _SAVED_FORMATS.get(os.path.splitext(path)[1].lower(), "PNG")
    with Image.open(io.BytesIO(img_bytes)) as img:
        if img.format == wanted:
            return img_bytes
        if (img.format, wanted) not in _said_converted:
            _said_converted.add((img.format, wanted))
            logger.info("A %s picture is saved as %s, as its name says.", img.format, wanted)
        if wanted == "JPEG":
            out = _flattened(img)
        elif img.mode in ("RGB", "RGBA"):
            out = img
        else:
            out = img.convert("RGBA" if "A" in img.getbands() or "transparency" in img.info else "RGB")
        buf = io.BytesIO()
        out.save(buf, format=wanted)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Provider: Nano Banana 3 (Google AI)
# ---------------------------------------------------------------------------

# The tool's Google options: Google's model and the name a person reads.
_GEMINI_MODELS = {
    "nano-banana-3": ("gemini-nano-banana-3", "Nano Banana 3"),
}


def _is_google(model: str) -> bool:
    return model in _GEMINI_MODELS


# What every Google call asks: a picture of the size its price row counts, as a
# PNG, which keeps see-through pixels. None leaves the field out of the request.
# No call asks ``background``: Google refused a see-through layer sent with it,
# counted as 131,209 input tokens (a measured call).
GOOGLE_IMAGE_SIZE: str | None = "1K"
GOOGLE_IMAGE_FORMAT: str | None = "IMAGE_PNG"


def _google_config(image_config: dict) -> dict:
    """The ``generationConfig`` of a Google call: a picture alone, with
    ``image_config``, the size and the format every call asks."""
    image_config = dict(image_config)
    if GOOGLE_IMAGE_SIZE:
        image_config["imageSize"] = GOOGLE_IMAGE_SIZE
    config: dict = {"responseModalities": ["IMAGE"], "imageConfig": image_config}
    if GOOGLE_IMAGE_FORMAT:
        config["responseFormat"] = {"image": {"mimeType": GOOGLE_IMAGE_FORMAT}}
    return config


# A split of a picture into layers, on generateContent. Google's page shows it on
# its Interactions API: measured here, four splits at 1K came back in 19 to 24 s,
# the background first and opaque, each layer after it in the order named. Each
# fact below is one constant.
# The words that ask it: Google's own frame, the names filled in (``_split_words``).
SPLIT_WORDS = ("Decompose this image into {count} separate full-canvas registered layers, keeping every "
               "element at its exact original pixel coordinates and scale (do not re-center, enlarge, or "
               "crop any layer): (1) the clean, fully inpainted background with {removed} removed, {layers}.")
# Its thinking level: Google advises "HIGH" for a dense layout. None keeps the
# default: a measured split at HIGH thought twice as long, its layers no better.
SPLIT_THINKING: str | None = None
# How long its answer is waited for: a split "can take several minutes", Google says.
SPLIT_READ_SECONDS = 420.0
# Whether a split goes through the hosted relay, which stops a picture at 115 s.
HOSTED_SPLITS = True
# The aspect ratios Google makes: a split asks the one nearest its picture's.
GOOGLE_RATIOS = ("1:1", "1:4", "4:1", "1:8", "8:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")


def _split_words(names: list[str], prompt: str) -> str:
    """The text of a split: the background first, then one layer for each
    name from back to front, then the agent's own words."""
    removed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"
    layers = ", ".join(f"({i}) {name} isolated at its exact original position and size on a transparent "
                       "background" for i, name in enumerate(names, start=2))
    return f"{SPLIT_WORDS.format(count=len(names) + 1, removed=removed, layers=layers)} {prompt}"


def _nearest_ratio(path: str) -> str:
    """The aspect ratio Google makes nearest to the picture's own, as it is
    shown: a phone's photo turned a quarter by its EXIF orientation (5 to 8)
    is shown with its sides swapped."""
    from PIL import Image
    with Image.open(path) as img:
        shape = img.width / img.height
        if img.getexif().get(0x0112) in (5, 6, 7, 8):
            shape = 1 / shape

    def apart(ratio: str) -> float:
        w, h = ratio.split(":")
        return abs(math.log(shape * int(h) / int(w)))
    return min(GOOGLE_RATIOS, key=apart)


# The longest wait a hosted call takes before it is sent once more.
HOSTED_BUSY_SECONDS = 20.0


def _busy_wait(resp: httpx.Response) -> float | None:
    """The seconds after which a hosted call is sent once more: the relay was
    too busy to start it (``503 relay_busy``, nothing charged or sent) and
    named a short wait. None for every other answer."""
    if not _hosted() or resp.status_code != 503:
        return None
    try:
        body = resp.json()
        wait = float(resp.headers.get("retry-after", ""))
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("detail") != "relay_busy":
        return None
    return wait if 0 <= wait <= HOSTED_BUSY_SECONDS else None


async def _post(client: httpx.AsyncClient, url: str, **kwargs) -> dict:
    """POST to a vendor, or to the relay in hosted mode, and return its JSON.
    A chat's client sends a call the relay was too busy for again by itself:
    this one does it here, once, unless a stop came. An open file is read
    again from its start. The call's job hears each request go out: held
    open, its own answer decides a stopped job."""
    job = _call_job.get()
    if job is not None:
        job.sent()
    resp = await client.post(url, **kwargs)
    wait = _busy_wait(resp)
    if wait is not None and not (job is not None and job.stopping):
        await asyncio.sleep(wait)
        if not (job is not None and job.stopping):
            resp = await client.post(url, **kwargs)
    resp.raise_for_status()
    return resp.json()


class _AskedBeforeStop(_Pictures):
    """The pictures of a call a stop cut short, and how many it had asked
    for: the rest were never asked."""

    def __init__(self, images: _Pictures, asked: int) -> None:
        super().__init__(images, images.counted)
        self.asked = asked


class _SomeMade(RuntimeError):
    """A later picture of a call failed: the ones before it were made and
    billed, so they are kept and the call is counted, with the failed one
    when it may have been billed."""

    def __init__(self, images: _Pictures, problem: str) -> None:
        super().__init__(problem)
        self.images = images


async def _generate_nano_banana(prompt: str, aspect_ratio: str, quality: str, num_images: int,
                                model: str = DEFAULT_MODEL) -> _Pictures:
    """Generate images with one of the Google options (Gemini image generation).

    Calls the Gemini REST ``generateContent`` endpoint directly via httpx so the
    request routes through the OtoDock relay in hosted mode (else BYO, the key in
    ``x-goog-api-key``)."""
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": _google_config({"aspectRatio": aspect_ratio}),
    }
    gemini_model, label = _GEMINI_MODELS[model]
    url, headers = _vendor_request_args(
        "google-ai", f"/v1beta/models/{gemini_model}:generateContent",
    )
    images = _Pictures()
    job = _call_job.get()
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        for asked in range(num_images):
            if job is not None and job.stopping:
                # A stop came: no next picture is asked, whatever the last answered.
                images = _AskedBeforeStop(images, asked)
                break
            try:
                got = _gemini_pictures(await _post(client, url, headers=headers, json=body))
            except Exception as e:
                if not images:
                    raise
                logger.warning("A later picture failed: %s", e)
                lost = e.count if isinstance(e, _Unreadable) else 1 if isinstance(e, _LOST) else 0
                raise _SomeMade(_Pictures(images, images.counted + lost), _failure(model, e)) from e
            images.extend(got)
            images.counted += got.counted
    if not images:
        raise RuntimeError(f"{label} returned no images")
    return images


async def _edit_nano_banana(pictures: list[tuple[str, str]], prompt: str,
                            model: str = DEFAULT_MODEL,
                            layers: list[str] | None = None, ratio: str = "") -> _Pictures:
    """Edit an image with one of the Google options (Gemini REST via httpx).
    ``pictures`` are (path, mime): the image to edit first, then its references,
    each an inline part ahead of the words. With ``layers`` the image is split
    instead: the names in Google's own words, at ``ratio``, waited for as long
    as a split takes."""
    parts: list[dict] = []
    for path, mime in pictures:
        data = await asyncio.to_thread(Path(path).read_bytes)
        parts.append({"inlineData": {"mimeType": mime, "data": base64.b64encode(data).decode()}})
    if layers:
        text, config = _split_words(layers, prompt), _google_config({"aspectRatio": ratio})
        timeout = httpx.Timeout(connect=10.0, read=SPLIT_READ_SECONDS, write=30.0, pool=10.0)
        if SPLIT_THINKING:
            config["thinkingConfig"] = {"thinkingLevel": SPLIT_THINKING}
    else:
        text, config, timeout = prompt, _google_config({}), HTTP_TIMEOUT
    body = {
        "contents": [{"parts": [*parts, {"text": text}]}],
        "generationConfig": config,
    }
    gemini_model, label = _GEMINI_MODELS[model]
    url, headers = _vendor_request_args(
        "google-ai", f"/v1beta/models/{gemini_model}:generateContent",
    )
    async with httpx.AsyncClient(timeout=timeout) as client:
        made = _gemini_pictures(await _post(client, url, headers=headers, json=body))
    if not made:
        raise RuntimeError(f"{label} returned no edited image")
    return made


# ---------------------------------------------------------------------------
# Provider: GPT Image 2.6 (OpenAI)
# ---------------------------------------------------------------------------

# OpenAI positions the two: Sunburst "for detailed visual work" and "where editing
# precision matters most", Flare "for fast iteration". So `high` and every edit
# take Sunburst, `standard` takes Flare.
_OPENAI_IMAGE_MODELS = {"standard": "gpt-image-2.6-flare", "high": "gpt-image-2.6-sunburst"}
_OPENAI_EDIT_MODEL = "gpt-image-2.6-sunburst"
_OPENAI_LABELS = {
    "gpt-image-2.6-flare": "GPT Image 2.6 Flare",
    "gpt-image-2.6-sunburst": "GPT Image 2.6 Sunburst",
}


def _openai_model(quality: str) -> str:
    return _OPENAI_IMAGE_MODELS["high" if quality == "high" else "standard"]


def _model_label(model: str, openai_model: str) -> str:
    return _GEMINI_MODELS[model][1] if _is_google(model) else _OPENAI_LABELS[openai_model]


async def _generate_openai(prompt: str, aspect_ratio: str, quality: str, num_images: int) -> list[bytes]:
    """Generate images using OpenAI GPT Image (REST /v1/images/generations via httpx)."""
    size = OPENAI_SIZE_MAP.get(aspect_ratio, "1024x1024")
    q = "high" if quality == "high" else "medium"
    body = {
        "model": _openai_model(quality), "prompt": prompt,
        "n": num_images, "size": size, "quality": q,
    }
    url, headers = _vendor_request_args("openai-image", "/v1/images/generations")
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        data = await _post(client, url, headers=headers, json=body)
    return _openai_images(data)


async def _edit_openai(image_path: str, prompt: str, mask_path: str | None,
                       quality: str = "standard", references: list[str] | None = None) -> bytes:
    """Edit an image using OpenAI GPT Image (REST /v1/images/edits multipart via httpx).

    Multipart passes through the relay intact (the relay forwards the raw body +
    Content-Type and injects the vendor key). One picture goes as ``image``,
    the form the relay takes. With references every picture goes as a
    repeated ``image[]`` part, the image to edit first (the mask applies to it)."""
    url, headers = _vendor_request_args("openai-image", "/v1/images/edits")
    # Send an explicit quality + size so the hosted relay prices the edit
    # deterministically (its variant matrix) instead of the safe-high fallback.
    # 'high' → sharper/pricier; anything else → 'medium' (the default). Mirrors
    # _generate_openai's quality mapping.
    q = "high" if quality == "high" else "medium"
    form = {"model": _OPENAI_EDIT_MODEL, "prompt": prompt, "n": "1",
            "size": "1024x1024", "quality": q}
    # Handles enter the stack as they open, so a failure between open and
    # send can't leak them past the with.
    with contextlib.ExitStack() as stack:
        field = "image[]" if references else "image"
        files = [
            (field, (os.path.basename(p), stack.enter_context(open(p, "rb"))))  # noqa: ASYNC230  # httpx reads the open file as it uploads it
            for p in [image_path, *(references or [])]
        ]
        if mask_path:
            files.append(("mask", (os.path.basename(mask_path),
                                   stack.enter_context(open(mask_path, "rb")))))  # noqa: ASYNC230  # httpx reads the open file as it uploads it
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            data = await _post(client, url, headers=headers, data=form, files=files)
    return _openai_images(data)[0]


# ---------------------------------------------------------------------------
# The pictures an edit sends
# ---------------------------------------------------------------------------

# Pillow's name for a picture → the type a vendor reads.
# MPO is a JPEG that carries a second picture, as many phones write theirs.
_PICTURE_MIMES = {"PNG": "image/png", "JPEG": "image/jpeg", "MPO": "image/jpeg", "WEBP": "image/webp"}
GOOGLE_MAX_PICTURES = 14
OPENAI_MAX_PICTURES = 16
# Google takes pictures inline, 20 MB a request, and base64 adds a third.
GOOGLE_PICTURE_BYTES = 15 * 1024 * 1024
# The hosted relay reads a request of 8 MB at most.
HOSTED_PICTURE_BYTES = 5 * 1024 * 1024


def _read_picture(path: str) -> tuple[str, str]:
    """The picture's type by what the file holds, or "" and the sentence that
    refuses it."""
    from PIL import Image, UnidentifiedImageError
    name = os.path.basename(path)
    try:
        with Image.open(path) as img:
            mime = _PICTURE_MIMES.get(img.format or "", "")
            return mime, "" if mime else f"{name} is a {img.format} picture: send PNG, JPEG or WebP."
    except Image.DecompressionBombError:
        return "", f"{name} has too many pixels to be read here. Make it smaller first."
    except (OSError, UnidentifiedImageError):
        return "", f"{name} is not a picture: send PNG, JPEG or WebP."


async def _read_pictures(paths: list[str]) -> list[tuple[str, str, int]] | str:
    """Each picture's (path, type, size), or the sentence that refuses the
    first that is missing or no PNG, JPEG or WebP."""
    out = []
    for path in paths:
        if not await asyncio.to_thread(os.path.isfile, path):
            return f"file not found: {path}"
        mime, problem = await asyncio.to_thread(_read_picture, path)
        if problem:
            return problem
        out.append((path, mime, await asyncio.to_thread(os.path.getsize, path)))
    return out


def _references(args: dict) -> list[str] | str:
    """The call's references, or the sentence that refuses them: every entry
    is priced, so a blank one is refused and never dropped."""
    given = args.get("reference_paths") or []
    if not all(isinstance(p, str) and p.strip() for p in given):
        return "reference_paths holds an entry that names no file. Take it out."
    return [p.strip() for p in given]


def _references_problem(model: str, pictures: list[tuple[str, str, int]], *, has_references: bool) -> str | None:
    """Why this edit's pictures cannot go to ``model``, else None."""
    if not has_references:
        return None
    limit = GOOGLE_MAX_PICTURES if _is_google(model) else OPENAI_MAX_PICTURES
    if len(pictures) > limit:
        return f"{_model_label(model, _OPENAI_EDIT_MODEL)} takes {limit} pictures in all (got {len(pictures)})."
    if _hosted() and not _is_google(model):
        return ("The hosted relay does not take reference pictures for GPT Image yet. "
                f"Use {DEFAULT_MODEL} for this edit.")
    bound = HOSTED_PICTURE_BYTES if _hosted() else GOOGLE_PICTURE_BYTES if _is_google(model) else 0
    total = sum(size for _p, _m, size in pictures)
    if bound and total > bound:
        return (f"The pictures come to {total / 1024 / 1024:.1f} MB: this edit sends "
                f"{bound // 1024 // 1024} MB at most. Shrink them with file-tools' edit_image first.")
    return None


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

async def _handle_generate(args: dict) -> list[TextContent] | CallToolResult:
    prompt = args.get("prompt", "").strip()
    if not prompt:
        return _error("prompt is required.")

    model = args.get("model", DEFAULT_MODEL)
    aspect_ratio = args.get("aspect_ratio", "1:1")
    quality = args.get("quality", "standard")
    style = args.get("style", "")
    save_path = args.get("save_path")
    num_images = min(max(int(args.get("num_images", 1)), 1), 4)

    if style:
        full_prompt = f"{prompt}. Style: {style}"
    else:
        full_prompt = prompt

    model_label = _model_label(model, _openai_model(quality))

    # Check provider availability (hosted relay supplies the key, else BYO).
    if _is_google(model) and not _vendor_available(GOOGLE_AI_API_KEY):
        return _error(_unavailable_msg("Google AI (Nano Banana)", "GOOGLE_AI_API_KEY"))
    if model == "gpt-image" and not _vendor_available(OPENAI_IMAGE_API_KEY):
        return _error(_unavailable_msg("OpenAI Image", "OPENAI_IMAGE_API_KEY"))
    refused = _save_refusal()
    if refused:
        return _error(refused)

    # Show skeleton placeholder
    await _push_generating(prompt, model)

    problem = ""
    try:
        if _is_google(model):
            image_list = await _generate_nano_banana(full_prompt, aspect_ratio, quality, num_images, model)
        else:
            image_list = await _generate_openai(full_prompt, aspect_ratio, quality, num_images)
    except _SomeMade as e:
        image_list, problem = e.images, f"The rest failed: {str(e).rstrip('.')}. "
    except asyncio.CancelledError:
        await _cleared()
        raise
    except Exception as e:  # noqa: BLE001  # _not_made logs it
        # Google is asked picture by picture and stops at the first that fails.
        return await _not_made("generating", model, e, _none_after(num_images) if _is_google(model) else "")
    _named()

    # From here on the vendor bills the pictures, so every answer is counted.
    # Google's is counted by what it sent (``_Pictures``), OpenAI's by the
    # number asked, which it makes.
    counted = image_list.counted if isinstance(image_list, _Pictures) else None
    made = f"{len(image_list)} image(s)"
    if len(image_list) < num_images:
        made = f"{len(image_list)} of {num_images} images"
        if isinstance(image_list, _AskedBeforeStop):
            problem = _not_asked(num_images, image_list.asked)
        else:
            problem = problem or "No more came back. "
            if counted is None:
                problem += _high(num_images, len(image_list))
    elif len(image_list) > num_images:
        problem = f"Google sent {len(image_list)} where {num_images} {'was' if num_images == 1 else 'were'} asked for. "
    problem += _unread(counted, len(image_list))
    saved: list[str] = []
    try:
        for path, img_bytes in zip(_get_save_paths(save_path or None, len(image_list)), image_list, strict=True):
            await _save_and_show(path, img_bytes, f"{model_label}: {prompt[:80]}")
            saved.append(path)
    except Exception as e:  # noqa: BLE001  # _made_but_not_saved logs it
        return await _made_but_not_saved(model_label, e, saved, counted)
    return _answer(f"Generated {made} with {model_label}{_counted_as(counted)}.",
                   f"Displayed to user. {problem}Saved to: {', '.join(saved)}")


# The request went out and its answer was lost or cannot be read, so the
# vendor may have made what it asked for.
_LOST = (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError, httpx.DecodingError, json.JSONDecodeError,
         UnicodeDecodeError, _Unreadable)


def _high(counted: int, made: int) -> str:
    """The sentence for a call counted for more pictures than were billed, or ""."""
    return (f"This call is counted for {counted} pictures, so the count may be {counted - made} high. "
            if counted > made else "")


def _counted_as(counted: int | None) -> str:
    """The words a Google answer's first sentence carries, which its price rows
    read: how many pictures the call is counted for. "" for OpenAI, whose rows
    count the number asked: no answer of its says it."""
    return "" if counted is None else f", counted as {_pictures(counted)}"


def _unread(counted: int | None, saved: int) -> str:
    """The sentence for the pictures a Google call is counted for that nobody
    can read, or ""."""
    left = (counted or 0) - saved
    return f"Google may have made and billed {left} more that could not be read. " if left > 0 else ""


def _not_asked(asked_for: int, asked: int) -> str:
    """The sentence for a call a stop cut short: the pictures never asked for."""
    left = asked_for - asked
    other = "The other one was" if left == 1 else f"The other {left} were"
    return f"{other} not asked for after the stop. "


def _none_after(asked_for: int) -> str:
    """The sentence for a call of several pictures whose answer was lost: no
    more were asked for after it."""
    return "No more pictures were asked for after it. " if asked_for > 1 else ""


async def _not_made(doing: str, model: str, e: Exception, after: str = "",
                    asked: int = 1) -> list[TextContent] | CallToolResult:
    """A vendor call that made nothing: an error result, never counted. One
    that may have made it is a plain answer, so the call is counted: by
    Google, for each picture it may have billed, every picture it was asked
    for at least (a split's layers). The first sentence is the tool's own
    words, a vendor's come after it."""
    await _push_failed()
    if isinstance(e, _LOST):
        logger.warning("The vendor's answer was lost while %s an image: %r, %r", doing, e, e.__cause__)
        sent = e.count if isinstance(e, _Unreadable) else 1
        counted = max(asked, sent) if _is_google(model) else None
        counted_as = "" if counted is None else f" as {_pictures(counted)}"
        return _answer(f"Not saved, and counted{counted_as}: the provider may have made this and billed it.",
                       f"Making it again is billed again. {after}Its answer was lost ({_failure(model, e)}).")
    logger.warning("Failed %s an image: %s", doing, e, exc_info=not isinstance(e, httpx.HTTPStatusError))
    return _error(f"Error {doing} image: {_failure(model, e)}")


async def _made_but_not_saved(model_label: str, e: Exception, saved: list[str],
                              counted: int | None = None) -> list[TextContent]:
    """A plain answer, so the call is counted: the vendor made and billed it.
    The first sentence is the tool's own words, a path comes after it."""
    await _push_failed()
    logger.exception("A picture could not be saved: %s", e)
    kept = f" Saved before that: {', '.join(saved)}." if saved else ""
    counted_as = "" if counted is None else f" as {_pictures(counted)}"
    return _answer(f"Not saved, and counted{counted_as}: {model_label} made what you asked for and billed it.",
                   f"Making it again is billed again. It could not be saved: {_failure('', e)}.{kept}")


def _layer_names(args: dict) -> list[str] | str | None:
    """The parts a split names, back to front, or the sentence that refuses
    a blank one, or None for an edit."""
    given = args.get("layers") or []
    if not given:
        return None
    if not all(isinstance(n, str) and n.strip() for n in given):
        return "layers holds a name that is blank. Name each part, or take the entry out."
    return [" ".join(n.split()) for n in given]


def _split_problem(model: str, references: list[str], mask_path: str) -> str | None:
    """Why this split cannot be made, before anything is sent, else None."""
    if not _is_google(model):
        return f"Only Nano Banana 3 splits a picture into layers. Use {DEFAULT_MODEL} for a split."
    if references or mask_path:
        return "A split takes one picture: leave out reference_paths and mask_path."
    if _hosted() and not HOSTED_SPLITS:
        return "The hosted relay does not split pictures into layers yet. A split needs the install's own Google AI key."
    return None


def _layer_name(n: int, names: list[str], count: int) -> str:
    """What layer ``n`` (from 1, the bottom) of ``count`` holds. Google may
    send another number of layers than it was asked (a part left out, or cut
    in two), and then no name above the background is known to fit."""
    if n == 1:
        return "the background"
    return names[n - 2] if count == len(names) + 1 else "a layer"


def _layer_paths(save_path: str | None, count: int) -> list[str]:
    """Where a split's layers are saved: one name by today's rule (a made-up
    ``layers_<hex>`` where none or a folder is given), always a PNG, since a
    layer is see-through, then numbered from the bottom. A name that does not
    end in ``.png`` is changed by ``_png_name``'s rule, layer by layer."""
    base = _path_guard.save_path(IMAGE_SAVE_DIR, save_path, ext="png", prefix="layers", root_name="IMAGE_SAVE_DIR")
    named_png = os.path.splitext(base)[1].lower() == ".png"
    paths = _path_guard.save_paths(IMAGE_SAVE_DIR, base if named_png else f"{base}.png", count, ext="png",
                                   prefix="layers", root_name="IMAGE_SAVE_DIR")
    return paths if named_png else [_png_name(os.path.splitext(p)[0]) for p in paths]


async def _split_answer(made: _Pictures, names: list[str], save_path: str | None,
                        model_label: str) -> list[TextContent]:
    """Save and show each layer of a split, and answer with each file and
    what it holds, from the bottom up. Counted as every Google answer is."""
    count, asked = len(made), len(names) + 1
    saved: list[str] = []
    try:
        for n, (path, img_bytes) in enumerate(zip(_layer_paths(save_path, count), made, strict=True), start=1):
            await _save_and_show(path, img_bytes, f"Layer {n} of {count}: {_layer_name(n, names, count)}")
            saved.append(path)
    except Exception as e:  # noqa: BLE001  # _made_but_not_saved logs it
        return await _made_but_not_saved(model_label, e, saved, made.counted)
    layers = "1 layer" if count == 1 else f"{count} layers"
    other = (f"Google made {layers}, not the {asked} asked, so look at each one to see what it holds. "
             if count != asked else "")
    lines = "\n".join(f"{n}, {_layer_name(n, names, count)}: {path}" for n, path in enumerate(saved, start=1))
    return _answer(f"Split the picture into {layers} with {model_label}{_counted_as(made.counted)}.",
                   f"Each layer is saved as its own file, from the bottom up. {other}"
                   f"{_unread(made.counted, count)}\n{lines}\nDisplayed to user.")


def _named() -> None:
    """The vendor answered with the pictures: the call's job hears it."""
    job = _call_job.get()
    if job is not None:
        job.made()


async def _cleared() -> None:
    """A call cut while its picture was made: the waiting picture goes."""
    with contextlib.suppress(Exception):
        await asyncio.shield(_push_failed())


async def _save_and_show(path: str, img_bytes: bytes, caption: str) -> None:
    """Save one picture, in the format its name says, and show it in the chat."""
    img_bytes = await asyncio.to_thread(_in_format, img_bytes, path)
    await asyncio.to_thread(Path(path).write_bytes, img_bytes)
    job = _call_job.get()
    if job is not None:
        job.made(saved=path)
    if not await _push_image_preview(img_bytes, "image/png", caption):
        # Clear the stuck `image_generating` placeholder so the chat doesn't
        # show a perpetual spinner. The full-res file is still pushed below:
        # a click opens it.
        await _push_failed()
        logger.warning("Inline preview push failed (%s); placeholder cleared, file still attached.", path)
    await _push_file_download(path, os.path.basename(path))


async def _handle_edit(args: dict) -> list[TextContent] | CallToolResult:
    image_path = args.get("image_path", "").strip()
    prompt = args.get("prompt", "").strip()
    if not image_path or not prompt:
        return _error("image_path and prompt are required.")

    model = args.get("model", DEFAULT_MODEL)
    mask_path = (args.get("mask_path") or "").strip()
    save_path = args.get("save_path")
    quality = args.get("quality", "standard")
    references = _references(args)
    if isinstance(references, str):
        return _error(references)
    layers = _layer_names(args)
    if isinstance(layers, str):
        return _error(layers)

    model_label = _model_label(model, _OPENAI_EDIT_MODEL)
    if layers:
        refused = _split_problem(model, references, mask_path)
        if refused:
            return _error(refused)

    if _is_google(model) and not _vendor_available(GOOGLE_AI_API_KEY):
        return _error(_unavailable_msg("Google AI (Nano Banana)", "GOOGLE_AI_API_KEY"))
    if model == "gpt-image" and not _vendor_available(OPENAI_IMAGE_API_KEY):
        return _error(_unavailable_msg("OpenAI Image", "OPENAI_IMAGE_API_KEY"))
    refused = _save_refusal()
    if refused:
        return _error(refused)
    # The mask is sent with GPT Image alone, so it is read there.
    mask = [mask_path] if mask_path and not _is_google(model) else []
    pictures = await _read_pictures([image_path, *references, *mask])
    if isinstance(pictures, str):
        return _error(pictures)
    pictures = pictures[:len(pictures) - len(mask)]
    problem = _references_problem(model, pictures, has_references=bool(references))
    if problem:
        return _error(problem)

    await _push_generating(prompt, model)

    try:
        if _is_google(model) and layers:
            ratio = await asyncio.to_thread(_nearest_ratio, image_path)
            made = await _edit_nano_banana([(p, mime) for p, mime, _size in pictures], prompt, model,
                                           layers=layers, ratio=ratio)
        elif _is_google(model):
            made = await _edit_nano_banana([(p, mime) for p, mime, _size in pictures], prompt, model)
        else:
            made = [await _edit_openai(image_path, prompt, mask[0] if mask else None, quality, references)]
    except asyncio.CancelledError:
        await _cleared()
        raise
    except Exception as e:  # noqa: BLE001  # _not_made logs it
        return await _not_made("editing", model, e, asked=len(layers) + 1 if layers else 1)
    _named()
    if layers:
        return await _split_answer(made, layers, save_path, model_label)

    # From here on the vendor bills the pictures, so every answer is counted:
    # Google's by what it sent (``_Pictures``), OpenAI's one edit by its row.
    counted = made.counted if isinstance(made, _Pictures) else None
    saved: list[str] = []
    try:
        for path, img_bytes in zip(_get_save_paths(save_path, len(made)), made, strict=True):
            await _save_and_show(path, img_bytes, f"{model_label} edit: {prompt[:80]}")
            saved.append(path)
    except Exception as e:  # noqa: BLE001  # _made_but_not_saved logs it
        return await _made_but_not_saved(model_label, e, saved, counted)
    named = ""
    if references:
        named = "The pictures, in order: " + ", ".join(os.path.basename(p) for p, _m, _s in pictures) + ". "
    more = f"Google sent {len(made)} pictures for one edit. " if len(made) > 1 else ""
    return _answer(f"Edited image with {model_label}{_counted_as(counted)}.",
                   f"Displayed to user. {named}{more}{_unread(counted, len(made))}Saved to: {', '.join(saved)}")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
    # The session ended: a picture still being made is settled by its job's rule.
    await close_all()


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())

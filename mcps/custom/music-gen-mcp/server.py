"""Music Generation MCP Server — AI music and sound effects via ElevenLabs.

Stdio transport. Composes music tracks (ElevenLabs Music API) and generates
sound effects (ElevenLabs SFX API) from text prompts, saves MP3s to the agent
workspace, and pushes an inline audio player to the dashboard. BYO key only:
``ELEVENLABS_API_KEY`` comes from the MCP instance config (admin page).
"""

import asyncio
import json
import logging
import os
from pathlib import Path

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

import _path_guard
from _tool_args import ToolArgs

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

PROXY_URL = os.environ.get("PROXY_URL", "")
PROXY_API_KEY = os.environ.get("PROXY_API_KEY", "")
SESSION_ID = os.environ.get("OTO_SESSION_ID", "")
ELEVENLABS_API_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
AUDIO_SAVE_DIR = os.environ.get("AUDIO_SAVE_DIR", "")

ELEVENLABS_BASE = "https://api.elevenlabs.io"

# MP3 44.1kHz/128kbps: web-safe everywhere (display_audio plays it without
# transcoding, video-tools muxes it directly).
OUTPUT_FORMAT = "mp3_44100_128"

# The API accepts 3s–600s; cap at 5 minutes to bound per-call credit burn.
MUSIC_MIN_SECONDS = 3
MUSIC_MAX_SECONDS = 300
DEFAULT_MUSIC_SECONDS = 30
# SFX range is the API's own.
SFX_MIN_SECONDS = 0.5
SFX_MAX_SECONDS = 30.0

# ElevenLabs is retiring music_v1 and eleven_text_to_sound_v2 (the sound
# effects default) and asks callers to name the replacement explicitly. The
# first music model is the default.
MUSIC_MODELS = ("music_v2_5", "music_v2")
SFX_MODEL = "eleven_text_to_sound_v3"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("music-gen")

# Music generation is slow (a 5-minute track can take a couple of minutes) —
# allow a long read timeout.
HTTP_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)


_ERROR = "Error"


def _error(text: str) -> CallToolResult:
    """A refusal or a failure: an error result, so no cost row charges it."""
    if not text.startswith(_ERROR):
        text = f"Error: {text}"
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


def _counted(what: str, why: str) -> list[TextContent]:
    """A plain answer, so the call is counted: ElevenLabs bills what it made,
    or may have made. Its first line holds the tool's own words alone."""
    return [TextContent(type="text", text=f"Not saved, and counted: {what}\n{why}")]


class _NoAudio(RuntimeError):
    """An answer of 200 with no audio. ElevenLabs refuses with an HTTP error
    (``bad_prompt``, a wrong length) and bills what it generates."""


# The request went out and its answer was lost or cannot be read, so the
# audio may be made.
_LOST = (httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError, httpx.DecodingError, _NoAudio)


def _lost(e: Exception) -> list[TextContent]:
    logger.warning("ElevenLabs' answer was lost: %r", e)
    how = "held no audio" if isinstance(e, _NoAudio) else f"was lost ({str(e) or type(e).__name__})"
    return _counted("ElevenLabs may have made this audio and billed it.",
                    f"Its answer {how}. Making it again is billed again.")


def _unsaved(e: Exception) -> list[TextContent]:
    logger.exception("The audio could not be saved: %s", e)
    return _counted("ElevenLabs made this audio and billed it.",
                    f"It could not be saved: {str(e) or type(e).__name__}. Making it again is billed again.")


def _missing_key_msg() -> str:
    return (
        "Error: ElevenLabs not configured. Ask an admin to set "
        "ELEVENLABS_API_KEY in the music-gen-mcp admin page."
    )


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

server = Server("music-gen")
TOOL_ARGS = ToolArgs()


@server.list_tools()
async def list_tools() -> list[Tool]:
    return TOOL_ARGS.listed([
        Tool(
            name="compose_music",
            description=(
                "Compose an original music track from a text description "
                "(ElevenLabs Music). The MP3 is saved to the workspace and an "
                "inline audio player is shown to the user.\n\n"
                "Describe genre, mood, instrumentation, and tempo in the prompt "
                "(e.g. 'uplifting electronic track with driving synths and a "
                "punchy four-on-the-floor beat, modern tech-launch energy'). "
                "Set `instrumental: true` for background/soundtrack use — "
                "otherwise the model may add vocals.\n\n"
                "By default the track is saved under the workspace's "
                "`generated-assets/` subfolder with an auto-generated filename. "
                "Pass `save_path` (relative or absolute under the workspace) to "
                "save elsewhere."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Detailed description of the music to compose (genre, mood, instruments, tempo).",
                    },
                    "duration_seconds": {
                        "type": "number",
                        "minimum": MUSIC_MIN_SECONDS,
                        "maximum": MUSIC_MAX_SECONDS,
                        "default": DEFAULT_MUSIC_SECONDS,
                        "description": f"Track length in seconds ({MUSIC_MIN_SECONDS}-{MUSIC_MAX_SECONDS}).",
                    },
                    "model": {
                        "type": "string",
                        "enum": list(MUSIC_MODELS),
                        "default": MUSIC_MODELS[0],
                        "description": "ElevenLabs music model: music_v2_5 (default, the newest) or music_v2.",
                    },
                    "instrumental": {
                        "type": "boolean",
                        "default": False,
                        "description": "Force an instrumental track (no vocals). Recommended for video soundtracks.",
                    },
                    "save_path": {
                        "type": "string",
                        "description": (
                            "Optional save location. Default: workspace's "
                            "`generated-assets/` subfolder with an auto-generated "
                            "filename. Relative paths join under the workspace; "
                            "paths outside the workspace are re-anchored to "
                            "`generated-assets/<basename>` for safety."
                        ),
                    },
                },
                "required": ["prompt"],
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
        Tool(
            name="sound_effect",
            description=(
                "Generate a sound effect from a text description (ElevenLabs "
                "SFX). The MP3 is saved to the workspace and an inline audio "
                "player is shown to the user.\n\n"
                "Describe the sound concretely (e.g. 'soft UI confirmation "
                "chime, glassy, short decay'). Omit `duration_seconds` to let "
                "the model pick a natural length."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "Description of the sound effect to generate.",
                    },
                    "duration_seconds": {
                        "type": "number",
                        "minimum": SFX_MIN_SECONDS,
                        "maximum": SFX_MAX_SECONDS,
                        "description": f"Optional length in seconds ({SFX_MIN_SECONDS}-{SFX_MAX_SECONDS}). Omit for automatic.",
                    },
                    "loop": {
                        "type": "boolean",
                        "default": False,
                        "description": "Generate a seamlessly looping sound.",
                    },
                    "prompt_influence": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "description": "0-1: higher sticks closer to the prompt, lower is more creative. Omit for the provider default.",
                    },
                    "save_path": {
                        "type": "string",
                        "description": (
                            "Optional save location. Same conventions as "
                            "`compose_music.save_path`."
                        ),
                    },
                },
                "required": ["prompt"],
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
    ])


@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict) -> list[TextContent] | CallToolResult:
    arguments, refusal = TOOL_ARGS.check(name, arguments)
    if refusal is not None:
        return refusal
    if name == "compose_music":
        return await _handle_compose(arguments)
    elif name == "sound_effect":
        return await _handle_sfx(arguments)
    return _error(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# Proxy hooks
# ---------------------------------------------------------------------------

async def _hook_post(endpoint: str, payload: dict, *, read_timeout: float = 120.0) -> bool:
    """POST to a proxy hook endpoint. Returns True on success, False on failure
    (logged) — hook delivery is best-effort, tool results never depend on it."""
    if not PROXY_URL or not SESSION_ID:
        return False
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
        logger.warning("Hook %s failed: %s", endpoint, e)
        return False


async def _push_audio_player(file_path: str, title: str) -> bool:
    """Render an inline audio player in the chat for the saved file. The proxy
    resolves the path and serves it with Range support (same flow as
    display-mcp's display_audio)."""
    return await _hook_post("/v1/hooks/media", {
        "source": file_path,
        "media_kind": "audio",
        "title": title,
        "caption": "",
        "poster": "",
    })


# ---------------------------------------------------------------------------
# Audio saving
# ---------------------------------------------------------------------------

def _get_save_path(save_path: str | None, prefix: str) -> str:
    """Where a track is saved, under AUDIO_SAVE_DIR (``_path_guard``)."""
    return _path_guard.save_path(AUDIO_SAVE_DIR, save_path, ext="mp3", prefix=prefix,
                                 root_name="AUDIO_SAVE_DIR")


def _save_refusal() -> str | None:
    """Asked before any paid call (``_path_guard.save_refusal``)."""
    return _path_guard.save_refusal(AUDIO_SAVE_DIR)


# ---------------------------------------------------------------------------
# ElevenLabs API
# ---------------------------------------------------------------------------

def _api_error_message(e: httpx.HTTPStatusError) -> str:
    """Map an ElevenLabs error response to an agent-readable message."""
    status = e.response.status_code
    if status == 401:
        return "ElevenLabs rejected the API key (401). Check ELEVENLABS_API_KEY in the music-gen-mcp admin page."
    detail = ""
    try:
        detail = json.dumps(e.response.json().get("detail", ""))[:300]
    except (ValueError, AttributeError):
        detail = e.response.text[:300]
    return f"ElevenLabs API error {status}: {detail}"


async def _eleven_post(path: str, body: dict) -> bytes:
    """POST to the ElevenLabs API, returning the binary audio response."""
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        resp = await client.post(
            f"{ELEVENLABS_BASE}{path}",
            params={"output_format": OUTPUT_FORMAT},
            headers={"xi-api-key": ELEVENLABS_API_KEY},
            json=body,
        )
        resp.raise_for_status()
    if not resp.content:
        raise _NoAudio("ElevenLabs returned no audio")
    return resp.content


def _coerce_number(value, name: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number, got: {value!r}") from exc


# ---------------------------------------------------------------------------
# Tool handlers
# ---------------------------------------------------------------------------

async def _handle_compose(args: dict) -> list[TextContent] | CallToolResult:
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        return _error("Error: prompt is required.")
    if not ELEVENLABS_API_KEY:
        return _error(_missing_key_msg())

    try:
        duration = _coerce_number(args.get("duration_seconds", DEFAULT_MUSIC_SECONDS), "duration_seconds")
    except ValueError as e:
        return _error(f"Error: {e}")
    # Explicit range error instead of silent clamping — a paid call should
    # produce what the agent asked for or fail loudly.
    if not MUSIC_MIN_SECONDS <= duration <= MUSIC_MAX_SECONDS:
        return _error(
            f"Error: duration_seconds must be between {MUSIC_MIN_SECONDS} and "
            f"{MUSIC_MAX_SECONDS} (got {duration:g})."
        )

    model = args.get("model", MUSIC_MODELS[0])
    if model not in MUSIC_MODELS:
        return _error(f"Error: unknown model: {model}")
    instrumental = bool(args.get("instrumental", False))

    body = {
        "prompt": prompt,
        "music_length_ms": int(duration * 1000),
        "model_id": model,
        "force_instrumental": instrumental,
    }
    refused = _save_refusal()
    if refused:
        return _error(refused)
    try:
        audio = await _eleven_post("/v1/music", body)
    except httpx.HTTPStatusError as e:
        return _error(f"Error: {_api_error_message(e)}")
    except _LOST as e:
        return _lost(e)
    except Exception as e:
        logger.exception("Music composition failed: %s", e)
        return _error(f"Error composing music: {e}")

    try:
        path = _get_save_path(args.get("save_path"), "music")
        await asyncio.to_thread(Path(path).write_bytes, audio)
    except Exception as e:  # noqa: BLE001  # _unsaved logs it
        return _unsaved(e)

    played = await _push_audio_player(path, f"Music: {prompt[:80]}")
    suffix = " Audio player displayed to user." if played else ""
    return [TextContent(type="text", text=(
        f"Composed {duration:g}s track with ElevenLabs Music ({model}"
        f"{', instrumental' if instrumental else ''}). Saved to: {path}.{suffix}"
    ))]


async def _handle_sfx(args: dict) -> list[TextContent] | CallToolResult:
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        return _error("Error: prompt is required.")
    if not ELEVENLABS_API_KEY:
        return _error(_missing_key_msg())

    body: dict = {"text": prompt, "loop": bool(args.get("loop", False)), "model_id": SFX_MODEL}

    if args.get("duration_seconds") is not None:
        try:
            duration = _coerce_number(args["duration_seconds"], "duration_seconds")
        except ValueError as e:
            return _error(f"Error: {e}")
        if not SFX_MIN_SECONDS <= duration <= SFX_MAX_SECONDS:
            return _error(
                f"Error: duration_seconds must be between {SFX_MIN_SECONDS:g} and "
                f"{SFX_MAX_SECONDS:g} (got {duration:g})."
        )
        body["duration_seconds"] = duration

    if args.get("prompt_influence") is not None:
        try:
            influence = _coerce_number(args["prompt_influence"], "prompt_influence")
        except ValueError as e:
            return _error(f"Error: {e}")
        if not 0 <= influence <= 1:
            return _error(
                f"Error: prompt_influence must be between 0 and 1 (got {influence:g})."
        )
        body["prompt_influence"] = influence

    refused = _save_refusal()
    if refused:
        return _error(refused)
    try:
        audio = await _eleven_post("/v1/sound-generation", body)
    except httpx.HTTPStatusError as e:
        return _error(f"Error: {_api_error_message(e)}")
    except _LOST as e:
        return _lost(e)
    except Exception as e:
        logger.exception("Sound effect generation failed: %s", e)
        return _error(f"Error generating sound effect: {e}")

    try:
        path = _get_save_path(args.get("save_path"), "sfx")
        await asyncio.to_thread(Path(path).write_bytes, audio)
    except Exception as e:  # noqa: BLE001  # _unsaved logs it
        return _unsaved(e)

    played = await _push_audio_player(path, f"SFX: {prompt[:80]}")
    suffix = " Audio player displayed to user." if played else ""
    length = f"a {body['duration_seconds']:g}s sound effect" if "duration_seconds" in body else (
        "a sound effect of automatic length")
    return [TextContent(type="text", text=(
        f"Generated {length}. Saved to: {path}.{suffix}"
    ))]


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())

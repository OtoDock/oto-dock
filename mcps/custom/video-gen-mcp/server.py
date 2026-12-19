"""Video Generation MCP Server — AI video generation, transitions, and editing.

Stdio transport. Two models on two keys, both set on the admin page:
  - Gemini Omni Flash (``omni-flash``, the Google AI key): a clip from words, a
    picture to animate or up to six reference pictures, and the seamless
    transition between two clips' junction frames. The default everywhere it
    runs.
  - Seedance 2.5 (``seedance-2.5``, the fal.ai key): a clip made from
    references — pictures, clips whose camera path it follows, and sounds — up
    to 30 seconds, a 480p draft finished at 1080p later (``finish_video``),
    transitions, and every edit of an existing clip (Google does not offer an
    edit of an uploaded video in the EEA, Switzerland or the UK).

Every check runs before any upload or paid call. A call that leaves nothing a
vendor bills is an error result, so the platform never charges it; a call that
leaves a clip the vendor bills, or may bill, is a plain answer, so its row
counts it (``_ended``). The price of a call follows from its arguments:
``reference_seconds`` and an edit's ``duration_seconds`` are measured here and
must match. Generated MP4s land in the agent workspace and an inline player is
pushed to the dashboard.
"""

import asyncio
import contextlib
import contextvars
import datetime
import json
import logging
import math
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import CallToolResult, TextContent, Tool, ToolAnnotations

import _path_guard
import _vg_fal
import _vg_media
import _vg_net
import _vg_omni
from _tool_args import ToolArgs
from _tool_job import HANDED_ON, ToolJob, close_all, collected, kept
from _vg_drafts import _claim_age, _claim_draft, _draft_file, _drop_claim, _numbered

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

PROXY_URL = os.environ.get("PROXY_URL", "")
PROXY_API_KEY = os.environ.get("PROXY_API_KEY", "")
SESSION_ID = os.environ.get("OTO_SESSION_ID", "")
GOOGLE_AI_API_KEY = os.environ.get("GOOGLE_AI_API_KEY", "")
FAL_API_KEY = os.environ.get("FAL_API_KEY", "")
VIDEO_SAVE_DIR = os.environ.get("VIDEO_SAVE_DIR", "")

OMNI = "omni-flash"
SEEDANCE = "seedance-2.5"
MODELS = (OMNI, SEEDANCE)
MODEL_LABELS = {OMNI: "Gemini Omni Flash", SEEDANCE: "Seedance 2.5"}

OMNI_MIN_SECONDS = 3
OMNI_MAX_SECONDS = 15
# Google: first and last frame interpolation runs 3 to 10 seconds.
OMNI_TRANSITION_MAX_SECONDS = 10
OMNI_MAX_PICTURES = 6
# Pictures go inline: Google bounds a request at 20 MB, and base64 adds a third.
OMNI_PICTURE_BYTES = 15 * 1024 * 1024
OMNI_RATIOS = ("16:9", "9:16")
OMNI_RESOLUTIONS = ("720p", "1080p", "4k")

SEEDANCE_MIN_SECONDS = 4
SEEDANCE_MAX_SECONDS = 30
SEEDANCE_RATIOS = ("21:9", "16:9", "4:3", "1:1", "3:4", "9:16", "auto")
SEEDANCE_RESOLUTIONS = ("480p", "720p", "1080p", "4k")
EDIT_RESOLUTIONS = ("480p", "720p", "1080p")
# fal's limits for Seedance 2.5's references (its reference-to-video page).
MAX_PICTURES = 30
PICTURE_BYTES = 30 * 1024 * 1024
MAX_CLIPS = 10
MAX_SOUNDS = 10
SOUND_BYTES = 15 * 1024 * 1024
CLIP_MIN_SECONDS = 1.8
CLIP_MAX_SECONDS = 30.2
CLIP_MIN_SIDE, CLIP_MAX_SIDE = 300, 6000
CLIP_MIN_RATIO, CLIP_MAX_RATIO = 0.4, 2.5
CLIP_MIN_FPS, CLIP_MAX_FPS = 24.0, 60.0
# fal takes 200 MB a clip; one upload request is bounded lower, and a call's
# files together must leave its deadline room to make the clip.
CLIP_BYTES = 100 * 1024 * 1024
CALL_UPLOAD_BYTES = 500 * 1024 * 1024
DRAFT_DAYS = 14
# A container rounds a clip's length: this much over a whole second is not
# another second.
SECONDS_SLACK = 0.05
# A made clip runs a little over the seconds asked (4.11 for 4).
CLIP_SLACK = 0.5

# The manifest's tool_timeout_sec: how long every engine waits for a call.
DECLARED_SECONDS = 600.0
# One deadline per call, from its start: a call that runs as a job (a chat's)
# hands its work on near the wait and the job keeps JOB_SECONDS; a call with
# no job keeps its own, inside its caller's wait (a meeting, a phone call, an
# app's button). Then the download's share of it, the least that is worth a
# submit, and what the player's hook may take after it.
JOB_SECONDS = 1700.0
# A call that runs as a job hands its work on this soon, so the agent is free
# while a clip is made; a clip made sooner still answers inside the call.
HAND_ON_AFTER_SECONDS = 150.0
CALL_SECONDS = DECLARED_SECONDS - 30.0
DOWNLOAD_SECONDS = 240.0
LEAST_WAIT_SECONDS = 60.0
PLAYER_SECONDS = 45.0
# The paid tools whose call runs as a job where a chat can take its result.
_JOB_TOOLS = frozenset({"generate_video", "generate_transition", "edit_video", "finish_video"})
# The call's job and its deadline, for the work it runs (a task copies them).
_call_job: contextvars.ContextVar[tuple[ToolJob, float] | None] = contextvars.ContextVar(
    "video_gen_call_job", default=None)
# A job's fal records, until the platform took the job's end: a fetch after
# an end that never arrived finds the saved clip.
_job_records: dict[str, list[str]] = {}
# The records of clips fal made nothing of (it took the cancel in time).
_made_nothing: set[str] = set()

TRANSITION_BASE_PROMPT = (
    "A seamless, impressive cinematic transition from the first scene to the "
    "second scene, with smooth continuous motion."
)
TRANSITION_FRAMES_PROMPT = (
    " One single continuous camera shot with no cuts. It starts exactly on the "
    "first image and ends exactly on the second."
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("video-gen")


_ERROR = "Error"


def _error(text: str) -> CallToolResult:
    """A refusal or a failure: an error result, so no cost row charges it."""
    if not text.startswith(_ERROR):
        text = f"Error: {text}"
    return CallToolResult(content=[TextContent(type="text", text=text)], isError=True)


def _answer(first: str, rest: str = "") -> list[TextContent]:
    """A plain answer. Its first line holds the tool's own words alone: a price
    row may read it, so a file's name or a vendor's words never stand there."""
    return [TextContent(type="text", text=f"{first}\n{rest}" if rest else first)]


def _unavailable(provider_label: str, key_name: str, *, other: str = "") -> CallToolResult:
    """The refusal of a model with no key, naming the ``other`` one that has its."""
    instead = f", or use model {other}" if other else ""
    return _error(
        f"{provider_label} not configured. Ask an admin to set "
        f"{key_name} in the video-gen-mcp admin page{instead}."
    )


def _api_error_message(provider_label: str, key_name: str, e: httpx.HTTPStatusError) -> str:
    """Map a provider error response to an agent-readable message."""
    status = e.response.status_code
    try:
        detail = json.dumps(e.response.json())[:300]
    except ValueError:
        detail = e.response.text[:300]
    if status in (401, 403):
        # Not always a bad key: Google returns 403 for project-level denials
        # (e.g. "Your project has been denied access") on a perfectly valid
        # key — always surface the provider's own words alongside the hint.
        return (
            f"{provider_label} rejected the request ({status}). Check "
            f"{key_name} in the video-gen-mcp admin page — and that the "
            f"account/project behind it has access. Provider detail: {detail}"
        )
    return f"{provider_label} API error {status}: {detail}"


# The two providers as a refusal names them: the label and the admin page's key.
_FAL = ("fal.ai", "FAL_API_KEY")
_GOOGLE = ("Google AI", "GOOGLE_AI_API_KEY")


def _ended(e: Exception, provider: tuple[str, str], doing: str) -> list[TextContent] | CallToolResult:
    """The answer of a call that saved no clip. What a vendor bills, or may
    bill, is a plain answer the call's own row counts; the rest is an error
    result, never counted."""
    if isinstance(e, _vg_net.Unsaved):
        return _answer("Not saved, and counted: the provider made this clip or may still make it.",
                       f"{e}{_fetch_hint(e.request_id)}")
    if isinstance(e, httpx.HTTPStatusError):
        return _error(_api_error_message(*provider, e))
    if isinstance(e, (_vg_fal.JobEnded, _vg_net.OutOfTime)):
        return _error(str(e))
    logger.error("Failed %s: %s", doing, e, exc_info=e)
    return _error(f"Error {doing}: {_vg_net.said(e)}")


def _whole_seconds(seconds: float) -> int:
    """A length in whole seconds, rounded up past a container's rounding."""
    return max(1, math.ceil(seconds - SECONDS_SLACK))


# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------

server = Server("video-gen")
TOOL_ARGS = ToolArgs()

_SAVE_PATH = {
    "type": "string",
    "description": (
        "Optional save location. Default: the workspace's `generated-assets/` "
        "folder. A bare file name lands there too; a relative path with a "
        "folder is joined under the workspace."
    ),
}
_PATHS = {"type": "array", "items": {"type": "string"}}


@server.list_tools()
async def list_tools() -> list[Tool]:
    return TOOL_ARGS.listed([
        Tool(
            name="generate_video",
            description=(
                "Generate an AI video. The MP4 is saved to the workspace and an "
                "inline player is shown to the user.\n\n"
                "omni-flash (default, Google's Gemini Omni Flash, the Google key): "
                "3 to 15 seconds with sound, 720p, or 1080p and 4k upscaled, 16:9 "
                "or 9:16. It takes a picture to animate (`image_path`) or up to 6 "
                "reference pictures (`reference_images`: people, places, objects), "
                "not both.\n\n"
                "seedance-2.5 (ByteDance's Seedance 2.5 through fal.ai, the fal.ai "
                "key): 4 to 30 seconds with sound, 480p to 4k. It makes a clip from "
                "references: up to 30 pictures, up to 10 clips (30 seconds in all) "
                "whose camera path and timing it follows, and up to 10 sounds (a "
                "voice to keep). The prompt names them @Image1, @Video1, @Audio1 in "
                "the order given. With reference clips, pass `reference_seconds`: "
                "their whole seconds together, measured first with video-tools' "
                "probe_media. `draft: true` makes a cheap 480p preview that "
                "`finish_video` turns into 1080p within 14 days. References are "
                "uploaded to fal.ai, where anyone with a link can open them for a "
                "day, and omni-flash's pictures go to Google, which stores them: use "
                "only faces and voices the person may use. A long call can take up to "
                "half an hour."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": (
                            "The shot: scene, subject, action, camera, timing, sound, style. "
                            "Give each reference one job, e.g. '@Video1 gives the camera path "
                            "and timing only'."
                        ),
                    },
                    "model": {
                        "type": "string",
                        "enum": list(MODELS),
                        "default": OMNI,
                        "description": "omni-flash (default) or seedance-2.5.",
                    },
                    "duration_seconds": {
                        "type": "integer",
                        "description": (
                            "Clip length in seconds. omni-flash: 3 to 15. seedance-2.5: 4 to 30, "
                            "the length of its camera reference when it has one."
                        ),
                    },
                    "aspect_ratio": {
                        "type": "string",
                        "enum": list(SEEDANCE_RATIOS),
                        "description": (
                            "omni-flash: 16:9 (default) or 9:16. seedance-2.5 also takes 21:9, "
                            "4:3, 1:1, 3:4 and auto (its default with references or a picture)."
                        ),
                    },
                    "resolution": {
                        "type": "string",
                        "enum": list(SEEDANCE_RESOLUTIONS),
                        "default": "720p",
                        "description": "Higher costs more. 480p is seedance-2.5 only.",
                    },
                    "image_path": {
                        "type": "string",
                        "description": "A picture to animate (the clip starts on it). Not with references.",
                    },
                    "reference_images": {**_PATHS, "description": "Reference pictures (PNG, JPEG or WebP)."},
                    "reference_videos": {**_PATHS, "description": (
                        "seedance-2.5: reference clips (mp4 or mov, 24 to 60 fps).")},
                    "reference_audio": {**_PATHS, "description": "seedance-2.5: reference sounds (mp3 or wav)."},
                    "reference_seconds": {
                        "type": "integer",
                        "description": "seedance-2.5 with reference_videos: their whole seconds together, rounded up.",
                    },
                    "draft": {
                        "type": "boolean",
                        "description": "seedance-2.5: a 480p draft to finish later with finish_video.",
                    },
                    "save_path": _SAVE_PATH,
                },
                "required": ["prompt", "duration_seconds"],
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
        Tool(
            name="generate_transition",
            description=(
                "Bridge two clips with an AI transition between the first clip's "
                "last frame and the second clip's first frame. Returns the bridge "
                "clip only: assemble the three with video-tools.\n\n"
                "omni-flash (default, the Google key): 3 to 10 seconds, 720p, 16:9 or "
                "9:16. seedance-2.5 (the fal.ai key): 4 to 30 seconds, 480p to 1080p, "
                "the frames' shape. For a creative bridge that watches both clips, "
                "call generate_video with model seedance-2.5 and both clips as "
                "reference_videos."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "video_a_path": {"type": "string",
                                     "description": "The first clip (the bridge starts on its last frame)."},
                    "video_b_path": {"type": "string",
                                     "description": "The second clip (the bridge ends on its first frame)."},
                    "duration_seconds": {
                        "type": "integer",
                        "description": "Bridge length. omni-flash: 3 to 10. seedance-2.5: 4 to 30.",
                    },
                    "prompt": {"type": "string", "description": "Optional style for the bridge's motion."},
                    "model": {"type": "string", "enum": list(MODELS), "default": OMNI,
                              "description": "omni-flash (default) or seedance-2.5."},
                    "aspect_ratio": {"type": "string", "enum": list(OMNI_RATIOS), "default": "16:9",
                                     "description": "omni-flash: the clips' orientation, 9:16 for vertical."},
                    "resolution": {"type": "string", "enum": list(EDIT_RESOLUTIONS), "default": "720p",
                                   "description": "seedance-2.5 only. omni-flash bridges are 720p."},
                    "save_path": _SAVE_PATH,
                },
                "required": ["video_a_path", "video_b_path", "duration_seconds"],
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
        Tool(
            name="edit_video",
            description=(
                "Edit a clip with a text instruction on Seedance 2.5 (the fal.ai key): "
                "add or remove objects, restyle, relight, change wardrobe or setting. "
                "The clip is 1.8 to 30 seconds, mp4 or mov, 24 to 60 fps; cut a longer "
                "one with video-tools first. The edit keeps the clip's length. The clip "
                "is uploaded to fal.ai, where anyone with a link can open it for a day."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "video_path": {"type": "string", "description": "The clip to edit."},
                    "prompt": {
                        "type": "string",
                        "description": "The edit (e.g. 'remove the traffic cones', 'make it golden hour').",
                    },
                    "duration_seconds": {
                        "type": "integer",
                        "description": "The clip's whole seconds, rounded up (video-tools' probe_media).",
                    },
                    "reference_images": {**_PATHS, "description": (
                        "Pictures the edit may use, named @Image1 and on.")},
                    "model": {"type": "string", "enum": [SEEDANCE], "default": SEEDANCE,
                              "description": "Every edit runs on seedance-2.5."},
                    "resolution": {"type": "string", "enum": list(EDIT_RESOLUTIONS), "default": "720p",
                                   "description": "Higher costs more."},
                    "save_path": _SAVE_PATH,
                },
                "required": ["video_path", "prompt", "duration_seconds"],
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
        Tool(
            name="finish_video",
            description=(
                "Finish a Seedance 2.5 draft at 1080p: the same clip, made again at full "
                "quality, billed at the 1080p rate. A draft finishes within 14 days, "
                "with the fal.ai account that made it. A draft made from reference "
                "clips is best finished within a day, while its uploads last. The "
                "draft's details file sits beside it; the new clip is saved as a new "
                "file."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "draft_path": {"type": "string", "description": "The draft clip generate_video saved."},
                    "duration_seconds": {"type": "integer", "description": (
                        "The draft's seconds, as it was made (its details file names them).")},
                    "reference_seconds": {
                        "type": "integer",
                        "description": "The draft's reference_seconds, when it was made from reference clips.",
                    },
                    "save_path": _SAVE_PATH,
                },
                "required": ["draft_path", "duration_seconds"],
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
        Tool(
            name="fetch_video",
            description=(
                "Fetch a Seedance 2.5 clip by the request id an earlier answer named, when that "
                "call ended before it saved the clip (its wait ran out, the call was cut, the "
                "download failed). A finished clip is downloaded and saved with no new job and "
                "no charge; a running job is said to be running. With no request_id it lists "
                "the jobs whose clip was never saved, for a call that was cut and answered "
                "nothing. fal keeps a clip for a day after it is made. Fetch before you make a "
                "clip again."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": (
                        "The request id the earlier answer named. Left out: the list of open jobs.")},
                    "save_path": _SAVE_PATH,
                },
            },
            annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
        ),
    ])


@server.call_tool(validate_input=False)
async def call_tool(name: str, arguments: dict) -> list[TextContent] | CallToolResult:
    arguments, refusal = TOOL_ARGS.check(name, arguments)
    if refusal is not None:
        return refusal
    handler = {"generate_video": _handle_generate, "generate_transition": _handle_transition,
               "edit_video": _handle_edit, "finish_video": _handle_finish}.get(name)
    if handler is not None:
        return await _as_job(name, arguments, handler)
    if name == "fetch_video":
        return await _handle_fetch(arguments)
    return _error(f"Unknown tool: {name}")


# ---------------------------------------------------------------------------
# The call as a job
# ---------------------------------------------------------------------------

def _job_title(name: str, args: dict) -> str:
    """What the chat's badge and line call the job."""
    if name == "finish_video":
        return "Seedance 2.5 clip at 1080p"
    if name == "generate_transition":
        return "Bridge clip"
    if name == "edit_video":
        return "Edited clip"
    label = "Seedance 2.5" if args.get("model") == SEEDANCE else "Omni Flash"
    return f"{label} clip, {args.get('duration_seconds') or 8} seconds"


def _vendor(name: str, args: dict) -> str:
    return "fal" if name in ("finish_video", "edit_video") or args.get("model") == SEEDANCE else "Google"


async def _as_job(name: str, args: dict, handler) -> list[TextContent] | CallToolResult:
    """A paid call as a job where a chat can take its result: it hands its
    work on near the caller's wait and the job keeps ``JOB_SECONDS``. With no
    job the call keeps its own deadline, inside its caller's wait."""
    job = await ToolJob.open(mcp="video-gen-mcp", tool=name, arguments=args,
                             title=_job_title(name, args), declared_s=DECLARED_SECONDS)
    seconds = JOB_SECONDS if job.id else min(CALL_SECONDS, job.call_deadline_s or CALL_SECONDS)

    async def work():
        _call_job.set((job, seconds))
        return await handler(args)

    def ended(own: bool) -> None:
        # A record goes only when its clip was saved and that end was the
        # job's own, or when fal made nothing. Any other stays its day, so a
        # fetch finds the clip, keeps a draft's details and counts the work
        # of a job that ended uncounted.
        for request_id in _job_records.pop(job.id, []):
            if request_id in _made_nothing or (own and _read_job(request_id).get("saved")):
                _drop_job(request_id)
            _made_nothing.discard(request_id)
    handed_on = _answer(HANDED_ON, f"The clip is being made at {_vendor(name, args)}. It comes to this "
                                   "chat when it is ready, so do not ask for it again.")
    return await job.run(work(), handed_on=handed_on, hand_on_after_s=HAND_ON_AFTER_SECONDS, on_end=ended,
                         noun="video")


def _job_of_call() -> ToolJob | None:
    """The job the work runs for, None where no job opened."""
    current = _call_job.get()
    return current[0] if current is not None and current[0].id else None


def _job_words() -> dict:
    """What a request held open tells the call's job: that it went out, and
    what it made (the shared job helper's rule for a stopped work)."""
    job = _job_of_call()
    return {"on_sent": job.sent, "on_made": job.made} if job is not None else {}


def _call_seconds() -> float:
    """The deadline of the call or the job this work runs for."""
    current = _call_job.get()
    return current[1] if current is not None else CALL_SECONDS


# ---------------------------------------------------------------------------
# Proxy hooks
# ---------------------------------------------------------------------------

async def _hook_post(endpoint: str, payload: dict, *, read_timeout: float = PLAYER_SECONDS) -> bool:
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


async def _push_video_player(file_path: str, title: str) -> bool:
    """Render an inline video player in the chat for the saved file. The proxy
    resolves the path and serves it with Range support (same flow as
    display-mcp's display_video)."""
    return await _hook_post("/v1/hooks/media", {
        "source": file_path,
        "media_kind": "video",
        "title": title,
        "caption": "",
        "poster": "",
    })


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

def _get_save_path(save_path: str | None, prefix: str) -> str:
    """Where a video is saved, under VIDEO_SAVE_DIR (``_path_guard``)."""
    return _path_guard.save_path(VIDEO_SAVE_DIR, save_path, ext="mp4", prefix=prefix,
                                 root_name="VIDEO_SAVE_DIR")


def _save_refusal() -> CallToolResult | None:
    """Asked before any paid call (``_path_guard.save_refusal``)."""
    refused = _path_guard.save_refusal(VIDEO_SAVE_DIR)
    return _error(refused) if refused else None


def _free_path(path: str) -> str:
    """``path``, numbered until no file has it."""
    return next(p for p in _numbered(path) if not os.path.exists(p))


def _finish_day() -> str:
    """The last day a draft made now can be finished."""
    return (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=DRAFT_DAYS)).date().isoformat()


def _write_draft_file(clip_path: str, draft_id: str, duration: int, reference_seconds: int) -> str:
    """The draft's details beside its clip; returns the last day it finishes."""
    made = datetime.datetime.now(datetime.timezone.utc)
    finish_by = _finish_day()
    Path(_draft_file(clip_path)).write_text(json.dumps({
        "model": SEEDANCE,
        "draft_id": draft_id,
        "duration_seconds": duration,
        "reference_seconds": reference_seconds,
        "made_at": made.isoformat(timespec="seconds"),
        "finish_by": finish_by,
    }, indent=1))
    return finish_by


# ---------------------------------------------------------------------------
# Reading the files a call sends
# ---------------------------------------------------------------------------

@dataclass
class _Files:
    """The files a call sends, each with what it holds, checked."""
    pictures: list[tuple[str, _vg_media.Probe]] = field(default_factory=list)
    clips: list[tuple[str, _vg_media.Probe]] = field(default_factory=list)
    sounds: list[tuple[str, _vg_media.Probe]] = field(default_factory=list)

    def clip_seconds(self) -> float:
        return sum(p.seconds for _, p in self.clips)

    def sound_seconds(self) -> float:
        return sum(p.seconds for _, p in self.sounds)

    def mapping(self) -> str:
        """The names the prompt uses, in order: "@Image1 a.png, @Video1 b.mp4"."""
        parts = [f"@Image{i} {os.path.basename(p)}" for i, (p, _) in enumerate(self.pictures, 1)]
        parts += [f"@Video{i} {os.path.basename(p)}" for i, (p, _) in enumerate(self.clips, 1)]
        parts += [f"@Audio{i} {os.path.basename(p)}" for i, (p, _) in enumerate(self.sounds, 1)]
        return ", ".join(parts)


# The list arguments and what each may hold.
_LISTS = {
    "reference_images": (MAX_PICTURES, "pictures"),
    "reference_videos": (MAX_CLIPS, "clips"),
    "reference_audio": (MAX_SOUNDS, "sounds"),
}


def _paths(args: dict, name: str) -> list[str]:
    return [p.strip() for p in (args.get(name) or [])]


def _lists_problem(args: dict) -> str | None:
    """Why a call's lists of files cannot be taken, else None. Every entry is
    priced as it was sent, so a blank one is refused and never dropped."""
    for name, (most, what) in _LISTS.items():
        given = args.get(name) or []
        if not all(isinstance(p, str) and p.strip() for p in given):
            return f"{name} holds an entry that names no file. Take it out."
        if len(given) > most:
            return f"{name} takes {most} {what} at most (got {len(given)})."
    return None


async def _read(path: str) -> tuple[_vg_media.Probe, int] | str:
    """What the file holds and its size, or the sentence that refuses it."""
    if not await asyncio.to_thread(os.path.isfile, path):
        return f"file not found: {path}"
    try:
        found = await _vg_media.probe(path)
    except RuntimeError as e:
        return f"{os.path.basename(path)} could not be read: {e}."
    found.size = await asyncio.to_thread(os.path.getsize, path)
    return found, found.size


def _clip_problem(name: str, clip: _vg_media.Probe) -> str | None:
    """Why fal would refuse a reference or edited clip, before it is uploaded."""
    if not CLIP_MIN_SECONDS <= clip.seconds <= CLIP_MAX_SECONDS:
        return f"{name} is {clip.seconds:.1f} seconds: a clip runs {CLIP_MIN_SECONDS} to {CLIP_MAX_SECONDS} seconds."
    if not (CLIP_MIN_SIDE <= clip.width <= CLIP_MAX_SIDE and CLIP_MIN_SIDE <= clip.height <= CLIP_MAX_SIDE):
        return (f"{name} is {clip.width}x{clip.height}: each side runs "
                f"{CLIP_MIN_SIDE} to {CLIP_MAX_SIDE} pixels.")
    if not CLIP_MIN_RATIO <= clip.width / clip.height <= CLIP_MAX_RATIO:
        return (f"{name} is too wide or too tall: its width is "
                f"{CLIP_MIN_RATIO} to {CLIP_MAX_RATIO} times its height.")
    if not CLIP_MIN_FPS <= clip.fps <= CLIP_MAX_FPS:
        return (f"{name} runs at {clip.fps:g} frames a second: Seedance takes 24 to 60. "
                "Convert it with video-tools first.")
    return None


def _megabytes(size: int) -> str:
    return f"{size / 1024 / 1024:.0f} MB"


async def _read_files(pictures: list[str], clips: list[str], sounds: list[str]) -> _Files | str:
    """Every file checked by what it holds, or the sentence that refuses the
    first that fails. Nothing is uploaded before every file passed."""
    out = _Files()
    for path in pictures:
        read = await _read(path)
        if isinstance(read, str):
            return read
        found, size = read
        if found.kind != _vg_media.PICTURE:
            return f"{os.path.basename(path)} is not a picture: send PNG, JPEG or WebP."
        if size > PICTURE_BYTES:
            return f"{os.path.basename(path)} is {_megabytes(size)}: a picture is {_megabytes(PICTURE_BYTES)} at most."
        out.pictures.append((path, found))
    for path in clips:
        read = await _read(path)
        if isinstance(read, str):
            return read
        found, size = read
        if found.kind != _vg_media.VIDEO:
            return f"{os.path.basename(path)} is not a video clip: send mp4 or mov."
        if size > CLIP_BYTES:
            return (f"{os.path.basename(path)} is {_megabytes(size)}: a clip is "
                    f"{_megabytes(CLIP_BYTES)} at most. Compress it with video-tools first.")
        problem = _clip_problem(os.path.basename(path), found)
        if problem:
            return problem
        out.clips.append((path, found))
    for path in sounds:
        read = await _read(path)
        if isinstance(read, str):
            return read
        found, size = read
        if found.kind != _vg_media.AUDIO:
            return f"{os.path.basename(path)} is not a sound Seedance takes: send mp3 or wav."
        if size > SOUND_BYTES:
            return f"{os.path.basename(path)} is {_megabytes(size)}: a sound is {_megabytes(SOUND_BYTES)} at most."
        if not CLIP_MIN_SECONDS <= found.seconds <= CLIP_MAX_SECONDS:
            return (f"{os.path.basename(path)} is {found.seconds:.1f} seconds: a sound runs "
                    f"{CLIP_MIN_SECONDS} to {CLIP_MAX_SECONDS} seconds.")
        out.sounds.append((path, found))
    if out.clip_seconds() > CLIP_MAX_SECONDS:
        return f"the reference clips run {out.clip_seconds():.1f} seconds together: {CLIP_MAX_SECONDS} at most."
    if out.sound_seconds() > CLIP_MAX_SECONDS:
        return f"the reference sounds run {out.sound_seconds():.1f} seconds together: {CLIP_MAX_SECONDS} at most."
    total = sum(found.size for _, found in [*out.pictures, *out.clips, *out.sounds])
    if total > CALL_UPLOAD_BYTES:
        return f"the files come to {_megabytes(total)}: one call sends {_megabytes(CALL_UPLOAD_BYTES)} at most."
    return out


async def _upload_all(items: list[tuple[str, _vg_media.Probe]]) -> list[str]:
    return [await _vg_fal.upload(FAL_API_KEY, path, found.mime, found.size) for path, found in items]


@contextlib.asynccontextmanager
async def _sending(deadline: _vg_net.Deadline):
    """Around a call's uploads: they share its deadline, and a submit that
    would have no time to be waited for never goes out."""
    late = _vg_net.OutOfTime("The files took too long to send, so nothing was made. Send fewer or smaller files.")
    try:
        async with asyncio.timeout(deadline.left() - DOWNLOAD_SECONDS):
            yield
    except TimeoutError:
        raise late from None
    if deadline.left() - DOWNLOAD_SECONDS < LEAST_WAIT_SECONDS:
        raise late


# A job's record, kept from the submit until the clip is saved or the job's
# end is known, so `fetch_video` can collect a clip a call never did (its wait
# ran out, the engine cut the call, the download failed) and write a draft's
# details. A hidden folder under the workspace, which a session can write: no
# address and no path is ever read from a record.
JOBS_DIR = ".video-jobs"
JOB_DAYS = 2
JOBS_LISTED = 30
_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{4,80}")


def _jobs_dir() -> str:
    """The records' folder, or "" when a link stands in its place."""
    folder = os.path.join(VIDEO_SAVE_DIR, JOBS_DIR)
    return "" if os.path.islink(folder) else folder


def _job_file(request_id: str) -> str:
    folder = _jobs_dir()
    return os.path.join(folder, f"{request_id}.json") if folder and _REQUEST_ID.fullmatch(request_id or "") else ""


def _keep_job(*, draft: bool = False, duration: int = 0, reference_seconds: int = 0):
    """The ``on_submit`` that writes a job's record once fal named it, best
    effort: a job without one is still fetched by its id."""
    def keep(request_id: str) -> None:
        path = _job_file(request_id)
        if not path:
            return
        record: dict = {"submitted_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
        current = _call_job.get()
        if current is not None and current[0].id:
            job = current[0]
            record["job"] = job.id
            _job_records.setdefault(job.id, []).append(request_id)
            job.note(f"fal may still make this clip. Collect it with fetch_video and the id {request_id}.")
            job.progress(message="Being made at fal")
        if draft:
            record |= {"draft": True, "duration_seconds": duration, "reference_seconds": reference_seconds}
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            Path(path).write_text(json.dumps(record))
        except OSError as e:
            logger.warning("A job's record was not written: %s", e)
    return keep


def _read_job(request_id: str) -> dict:
    path = _job_file(request_id)
    try:
        record = json.loads(Path(path).read_text()) if path else {}
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def _mark_saved(request_id: str, path: str) -> None:
    """A job's clip is saved: its record says where, for a fetch that comes
    before the platform took the job's end."""
    record = _read_job(request_id)
    file = _job_file(request_id)
    if not record or not file:
        return
    try:
        Path(file).write_text(json.dumps(record | {"saved": path}))
    except OSError as e:
        logger.warning("A job's record was not updated: %s", e)


def _drop_job(request_id: str) -> None:
    path = _job_file(request_id)
    if path:
        with contextlib.suppress(OSError):
            os.remove(path)


def _open_jobs() -> list[tuple[str, float]]:
    """(request id, when it was submitted) of every record, the newest first.
    A record older than JOB_DAYS goes: fal keeps a clip for a day."""
    folder = _jobs_dir()
    out: list[tuple[str, float]] = []
    with contextlib.suppress(OSError), os.scandir(folder or os.devnull) as entries:
        for entry in entries:
            request_id, ext = os.path.splitext(entry.name)
            if ext != ".json" or not _REQUEST_ID.fullmatch(request_id) or not entry.is_file(follow_symlinks=False):
                continue
            when = entry.stat(follow_symlinks=False).st_mtime
            if time.time() - when > JOB_DAYS * 86400:
                _drop_job(request_id)
            else:
                out.append((request_id, when))
    return sorted(out, key=lambda job: -job[1])


def _fetch_hint(request_id: str) -> str:
    if not _REQUEST_ID.fullmatch(request_id or ""):
        return ""
    return (f" Its request id is {request_id}. Fetch the clip with fetch_video and that id, free: fal keeps it for a"
            " day after it is made. Do not make the clip again before a fetch says there is none.")


async def _save_fal_clip(data: dict, path: str, request_id: str, deadline: _vg_net.Deadline) -> str:
    """Download the clip fal made and return its draft id (empty without a
    draft). fal billed it, so whatever fails here is ``Unsaved``, and the chat
    keeps the job's id and the draft's."""
    draft_id = str(data.get("draft_id") or "")
    video = data.get("video")
    video_url = str(video.get("url") or "") if isinstance(video, dict) else ""
    try:
        if not video_url:
            raise RuntimeError("its answer names no video")
        await _vg_net.download_to(video_url, path, deadline=deadline)
    except Exception as e:
        logger.warning("A clip of fal's was not saved", exc_info=True)
        draft = f" Its draft id is {draft_id}." if draft_id else ""
        raise _vg_net.Unsaved(f"fal made and billed the clip, and it could not be downloaded "
                              f"({_vg_net.said(e)}).{draft}", request_id) from e
    return draft_id


async def _run_fal(url: str, body: dict, what: str, path: str, deadline: _vg_net.Deadline, *,
                   draft: bool = False, duration: int = 0, reference_seconds: int = 0) -> str:
    """One fal job from submit to saved clip, its record kept between; returns
    what to say of a draft ("" without one)."""
    await asyncio.to_thread(_open_jobs)         # the records' age is looked at here
    job = _job_of_call()
    kept = _keep_job(draft=draft, duration=duration, reference_seconds=reference_seconds)
    submitted: list[str] = []

    def keep(request_id: str) -> None:
        submitted.append(request_id)
        kept(request_id)

    def stoppable(stop) -> None:
        async def asked() -> str:
            word = await stop()
            if word == _vg_fal.NOT_STARTED and submitted:
                _made_nothing.add(submitted[0])     # nothing to fetch: its record goes at the end
            return word
        assert job is not None
        job.sent(asked)
    try:
        data, request_id = await _vg_fal.run(
            FAL_API_KEY, url, body, what, deadline, keep=DOWNLOAD_SECONDS, on_submit=keep,
            on_sent=job.sent if job is not None else None, on_stoppable=stoppable if job is not None else None)
    except _vg_fal.JobEnded as e:
        await asyncio.to_thread(_drop_job, e.request_id)
        raise
    if job is not None:
        job.made()          # fal named the clip: a Stop during its download still counts it
        if draft and data.get("draft_id"):
            # The platform keeps the record of the call that made the draft: its
            # finish is priced by it, never by the details file a session writes.
            job.keep(str(data["draft_id"]), _finish_day())
    draft_id = await _save_fal_clip(data, path, request_id, deadline)
    note = await asyncio.to_thread(_keep_draft, path, draft_id, duration, reference_seconds) if draft else ""
    if job is not None:
        job.made(saved=path)
        # Kept, with where the clip is, until the platform took the job's end.
        await asyncio.to_thread(_mark_saved, request_id, path)
    else:
        await asyncio.to_thread(_drop_job, request_id)
    return note


def _keep_draft(path: str, draft_id: str, duration: int, reference_seconds: int) -> str:
    """Write a saved draft's details; the sentence about finishing it."""
    if not draft_id:
        return " fal gave the draft no id, so it cannot be finished."
    try:
        finish_by = _write_draft_file(path, draft_id, duration, reference_seconds)
    except OSError as e:
        logger.warning("A draft's details were not written: %s", e)
        return f" Draft id {draft_id}. Its details file could not be written, so finish_video cannot take it."
    return f" Draft id {draft_id}: finish it with finish_video by {finish_by}."


# ---------------------------------------------------------------------------
# generate_video
# ---------------------------------------------------------------------------

def _wrong_model_arguments(args: dict, model: str) -> str | None:
    """Why the arguments cannot go to ``model``, else None."""
    if model not in MODELS:
        return f"model must be one of {', '.join(MODELS)} (got {model})."
    if model == OMNI:
        for name in ("reference_videos", "reference_audio", "reference_seconds", "draft"):
            if args.get(name) not in (None, [], False):
                return f"{name} is for model seedance-2.5. Name that model, or leave {name} out."
    return None


def _seedance_arguments(args: dict, duration: int, has_image: bool, has_refs: bool,
                        has_clips: bool) -> str | None:
    if not SEEDANCE_MIN_SECONDS <= duration <= SEEDANCE_MAX_SECONDS:
        return (f"duration_seconds must be between {SEEDANCE_MIN_SECONDS} and "
                f"{SEEDANCE_MAX_SECONDS} for seedance-2.5 (got {duration}).")
    if has_image and has_refs:
        return ("image_path does not go with references on seedance-2.5. Pass the picture "
                "in reference_images and say in the prompt that the clip starts on it.")
    if has_clips and args.get("reference_seconds") is None:
        return ("reference_seconds is required with reference_videos: the clips' whole "
                "seconds together, rounded up. Measure them with video-tools' probe_media.")
    if args.get("reference_seconds") is not None and not has_clips:
        return "reference_seconds is only for reference_videos. Leave it out."
    return None


def _omni_arguments(duration: int, aspect_ratio: str, resolution: str, pictures: list[str],
                    has_image: bool) -> str | None:
    if not OMNI_MIN_SECONDS <= duration <= OMNI_MAX_SECONDS:
        return (f"duration_seconds must be between {OMNI_MIN_SECONDS} and "
                f"{OMNI_MAX_SECONDS} for omni-flash (got {duration}).")
    if aspect_ratio not in OMNI_RATIOS:
        return f"omni-flash takes aspect_ratio 16:9 or 9:16 (got {aspect_ratio})."
    if resolution not in OMNI_RESOLUTIONS:
        return f"omni-flash takes resolution 720p, 1080p or 4k (got {resolution})."
    if len(pictures) > OMNI_MAX_PICTURES:
        return f"omni-flash takes {OMNI_MAX_PICTURES} reference pictures at most (got {len(pictures)})."
    if has_image and pictures:
        return "omni-flash takes a picture to animate (image_path) or reference pictures (reference_images), not both."
    return None


def _generate_refusal(args: dict, model: str, duration: int) -> str | CallToolResult | None:
    """Why this call cannot be made, before any file is read, else None."""
    problem = _wrong_model_arguments(args, model) or _lists_problem(args)
    if problem:
        return problem
    image = bool((args.get("image_path") or "").strip())
    pictures, clips, sounds = (_paths(args, name) for name in _LISTS)
    if model == SEEDANCE:
        problem = _seedance_arguments(args, duration, image, bool(pictures or clips or sounds), bool(clips))
        # Only a call Omni could take too names it.
        simple = not (clips or sounds or args.get("draft") is True) and duration <= OMNI_MAX_SECONDS
        missing = None if FAL_API_KEY else _unavailable(
            "Seedance 2.5 (fal.ai)", "FAL_API_KEY", other=OMNI if simple and GOOGLE_AI_API_KEY else "")
    else:
        problem = _omni_arguments(duration, args.get("aspect_ratio") or "16:9", args.get("resolution") or "720p",
                                  pictures, image)
        missing = None if GOOGLE_AI_API_KEY else _unavailable(
            "Google AI", "GOOGLE_AI_API_KEY", other=SEEDANCE if FAL_API_KEY else "")
    return problem or missing or _save_refusal()


async def _handle_generate(args: dict) -> list[TextContent] | CallToolResult:
    deadline = _vg_net.Deadline(_call_seconds())
    prompt = (args.get("prompt") or "").strip()
    if not prompt:
        return _error("prompt is required.")
    model = args.get("model") or OMNI
    duration = int(args["duration_seconds"])
    refused = _generate_refusal(args, model, duration)
    if refused:
        return _error(refused) if isinstance(refused, str) else refused
    seedance = model == SEEDANCE
    resolution = args.get("resolution") or "720p"
    draft = args.get("draft") is True
    image_path = (args.get("image_path") or "").strip()
    pictures, clips, sounds = (_paths(args, name) for name in _LISTS)

    files = await _read_files(([image_path] if image_path else []) + pictures, clips, sounds)
    if isinstance(files, str):
        return _error(files)
    image = files.pictures.pop(0) if image_path else None
    if clips:
        measured = _whole_seconds(files.clip_seconds())
        if args.get("reference_seconds") != measured:
            return _error(f"reference_seconds must be {measured}: the reference clips run "
                          f"{files.clip_seconds():.2f} seconds together (got {args.get('reference_seconds')}).")
    if not seedance:
        inline = sum(found.size for _, found in [*files.pictures, *([image] if image else [])])
        if inline > OMNI_PICTURE_BYTES:
            return _error(f"omni-flash takes {_megabytes(OMNI_PICTURE_BYTES)} of pictures in all. "
                          "Shrink them with file-tools' edit_image first.")

    aspect_ratio = args.get("aspect_ratio") or ("auto" if seedance and (image or pictures or clips or sounds) else "16:9")
    path = _get_save_path(args.get("save_path"), "video")
    claim = ""
    if draft:
        try:
            path, claim = _claim_draft(path)
        except OSError as e:
            return _error(f"the draft cannot be saved at {path}: {_vg_net.said(e)}.")
    label = MODEL_LABELS[model]
    note = ""
    try:
        if seedance:
            note = await _seedance_generate(prompt, duration, aspect_ratio, resolution, path, deadline,
                                            image=image, files=files, draft=draft,
                                            reference_seconds=args.get("reference_seconds") or 0)
        else:
            async def _bytes(p: str) -> bytes:
                return await asyncio.to_thread(Path(p).read_bytes)
            await _vg_omni.generate(
                GOOGLE_AI_API_KEY, prompt, aspect_ratio, duration, resolution, path, deadline, keep=DOWNLOAD_SECONDS,
                image=(image[1].mime, await _bytes(image[0])) if image else None,
                pictures=[(found.mime, await _bytes(p)) for p, found in files.pictures], **_job_words(),
            )
    except Exception as e:  # noqa: BLE001  # _ended logs what it does not know
        return _ended(e, _FAL if seedance else _GOOGLE, "generating video")
    finally:
        if draft:
            _drop_claim(path, claim)

    played = await _push_video_player(path, f"{label}: {prompt[:80]}")
    shown = " Video player displayed to user." if played else ""
    mapping = files.mapping()
    # fal's picture route always takes the picture's own shape.
    shape = "the picture's shape" if seedance and image else aspect_ratio
    return _answer(
        f"Generated {duration}s video with {label} ({'draft, 480p' if draft else resolution}, {shape}"
        f"{', from image' if image else ''}).",
        (f"{mapping}. " if mapping else "") + f"Saved to: {path}.{note}{shown}",
    )


async def _seedance_generate(prompt: str, duration: int, aspect_ratio: str, resolution: str, path: str,
                             deadline: _vg_net.Deadline, *, image, files: _Files, draft: bool,
                             reference_seconds: int) -> str:
    """Upload what the call sends, run the Seedance route that takes it, save
    the clip at ``path``, and return what to say of a draft ("" without one)."""
    # fal makes every draft at 480p, whatever resolution says.
    body: dict = {"prompt": prompt, "duration": str(duration), "resolution": "480p" if draft else resolution,
                  "generate_audio": True}
    async with _sending(deadline):
        if files.pictures or files.clips or files.sounds:
            url = _vg_fal.SEEDANCE_REFERENCE_URL
            body["aspect_ratio"] = aspect_ratio
            if files.pictures:
                body["image_urls"] = await _upload_all(files.pictures)
            if files.clips:
                body["video_urls"] = await _upload_all(files.clips)
            if files.sounds:
                body["audio_urls"] = await _upload_all(files.sounds)
        elif image:
            # fal: the picture route always takes the picture's own shape.
            url = _vg_fal.SEEDANCE_IMAGE_URL
            body["image_url"] = (await _upload_all([image]))[0]
        else:
            url = _vg_fal.SEEDANCE_TEXT_URL
            body["aspect_ratio"] = aspect_ratio
    if draft:
        body["draft"] = True
    return await _run_fal(url, body, "Seedance 2.5", path, deadline, draft=draft, duration=duration,
                          reference_seconds=reference_seconds)


# ---------------------------------------------------------------------------
# generate_transition
# ---------------------------------------------------------------------------

def _transition_arguments(model: str, duration: int, resolution: str) -> str | None:
    if model == OMNI:
        if not OMNI_MIN_SECONDS <= duration <= OMNI_TRANSITION_MAX_SECONDS:
            return (f"duration_seconds must be between {OMNI_MIN_SECONDS} and "
                    f"{OMNI_TRANSITION_MAX_SECONDS} for omni-flash (got {duration}).")
        if resolution != "720p":
            return "omni-flash bridges are 720p. Leave resolution out, or use seedance-2.5."
    elif not SEEDANCE_MIN_SECONDS <= duration <= SEEDANCE_MAX_SECONDS:
        return (f"duration_seconds must be between {SEEDANCE_MIN_SECONDS} and "
                f"{SEEDANCE_MAX_SECONDS} for seedance-2.5 (got {duration}).")
    return None


async def _handle_transition(args: dict) -> list[TextContent] | CallToolResult:
    deadline = _vg_net.Deadline(_call_seconds())
    video_a = (args.get("video_a_path") or "").strip()
    video_b = (args.get("video_b_path") or "").strip()
    if not video_a or not video_b:
        return _error("video_a_path and video_b_path are required.")
    model = args.get("model") or OMNI
    if model not in MODELS:
        return _error(f"model must be one of {', '.join(MODELS)} (got {model}).")
    duration = int(args["duration_seconds"])
    style = (args.get("prompt") or "").strip()
    aspect_ratio = args.get("aspect_ratio") or "16:9"
    resolution = args.get("resolution") or "720p"
    problem = _transition_arguments(model, duration, resolution)
    if problem:
        return _error(problem)
    if model == OMNI and not GOOGLE_AI_API_KEY:
        return _unavailable("Omni Flash transitions (Google AI)", "GOOGLE_AI_API_KEY",
                            other=SEEDANCE if FAL_API_KEY else "")
    if model == SEEDANCE and not FAL_API_KEY:
        return _unavailable("Seedance 2.5 transitions (fal.ai)", "FAL_API_KEY",
                            other=OMNI if GOOGLE_AI_API_KEY else "")
    refused = _save_refusal()
    if refused:
        return refused
    for p in (video_a, video_b):
        read = await _read(p)
        if isinstance(read, str):
            return _error(read)
        if read[0].kind != _vg_media.VIDEO:
            return _error(f"{os.path.basename(p)} is not a video clip: send mp4 or mov.")

    path = _get_save_path(args.get("save_path"), "transition")
    label = MODEL_LABELS[model]
    prompt = TRANSITION_BASE_PROMPT + TRANSITION_FRAMES_PROMPT + (f" {style}" if style else "")
    try:
        last_a = await _vg_media.extract_frame(video_a, "last")
        first_b = await _vg_media.extract_frame(video_b, "first")
        if model == OMNI:
            await _vg_omni.generate(GOOGLE_AI_API_KEY, prompt, aspect_ratio, duration, "720p", path, deadline,
                                    keep=DOWNLOAD_SECONDS, frames=(("image/png", last_a), ("image/png", first_b)),
                                    **_job_words())
        else:
            body = {"prompt": prompt, "duration": str(duration), "resolution": resolution, "generate_audio": True}
            async with _sending(deadline):
                body["image_url"] = await _vg_fal.upload_bytes(FAL_API_KEY, last_a, "image/png", "a_last.png")
                body["end_image_url"] = await _vg_fal.upload_bytes(FAL_API_KEY, first_b, "image/png", "b_first.png")
            await _run_fal(_vg_fal.SEEDANCE_IMAGE_URL, body, "Seedance 2.5 transition", path, deadline)
    except Exception as e:  # noqa: BLE001  # _ended logs what it does not know
        return _ended(e, _GOOGLE if model == OMNI else _FAL, "generating transition")

    played = await _push_video_player(path, f"Transition ({label})")
    shown = " Video player displayed to user." if played else ""
    return _answer(
        f"Generated {duration}s transition with {label}.",
        f"Saved to: {path}.{shown} This is the bridge clip only — assemble first clip + bridge + second "
        "clip with video-tools for the final sequence."
    )


# ---------------------------------------------------------------------------
# edit_video
# ---------------------------------------------------------------------------

async def _handle_edit(args: dict) -> list[TextContent] | CallToolResult:
    deadline = _vg_net.Deadline(_call_seconds())
    video_path = (args.get("video_path") or "").strip()
    prompt = (args.get("prompt") or "").strip()
    if not video_path or not prompt:
        return _error("video_path and prompt are required.")
    duration = int(args["duration_seconds"])
    resolution = args.get("resolution") or "720p"
    problem = _lists_problem(args)
    if problem:
        return _error(problem)
    pictures = _paths(args, "reference_images")
    if not FAL_API_KEY:
        return _unavailable("Seedance 2.5 edits (fal.ai)", "FAL_API_KEY")
    refused = _save_refusal()
    if refused:
        return refused
    files = await _read_files(pictures, [video_path], [])
    if isinstance(files, str):
        return _error(files)
    measured = _whole_seconds(files.clip_seconds())
    if duration != measured:
        return _error(f"duration_seconds must be {measured}: the clip runs "
                      f"{files.clip_seconds():.2f} seconds (got {duration}).")

    path = _get_save_path(args.get("save_path"), "edit")
    try:
        body: dict = {"prompt": prompt, "task": "editing", "resolution": resolution, "generate_audio": True}
        async with _sending(deadline):
            body["video_urls"] = await _upload_all(files.clips)
            if files.pictures:
                body["image_urls"] = await _upload_all(files.pictures)
        await _run_fal(_vg_fal.SEEDANCE_REFERENCE_URL, body, "Seedance 2.5 edit", path, deadline)
    except Exception as e:  # noqa: BLE001  # _ended logs what it does not know
        return _ended(e, _FAL, "editing video")

    played = await _push_video_player(path, f"Seedance 2.5 edit: {prompt[:80]}")
    shown = " Video player displayed to user." if played else ""
    pictures_named = _Files(pictures=files.pictures).mapping()
    return _answer(
        f"Edited {duration}s video with Seedance 2.5 ({resolution}).",
        (f"{pictures_named}. " if pictures_named else "") + f"Saved to: {path}.{shown}",
    )


# ---------------------------------------------------------------------------
# finish_video
# ---------------------------------------------------------------------------

def _whole(value) -> int:
    """A whole number a details file or a record holds, 0 for anything else."""
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def _a_drafts(record: dict) -> bool:
    """A record of a call that made a draft: any other (a job that took the
    draft's name first) is no record, and the finish reads the details file."""
    return record.get("tool") == "generate_video" and (record.get("arguments") or {}).get("draft") is True


def _recorded_draft(record: dict) -> dict:
    """A draft's facts as the platform recorded the call that made it."""
    made_with = record["arguments"]
    return {"model": made_with.get("model"), "draft_id": record.get("ref") or "",
            "duration_seconds": made_with.get("duration_seconds"),
            "reference_seconds": made_with.get("reference_seconds") or 0,
            "finish_by": record.get("keep_until") or ""}


def _draft_problem(info, duration: int, seconds: float, reference_seconds) -> str | None:
    """Why the draft cannot be finished with these arguments, else None."""
    if not isinstance(info, dict) or info.get("model") != SEEDANCE \
            or not isinstance(info.get("draft_id"), str) or not info["draft_id"]:
        return "its details file names no Seedance 2.5 draft."
    finish_by = str(info.get("finish_by") or "")
    if finish_by and datetime.datetime.now(datetime.timezone.utc).date().isoformat() > finish_by:
        return f"this draft could be finished until {finish_by}. Make it again."
    stored = _whole(info.get("duration_seconds"))
    if duration != stored:
        return f"duration_seconds must be {stored}, as the draft was made (got {duration})."
    if abs(seconds - stored) > CLIP_SLACK:
        return (f"the draft runs {seconds:.2f} seconds and its details file says {stored}: they are not one draft. "
                "Make it again.")
    references = _whole(info.get("reference_seconds"))
    if references and reference_seconds != references:
        return f"reference_seconds must be {references}, as the draft was made (got {reference_seconds})."
    if not references and reference_seconds is not None:
        return "this draft was made with no reference clips: leave reference_seconds out."
    return None


async def _length_note(path: str, duration: int) -> str:
    """What a finished clip's own length says of the seconds it was priced by."""
    try:
        seconds = (await _vg_media.probe(path)).seconds
    except RuntimeError:
        return ""
    if not seconds or abs(seconds - duration) <= CLIP_SLACK:
        return ""
    return (f" The finished clip runs {seconds:.2f} seconds and duration_seconds was {duration}: "
            "the cost counted for this call may be off.")


async def _handle_finish(args: dict) -> list[TextContent] | CallToolResult:
    deadline = _vg_net.Deadline(_call_seconds())
    draft_path = (args.get("draft_path") or "").strip()
    if not draft_path:
        return _error("draft_path is required.")
    read = await _read(draft_path)
    if isinstance(read, str):
        return _error(read)
    clip = read[0]
    if clip.kind != _vg_media.VIDEO:
        return _error(f"{os.path.basename(draft_path)} is not a video clip.")
    details = _draft_file(draft_path)
    if await asyncio.to_thread(_claim_age, details) is not None:
        return _error(f"{os.path.basename(draft_path)} was not finished being made: its call is still running, or it "
                      "was cut. Wait for it, or look with fetch_video and no id before you make the draft again.")
    try:
        info = json.loads(await asyncio.to_thread(Path(details).read_text))
    except (OSError, ValueError):
        return _error(f"The draft's details file ({os.path.basename(details)}) is not beside it, "
                      "so it cannot be finished. Make the draft again.")
    if isinstance(info, dict) and isinstance(info.get("draft_id"), str) and info["draft_id"]:
        record = await kept("video-gen-mcp", info["draft_id"])
        if record is not None and _a_drafts(record):
            info = _recorded_draft(record)
    duration = int(args["duration_seconds"])
    problem = _draft_problem(info, duration, clip.seconds, args.get("reference_seconds"))
    if problem:
        return _error(problem)
    if not FAL_API_KEY:
        return _unavailable("Seedance 2.5 (fal.ai)", "FAL_API_KEY")
    refused = _save_refusal()
    if refused:
        return refused

    stem, ext = os.path.splitext(draft_path)
    path = _get_save_path(args.get("save_path") or f"{stem}-1080p{ext}", "video")
    try:
        await _run_fal(_vg_fal.SEEDANCE_FINISH_URL, {"draft_id": info["draft_id"], "resolution": "1080p"},
                       "Finishing the draft", path, deadline)
    except httpx.HTTPStatusError as e:
        whose = (" A draft finishes only with the fal.ai account that made it."
                 if e.response.status_code in (401, 403, 404) else "")
        return _error(_api_error_message(*_FAL, e) + whose)
    except Exception as e:  # noqa: BLE001  # _ended logs what it does not know
        return _ended(e, _FAL, "finishing the draft")

    note = await _length_note(path, duration)
    played = await _push_video_player(path, "Seedance 2.5 at 1080p")
    shown = " Video player displayed to user." if played else ""
    return _answer(f"Finished the {duration}s draft at 1080p with Seedance 2.5.",
                   f"Saved to: {path}.{note}{shown}")


# ---------------------------------------------------------------------------
# fetch_video
# ---------------------------------------------------------------------------

def _jobs_answer(jobs: list[tuple[str, float]]) -> list[TextContent]:
    """The open jobs of the workspace: what a call that answered nothing left,
    and apart from them a clip saved after its job had ended, with where it
    is. Reads the records: on a thread."""
    if not jobs:
        return _answer("No job waits for its clip in this workspace.")
    shown = jobs[:JOBS_LISTED]
    saved = {request_id: str(_read_job(request_id).get("saved") or "") for request_id, _when in shown}
    rows = [f"{request_id}, submitted {datetime.datetime.fromtimestamp(when, datetime.timezone.utc):%Y-%m-%d %H:%M} UTC"
            for request_id, when in shown if not saved[request_id]]
    more = f" And {len(jobs) - JOBS_LISTED} older." if len(jobs) > JOBS_LISTED else ""
    said = []
    if rows:
        said.append("Jobs whose clip was never saved here: " + "; ".join(rows) + f".{more} Fetch one with its "
                    "request_id: the clip goes to save_path, or to the workspace's generated-assets folder.")
    kept = [f"{request_id} at {path}" for request_id, path in saved.items() if path]
    if kept:
        said.append("Clips saved here after their job ended: " + "; ".join(kept) + ". A fetch with the "
                    "request_id answers the saved file, with no new charge.")
    return _answer(" ".join(said))


async def _handle_fetch(args: dict) -> list[TextContent] | CallToolResult:
    deadline = _vg_net.Deadline(_call_seconds())
    refused = _save_refusal()
    if refused:
        return refused
    jobs = await asyncio.to_thread(_open_jobs)
    request_id = (args.get("request_id") or "").strip()
    if not request_id:
        return await asyncio.to_thread(_jobs_answer, jobs)
    if not _REQUEST_ID.fullmatch(request_id):
        return _error("request_id is the id an earlier answer named: letters, digits and dashes.")
    if not FAL_API_KEY:
        return _unavailable("Seedance 2.5 (fal.ai)", "FAL_API_KEY")
    # The id alone says where to ask: never a file.
    job = _vg_fal.built_job(request_id)
    record = await asyncio.to_thread(_read_job, request_id)
    saved = str(record.get("saved") or "")
    if saved and await asyncio.to_thread(os.path.isfile, saved):
        # Its job's own call saved it, and the job's end never reached the
        # platform: no second copy, and the job counts it now.
        done = _answer(f"Fetched the clip of job {request_id}, with no new charge.", f"Saved to: {saved}.")
        if record.get("job"):
            await collected(str(record["job"]), done)
        await asyncio.to_thread(_drop_job, request_id)
        return done
    draft = record.get("draft") is True
    path = _get_save_path(args.get("save_path"), "video")
    claimed = claim = ""
    try:
        state, why = await _vg_fal.status(FAL_API_KEY, job.status_url)
        if state in (_vg_fal.IN_QUEUE, _vg_fal.IN_PROGRESS):
            return _answer(f"Job {request_id} is still being made. Fetch it again in a few minutes.")
        if state != _vg_fal.COMPLETED:
            await asyncio.to_thread(_drop_job, request_id)
            if state == _vg_fal.UNKNOWN:
                return _error(f"fal knows no job {request_id} on this account. It keeps a job for a day, "
                              "and only for the account that made it.")
            return _error(f"Job {request_id} stopped without a clip ({why or state.lower() or 'no state'}).")
        data = await _vg_fal.answer(FAL_API_KEY, job.response_url)
        # A fetch never replaces a file.
        if draft:
            path, claim = _claim_draft(path, replace=False)
            claimed = path
        else:
            path = _free_path(path)
        draft_id = await _save_fal_clip(data, path, request_id, deadline)
    except httpx.HTTPStatusError as e:
        return _error(_api_error_message(*_FAL, e))
    except _vg_net.Unsaved as e:
        return _error(f"{e}{_fetch_hint(request_id)}")
    except Exception as e:
        logger.exception("Fetching a clip failed: %s", e)
        return _error(f"Error fetching the clip: {_vg_net.said(e)}")
    else:
        note = ""
        if draft:
            note = await asyncio.to_thread(_keep_draft, path, draft_id, _whole(record.get("duration_seconds")),
                                           _whole(record.get("reference_seconds")))
        elif draft_id:
            note = f" Its draft id is {draft_id}, but its details were not kept: make the draft again to finish it."
    finally:
        if draft and claimed:
            _drop_claim(claimed, claim)
    await asyncio.to_thread(_drop_job, request_id)
    played = await _push_video_player(path, "Seedance 2.5")
    shown = " Video player displayed to user." if played else ""
    done = _answer(f"Fetched the clip of job {request_id}, with no new charge.", f"Saved to: {path}.{note}{shown}")
    if record.get("job"):
        # The platform's job that made it ended uncounted (lost, cancelled,
        # stopped): its fee is counted now, once. Any other job answers no.
        await collected(str(record["job"]), done)
    return done


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())
    # The session ended: a job's work still running asks its vendor to stop.
    await close_all()


if __name__ == "__main__":
    asyncio.run(main())

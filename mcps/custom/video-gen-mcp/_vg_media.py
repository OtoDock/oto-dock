"""What a file holds, read by the bundled ffmpeg before anything is sent.

imageio-ffmpeg ships a static ffmpeg inside its wheel, so this works on local
sandboxes and paired computers alike. It ships no ffprobe: a file is read from
the banner ``ffmpeg -i`` prints. A file is judged by what it holds, never by
its name, so a file named like a picture that is not one never leaves the
machine.
"""

import asyncio
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

PROBE_TIMEOUT_SECONDS = 30
FRAME_TIMEOUT_SECONDS = 120
_BANNER_BYTES = 65536

# What a file can hold, as a Probe's kind says it.
PICTURE, VIDEO, AUDIO = "picture", "video", "audio"

# Codec → the type a vendor reads. Only these three pictures are sent, and only
# from a picture's own container: a sound's cover, a motion JPEG film and a
# script that names a picture hold the same codecs.
PICTURE_MIMES = {"png": "image/png", "mjpeg": "image/jpeg", "webp": "image/webp"}
_PICTURE_CONTAINERS = ("png_pipe", "jpeg_pipe", "webp_pipe", "image2")
_VIDEO_CONTAINER = "mp4"            # ffmpeg names mp4 and mov one format: "mov,mp4,m4a,3gp,3g2,mj2"
_AUDIO_CONTAINERS = {"mp3": "audio/mpeg", "wav": "audio/wav"}
# What ffmpeg may open at all, so a script or a playlist is never followed.
_CLIP_FORMATS = ("-format_whitelist", _VIDEO_CONTAINER)
_FORMATS = ("-format_whitelist", ",".join((_VIDEO_CONTAINER, *_AUDIO_CONTAINERS, *_PICTURE_CONTAINERS)))

_INPUT = re.compile(r"Input #0, (.+?), from ")
_QUICKTIME = re.compile(r"major_brand\s*: qt\b")
_DURATION = re.compile(r"Duration: (\d+):(\d\d):(\d\d(?:\.\d+)?)")
_VIDEO = re.compile(r"Stream #0:\d+\S*: Video: (\w+)[^\n]*?, (\d{2,5})x(\d{2,5})(?=[\s,\[])([^\n]*)")
_COVER = "(attached pic)"
_FPS = re.compile(r"(\d+(?:\.\d+)?) (?:fps|tbr)")
_AUDIO = re.compile(r"Stream #0:\d+\S*: Audio: (\w+)")


@dataclass
class Probe:
    """What a file holds. ``kind`` is PICTURE, VIDEO, AUDIO or ""."""
    kind: str = ""
    mime: str = ""
    seconds: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    has_audio: bool = False
    size: int = 0           # bytes on disk, set by the caller that measured it


def _ffmpeg() -> str:
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


def read_banner(banner: str) -> Probe:
    """A Probe from the banner ``ffmpeg -i <file>`` writes to stderr."""
    found = _INPUT.search(banner)
    if not found:
        return Probe()
    formats = found.group(1).split(",")
    seconds = 0.0
    duration = _DURATION.search(banner)
    if duration:
        h, m, s = duration.groups()
        seconds = int(h) * 3600 + int(m) * 60 + float(s)
    # A sound's cover is a video stream too: a clip has one that is no cover.
    video = next((m for m in _VIDEO.finditer(banner) if _COVER not in m.group(4)), None)
    has_audio = bool(_AUDIO.search(banner))
    for name, mime in _AUDIO_CONTAINERS.items():
        if name in formats and has_audio:
            return Probe(kind=AUDIO, mime=mime, seconds=seconds, has_audio=True)
    if not video:
        return Probe()
    codec, width, height, rest = video.group(1), int(video.group(2)), int(video.group(3)), video.group(4)
    if _VIDEO_CONTAINER in formats:
        fps = _FPS.search(rest)
        mime = "video/quicktime" if _QUICKTIME.search(banner) else "video/mp4"
        return Probe(kind=VIDEO, mime=mime, seconds=seconds, width=width, height=height,
                     fps=float(fps.group(1)) if fps else 0.0, has_audio=has_audio)
    if codec in PICTURE_MIMES and any(f in _PICTURE_CONTAINERS for f in formats):
        return Probe(kind=PICTURE, mime=PICTURE_MIMES[codec], width=width, height=height)
    return Probe()


async def probe(path: str) -> Probe:
    """What the file at ``path`` holds (an empty Probe for anything else)."""
    proc = await asyncio.create_subprocess_exec(
        _ffmpeg(), "-hide_banner", "-nostdin", *_FORMATS, "-i", path,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=PROBE_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise RuntimeError(f"reading {os.path.basename(path)} took too long") from exc
    finally:
        _end(proc)
    return read_banner(err[:_BANNER_BYTES].decode("utf-8", "replace"))


async def run_ffmpeg(args: list[str]) -> int:
    """Run the bundled ffmpeg with the given args; returns the exit code."""
    proc = await asyncio.create_subprocess_exec(
        _ffmpeg(), "-hide_banner", "-loglevel", "error", *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await asyncio.wait_for(proc.wait(), timeout=FRAME_TIMEOUT_SECONDS)
    except asyncio.TimeoutError as exc:
        raise RuntimeError("ffmpeg timed out extracting a frame") from exc
    finally:
        _end(proc)


def _end(proc: asyncio.subprocess.Process) -> None:
    """The process ends with its call: a timeout, a stopped turn."""
    if proc.returncode is None:
        proc.kill()


def _nonempty_file(path: str) -> bool:
    return os.path.isfile(path) and os.path.getsize(path) > 0


async def extract_frame(video_path: str, position: str) -> bytes:
    """Extract the first or last frame of a video as PNG bytes. Frames go to
    an OS temp dir — never the workspace, temp files must not hit file sync."""
    tmpdir = tempfile.mkdtemp(prefix="video-gen-frame-")
    out = os.path.join(tmpdir, "frame.png")
    try:
        if position == "first":
            await run_ffmpeg([*_CLIP_FORMATS, "-i", video_path, "-frames:v", "1", "-y", out])
        else:
            # Decode only the final window and keep overwriting one image —
            # the survivor is the last frame. Sub-second clips can yield
            # nothing in the window; fall back to a full decode.
            await run_ffmpeg([*_CLIP_FORMATS, "-sseof", "-0.5", "-i", video_path, "-update", "1", "-y", out])
            if not await asyncio.to_thread(_nonempty_file, out):
                await run_ffmpeg([*_CLIP_FORMATS, "-i", video_path, "-update", "1", "-y", out])
        if not await asyncio.to_thread(_nonempty_file, out):
            raise RuntimeError(
                f"could not extract the {position} frame of {os.path.basename(video_path)} — "
                "is it a valid video file?"
            )
        return await asyncio.to_thread(Path(out).read_bytes)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

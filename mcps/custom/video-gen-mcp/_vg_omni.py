"""Gemini Omni Flash through Google's Interactions API.

A synchronous interaction: Google documents the background mode only in
part. The video comes back inline (Google's ≈4 MB quirk) or as a file
of the Files API, polled until ``ACTIVE`` and then downloaded. Once Google's
answer names the clip it is made and billed, and nothing can fetch it later:
whatever fails from there is ``_vg_net.Unsaved``. The one request is the whole
job, so an answer that was lost after it went out is ``Unsaved`` too.
"""

import asyncio
import base64
import json
import logging
import re
from pathlib import Path
from urllib.parse import urlsplit

import httpx

import _vg_net

logger = logging.getLogger("video-gen")

OMNI_MODEL = "gemini-omni-1.2-flash"
GOOGLE_BASE = "https://generativelanguage.googleapis.com"
# Where the Google key may go: the manifest's exit entry for it names the same
# hosts (a test compares them). The key never follows a redirect elsewhere.
GOOGLE_KEY_HOSTS = ("generativelanguage.googleapis.com",)
# The synchronous call is held open for the whole generation.
SYNC_TIMEOUT = httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)


def headers(key: str) -> dict:
    return {"x-goog-api-key": key}


def key_for(key: str):
    """The function a download asks for each hop's headers: the Google key
    toward a host it is declared for and over HTTPS, nothing toward any other."""
    def _for(url: str) -> dict:
        parts = urlsplit(url)
        if parts.scheme == _vg_net.HTTPS and (parts.hostname or "") in GOOGLE_KEY_HOSTS:
            return headers(key)
        return {}
    return _for


def extract_video(data: dict) -> tuple[bytes | None, str]:
    """Pull the generated video out of an interaction response: inline base64
    or a file URI. Returns (bytes, "") or (None, uri)."""
    for step in data.get("steps") or []:
        for part in step.get("content") or []:
            mime = part.get("mime_type") or part.get("mimeType") or ""
            if part.get("data") and mime.startswith("video/"):
                return base64.b64decode(part["data"]), ""
            if part.get("uri") and (mime.startswith("video/") or "files/" in part["uri"]):
                return None, part["uri"]
    return None, ""


def _picture(mime: str, data: bytes) -> dict:
    return {"type": "image", "data": base64.b64encode(data).decode(), "mime_type": mime}


async def generate(key: str, prompt: str, aspect_ratio: str, duration: int, resolution: str,
                   target_path: str, deadline: "_vg_net.Deadline", *, keep: float,
                   image: tuple[str, bytes] | None = None,
                   frames: tuple[tuple[str, bytes], tuple[str, bytes]] | None = None,
                   pictures: list[tuple[str, bytes]] | None = None,
                   on_sent=None, on_made=None) -> None:
    """Make a video and save it at ``target_path``. The length and the
    resolution ride ``response_format``; a set duration wins over any length
    the prompt names. ``frames`` (first, last) asks for the video between two
    pictures: Google's interpolation, the two images ahead of the words as its
    example sends them, and no ``task`` (none names it). ``pictures`` are
    references (people, places, objects) ahead of the words, with no ``task``:
    Google says to try plain prompting first. ``image`` is the picture to
    animate, pinned to image-to-video so the model starts on it rather than
    taking it as a loose reference. ``on_sent()`` says the one request goes
    out, held open until Google answers: nothing can ask Google to stop it.
    ``on_made(saved="")`` says Google named the clip, and where it was saved
    (the shared job helper's rule for a stopped work)."""
    input_parts: list[dict] = [_picture(mime, data) for mime, data in (frames or ())]
    input_parts += [_picture(mime, data) for mime, data in (pictures or ())]
    input_parts.append({"type": "text", "text": prompt})
    body: dict = {
        "model": OMNI_MODEL,
        "input": input_parts,
        "response_format": {
            "type": "video", "aspect_ratio": aspect_ratio, "delivery": "uri",
            "duration": f"{duration}s", "resolution": resolution,
        },
        "background": False,
        # URI delivery REQUIRES the interaction to be stored ("store=true is
        # required when response format has video delivery set to URI");
        # inline delivery caps at ~4 MB, too small for real clips.
        "store": True,
        "stream": False,
    }
    if image:
        input_parts.append(_picture(*image))
        body["generation_config"] = {"video_config": {"task": "image_to_video"}}
    if deadline.left() <= keep:
        raise _vg_net.OutOfTime("The files took too long to read, so nothing was made.")
    if on_sent is not None:
        on_sent()
    try:
        async with asyncio.timeout(deadline.left() - keep), httpx.AsyncClient(timeout=SYNC_TIMEOUT) as client:
            resp = await client.post(f"{GOOGLE_BASE}/v1beta/interactions", headers=headers(key), json=body)
    except (TimeoutError, httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError) as e:
        raise _lost(_vg_net.said(e)) from e
    resp.raise_for_status()
    try:
        data = resp.json()
    except ValueError as e:
        raise _lost("it is no JSON") from e
    if not isinstance(data, dict):
        raise _lost("it is no answer about a clip")

    video_bytes, uri = extract_video(data)
    if not video_bytes and not uri:
        raise RuntimeError(f"Omni Flash returned no video: {json.dumps(data)[:300]}")
    if on_made is not None:
        on_made()
    try:
        if video_bytes:
            await asyncio.to_thread(Path(target_path).write_bytes, video_bytes)
        else:
            await _download(key, uri, target_path, deadline, keep)
        if on_made is not None:
            on_made(saved=target_path)
    except Exception as e:
        raise _vg_net.Unsaved(f"Google made the clip and billed it, but it could not be saved "
                              f"({_vg_net.said(e)}). A clip of Omni's cannot be fetched later, and making it "
                              "again is billed again.") from e


def _lost(why: str) -> _vg_net.Unsaved:
    return _vg_net.Unsaved(
        f"Gemini Omni Flash was asked, and Google's answer was lost ({why}). Google may have made the clip and billed "
        "it, and a clip of Omni's cannot be fetched later. Making it again is billed again.")


async def _download(key: str, uri: str, target_path: str, deadline: "_vg_net.Deadline", keep: float) -> None:
    """The clip Google named, once its file is ready, asked twice."""
    match = re.search(r"files/([^:/?]+)", uri)
    if match:
        file_name = f"files/{match.group(1)}"

        async def check():
            try:
                async with httpx.AsyncClient(timeout=_vg_net.REQUEST_SECONDS) as client:
                    r = await client.get(f"{GOOGLE_BASE}/v1beta/{file_name}", headers=headers(key))
                    r.raise_for_status()
                    state = r.json().get("state", "")
            except (httpx.HTTPError, ValueError):
                return None
            if state == "FAILED":
                raise RuntimeError("Google could not prepare its file")
            return True if state == "ACTIVE" else None

        await _vg_net.poll_until(check, "Google's file", deadline, keep=keep)
        if ":download" not in uri:
            uri = f"{GOOGLE_BASE}/v1beta/{file_name}:download?alt=media"
    try:
        await _vg_net.download_to(uri, target_path, deadline=deadline, key_for=key_for(key))
    except (httpx.HTTPError, RuntimeError):
        logger.warning("Google's clip is asked for once more", exc_info=True)
        await _vg_net.download_to(uri, target_path, deadline=deadline, key_for=key_for(key))

"""Live smoke test against the real video APIs — PAID calls (a few dollars).

Not part of any pytest suite. Run manually with whichever keys exist — each
section is skipped when its key is absent:

    cd mcps/custom/video-gen-mcp
    env GOOGLE_AI_API_KEY=... FAL_API_KEY=... \
        VIDEO_SAVE_DIR=/tmp/video-gen-smoke \
        venv/bin/python live_smoke.py

Google section: one 4s omni-flash generation and a 3s omni-flash transition
between two locally made test clips (it also runs the bundled ffmpeg's frame
extraction). fal section: one 4s seedance-2.5 draft from a reference clip,
finished at 1080p, and one 4s edit of a test clip. Approximate cost with both
keys set: about $9. Any 'Error:' output means a key or an integration is
broken.
"""

import asyncio
import os
import re
import subprocess
import sys

import imageio_ffmpeg

import server

# A refusal or a failure, and a clip the vendor made that was not saved.
FAILED = ("Error", "Not saved", "Invalid arguments")


def _make_test_clip(path: str, color: str, seconds: int = 3) -> None:
    """Synthesize a test clip with the bundled ffmpeg (no assets needed)."""
    subprocess.run(
        [imageio_ffmpeg.get_ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
         "-f", "lavfi", "-i", f"color=c={color}:s=640x360:d={seconds}:r=24",
         "-pix_fmt", "yuv420p", "-y", path],
        check=True,
    )


def _text(result) -> str:
    return result[0].text if isinstance(result, list) else result.content[0].text


def _saved_to(answer: str) -> str:
    """The clip an answer names: a draft may take a numbered name when its
    own is taken."""
    found = re.search(r"Saved to: (.+?\.mp4)", answer)
    return found.group(1) if found else ""


async def main() -> int:
    save_dir = os.environ.get("VIDEO_SAVE_DIR", "")
    if not save_dir:
        print("VIDEO_SAVE_DIR is not set", file=sys.stderr)
        return 2
    os.makedirs(save_dir, exist_ok=True)
    results = []

    clip_a = os.path.join(save_dir, "smoke_a.mp4")
    clip_b = os.path.join(save_dir, "smoke_b.mp4")
    _make_test_clip(clip_a, "steelblue", 4)
    _make_test_clip(clip_b, "darkorange")

    if os.environ.get("GOOGLE_AI_API_KEY"):
        for call in (
            server._handle_generate({
                "prompt": "A paper boat drifting across a calm pond at sunrise, gentle ripples, birdsong.",
                "duration_seconds": 4,
            }),
            server._handle_transition({"video_a_path": clip_a, "video_b_path": clip_b, "duration_seconds": 3}),
        ):
            results.append(_text(await call))
            print(results[-1])
    else:
        print("GOOGLE_AI_API_KEY not set — skipping omni-flash")

    if os.environ.get("FAL_API_KEY"):
        draft = await server._handle_generate({
            "prompt": "@Video1 gives the camera path only. A paper boat on a calm pond at sunrise.",
            "model": "seedance-2.5", "duration_seconds": 4, "draft": True,
            "reference_videos": [clip_a], "reference_seconds": 4, "save_path": "smoke_draft.mp4",
        })
        results.append(_text(draft))
        print(results[-1])
        if not results[-1].startswith(FAILED):
            finish = await server._handle_finish({
                "draft_path": _saved_to(results[-1]),
                "duration_seconds": 4, "reference_seconds": 4,
            })
            results.append(_text(finish))
            print(results[-1])
        edit = await server._handle_edit({
            "video_path": clip_a, "prompt": "Make it look like glittering deep water at night.",
            "duration_seconds": 4, "resolution": "480p",
        })
        results.append(_text(edit))
        print(results[-1])
    else:
        print("FAL_API_KEY not set — skipping seedance-2.5")

    if not results:
        print("No keys set — nothing was tested", file=sys.stderr)
        return 2
    return 1 if any(r.startswith(FAILED) for r in results) else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

"""What video-gen-mcp reads from a file before it sends it (``_vg_media``).

``read_banner`` is tested on banners the bundled ffmpeg printed for real files
(``fixtures/video_gen_banners.json``): a 23.976 fps mp4 with sound, a mov, an
mp3, a wav, a PNG, a JPEG, a WebP, a text file named like a picture, a motion
JPEG film, a script that names a picture, three sounds with a cover and a film with one. The
frame extraction's fallback is tested by stubbing ``run_ffmpeg``, and the last
tests run the real binary when the MCP's venv provides it.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests._paths import CUSTOM_MCPS, load_mcp_server

MCP_DIR = CUSTOM_MCPS / "video-gen-mcp"
BANNERS = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "video_gen_banners.json").read_text())


@pytest.fixture()
def media(monkeypatch, tmp_path):
    monkeypatch.setenv("VIDEO_SAVE_DIR", str(tmp_path))
    return load_mcp_server(MCP_DIR)._vg_media


@pytest.mark.parametrize("name, kind, mime, seconds, size, fps", [
    ("a.mp4", "video", "video/mp4", 3.2, (1280, 720), 23.98),
    ("b.mov", "video", "video/quicktime", 2.0, (640, 360), 30.0),
    ("c.mp3", "audio", "audio/mpeg", 2.53, (0, 0), 0.0),
    ("d.wav", "audio", "audio/wav", 2.0, (0, 0), 0.0),
    ("e.png", "picture", "image/png", 0.0, (800, 600), 0.0),
    ("f.jpg", "picture", "image/jpeg", 0.0, (800, 600), 0.0),
    ("g.webp", "picture", "image/webp", 0.0, (800, 600), 0.0),
    ("h.png", "", "", 0.0, (0, 0), 0.0),
    # The codecs of a picture in another container are no picture.
    ("i.avi", "", "", 0.0, (0, 0), 0.0),
    ("j.png", "", "", 0.0, (0, 0), 0.0),
    ("k.flac", "", "", 0.0, (0, 0), 0.0),
    ("l.mp3", "audio", "audio/mpeg", 2.04, (0, 0), 0.0),
    # A cover in a clip's container: a sound is no clip, a film with a cover is one.
    ("m.m4a", "", "", 0.0, (0, 0), 0.0),
    ("n.mp4", "video", "video/mp4", 2.0, (640, 360), 24.0),
])
def test_a_banner_says_what_the_file_holds(media, name, kind, mime, seconds, size, fps):
    found = media.read_banner(BANNERS[name])
    assert (found.kind, found.mime) == (kind, mime)
    assert found.seconds == pytest.approx(seconds)
    assert (found.width, found.height) == size
    assert found.fps == pytest.approx(fps)


def test_a_clip_with_sound_says_so(media):
    assert media.read_banner(BANNERS["a.mp4"]).has_audio
    assert not media.read_banner(BANNERS["b.mov"]).has_audio


def test_an_empty_banner_is_nothing(media):
    assert media.read_banner("") == media.Probe()


class TestFrames:
    def test_last_frame_falls_back_to_full_decode(self, media, monkeypatch, tmp_path):
        calls: list[list[str]] = []

        async def fake_run(args):
            calls.append(args)
            out = args[-1]
            if "-sseof" not in args:
                Path(out).write_bytes(b"PNG")  # noqa: ASYNC240  # a test's own temporary files
            return 0

        monkeypatch.setattr(media, "run_ffmpeg", fake_run)
        assert asyncio.run(media.extract_frame(str(tmp_path / "a.mp4"), "last")) == b"PNG"
        assert len(calls) == 2 and "-sseof" in calls[0] and "-sseof" not in calls[1]

    def test_an_unreadable_video_raises(self, media, monkeypatch, tmp_path):
        async def fake_run(args):
            return 1

        monkeypatch.setattr(media, "run_ffmpeg", fake_run)
        with pytest.raises(RuntimeError, match="could not extract the first frame"):
            asyncio.run(media.extract_frame(str(tmp_path / "a.mp4"), "first"))


class _Process:
    """A stand-in for an ffmpeg that never ends by itself."""

    def __init__(self, ends: bool):
        self.returncode: int | None = 0 if ends else None
        self.ends = ends
        self.killed = False

    async def communicate(self):
        await self.wait()
        return b"", b""

    async def wait(self):
        if not self.ends:
            await asyncio.sleep(60)
        return 0

    def kill(self):
        self.killed = True


class TestHowFfmpegIsStarted:
    """Held with no binary, so every environment holds it."""

    @pytest.fixture()
    def started(self, media, monkeypatch):
        starts: list[tuple[list[str], _Process]] = []
        ends = [True]

        async def start(exe, *args, **kw):
            proc = _Process(ends[0])
            starts.append((list(args), proc))
            return proc

        monkeypatch.setattr(media, "_ffmpeg", lambda: "ffmpeg")
        monkeypatch.setattr(media.asyncio, "create_subprocess_exec", start)
        return starts, ends

    @staticmethod
    def _formats(args: list[str]) -> set[str]:
        """The containers the start's one input may be, named before it."""
        before = args[:args.index("-i")]
        assert args.count("-i") == 1 and before.count("-format_whitelist") == 1
        return set(before[before.index("-format_whitelist") + 1].split(","))

    def test_a_read_names_every_container_it_may_open(self, media, started):
        starts, _ends = started
        asyncio.run(media.probe("/w/a.png"))
        ((args, _proc),) = starts
        assert self._formats(args) == {"mp4", "mp3", "wav", "png_pipe", "jpeg_pipe", "webp_pipe", "image2"}
        assert args[args.index("-i") + 1] == "/w/a.png" and "-nostdin" in args

    @pytest.mark.parametrize("position, count", [("first", 1), ("last", 2)])
    def test_every_frame_is_taken_from_a_clip_alone(self, media, started, position, count):
        starts, _ends = started
        with pytest.raises(RuntimeError, match="could not extract"):
            asyncio.run(media.extract_frame("/w/a.mp4", position))
        assert len(starts) == count, "the last frame's full decode too"
        assert all(self._formats(args) == {"mp4"} for args, _proc in starts)

    @pytest.mark.parametrize("call", [lambda m: m.probe("/w/a.png"), lambda m: m.run_ffmpeg(["-i", "/w/a.mp4"])],
                             ids=["a read", "a frame"])
    @pytest.mark.parametrize("how", ["its time is up", "its call is cancelled"])
    def test_the_process_ends_with_its_call(self, media, started, monkeypatch, call, how):
        starts, ends = started
        ends[0] = False
        monkeypatch.setattr(media, "PROBE_TIMEOUT_SECONDS", 0.05 if how == "its time is up" else 30)
        monkeypatch.setattr(media, "FRAME_TIMEOUT_SECONDS", 0.05 if how == "its time is up" else 30)

        async def main():
            task = asyncio.create_task(call(media))
            await asyncio.sleep(0.02)
            if how == "its call is cancelled":
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(RuntimeError):
                    await task

        asyncio.run(main())
        ((_args, proc),) = starts
        assert proc.killed

    def test_a_process_that_ended_is_left_alone(self, media, started):
        starts, _ends = started
        asyncio.run(media.probe("/w/a.png"))
        assert not starts[0][1].killed


class TestTheRealBinary:
    """Run in the tool's own environment: the proxy's has no imageio-ffmpeg."""

    @pytest.fixture()
    def ffmpeg(self):
        exe = pytest.importorskip("imageio_ffmpeg").get_ffmpeg_exe()
        if not shutil.which(exe) and not Path(exe).exists():
            pytest.skip("no ffmpeg binary")

        def run(*args):
            subprocess.run([exe, "-hide_banner", "-loglevel", "error", "-y", *map(str, args)], check=True, timeout=60)
        return run

    def test_a_clip_it_made(self, media, ffmpeg, tmp_path):
        clip = tmp_path / "c.mp4"
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=640x360:rate=30", "-t", "2", "-pix_fmt", "yuv420p", clip)
        found = asyncio.run(media.probe(str(clip)))
        assert (found.kind, found.width, found.height, found.fps) == ("video", 640, 360, 30.0)
        assert found.seconds == pytest.approx(2.0, abs=0.1)
        assert asyncio.run(media.extract_frame(str(clip), "last")).startswith(b"\x89PNG")
        assert asyncio.run(media.extract_frame(str(clip), "first")).startswith(b"\x89PNG")

    @pytest.mark.parametrize("name, mime", [("p.png", "image/png"), ("p.jpg", "image/jpeg"), ("p.webp", "image/webp")])
    def test_each_picture_it_made_whatever_its_name(self, media, ffmpeg, tmp_path, name, mime):
        picture = tmp_path / name
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=1", "-frames:v", "1", picture)
        for other in (picture, tmp_path / "no_ending", tmp_path / "wrong.png", tmp_path / "wrong.jpg"):
            other.write_bytes(picture.read_bytes())
            assert asyncio.run(media.probe(str(other))).mime == mime, other.name

    def test_a_script_beside_a_picture_is_never_opened(self, media, ffmpeg, tmp_path):
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=1", "-frames:v", "1", tmp_path / "p.png")
        script = tmp_path / "script.png"
        script.write_text("ffconcat version 1.0\nfile p.png\n")
        assert asyncio.run(media.probe(str(script))) == media.Probe()
        with pytest.raises(RuntimeError, match="could not extract"):
            asyncio.run(media.extract_frame(str(script), "first"))

    def test_a_sound_with_a_cover_is_no_clip(self, media, ffmpeg, tmp_path):
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=1", "-frames:v", "1", tmp_path / "p.png")
        sound = tmp_path / "song.m4a"
        ffmpeg("-f", "lavfi", "-i", "sine=duration=2", "-i", tmp_path / "p.png", "-map", "0:a", "-map", "1:v",
               "-c:a", "aac", "-c:v", "copy", "-disposition:v", "attached_pic", sound)
        assert asyncio.run(media.probe(str(sound))) == media.Probe()

    def test_a_motion_jpeg_film_is_no_picture(self, media, ffmpeg, tmp_path):
        film = tmp_path / "film.avi"
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=320x240:rate=10", "-t", "1", "-c:v", "mjpeg",
               "-pix_fmt", "yuvj420p", film)
        assert asyncio.run(media.probe(str(film))) == media.Probe()

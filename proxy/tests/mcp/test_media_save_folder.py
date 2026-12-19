"""The picture, music, speech and video tools ask whether their save folder takes a
write before any paid call. A button pressed by someone who may only read the
workspace, or who reaches no folder of the agent, runs those tools with a read
only workspace or none: the vendor is never paid for a file that cannot be
saved, and the person reads one plain sentence. A tool with prices says it as
an error result, which no engine counts.

Stand-in folders in the test's own temporary folder, every vendor call
stubbed to record that it ran.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from tests._paths import CUSTOM_MCPS, load_mcp_server
from tests.mcp.media_charge import charge, text_of

REFUSED = "Error: This session cannot save files here, so nothing was made."


def _png() -> bytes:
    """A picture the tool saves as it came: its name says PNG."""
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, format="PNG")
    return buf.getvalue()


PNG = _png()

pytestmark = pytest.mark.skipif(os.geteuid() == 0, reason="root writes a read only folder")


@pytest.fixture
def folders(tmp_path):
    """A read only workspace with its default subfolder, and a workspace that
    is not there at all under a read only parent (a press with no folder)."""
    readonly = tmp_path / "ro" / "workspace"
    (readonly / "generated-assets").mkdir(parents=True)
    missing = tmp_path / "none" / "workspace"
    missing.parent.mkdir()
    (tmp_path / "open").mkdir()
    for folder in (readonly / "generated-assets", readonly, missing.parent):
        folder.chmod(0o555)
    yield {"readonly": readonly, "missing": missing, "open": tmp_path / "open"}
    for folder in (readonly / "generated-assets", readonly, missing.parent):
        folder.chmod(0o755)


def _load(monkeypatch, name: str, env: dict):
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return load_mcp_server(CUSTOM_MCPS / name)


@pytest.mark.parametrize("where", ["readonly", "missing"])
def test_a_picture_is_never_paid_for_when_it_cannot_be_saved(monkeypatch, folders, where):
    mod = _load(monkeypatch, "image-gen-mcp", {"IMAGE_SAVE_DIR": str(folders[where]),
                                                "GOOGLE_AI_API_KEY": "g-test",
                                                "OPENAI_IMAGE_API_KEY": "o-test"})
    paid: list = []

    async def vendor(*a, **kw):
        paid.append(a)
        return [PNG]

    async def edit(*a, **kw):
        paid.append(a)
        return PNG

    async def quiet(*a, **kw):
        return True
    monkeypatch.setattr(mod, "_generate_nano_banana", vendor)
    monkeypatch.setattr(mod, "_generate_openai", vendor)
    monkeypatch.setattr(mod, "_edit_nano_banana", edit)
    monkeypatch.setattr(mod, "_edit_openai", edit)
    for helper in ("_push_generating", "_push_failed", "_push_image_preview", "_push_file_download"):
        monkeypatch.setattr(mod, helper, quiet)
    calls = [("generate_image", mod._handle_generate, {"prompt": "a cat"}),
             ("generate_image", mod._handle_generate, {"prompt": "a cat", "save_path": "pics/c.png",
                                                       "model": "gpt-image", "num_images": 2}),
             ("edit_image_ai", mod._handle_edit, {"image_path": str(Path(__file__)), "prompt": "brighter"})]
    for tool, handler, args in calls:
        result = asyncio.run(handler(dict(args)))
        assert text_of(result) == REFUSED
        assert charge(monkeypatch, "image-gen-mcp", tool, args, result) == (True, 0.0)
    assert paid == []


def test_a_picture_is_made_where_it_can_be_saved(monkeypatch, folders):
    mod = _load(monkeypatch, "image-gen-mcp", {"IMAGE_SAVE_DIR": str(folders["open"]),
                                                "GOOGLE_AI_API_KEY": "g-test"})

    async def vendor(*a, **kw):
        return [PNG]

    async def quiet(*a, **kw):
        return True
    monkeypatch.setattr(mod, "_generate_nano_banana", vendor)
    for helper in ("_push_generating", "_push_failed", "_push_image_preview", "_push_file_download"):
        monkeypatch.setattr(mod, helper, quiet)
    answer = text_of(asyncio.run(mod._handle_generate({"prompt": "a cat"})))
    assert answer.startswith("Generated 1 image(s)")
    assert list((folders["open"] / "generated-assets").iterdir())


def test_several_pictures_saved_into_a_folder_each_keep_their_kind(monkeypatch, folders):
    mod = _load(monkeypatch, "image-gen-mcp", {"IMAGE_SAVE_DIR": str(folders["open"]),
                                                "GOOGLE_AI_API_KEY": "g-test"})

    async def vendor(*a, **kw):
        return [PNG, PNG]

    async def quiet(*a, **kw):
        return True
    monkeypatch.setattr(mod, "_generate_nano_banana", vendor)
    for helper in ("_push_generating", "_push_failed", "_push_image_preview", "_push_file_download"):
        monkeypatch.setattr(mod, helper, quiet)
    answer = text_of(asyncio.run(mod._handle_generate({"prompt": "two cats", "num_images": 2,
                                                      "save_path": "pics/"})))
    assert answer.startswith("Generated 2 image(s)"), answer
    saved = sorted((folders["open"] / "pics").iterdir())
    assert len(saved) == 2 and all(p.name.startswith("generated_") and p.suffix == ".png" for p in saved)


@pytest.mark.parametrize("where", ["readonly", "missing"])
def test_music_is_never_paid_for_when_it_cannot_be_saved(monkeypatch, folders, where):
    mod = _load(monkeypatch, "music-gen-mcp", {"AUDIO_SAVE_DIR": str(folders[where]),
                                                "ELEVENLABS_API_KEY": "e-test"})
    paid: list = []

    async def vendor(path, body):
        paid.append(path)
        return b"ID3"
    monkeypatch.setattr(mod, "_eleven_post", vendor)
    for tool, handler, args in (("compose_music", mod._handle_compose, {"prompt": "a tune", "duration_seconds": 10}),
                                ("sound_effect", mod._handle_sfx, {"prompt": "a door"})):
        result = asyncio.run(handler(dict(args)))
        assert text_of(result) == REFUSED
        assert charge(monkeypatch, "music-gen-mcp", tool, args, result) == (True, 0.0)
    assert paid == []


def test_music_is_made_where_it_can_be_saved(monkeypatch, folders):
    mod = _load(monkeypatch, "music-gen-mcp", {"AUDIO_SAVE_DIR": str(folders["open"]),
                                                "ELEVENLABS_API_KEY": "e-test"})

    async def vendor(path, body):
        return b"ID3"

    async def player(*a, **kw):
        return True
    monkeypatch.setattr(mod, "_eleven_post", vendor)
    monkeypatch.setattr(mod, "_push_audio_player", player)
    assert "Saved to:" in text_of(asyncio.run(mod._handle_sfx({"prompt": "a door"})))


@pytest.mark.parametrize("where", ["readonly", "missing"])
def test_a_video_is_never_paid_for_when_it_cannot_be_saved(monkeypatch, folders, where):
    mod = _load(monkeypatch, "video-gen-mcp", {"VIDEO_SAVE_DIR": str(folders[where]),
                                                "GOOGLE_AI_API_KEY": "g-test", "FAL_API_KEY": "f-test"})
    paid: list = []

    async def vendor(*a, **kw):
        paid.append(a)
    for sibling, name in (("_vg_omni", "generate"), ("_vg_fal", "run"), ("_vg_fal", "upload"),
                          ("_vg_fal", "upload_bytes"), ("_vg_media", "probe"), ("_vg_media", "extract_frame")):
        monkeypatch.setattr(getattr(mod, sibling), name, vendor)
    clip = folders["open"] / "clip.mp4"
    clip.write_bytes(b"MP4" * 8)
    calls = [("generate_video", mod._handle_generate, {"prompt": "a wave", "model": "omni-flash",
                                                       "duration_seconds": 6}),
             ("generate_transition", mod._handle_transition, {"video_a_path": str(clip), "video_b_path": str(clip),
                                                              "model": "seedance-2.5", "duration_seconds": 5}),
             ("edit_video", mod._handle_edit, {"video_path": str(clip), "prompt": "rain",
                                               "duration_seconds": 3})]
    for tool, handler, args in calls:
        result = asyncio.run(handler(dict(args)))
        assert text_of(result) == REFUSED
        assert charge(monkeypatch, "video-gen-mcp", tool, args, result) == (True, 0.0)
    assert paid == []


@pytest.mark.parametrize("where", ["readonly", "missing"])
def test_speech_is_never_paid_for_when_it_cannot_be_saved(monkeypatch, folders, where):
    mod = _load(monkeypatch, "tts-mcp", {"AUDIO_SAVE_DIR": str(folders[where]),
                                          "PROXY_URL": "http://127.0.0.1:9", "PROXY_API_KEY": "k-test"})
    paid: list = []

    async def provider(method, path, **kw):
        paid.append(path)
    monkeypatch.setattr(mod, "_proxy_request", provider)
    result = asyncio.run(mod._handle_generate({"text": "Hello there"}))
    assert text_of(result) == REFUSED
    # No price row: the platform's audio route counts speech when it makes some.
    assert charge(monkeypatch, "tts-mcp", "generate_speech", {"text": "Hello there"}, result)[1] == 0.0
    assert paid == []


def test_speech_is_made_where_it_can_be_saved(monkeypatch, folders):
    import httpx

    mod = _load(monkeypatch, "tts-mcp", {"AUDIO_SAVE_DIR": str(folders["open"]),
                                          "PROXY_URL": "http://127.0.0.1:9", "PROXY_API_KEY": "k-test"})

    async def provider(method, path, **kw):
        return httpx.Response(200, content=b"RIFF", headers={"X-Audio-Seconds": "1"})

    async def player(*a, **kw):
        return True
    monkeypatch.setattr(mod, "_proxy_request", provider)
    monkeypatch.setattr(mod, "_push_audio_player", player)
    assert "Saved to:" in text_of(asyncio.run(mod._handle_generate({"text": "Hello there"})))

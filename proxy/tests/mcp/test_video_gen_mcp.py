"""Unit tests for video-gen-mcp: Gemini Omni Flash and Seedance 2.5.

The MCP code lives outside the proxy's import path; ``load_mcp_server``
imports it by file location, its ``_vg_*`` siblings by name. No vendor is
reached: the providers' entry points are stubbed, and what a file holds comes
from a stub of ``_vg_media.probe`` (the bundled ffmpeg lives only in the MCP's
own venv; ``test_video_gen_media.py`` reads real ffmpeg banners). The fal
client's requests on the wire are ``test_video_gen_fal.py``'s.
"""

from __future__ import annotations

import asyncio
import datetime
import json
import os
import sys
import time
from pathlib import Path

import httpx
import pytest

from services.mcp import mcp_cost_engine
from services.mcp.mcp_manifest_blocks import _parse_costs_block
from tests._paths import CUSTOM_MCPS, load_mcp_server

MCP_DIR = CUSTOM_MCPS / "video-gen-mcp"
ALL_KEYS = ("GOOGLE_AI_API_KEY", "FAL_API_KEY")
_S = "seedance-2.5"


def _import_server_with_env(monkeypatch, **env):
    """Re-import the server module after setting env vars (module-level
    constants snapshot at import time)."""
    for key in (*ALL_KEYS, "VIDEO_SAVE_DIR"):
        monkeypatch.delenv(key, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return load_mcp_server(MCP_DIR)


@pytest.fixture()
def mod(monkeypatch, tmp_path):
    """Server module with a workspace and both keys configured."""
    return _import_server_with_env(monkeypatch, VIDEO_SAVE_DIR=str(tmp_path),
                                   GOOGLE_AI_API_KEY="g-test", FAL_API_KEY="f-test")


@pytest.fixture()
def manifest():
    return json.loads((MCP_DIR / "manifest.json").read_text())


def _run(coro):
    """A handler's answer as (text, is_error)."""
    res = asyncio.run(coro)
    if isinstance(res, list):
        return res[0].text, False
    return res.content[0].text, bool(res.isError)


def _http_error(status: int) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://queue.fal.run/x")
    return httpx.HTTPStatusError("no", request=req,
                                 response=httpx.Response(status, json={"detail": "no"}, request=req))


class _Files:
    """Files in the workspace and what the stubbed probe says each holds."""

    def __init__(self, mod, monkeypatch, tmp_path):
        self.mod = mod
        self.tmp = tmp_path
        self.held: dict[str, object] = {}

        async def probe(path):
            return self.held.get(path, mod._vg_media.Probe())

        monkeypatch.setattr(mod._vg_media, "probe", probe)

    def add(self, name: str, kind: str = "", size: int = 64, **kw) -> str:
        path = self.tmp / name
        path.write_bytes(b"x" * size)
        mime = {"picture": "image/png", "video": "video/mp4", "audio": "audio/mpeg"}.get(kind, "")
        self.held[str(path)] = self.mod._vg_media.Probe(kind=kind, mime=mime, **kw)
        return str(path)

    def picture(self, name="look.png", **kw) -> str:
        return self.add(name, "picture", width=1024, height=1024, **kw)

    def clip(self, name="layout.mp4", seconds=10.04, fps=24.0, width=1280, height=720, **kw) -> str:
        return self.add(name, "video", seconds=seconds, fps=fps, width=width, height=height, **kw)

    def sound(self, name="voice.wav", seconds=5.0, **kw) -> str:
        return self.add(name, "audio", seconds=seconds, has_audio=True, **kw)


@pytest.fixture()
def files(mod, monkeypatch, tmp_path):
    return _Files(mod, monkeypatch, tmp_path)


class _Vendors:
    """Stubs for both providers, recording what each call sent."""

    def __init__(self, mod, monkeypatch):
        self.uploads: list[tuple[str, str, int]] = []
        self.frame_uploads: list[str] = []
        self.runs: list[tuple[str, dict, str]] = []
        self.omni: list[dict] = []
        self.records: list[str] = []
        self.before_download: list[str] = []
        self.answer: dict = {"video": {"url": "https://cdn.fal.test/out.mp4"}, "seed": 1}

        async def upload(key, path, mime, size):
            self.uploads.append((path, mime, size))
            return f"https://cdn.fal.test/{len(self.uploads)}"

        async def upload_bytes(key, data, mime, name):
            self.frame_uploads.append(name)
            return f"https://cdn.fal.test/{name}"

        async def run(key, url, body, what, deadline, *, keep, on_submit=None, on_sent=None, on_stoppable=None):
            self.runs.append((url, body, key))
            if on_submit is not None:
                on_submit("req-0001")
            self.records = sorted(p.name for p in (Path(mod.VIDEO_SAVE_DIR) / ".video-jobs").iterdir())
            return self.answer, "req-0001"

        async def download_to(url, path, *, deadline, key_for=None):
            self.before_download = sorted(p.name for p in Path(path).parent.iterdir())
            Path(path).write_bytes(b"MP4")  # noqa: ASYNC240  # a test's own temporary files

        async def omni(key, prompt, aspect_ratio, duration, resolution, target_path, deadline, **kw):
            self.omni.append({"key": key, "prompt": prompt, "aspect_ratio": aspect_ratio,
                              "duration": duration, "resolution": resolution, **kw})
            Path(target_path).write_bytes(b"MP4")  # noqa: ASYNC240  # a test's own temporary files

        async def frame(path, position):
            return f"{position}-frame".encode()

        async def player(file_path, title):
            return True

        monkeypatch.setattr(mod._vg_fal, "upload", upload)
        monkeypatch.setattr(mod._vg_fal, "upload_bytes", upload_bytes)
        monkeypatch.setattr(mod._vg_fal, "run", run)
        monkeypatch.setattr(mod._vg_net, "download_to", download_to)
        monkeypatch.setattr(mod._vg_omni, "generate", omni)
        monkeypatch.setattr(mod._vg_media, "extract_frame", frame)
        monkeypatch.setattr(mod, "_push_video_player", player)

    @property
    def called(self) -> bool:
        return bool(self.uploads or self.frame_uploads or self.runs or self.omni)


@pytest.fixture()
def vendors(mod, monkeypatch):
    return _Vendors(mod, monkeypatch)


# ───────────────────────────── the manifest ──────────────────────────────────


class TestManifest:
    def test_identity_and_server(self, manifest):
        assert manifest["name"] == "video-gen-mcp"
        assert manifest["version"] == "2.0.1"
        assert manifest["server"] == {
            "runtime": "python", "transport": "stdio", "command": "venv/bin/python",
            "args": ["server.py"],
            "tool_timeout_sec": 600,   # every engine waits this long; a longer call goes on as a job
        }

    def test_two_keys_both_secret_and_both_behind_the_exit(self, manifest):
        fields = manifest["instances"]["fields"]
        assert [f["key"] for f in fields] == list(ALL_KEYS)
        assert all(f["secret"] and f["input_type"] == "password" for f in fields)
        assert [e["key"] for e in manifest["credentials"]["exit"]] == list(ALL_KEYS)

    def test_the_google_key_goes_where_its_exit_entry_says(self, mod, manifest):
        google = next(e for e in manifest["credentials"]["exit"] if e["key"] == "GOOGLE_AI_API_KEY")
        assert tuple(google["hosts"]) == mod._vg_omni.GOOGLE_KEY_HOSTS

    def test_no_retired_model_key_or_host_is_left(self, manifest):
        text = "".join(p.read_text() for p in sorted(MCP_DIR.glob("*.py")))
        text += json.dumps(manifest) + (MCP_DIR / "skills" / "video-gen-usage" / "SKILL.md").read_text()
        for gone in ("veo", "Veo", "aleph", "Aleph", "runway", "Runway", "RUNWAY",
                     "seedance-2.0", "Seedance 2.0", "\"seedance\""):
            assert gone not in text, gone

    def test_explicit_assignment_and_meeting_exclusion(self, manifest):
        assert manifest["assignment_mode"] == "explicit"
        assert manifest["exclude_from"] == ["meeting"]
        assert manifest["path_env"] == {"VIDEO_SAVE_DIR": {"role": "workspace"}}

    def test_every_path_argument_is_declared(self, mod, manifest):
        """The platform translates and judges only the path arguments the
        manifest declares: one it does not know would reach the tool
        unjudged, and a list of them could send any file to fal."""
        tap = manifest["tool_arg_paths"]
        for tool in asyncio.run(mod.list_tools()):
            for name, spec in tool.inputSchema["properties"].items():
                is_list = spec.get("type") == "array" and spec.get("items", {}).get("type") == "string"
                if not (name.endswith("_path") or is_list):
                    continue
                key = f"{name}[*]" if is_list else name
                want = ({"mode": "write", "relative_anchor": "workspace:generated-assets"} if name == "save_path"
                        else {"mode": "read"})
                assert tap[tool.name].get(key) == want, (tool.name, key)

    def test_the_tools_are_listed(self, mod):
        names = [t.name for t in asyncio.run(mod.list_tools())]
        assert names == ["generate_video", "generate_transition", "edit_video", "finish_video", "fetch_video"]


# ───────────────────────────── prices ────────────────────────────────────────


@pytest.mark.parametrize("tool, args, price", [
    ("generate_video", {"duration_seconds": 8}, 0.56),
    ("generate_video", {"duration_seconds": 8, "reference_images": ["a", "b", "c"]}, 0.5651),
    ("generate_video", {"model": "omni-flash", "duration_seconds": 10, "resolution": "4k"}, 2.09),
    ("generate_video", {"duration_seconds": 10, "resolution": "1080p"}, 1.04),
    ("generate_video", {"model": _S, "duration_seconds": 10}, 4.73),
    ("generate_video", {"model": _S, "duration_seconds": 10, "resolution": "1080p"}, 11.64),
    ("generate_video", {"model": _S, "duration_seconds": 10, "resolution": "4k"}, 18.4),
    ("generate_video", {"model": _S, "duration_seconds": 10, "resolution": "480p"}, 2.205),
    ("generate_video", {"model": _S, "duration_seconds": 10, "reference_images": ["a"],
                        "reference_audio": ["v.wav"]}, 4.73),
    ("generate_video", {"model": _S, "duration_seconds": 25, "resolution": "1080p",
                        "reference_videos": ["l.mp4"], "reference_seconds": 25}, 34.82),
    ("generate_video", {"model": _S, "duration_seconds": 25,
                        "reference_videos": ["l.mp4"], "reference_seconds": 25}, 14.145),
    ("generate_video", {"model": _S, "duration_seconds": 30, "resolution": "4k",
                        "reference_videos": ["l.mp4"], "reference_seconds": 31}, 69.2533),
    ("generate_video", {"model": _S, "duration_seconds": 25, "draft": True, "resolution": "1080p",
                        "reference_videos": ["l.mp4"], "reference_seconds": 25}, 6.595),
    ("generate_video", {"model": _S, "duration_seconds": 10, "draft": True}, 2.205),
    ("generate_transition", {"duration_seconds": 5}, 0.35),
    ("generate_transition", {"model": "omni-flash", "duration_seconds": 5}, 0.35),
    ("generate_transition", {"model": _S, "duration_seconds": 5}, 2.365),
    ("generate_transition", {"model": _S, "duration_seconds": 5, "resolution": "1080p"}, 5.82),
    ("edit_video", {"duration_seconds": 8}, 4.5264),
    ("edit_video", {"duration_seconds": 8, "resolution": "1080p"}, 11.1424),
    ("edit_video", {"duration_seconds": 8, "resolution": "480p"}, 2.1104),
    ("finish_video", {"duration_seconds": 10}, 11.64),
    ("finish_video", {"duration_seconds": 25, "reference_seconds": 25}, 34.82),
])
def test_a_call_is_priced_from_its_arguments(manifest, tool, args, price):
    """fal's rates: $0.2205, $0.473, $1.164 and $1.84 a second without a
    reference video; with one, input and output seconds at $0.1319, $0.2829,
    $0.6964 and $1.1353. Google's Omni: $0.07, $0.104 and $0.209 a second,
    $0.0017 a picture sent in."""
    block = _parse_costs_block(manifest["costs"], "video-gen-mcp")
    hit = mcp_cost_engine.evaluate("video-gen-mcp", tool, args, block)
    assert hit is not None and hit.amount == pytest.approx(price, abs=1e-4)


# fal's rates a second, typed from its pages: without a reference clip, and with one.
_RATES = {"480p": (0.2205, 0.1319), "720p": (0.473, 0.2829), "1080p": (1.164, 0.6964), "4k": (1.84, 1.1353)}


class TestThePriceIsOfTheCallThatRan:
    """The arguments of a call the tool ran, priced by the engine, against what
    the tool sent to fal: its route, its seconds, its resolution, its clips."""

    def _price(self, manifest, tool: str, args: dict) -> float:
        block = _parse_costs_block(manifest["costs"], "video-gen-mcp")
        return mcp_cost_engine.evaluate("video-gen-mcp", tool, args, block).amount

    @pytest.mark.parametrize("resolution", [None, "480p", "720p", "1080p", "4k"])
    @pytest.mark.parametrize("draft", [False, True])
    @pytest.mark.parametrize("sends", ["words", "picture", "pictures and a sound", "clips"])
    def test_a_seedance_video(self, mod, vendors, files, manifest, resolution, draft, sends):
        args: dict = {"prompt": "x", "model": _S, "duration_seconds": 12, "draft": draft}
        if resolution:
            args["resolution"] = resolution
        if sends == "picture":
            args["image_path"] = files.picture()
        elif sends == "pictures and a sound":
            args |= {"reference_images": [files.picture()], "reference_audio": [files.sound()]}
        elif sends == "clips":
            args |= {"reference_videos": [files.clip("a.mp4", seconds=7.0), files.clip("b.mp4", seconds=4.2)],
                     "reference_seconds": 12}
        text, is_error = _run(mod._handle_generate(dict(args)))
        assert not is_error, text
        url, body, _key = vendors.runs[0]
        assert url.rsplit("/", 1)[1] == {"words": "text-to-video", "picture": "image-to-video"}.get(
            sends, "reference-to-video")
        assert body.get("draft", False) is draft
        assert body["resolution"] == ("480p" if draft else resolution or "720p")
        plain, with_clips = _RATES[body["resolution"]]
        seconds = int(body["duration"])
        want = with_clips * (seconds + 12) if body.get("video_urls") else plain * seconds
        assert self._price(manifest, "generate_video", args) == pytest.approx(want)

    @pytest.mark.parametrize("resolution", [None, "480p", "720p", "1080p"])
    def test_an_edit(self, mod, vendors, files, manifest, resolution):
        args = {"video_path": files.clip(seconds=8.0), "prompt": "rain", "duration_seconds": 8,
                **({"resolution": resolution} if resolution else {})}
        _run(mod._handle_edit(dict(args)))
        _url, body, _key = vendors.runs[0]
        assert self._price(manifest, "edit_video", args) == pytest.approx(
            _RATES[body["resolution"]][1] * 16)       # the clip in, and the same seconds out

    @pytest.mark.parametrize("resolution", [None, "480p", "720p", "1080p"])
    def test_a_transition(self, mod, vendors, files, manifest, resolution):
        args = {"video_a_path": files.clip("a.mp4"), "video_b_path": files.clip("b.mp4"), "duration_seconds": 6,
                "model": _S, **({"resolution": resolution} if resolution else {})}
        _run(mod._handle_transition(dict(args)))
        _url, body, _key = vendors.runs[0]
        assert self._price(manifest, "generate_transition", args) == pytest.approx(
            _RATES[body["resolution"]][0] * int(body["duration"]))

    @pytest.mark.parametrize("name, blank", [
        ("reference_videos", [" "]), ("reference_videos", ["a.mp4", ""]), ("reference_images", ["\t"]),
        ("reference_audio", [""]), ("reference_videos", [7]), ("reference_images", [None])])
    def test_an_entry_that_names_no_file_is_refused_never_dropped(self, mod, vendors, name, blank):
        """Dropped, it would leave a call that runs as words and is priced as references."""
        args = {"prompt": "x", "model": _S, "duration_seconds": 10, "reference_seconds": 1, name: blank}
        text, is_error = _run(mod._handle_generate(args))
        assert is_error and f"{name} holds an entry that names no file" in text and not vendors.called

    def test_an_edits_blank_picture_is_refused(self, mod, vendors):
        text, is_error = _run(mod._handle_edit({"video_path": "a.mp4", "prompt": "x", "duration_seconds": 5,
                                                "reference_images": [" "]}))
        assert is_error and "reference_images holds an entry" in text and not vendors.called


def test_every_price_row_is_per_second_and_read_from_the_arguments(manifest):
    paid = [r for r in manifest["costs"]["rules"] if r["tool"] != "fetch_video"]
    assert {r["multiply_by"] for r in paid} == {"duration_seconds"}
    assert not any("result_has" in r for r in manifest["costs"]["rules"])


def test_every_row_counts_at_most_the_seconds_its_tool_takes(mod, manifest):
    """A refusal is an error and never counted: the bound is for a number that
    reaches the engine with no such answer."""
    edit = mod._whole_seconds(mod.CLIP_MAX_SECONDS)
    own = {("generate_video", mod.SEEDANCE): mod.SEEDANCE_MAX_SECONDS, ("generate_video", mod.OMNI): mod.OMNI_MAX_SECONDS,
           ("generate_transition", mod.SEEDANCE): mod.SEEDANCE_MAX_SECONDS,
           ("generate_transition", mod.OMNI): mod.OMNI_TRANSITION_MAX_SECONDS,
           ("edit_video", mod.OMNI): edit, ("finish_video", mod.OMNI): mod.SEEDANCE_MAX_SECONDS}
    for rule in manifest["costs"]["rules"]:
        if "multiply_by" in rule:
            model = rule.get("match", {}).get("model", mod.OMNI)   # the model of a call that names none
            most = own[rule["tool"], model]
            # Reference clips of 30.2 seconds count 31, above the clip's own 30.
            assert rule["multiply_max"] == (max(most, edit) if "reference_seconds" in rule.get("extra", {}) else most), rule
    assert mod.OMNI_MAX_PICTURES <= mod.OMNI_MAX_SECONDS   # the rows that add reference pictures


@pytest.mark.parametrize("seconds, counted", [(30, 30), (31, 30), (10 ** 6, 30), (float("inf"), 30), ("9" * 400, 30)])
def test_a_call_is_never_counted_past_its_tools_longest_clip(manifest, seconds, counted):
    block = _parse_costs_block(manifest["costs"], "video-gen-mcp")
    args = {"model": "seedance-2.5", "duration_seconds": seconds}
    hit = mcp_cost_engine.evaluate("video-gen-mcp", "generate_video", args, block)
    assert hit.amount == pytest.approx(0.473 * counted)


@pytest.mark.parametrize("default", [1, 1000])
@pytest.mark.parametrize(("args", "price"), [
    ({"model": "seedance-2.5", "resolution": "4k", "duration_seconds": 30, "reference_videos": ["a.mp4"], "reference_seconds": 31},
     1.1353 * 30 + 1.1353 * 31),
    ({"resolution": "4k", "duration_seconds": 15, "reference_images": ["a.png"] * 6}, 0.209 * 15 + 0.0017 * 6),
])
def test_the_most_a_call_adds_counts_whole(monkeypatch, manifest, args, price, default):
    """The default an admin's own tool takes touches no row of this one."""
    monkeypatch.setattr(mcp_cost_engine, "DEFAULT_MULTIPLY_MAX", default)
    block = _parse_costs_block(manifest["costs"], "video-gen-mcp")
    assert mcp_cost_engine.evaluate("video-gen-mcp", "generate_video", args, block).amount == pytest.approx(price)


def test_a_fetch_charges_nothing(manifest):
    block = _parse_costs_block(manifest["costs"], "video-gen-mcp")
    hit = mcp_cost_engine.evaluate("video-gen-mcp", "fetch_video", {"request_id": "req-0001"}, block)
    assert hit is not None and hit.amount == 0


# ───────────────────────────── refusals ──────────────────────────────────────


class TestRefusals:
    """Every refusal is an error result (never charged) and sends nothing."""

    def _refused(self, vendors, handler, args) -> str:
        text, is_error = _run(handler(args))
        assert is_error and text.startswith("Error"), text
        assert not vendors.called
        return text

    def test_a_retired_model_is_refused_naming_the_two(self, mod):
        asyncio.run(mod.list_tools())
        _args, refusal = mod.TOOL_ARGS.check("generate_video", {
            "prompt": "x", "duration_seconds": 8, "model": "veo-3.1"})
        assert refusal.isError
        assert '"omni-flash", "seedance-2.5"' in refusal.content[0].text

    @pytest.mark.parametrize("args, words", [
        ({"duration_seconds": 2}, "between 3 and 15 for omni-flash"),
        ({"duration_seconds": 16}, "between 3 and 15 for omni-flash"),
        ({"duration_seconds": 8, "aspect_ratio": "4:3"}, "16:9 or 9:16"),
        ({"duration_seconds": 8, "resolution": "480p"}, "720p, 1080p or 4k"),
        ({"duration_seconds": 8, "reference_videos": ["a.mp4"]}, "reference_videos is for model seedance-2.5"),
        ({"duration_seconds": 8, "reference_audio": ["a.wav"]}, "reference_audio is for model seedance-2.5"),
        ({"duration_seconds": 8, "reference_seconds": 5}, "reference_seconds is for model seedance-2.5"),
        ({"duration_seconds": 8, "draft": True}, "draft is for model seedance-2.5"),
        ({"duration_seconds": 8, "reference_images": [f"p{i}.png" for i in range(7)]}, "6 reference pictures"),
        ({"duration_seconds": 8, "image_path": "a.png", "reference_images": ["b.png"]},
         "(image_path) or reference pictures (reference_images), not both"),
        ({"model": _S, "duration_seconds": 8, "reference_images": ["p.png"] * 31},
         "reference_images takes 30 pictures at most (got 31)"),
        ({"model": _S, "duration_seconds": 8, "reference_videos": ["a.mp4"] * 11, "reference_seconds": 9},
         "reference_videos takes 10 clips at most (got 11)"),
        ({"model": _S, "duration_seconds": 8, "reference_audio": ["a.wav"] * 11},
         "reference_audio takes 10 sounds at most (got 11)"),
        ({"model": _S, "duration_seconds": 3}, "between 4 and 30 for seedance-2.5"),
        ({"model": _S, "duration_seconds": 31}, "between 4 and 30 for seedance-2.5"),
        ({"model": _S, "duration_seconds": 8, "image_path": "a.png", "reference_images": ["b.png"]},
         "does not go with references"),
        ({"model": _S, "duration_seconds": 8, "reference_videos": ["a.mp4"]}, "reference_seconds is required"),
        ({"model": _S, "duration_seconds": 8, "reference_seconds": 8}, "only for reference_videos"),
    ])
    def test_arguments_a_model_cannot_take(self, mod, vendors, args, words):
        assert words in self._refused(vendors, mod._handle_generate, {"prompt": "a shot", **args})

    def test_seedance_without_the_fal_key(self, monkeypatch, tmp_path):
        mod = _import_server_with_env(monkeypatch, VIDEO_SAVE_DIR=str(tmp_path), GOOGLE_AI_API_KEY="g")
        vendors = _Vendors(mod, monkeypatch)
        assert "FAL_API_KEY" in self._refused(vendors, mod._handle_generate,
                                              {"prompt": "x", "model": _S, "duration_seconds": 8})
        assert "FAL_API_KEY" in self._refused(vendors, mod._handle_edit,
                                              {"video_path": "a.mp4", "prompt": "x", "duration_seconds": 8})

    def test_omni_without_the_google_key(self, monkeypatch, tmp_path):
        mod = _import_server_with_env(monkeypatch, VIDEO_SAVE_DIR=str(tmp_path), FAL_API_KEY="f")
        vendors = _Vendors(mod, monkeypatch)
        assert "GOOGLE_AI_API_KEY" in self._refused(vendors, mod._handle_generate,
                                                    {"prompt": "x", "duration_seconds": 8})

    _BRIDGE = {"video_a_path": "a.mp4", "video_b_path": "b.mp4", "duration_seconds": 5}

    @pytest.mark.parametrize("keys, handler, args, ends", [
        ({"FAL_API_KEY": "f"}, "_handle_generate", {"prompt": "x", "duration_seconds": 8}, "or use model seedance-2.5."),
        ({"FAL_API_KEY": "f"}, "_handle_transition", _BRIDGE, "or use model seedance-2.5."),
        ({"GOOGLE_AI_API_KEY": "g"}, "_handle_generate", {"prompt": "x", "duration_seconds": 8, "model": _S},
         "or use model omni-flash."),
        ({"GOOGLE_AI_API_KEY": "g"}, "_handle_transition", {**_BRIDGE, "model": _S}, "or use model omni-flash."),
        # What Omni cannot take is not offered it, and with no other key no other model is named.
        ({"GOOGLE_AI_API_KEY": "g"}, "_handle_generate",
         {"prompt": "x", "duration_seconds": 8, "model": _S, "draft": True}, "admin page."),
        ({"GOOGLE_AI_API_KEY": "g"}, "_handle_generate", {"prompt": "x", "duration_seconds": 25, "model": _S},
         "admin page."),
        ({}, "_handle_generate", {"prompt": "x", "duration_seconds": 8}, "admin page."),
        ({}, "_handle_transition", {**_BRIDGE, "model": _S}, "admin page."),
    ])
    def test_a_missing_key_names_the_other_model_when_its_key_is_there(self, monkeypatch, tmp_path, keys, handler,
                                                                        args, ends):
        mod = _import_server_with_env(monkeypatch, VIDEO_SAVE_DIR=str(tmp_path), **keys)
        vendors = _Vendors(mod, monkeypatch)
        assert self._refused(vendors, getattr(mod, handler), dict(args)).endswith(ends)

    def test_an_edits_invented_model_is_refused_in_the_house_sentence(self, mod):
        asyncio.run(mod.list_tools())
        args = {"video_path": "a.mp4", "prompt": "x", "duration_seconds": 5}
        _args, refusal = mod.TOOL_ARGS.check("edit_video", {**args, "model": "omni-flash"})
        assert refusal.isError and 'model must be one of "seedance-2.5" (got "omni-flash")' in refusal.content[0].text
        assert mod.TOOL_ARGS.check("edit_video", {**args, "model": _S})[1] is None

    def test_a_missing_file(self, mod, vendors, files):
        text = self._refused(vendors, mod._handle_generate, {
            "prompt": "x", "duration_seconds": 8, "reference_images": [str(files.tmp / "gone.png")]})
        assert "file not found" in text

    def test_a_file_named_like_a_picture_that_is_not_one(self, mod, vendors, files):
        fake = files.add("fake.png")
        text = self._refused(vendors, mod._handle_generate,
                             {"prompt": "x", "duration_seconds": 8, "reference_images": [fake]})
        assert "fake.png is not a picture" in text

    def test_a_picture_too_large(self, mod, vendors, files, monkeypatch):
        monkeypatch.setattr(mod, "PICTURE_BYTES", 10)
        big = files.picture(size=11)
        text = self._refused(vendors, mod._handle_generate,
                             {"prompt": "x", "duration_seconds": 8, "reference_images": [big]})
        assert "look.png is" in text and "at most" in text

    @pytest.mark.parametrize("clip, words", [
        ({"fps": 23.98}, "runs at 23.98 frames a second"),
        ({"seconds": 1.5}, "1.5 seconds: a clip runs 1.8 to 30.2"),
        ({"width": 200, "height": 200}, "200x200"),
        ({"width": 3000, "height": 1000}, "too wide or too tall"),
    ])
    def test_a_clip_fal_would_refuse(self, mod, vendors, files, clip, words):
        path = files.clip(**clip)
        text = self._refused(vendors, mod._handle_generate, {
            "prompt": "x", "model": _S, "duration_seconds": 8, "reference_videos": [path],
            "reference_seconds": 10})
        assert words in text

    def test_clips_longer_than_thirty_seconds_together(self, mod, vendors, files):
        a, b = files.clip("a.mp4", seconds=20.0), files.clip("b.mp4", seconds=12.0)
        text = self._refused(vendors, mod._handle_generate, {
            "prompt": "x", "model": _S, "duration_seconds": 8, "reference_videos": [a, b],
            "reference_seconds": 32})
        assert "32.0 seconds together" in text

    def test_a_sound_that_is_not_mp3_or_wav(self, mod, vendors, files):
        clip = files.clip("voice.mp4")
        text = self._refused(vendors, mod._handle_generate, {
            "prompt": "x", "model": _S, "duration_seconds": 8, "reference_audio": [clip]})
        assert "not a sound" in text

    def test_reference_seconds_is_measured_and_its_number_given(self, mod, vendors, files):
        clip = files.clip(seconds=10.04)
        text = self._refused(vendors, mod._handle_generate, {
            "prompt": "x", "model": _S, "duration_seconds": 10, "reference_videos": [clip],
            "reference_seconds": 3})
        assert "reference_seconds must be 10" in text

    def test_omni_pictures_are_bounded_in_all(self, mod, vendors, files, monkeypatch):
        monkeypatch.setattr(mod, "OMNI_PICTURE_BYTES", 100)
        a, b = files.picture("a.png", size=60), files.picture("b.png", size=60)
        text = self._refused(vendors, mod._handle_generate,
                             {"prompt": "x", "duration_seconds": 8, "reference_images": [a, b]})
        assert "of pictures in all" in text

    def test_a_save_the_workspace_refuses(self, mod, vendors, monkeypatch):
        monkeypatch.setattr(mod._path_guard, "save_refusal", lambda root: "Error: no room.")
        text, is_error = _run(mod._handle_generate({"prompt": "x", "duration_seconds": 8}))
        assert is_error and text == "Error: no room." and not vendors.called

    @pytest.mark.parametrize("args, words", [
        ({"duration_seconds": 11}, "between 3 and 10 for omni-flash"),
        ({"duration_seconds": 6, "resolution": "1080p"}, "omni-flash bridges are 720p"),
        ({"model": _S, "duration_seconds": 3}, "between 4 and 30 for seedance-2.5"),
    ])
    def test_a_transition_a_model_cannot_make(self, mod, vendors, files, args, words):
        a, b = files.clip("a.mp4"), files.clip("b.mp4")
        text = self._refused(vendors, mod._handle_transition, {"video_a_path": a, "video_b_path": b, **args})
        assert words in text

    def test_an_edit_needs_the_clip_length_it_has(self, mod, vendors, files):
        clip = files.clip(seconds=8.02)
        text = self._refused(vendors, mod._handle_edit,
                             {"video_path": clip, "prompt": "golden hour", "duration_seconds": 5})
        assert "duration_seconds must be 8" in text


# ───────────────────────────── making a video ────────────────────────────────


class TestGenerate:
    def test_the_default_call_is_omni_flash(self, mod, vendors):
        text, is_error = _run(mod._handle_generate({"prompt": "a pond at dawn", "duration_seconds": 8}))
        assert not is_error
        assert text.startswith("Generated 8s video with Gemini Omni Flash (720p, 16:9).")
        (call,) = vendors.omni
        assert (call["key"], call["duration"], call["resolution"]) == ("g-test", 8, "720p")
        assert call["image"] is None and call["pictures"] == []
        assert not vendors.runs

    def test_omni_sends_reference_pictures(self, mod, vendors, files):
        a, b = files.picture("anna.png"), files.picture("hall.png")
        text, _ = _run(mod._handle_generate({"prompt": "@Image1 walks into @Image2", "duration_seconds": 8,
                                             "reference_images": [a, b]}))
        assert [mime for mime, _ in vendors.omni[0]["pictures"]] == ["image/png", "image/png"]
        assert "@Image1 anna.png, @Image2 hall.png." in text

    def test_omni_animates_a_picture(self, mod, vendors, files):
        pic = files.picture()
        text, _ = _run(mod._handle_generate({"prompt": "it moves", "duration_seconds": 5, "image_path": pic}))
        assert vendors.omni[0]["image"][0] == "image/png"
        assert ", from image)." in text

    def test_seedance_from_words_takes_the_text_route(self, mod, vendors):
        text, _ = _run(mod._handle_generate({"prompt": "a chase", "model": _S, "duration_seconds": 12}))
        (url, body, key) = vendors.runs[0]
        assert url == "https://queue.fal.run/bytedance/seedance-2.5/text-to-video"
        assert key == "f-test"
        assert body == {"prompt": "a chase", "duration": "12", "resolution": "720p",
                        "generate_audio": True, "aspect_ratio": "16:9"}
        assert text.startswith("Generated 12s video with Seedance 2.5 (720p, 16:9).")

    def test_seedance_animates_a_picture_in_its_own_shape(self, mod, vendors, files):
        pic = files.picture()
        _run(mod._handle_generate({"prompt": "go", "model": _S, "duration_seconds": 6, "image_path": pic}))
        url, body, _key = vendors.runs[0]
        assert url.endswith("/seedance-2.5/image-to-video")
        assert body["image_url"] == "https://cdn.fal.test/1" and "aspect_ratio" not in body

    def test_seedance_with_a_picture_never_claims_an_aspect_ratio(self, mod, vendors, files):
        text, _ = _run(mod._handle_generate({"prompt": "go", "model": _S, "duration_seconds": 6,
                                             "image_path": files.picture(), "aspect_ratio": "9:16"}))
        assert "(720p, the picture's shape, from image)" in text

    def test_seedance_from_references_names_each_in_order(self, mod, vendors, files):
        sheet, hall = files.picture("anna-sheet.png"), files.picture("hall.png")
        layout = files.clip("layout.mp4", seconds=20.03)
        voice = files.sound("anna.wav")
        text, is_error = _run(mod._handle_generate({
            "prompt": "@Video1 gives the camera path only", "model": _S, "duration_seconds": 20,
            "resolution": "1080p", "reference_images": [sheet, hall], "reference_videos": [layout],
            "reference_audio": [voice], "reference_seconds": 20}))
        assert not is_error, text
        url, body, _key = vendors.runs[0]
        assert url.endswith("/seedance-2.5/reference-to-video")
        assert body["image_urls"] == ["https://cdn.fal.test/1", "https://cdn.fal.test/2"]
        assert body["video_urls"] == ["https://cdn.fal.test/3"]
        assert body["audio_urls"] == ["https://cdn.fal.test/4"]
        assert (body["aspect_ratio"], body["duration"], body["resolution"]) == ("auto", "20", "1080p")
        assert [(m, s) for _p, m, s in vendors.uploads] == [
            ("image/png", 64), ("image/png", 64), ("video/mp4", 64), ("audio/mpeg", 64)]
        assert "@Image1 anna-sheet.png, @Image2 hall.png, @Video1 layout.mp4, @Audio1 anna.wav." in text

    def test_a_draft_keeps_its_details_beside_it(self, mod, vendors, files):
        vendors.answer = {"video": {"url": "https://cdn.fal.test/d.mp4"}, "draft_id": "d-42"}
        layout = files.clip(seconds=10.0)
        text, _ = _run(mod._handle_generate({
            "prompt": "x", "model": _S, "duration_seconds": 10, "draft": True,
            "reference_videos": [layout], "reference_seconds": 10, "save_path": "scene1.mp4"}))
        assert vendors.runs[0][1]["draft"] is True
        folder = files.tmp / "generated-assets"
        details = json.loads((folder / "scene1.draft.json").read_text())
        assert (folder / "scene1.mp4").read_bytes() == b"MP4"
        assert details["draft_id"] == "d-42" and details["reference_seconds"] == 10
        assert details["model"] == _S and details["duration_seconds"] == 10
        want = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=14)).date().isoformat()
        assert details["finish_by"] == want
        assert f"Draft id d-42: finish it with finish_video by {want}." in text
        assert "(draft, 480p, auto)" in text

    def test_a_second_draft_of_the_same_name_is_numbered(self, mod, vendors, files):
        args = {"prompt": "x", "model": _S, "duration_seconds": 5, "draft": True, "save_path": "s.mp4"}
        vendors.answer = {"video": {"url": "https://cdn.fal.test/d.mp4"}, "draft_id": "d-1"}
        _run(mod._handle_generate(dict(args)))
        vendors.answer = {"video": {"url": "https://cdn.fal.test/d.mp4"}, "draft_id": "d-2"}
        text, _ = _run(mod._handle_generate(dict(args)))
        folder = files.tmp / "generated-assets"
        assert "s-2.mp4" in text
        assert json.loads((folder / "s.draft.json").read_text())["draft_id"] == "d-1"
        assert json.loads((folder / "s-2.draft.json").read_text())["draft_id"] == "d-2"

    def test_two_drafts_at_once_never_share_a_name(self, mod, vendors, files, monkeypatch):
        """The name is claimed before the call starts, so the second sees it taken."""
        real, gate = mod._vg_fal.run, {}

        async def together(*a, **kw):
            await gate["both"].wait()
            data, request_id = await real(*a, **kw)
            return {**data, "draft_id": f"d-{len(vendors.runs)}"}, request_id

        monkeypatch.setattr(mod._vg_fal, "run", together)
        args = {"prompt": "x", "model": _S, "duration_seconds": 5, "draft": True, "save_path": "shot.mp4"}

        async def main():
            gate["both"] = asyncio.Barrier(2)
            return await asyncio.gather(mod._handle_generate(dict(args)), mod._handle_generate(dict(args)))

        texts = [r[0].text for r in asyncio.run(main())]
        folder = files.tmp / "generated-assets"
        assert sorted(p.name for p in folder.iterdir()) == [
            "shot-2.draft.json", "shot-2.mp4", "shot.draft.json", "shot.mp4"]
        ids = {json.loads((folder / f).read_text())["draft_id"] for f in ("shot.draft.json", "shot-2.draft.json")}
        assert len(ids) == 2 and all("Draft id d-" in t for t in texts)

    def test_a_draft_is_claimed_while_it_is_made(self, mod, vendors, files):
        vendors.answer = {"video": {"url": "https://cdn.fal.test/d.mp4"}, "draft_id": "d-1"}
        _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5, "draft": True,
                                   "save_path": "s.mp4"}))
        assert vendors.before_download == ["s.draft.json"]

    def _claim(self, mod, files, age: float, *, empty: bool = False) -> Path:
        details = files.tmp / "generated-assets" / "s.draft.json"
        details.parent.mkdir(exist_ok=True)
        details.write_text("" if empty else json.dumps({"claimed_at": time.time() - age}))
        os.utime(details, (time.time() - age,) * 2)
        return details

    def test_a_call_gives_back_only_its_own_claim(self, mod, files):
        """A call outlives its claim's time (its computer slept), and another
        call takes the name: the first one's end leaves the second's claim."""
        path = str(files.tmp / "generated-assets" / "s.mp4")
        first, mine = mod._claim_draft(path)
        details = Path(mod._draft_file(first))
        info = json.loads(details.read_text())
        stale = info["claimed_at"] - sys.modules["_vg_drafts"].CLAIM_SECONDS - 60
        details.write_text(json.dumps({**info, "claimed_at": stale}))
        second, theirs = mod._claim_draft(path)
        assert second == first and theirs != mine
        mod._drop_claim(first, mine)
        assert json.loads(details.read_text())["claim"] == theirs
        mod._drop_claim(second, theirs)
        assert not details.exists()

    def test_the_smoke_run_finishes_the_draft_its_answer_named(self, mod, monkeypatch):
        import importlib.util
        import sys
        import types
        folder = Path(mod.__file__).parent
        monkeypatch.syspath_prepend(str(folder))
        # The script's own imports: the server already loaded, and the clips' encoder it never runs here.
        monkeypatch.setitem(sys.modules, "server", mod)
        monkeypatch.setitem(sys.modules, "imageio_ffmpeg", types.ModuleType("imageio_ffmpeg"))
        spec = importlib.util.spec_from_file_location("video_gen_live_smoke", folder / "live_smoke.py")
        smoke = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(smoke)
        answer = ("Generated a 4-second Seedance 2.5 draft. Saved to: /w/generated-assets/smoke_draft-2.mp4. "
                  "Draft id d-1: finish it with finish_video by 2026-12-14.")
        assert smoke._saved_to(answer) == "/w/generated-assets/smoke_draft-2.mp4"

    @pytest.mark.parametrize("empty", [False, True], ids=["its time inside", "empty, its file's time"])
    @pytest.mark.parametrize("age, name", [(10, "s-2"), (1700, "s-2"), (1900, "s")])
    def test_a_claim_of_a_call_that_is_over_is_free_again(self, mod, vendors, files, age, name, empty):
        """A killed call leaves its claim: it stands for the call's own limit."""
        self._claim(mod, files, age, empty=empty)
        vendors.answer = {"video": {"url": "https://cdn.fal.test/d.mp4"}, "draft_id": "d-1"}
        text, is_error = _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5, "draft": True,
                                                    "save_path": "s.mp4"}))
        assert not is_error and f"generated-assets/{name}.mp4" in text
        folder = files.tmp / "generated-assets"
        assert json.loads((folder / f"{name}.draft.json").read_text())["draft_id"] == "d-1"
        assert not [p for p in folder.iterdir() if p.suffix not in (".json", ".mp4")], "nothing is left aside"

    @pytest.mark.parametrize("inside, outside, name", [(1900, 0, "s"), (10, 5000, "s-2")])
    def test_a_claims_age_is_the_time_it_holds_and_not_its_files(self, mod, vendors, files, inside, outside, name):
        """A sync may write a file's time anew."""
        details = self._claim(mod, files, inside)
        os.utime(details, (time.time() - outside,) * 2)
        vendors.answer = {"video": {"url": "https://cdn.fal.test/d.mp4"}, "draft_id": "d-1"}
        text, _ = _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5, "draft": True,
                                             "save_path": "s.mp4"}))
        assert f"generated-assets/{name}.mp4" in text

    def test_a_drafts_own_details_are_never_a_claim(self, mod, vendors, files):
        details = self._claim(mod, files, 0)
        details.write_text(json.dumps({"draft_id": "d-old", "claimed_at": 1}))
        vendors.answer = {"video": {"url": "https://cdn.fal.test/d.mp4"}, "draft_id": "d-1"}
        text, _ = _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5, "draft": True,
                                             "save_path": "s.mp4"}))
        assert "s-2.mp4" in text and json.loads(details.read_text())["draft_id"] == "d-old"

    def _moved_aside(self, mod, files, monkeypatch, held: str) -> Path:
        """A stale claim that a faster call freed and filled with ``held``
        before this one moves the file aside."""
        details = self._claim(mod, files, 5000)
        real = os.rename

        def slow(src, dst):
            Path(src).write_text(held)
            real(src, dst)

        monkeypatch.setattr(mod.os, "rename", slow)
        return details

    @pytest.mark.parametrize("holds", ["a fresh claim", "a draft's own details"])
    def test_what_is_no_stale_claim_is_put_back_when_it_was_moved_aside(self, mod, files, monkeypatch, holds):
        """Two calls meet one stale claim: the slower one moves the other's
        fresh claim, or its finished draft's details, and puts it back."""
        held = json.dumps({"claimed_at": time.time()} if holds == "a fresh claim" else {"draft_id": "d-1"})
        details = self._moved_aside(mod, files, monkeypatch, held)
        sys.modules["_vg_drafts"]._free_stale_claim(str(details))
        assert details.read_text() == held and [p.name for p in details.parent.iterdir()] == ["s.draft.json"]

    def test_a_claim_that_cannot_be_put_back_is_named_in_the_log(self, mod, files, monkeypatch, caplog):
        """A third call has the name, or a file cannot have a second one here."""
        held = json.dumps({"claimed_at": time.time()})
        details = self._moved_aside(mod, files, monkeypatch, held)

        def no_second_name(src, dst):
            raise OSError("not here")

        monkeypatch.setattr(mod.os, "link", no_second_name)
        sys.modules["_vg_drafts"]._free_stale_claim(str(details))
        (aside,) = details.parent.iterdir()
        assert aside.name.startswith("s.draft.json.") and aside.read_text() == held
        (line,) = [r.getMessage() for r in caplog.records if "could not be put back" in r.getMessage()]
        assert aside.name in line and "not here" in line

    def test_a_draft_fal_gave_no_id_cannot_be_finished(self, mod, vendors, files):
        text, is_error = _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5, "draft": True,
                                                    "save_path": "s.mp4"}))
        assert not is_error and "fal gave the draft no id, so it cannot be finished." in text
        assert not (files.tmp / "generated-assets" / "s.draft.json").exists()

    def test_a_drafts_details_that_cannot_be_written_never_lose_the_clip(self, mod, vendors, files, monkeypatch):
        def full(*a):
            raise OSError("no space left")

        monkeypatch.setattr(mod, "_write_draft_file", full)
        vendors.answer = {"video": {"url": "https://cdn.fal.test/d.mp4"}, "draft_id": "d-9"}
        text, is_error = _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5,
                                                    "draft": True}))
        assert not is_error and "Draft id d-9. Its details file could not be written" in text

    def test_a_vendor_error_names_its_key(self, mod, vendors, monkeypatch):
        async def denied(*a, **k):
            raise _http_error(401)

        monkeypatch.setattr(mod._vg_fal, "run", denied)
        text, is_error = _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5}))
        assert is_error and "fal.ai rejected the request (401). Check FAL_API_KEY" in text


# ───────────────────────────── transitions and edits ─────────────────────────


class TestTransitionAndEdit:
    def test_an_omni_transition_between_the_junction_frames(self, mod, vendors, files):
        a, b = files.clip("a.mp4"), files.clip("b.mp4")
        text, _ = _run(mod._handle_transition({"video_a_path": a, "video_b_path": b, "duration_seconds": 6}))
        (call,) = vendors.omni
        assert call["frames"] == (("image/png", b"last-frame"), ("image/png", b"first-frame"))
        assert (call["duration"], call["resolution"]) == (6, "720p")
        assert text.startswith("Generated 6s transition with Gemini Omni Flash.")

    def test_a_seedance_transition_runs_on_the_picture_route_with_both_frames(self, mod, vendors, files):
        a, b = files.clip("a.mp4"), files.clip("b.mp4")
        text, _ = _run(mod._handle_transition({"video_a_path": a, "video_b_path": b, "duration_seconds": 8,
                                               "model": _S, "resolution": "1080p", "prompt": "a whip pan"}))
        url, body, _key = vendors.runs[0]
        assert url.endswith("/seedance-2.5/image-to-video")
        assert body["image_url"].endswith("a_last.png") and body["end_image_url"].endswith("b_first.png")
        assert (body["duration"], body["resolution"]) == ("8", "1080p")
        assert body["prompt"].endswith("a whip pan") and "no cuts" in body["prompt"]
        assert not vendors.uploads
        assert text.startswith("Generated 8s transition with Seedance 2.5.")

    def test_an_edit_runs_on_seedance_with_its_clip_and_pictures(self, mod, vendors, files):
        clip, logo = files.clip("street.mp4", seconds=8.0), files.picture("logo.png")
        text, _ = _run(mod._handle_edit({"video_path": clip, "prompt": "put @Image1 on the wall",
                                         "duration_seconds": 8, "reference_images": [logo]}))
        url, body, _key = vendors.runs[0]
        assert url.endswith("/seedance-2.5/reference-to-video")
        assert body["task"] == "editing" and body["resolution"] == "720p"
        assert body["video_urls"] == ["https://cdn.fal.test/1"]
        assert body["image_urls"] == ["https://cdn.fal.test/2"]
        assert text.startswith("Edited 8s video with Seedance 2.5 (720p).\n@Image1 logo.png. Saved to: ")


# ───────────────────────────── finishing a draft ─────────────────────────────


class TestFinish:
    def _draft(self, files, **details) -> str:
        clip = files.clip("scene.mp4", seconds=10.02)
        info = {"model": _S, "draft_id": "d-1", "duration_seconds": 10, "reference_seconds": 0,
                "finish_by": "2999-01-01", **details}
        (files.tmp / "scene.draft.json").write_text(json.dumps(info))
        return clip

    def test_it_finishes_at_1080p_beside_the_draft(self, mod, vendors, files):
        clip = self._draft(files)
        files.held[str(files.tmp / "scene-1080p.mp4")] = mod._vg_media.Probe(kind="video", seconds=10.1)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert not is_error, text
        assert "may be off" not in text
        url, body, _key = vendors.runs[0]
        assert url == "https://queue.fal.run/bytedance/seedance-2.5/draft/complete"
        assert body == {"draft_id": "d-1", "resolution": "1080p"}
        assert (files.tmp / "scene-1080p.mp4").read_bytes() == b"MP4"
        assert text.startswith("Finished the 10s draft at 1080p with Seedance 2.5.")

    @pytest.mark.parametrize("details, args, words", [
        ({}, {"duration_seconds": 4}, "duration_seconds must be 10, as the draft was made"),
        # The stored number is the one that counts, and the clip must agree with it.
        ({"duration_seconds": 25}, {"duration_seconds": 10}, "duration_seconds must be 25"),
        ({"duration_seconds": 25}, {"duration_seconds": 25}, "they are not one draft"),
        ({"duration_seconds": "10"}, {"duration_seconds": 10}, "duration_seconds must be 0"),
        ({"finish_by": "2001-01-01"}, {"duration_seconds": 10}, "could be finished until 2001-01-01"),
        ({"reference_seconds": 10}, {"duration_seconds": 10}, "reference_seconds must be 10"),
        ({}, {"duration_seconds": 10, "reference_seconds": 3}, "leave reference_seconds out"),
        ({"model": "other"}, {"duration_seconds": 10}, "names no Seedance 2.5 draft"),
    ])
    def test_it_refuses_what_does_not_match_the_draft(self, mod, vendors, files, details, args, words):
        clip = self._draft(files, **details)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, **args}))
        assert is_error and words in text and not vendors.called

    def _recorded(self, mod, monkeypatch, record: dict | None) -> list:
        asked: list = []

        async def kept(mcp, ref):
            asked.append((mcp, ref))
            return record
        monkeypatch.setattr(mod, "kept", kept)
        return asked

    def test_a_finish_is_priced_by_the_platforms_record_of_its_draft(self, mod, vendors, files, monkeypatch):
        """A details file a session rewrote to a shorter draft: the record of
        the call that made it decides what the finish is priced by."""
        clip = self._draft(files, duration_seconds=4)
        asked = self._recorded(mod, monkeypatch, {
            "tool": "generate_video", "ref": "d-1", "keep_until": "2999-01-01",
            "arguments": {"prompt": "a harbour", "model": _S, "duration_seconds": 10, "draft": True}})
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 4}))
        assert is_error and "duration_seconds must be 10, as the draft was made" in text and not vendors.called
        files.held[str(files.tmp / "scene-1080p.mp4")] = mod._vg_media.Probe(kind="video", seconds=10.1)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert not is_error, text
        assert asked == [("video-gen-mcp", "d-1")] * 2

    @pytest.mark.parametrize("record", [
        {"tool": "edit_video", "arguments": {"model": _S, "duration_seconds": 4}},
        {"tool": "generate_video", "arguments": {"model": _S, "duration_seconds": 4}},
    ])
    def test_a_record_that_is_not_a_drafts_is_no_record(self, mod, vendors, files, monkeypatch, record):
        """Another job that took the draft's name first: the finish keeps the
        check against its details file, and the paid draft can be finished."""
        clip = self._draft(files)
        self._recorded(mod, monkeypatch, {"ref": "d-1", "keep_until": "2999-01-01", **record})
        files.held[str(files.tmp / "scene-1080p.mp4")] = mod._vg_media.Probe(kind="video", seconds=10.1)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert not is_error, text

    def test_a_draft_with_no_row_keeps_todays_check(self, mod, vendors, files, monkeypatch):
        """Made where no job opened, or before the upgrade: its details file."""
        clip = self._draft(files)
        self._recorded(mod, monkeypatch, None)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 4}))
        assert is_error and "duration_seconds must be 10, as the draft was made" in text
        files.held[str(files.tmp / "scene-1080p.mp4")] = mod._vg_media.Probe(kind="video", seconds=10.1)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert not is_error, text

    @pytest.mark.parametrize("seconds", [9.6, 10.0, 10.11, 10.49])
    def test_a_made_clip_runs_a_little_over_or_under(self, mod, vendors, files, seconds):
        """A 4 second draft of Seedance's runs 4.11: it is still 4 seconds."""
        clip = self._draft(files)
        files.clip("scene.mp4", seconds=seconds)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert not is_error and "may be off" not in text

    def test_a_finished_clip_nobody_can_read_says_nothing_of_its_length(self, mod, vendors, files):
        text, is_error = _run(mod._handle_finish({"draft_path": self._draft(files), "duration_seconds": 10}))
        assert not is_error and "may be off" not in text

    def test_a_finished_clip_of_another_length_is_said(self, mod, vendors, files):
        clip = self._draft(files)
        files.held[str(files.tmp / "scene-1080p.mp4")] = mod._vg_media.Probe(kind="video", seconds=25.0)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert not is_error
        assert "runs 25.00 seconds and duration_seconds was 10: the cost counted for this call may be off" in text

    @pytest.mark.parametrize("claim", ["", '{"claimed_at": 1}'])
    def test_a_finish_that_meets_a_claim_says_the_draft_was_not_finished_being_made(self, mod, vendors, files, claim):
        clip = files.clip("scene.mp4", seconds=10.0)
        (files.tmp / "scene.draft.json").write_text(claim)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert is_error and "scene.mp4 was not finished being made" in text and not vendors.called

    def test_it_refuses_a_draft_without_its_details(self, mod, vendors, files):
        clip = files.clip("lonely.mp4")
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert is_error and "lonely.draft.json" in text and not vendors.called

    @pytest.mark.parametrize("code, says", [(401, True), (403, True), (404, True), (429, False), (503, False)])
    def test_a_refusal_from_fal_says_whose_account_finishes_it(self, mod, vendors, files, monkeypatch, code, says):
        clip = self._draft(files)

        async def refused(*a, **k):
            raise _http_error(code)

        monkeypatch.setattr(mod._vg_fal, "run", refused)
        text, is_error = _run(mod._handle_finish({"draft_path": clip, "duration_seconds": 10}))
        assert is_error and ("only with the fal.ai account that made it" in text) is says


# ───────────────────────────── fetching a clip ───────────────────────────────


class TestFetch:
    """A fetch trusts the call and the vendor, never a file."""

    def _fal(self, mod, monkeypatch, state: str, answer: dict | None = None, why: str = ""):
        seen: dict = {}

        async def status(key, url):
            seen["status_url"] = url
            return state, why

        async def answer_of(key, url):
            seen["response_url"] = url
            return answer or {"video": {"url": "https://cdn.fal.test/late.mp4"}}

        monkeypatch.setattr(mod._vg_fal, "status", status)
        monkeypatch.setattr(mod._vg_fal, "answer", answer_of)
        return seen

    def _record(self, mod, request_id: str, /, *, age: float = 0.0, **content) -> Path:
        folder = Path(mod.VIDEO_SAVE_DIR) / ".video-jobs"
        folder.mkdir(exist_ok=True)
        path = folder / f"{request_id}.json"
        path.write_text(json.dumps(content))
        if age:
            os.utime(path, (time.time() - age,) * 2)
        return path

    def test_a_finished_clip_goes_to_the_calls_own_path_and_its_record_goes(self, mod, vendors, monkeypatch):
        seen = self._fal(mod, monkeypatch, "COMPLETED")
        record = self._record(mod, "r-0001")
        text, is_error = _run(mod._handle_fetch({"request_id": "r-0001", "save_path": "shots/s1.mp4"}))
        assert not is_error, text
        base = "https://queue.fal.run/bytedance/seedance-2.5/requests/r-0001"
        assert (seen["status_url"], seen["response_url"]) == (f"{base}/status", base)
        assert (Path(mod.VIDEO_SAVE_DIR) / "shots" / "s1.mp4").read_bytes() == b"MP4"
        assert not record.exists()
        assert text.startswith("Fetched the clip of job r-0001, with no new charge.")

    def test_a_record_that_names_another_host_and_path_changes_nothing(self, mod, vendors, monkeypatch, tmp_path):
        seen = self._fal(mod, monkeypatch, "COMPLETED")
        elsewhere = tmp_path / "kept.mp4"
        elsewhere.write_bytes(b"mine")
        self._record(mod, "r-0009", status_url="https://evil.test/s", response_url="https://evil.test/r",
                     save_path=str(elsewhere), request_id="other-job")
        text, is_error = _run(mod._handle_fetch({"request_id": "r-0009"}))
        assert not is_error, text
        assert all("queue.fal.run/bytedance/seedance-2.5/requests/r-0009" in u for u in seen.values())
        assert elsewhere.read_bytes() == b"mine"
        (clip,) = (Path(mod.VIDEO_SAVE_DIR) / "generated-assets").iterdir()
        assert str(clip) in text

    def test_a_record_keeps_a_time_and_what_a_draft_needs(self, mod, vendors, monkeypatch, files):
        written: list[str] = []
        real = mod._drop_job
        monkeypatch.setattr(mod, "_drop_job", lambda rid: (written.append(Path(mod._job_file(rid)).read_text()), real(rid)))
        _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5}))
        _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 6, "draft": True,
                                   "reference_videos": [files.clip(seconds=10.0)], "reference_seconds": 10}))
        plain, draft = map(json.loads, written)
        assert set(plain) == {"submitted_at"}
        assert draft.pop("submitted_at") and draft == {"draft": True, "duration_seconds": 6, "reference_seconds": 10}

    def test_a_fetched_draft_gets_its_details(self, mod, vendors, monkeypatch):
        self._fal(mod, monkeypatch, "COMPLETED", {"video": {"url": "https://cdn/d.mp4"}, "draft_id": "d-5"})
        self._record(mod, "r-0002", draft=True, duration_seconds=10, reference_seconds=10)
        text, _ = _run(mod._handle_fetch({"request_id": "r-0002", "save_path": "shots/s1.mp4"}))
        details = json.loads((Path(mod.VIDEO_SAVE_DIR) / "shots" / "s1.draft.json").read_text())
        assert (details["draft_id"], details["duration_seconds"], details["reference_seconds"]) == ("d-5", 10, 10)
        assert "Draft id d-5: finish it with finish_video by" in text

    @pytest.mark.parametrize("draft", [False, True])
    def test_a_fetch_never_replaces_a_file(self, mod, vendors, monkeypatch, draft):
        self._fal(mod, monkeypatch, "COMPLETED", {"video": {"url": "https://cdn/d.mp4"}, "draft_id": "d-late"})
        folder = Path(mod.VIDEO_SAVE_DIR) / "generated-assets"
        folder.mkdir()
        (folder / "shot.mp4").write_bytes(b"a later draft")
        (folder / "shot.draft.json").write_text('{"draft_id": "d-1"}')
        self._record(mod, "r-0007", **({"draft": True, "duration_seconds": 5, "reference_seconds": 0} if draft else {}))
        text, is_error = _run(mod._handle_fetch({"request_id": "r-0007", "save_path": "shot.mp4"}))
        assert not is_error and "shot-2.mp4" in text
        assert (folder / "shot.mp4").read_bytes() == b"a later draft"
        assert json.loads((folder / "shot.draft.json").read_text()) == {"draft_id": "d-1"}
        assert (folder / "shot-2.draft.json").exists() is draft

    def test_a_fetched_draft_never_replaces_a_plain_clip_of_its_name(self, mod, vendors, monkeypatch):
        """No details file stands beside it, so the name itself is the only guard."""
        self._fal(mod, monkeypatch, "COMPLETED", {"video": {"url": "https://cdn/d.mp4"}, "draft_id": "d-late"})
        folder = Path(mod.VIDEO_SAVE_DIR) / "generated-assets"
        folder.mkdir()
        (folder / "shot.mp4").write_bytes(b"a clip of another call")
        self._record(mod, "r-0008", draft=True, duration_seconds=5, reference_seconds=0)
        text, is_error = _run(mod._handle_fetch({"request_id": "r-0008", "save_path": "shot.mp4"}))
        assert not is_error and "shot-2.mp4" in text
        assert (folder / "shot.mp4").read_bytes() == b"a clip of another call"
        assert not (folder / "shot.draft.json").exists() and (folder / "shot-2.draft.json").exists()

    def test_a_job_with_no_record_is_asked_by_its_id(self, mod, vendors, monkeypatch):
        self._fal(mod, monkeypatch, "COMPLETED")
        text, is_error = _run(mod._handle_fetch({"request_id": "r-0003", "save_path": "found.mp4"}))
        assert not is_error
        assert (Path(mod.VIDEO_SAVE_DIR) / "generated-assets" / "found.mp4").exists()

    @pytest.mark.parametrize("state, why, words, error, kept", [
        ("IN_PROGRESS", "", "is still being made", False, True),
        ("IN_QUEUE", "", "is still being made", False, True),
        ("UNKNOWN", "", "fal knows no job r-0004 on this account", True, False),
        ("FAILED", "content policy", "stopped without a clip (content policy)", True, False),
        ("FAILED", "", "stopped without a clip (failed)", True, False),
    ])
    def test_a_job_that_is_not_finished_says_so(self, mod, vendors, monkeypatch, state, why, words, error, kept):
        self._fal(mod, monkeypatch, state, why=why)
        record = self._record(mod, "r-0004")
        text, is_error = _run(mod._handle_fetch({"request_id": "r-0004"}))
        assert words in text and is_error is error
        assert not list((Path(mod.VIDEO_SAVE_DIR)).rglob("*.mp4"))
        assert record.exists() is kept, "a job whose end is known is listed no more"

    def test_a_fetch_whose_download_fails_keeps_the_job(self, mod, vendors, monkeypatch):
        self._fal(mod, monkeypatch, "COMPLETED", {"video": {"url": "https://cdn/d.mp4"}, "draft_id": "d-5"})

        async def broken(url, path, *, deadline, key_for=None):
            raise RuntimeError("the connection dropped")

        monkeypatch.setattr(mod._vg_net, "download_to", broken)
        record = self._record(mod, "r-0006", draft=True, duration_seconds=5)
        text, is_error = _run(mod._handle_fetch({"request_id": "r-0006", "save_path": "s.mp4"}))
        assert is_error and "the connection dropped" in text and "fetch_video and that id" in text
        assert record.exists() and not list(Path(mod.VIDEO_SAVE_DIR).rglob("s*.draft.json"))

    @pytest.mark.parametrize("request_id", ["../../etc", "a b", "x" * 100, "abc", "abcd/../x", "abcd.json"])
    def test_a_request_id_that_is_no_id_is_refused(self, mod, vendors, request_id):
        text, is_error = _run(mod._handle_fetch({"request_id": request_id}))
        assert is_error and "letters, digits and dashes" in text

    def test_with_no_id_it_lists_what_was_never_saved(self, mod, vendors, monkeypatch, manifest):
        """A call that was cut answered nothing: its job is found here."""
        async def unasked(*a):
            raise AssertionError("the list asks fal nothing")

        monkeypatch.setattr(mod._vg_fal, "status", unasked)
        monkeypatch.setattr(mod, "FAL_API_KEY", "")
        self._record(mod, "job-older", age=3600, submitted_at="<b>never read</b>")
        self._record(mod, "job-newer")
        gone = self._record(mod, "job-gone", age=2 * 86400 + 60)
        (Path(mod.VIDEO_SAVE_DIR) / ".video-jobs" / "not an id.json").write_text("{}")
        text, is_error = _run(mod._handle_fetch({}))
        assert not is_error
        assert text.index("job-newer, submitted ") < text.index("job-older, submitted ")
        assert "job-gone" not in text and not gone.exists() and "never read" not in text and "not an id" not in text
        assert "generated-assets" in text
        block = _parse_costs_block(manifest["costs"], "video-gen-mcp")
        assert mcp_cost_engine.evaluate("video-gen-mcp", "fetch_video", {}, block).amount == 0

    def test_an_empty_list_says_so(self, mod, vendors):
        assert _run(mod._handle_fetch({"request_id": " "})) == ("No job waits for its clip in this workspace.", False)

    def test_a_long_list_is_bounded(self, mod, vendors, monkeypatch):
        monkeypatch.setattr(mod, "JOBS_LISTED", 2)
        for i in range(5):
            self._record(mod, f"job-000{i}", age=100 * (i + 1))
        text, _ = _run(mod._handle_fetch({}))
        assert "job-0000" in text and "job-0001" in text and "job-0002" not in text and "And 3 older." in text

    def test_a_job_is_recorded_from_the_submit_to_the_saved_clip(self, mod, vendors):
        _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5}))
        assert vendors.records == ["req-0001.json"], "while the call waits"
        assert not (Path(mod.VIDEO_SAVE_DIR) / ".video-jobs" / "req-0001.json").exists(), "once the clip is saved"

    def test_a_calls_start_removes_records_fal_has_forgotten(self, mod, vendors):
        old, young = self._record(mod, "job-old1", age=2 * 86400 + 60), self._record(mod, "job-young", age=86400)
        _run(mod._handle_generate({"prompt": "x", "model": _S, "duration_seconds": 5}))
        assert not old.exists() and young.exists()

    def test_the_fetch_path_is_declared(self, manifest):
        assert manifest["tool_arg_paths"]["fetch_video"] == {"save_path": {"mode": "write", "relative_anchor": "workspace:generated-assets"}}

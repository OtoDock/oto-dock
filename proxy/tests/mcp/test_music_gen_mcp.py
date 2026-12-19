"""Unit tests for music-gen-mcp (ElevenLabs music + sound effects).

The MCP code lives outside the proxy's import path; ``load_mcp_server``
imports it by file location. HTTP is mocked — either by stubbing the module's
``_eleven_post`` helper (handler-level tests) or by swapping in an
``httpx.MockTransport`` (wire-level tests) — so no live key is ever needed.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from tests._paths import CUSTOM_MCPS, load_mcp_server
from tests.mcp.media_charge import charge


def _blocks(result):
    """An answer's text blocks: a list of them, or an error result's."""
    return getattr(result, "content", result)


MCP_DIR = CUSTOM_MCPS / "music-gen-mcp"


def _http_error(status: int, body: dict | None = None) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "https://api.elevenlabs.io/v1/music")
    resp = httpx.Response(status, json=body or {}, request=req)
    return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)


def _import_server_with_env(monkeypatch, **env):
    """Re-import the server module after setting env vars (module-level
    constants snapshot at import time)."""
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.delenv("AUDIO_SAVE_DIR", raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return load_mcp_server(MCP_DIR)


def _stub_generation(monkeypatch, mod, audio=b"ID3-fake-mp3", hook_ok=True):
    """Stub the ElevenLabs POST + dashboard hook; return the captured calls."""
    calls = {}

    async def fake_post(path, body):
        calls["path"] = path
        calls["body"] = body
        return audio

    async def fake_player(file_path, title):
        calls["played"] = (file_path, title)
        return hook_ok

    monkeypatch.setattr(mod, "_eleven_post", fake_post)
    monkeypatch.setattr(mod, "_push_audio_player", fake_player)
    return calls


# ───────────────────────────── manifest invariants ──────────────────────────


class TestManifest:
    @pytest.fixture()
    def manifest(self):
        return json.loads((MCP_DIR / "manifest.json").read_text())

    def test_identity_and_server(self, manifest):
        assert manifest["name"] == "music-gen-mcp"
        assert manifest["category"] == "custom"
        assert manifest["server"] == {
            "runtime": "python",
            "transport": "stdio",
            "command": "venv/bin/python",
            "args": ["server.py"],
            "tool_timeout_sec": 600,   # a composition past Codex's 60 s default
        }

    def test_key_delivered_via_secret_instance_field(self, manifest):
        fields = manifest["instances"]["fields"]
        assert [f["key"] for f in fields] == ["ELEVENLABS_API_KEY"]
        assert fields[0]["secret"] is True
        assert fields[0]["input_type"] == "password"

    def test_workspace_path_role(self, manifest):
        assert manifest["path_env"] == {"AUDIO_SAVE_DIR": {"role": "workspace"}}

    def test_save_paths_declared_for_write_gating(self, manifest):
        for tool in ("compose_music", "sound_effect"):
            assert manifest["tool_arg_paths"][tool]["save_path"] == {"mode": "write", "relative_anchor": "workspace:generated-assets"}

    def test_explicit_assignment_no_hosted(self, manifest):
        assert manifest["assignment_mode"] == "explicit"
        assert "hosted" not in manifest


class TestCosts:
    """The cost a person sees, at ElevenLabs' API list price
    (https://elevenlabs.io/pricing/api): Eleven Music $0.15 a minute, Sound
    Effects $0.12 a minute. A subscription's credits are billed by the
    vendor. Every row reads the arguments: a length rounds up to the whole
    second, and a call that names none gets the tool's own length (30 s of
    music, and 30 s for a sound effect of automatic length, the longest the
    model makes, since the page names no price for a length it picks)."""

    @pytest.fixture()
    def block(self):
        from services.mcp.mcp_registry import _parse_costs_block

        manifest = json.loads((MCP_DIR / "manifest.json").read_text())
        return _parse_costs_block(manifest["costs"], "music-gen-mcp")

    @pytest.fixture()
    def mod(self, monkeypatch, tmp_path):
        return _import_server_with_env(monkeypatch, AUDIO_SAVE_DIR=str(tmp_path), ELEVENLABS_API_KEY="xi-test")

    def _cost(self, block, tool, args):
        from services.mcp import mcp_cost_engine

        return mcp_cost_engine.evaluate("music-gen-mcp", tool, {"prompt": "p", **args}, block).amount

    @pytest.mark.parametrize(("args", "seconds"), [({}, 30), ({"duration_seconds": 30}, 30),
                                                   ({"duration_seconds": 120}, 120),
                                                   ({"duration_seconds": 2.5}, 3),
                                                   ({"duration_seconds": 300}, 300)])
    def test_a_track_costs_its_length(self, block, args, seconds):
        assert self._cost(block, "compose_music", args) == pytest.approx(0.15 / 60 * seconds)

    @pytest.mark.parametrize(("args", "seconds"), [({"duration_seconds": 4}, 4), ({"duration_seconds": 0.5}, 1),
                                                   ({"duration_seconds": 30}, 30), ({}, 30)])
    def test_a_sound_effect_costs_its_length(self, block, args, seconds):
        assert self._cost(block, "sound_effect", args) == pytest.approx(0.12 / 60 * seconds)

    def test_a_call_with_no_length_costs_the_tools_own(self, mod, block):
        """A track is the tool's own default, and a sound effect the longest the model makes."""
        rate = {r.tool: r.extra["duration_seconds"] for r in block.rules if r.extra}
        none = {r.tool: r.amount for r in block.rules if not r.extra}
        own = {"compose_music": mod.DEFAULT_MUSIC_SECONDS, "sound_effect": mod.SFX_MAX_SECONDS}
        assert none == {tool: pytest.approx(rate[tool] * seconds) for tool, seconds in own.items()}
        for tool, seconds in own.items():
            assert self._cost(block, tool, {}) == self._cost(block, tool, {"duration_seconds": seconds})

    def test_the_tools_own_length_is_the_one_it_sends(self, monkeypatch, mod):
        calls = _stub_generation(monkeypatch, mod)
        asyncio.run(mod._handle_compose({"prompt": "p"}))
        assert calls["body"]["music_length_ms"] == mod.DEFAULT_MUSIC_SECONDS * 1000
        asyncio.run(mod._handle_sfx({"prompt": "p"}))
        assert "duration_seconds" not in calls["body"]

    def test_every_row_counts_at_most_the_seconds_its_tool_takes(self, mod, block):
        own = {"compose_music": mod.MUSIC_MAX_SECONDS, "sound_effect": mod.SFX_MAX_SECONDS}
        assert {r.tool: r.multiply_max for r in block.rules if r.extra} == own

    @pytest.mark.parametrize("default", [1, 1000])
    @pytest.mark.parametrize(("tool", "given", "amount"), [
        ("compose_music", 300, 0.75), ("compose_music", 10 ** 6, 0.75), ("compose_music", float("inf"), 0.75),
        ("sound_effect", 30, 0.06), ("sound_effect", "9" * 400, 0.06)])
    def test_the_most_a_call_counts(self, monkeypatch, block, tool, given, amount, default):
        """The default an admin's own tool takes touches no row of this one."""
        from services.mcp import mcp_cost_engine

        monkeypatch.setattr(mcp_cost_engine, "DEFAULT_MULTIPLY_MAX", default)
        assert self._cost(block, tool, {"duration_seconds": given}) == pytest.approx(amount)

    @pytest.mark.parametrize(("tool", "args"), [
        ("compose_music", {}), ("compose_music", {"prompt": "p", "duration_seconds": 400}),
        ("sound_effect", {"prompt": " "}), ("sound_effect", {"prompt": "p", "duration_seconds": 40}),
    ])
    def test_a_refusal_is_an_error_result(self, mod, tool, args):
        handler = mod._handle_compose if tool == "compose_music" else mod._handle_sfx
        result = asyncio.run(handler(args))
        assert result.isError and result.content[0].text.startswith("Error")


class TestWhatIsCounted:
    """What an install counts agrees with what ElevenLabs bills, through the
    platform's own steps on the three engines (``media_charge``): what it made
    or may have made is a plain answer and counted, the rest an error."""

    CALLS = [("compose_music", {"prompt": "a tune", "duration_seconds": 60}, 0.15),
             ("sound_effect", {"prompt": "a door", "duration_seconds": 10}, 0.02)]

    @pytest.fixture()
    def mod(self, monkeypatch, tmp_path):
        mod = _import_server_with_env(monkeypatch, AUDIO_SAVE_DIR=str(tmp_path), ELEVENLABS_API_KEY="xi-test")
        _stub_generation(monkeypatch, mod)
        return mod

    def _ran(self, monkeypatch, mod, tool, args, *, vendor=None):
        if vendor is not None:
            async def post(path, body):
                raise vendor
            monkeypatch.setattr(mod, "_eleven_post", post)
        result = asyncio.run(mod.call_tool(tool, dict(args)))
        return _blocks(result)[0].text, *charge(monkeypatch, "music-gen-mcp", tool, args, result)

    @pytest.mark.parametrize(("tool", "args", "price"), CALLS)
    def test_what_worked_is_counted(self, monkeypatch, mod, tool, args, price):
        _text, failed, dollars = self._ran(monkeypatch, mod, tool, args)
        assert not failed and dollars == pytest.approx(price)

    @pytest.mark.parametrize(("tool", "args", "price"), CALLS)
    @pytest.mark.parametrize("vendor", [
        httpx.ReadTimeout(""), httpx.ReadError("reset"), httpx.RemoteProtocolError("Server disconnected"),
        httpx.DecodingError("bad gzip")])
    def test_a_lost_answer_is_counted(self, monkeypatch, mod, tool, args, price, vendor):
        text, failed, dollars = self._ran(monkeypatch, mod, tool, args, vendor=vendor)
        assert not failed and dollars == pytest.approx(price)
        assert text.startswith("Not saved, and counted: ElevenLabs may have made this audio and billed it.\n")

    @pytest.mark.parametrize(("tool", "args", "price"), CALLS)
    def test_an_answer_with_no_audio_is_counted(self, monkeypatch, tmp_path, tool, args, price):
        """A refusal is an HTTP error there, so an answer of 200 was generated."""
        mod = _import_server_with_env(monkeypatch, AUDIO_SAVE_DIR=str(tmp_path), ELEVENLABS_API_KEY="xi-test")
        real = httpx.AsyncClient
        monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: real(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"")), **kw))
        text, failed, dollars = self._ran(monkeypatch, mod, tool, args)
        assert not failed and dollars == pytest.approx(price) and not list(tmp_path.rglob("*.mp3"))
        assert text == ("Not saved, and counted: ElevenLabs may have made this audio and billed it.\n"
                        "Its answer held no audio. Making it again is billed again.")

    @pytest.mark.parametrize(("tool", "args", "price"), CALLS)
    def test_audio_that_cannot_be_saved_is_counted(self, monkeypatch, mod, tool, args, price):
        def full(self, data):
            raise OSError("no space left")
        monkeypatch.setattr(Path, "write_bytes", full)
        text, failed, dollars = self._ran(monkeypatch, mod, tool, args)
        assert not failed and dollars == pytest.approx(price)
        assert text.startswith("Not saved, and counted: ElevenLabs made this audio and billed it.\n"
                               "It could not be saved: no space left.")

    @pytest.mark.parametrize(("tool", "args", "price"), CALLS)
    def test_a_folder_that_cannot_be_named_after_the_call_is_counted(self, monkeypatch, mod, tool, args, price):
        def refuse(*_a):
            raise ValueError("no such folder")
        monkeypatch.setattr(mod, "_get_save_path", refuse)
        _text, failed, dollars = self._ran(monkeypatch, mod, tool, args)
        assert not failed and dollars == pytest.approx(price)

    @pytest.mark.parametrize(("tool", "args", "price"), CALLS)
    @pytest.mark.parametrize("vendor", [
        httpx.ConnectError("refused"), httpx.ConnectTimeout(""), httpx.PoolTimeout(""), httpx.WriteError("reset"),
        httpx.WriteTimeout(""), RuntimeError("anything else"), _http_error(401), _http_error(429),
        _http_error(422, {"detail": "too long"}), _http_error(500)])
    def test_what_was_never_made_is_free(self, monkeypatch, mod, tool, args, price, vendor):
        text, failed, dollars = self._ran(monkeypatch, mod, tool, args, vendor=vendor)
        assert failed and dollars == 0 and text.startswith("Error")

    @pytest.mark.parametrize(("tool", "args"), [
        ("compose_music", {"prompt": "p", "duration_seconds": 1_000_000}), ("compose_music", {"prompt": " "}),
        ("sound_effect", {"prompt": "p", "duration_seconds": 31}), ("sound_effect", {"prompt": "p", "duration_seconds": "long"}),
        ("compose_music", {"prompt": "p", "model": "music_v9"})])
    def test_a_refusal_is_free(self, monkeypatch, mod, tool, args):
        _text, failed, dollars = self._ran(monkeypatch, mod, tool, args)
        assert failed and dollars == 0


# ───────────────────────────── _get_save_path ────────────────────────────────


class TestGetSavePath:
    @pytest.fixture()
    def mod(self, monkeypatch, tmp_path):
        return _import_server_with_env(monkeypatch, AUDIO_SAVE_DIR=str(tmp_path))

    def test_default_lands_in_generated_assets(self, mod, tmp_path):
        path = mod._get_save_path(None, "music")
        assert path.startswith(str(tmp_path / "generated-assets" / "music_"))
        assert path.endswith(".mp3")
        assert (tmp_path / "generated-assets").is_dir()

    def test_bare_filename_drops_into_generated_assets(self, mod, tmp_path):
        assert mod._get_save_path("theme.mp3", "music") == str(
            tmp_path / "generated-assets" / "theme.mp3"
        )

    def test_relative_subdir_honored(self, mod, tmp_path):
        assert mod._get_save_path("projects/launch/theme.mp3", "music") == str(
            tmp_path / "projects" / "launch" / "theme.mp3"
        )
        assert (tmp_path / "projects" / "launch").is_dir()

    def test_absolute_under_workspace_kept(self, mod, tmp_path):
        target = tmp_path / "cuts" / "final.mp3"
        assert mod._get_save_path(str(target), "music") == str(target)

    def test_absolute_outside_reanchored(self, mod, tmp_path):
        assert mod._get_save_path("/etc/evil.mp3", "music") == str(
            tmp_path / "generated-assets" / "evil.mp3"
        )

    def test_parent_traversal_reanchored(self, mod, tmp_path):
        assert mod._get_save_path("../escape.mp3", "music") == str(
            tmp_path / "generated-assets" / "escape.mp3"
        )

    def test_missing_save_dir_fails_loudly(self, monkeypatch):
        mod = _import_server_with_env(monkeypatch)
        with pytest.raises(RuntimeError, match="AUDIO_SAVE_DIR"):
            mod._get_save_path(None, "music")


# ───────────────────────────── input validation ─────────────────────────────


class TestValidation:
    @pytest.fixture()
    def mod(self, monkeypatch, tmp_path):
        return _import_server_with_env(
            monkeypatch, AUDIO_SAVE_DIR=str(tmp_path), ELEVENLABS_API_KEY="xi-test",
        )

    def test_compose_requires_prompt(self, mod):
        (res,) = _blocks(asyncio.run(mod._handle_compose({})))
        assert res.text == "Error: prompt is required."

    def test_sfx_requires_prompt(self, mod):
        (res,) = _blocks(asyncio.run(mod._handle_sfx({"prompt": "  "})))
        assert res.text == "Error: prompt is required."

    def test_missing_key_names_the_admin_page(self, monkeypatch, tmp_path):
        mod = _import_server_with_env(monkeypatch, AUDIO_SAVE_DIR=str(tmp_path))
        (res,) = _blocks(asyncio.run(mod._handle_compose({"prompt": "calm piano"})))
        assert "ELEVENLABS_API_KEY" in res.text
        assert "music-gen-mcp admin page" in res.text

    @pytest.mark.parametrize("duration", [2, 301, 0, -5])
    def test_compose_duration_out_of_range(self, mod, duration):
        (res,) = _blocks(asyncio.run(mod._handle_compose(
            {"prompt": "calm piano", "duration_seconds": duration}
        )))
        assert "duration_seconds must be between 3 and 300" in res.text

    def test_compose_duration_not_a_number(self, mod):
        (res,) = _blocks(asyncio.run(mod._handle_compose(
            {"prompt": "calm piano", "duration_seconds": "long"}
        )))
        assert "must be a number" in res.text

    def test_music_v1_is_no_longer_offered(self, mod):
        # ElevenLabs removes music_v1 on 2027-01-31; the listed schema
        # refuses it with the allowed values, so the model calls again.
        tools = {t.name: t for t in asyncio.run(mod.list_tools())}
        schema = tools["compose_music"].inputSchema["properties"]["model"]
        assert schema["enum"] == ["music_v2_5", "music_v2"]
        assert schema["default"] == "music_v2_5"
        result = asyncio.run(mod.call_tool("compose_music", {"prompt": "x", "model": "music_v1"}))
        assert result.isError
        assert '"music_v2_5", "music_v2"' in result.content[0].text
        (res,) = _blocks(asyncio.run(mod._handle_compose({"prompt": "x", "model": "music_v1"})))
        assert res.text.startswith("Error: unknown model")

    def test_compose_unknown_model(self, mod):
        (res,) = _blocks(asyncio.run(mod._handle_compose(
            {"prompt": "calm piano", "model": "music_v9"}
        )))
        assert "unknown model" in res.text

    @pytest.mark.parametrize("duration", [0.4, 30.5])
    def test_sfx_duration_out_of_range(self, mod, duration):
        (res,) = _blocks(asyncio.run(mod._handle_sfx(
            {"prompt": "chime", "duration_seconds": duration}
        )))
        assert "duration_seconds must be between 0.5 and 30" in res.text

    @pytest.mark.parametrize("influence", [-0.1, 1.5])
    def test_sfx_prompt_influence_out_of_range(self, mod, influence):
        (res,) = _blocks(asyncio.run(mod._handle_sfx(
            {"prompt": "chime", "prompt_influence": influence}
        )))
        assert "prompt_influence must be between 0 and 1" in res.text


# ───────────────────────────── happy paths ──────────────────────────────────


class TestGeneration:
    @pytest.fixture()
    def mod(self, monkeypatch, tmp_path):
        return _import_server_with_env(
            monkeypatch, AUDIO_SAVE_DIR=str(tmp_path), ELEVENLABS_API_KEY="xi-test",
        )

    def test_compose_writes_file_and_reports_path(self, mod, monkeypatch, tmp_path):
        calls = _stub_generation(monkeypatch, mod, audio=b"MP3DATA")
        (res,) = _blocks(asyncio.run(mod._handle_compose({
            "prompt": "uplifting launch track",
            "duration_seconds": 45,
            "instrumental": True,
        })))
        assert calls["path"] == "/v1/music"
        assert calls["body"] == {
            "prompt": "uplifting launch track",
            "music_length_ms": 45000,
            "model_id": "music_v2_5",
            "force_instrumental": True,
        }
        saved = calls["played"][0]
        assert saved.startswith(str(tmp_path / "generated-assets" / "music_"))
        assert Path(saved).read_bytes() == b"MP3DATA"
        assert f"Saved to: {saved}" in res.text
        assert "Audio player displayed to user." in res.text

    def test_compose_save_path_and_model_v2(self, mod, monkeypatch, tmp_path):
        calls = _stub_generation(monkeypatch, mod)
        (res,) = _blocks(asyncio.run(mod._handle_compose({
            "prompt": "ambient pad",
            "model": "music_v2",
            "save_path": "launch/theme.mp3",
        })))
        assert calls["body"]["model_id"] == "music_v2"
        assert calls["body"]["music_length_ms"] == 30000  # default duration
        assert f"Saved to: {tmp_path / 'launch' / 'theme.mp3'}" in res.text

    def test_sfx_minimal_body_omits_optional_params(self, mod, monkeypatch, tmp_path):
        calls = _stub_generation(monkeypatch, mod, audio=b"SFXDATA")
        (res,) = _blocks(asyncio.run(mod._handle_sfx({"prompt": "soft chime"})))
        assert calls["path"] == "/v1/sound-generation"
        # ElevenLabs removes the default SFX model on 2027-03-01: name v3.
        assert calls["body"] == {"text": "soft chime", "loop": False,
                                 "model_id": "eleven_text_to_sound_v3"}
        saved = calls["played"][0]
        assert saved.startswith(str(tmp_path / "generated-assets" / "sfx_"))
        assert Path(saved).read_bytes() == b"SFXDATA"
        assert f"Saved to: {saved}" in res.text
        assert res.text.startswith("Generated a sound effect of automatic length.")

    def test_sfx_answer_says_its_length(self, mod, monkeypatch):
        _stub_generation(monkeypatch, mod)
        (res,) = _blocks(asyncio.run(mod._handle_sfx({"prompt": "door slam", "duration_seconds": 2.5})))
        assert res.text.startswith("Generated a 2.5s sound effect.")

    def test_sfx_full_body(self, mod, monkeypatch):
        calls = _stub_generation(monkeypatch, mod)
        asyncio.run(mod._handle_sfx({
            "prompt": "rain ambience",
            "duration_seconds": 12,
            "loop": True,
            "prompt_influence": 0.7,
        }))
        assert calls["body"] == {
            "text": "rain ambience",
            "loop": True,
            "model_id": "eleven_text_to_sound_v3",
            "duration_seconds": 12.0,
            "prompt_influence": 0.7,
        }

    def test_hook_failure_still_returns_saved_path(self, mod, monkeypatch):
        _stub_generation(monkeypatch, mod, hook_ok=False)
        (res,) = _blocks(asyncio.run(mod._handle_sfx({"prompt": "chime"})))
        assert "Saved to:" in res.text
        assert "displayed" not in res.text


# ───────────────────────────── API error surfacing ──────────────────────────


class TestApiErrors:
    @pytest.fixture()
    def mod(self, monkeypatch, tmp_path):
        return _import_server_with_env(
            monkeypatch, AUDIO_SAVE_DIR=str(tmp_path), ELEVENLABS_API_KEY="xi-test",
        )

    def _raise_status(self, monkeypatch, mod, err):
        async def fake_post(path, body):
            raise err
        monkeypatch.setattr(mod, "_eleven_post", fake_post)

    def test_401_points_at_the_key(self, mod, monkeypatch):
        self._raise_status(monkeypatch, mod, _http_error(401))
        (res,) = _blocks(asyncio.run(mod._handle_compose({"prompt": "calm piano"})))
        assert "rejected the API key (401)" in res.text
        assert "ELEVENLABS_API_KEY" in res.text

    def test_422_surfaces_validation_detail(self, mod, monkeypatch):
        err = _http_error(422, {"detail": [{"msg": "music_length_ms too large"}]})
        self._raise_status(monkeypatch, mod, err)
        (res,) = _blocks(asyncio.run(mod._handle_sfx({"prompt": "chime"})))
        assert "ElevenLabs API error 422" in res.text
        assert "music_length_ms too large" in res.text

    def test_no_file_written_on_api_error(self, mod, monkeypatch, tmp_path):
        self._raise_status(monkeypatch, mod, _http_error(500))
        asyncio.run(mod._handle_compose({"prompt": "calm piano"}))
        assert not (tmp_path / "generated-assets").exists()


# ───────────────────────────── wire-level (_eleven_post) ────────────────────


class TestElevenPost:
    def _client_factory(self, handler):
        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient  # captured before the monkeypatch below

        def factory(**kwargs):
            kwargs.pop("transport", None)
            return real_client(transport=transport, **kwargs)

        return factory

    def test_auth_header_and_output_format(self, monkeypatch, tmp_path):
        mod = _import_server_with_env(
            monkeypatch, AUDIO_SAVE_DIR=str(tmp_path), ELEVENLABS_API_KEY="xi-wire",
        )
        seen = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen["key"] = request.headers.get("xi-api-key")
            seen["format"] = request.url.params.get("output_format")
            seen["path"] = request.url.path
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, content=b"AUDIO")

        monkeypatch.setattr(mod.httpx, "AsyncClient", self._client_factory(handler))
        audio = asyncio.run(mod._eleven_post("/v1/music", {"prompt": "x"}))
        assert audio == b"AUDIO"
        assert seen == {
            "key": "xi-wire",
            "format": "mp3_44100_128",
            "path": "/v1/music",
            "body": {"prompt": "x"},
        }

    def test_empty_response_body_raises(self, monkeypatch, tmp_path):
        mod = _import_server_with_env(
            monkeypatch, AUDIO_SAVE_DIR=str(tmp_path), ELEVENLABS_API_KEY="xi-wire",
        )
        monkeypatch.setattr(
            mod.httpx, "AsyncClient",
            self._client_factory(lambda request: httpx.Response(200, content=b"")),
        )
        with pytest.raises(RuntimeError, match="no audio"):
            asyncio.run(mod._eleven_post("/v1/sound-generation", {"text": "x"}))

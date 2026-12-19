"""HTTP tests for audio policy, turn classifier, audio settings, and per-user
audio preferences.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth.providers import UserContext, get_current_user


@pytest.fixture
def client(temp_db):
    from api.audio import audio as audio_router

    app = FastAPI()
    app.include_router(audio_router.router)

    async def _admin():
        # ``user-admin`` is seeded by temp_db (needed for the prefs FK).
        return UserContext(sub="user-admin", email="admin@test.com", name="Admin",
                           role="admin", agents=[], agent_roles={})

    app.dependency_overrides[get_current_user] = _admin
    return TestClient(app)


# --- policy ---------------------------------------------------------------

def test_policy_default_and_update(client):
    p = client.get("/v1/admin/audio/policy").json()
    assert p["chat_enabled"] is True
    assert p["chat_user_policy"] == "native_preferred"
    assert p["show_experimental"] is False
    resp = client.put("/v1/admin/audio/policy", json={"chat_user_policy": "user_choice", "show_experimental": True})
    assert resp.status_code == 200
    p = client.get("/v1/admin/audio/policy").json()
    assert p["chat_user_policy"] == "user_choice" and p["show_experimental"] is True


def test_policy_chat_enabled_kill_switch(client):
    resp = client.put("/v1/admin/audio/policy", json={"chat_enabled": False})
    assert resp.status_code == 200
    assert client.get("/v1/admin/audio/policy").json()["chat_enabled"] is False
    resp = client.put("/v1/admin/audio/policy", json={"chat_enabled": True})
    assert resp.status_code == 200
    assert client.get("/v1/admin/audio/policy").json()["chat_enabled"] is True


def test_policy_rejects_invalid(client):
    r = client.put("/v1/admin/audio/policy", json={"chat_user_policy": "bogus"})
    assert r.status_code == 400


def test_platform_only_needs_a_usable_provider_and_a_refusal_writes_nothing(client):
    r = client.put("/v1/admin/audio/policy", json={"chat_user_policy": "platform_only", "chat_enabled": False})
    assert r.status_code == 400
    assert r.json()["detail"] == "Add a speech provider under Setup, Audio before choosing Platform only."
    p = client.get("/v1/admin/audio/policy").json()
    assert p["chat_user_policy"] == "native_preferred" and p["chat_enabled"] is True
    # A usable chat default for one modality is enough.
    from storage.identity import credential_store
    from storage.prefs import audio_provider_store
    row = audio_provider_store.create_provider({
        "provider_type": "tts", "provider_name": "cartesia", "credential_key": "audio-cartesia",
    })
    credential_store.set_infra_credentials("audio-cartesia", {"API_KEY": "sk-x"})
    audio_provider_store.set_default(row["id"], "chat")
    r = client.put("/v1/admin/audio/policy", json={"chat_user_policy": "platform_only"})
    assert r.status_code == 200
    assert client.get("/v1/admin/audio/policy").json()["chat_user_policy"] == "platform_only"
    # The released values stay accepted without a provider (a provider taken
    # off chat loses its default).
    audio_provider_store.update_provider(row["id"], {"enabled_for_chat": False})
    assert audio_provider_store.get_default_provider("tts", "chat") is None
    for value in ("native_only", "native_preferred", "user_choice"):
        assert client.put("/v1/admin/audio/policy", json={"chat_user_policy": value}).status_code == 200


# --- turn classifier ------------------------------------------------------

def test_turn_classifier_active_from_direct_llm(client):
    # Active iff a Groq key exists in the Direct LLM execution layer (its single
    # source). No groq subscription yet → inactive; no enable/model fields.
    assert client.get("/v1/admin/audio/turn-classifier").json() == {"active": False}

    # Add a Groq key to the Direct LLM layer → the classifier becomes active.
    from storage.billing import subscription_store
    subscription_store.add_subscription(
        layer="direct-llm", provider="groq", auth_type="api_key",
        owner_sub="", contribute_platform=True,
        credential_data={"api_key": "gsk-test"},
    )
    assert client.get("/v1/admin/audio/turn-classifier").json()["active"] is True

    # The old enable/model + credential endpoints are gone.
    resp = client.put("/v1/admin/audio/turn-classifier", json={"enabled": False})
    assert resp.status_code == 405
    resp = client.put("/v1/admin/audio/turn-classifier/credential", json={"value": "x"})
    assert resp.status_code == 404


# --- audio settings -------------------------------------------------------

def test_audio_settings_roundtrip_and_policy_excluded(client):
    resp = client.put("/v1/admin/audio/settings", json={"vad_threshold": "0.55"})
    assert resp.status_code == 200
    s = client.get("/v1/admin/audio/settings").json()
    assert s["vad_threshold"] == "0.55"
    # Policy keys live behind /policy, not the settings bag.
    client.put("/v1/admin/audio/policy", json={"chat_user_policy": "native_only"})
    s = client.get("/v1/admin/audio/settings").json()
    assert "chat_user_policy" not in s and "show_experimental" not in s
    assert "chat_enabled" not in s


# --- user prefs -----------------------------------------------------------

def test_language_candidates_are_validated_to_the_supported_set(client):
    resp = client.put("/v1/admin/audio/settings", json={"language_candidates": "el-GR, xx, en, el"})
    assert resp.status_code == 200
    assert client.get("/v1/admin/audio/settings").json()["language_candidates"] == "el,en"
    client.put("/v1/admin/audio/settings", json={"language_candidates": "zz"})
    assert client.get("/v1/admin/audio/settings").json()["language_candidates"] == "en,el,de,es,fr,it"


def test_identifier_settings_are_validated(client):
    # The cap is fixed (8), never this host's CPU count: the daemon clamps
    # the value again to its own machine on read.
    for raw, want in (("0", "1"), ("2", "2"), ("9999", "8"), (" 1 ", "1")):
        assert client.put("/v1/admin/audio/settings", json={"language_identify_threads": raw}).status_code == 200
        assert client.get("/v1/admin/audio/settings").json()["language_identify_threads"] == want
    assert client.put("/v1/admin/audio/settings", json={"language_identify_threads": "many"}).status_code == 400
    for raw, want in (("yes", "true"), ("0", "false"), ("True", "true"), ("no", "false")):
        assert client.put("/v1/admin/audio/settings", json={"language_identify_enabled": raw}).status_code == 200
        assert client.get("/v1/admin/audio/settings").json()["language_identify_enabled"] == want
    assert client.put("/v1/admin/audio/settings", json={"language_identify_enabled": "maybe"}).status_code == 400


def test_the_dictation_limit_is_whole_seconds_within_its_bounds(client):
    """1 to 60 minutes, as the admin's field offers them; a refused value
    writes nothing."""
    for raw, want in (("900", "900"), (60, "60"), (" 3600 ", "3600")):
        assert client.put("/v1/admin/audio/settings", json={"chat_stt_max_seconds": raw}).status_code == 200
        assert client.get("/v1/admin/audio/settings").json()["chat_stt_max_seconds"] == want
    for bad in ("59", 3601, "ten", "90.5", "900.0", 900.5, True, "", -60):
        r = client.put("/v1/admin/audio/settings", json={"chat_stt_max_seconds": bad})
        assert r.status_code == 400, bad
        assert r.json()["detail"] == "The dictation limit is from 1 to 60 minutes."
    assert client.get("/v1/admin/audio/settings").json()["chat_stt_max_seconds"] == "3600"
    # A good value beside a bad limit: neither is written.
    r = client.put("/v1/admin/audio/settings", json={"vad_threshold": "0.62", "chat_stt_max_seconds": "5"})
    assert r.status_code == 400
    settings = client.get("/v1/admin/audio/settings").json()
    assert settings.get("vad_threshold") != "0.62" and settings["chat_stt_max_seconds"] == "3600"


def test_the_admin_field_offers_the_routes_bounds():
    """The dashboard's field is in minutes: its bounds are the route's."""
    from api.audio import audio as audio_router
    from tests._paths import REPO_ROOT
    source = (REPO_ROOT / "dashboard/src/components/audio/DictationLimitRow.tsx").read_text()
    assert f"const MIN_MINUTES = {audio_router.DICTATION_LIMIT_MIN_S // 60}\n" in source
    assert f"const MAX_MINUTES = {audio_router.DICTATION_LIMIT_MAX_S // 60}\n" in source


def test_user_audio_prefs_roundtrip(client):
    p = client.get("/v1/users/me/audio-prefs").json()
    assert p["stt_mode"] == "auto" and p["tts_voice_map"] == {}
    r = client.put("/v1/users/me/audio-prefs", json={"tts_mode": "platform", "stt_language": "en"})
    assert r.status_code == 200 and r.json()["tts_mode"] == "platform"
    assert client.get("/v1/users/me/audio-prefs").json()["stt_language"] == "en"


def test_user_audio_prefs_rejects_bad_mode(client):
    r = client.put("/v1/users/me/audio-prefs", json={"stt_mode": "bogus"})
    assert r.status_code == 400


def test_audio_settings_are_checked_before_any_is_written(client):
    # A bad value after a good one: nothing is written.
    r = client.put("/v1/admin/audio/settings", json={"vad_threshold": "0.61", "language_identify_threads": "many"})
    assert r.status_code == 400
    assert client.get("/v1/admin/audio/settings").json().get("vad_threshold") != "0.61"
    # A JSON array or object is refused, never stored as its text.
    for bad in (["a", "b"], {"k": "v"}):
        r = client.put("/v1/admin/audio/settings", json={"wake_word_threshold": bad})
        assert r.status_code == 400 and "wake_word_threshold" in r.json()["detail"]
    assert "wake_word_threshold" not in client.get("/v1/admin/audio/settings").json()

"""The hook path gate for every role: a link in the shared workspace to
another person's file is refused and a shared file is served, for a
contributor, an editor, a run with no person and a Shared-only viewer; an
admin on the admin agent stays in its own agent; an editor's resolve-path
answer is judged where it lands. The listen hook's place against the
program guard's table, its body, a terminal and another engine. Stand-in
folders inside each test's own temporary folder."""
from types import SimpleNamespace

import pytest

import config
from api.hooks import paths


@pytest.fixture
def tree(tmp_path, monkeypatch):
    agents = tmp_path / "agents"
    agent = agents / "pa"
    shared = agent / "workspace"
    alice = agent / "users" / "alice" / "workspace"
    bob = agent / "users" / "bob" / "workspace"
    other = agents / "other-agent" / "workspace"
    for d in (shared, alice, bob, other):
        d.mkdir(parents=True)
    (bob / "notes.png").write_bytes(b"bob's")
    (other / "notes.png").write_bytes(b"theirs")
    (shared / "team.png").write_bytes(b"team")
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    monkeypatch.setattr("auth.path_policy._AGENTS_DIR", agents.resolve())
    return agents, shared, alice, bob, other


def _session(monkeypatch, sid, **kw):
    from auth.path_policy import SecurityContext
    from core.session import session_state
    base = dict(role="viewer", username="alice", agent="pa", is_admin_agent=False,
                session_scope="user")
    base.update(kw)
    monkeypatch.setitem(session_state._session_security, sid, SecurityContext(**base))
    return sid


@pytest.mark.asyncio
@pytest.mark.parametrize("kw", [
    dict(role="contributor"), dict(role="editor"),
    dict(role="editor", username="", session_scope="agent"),
    dict(role="viewer", username="dave", session_scope="agent"),
], ids=["contributor", "editor", "no-person-run", "shared-only-viewer"])
async def test_a_shared_workspace_link_to_another_persons_file_is_refused(tree, monkeypatch, kw):
    _agents, shared, _alice, bob, _other = tree
    (shared / "pic.png").symlink_to(bob / "notes.png")
    sid = _session(monkeypatch, "sess-probe", **kw)
    host, _res = await paths._classify_and_pull(sid, "pa/workspace/pic.png")
    assert host is None
    host, _res = await paths._classify_and_pull(sid, "pa/workspace/team.png")
    assert host is not None and host.read_bytes() == b"team"


@pytest.mark.asyncio
async def test_an_admin_on_the_admin_agent_stays_in_its_own_agent(tree, monkeypatch):
    agents, _shared, alice, _bob, other = tree
    (alice / "far.png").symlink_to(other / "notes.png")
    cache = agents / ".remote-host-cache" / "sess-else"
    cache.mkdir(parents=True)
    (cache / "x.png").write_bytes(b"else")
    (alice / "cache.png").symlink_to(cache / "x.png")
    sid = _session(monkeypatch, "sess-admin", role="admin", is_admin_agent=True)
    for raw in ("pa/users/alice/workspace/far.png", "pa/users/alice/workspace/cache.png"):
        host, _res = await paths._classify_and_pull(sid, raw)
        assert host is None, raw


@pytest.mark.asyncio
async def test_an_editor_route_answer_is_judged_where_it_lands(tree, monkeypatch):
    from unittest.mock import AsyncMock, patch

    from fastapi import HTTPException
    _agents, shared, _alice, bob, _other = tree
    (shared / "pic.png").symlink_to(bob / "notes.png")
    sid = _session(monkeypatch, "sess-ed", role="editor")
    with patch("api.hooks.paths.verify_session_match_async", new_callable=AsyncMock):
        for writing in (False, True):
            with pytest.raises(HTTPException) as err:
                await paths.resolve_path(paths.ResolvePathRequest(
                    session_id=sid, path="/workspace/pic.png", writing=writing),
                    authorization="Bearer x")
            assert err.value.status_code == 403


# --- the listen hook (api/hooks/listen.py) ------------------------------------

def _sound(path, data=b"ID3 sound"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def guarded(tree, tmp_path):
    """The program guard's table (``codex_session._sound_items``' rows) as
    files of the stand-in agent ``pa``: each engine's own folder of the
    person and of the agent, links into them, another person's file and a
    link out of the tree."""
    agents, shared, alice, bob, _other = tree
    agent = agents / "pa"
    _sound(alice / "uploads" / "kept.wav")
    _sound(shared / "shared.wav")
    _sound(bob / "bob.wav")
    for rel in ("users/alice/.codex/auth.wav", "users/alice/.claude/n.wav", "users/alice/.CODEX/x.wav",
                "workspace/.codex/auth.wav", "workspace/.claude/n.wav"):
        _sound(agent / rel)
    (alice / "in.wav").symlink_to(agent / "users" / "alice" / ".codex" / "auth.wav")
    (alice / "codexdir").symlink_to(agent / "users" / "alice" / ".codex", target_is_directory=True)
    (shared / "in.wav").symlink_to(agent / "workspace" / ".codex" / "auth.wav")
    (shared / "sub").mkdir()
    outside = _sound(tmp_path / "outside.wav")
    (alice / "link.wav").symlink_to(outside)
    return agent


_PERSON_ROWS = [
    ("pa/users/alice/.codex/auth.wav", "engine"), ("/pa/users/alice/.claude/n.wav", "engine"),
    ("pa/users/alice/workspace/../.codex/auth.wav", "engine"), ("pa/users/alice/workspace/in.wav", "engine"),
    ("pa/users/alice/workspace/codexdir/auth.wav", "engine"), ("pa/users/alice/.CODEX/x.wav", "engine"),
    ("pa/workspace/.codex/auth.wav", "engine"), ("pa/workspace/.claude/n.wav", "engine"),
    ("pa/users/bob/workspace/bob.wav", "unread"), ("pa/users/alice/../bob/workspace/bob.wav", "unread"),
    ("pa/users/alice/workspace/link.wav", "unread"), ("other-agent/workspace/notes.png", "unread"),
    ("pa/users/alice/workspace", "no file"), ("pa/users/alice/workspace/uploads/missing.wav", "no file"),
    ("pa/users/alice/workspace/uploads/kept.wav", ""), ("/pa/users/alice/workspace/uploads/kept.wav", ""),
    ("pa/workspace/shared.wav", ""),
]
_AGENT_ROWS = [
    ("pa/workspace/.codex/auth.wav", "engine"), ("pa/workspace/.claude/n.wav", "engine"),
    ("pa/workspace/sub/../.codex/auth.wav", "engine"), ("pa/workspace/in.wav", "engine"),
    ("pa/users/bob/workspace/bob.wav", "unread"), ("pa/workspace/sub", "no file"),
    ("pa/workspace/shared.wav", ""),
]


@pytest.mark.parametrize(("scope", "path", "why"), [
    *(("a person's chat", path, why) for path, why in _PERSON_ROWS),
    *(("a run as the agent", path, why) for path, why in _AGENT_ROWS),
])
def test_the_listen_hook_hears_no_file_the_program_guard_refuses(guarded, monkeypatch, scope, path, why):
    """An engine's own folder, plainly, by ``..``, by a link to the file and
    to the folder and in other capitals, in both scopes; another person's
    file plainly and by ``..``; a link out of the tree; a folder; a missing
    file: none is heard. What the session may read is, the shared workspace
    in a person's own chat included."""
    kw = (dict(role="editor") if scope == "a person's chat"
          else dict(role="editor", username="", session_scope="agent"))
    sid = _session(monkeypatch, "sess-listen", **kw)
    from core.session import session_state
    found, reason = paths.heard_file(sid, session_state.get_session_security(sid), path)
    assert reason == why, path
    assert (found is None) == bool(why)
    if found is not None:
        assert found == config.AGENTS_DIR / path.lstrip("/") and found.is_file()


@pytest.fixture
def asking(tree, monkeypatch):
    """The hook's answer with the binding checked, for a person's session."""
    from unittest.mock import AsyncMock

    from api.hooks import listen
    monkeypatch.setattr(listen, "verify_api_key_async", AsyncMock())
    monkeypatch.setattr(listen, "verify_session_match_async", AsyncMock())
    sid = _session(monkeypatch, "sess-ask", role="editor")
    _sound(tree[2] / "clip.mp3")

    async def ask(**body):
        return await listen.answer({"session_id": sid, "path": "pa/users/alice/workspace/clip.mp3",
                                    "seconds": 30, **body}, "Bearer x")
    return SimpleNamespace(ask=ask, sid=sid, listen=listen)


@pytest.mark.asyncio
@pytest.mark.parametrize(("field", "value", "sentence"), [
    ("session_id", 7, "UNREADABLE"), ("session_id", None, "UNREADABLE"), ("session_id", "", "UNREADABLE"),
    ("session_id", ["sess-ask"], "UNREADABLE"),
    ("path", 7, "UNREADABLE"), ("path", None, "UNREADABLE"), ("path", "", "UNREADABLE"),
    ("path", ["clip.mp3"], "UNREADABLE"), ("path", "clip\x00.mp3", "UNREADABLE"),
    ("seconds", "30", "SECONDS"), ("seconds", True, "SECONDS"), ("seconds", None, "SECONDS"),
    ("seconds", [30], "SECONDS"), ("seconds", float("nan"), "SECONDS"), ("seconds", float("inf"), "SECONDS"),
    ("seconds", 0, "SECONDS"), ("seconds", -1, "SECONDS"), ("seconds", 60.001, "SECONDS"),
])
async def test_a_body_with_a_wrong_type_in_a_field_is_a_no_with_its_sentence(asking, field, value, sentence):
    assert await asking.ask(**{field: value}) == {"hear": False, "sentence": getattr(asking.listen, sentence)}


@pytest.mark.asyncio
async def test_a_path_past_the_longest_a_system_opens_is_unreadable_and_never_judged(asking, monkeypatch):
    from unittest.mock import AsyncMock

    from api.hooks import paths
    from auth import check_call
    from core.session import session_manager
    asked: list = []
    monkeypatch.setattr(paths, "heard_file", lambda *a: asked.append(a) or (None, paths.PLACE_UNREAD))
    forwards = next(layer for layer in session_manager.get_all_layers().values()
                    if layer.capabilities.behaviour.tool_sound_forward)
    holder = SimpleNamespace(sound_refusal=AsyncMock(return_value=""))
    monkeypatch.setattr(session_manager, "find_layer_for_session", lambda _sid: holder)
    monkeypatch.setattr(session_manager, "engine_layer_for_session", lambda _sid: forwards)
    longest = "pa/users/alice/workspace/" + "a" * check_call.PATH_FIELD_MAX_CHARS
    assert await asking.ask(path=longest[:check_call.PATH_FIELD_MAX_CHARS + 1]) == {
        "hear": False, "sentence": asking.listen.UNREADABLE}
    assert asked == []
    await asking.ask(path=longest[:check_call.PATH_FIELD_MAX_CHARS])
    assert len(asked) == 1


@pytest.mark.asyncio
async def test_a_length_too_large_for_a_number_is_the_lengths_no_and_logs_nothing(asking, caplog):
    """A whole number of four hundred digits is no float: the length's own
    sentence, as for any length out of range, and no error in the log."""
    import logging
    with caplog.at_level(logging.DEBUG, logger="otodock"):
        for seconds in (10 ** 400, -(10 ** 400)):
            assert await asking.ask(seconds=seconds) == {"hear": False, "sentence": asking.listen.SECONDS}
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


_DOOR_BODIES = {
    "empty": b"",
    "the wrong shape": b"[]",
    "a 400-digit length": b'{"session_id": "sess-ask", "path": "a.mp3", "seconds": ' + b"9" * 400 + b"}",
    "a good body": b'{"session_id": "sess-ask", "path": "a.mp3", "seconds": 30}',
}


def _door():
    """The hook's own route, as a client reaches it."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from api.hooks import listen
    app = FastAPI()
    app.include_router(listen.router)
    return TestClient(app)


@pytest.mark.parametrize("body", list(_DOOR_BODIES))
@pytest.mark.parametrize("authorization", [None, "Basic eDp5", "Bearer not-a-token"])
def test_a_caller_with_no_credential_gets_the_callbacks_refusal_whatever_the_body(
        caplog, authorization, body):
    """Who calls is judged before the body, by the refusal of the other
    callbacks (``verify_session_match_async``): the same status and the same
    words, and nothing in the log."""
    import asyncio
    import logging

    from fastapi import HTTPException

    from api.sessions.sessions import verify_session_match_async
    client = _door()
    with pytest.raises(HTTPException) as callbacks:
        asyncio.run(verify_session_match_async(authorization, "sess-ask", accept_callback=True))
    headers = {"Content-Type": "application/json"}
    if authorization is not None:
        headers["Authorization"] = authorization
    with caplog.at_level(logging.DEBUG, logger="otodock"):
        answer = client.post("/v1/hooks/listen", content=_DOOR_BODIES[body], headers=headers)
    assert answer.status_code == callbacks.value.status_code == 401
    assert answer.json() == {"detail": callbacks.value.detail}
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.asyncio
async def test_a_body_that_is_no_json_object_is_a_no_with_its_sentence(asking):
    from unittest.mock import AsyncMock
    for body in ([], "clip", None, 30):
        assert await asking.listen.answer(body, "Bearer x") == {"hear": False, "sentence": asking.listen.UNREADABLE}
    request = SimpleNamespace(json=AsyncMock(side_effect=ValueError("not JSON")))
    assert await asking.listen.hook_listen(request, "Bearer x") == {"hear": False, "sentence": asking.listen.UNREADABLE}


@pytest.mark.asyncio
async def test_a_binding_that_fails_and_a_session_nobody_holds_are_a_no(asking, monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    assert await asking.ask() == {"hear": False, "sentence": asking.listen.NO_SESSION}
    monkeypatch.setattr(asking.listen, "verify_session_match_async",
                        AsyncMock(side_effect=HTTPException(status_code=401, detail="Invalid API key")))
    assert await asking.ask() == {"hear": False, "sentence": asking.listen.NO_SESSION}
    assert await asking.ask(session_id="sess-unknown") == {"hear": False, "sentence": asking.listen.NO_SESSION}


@pytest.mark.asyncio
async def test_an_error_inside_the_hook_is_a_no_with_its_sentence_and_its_trace(asking, monkeypatch, caplog):
    import logging

    def broken(_sid):
        raise RuntimeError("the store is gone")
    monkeypatch.setattr(asking.listen, "get_session_security", broken)
    with caplog.at_level(logging.ERROR, logger="otodock"):
        assert await asking.ask() == {"hear": False, "sentence": asking.listen.FAILED}
    assert [r.getMessage() for r in caplog.records] == ["listen: an ask was not judged"]


@pytest.mark.asyncio
async def test_a_terminal_chat_is_a_no(asking, monkeypatch):
    from core.session import interactive_registry
    monkeypatch.setitem(interactive_registry._sessions, asking.sid, SimpleNamespace(execution_path="codex-cli"))
    assert await asking.ask() == {"hear": False, "sentence": asking.listen.TERMINAL}


@pytest.mark.asyncio
async def test_an_engine_that_passes_no_tools_sound_on_is_a_no(asking, monkeypatch):
    """Every engine that leaves the capability unset, whoever holds the
    session: the verdict is not even asked."""
    from core.session import session_manager
    asked: list = []

    async def sound_refusal(sid):
        asked.append(sid)
        return ""
    holder = SimpleNamespace(sound_refusal=sound_refusal)
    others = [layer for layer in session_manager.get_all_layers().values()
              if not layer.capabilities.behaviour.tool_sound_forward]
    assert {layer.capabilities.name for layer in others} == {"claude-code-cli", "direct-llm"}
    for engine in others:
        monkeypatch.setattr(session_manager, "find_layer_for_session", lambda _sid: holder)
        monkeypatch.setattr(session_manager, "engine_layer_for_session", lambda _sid, e=engine: e)
        assert await asking.ask() == {"hear": False, "sentence": asking.listen.ENGINE}
    assert asked == []


def test_the_sentences_say_what_is_so_in_twenty_words_or_fewer():
    from api.hooks import listen
    from core.session import sound_count
    names = ("UNREADABLE", "SECONDS", "NO_SESSION", "TERMINAL", "ENGINE", "MODEL", "ENDPOINT", "ACCOUNT",
             "UNREAD", "ENGINE_FOLDER", "NO_FILE", "FULL", "FAILED")
    sentences = [getattr(listen, name) for name in names]
    assert len(set(sentences)) == len(names)
    for text in sentences:
        assert "cannot hear" not in text and "can't hear" not in text, text
        for one in text.replace(". ", ".\n").splitlines():
            assert len(one.split()) <= 20, one
    assert sound_count.LIMIT_S == 900.0 and "900 seconds" in listen.FULL
    assert listen.CLIP_MAX_S == 60.0 and "at most 60 seconds" in listen.SECONDS

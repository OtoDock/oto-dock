"""An item's chat (``services/apps/item_chats.py``, the ``link_item`` hook).

Load-bearing: the chat is the calling session's own, read by the platform,
never an argument; a meeting's session, a call's chat, an app press, an
outside session and a session two chat rows name link nothing; on a shared
app linking takes the editor tier; the newest link of an item wins; a link
goes with its chat and with its app. A press of a button that names
``chat_of`` goes to the item's chat only when that chat takes the person's
press now; a chat of another person, one with a live terminal and a refusal
that lasts send it to a chat of the presser's own; a meeting answers its
sentence; no link answers the button's own fallback.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import config
from app import app
from auth.path_policy import SecurityContext
from core.session import session_state
from services.apps import item_chats
from storage import database as task_store
from storage.pg import get_conn

client = TestClient(app)
AGENT = "items-agent"
SID = "sess-items-alice"


@pytest.fixture
def row(tmp_path, monkeypatch):
    agents = tmp_path / "agents"
    (agents / AGENT / "workspace").mkdir(parents=True)
    monkeypatch.setattr(config, "AGENTS_DIR", agents)
    from storage.agents import agent_store
    if not agent_store.get_agent(AGENT):
        agent_store.create_agent(AGENT, "Items", created_by="user-admin")
    task_store.upsert_user("alice-sub", "alice@test.com", "Alice", "member")
    with get_conn() as conn:
        conn.execute("UPDATE users SET username=%s WHERE sub=%s", ("alice", "alice-sub"))
        conn.commit()
    task_store.add_user_agent("alice-sub", AGENT, "editor", "test")
    app_row = task_store.upsert_app(AGENT, "", None, "board", title="Board", rel_path="workspace/apps/board",
                                    kind="folder")
    _session(SID, role="editor")
    yield app_row
    session_state._session_security.pop(SID, None)


def _session(sid: str, *, role: str, **extra) -> None:
    session_state.set_session_security(sid, SecurityContext(
        role=role, username="alice", agent=AGENT, is_admin_agent=False, **extra))


def _chat(chat_id: str, sid: str, owner: str = "alice-sub") -> None:
    task_store.create_chat(chat_id, owner, AGENT)
    with get_conn() as conn:
        conn.execute("UPDATE chats SET session_id=%s WHERE id=%s", (sid, chat_id))
        conn.commit()


def _link(item: str, sid: str = SID, **body):
    payload = {"session_id": sid, "slug": "board", "item": item, "visibility": "agent", **body}
    with patch("api.hooks.app_deploy.verify_session_match_async"), patch("api.hooks.pins.verify_session_match_async"):
        return client.post("/v1/hooks/apps/item-chat", json=payload, headers={"Authorization": "Bearer dummy"})


def test_a_session_links_its_own_chat_and_the_newest_link_wins(row):
    _chat("chat-one", SID)
    r = _link("cand-17")
    assert r.status_code == 200, r.text
    assert item_chats.chat_of(row, "cand-17") == "chat-one"
    other = "sess-items-other"
    _session(other, role="editor")
    try:
        _chat("chat-two", other)
        assert _link("cand-17", sid=other).status_code == 200
        assert item_chats.chat_of(row, "cand-17") == "chat-two"
    finally:
        session_state._session_security.pop(other, None)


def test_the_chat_is_never_taken_from_the_call(row):
    _chat("chat-own", SID)
    _chat("chat-else", "sess-items-elsewhere")
    assert _link("cand-1", chat_id="chat-else").status_code == 200
    assert item_chats.chat_of(row, "cand-1") == "chat-own"


def test_a_session_with_no_chat_or_two_chats_links_nothing(row):
    assert _link("cand-2").json()["detail"] == item_chats.NO_CHAT
    _chat("chat-a", SID)
    _chat("chat-b", SID)
    assert _link("cand-2").json()["detail"] == item_chats.SEVERAL_CHATS
    assert item_chats.chat_of(row, "cand-2") is None


@pytest.mark.parametrize("extra, sentence", [({"app_press": True}, item_chats.PRESS)])
def test_an_app_press_links_nothing(row, extra, sentence):
    _session(SID, role="editor", **extra)
    _chat("chat-press", SID)
    assert _link("cand-3").json()["detail"] == sentence


def test_a_meeting_and_a_call_link_nothing(row, monkeypatch):
    from api.hooks import routing
    from services.phone import call_chats
    _chat("chat-meet", SID)
    real = routing.resolve_hook_route
    monkeypatch.setattr(routing, "resolve_hook_route",
                        lambda sid: routing.HookRoute(queue_session_id=sid, is_meeting=True))
    assert _link("cand-4").json()["detail"] == item_chats.MEETING
    monkeypatch.setattr(routing, "resolve_hook_route", real)
    monkeypatch.setattr(call_chats, "holds", lambda chat_id: chat_id == "chat-meet")
    assert _link("cand-4").json()["detail"] == item_chats.CALL
    assert item_chats.chat_of(row, "cand-4") is None


def test_a_shared_app_s_link_takes_the_editor_tier(row):
    _session(SID, role="contributor")
    _chat("chat-low", SID)
    r = _link("cand-5")
    assert r.status_code == 403 and r.json()["detail"] == item_chats.SHARED_ROLE
    assert item_chats.chat_of(row, "cand-5") is None


def test_a_key_the_app_may_not_use_is_refused(row):
    _chat("chat-key", SID)
    assert _link("a b").json()["detail"] == item_chats.ITEM_REFUSED
    assert _link("x" * 129).json()["detail"] == item_chats.ITEM_REFUSED


def test_a_link_goes_with_its_chat_and_with_its_app(row):
    _chat("chat-gone", SID)
    assert _link("cand-6").status_code == 200
    task_store.delete_chat("chat-gone")
    assert item_chats.chat_of(row, "cand-6") is None
    _chat("chat-kept", SID)
    assert _link("cand-7").status_code == 200
    with get_conn() as conn:
        conn.execute("DELETE FROM pinned_apps WHERE id=%s", (row["id"],))
        conn.commit()
        left = conn.execute("SELECT COUNT(*) AS n FROM app_item_chats WHERE app_id=%s", (row["id"],)).fetchone()
    assert left["n"] == 0


def test_an_install_from_before_the_table_gets_it_at_its_start(row):
    from storage.apps.schema import migrate_apps
    with get_conn() as conn:
        conn.execute("DROP TABLE app_item_chats")
        migrate_apps(conn)
        conn.commit()
        found = conn.execute("SELECT to_regclass('app_item_chats') AS t").fetchone()
    assert found["t"] == "app_item_chats"


NOTE = [{"id": "note", "label": "Send note", "type": "send_prompt", "prompt": "About {{cand}}",
         "chat_of": "cand"}]


@pytest.fixture
def press(row, monkeypatch):
    from auth.providers import UserContext, get_current_user
    from ws import artifact_interactions as ai
    canonical = task_store.canonical_actions_json(NOTE)
    notes = task_store.upsert_app(AGENT, "", None, "notes", title="Notes", rel_path="workspace/apps/notes.html",
                                  actions_json=canonical)
    assert task_store.approve_app_actions(notes["id"], task_store.actions_sig(canonical), "user-admin")
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    _chat("chat-alice", "sess-press-alice")
    _chat("chat-bob", "sess-press-bob", owner="bob-sub")

    def as_person(sub: str, role: str = "member", agent_role: str = "editor") -> None:
        user = UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role=role, agents=[AGENT],
                           agent_roles={AGENT: agent_role})
        app.dependency_overrides[get_current_user] = lambda: user

    def ask(cand: str):
        ai._rate.clear()
        return client.post(f"/v1/apps/{notes['id']}/actions/note/route", json={"args": {"cand": cand}}).json()
    as_person("alice-sub")
    yield type("Press", (), {"row": task_store.get_app(notes["id"]), "ask": staticmethod(ask),
                             "as_person": staticmethod(as_person)})
    app.dependency_overrides.pop(get_current_user, None)
    ai._rate.clear()


def test_a_press_from_an_app_placed_in_another_agent_is_asked_for_that_agent(press):
    """The route judges a press for the agent whose page asks: a prompt
    button of an app placed there goes nowhere, and the page makes no chat
    first. The app's own page asks for its own agent."""
    from ws import artifact_interactions as ai
    ai._rate.clear()
    url = f"/v1/apps/{press.row['id']}/actions/note/route"
    there = client.post(url, json={"args": {"cand": "cand-1"}, "agent": "elsewhere-agent"}).json()
    assert there == {"ok": False, "reason": "app not available in this chat"}, there
    ai._rate.clear()
    assert client.post(url, json={"args": {"cand": "cand-1"}, "agent": AGENT}).json()["ok"] is True


def test_a_press_goes_to_its_item_s_chat_when_it_takes_the_presser_s_press(press):
    item_chats.link(press.row, "cand-1", "chat-alice")
    assert press.ask("cand-1") == {"ok": True, "where": "item", "chat_id": "chat-alice"}


def test_a_numeric_key_from_the_page_reaches_the_item_s_chat(press):
    from ws import artifact_interactions as ai
    item_chats.link(press.row, "17", "chat-alice")
    ai._rate.clear()
    answer = client.post(f"/v1/apps/{press.row['id']}/actions/note/route", json={"args": {"cand": 17}}).json()
    assert answer == {"ok": True, "where": "item", "chat_id": "chat-alice"}
    ai._rate.clear()
    flag = client.post(f"/v1/apps/{press.row['id']}/actions/note/route", json={"args": {"cand": True}}).json()
    assert flag == {"ok": True, "where": "none"}


def test_no_link_answers_the_button_s_own_fallback(press):
    assert press.ask("cand-9") == {"ok": True, "where": "none"}
    assert press.ask("a b") == {"ok": True, "where": "none"}


def test_another_person_s_chat_and_a_live_terminal_send_the_note_to_a_chat_of_one_s_own(press, monkeypatch):
    from core.session import interactive_registry
    item_chats.link(press.row, "cand-2", "chat-bob")
    assert press.ask("cand-2") == {"ok": True, "where": "own"}
    press.as_person("user-admin", role="admin")
    assert press.ask("cand-2") == {"ok": True, "where": "own"}, "an admin's right to open a chat is no press"
    press.as_person("alice-sub")
    item_chats.link(press.row, "cand-3", "chat-alice")
    monkeypatch.setattr(interactive_registry, "find_live_for_chat", lambda chat_id, **k: object())
    assert press.ask("cand-3") == {"ok": True, "where": "own"}


def test_a_meeting_answers_its_sentence_and_a_lasting_refusal_a_chat_of_one_s_own(press, monkeypatch):
    from core.session import visibility
    item_chats.link(press.row, "cand-4", "chat-alice")
    no_meeting = task_store.get_active_meeting_for_chat
    monkeypatch.setattr(task_store, "get_active_meeting_for_chat", lambda chat_id: {"id": "m-1"})
    assert press.ask("cand-4") == {"ok": False, "reason": "meeting in progress"}
    monkeypatch.setattr(task_store, "get_active_meeting_for_chat", no_meeting)
    monkeypatch.setattr(visibility, "drive_refusal",
                        lambda chat, *a, **k: "Only its owner can continue this chat." if chat.get("id") else "")
    assert press.ask("cand-4") == {"ok": True, "where": "own"}
    # A person who will never press into the chat hears that during a meeting
    # too: the rules that last are asked first, one answer at all times.
    monkeypatch.setattr(task_store, "get_active_meeting_for_chat", lambda chat_id: {"id": "m-1"})
    assert press.ask("cand-4") == {"ok": True, "where": "own"}


SO_AGENT = "items-so-agent"


@pytest.fixture
def shared_only(row):
    """A Shared-only agent, its viewer and its editor, and an approved app
    with a button that names an item's chat and one that makes a chat."""
    from auth.providers import UserContext, get_current_user
    from storage.agents import agent_store
    from ws import artifact_interactions as ai
    if not agent_store.get_agent(SO_AGENT):
        agent_store.create_agent(SO_AGENT, "Shared only", created_by="user-admin", collaborative=False,
                                 default_scope="agent")
    for sub, role in (("so-viewer", "viewer"), ("so-editor", "editor")):
        task_store.upsert_user(sub, f"{sub}@test.com", sub, "member")
        task_store.add_user_agent(sub, SO_AGENT, role, "test")
    actions = NOTE + [{"id": "fresh", "label": "New", "type": "send_prompt", "prompt": "Start", "new_chat": True}]
    canonical = task_store.canonical_actions_json(actions)
    notes = task_store.upsert_app(SO_AGENT, "", None, "notes", title="Notes",
                                  rel_path="workspace/apps/notes.html", actions_json=canonical)
    assert task_store.approve_app_actions(notes["id"], task_store.actions_sig(canonical), "user-admin")
    task_store.create_chat("so-chat-editor", "so-editor", SO_AGENT)

    def ask(sub: str, action: str, args=None, **body):
        user = UserContext(sub=sub, email=f"{sub}@test.com", name=sub, role="member", agents=[SO_AGENT],
                           agent_roles={SO_AGENT: "viewer" if sub == "so-viewer" else "editor"})
        app.dependency_overrides[get_current_user] = lambda: user
        ai._rate.clear()
        return client.post(f"/v1/apps/{notes['id']}/actions/{action}/route", json={"args": args, **body}).json()
    yield type("SharedOnly", (), {"row": task_store.get_app(notes["id"]), "ask": staticmethod(ask)})
    app.dependency_overrides.pop(get_current_user, None)
    ai._rate.clear()


def _chats_of(agent: str) -> int:
    with get_conn() as conn:
        return conn.execute("SELECT count(*) AS n FROM chats WHERE agent = %s", (agent,)).fetchone()["n"]


def test_a_press_that_would_make_a_chat_its_person_may_not_drive_is_refused_first(shared_only):
    """On a Shared-only agent the chat a press makes is the agent's shared
    one: below the editor role the route answers the drive rule's sentence
    before any chat exists, for a new_chat button, a button with no link
    and one whose item's chat is not the presser's. An editor passes."""
    before = _chats_of(SO_AGENT)
    fresh = shared_only.ask("so-viewer", "fresh")
    from core.sandbox.session_config_dir import SHARED_ONLY_BELOW_EDITOR
    assert fresh == {"ok": False, "reason": SHARED_ONLY_BELOW_EDITOR}, fresh
    sentence = fresh["reason"]
    assert shared_only.ask("so-viewer", "note", {"cand": "c-none"}) == {"ok": False, "reason": sentence}
    item_chats.link(shared_only.row, "c-editor", "so-chat-editor")
    assert shared_only.ask("so-viewer", "note", {"cand": "c-editor"}) == {"ok": False, "reason": sentence}
    # With a chat open, the button's fallback goes into it: no chat is made.
    assert shared_only.ask("so-viewer", "note", {"cand": "c-none"}, chat_open=True) == {"ok": True, "where": "none"}
    assert shared_only.ask("so-editor", "fresh") == {"ok": True, "where": "new"}
    assert shared_only.ask("so-editor", "note", {"cand": "c-none"}) == {"ok": True, "where": "none"}
    assert _chats_of(SO_AGENT) == before


def _agent_run_chat(run_id: str) -> str:
    """A run of the agent's own (agent scope) and its chat, as the scheduler
    leaves them."""
    from core.session import session_kind
    from tests.tasks._run_rows import set_status
    chat_id = session_kind.task_chat_id(run_id)
    task_store.create_chat(chat_id, f"task::{AGENT}", AGENT, "auto", source_type="task")
    task_store.create_run(run_id, f"dyn-{run_id}", AGENT, "delegate", None, "go", "delegate", "agent", "alice-sub")
    set_status(run_id, status="completed", chat_id=chat_id)
    return chat_id


def test_a_press_into_a_run_of_the_agent_s_own_takes_the_editor_tier(press):
    """A run's chat of the agent's own takes an editor's press; a person
    below the editor tier may not open it, so their note goes to a chat of
    their own."""
    chat_id = _agent_run_chat("run-items-1")
    item_chats.link(press.row, "cand-run", chat_id)
    assert press.ask("cand-run") == {"ok": True, "where": "item", "chat_id": chat_id}
    for below in ("viewer", "contributor"):
        press.as_person("alice-sub", agent_role=below)
        assert press.ask("cand-run") == {"ok": True, "where": "own"}, below


def test_a_person_who_may_not_open_the_item_s_chat_hears_nothing_of_it(press, monkeypatch):
    """The open check comes first: a meeting held in a run's chat a viewer
    may not open answers a chat of their own, never "meeting in progress"."""
    chat_id = _agent_run_chat("run-items-2")
    item_chats.link(press.row, "cand-meet", chat_id)
    monkeypatch.setattr(task_store, "get_active_meeting_for_chat",
                        lambda cid: {"id": "m-1"} if cid == chat_id else None)
    press.as_person("alice-sub", agent_role="viewer")
    assert press.ask("cand-meet") == {"ok": True, "where": "own"}
    press.as_person("alice-sub", agent_role="editor")
    assert press.ask("cand-meet") == {"ok": False, "reason": "meeting in progress"}


def test_an_app_keeps_its_newest_links_up_to_the_cap(row, monkeypatch):
    import time

    from storage.apps import db_app_items
    monkeypatch.setattr(db_app_items, "LINKS_MAX", 2)
    for item, chat in (("k1", "chat-k1"), ("k2", "chat-k2"), ("k3", "chat-k3")):
        task_store.create_chat(chat, "alice-sub", AGENT)
        item_chats.link(row, item, chat)
        time.sleep(0.002)
    assert [item_chats.chat_of(row, k) for k in ("k1", "k2", "k3")] == [None, "chat-k2", "chat-k3"]


def test_an_outside_session_links_no_chat_even_past_the_route_lists(row):
    """The route lists refuse an outside session first; the reader refuses
    it too, for a session that names one chat."""
    _chat("chat-outside", "sess-items-outside")
    outside = type("Ctx", (), {"is_external": True, "app_press": False})()
    assert item_chats.chat_of_session(outside, "sess-items-outside", meeting=False) == ("", item_chats.OUTSIDE)
    inside = type("Ctx", (), {"is_external": False, "app_press": False})()
    assert item_chats.chat_of_session(inside, "sess-items-outside", meeting=False) == ("chat-outside", "")


def test_a_session_s_token_reaches_the_hook_and_an_outside_a_press_or_a_wrap_up_does_not():
    from auth.external_endpoints import (
        is_external_endpoint_allowed,
        is_press_endpoint_allowed,
        is_session_endpoint_allowed,
        is_wrapup_endpoint_allowed,
    )
    path = "/v1/hooks/apps/item-chat"
    assert is_session_endpoint_allowed("POST", path, AGENT)
    assert not is_external_endpoint_allowed("POST", path)
    assert not is_press_endpoint_allowed("POST", path)
    assert not is_wrapup_endpoint_allowed("POST", path)

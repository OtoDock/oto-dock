"""A picture of an app drawn as the person of a chat (decision 56).

``person_render.person_of_chat`` answers only in a chat that one person alone
reads and drives while the agent works there for them: each of its nine steps
refuses when the one fact it reads changes. The render as that person runs
with no egress, writes no line in the app's log, keeps nothing under the
release root, judges the person's own access, and its viewer token names
them; its inbox is the app's agent's alone.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from auth import render_principal as rp
from core import placement
from services.apps import person_render as pr
from storage import database as task_store
from tests.fixtures.ws_dashboard_harness import make_test_agent

SID = "sess-person-render"


@pytest.fixture
def chat(temp_db, monkeypatch):
    """Alice's own chat on a collaborative agent, a turn of hers running in
    it on the platform, and a shared app of the agent she may see."""
    from core.config import spender
    from core.session import key_rows, session_state, turn_holder
    slug = make_test_agent()
    task_store.upsert_user("alice-sub", "alice@test.com", "Alice", "member")
    task_store.add_user_agent("alice-sub", slug, "editor", "test")
    task_store.upsert_user("bob-sub", "bob@test.com", "Bob", "member")
    task_store.add_user_agent("bob-sub", slug, "editor", "test")
    task_store.create_chat("chat-alice", "alice-sub", slug)
    from storage.pg import get_conn
    with get_conn() as conn:
        conn.execute("UPDATE chats SET session_id=%s WHERE id=%s", (SID, "chat-alice"))
        conn.commit()
    app = task_store.upsert_app(slug, "", None, "board", title="Board", rel_path="workspace/apps/board",
                                kind="folder")
    username = task_store.get_username_by_sub("alice-sub") or "alice"
    facts = SimpleNamespace(
        ctx=SimpleNamespace(username=username, app_press=False, placement=placement.PlacementCapabilities()),
        client="dashboard", meeting=None, live=turn_holder.Live(SID, None, False, object()), serves=True, key=False)
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: facts.ctx if sid == SID else None)
    monkeypatch.setattr(session_state, "get_session_client_type", lambda sid: facts.client)
    monkeypatch.setattr(session_state, "get_meeting_session_info", lambda sid: facts.meeting)
    monkeypatch.setattr(turn_holder, "live", lambda c, **k: facts.live)
    monkeypatch.setattr(spender, "session_serves", lambda sid, c, sub, f: facts.serves)
    monkeypatch.setattr(key_rows, "drives", lambda cid, sid="": facts.key)
    return SimpleNamespace(slug=slug, app=app, facts=facts)


def _ask(w) -> pr.PersonOfChat | str:
    return asyncio.run(pr.person_of_chat(SID, task_store.get_app(w.app["id"])))


def test_the_person_of_their_own_chat_while_the_agent_works_for_them(chat):
    found = _ask(chat)
    assert isinstance(found, pr.PersonOfChat) and found.sub == "alice-sub" and found.chat["id"] == "chat-alice"


def _outside(ctx):
    ctx.subject_id = "outside-1"
    ctx.external_channel = "whatsapp"


@pytest.mark.parametrize("change, said", [
    (lambda f: setattr(f, "ctx", None), pr.NOT_A_PERSON),
    (lambda f: setattr(f.ctx, "app_press", True), pr.NOT_A_PERSON),
    (lambda f: setattr(f.ctx, "username", ""), pr.NOT_A_PERSON),
    (lambda f: (setattr(f.ctx, "role_cap", "viewer"), setattr(f.ctx, "role", "viewer")), pr.BELOW_ROLE),
    (lambda f: setattr(f, "client", "task"), pr.NOT_A_CHAT),
    (lambda f: setattr(f, "meeting", {"pump_session_id": "meeting-1"}), pr.IN_A_MEETING),
    (lambda f: setattr(f, "live", None), pr.NO_TURN),
    (lambda f: setattr(f, "serves", False), pr.NO_TURN),
    (lambda f: setattr(f, "key", True), pr.A_KEY),
    (lambda f: setattr(f.ctx, "placement", placement.PlacementCapabilities(kind=placement.KIND_ADMIN_REMOTE,
                                                                         machine_id="m-admin")),
     pr.AGENT_MACHINE),
], ids=["no context", "an app's press", "no person", "a session built below its person's role",
        "a task's session", "a meeting's session",
        "no turn runs", "the session serves another", "a key drives it", "an admin's machine"])
def test_each_session_fact_refuses_in_its_step(chat, change, said):
    change(chat.facts)
    assert _ask(chat) == said


class _Pump:
    """A pump that runs a turn on the chat's session, typed by ``typed_by``."""
    is_done = False
    session_id = SID

    def __init__(self, typed_by: str) -> None:
        self.typed_by = typed_by


@pytest.mark.parametrize("person, by, typed_by, said", [
    ("alice-sub", "", None, None),
    (None, "", None, None),
    (None, "", "", None),
    (None, "", "alice-sub", None),
    (None, "alice-sub", None, None),
    ("bob-sub", "", None, pr.ANOTHER_S_TURN),
    (None, "bob-sub", None, pr.ANOTHER_S_TURN),
    ("", "bob-sub", None, pr.ANOTHER_S_TURN),
    (None, "", "bob-sub", pr.ANOTHER_S_TURN),
], ids=["started for her", "a turn of no known person", "a pump nobody typed", "a pump she typed",
        "a turn of nobody she set up", "a turn started for another person",
        "a turn of nobody another person set up", "a turn of no person another person set up",
        "a pump another person typed"])
def test_a_turn_another_person_started_typed_or_set_up_draws_nothing(chat, monkeypatch, person, by, typed_by,
                                                                     said):
    """The careful read's probe B turned round: the turn's person, who typed
    it (``turn_holder.typist``) and who set it up are Alice or nobody."""
    from core.events import stream_pump
    from core.session import turn_holder
    chat.facts.live = turn_holder.Live(SID, person, False, object(), by)
    if typed_by is not None:
        monkeypatch.setitem(stream_pump._active_pumps, "chat-alice", _Pump(typed_by))
    found = _ask(chat)
    if said is None:
        assert isinstance(found, pr.PersonOfChat), found
    else:
        assert found == said


def test_an_outside_person_s_session_is_refused(chat, monkeypatch):
    from core.session import external_identity
    monkeypatch.setattr(external_identity, "is_external_ctx", lambda ctx: True)
    assert _ask(chat) == pr.NOT_A_PERSON


def test_each_chat_fact_refuses_in_its_step(chat, monkeypatch):
    from core.session import visibility
    from services.phone import call_chats
    from storage.pg import get_conn
    # A meeting held in the chat now.
    monkeypatch.setattr(task_store, "get_active_meeting_for_chat", lambda cid: {"id": "m-1"})
    assert _ask(chat) == pr.IN_A_MEETING
    monkeypatch.undo()
    _rebind(chat, monkeypatch)
    # Another person's chat: an admin's turn in it is never theirs.
    with get_conn() as conn:
        conn.execute("UPDATE chats SET user_sub='bob-sub' WHERE id='chat-alice'")
        conn.commit()
    assert _ask(chat) == pr.NOT_THEIR_CHAT
    with get_conn() as conn:
        conn.execute("UPDATE chats SET user_sub=%s WHERE id='chat-alice'",
                     (visibility.shared_chat_owner(chat.slug),))
        conn.commit()
    assert _ask(chat) == pr.NOT_THEIR_CHAT
    with get_conn() as conn:
        conn.execute("UPDATE chats SET user_sub='alice-sub', origin='delegated' WHERE id='chat-alice'")
        conn.commit()
    assert _ask(chat) == pr.SHARED_CHAT
    with get_conn() as conn:
        conn.execute("UPDATE chats SET origin='dashboard' WHERE id='chat-alice'")
        conn.commit()
    monkeypatch.setattr(call_chats, "holds", lambda cid: cid == "chat-alice")
    assert _ask(chat) == pr.SHARED_CHAT
    monkeypatch.setattr(call_chats, "holds", lambda cid: False)
    # Two chat rows name the session: no one chat is the session's.
    task_store.create_chat("chat-twin", "alice-sub", chat.slug)
    with get_conn() as conn:
        conn.execute("UPDATE chats SET session_id=%s WHERE id='chat-twin'", (SID,))
        conn.commit()
    assert _ask(chat) == pr.NOT_A_CHAT


def _rebind(chat, monkeypatch):
    """The fixture's stand-ins again after an ``undo``."""
    from core.config import spender
    from core.session import key_rows, session_state, turn_holder
    f = chat.facts
    monkeypatch.setattr(session_state, "get_session_security", lambda sid: f.ctx if sid == SID else None)
    monkeypatch.setattr(session_state, "get_session_client_type", lambda sid: f.client)
    monkeypatch.setattr(session_state, "get_meeting_session_info", lambda sid: f.meeting)
    monkeypatch.setattr(turn_holder, "live", lambda c, **k: f.live)
    monkeypatch.setattr(spender, "session_serves", lambda sid, c, sub, facts: f.serves)
    monkeypatch.setattr(key_rows, "drives", lambda cid, sid="": f.key)


def test_a_shared_only_agent_s_chat_hands_over_and_is_refused(chat, monkeypatch):
    from core.session import visibility
    monkeypatch.setattr(visibility, "is_shared_only", lambda agent: True)
    assert _ask(chat) == pr.SHARED_CHAT


def test_the_person_s_own_computer_is_theirs_and_another_s_is_not(chat, monkeypatch):
    from storage import remote_store
    chat.facts.ctx.placement = placement.PlacementCapabilities(kind=placement.KIND_USER_REMOTE, machine_id="m-1")
    owner = {"m-1": "alice-sub"}
    monkeypatch.setattr(remote_store, "get_remote_machine", lambda mid: {"id": mid, "registered_by": owner[mid]})
    monkeypatch.setattr(placement, "machine_is_personal", lambda m: True)
    assert isinstance(_ask(chat), pr.PersonOfChat)
    owner["m-1"] = "bob-sub"
    assert _ask(chat) == pr.AGENT_MACHINE


def test_the_person_s_rights_are_read_now_from_the_store(chat):
    """The session keeps its context; the person who lost the agent, or
    who may not see the app, is refused."""
    task_store.set_user_agents("alice-sub", [], "test")
    assert _ask(chat) == pr.NO_ACCESS


def test_a_personal_app_of_another_person_is_not_drawn_as_them(chat):
    other = task_store.upsert_app(chat.slug, "bob", "bob-sub", "notes", title="Notes",
                                  rel_path="users/bob/workspace/apps/notes", kind="folder")
    assert asyncio.run(pr.person_of_chat(SID, other)) == pr.NO_ACCESS


# -- the render as that person -----------------------------------------------

def test_the_render_as_a_person_has_no_egress_no_log_and_keeps_nothing(monkeypatch, tmp_path):
    from services.apps import app_render, app_supervisor, releases
    started: list[dict] = []
    tokens: list[dict] = []

    async def available():
        return True, ""

    async def start(row, name=app_supervisor.LIVE, *, release_dir=None, data_dir=None, allow_hosts=None,
                    log=True):
        started.append({"allow_hosts": allow_hosts, "log": log})

    async def stop(*a, **k):
        return None

    async def call(base, token, path, *, timeout_s):
        tokens.append(rp.verify(token) or {})
        return {"ready": True, "frame": True, "pages": [{"width": 390, "theme": "light", "jpeg_b64": "aGk=",
                                                          "bytes": 2}]}
    kept: list = []
    monkeypatch.setattr(app_render, "renderer_available", available)
    monkeypatch.setattr(app_render, "_call_renderer", call)
    monkeypatch.setattr(app_render, "_keep", lambda row, report: kept.append(1))
    monkeypatch.setattr(app_render, "_seed", lambda row, scratch: False)
    monkeypatch.setattr(app_render, "_has_data", lambda row: True)
    monkeypatch.setattr(app_supervisor, "start", start)
    monkeypatch.setattr(app_supervisor, "stop", stop)
    monkeypatch.setattr(app_render.app_sandbox, "server_entry", lambda d: "server.js")
    monkeypatch.setattr(releases, "tree_sha", lambda d: "a" * 64)
    monkeypatch.setattr(releases, "scratch_data_dir", lambda row: tmp_path / "scratch")
    monkeypatch.setattr(releases, "remove_tree", lambda d: None)
    row = {"id": "0b1e7c1a-2f3d-4e5f-8a9b-0c1d2e3f4a5b", "agent": "a", "slug": "s"}
    report = asyncio.run(app_render.render_tree(row, tmp_path, approved=True, seed=True, person="alice-sub"))
    assert started == [{"allow_hosts": [], "log": False}]
    assert tokens[0]["sub"] == "alice-sub" and tokens[0]["person"] is True
    assert kept == [] and [im["name"] for im in report.images] == ["phone"]
    assert report.egress is False
    assert report.notes == [app_render.DATA_TOO_LARGE, app_render.NO_MEDIA]
    assert report.summary().endswith(f"{app_render.DATA_TOO_LARGE} {app_render.NO_MEDIA}")
    assert "synthetic" not in report.summary()
    # The same job for the deploy's check keeps its pictures and its egress.
    started.clear()
    report = asyncio.run(app_render.render_tree(row, tmp_path, approved=True, seed=True))
    assert started == [{"allow_hosts": None, "log": True}] and kept == [1] and report.notes == []


def test_a_person_render_principal_judges_the_person_s_own_access(temp_db):
    from auth.providers import UserContext
    from services.apps import audience
    # A shared app of an agent Alice holds no role on.
    row = {"id": "app-1", "agent": "agent-x", "username": "", "owner_sub": ""}
    plain = UserContext(sub="alice-sub", email="", name="", role="member", render_app="app-1")
    person = UserContext(sub="alice-sub", email="", name="", role="member", render_app="app-1",
                         render_person=True)
    assert audience.app_access(row, plain) is True
    assert audience.app_access(row, person) is False


def test_a_render_s_inbox_is_the_app_s_agent_s_alone(temp_db, monkeypatch):
    from auth.providers import UserContext
    from services.apps import catalog
    from storage.automation import notification_store
    monkeypatch.setattr(notification_store, "list_deliveries", lambda sub, limit=50: [
        {"id": "n1", "agent_slug": "agent-x"}, {"id": "n2", "agent_slug": "agent-y"}])
    person = UserContext(sub="alice-sub", email="", name="", role="member", render_app="app-1",
                         render_person=True)
    plain = UserContext(sub="alice-sub", email="", name="", role="member")
    assert [n["id"] for n in catalog.snapshot("notifications", "agent-x", person)] == ["n1"]
    assert [n["id"] for n in catalog.snapshot("notifications", "agent-x", plain)] == ["n1", "n2"]


def test_the_person_s_render_token_names_them(temp_db):
    token, jti = rp.mint("app-1", "alice-sub", "agent-x", person=True)
    assert rp.verify(token)["person"] is True
    plain, jti2 = rp.mint("app-1", "alice-sub", "agent-x")
    assert "person" not in rp.verify(plain)
    rp.release(jti)
    rp.release(jti2)
